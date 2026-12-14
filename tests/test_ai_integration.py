"""Quick integration test for Gemini AI + social-humanizer."""

import sys
from pathlib import Path

# Ensure project root is on sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ai import FacebookAIOrchestrator


def main() -> None:
    orchestrator = FacebookAIOrchestrator()

    print("=== 1. Testing Auto Post Generation (Bengali + Humanizer Audit) ===")
    post = orchestrator.generate_facebook_post(
        topic="ব্যবসায় সময় বাঁচানোর জন্য অটোমেশন কেন জরুরি",
        language="Bengali",
        page_context="Tech & AI Automation Tips Page",
    )
    print(f"Human Score: {post.human_score}/100")
    print(f"Algorithm Risk: {post.algorithm_risk_score}/100 ({post.algorithm_risk_level})")
    print("Generated Post:\n" + post.text)
    print()

    print("=== 2. Testing Auto Message Reply (Messenger) ===")
    reply = orchestrator.generate_message_reply(
        incoming_message="ভাইয়া, আপনাদের অটোমেশন সার্ভিসটা কীভাবে কাজ করে?",
        page_context="Facebook Page Automation & AI Solutions",
        language="Bengali",
    )
    print("Generated Reply:\n" + reply)


if __name__ == "__main__":
    main()
