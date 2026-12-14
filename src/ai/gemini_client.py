"""Gemini AI + Social Humanizer integration for Facebook Page automation."""

from collections import defaultdict, deque
from dataclasses import dataclass
from google import genai
from google.genai import types
from social_humanizer import HumanizerEngine, MetricReport, Platform, evaluate_text

from src.config import ClientProfile, Settings, get_client_profile, get_settings

FALLBACK_REPLY_BN = (
    "ধন্যবাদ আপনার মেসেজের জন্য! আমাদের টিম খুব দ্রুত আপনার সাথে যোগাযোগ করবে।"
)


@dataclass
class GeneratedPost:
    """Result of generating and auditing a Facebook post."""

    text: str
    human_score: float
    algorithm_risk_score: float
    algorithm_risk_level: str
    report: MetricReport


class FacebookAIOrchestrator:
    """Generates humanized Facebook posts and context-aware Messenger replies."""

    def __init__(
        self,
        settings: Settings | None = None,
        client_profile: ClientProfile | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.profile = client_profile or get_client_profile()
        self.client = genai.Client(api_key=self.settings.gemini_api_key)
        self.humanizer = HumanizerEngine()
        self.fb_system_prompt = self.humanizer.get_system_prompt(Platform.FACEBOOK)
        self._conversations: dict[str, deque[tuple[str, str]]] = defaultdict(
            lambda: deque(maxlen=6)
        )

    def generate_facebook_post(
        self,
        topic: str,
        language: str | None = None,
        page_context: str | None = None,
        max_risk_score: float = 35.0,
    ) -> GeneratedPost:
        """Generate a humanized Facebook post and audit it with social-humanizer."""
        target_lang = language or self.profile.language
        context = page_context if page_context is not None else self.profile.business_context

        system_instruction = (
            f"{self.fb_system_prompt}\n\n"
            f"Additional Page Rules:\n"
            f"- Write strictly in {target_lang}.\n"
            f"- Return ONLY the final Facebook post text (no meta commentary, no markdown headings).\n"
            f"- End with a natural, engaging question in {target_lang}.\n"
            f"- Do not include outbound URLs in the post body.\n"
            f"- Keep emojis to at most 1-2 and hashtags to 0-1.\n"
        )
        if context:
            system_instruction += f"- Page/Business Context: {context}\n"

        response = self.client.models.generate_content(
            model=self.settings.gemini_model,
            contents=f"Write a Facebook post about: {topic}",
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.8,
            ),
        )

        post_text = (response.text or "").strip()
        if not post_text:
            raise RuntimeError("Gemini returned empty text for Facebook post")

        report = evaluate_text(post_text, platform="facebook")

        # Only use rewrite_offline for non-Bengali text; rewrite_offline appends English CTAs.
        if report.algorithm_risk_score > max_risk_score and target_lang.lower() != "bengali":
            post_text = self.humanizer.rewrite_offline(post_text, Platform.FACEBOOK)
            report = evaluate_text(post_text, platform="facebook")

        return GeneratedPost(
            text=post_text,
            human_score=report.human_score,
            algorithm_risk_score=report.algorithm_risk_score,
            algorithm_risk_level=report.algorithm_risk_level,
            report=report,
        )

    def generate_message_reply(
        self,
        incoming_message: str,
        sender_id: str | None = None,
        page_context: str | None = None,
        language: str | None = None,
    ) -> str:
        """Generate a natural, context-aware Messenger auto-reply with short-term memory."""
        target_lang = language or self.profile.language
        context = page_context if page_context is not None else self.profile.business_context

        system_instruction = (
            "You are a helpful, friendly human page admin replying to a Facebook Messenger message.\n"
            f"- Reply in {target_lang} (or match the user's language if they write in English/Banglish).\n"
            "- Keep the reply concise (1-3 short sentences), warm, and natural.\n"
            "- Never sound robotic or invent pricing/promises not in the Business Context.\n"
            "- Return ONLY the reply text.\n"
        )
        if context:
            system_instruction += f"- Business/Page Context: {context}\n"

        history_lines: list[str] = []
        if sender_id and self._conversations[sender_id]:
            history_lines.append("Recent conversation:")
            for role, msg in self._conversations[sender_id]:
                history_lines.append(f"{role}: {msg}")

        prompt_parts = "\n".join(history_lines)
        contents = (
            f"{prompt_parts}\nCustomer: {incoming_message}"
            if prompt_parts
            else f"Customer message: {incoming_message}"
        )

        response = self.client.models.generate_content(
            model=self.settings.gemini_model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=0.7,
            ),
        )

        reply_text = (response.text or "").strip() or FALLBACK_REPLY_BN
        if sender_id:
            self._conversations[sender_id].append(("Customer", incoming_message))
            self._conversations[sender_id].append(("Admin", reply_text))
        return reply_text
