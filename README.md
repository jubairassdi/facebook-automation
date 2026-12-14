# Facebook Page Automation System (White-Label / Agency Edition)

Automated **Facebook Page Auto-Posting** and **Messenger Auto-Reply** powered by **FastAPI**, **Google Gemini (`google-genai`)**, **Social Humanizer (`social-humanizer`)**, and **Meta Graph API**.

## Features
- **7-Day Topic Rotation:** Daily scheduled posts configured in `config/client_profile.json` (`Asia/Dhaka` at `18:00` by default).
- **Humanized Bengali & English Copy:** Uses `social-humanizer` Facebook guidelines + algorithmic risk auditing.
- **Messenger Auto-Reply:** Context-aware replies with short-term per-user conversation memory and `mid` deduplication.
- **Production Hardened:** `X-Hub-Signature-256` webhook verification, `appsecret_proof`, `X-API-Key` protection on `/post/now`, and non-blocking background task execution.

## Quick Setup
1. Copy `.env.example` to `.env` and fill in your `GEMINI_API_KEY` and Meta credentials.
2. Customize `config/client_profile.json` for your client's page, business context, and 7-day topics.
3. Install dependencies and run:
   ```bash
   pip install setuptools
   pip install --no-build-isolation -r requirements.txt
   uvicorn src.main:app --host 0.0.0.0 --port 8000
   ```
