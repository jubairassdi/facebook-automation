"""Standalone CLI entrypoint for the daily scheduled Facebook post.

Designed to be run by GitHub Actions Cron (or manually with --dry-run).
"""

import argparse
import asyncio
import logging
from pathlib import Path
import sys
import httpx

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
    non_retryable_exceptions: tuple[type[BaseException], ...] = (ValueError,),
):
    """Run an async operation with short exponential backoff on transient failures."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except non_retryable_exceptions:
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


async def run_daily_post(
    dry_run: bool = False,
    topic_override: str | None = None,
    force: bool = False,
) -> dict:
    """Generate today's humanized post and publish it unless dry_run is True."""
    settings = get_settings()
    profile = get_client_profile()
    orchestrator = FacebookAIOrchestrator(settings, profile)

    day_name, default_topic = profile.get_topic_for_today()
    topic = (topic_override or "").strip() or default_topic

    fb_client: FacebookGraphClient | None = None
    if not dry_run:
        fb_client = FacebookGraphClient(settings)
        if not force:
            existing_today = await _retry_async(
                "find_todays_post",
                lambda: fb_client.find_todays_post(timezone=profile.timezone),
            )
            if existing_today is not None:
                logger.warning(
                    "Post already published today (%s, id=%s); skipping duplicate daily post.",
                    day_name,
                    existing_today.get("id"),
                )
                return {
                    "day": day_name,
                    "topic": topic,
                    "text": existing_today.get("message") or "",
                    "human_score": 0.0,
                    "algorithm_risk_score": 0.0,
                    "algorithm_risk_level": "SKIPPED",
                    "published": False,
                    "skipped_duplicate": True,
                    "existing_post": existing_today,
                }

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

    assert fb_client is not None
    existing_dup = await _retry_async(
        "find_duplicate_post",
        lambda: fb_client.find_duplicate_post(generated.text),
    )
    if existing_dup is not None:
        logger.warning(
            "Duplicate post already exists on Facebook (id=%s); skipping publish.",
            existing_dup.get("id"),
        )
        result["skipped_duplicate"] = True
        result["existing_post"] = existing_dup
        return result

    try:
        fb_response = await _retry_async(
            "publish_post",
            lambda: fb_client.publish_post(generated.text),
            non_retryable_exceptions=(
                ValueError,
                httpx.TimeoutException,
                httpx.RemoteProtocolError,
            ),
        )
    except (httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
        logger.warning(
            "publish_post ended with ambiguous network/timeout error (%s); "
            "checking recent page posts instead of retrying.",
            exc,
        )
        recovered = await _retry_async(
            "find_duplicate_post_after_timeout",
            lambda: fb_client.find_duplicate_post(generated.text),
        )
        if recovered is not None:
            logger.info(
                "Recovered published %s post after timeout: %s",
                day_name,
                recovered.get("id"),
            )
            result["published"] = True
            result["recovered_after_timeout"] = True
            result["facebook_response"] = recovered
            return result
        raise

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
    parser.add_argument(
        "--force",
        action="store_true",
        help="Publish even if a post was already published today.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = asyncio.run(
        run_daily_post(dry_run=args.dry_run, topic_override=args.topic, force=args.force)
    )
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
