"""
convo_live_transcribe — transcribe a recorded spoken reply into Chinese text.

Powers the in-app mic button in ChatInput. Model: Gemini Transcribe 1 (`gemini-transcribe-1`, GA)
on Vertex AI (`us` multi-region). Benchmark-selected in language-benchmarks/tasks/speech-to-text
on 59 real HK Cantonese podcast clips (怪獸冰室): 4.441/5 meaning vs 4.119 for SenseVoice
(+0.322, 20W-8L, t=+2.34), native HK Traditional characters (no OpenCC `系` bug), clean English
proper-noun code-switching, and direct browser `audio/webm` input (no ffmpeg or warm 2 GiB model
container needed).

Intentionally does NOT pass `targetWord` into `customVocabulary`: biasing on the graded target
word risks false inserts that could wrongly satisfy `meaningful_usage` downstream.
"""
import base64
import logging
import os
import time
import traceback

import google.auth
import google.auth.transport.requests
import requests
from flask import Flask, jsonify, request

# Explicit INFO handler: a bare logging.basicConfig can be silently disabled by an earlier library
# import, which once hid a truncation bug for days (fixed in 8dcf1bd). Do not rely on basicConfig.
logger = logging.getLogger("transcribe")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    logger.addHandler(_h)
logger.propagate = False

MODEL = os.getenv("TRANSCRIBE_MODEL", "gemini-transcribe-1")
LOCATION = os.getenv("TRANSCRIBE_LOCATION", "us")  # Supported multi-regions: "us" or "eu"
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # a spoken reply is a few seconds; generous ceiling

LANG_CODES = {
    "cantonese": ["yue-Hant-HK", "en-US"],
    "mandarin": ["cmn-Hans-CN", "en-US"],
}

_creds, _default_project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
PROJECT_ID = os.getenv("PROJECT_ID") or _default_project

app = Flask(__name__)
CORS = {"Access-Control-Allow-Origin": "*"}


def _access_token() -> str:
    if not _creds.valid or not _creds.token:
        _creds.refresh(google.auth.transport.requests.Request())
    return _creds.token


def _normalize_mime(raw_mime: str) -> str:
    """Strip codec parameters (e.g. 'audio/webm;codecs=opus' -> 'audio/webm')."""
    base = (raw_mime or "audio/webm").split(";")[0].strip().lower()
    return base or "audio/webm"


def _call_transcribe(audio_b64: str, mime: str, language: str) -> tuple[str, float, dict]:
    lcodes = LANG_CODES.get(language, LANG_CODES["cantonese"])
    url = (
        f"https://aiplatform.{LOCATION}.rep.googleapis.com/v1/projects/{PROJECT_ID}"
        f"/locations/{LOCATION}/publishers/google/models/{MODEL}:generateContent"
    )
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"inlineData": {"mimeType": mime, "data": audio_b64}}],
            }
        ],
        "generationConfig": {
            "audioTranscriptionConfig": {
                "languageCodes": lcodes,
            }
        },
    }
    headers = {
        "Authorization": f"Bearer {_access_token()}",
        "Content-Type": "application/json",
    }
    t0 = time.monotonic()
    resp = requests.post(url, headers=headers, json=payload, timeout=90)
    elapsed = time.monotonic() - t0
    if resp.status_code != 200:
        raise RuntimeError(f"{MODEL} upstream {resp.status_code}: {resp.text[:500]}")
    body = resp.json()
    parts = (body.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts).strip()
    return text, elapsed, body.get("usageMetadata") or {}


@app.route("/", methods=["POST", "OPTIONS"])
def transcribe():
    if request.method == "OPTIONS":
        return (
            "",
            204,
            {
                **CORS,
                "Access-Control-Allow-Methods": "POST",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "3600",
            },
        )
    try:
        req = request.get_json(silent=True) or {}
        audio_b64 = req.get("audio") or ""
        raw_mime = req.get("mimeType", "audio/webm")
        language = (req.get("language") or "cantonese").lower()
        if not audio_b64:
            return (jsonify({"error": "audio required"}), 400, CORS)
        try:
            audio = base64.b64decode(audio_b64)
        except Exception:  # noqa: BLE001
            return (jsonify({"error": "audio must be base64"}), 400, CORS)
        if len(audio) > MAX_AUDIO_BYTES:
            return (jsonify({"error": "audio too large"}), 413, CORS)
        if not audio:
            logger.info(f"empty audio payload (language={language}, mime={raw_mime})")
            return (jsonify({"text": ""}), 200, CORS)

        mime = _normalize_mime(raw_mime)
        logger.info(
            f"request payload: model={MODEL} location={LOCATION} project={PROJECT_ID} "
            f"language={language} mime={mime} raw_mime={raw_mime} bytes={len(audio)}"
        )

        text, elapsed, usage = _call_transcribe(audio_b64, mime, language)
        logger.info(
            f"response: model={MODEL} elapsed={elapsed:.2f}s usage={usage} TRANSCRIPT={text!r}"
        )
        return (jsonify({"text": text}), 200, CORS)
    except RuntimeError as e:
        logger.error(f"upstream error: {e}")
        return (jsonify({"error": str(e)}), 502, CORS)
    except Exception as e:  # noqa: BLE001
        logger.error(f"error ({MODEL}): {e}\n{traceback.format_exc()}")
        return (jsonify({"error": f"{MODEL}: {e}"}), 500, CORS)


@app.route("/health", methods=["GET"])
def health():
    return ("ok", 200)
