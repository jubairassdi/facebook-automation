"""FastAPI server for Facebook Page Auto Post & Messenger Auto Reply."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import hmac
import logging
import os
from zoneinfo import ZoneInfo
import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from src.ai import FacebookAIOrchestrator
from src.config import get_client_profile, get_settings
from src.facebook import FacebookGraphClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fb_automation")

settings = get_settings()
client_profile = get_client_profile()
ai_orchestrator = FacebookAIOrchestrator(settings, client_profile)
fb_client = FacebookGraphClient(settings)
scheduler = AsyncIOScheduler()


def _is_vercel() -> bool:
    """Return True when running inside Vercel's serverless runtime."""
    return os.getenv("VERCEL", "").strip().lower() in {"1", "true", "yes"}

# Bounded deduplication cache for incoming Messenger message IDs (mid)
_seen_mids: deque[str] = deque(maxlen=500)
_seen_mids_set: set[str] = set()

NON_TEXT_REPLY_BN = (
    "ধন্যবাদ! অনুগ্রহ করে আপনার প্রশ্ন বা প্রয়োজনটি টেক্সট মেসেজে লিখে পাঠান, আমি এখনই সাহায্য করছি।"
)


def _is_mid_seen(mid: str) -> bool:
    """Return True if mid has already been processed."""
    return mid in _seen_mids_set


def _mark_mid_seen(mid: str) -> bool:
    """Mark mid as seen. Return True if mid is new, False if already processed."""
    if mid in _seen_mids_set:
        return False
    if len(_seen_mids) == _seen_mids.maxlen:
        oldest = _seen_mids.popleft()
        _seen_mids_set.discard(oldest)
    _seen_mids.append(mid)
    _seen_mids_set.add(mid)
    return True


class ManualPostRequest(BaseModel):
    topic: str | None = Field(default=None, max_length=500)
    language: str | None = Field(default=None, max_length=30)
    page_context: str | None = Field(default=None, max_length=1000)
    publish: bool = False
    force: bool = False


async def run_scheduled_post() -> None:
    """Scheduled job: pick today's weekday topic, generate humanized post, and publish."""
    try:
        existing_today = await fb_client.find_todays_post(timezone=client_profile.timezone)
        if existing_today is not None:
            logger.warning(
                "Scheduled post skipped: post already published today (id=%s)",
                existing_today.get("id"),
            )
            return

        day_name, topic = client_profile.get_topic_for_today()
        generated = await asyncio.to_thread(
            ai_orchestrator.generate_facebook_post,
            topic=topic,
        )
        logger.info(
            "Generated %s post (Human Score: %.1f, Risk: %.1f)",
            day_name,
            generated.human_score,
            generated.algorithm_risk_score,
        )

        existing_dup = await fb_client.find_duplicate_post(generated.text)
        if existing_dup is not None:
            logger.warning(
                "Scheduled post skipped: duplicate content already on page (id=%s)",
                existing_dup.get("id"),
            )
            return

        try:
            result = await fb_client.publish_post(generated.text)
        except (httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
            logger.warning(
                "Scheduled publish_post timed out (%s); checking page posts instead of retrying.",
                exc,
            )
            recovered = await fb_client.find_duplicate_post(generated.text)
            if recovered is not None:
                logger.info(
                    "Recovered scheduled %s post after timeout: %s",
                    day_name,
                    recovered.get("id"),
                )
                return
            raise
        logger.info("Published %s post to Facebook: %s", day_name, result)
    except Exception:
        logger.exception("Failed to run scheduled Facebook post")


async def _process_messenger_event(
    sender_id: str, text: str | None, mid: str | None = None
) -> None:
    """Generate and send a Messenger reply in the background."""
    try:
        if text:
            reply = await asyncio.to_thread(
                ai_orchestrator.generate_message_reply,
                incoming_message=text,
                sender_id=sender_id,
            )
        else:
            reply = NON_TEXT_REPLY_BN

        await fb_client.send_message(sender_id, reply)
        if mid:
            _mark_mid_seen(mid)
        logger.info("Sent Messenger auto-reply successfully")
    except Exception:
        logger.exception("Failed to process/send Messenger reply")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start and stop the background post scheduler (skipped on Vercel)."""
    if _is_vercel():
        logger.info("Vercel runtime detected; skipping APScheduler startup")
        yield
        return

    tz = ZoneInfo(settings.timezone)
    trigger = CronTrigger.from_crontab(settings.post_schedule_cron, timezone=tz)
    scheduler.add_job(
        run_scheduled_post,
        trigger=trigger,
        id="auto_fb_post",
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        "Scheduler started (cron=%s, timezone=%s)",
        settings.post_schedule_cron,
        settings.timezone,
    )
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")


app = FastAPI(title="Facebook Page Automation System", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    """Health check endpoint."""
    day_name, _ = client_profile.get_topic_for_today()
    return {
        "status": "ok",
        "page": client_profile.page_name,
        "model": settings.gemini_model,
        "timezone": settings.timezone,
        "cron": settings.post_schedule_cron,
        "today": day_name,
        "runtime": "vercel" if _is_vercel() else "standard",
    }


@app.get("/webhook")
async def verify_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
):
    """Meta Webhook verification handshake."""
    if not settings.fb_verify_token or settings.fb_verify_token == "your_custom_webhook_verify_token":
        raise HTTPException(status_code=500, detail="FB_VERIFY_TOKEN is not configured")
    if (
        hub_mode == "subscribe"
        and hub_verify_token
        and hmac.compare_digest(hub_verify_token, settings.fb_verify_token)
    ):
        return PlainTextResponse(content=hub_challenge or "", status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@app.post("/webhook")
async def handle_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    """Acknowledge Meta Webhook immediately and process Messenger replies in background."""
    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256")
    if not fb_client.verify_signature(raw_body, signature):
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256")

    try:
        data = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    if not isinstance(data, dict) or data.get("object") != "page":
        return {"status": "ignored"}

    entries = data.get("entry")
    if not isinstance(entries, list):
        return {"status": "ok"}

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        messaging = entry.get("messaging")
        if not isinstance(messaging, list):
            continue
        for event in messaging:
            if not isinstance(event, dict):
                continue
            sender = event.get("sender") or {}
            sender_id = sender.get("id") if isinstance(sender, dict) else None
            message = event.get("message") or {}
            if not isinstance(message, dict) or not sender_id or message.get("is_echo"):
                continue
            if settings.fb_page_id and str(sender_id) == settings.fb_page_id:
                continue

            mid = message.get("mid")
            if mid and _is_mid_seen(mid):
                logger.info("Skipping duplicate message mid=%s", mid)
                continue

            raw_text = message.get("text")
            text = raw_text.strip() if isinstance(raw_text, str) else None
            if not text:
                text = None

            if text or message.get("attachments"):
                if _is_vercel():
                    await _process_messenger_event(sender_id, text, mid=mid)
                else:
                    background_tasks.add_task(_process_messenger_event, sender_id, text, mid)

    return {"status": "ok"}


@app.post("/post/now")
async def create_post_now(
    req: ManualPostRequest,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict:
    """Generate a humanized post on demand (using today's topic if omitted) and optionally publish."""
    if (
        not settings.admin_api_key
        or not settings.admin_api_key.strip()
        or settings.admin_api_key == "change_this_admin_api_key"
    ):
        raise HTTPException(status_code=500, detail="ADMIN_API_KEY is not configured")
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.admin_api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    day_name, default_topic = client_profile.get_topic_for_today()
    topic = (req.topic or "").strip() or default_topic

    try:
        generated = await asyncio.to_thread(
            ai_orchestrator.generate_facebook_post,
            topic=topic,
            language=req.language,
            page_context=req.page_context,
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to generate Facebook post")
        raise HTTPException(status_code=502, detail=f"AI generation failed: {exc}") from exc
    response = {
        "day": day_name,
        "topic": topic,
        "text": generated.text,
        "human_score": generated.human_score,
        "algorithm_risk_score": generated.algorithm_risk_score,
        "algorithm_risk_level": generated.algorithm_risk_level,
        "published": False,
    }
    if req.publish:
        if not req.force:
            try:
                existing_dup = await fb_client.find_duplicate_post(generated.text)
            except Exception as exc:
                logger.warning("Pre-publish duplicate check failed (%s); proceeding.", exc)
                existing_dup = None
            if existing_dup is not None:
                response["skipped_duplicate"] = True
                response["existing_post"] = existing_dup
                return response

        try:
            fb_result = await fb_client.publish_post(generated.text)
        except (httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
            logger.warning(
                "/post/now publish_post timed out (%s); checking page posts instead of retrying.",
                exc,
            )
            try:
                recovered = await fb_client.find_duplicate_post(generated.text)
            except Exception:
                recovered = None
            if recovered is not None:
                response["published"] = True
                response["recovered_after_timeout"] = True
                response["facebook_response"] = recovered
                return response
            raise HTTPException(
                status_code=504,
                detail="Facebook publish timed out; post status unconfirmed. Check page before retrying.",
            ) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc) or type(exc).__name__) from exc
        response["published"] = True
        response["facebook_response"] = fb_result
    return response
