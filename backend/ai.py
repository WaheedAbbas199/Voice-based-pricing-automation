
"""Groq integration: transcribes audio and extracts order details."""

import json
import logging
import re

from .config import settings

log = logging.getLogger("voxprice.ai")

FIELDS = [
    "product", "category", "quantity", "unit", "location",
    "customer", "requirements", "delivery", "notes", "discount"
]

MIME = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "flac": "audio/flac",
    "aac": "audio/aac",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
}


class AIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _client():
    if not settings.GROQ_API_KEY:
        raise AIError(
            503,
            "Groq is not configured. Add GROQ_API_KEY to environment variables."
        )

    try:
        from openai import OpenAI
    except ImportError:
        raise AIError(
            500,
            "OpenAI SDK is missing. Install the openai package."
        )

    return OpenAI(
        api_key=settings.GROQ_API_KEY,
        base_url="https://api.groq.com/openai/v1"
    )


def _friendly(e: Exception) -> AIError:
    message = str(e).lower()

    log.error("Groq API call failed: %s", e)

    if "429" in message or "rate limit" in message or "quota" in message:
        return AIError(
            429,
            "Groq API rate limit exceeded. Please try again later."
        )

    if any(x in message for x in ["401", "403", "api key", "authentication"]):
        return AIError(
            502,
            "Groq rejected the API key. Check GROQ_API_KEY."
        )

    if "404" in message or "model_not_found" in message:
        return AIError(
            502,
            "Groq model not found. Check the configured model name."
        )

    return AIError(
        502,
        "Groq request failed. Check server logs for details."
    )


def _num(v, default=0.0):
    try:
        return (
            float(re.sub(r"[^\d.\-]", "", str(v)))
            if not isinstance(v, (int, float))
            else float(v)
        )
    except Exception:
        return default


def _clean(raw: str) -> dict:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)

    try:
        data = json.loads(raw)
    except Exception:
        match = re.search(r"\{.*\}", raw, re.S)

        if not match:
            raise AIError(502, "The AI returned an unreadable answer.")

        try:
            data = json.loads(match.group(0))
        except Exception:
            raise AIError(502, "The AI returned invalid JSON.")

    extracted = data.get("extracted") or {}
    confidence = data.get("confidence") or {}

    output = {key: extracted.get(key, "") for key in FIELDS}

    output["quantity"] = _num(output["quantity"])
    output["discount"] = max(
        0.0, min(100.0, _num(output["discount"]))
    )

    for key in FIELDS:
        if key not in ("quantity", "discount"):
            output[key] = str(output[key] or "")[:500]

    scores = {
        key: max(0.0, min(1.0, _num(confidence.get(key), 0.5)))
        for key in FIELDS
        if key != "discount"
    }

    return {
        "transcript": str(data.get("transcript", ""))[:5000],
        "extracted": output,
        "confidence": scores
    }


def extract(audio: bytes, filename: str, catalog_names: list[str], cfg: dict) -> dict:
    client = _client()

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "wav"
    mime = MIME.get(ext, "audio/wav")

    try:
        # Step 1: Convert audio into text using Groq Whisper
        transcription = client.audio.transcriptions.create(
            model=settings.GROQ_WHISPER_MODEL,
            file=(filename, audio, mime),
            response_format="text"
        )

        transcript = (
            transcription.text
            if hasattr(transcription, "text")
            else str(transcription)
        ).strip()

        if not transcript:
            raise AIError(
                502,
                "No speech detected. Please upload a clear audio recording."
            )

        # Step 2: Extract order information using Groq LLM
        prompt = (cfg.get("prompt") or "").replace(
            "{catalog}",
            ", ".join(catalog_names) or "(empty)"
        )

        prompt += """

IMPORTANT:
The audio has already been transcribed.
Use the transcript provided by the user message.
Do not invent or translate information.
Copy the transcript into the transcript field.
Return ONLY valid JSON with the required extracted fields
and confidence scores.
"""

        response = client.chat.completions.create(
            model=settings.GROQ_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": prompt
                },
                {
                    "role": "user",
                    "content": f"Customer audio transcript:\n{transcript}"
                }
            ],
            temperature=float(cfg.get("temperature", 0.1))
        )

        result = response.choices[0].message.content or ""

        if not result.strip():
            raise AIError(502, "Groq returned an empty response.")

        cleaned = _clean(result)

        # Keep the original Whisper transcription
        cleaned["transcript"] = transcript[:5000]

        return cleaned

    except AIError:
        raise
    except Exception as e:
        raise _friendly(e)


def ping(cfg: dict) -> str:
    client = _client()

    try:
        response = client.chat.completions.create(
            model=settings.GROQ_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": "Reply with the single word: OK"
                }
            ],
            temperature=0
        )

        return (
            response.choices[0].message.content or ""
        ).strip()[:80]

    except Exception as e:
        raise _friendly(e)
