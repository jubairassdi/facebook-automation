"""Meta Graph API client for Facebook Page posts and Messenger replies."""

import hashlib
import hmac
import httpx

from src.config import Settings, get_settings

GRAPH_API_VERSION = "v21.0"
GRAPH_BASE_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
HTTP_TIMEOUT_SECONDS = 8.5
PUBLISH_TIMEOUT_SECONDS = 25.0
MESSENGER_MAX_TEXT_LENGTH = 2000


def _truncate_messenger_text(text: str, max_length: int = MESSENGER_MAX_TEXT_LENGTH) -> str:
    """Truncate Messenger text safely to Meta's character limit."""
    if len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    return text[: max_length - 3].rstrip() + "..."


class FacebookGraphClient:
    """Async HTTP client for publishing posts and sending Messenger replies."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def _require_page_credentials(self) -> tuple[str, str]:
        if not self.settings.fb_page_id or self.settings.fb_page_id == "your_facebook_page_id":
            raise ValueError("FB_PAGE_ID is not configured in .env")
        if (
            not self.settings.fb_page_access_token
            or self.settings.fb_page_access_token == "your_page_access_token"
        ):
            raise ValueError("FB_PAGE_ACCESS_TOKEN is not configured in .env")
        return self.settings.fb_page_id, self.settings.fb_page_access_token

    def _appsecret_proof(self, access_token: str) -> str | None:
        secret = self.settings.fb_app_secret
        if not secret or secret == "your_facebook_app_secret":
            return None
        return hmac.new(
            secret.encode("utf-8"),
            access_token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    async def publish_post(self, message: str) -> dict:
        """Publish a text post to the configured Facebook Page feed."""
        page_id, access_token = self._require_page_credentials()
        url = f"{GRAPH_BASE_URL}/{page_id}/feed"
        payload = {
            "message": message,
            "access_token": access_token,
        }
        proof = self._appsecret_proof(access_token)
        if proof:
            payload["appsecret_proof"] = proof

        async with httpx.AsyncClient(timeout=PUBLISH_TIMEOUT_SECONDS) as client:
            response = await client.post(url, data=payload)
            if response.is_error:
                raise RuntimeError(
                    f"Meta API error {response.status_code} on publish_post: {response.text}"
                )
            return response.json()

    async def send_message(self, recipient_psid: str, text: str) -> dict:
        """Send a Messenger text reply to a user PSID."""
        page_id, access_token = self._require_page_credentials()
        url = f"{GRAPH_BASE_URL}/{page_id}/messages"
        params = {"access_token": access_token}
        proof = self._appsecret_proof(access_token)
        if proof:
            params["appsecret_proof"] = proof

        safe_text = _truncate_messenger_text(text)
        payload = {
            "recipient": {"id": recipient_psid},
            "messaging_type": "RESPONSE",
            "message": {"text": safe_text},
        }
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.post(url, params=params, json=payload)
            if response.is_error:
                raise RuntimeError(
                    f"Meta API error {response.status_code} on send_message: {response.text}"
                )
            return response.json()

    def verify_signature(self, raw_body: bytes, signature_header: str | None) -> bool:
        """Verify X-Hub-Signature-256 header from Meta Webhooks."""
        secret = self.settings.fb_app_secret
        if not secret or secret == "your_facebook_app_secret":
            return False
        if not signature_header or not signature_header.startswith("sha256="):
            return False

        expected_sig = hmac.new(
            secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        received_sig = signature_header.split("sha256=", 1)[1]
        return hmac.compare_digest(expected_sig, received_sig)
