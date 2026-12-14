"""Unit and endpoint tests for Vercel-compatible FastAPI app and daily post script."""

from dataclasses import replace
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure project root is on sys.path and dummy key exists if .env is absent in CI
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")

from fastapi.testclient import TestClient  # noqa: E402

import api.index as vercel_entry  # noqa: E402
from scripts import run_daily_post  # noqa: E402
from src import main as app_main  # noqa: E402
from src.ai.gemini_client import GeneratedPost  # noqa: E402
from src.config import get_settings  # noqa: E402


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
                    json={"publish": False},
                    headers={"X-API-Key": "test-admin-key"},
                )
                self.assertEqual(dry.status_code, 200)
                self.assertFalse(dry.json()["published"])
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
            mock_fb_cls.return_value.publish_post = AsyncMock(
                return_value={"id": "999_111"}
            )
            exit_code = run_daily_post.main([])

            self.assertEqual(exit_code, 0)
            mock_fb_cls.return_value.publish_post.assert_awaited_once_with("লাইভ পোস্ট।")
            self.assertIn("Published: True", fake_out.getvalue())


if __name__ == "__main__":
    unittest.main()
