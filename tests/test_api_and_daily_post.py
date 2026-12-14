"""Unit and endpoint tests for Vercel-compatible FastAPI app and daily post script."""

from dataclasses import replace
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import httpx

# Ensure project root is on sys.path and dummy key exists if .env is absent in CI
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")

from fastapi.testclient import TestClient  # noqa: E402

import api.index as vercel_entry  # noqa: E402
from scripts import run_daily_post  # noqa: E402
from src import main as app_main  # noqa: E402
from src.ai.gemini_client import (  # noqa: E402
    FALLBACK_REPLY_BN,
    FacebookAIOrchestrator,
    GeneratedPost,
)
from src.config import ClientProfile, get_settings  # noqa: E402
from src.facebook.client import (  # noqa: E402
    HTTP_TIMEOUT_SECONDS,
    MESSENGER_MAX_TEXT_LENGTH,
    PUBLISH_TIMEOUT_SECONDS,
    FacebookGraphClient,
)


def _sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _dummy_generated_post(text: str = "টেস্ট ফেসবুক পোস্ট। আপনার মতামত কী?") -> GeneratedPost:
    report = MagicMock()
    return GeneratedPost(
        text=text,
        human_score=92.5,
        algorithm_risk_score=10.0,
        algorithm_risk_level="LOW",
        report=report,
    )


class TestVercelAndApiEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        app_main._seen_mids.clear()
        app_main._seen_mids_set.clear()
        self.test_settings = replace(
            app_main.settings,
            fb_page_id="123456789",
            fb_page_access_token="test-page-token",
            fb_verify_token="test-verify-token",
            fb_app_secret="test-app-secret",
            admin_api_key="test-admin-key",
        )

    def test_vercel_entrypoint_exports_app(self) -> None:
        self.assertIs(vercel_entry.app, app_main.app)

    def test_health_standard_vs_vercel_and_scheduler_skipped(self) -> None:
        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main.scheduler, "start") as mock_start,
            patch.object(app_main.scheduler, "shutdown") as mock_shutdown,
        ):
            with TestClient(app_main.app) as client:
                resp = client.get("/health")
                self.assertEqual(resp.status_code, 200)
                data = resp.json()
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["runtime"], "vercel")
                self.assertIn("today", data)
            mock_start.assert_not_called()
            mock_shutdown.assert_not_called()

        with (
            patch.dict(os.environ, {"VERCEL": ""}),
            patch.object(app_main.scheduler, "start") as mock_start,
            patch.object(app_main.scheduler, "shutdown") as mock_shutdown,
        ):
            with TestClient(app_main.app) as client:
                resp = client.get("/health")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["runtime"], "standard")
            mock_start.assert_called_once()
            mock_shutdown.assert_called_once()

    def test_webhook_get_verification(self) -> None:
        with patch.object(app_main, "settings", self.test_settings):
            with TestClient(app_main.app) as client:
                ok_resp = client.get(
                    "/webhook",
                    params={
                        "hub.mode": "subscribe",
                        "hub.verify_token": "test-verify-token",
                        "hub.challenge": "challenge-123",
                    },
                )
                self.assertEqual(ok_resp.status_code, 200)
                self.assertEqual(ok_resp.text, "challenge-123")

                bad_resp = client.get(
                    "/webhook",
                    params={
                        "hub.mode": "subscribe",
                        "hub.verify_token": "wrong-token",
                        "hub.challenge": "challenge-123",
                    },
                )
                self.assertEqual(bad_resp.status_code, 403)

    def test_webhook_post_vercel_awaits_directly_and_deduplicates(self) -> None:
        payload = {
            "object": "page",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "psid-001"},
                            "message": {"mid": "mid-001", "text": "সার্ভিসটা কীভাবে কাজ করে?"},
                        }
                    ]
                }
            ],
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = _sign_payload(self.test_settings.fb_app_secret, raw_body)

        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.ai_orchestrator,
                "generate_message_reply",
                return_value="ধন্যবাদ! আমরা বিস্তারিত জানাচ্ছি।",
            ) as mock_reply,
            patch.object(
                app_main.fb_client,
                "send_message",
                new_callable=AsyncMock,
                return_value={"message_id": "m_1"},
            ) as mock_send,
        ):
            with TestClient(app_main.app) as client:
                # Bad signature -> 403
                bad_sig_resp = client.post(
                    "/webhook",
                    content=raw_body,
                    headers={"X-Hub-Signature-256": "sha256=deadbeef"},
                )
                self.assertEqual(bad_sig_resp.status_code, 403)

                # Valid signature -> awaited directly
                resp = client.post(
                    "/webhook",
                    content=raw_body,
                    headers={"X-Hub-Signature-256": sig},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"status": "ok"})
                mock_reply.assert_called_once()
                mock_send.assert_awaited_once_with(
                    "psid-001", "ধন্যবাদ! আমরা বিস্তারিত জানাচ্ছি।"
                )

                # Duplicate mid -> skipped
                resp_dup = client.post(
                    "/webhook",
                    content=raw_body,
                    headers={"X-Hub-Signature-256": sig},
                )
                self.assertEqual(resp_dup.status_code, 200)
                self.assertEqual(mock_reply.call_count, 1)
                self.assertEqual(mock_send.await_count, 1)

    def test_webhook_post_non_text_attachment_sends_fallback(self) -> None:
        payload = {
            "object": "page",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "psid-002"},
                            "message": {
                                "mid": "mid-002",
                                "attachments": [{"type": "image", "payload": {}}],
                            },
                        }
                    ]
                }
            ],
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = _sign_payload(self.test_settings.fb_app_secret, raw_body)

        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.fb_client,
                "send_message",
                new_callable=AsyncMock,
                return_value={"message_id": "m_2"},
            ) as mock_send,
        ):
            with TestClient(app_main.app) as client:
                resp = client.post(
                    "/webhook",
                    content=raw_body,
                    headers={"X-Hub-Signature-256": sig},
                )
                self.assertEqual(resp.status_code, 200)
                mock_send.assert_awaited_once_with("psid-002", app_main.NON_TEXT_REPLY_BN)

    def test_post_now_auth_and_publish(self) -> None:
        dummy_post = _dummy_generated_post()
        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.ai_orchestrator,
                "generate_facebook_post",
                return_value=dummy_post,
            ) as mock_gen,
            patch.object(
                app_main.fb_client,
                "find_duplicate_post",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch.object(
                app_main.fb_client,
                "publish_post",
                new_callable=AsyncMock,
                return_value={"id": "page_post_123"},
            ) as mock_pub,
        ):
            with TestClient(app_main.app) as client:
                unauth = client.post("/post/now", json={"publish": False})
                self.assertEqual(unauth.status_code, 401)

                dry = client.post(
                    "/post/now",
                    json={"topic": "   ", "publish": False},
                    headers={"X-API-Key": "test-admin-key"},
                )
                self.assertEqual(dry.status_code, 200)
                self.assertFalse(dry.json()["published"])
                self.assertTrue(dry.json()["topic"].strip())
                mock_pub.assert_not_awaited()

                pub = client.post(
                    "/post/now",
                    json={"topic": "কাস্টম টপিক", "publish": True},
                    headers={"X-API-Key": "test-admin-key"},
                )
                self.assertEqual(pub.status_code, 200)
                self.assertTrue(pub.json()["published"])
                self.assertEqual(pub.json()["facebook_response"], {"id": "page_post_123"})
                self.assertEqual(mock_gen.call_count, 2)
                mock_pub.assert_awaited_once_with(dummy_post.text)

    def test_webhook_post_standard_background_task_and_null_or_bad_payloads(self) -> None:
        valid_payload = {
            "object": "page",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "psid-bg-1"},
                            "message": {"mid": "mid-bg-1", "text": "হ্যালো"},
                        }
                    ]
                }
            ],
        }
        valid_body = json.dumps(valid_payload).encode("utf-8")
        valid_sig = _sign_payload(self.test_settings.fb_app_secret, valid_body)

        null_payload = {
            "object": "page",
            "entry": [{"messaging": [{"sender": None, "message": None}]}, None],
        }
        null_body = json.dumps(null_payload).encode("utf-8")
        null_sig = _sign_payload(self.test_settings.fb_app_secret, null_body)

        non_list_entry_body = json.dumps({"object": "page", "entry": 123}).encode("utf-8")
        non_list_entry_sig = _sign_payload(self.test_settings.fb_app_secret, non_list_entry_body)

        bad_json_body = b"{not-valid-json"
        bad_json_sig = _sign_payload(self.test_settings.fb_app_secret, bad_json_body)

        with (
            patch.dict(os.environ, {"VERCEL": ""}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(app_main.scheduler, "start"),
            patch.object(app_main.scheduler, "shutdown"),
            patch.object(
                app_main.ai_orchestrator,
                "generate_message_reply",
                return_value="স্বাগতম!",
            ),
            patch.object(
                app_main.fb_client,
                "send_message",
                new_callable=AsyncMock,
                return_value={"message_id": "m_bg"},
            ) as mock_send,
        ):
            with TestClient(app_main.app) as client:
                resp = client.post(
                    "/webhook",
                    content=valid_body,
                    headers={"X-Hub-Signature-256": valid_sig},
                )
                self.assertEqual(resp.status_code, 200)
                mock_send.assert_awaited_once_with("psid-bg-1", "স্বাগতম!")

                null_resp = client.post(
                    "/webhook",
                    content=null_body,
                    headers={"X-Hub-Signature-256": null_sig},
                )
                self.assertEqual(null_resp.status_code, 200)

                non_list_resp = client.post(
                    "/webhook",
                    content=non_list_entry_body,
                    headers={"X-Hub-Signature-256": non_list_entry_sig},
                )
                self.assertEqual(non_list_resp.status_code, 200)

                bad_json_resp = client.post(
                    "/webhook",
                    content=bad_json_body,
                    headers={"X-Hub-Signature-256": bad_json_sig},
                )
                self.assertEqual(bad_json_resp.status_code, 400)

    def test_get_settings_empty_env_vars_use_defaults(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "test-key",
                "GEMINI_MODEL": "",
                "POST_SCHEDULE_CRON": "",
                "TIMEZONE": "",
                "PORT": "",
            },
        ):
            cfg = get_settings()
            self.assertEqual(cfg.gemini_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg.post_schedule_cron, "0 18 * * *")
            self.assertEqual(cfg.timezone, "Asia/Dhaka")
            self.assertEqual(cfg.port, 8000)

    def test_post_now_fail_closed_when_admin_key_missing_or_placeholder(self) -> None:
        for bad_key in ("", "   ", "change_this_admin_api_key"):
            bad_settings = replace(self.test_settings, admin_api_key=bad_key)
            with (
                patch.dict(os.environ, {"VERCEL": "1"}),
                patch.object(app_main, "settings", bad_settings),
            ):
                with TestClient(app_main.app) as client:
                    resp_no_header = client.post("/post/now", json={"publish": False})
                    self.assertEqual(resp_no_header.status_code, 500)
                    resp_matching_header = client.post(
                        "/post/now",
                        json={"publish": False},
                        headers={"X-API-Key": bad_key or "anything"},
                    )
                    self.assertEqual(resp_matching_header.status_code, 500)

    def test_post_now_handles_ai_generation_errors_cleanly(self) -> None:
        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
        ):
            with TestClient(app_main.app) as client:
                with patch.object(
                    app_main.ai_orchestrator,
                    "generate_facebook_post",
                    side_effect=ValueError("GEMINI_API_KEY is missing or not configured"),
                ):
                    resp_503 = client.post(
                        "/post/now",
                        json={"publish": False},
                        headers={"X-API-Key": "test-admin-key"},
                    )
                    self.assertEqual(resp_503.status_code, 503)

                with patch.object(
                    app_main.ai_orchestrator,
                    "generate_facebook_post",
                    side_effect=RuntimeError("Gemini upstream 500"),
                ):
                    resp_502 = client.post(
                        "/post/now",
                        json={"publish": False},
                        headers={"X-API-Key": "test-admin-key"},
                    )
                    self.assertEqual(resp_502.status_code, 502)

    def test_webhook_mid_not_marked_seen_on_failure_and_ignores_page_and_whitespace(self) -> None:
        retry_payload = {
            "object": "page",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": "psid-retry"},
                            "message": {"mid": "mid-retry-1", "text": "  হ্যালো  "},
                        }
                    ]
                }
            ],
        }
        retry_body = json.dumps(retry_payload).encode("utf-8")
        retry_sig = _sign_payload(self.test_settings.fb_app_secret, retry_body)

        page_self_payload = {
            "object": "page",
            "entry": [
                {
                    "messaging": [
                        {
                            "sender": {"id": self.test_settings.fb_page_id},
                            "message": {"mid": "mid-self-1", "text": "self message"},
                        },
                        {
                            "sender": {"id": "psid-ws"},
                            "message": {"mid": "mid-ws-1", "text": "   \n\t  "},
                        },
                    ]
                }
            ],
        }
        page_self_body = json.dumps(page_self_payload).encode("utf-8")
        page_self_sig = _sign_payload(self.test_settings.fb_app_secret, page_self_body)

        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.ai_orchestrator,
                "generate_message_reply",
                return_value="রিপ্লাই",
            ) as mock_reply,
            patch.object(
                app_main.fb_client,
                "send_message",
                new_callable=AsyncMock,
                side_effect=[RuntimeError("transient failure"), {"message_id": "m_ok"}],
            ) as mock_send,
        ):
            with TestClient(app_main.app) as client:
                # 1st attempt fails in send_message -> mid must NOT be marked seen
                resp1 = client.post(
                    "/webhook",
                    content=retry_body,
                    headers={"X-Hub-Signature-256": retry_sig},
                )
                self.assertEqual(resp1.status_code, 200)
                self.assertFalse(app_main._is_mid_seen("mid-retry-1"))
                mock_reply.assert_called_once_with(
                    incoming_message="হ্যালো", sender_id="psid-retry"
                )

                # 2nd attempt (Meta retry) succeeds and marks mid seen
                resp2 = client.post(
                    "/webhook",
                    content=retry_body,
                    headers={"X-Hub-Signature-256": retry_sig},
                )
                self.assertEqual(resp2.status_code, 200)
                self.assertTrue(app_main._is_mid_seen("mid-retry-1"))
                self.assertEqual(mock_send.await_count, 2)

                # Page's own sender_id and whitespace-only text are ignored
                resp3 = client.post(
                    "/webhook",
                    content=page_self_body,
                    headers={"X-Hub-Signature-256": page_self_sig},
                )
                self.assertEqual(resp3.status_code, 200)
                self.assertEqual(mock_reply.call_count, 2)
                self.assertEqual(mock_send.await_count, 2)

    def test_post_now_skips_duplicate_and_handles_timeout_recovery(self) -> None:
        dummy_post = _dummy_generated_post("ডুপ্লিকেট বা টাইমআউট পোস্ট")
        with (
            patch.dict(os.environ, {"VERCEL": "1"}),
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.ai_orchestrator,
                "generate_facebook_post",
                return_value=dummy_post,
            ),
        ):
            with TestClient(app_main.app) as client:
                # 1. Pre-publish duplicate found -> skipped without calling publish_post
                with (
                    patch.object(
                        app_main.fb_client,
                        "find_duplicate_post",
                        new_callable=AsyncMock,
                        return_value={"id": "existing_1"},
                    ),
                    patch.object(
                        app_main.fb_client,
                        "publish_post",
                        new_callable=AsyncMock,
                    ) as mock_pub,
                ):
                    resp_dup = client.post(
                        "/post/now",
                        json={"publish": True},
                        headers={"X-API-Key": "test-admin-key"},
                    )
                    self.assertEqual(resp_dup.status_code, 200)
                    self.assertFalse(resp_dup.json()["published"])
                    self.assertTrue(resp_dup.json()["skipped_duplicate"])
                    mock_pub.assert_not_awaited()

                # 2. publish_post times out, but post is found on page -> recovered 200
                with (
                    patch.object(
                        app_main.fb_client,
                        "find_duplicate_post",
                        new_callable=AsyncMock,
                        side_effect=[None, {"id": "recovered_1"}],
                    ),
                    patch.object(
                        app_main.fb_client,
                        "publish_post",
                        new_callable=AsyncMock,
                        side_effect=httpx.ReadTimeout("timed out"),
                    ) as mock_pub,
                ):
                    resp_rec = client.post(
                        "/post/now",
                        json={"publish": True},
                        headers={"X-API-Key": "test-admin-key"},
                    )
                    self.assertEqual(resp_rec.status_code, 200)
                    self.assertTrue(resp_rec.json()["published"])
                    self.assertTrue(resp_rec.json()["recovered_after_timeout"])
                    self.assertEqual(resp_rec.json()["facebook_response"], {"id": "recovered_1"})
                    self.assertEqual(mock_pub.await_count, 1)

                # 3. publish_post times out and not found on page -> 504
                with (
                    patch.object(
                        app_main.fb_client,
                        "find_duplicate_post",
                        new_callable=AsyncMock,
                        return_value=None,
                    ),
                    patch.object(
                        app_main.fb_client,
                        "publish_post",
                        new_callable=AsyncMock,
                        side_effect=httpx.ReadTimeout("timed out"),
                    ) as mock_pub,
                ):
                    resp_504 = client.post(
                        "/post/now",
                        json={"publish": True},
                        headers={"X-API-Key": "test-admin-key"},
                    )
                    self.assertEqual(resp_504.status_code, 504)
                    self.assertEqual(mock_pub.await_count, 1)

    def test_run_scheduled_post_skips_if_already_posted_today(self) -> None:
        import asyncio

        with (
            patch.object(app_main, "settings", self.test_settings),
            patch.object(app_main.fb_client, "settings", self.test_settings),
            patch.object(
                app_main.fb_client,
                "find_todays_post",
                new_callable=AsyncMock,
                return_value={"id": "today_existing"},
            ),
            patch.object(app_main.ai_orchestrator, "generate_facebook_post") as mock_gen,
            patch.object(app_main.fb_client, "publish_post", new_callable=AsyncMock) as mock_pub,
        ):
            asyncio.run(app_main.run_scheduled_post())
            mock_gen.assert_not_called()
            mock_pub.assert_not_awaited()


class TestAIAndConfigHardening(unittest.TestCase):
    def test_import_src_main_without_gemini_key_does_not_crash(self) -> None:
        env = os.environ.copy()
        env["GEMINI_API_KEY"] = ""
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, sys; sys.path.insert(0, os.getcwd()); import src.main; print(src.main.app.title)",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("Facebook Page Automation System", proc.stdout)

    def test_orchestrator_fails_fast_on_missing_or_placeholder_key(self) -> None:
        for bad_key in ("", "your_gemini_api_key_here"):
            cfg = replace(app_main.settings, gemini_api_key=bad_key)
            orch = FacebookAIOrchestrator(settings=cfg, client_profile=app_main.client_profile)
            with self.assertRaises(ValueError):
                orch.generate_facebook_post(topic="test")
            with self.assertRaises(ValueError):
                orch.generate_message_reply(incoming_message="hi", sender_id="u1")

    def test_generate_message_reply_returns_fallback_on_gemini_exception(self) -> None:
        cfg = replace(app_main.settings, gemini_api_key="valid-test-key")
        orch = FacebookAIOrchestrator(settings=cfg, client_profile=app_main.client_profile)
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = RuntimeError("Gemini timeout")
        orch.client = mock_client

        reply = orch.generate_message_reply(incoming_message="হ্যালো", sender_id="u-err")
        self.assertEqual(reply, FALLBACK_REPLY_BN)

    def test_conversations_bounded_and_thread_safe(self) -> None:
        cfg = replace(app_main.settings, gemini_api_key="valid-test-key")
        orch = FacebookAIOrchestrator(
            settings=cfg,
            client_profile=app_main.client_profile,
            max_senders=3,
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = MagicMock(text="ok reply")
        orch.client = mock_client

        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for j in range(5):
                    orch.generate_message_reply(f"msg-{j}", sender_id=f"sender-{idx}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertLessEqual(len(orch._conversations), 3)

    def test_empty_weekly_topics_handled_safely(self) -> None:
        profile = ClientProfile(
            page_name="Test Page",
            language="Bengali",
            timezone="Asia/Dhaka",
            post_time="18:00",
            business_context="",
            weekly_topics={},
        )
        day_name, topic = profile.get_topic_for_today()
        self.assertTrue(day_name)
        self.assertTrue(topic)

        whitespace_profile = ClientProfile(
            page_name="Test Page",
            language="Bengali",
            timezone="Asia/Dhaka",
            post_time="18:00",
            business_context="Business fallback",
            weekly_topics={day_name: "   \n  "},
        )
        _, ws_topic = whitespace_profile.get_topic_for_today()
        self.assertEqual(ws_topic, "Business fallback")


class TestFacebookClientHardening(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_and_send_message_truncation(self) -> None:
        cfg = replace(
            app_main.settings,
            fb_page_id="123456",
            fb_page_access_token="page-token",
            fb_app_secret="",
        )
        client = FacebookGraphClient(cfg)
        mock_response = MagicMock(is_error=False)
        mock_response.json.return_value = {"message_id": "mid_1"}

        mock_async_client = AsyncMock()
        mock_async_client.post.return_value = mock_response
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_async_client
        mock_cm.__aexit__.return_value = False

        long_text = "ক" * 2500
        with patch("src.facebook.client.httpx.AsyncClient", return_value=mock_cm) as mock_cls:
            await client.send_message("psid-1", long_text)
            await client.publish_post("টেস্ট পোস্ট")

        self.assertEqual(mock_cls.call_count, 2)
        self.assertEqual(mock_cls.call_args_list[0].kwargs["timeout"], HTTP_TIMEOUT_SECONDS)
        self.assertEqual(mock_cls.call_args_list[1].kwargs["timeout"], PUBLISH_TIMEOUT_SECONDS)
        self.assertEqual(HTTP_TIMEOUT_SECONDS, 8.5)
        self.assertEqual(PUBLISH_TIMEOUT_SECONDS, 25.0)
        sent_json = mock_async_client.post.call_args_list[0].kwargs["json"]
        sent_text = sent_json["message"]["text"]
        self.assertLessEqual(len(sent_text), MESSENGER_MAX_TEXT_LENGTH)
        self.assertTrue(sent_text.endswith("..."))

    async def test_duplicate_and_todays_post_detection(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        cfg = replace(
            app_main.settings,
            fb_page_id="123456",
            fb_page_access_token="page-token",
            fb_app_secret="",
        )
        client = FacebookGraphClient(cfg)
        now_iso = datetime.now(ZoneInfo("Asia/Dhaka")).strftime("%Y-%m-%dT%H:%M:%S+0600")
        mock_response = MagicMock(is_error=False)
        mock_response.json.return_value = {
            "data": [
                {"id": "123_1", "message": "আজকের   নতুন\nপোস্ট", "created_time": now_iso},
                {"id": "123_0", "message": "পুরনো পোস্ট", "created_time": "2020-01-01T10:00:00+0000"},
                {"id": "123_bad", "message": "", "created_time": "not-a-date"},
            ]
        }
        mock_async_client = AsyncMock()
        mock_async_client.get.return_value = mock_response
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_async_client
        mock_cm.__aexit__.return_value = False

        with patch("src.facebook.client.httpx.AsyncClient", return_value=mock_cm):
            dup = await client.find_duplicate_post("আজকের নতুন পোস্ট")
            self.assertIsNotNone(dup)
            self.assertEqual(dup["id"], "123_1")

            no_dup = await client.find_duplicate_post("সম্পূর্ণ ভিন্ন পোস্ট")
            self.assertIsNone(no_dup)

            todays = await client.find_todays_post("Asia/Dhaka")
            self.assertIsNotNone(todays)
            self.assertEqual(todays["id"], "123_1")

        # Verify /posts endpoint is called (not /feed which requires pages_read_engagement)
        called_url = mock_async_client.get.call_args.args[0]
        self.assertTrue(called_url.endswith("/123456/posts"))


class TestDailyPostScript(unittest.TestCase):
    def test_dry_run_skips_publish(self) -> None:
        dummy_post = _dummy_generated_post("ড্রাই রান পোস্ট।")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("sys.stdout", new_callable=io.StringIO) as fake_out,
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            exit_code = run_daily_post.main(["--dry-run", "--topic", "কাস্টম দৈনিক টপিক"])

            self.assertEqual(exit_code, 0)
            mock_fb_cls.assert_not_called()
            mock_orch_cls.return_value.generate_facebook_post.assert_called_once_with(
                topic="কাস্টম দৈনিক টপিক"
            )
            output = fake_out.getvalue()
            self.assertIn("Published: False", output)
            self.assertIn("ড্রাই রান পোস্ট।", output)

    def test_live_run_publishes_to_facebook(self) -> None:
        dummy_post = _dummy_generated_post("লাইভ পোস্ট।")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("sys.stdout", new_callable=io.StringIO) as fake_out,
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            mock_fb_cls.return_value.find_todays_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.publish_post = AsyncMock(
                return_value={"id": "999_111"}
            )
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            mock_fb_cls.return_value.publish_post.assert_awaited_once_with("লাইভ পোস্ট।")
            self.assertIn("Published: True", fake_out.getvalue())

    def test_transient_retries_succeed_on_third_attempt(self) -> None:
        dummy_post = _dummy_generated_post("রিট্রাই পোস্ট।")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("scripts.run_daily_post.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            mock_orch_cls.return_value.generate_facebook_post.side_effect = [
                RuntimeError("transient 1"),
                RuntimeError("transient 2"),
                dummy_post,
            ]
            mock_fb_cls.return_value.find_todays_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.publish_post = AsyncMock(
                side_effect=[RuntimeError("fb transient"), {"id": "ok_123"}]
            )
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            self.assertEqual(mock_orch_cls.return_value.generate_facebook_post.call_count, 3)
            self.assertEqual(mock_fb_cls.return_value.publish_post.await_count, 2)
            self.assertEqual(mock_sleep.await_count, 3)

    def test_skips_when_post_already_published_today(self) -> None:
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("sys.stdout", new_callable=io.StringIO) as fake_out,
        ):
            mock_fb_cls.return_value.find_todays_post = AsyncMock(
                return_value={"id": "123_today", "message": "আজকের আগের পোস্ট"}
            )
            mock_fb_cls.return_value.publish_post = AsyncMock()
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            mock_orch_cls.return_value.generate_facebook_post.assert_not_called()
            mock_fb_cls.return_value.publish_post.assert_not_awaited()
            self.assertIn("Published: False", fake_out.getvalue())

    def test_force_bypasses_same_day_check_but_blocks_exact_duplicate(self) -> None:
        dummy_post = _dummy_generated_post("একই পোস্ট টেক্সট")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            mock_fb_cls.return_value.find_todays_post = AsyncMock()
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(
                return_value={"id": "123_dup", "message": "একই পোস্ট টেক্সট"}
            )
            mock_fb_cls.return_value.publish_post = AsyncMock()
            exit_code = run_daily_post.main(["--force"])

            self.assertEqual(exit_code, 0)
            mock_fb_cls.return_value.find_todays_post.assert_not_awaited()
            mock_fb_cls.return_value.publish_post.assert_not_awaited()

    def test_publish_post_never_retries_read_timeout_and_recovers_if_found(self) -> None:
        dummy_post = _dummy_generated_post("টাইমআউট রিকভারি পোস্ট")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("scripts.run_daily_post.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch("sys.stdout", new_callable=io.StringIO) as fake_out,
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            mock_fb_cls.return_value.find_todays_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(
                side_effect=[None, {"id": "123_recovered", "message": "টাইমআউট রিকভারি পোস্ট"}]
            )
            mock_fb_cls.return_value.publish_post = AsyncMock(
                side_effect=httpx.ReadTimeout("timed out")
            )
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            self.assertEqual(mock_fb_cls.return_value.publish_post.await_count, 1)
            mock_sleep.assert_not_awaited()
            self.assertIn("Published: True", fake_out.getvalue())

    def test_publish_post_never_retries_read_timeout_and_raises_if_unconfirmed(self) -> None:
        dummy_post = _dummy_generated_post("টাইমআউট ফেইল পোস্ট")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("scripts.run_daily_post.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            mock_fb_cls.return_value.find_todays_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.publish_post = AsyncMock(
                side_effect=httpx.ReadTimeout("timed out")
            )
            with self.assertRaises(httpx.ReadTimeout):
                run_daily_post.main([])

            self.assertEqual(mock_fb_cls.return_value.publish_post.await_count, 1)
            mock_sleep.assert_not_awaited()

    def test_publish_post_never_retries_network_read_error_and_recovers(self) -> None:
        dummy_post = _dummy_generated_post("নেটওয়ার্ক এরর রিকভারি পোস্ট")
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.FacebookGraphClient") as mock_fb_cls,
            patch("scripts.run_daily_post.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            patch("sys.stdout", new_callable=io.StringIO) as fake_out,
        ):
            mock_orch_cls.return_value.generate_facebook_post.return_value = dummy_post
            mock_fb_cls.return_value.find_todays_post = AsyncMock(return_value=None)
            mock_fb_cls.return_value.find_duplicate_post = AsyncMock(
                side_effect=[None, {"id": "123_net_rec", "message": "নেটওয়ার্ক এরর রিকভারি পোস্ট"}]
            )
            mock_fb_cls.return_value.publish_post = AsyncMock(
                side_effect=httpx.ReadError("connection reset after send")
            )
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            self.assertEqual(mock_fb_cls.return_value.publish_post.await_count, 1)
            mock_sleep.assert_not_awaited()
            self.assertIn("Published: True", fake_out.getvalue())

    def test_missing_config_value_error_does_not_retry(self) -> None:
        with (
            patch("scripts.run_daily_post.FacebookAIOrchestrator") as mock_orch_cls,
            patch("scripts.run_daily_post.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_orch_cls.return_value.generate_facebook_post.side_effect = ValueError(
                "GEMINI_API_KEY is missing"
            )
            with self.assertRaises(ValueError):
                run_daily_post.main(["--dry-run"])
            self.assertEqual(mock_orch_cls.return_value.generate_facebook_post.call_count, 1)
            mock_sleep.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
