"""src/ai/gemini.py — Gemini 1.5 Flash via REST. Language-aware system prompt."""

import logging
import requests

log = logging.getLogger(__name__)
_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-1.5-flash:generateContent")


def ask(question: str, user: dict, api_key: str, lang: str = "vi") -> str:
    if not api_key:
        return "AI features are currently disabled (missing API key)."

    from src.i18n import t
    lang_instruction = t(lang, "ai_language_instruction")

    context = (
        f"{lang_instruction}\n\n"
        "You are a helpful student assistant for the UFL portal. "
        "Answer the student's question based ONLY on the following data. "
        "If the data is missing, say so clearly.\n\n"
        f"--- STUDENT PROFILE ---\n{user.get('last_info', 'No profile data')}\n\n"
        f"--- GRADES ---\n{user.get('last_grades', 'No grade data')}\n\n"
        f"--- SCHEDULE ---\n{user.get('last_schedule', 'No schedule data')}\n\n"
        f"User Question: {question}"
    )

    try:
        resp = requests.post(
            _URL,
            params={"key": api_key},
            json={
                "contents": [{"parts": [{"text": context}]}],
                "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1024},
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()

    except requests.HTTPError as e:
        code = e.response.status_code if e.response else 0
        if code == 429:
            return t(lang, "ai_quota_exceeded") if False else \
                   "⚠️ AI rate limit reached. Please try again in a few minutes."
        log.error("Gemini HTTP %s: %s", code, e)
        return "Sorry, I'm having trouble thinking right now. Please try again."
    except Exception as e:
        log.exception("Gemini error: %s", e)
        return "Sorry, I'm having trouble right now. Please try again."
