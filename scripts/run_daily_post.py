"""Standalone CLI entrypoint for the daily scheduled Facebook post.

Designed to be run by GitHub Actions Cron (or manually with --dry-run).
"""

import argparse
import asyncio
import logging
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.ai import FacebookAIOrchestrator  # noqa: E402
from src.config import get_client_profile, get_settings  # noqa: E402
from src.facebook import FacebookGraphClient  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fb_daily_post")


async def _retry_async(
    operation_name: str,
    fn,
    max_retries: int = 2,
    base_delay: float = 1.0,
):
    """Run an async operation with short exponential backoff on transient failures."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except ValueError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt >= max_retries:
                break
            delay = base_delay * (2**attempt)
            logger.warning(
                "%s failed (attempt %d/%d): %s; retrying in %.1fs",
                operation_name,
                attempt + 1,
                max_retries + 1,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


async def run_daily_post(dry_run: bool = False, topic_override: str | None = None) -> dict:
    """Generate today's humanized post and publish it unless dry_run is True."""
    settings = get_settings()
    profile = get_client_profile()
    orchestrator = FacebookAIOrchestrator(settings, profile)

    day_name, default_topic = profile.get_topic_for_today()
    topic = (topic_override or "").strip() or default_topic

    logger.info("Generating post for day=%s (dry_run=%s)", day_name, dry_run)
    generated = await _retry_async(
        "generate_facebook_post",
        lambda: asyncio.to_thread(orchestrator.generate_facebook_post, topic=topic),
    )

    logger.info(
        "Generated %s post (Human Score: %.1f, Risk: %.1f [%s])",
        day_name,
        generated.human_score,
        generated.algorithm_risk_score,
        generated.algorithm_risk_level,
    )

    result: dict = {
        "day": day_name,
        "topic": topic,
        "text": generated.text,
        "human_score": generated.human_score,
        "algorithm_risk_score": generated.algorithm_risk_score,
        "algorithm_risk_level": generated.algorithm_risk_level,
        "published": False,
    }

    if dry_run:
        logger.info("Dry-run enabled; skipping Facebook publish.")
        return result

    fb_client = FacebookGraphClient(settings)
    fb_response = await _retry_async(
        "publish_post",
        lambda: fb_client.publish_post(generated.text),
    )
    logger.info("Published %s post to Facebook: %s", day_name, fb_response)
    result["published"] = True
    result["facebook_response"] = fb_response
    return result


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate and publish today's scheduled Facebook Page post."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate and audit the post without publishing to Facebook.",
    )
    parser.add_argument(
        "--topic",
        type=str,
        default=None,
        help="Optional topic override instead of today's configured weekday topic.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = asyncio.run(run_daily_post(dry_run=args.dry_run, topic_override=args.topic))
    print(f"Day: {result['day']}")
    print(f"Published: {result['published']}")
    print(
        f"Scores: human={result['human_score']:.1f}, "
        f"risk={result['algorithm_risk_score']:.1f} ({result['algorithm_risk_level']})"
    )
    print("\n--- Post Text ---\n" + result["text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
