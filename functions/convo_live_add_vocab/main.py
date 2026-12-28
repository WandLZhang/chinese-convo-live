"""
convo_live_add_vocab — authenticated endpoint to save a Chinese vocab word, its original sentence,
and its source page/video into Firestore `vocabulary` and schedule it immediately at the front of
the Anki learning queue (`state: "learning", step: 0, nextReview<Lang> = now`).

Auth: requires `Authorization: Bearer <token>` verified in constant time against GCP Secret Manager
secret `convo-live-extension-token` (or EXTENSION_TOKEN env override for local testing).
"""
from datetime import datetime, timezone
import hmac
import json
import logging
import os
import traceback

import functions_framework
from flask import jsonify
import google.auth
from google.cloud import firestore, secretmanager
from google.protobuf.timestamp_pb2 import Timestamp
import opencc

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setLevel(logging.INFO)
    logger.addHandler(_handler)
logger.propagate = False

CORS = {"Access-Control-Allow-Origin": "*"}
ALLOWED_LANGUAGES = ("mandarin", "cantonese")
SECRET_NAME = os.getenv("EXTENSION_TOKEN_SECRET", "convo-live-extension-token")
STARTING_EASE = 2.5

_t2s = opencc.OpenCC("t2s")
_db = None
_sm = None
_cached_token = None
_cached_project = None


def _project_id() -> str:
    global _cached_project
    if _cached_project:
        return _cached_project
    env_proj = os.getenv("PROJECT_ID", "").strip()
    if env_proj:
        _cached_project = env_proj
        return _cached_project
    _, adc_proj = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    _cached_project = adc_proj
    return _cached_project


def get_db():
    global _db
    if _db is None:
        _db = firestore.Client(project=_project_id())
    return _db


def _expected_token() -> str:
    global _sm, _cached_token
    if _cached_token:
        return _cached_token
    env_tok = os.getenv("EXTENSION_TOKEN", "").strip()
    if env_tok:
        _cached_token = env_tok
        return _cached_token
    if _sm is None:
        _sm = secretmanager.SecretManagerServiceClient()
    name = f"projects/{_project_id()}/secrets/{SECRET_NAME}/versions/latest"
    resp = _sm.access_secret_version(name=name)
    _cached_token = resp.payload.data.decode("utf-8").strip()
    return _cached_token


def verify_bearer(auth_header: str, expected: str) -> bool:
    if not auth_header or not expected:
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ts(dt: datetime) -> dict:
    t = Timestamp()
    t.FromDatetime(dt)
    return {"seconds": t.seconds, "nanoseconds": t.nanos}


def learning_card(existing: dict | None) -> dict:
    """Put a word into Anki learning step 0 so it jumps ahead of review and unreviewed words."""
    base = (
        dict(existing)
        if isinstance(existing, dict)
        else {"state": "new", "step": 0, "ivl": 0, "ease": STARTING_EASE, "reps": 0, "lapses": 0}
    )
    base.pop("legacy", None)
    base.update({"state": "learning", "step": 0})
    return base


def normalize_word(word: str) -> str:
    return _t2s.convert(word.strip())


def upsert_vocab(db_client, payload: dict, now: datetime) -> dict:
    raw_word = str(payload.get("word") or "").strip()
    language = str(payload.get("language") or "").strip().lower()
    if not raw_word or len(raw_word) > 32:
        raise ValueError("word is required (1-32 chars)")
    if language not in ALLOWED_LANGUAGES:
        raise ValueError("language must be 'mandarin' or 'cantonese'")

    simplified = normalize_word(raw_word)
    sentence = str(payload.get("sentence") or "").strip()[:500]
    translation = str(payload.get("translation") or "").strip()[:500]
    source_url = str(payload.get("sourceUrl") or "").strip()[:1000]
    source_title = str(payload.get("sourceTitle") or "").strip()[:300]

    cap = language.capitalize()
    next_review_field = f"nextReview{cap}"
    srs_field = f"srs{cap}"
    mastered_field = f"mastered_{language}"
    source_field = f"source{cap}"

    source_entry = {
        "sentence": sentence,
        "translation": translation,
        "url": source_url,
        "title": source_title,
        "savedAt": now,
    }

    vocab_col = db_client.collection("vocabulary")
    existing_snap = next(vocab_col.where("simplified", "==", simplified).limit(1).stream(), None)

    if existing_snap is not None:
        existing_data = existing_snap.to_dict() or {}
        update = {
            next_review_field: now,
            srs_field: learning_card(existing_data.get(srs_field)),
            mastered_field: False,
        }
        if sentence:
            update[language] = sentence
            update[source_field] = source_entry
        elif source_url or source_title or translation:
            prev_src = dict(existing_data.get(source_field) or {})
            prev_src.update({k: v for k, v in source_entry.items() if v})
            update[source_field] = prev_src
        vocab_col.document(existing_snap.id).update(update)
        return {
            "success": True,
            "id": existing_snap.id,
            "simplified": simplified,
            "language": language,
            "created": False,
            "nextReview": _ts(now),
        }

    doc_ref = vocab_col.document()
    new_doc = {
        "simplified": simplified,
        "mandarin": sentence if language == "mandarin" else "",
        "cantonese": sentence if language == "cantonese" else "",
        "timestamp": now,
        next_review_field: now,
        srs_field: learning_card(None),
        mastered_field: False,
    }
    if sentence or source_url or source_title or translation:
        new_doc[source_field] = source_entry
    doc_ref.set(new_doc)
    return {
        "success": True,
        "id": doc_ref.id,
        "simplified": simplified,
        "language": language,
        "created": True,
        "nextReview": _ts(now),
    }


@functions_framework.http
def convo_live_add_vocab(request):
    if request.method == "OPTIONS":
        return (
            "",
            204,
            {
                **CORS,
                "Access-Control-Allow-Methods": "POST",
                "Access-Control-Allow-Headers": "Content-Type, Authorization",
                "Access-Control-Max-Age": "3600",
            },
        )

    try:
        expected = _expected_token()
    except Exception as e:
        logger.error(f"failed loading extension token secret: {e}\n{traceback.format_exc()}")
        return (jsonify({"error": "server auth config unavailable"}), 500, CORS)

    if not verify_bearer(request.headers.get("Authorization", ""), expected):
        logger.warning("convo_live_add_vocab: unauthorized request rejected")
        return (jsonify({"error": "unauthorized"}), 401, CORS)

    try:
        payload = request.get_json(silent=True) or {}
        logger.info(f"convo_live_add_vocab request: {json.dumps(payload, ensure_ascii=False)}")
        result = upsert_vocab(get_db(), payload, _utcnow())
        logger.info(f"convo_live_add_vocab response: {json.dumps(result, ensure_ascii=False)}")
        return (jsonify(result), 200, CORS)
    except ValueError as e:
        logger.warning(f"convo_live_add_vocab bad request: {e}")
        return (jsonify({"error": str(e)}), 400, CORS)
    except Exception as e:
        logger.error(f"convo_live_add_vocab error: {e}\n{traceback.format_exc()}")
        return (jsonify({"error": str(e)}), 500, CORS)
