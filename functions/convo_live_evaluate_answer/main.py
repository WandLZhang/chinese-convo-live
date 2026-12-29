import functions_framework
from flask import jsonify, request
from google.cloud import firestore, secretmanager
import google.auth
import google.auth.transport.requests
import hmac
import opencc
import requests
import os
from datetime import datetime, timezone
import json
import time
from google.protobuf.timestamp_pb2 import Timestamp

import srs

# Initialize clients
db = firestore.Client()
_sm = None
_cached_ext_token = None
_t2s = opencc.OpenCC("t2s")
EXTENSION_TOKEN_SECRET = os.getenv("EXTENSION_TOKEN_SECRET", "convo-live-extension-token")
ALLOWED_LANGUAGES = ("mandarin", "cantonese")
VOCAB_CACHE_TTL_SEC = 300
_vocab_cache = {}  # id(db_client) -> {"at": float, "by_word": dict[str, str]}

# --- Grading & near-match LLM: Gemini Helium (GA 2026-12-18, Vertex OpenAI-compatible endpoint) at
# reasoning_effort="minimal" (~1.0s per call). Supports minimal thinking, sharper Cantonese/Mandarin
# judgment than 3.5 Flash-Lite, and generous max_tokens ceiling (unused ceiling costs $0). ---
_creds, _adc_project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
LLM_PROJECT = os.getenv('PROJECT_ID') or _adc_project  # deploy project; no hardcoded id
GRADE_MODEL = "google/gemini-helium"
GRADE_REASONING_EFFORT = "minimal"
_LLM_URL = (f"https://aiplatform.googleapis.com/v1/projects/{LLM_PROJECT}"
             "/locations/global/endpoints/openapi/chat/completions")


def _llm_grade(system_prompt: str, user_content: str) -> dict:
    """Force a JSON grading object from GRADE_MODEL (OpenAI-compatible Vertex endpoint)."""
    _creds.refresh(google.auth.transport.requests.Request())
    resp = requests.post(_LLM_URL, timeout=60,
        headers={"Authorization": f"Bearer {_creds.token}", "Content-Type": "application/json"},
        json={"model": GRADE_MODEL, "reasoning_effort": GRADE_REASONING_EFFORT,
              "temperature": 0, "max_tokens": 1024,
              "response_format": {"type": "json_object"},
              "messages": [{"role": "system", "content": system_prompt},
                           {"role": "user", "content": user_content}]})
    if resp.status_code != 200:
        raise RuntimeError(f"{GRADE_MODEL} returned {resp.status_code}: {resp.text}")
    return json.loads(resp.json()["choices"][0]["message"]["content"])

def grade_answer(user_answer: str, vocab_word: str, language: str, vocab_entry: dict, generated_question: str = None, requires_alternative: bool = False, target_word: str = None) -> dict:
    """Use GRADE_MODEL to evaluate the answer and provide feedback.

    Args:
        requires_alternative: from generate_question — whether a colloquial alternative was used
        target_word: from generate_question — the actual word used in the question
    """
    
    print(f"\n=== Evaluation Request ===")
    print(f"Language: {language}")
    print(f"Vocabulary Word: {vocab_word}")
    print(f"User Answer: {user_answer}")
    print(f"Requires Alternative (from generate_vocab_question): {requires_alternative}")
    print(f"Target Word (from generate_vocab_question): {target_word}")
    
    # The client always sends target_word (derived from the precomputed `alt`, or the word itself);
    # default to the word defensively so the prompt never references a None target.
    target_word = target_word or vocab_word
    
    # Use generated question if provided, otherwise fall back to entry
    question = generated_question if generated_question else vocab_entry.get(language.lower(), '')
    
    system_prompt = f"""You are a relaxed {language} conversation partner grading a learner's spoken reply
to this question: "{question}". Grade it like a friendly chat, NOT an exam.

A reply is GOOD as long as ALL of these hold:
  - it uses the target word/expression '{target_word}' correctly and meaningfully;
  - the grammar is okay (a native speaker would understand it and find it natural enough);
  - it is at least loosely related to the topic.
It does NOT need to fully or directly answer the question — a related, grammatical reply that uses the
word is exactly what a normal conversation is. Don't penalize short, casual, or tangential replies, and
never require the reply to "answer" anything.

Return ONLY a JSON object with these fields:
{{
  "fluent": <boolean>,           // true if the GRAMMAR is okay (no real grammatical errors)
  "meaningful_usage": <boolean>, // true if '{target_word}' is used correctly and meaningfully
  "improved_answer": <string>,   // a NATURAL reply a real person would actually say in this chat, using
                                 // '{target_word}'. Make it sound like real speech — do NOT restate or
                                 // echo the question back.
  "feedback": <string>           // Priority: (1) if '{target_word}' is missing or misused, briefly tell
                                 // them to work it in; else (2) if there is a GRAMMAR MISTAKE, give ONE
                                 // short, specific English correction naming what's wrong and the fix
                                 // (this is the pedagogical point); else (3) a brief encouraging note
                                 // (<=8 words). English only, one sentence, no markdown. Do NOT nag
                                 // about "not answering the question" or length.
}}
{f"Cantonese note: '{target_word}' is the spoken form to check — judge natural expression of the meaning." if requires_alternative else ""}"""

    user_content = (f'Question asked: "{question}"\n'
                    f"Target word the reply should use: {target_word}\n"
                    f'Learner\'s reply: "{user_answer}"\n\nGrade it now. JSON only.')
    try:
        print(f"\n=== Sending grading request to {GRADE_MODEL} ===")
        evaluation = _llm_grade(system_prompt, user_content)
        print("\n=== Parsed Evaluation ===")
        print(json.dumps(evaluation, indent=2, ensure_ascii=False))
        return evaluation
    except Exception as e:
        print(f"\n=== Evaluation Error ===")
        print(f"Error: {str(e)}")
        raise

BUTTONS = (srs.AGAIN, srs.HARD, srs.GOOD, srs.EASY)


def _ts(dt: datetime) -> dict:
    t = Timestamp()
    t.FromDatetime(dt)
    return {'seconds': t.seconds, 'nanoseconds': t.nanos}


def current_card(raw: dict, language: str) -> dict:
    """The word's SRS card for this language: stored, legacy (scheduled by the old fixed-interval
    code, so a due time but no card), or new."""
    card = raw.get(f'srs{language.capitalize()}')
    if isinstance(card, dict):
        return card
    if raw.get(f'nextReview{language.capitalize()}') is not None:
        return srs.legacy_card()
    return srs.new_card()


@functions_framework.http
def evaluate_answer(request):
    print("\n====== New Evaluation Request ======")
    
    # CORS headers
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    headers = {'Access-Control-Allow-Origin': '*'}

    try:
        request_json = request.get_json()
        print("\n=== Request Parameters ===")
        print(f"Request JSON: {json.dumps(request_json, indent=2)}")
        
        doc_id = request_json.get('docId')
        language = request_json.get('language')
        user_answer = request_json.get('answer')
        had_difficulty = request_json.get('hadDifficulty', False)
        
        # Get the vocabulary document
        print("\n=== Fetching Vocabulary Document ===")
        doc_ref = db.collection('vocabulary').document(doc_id)
        doc = doc_ref.get()
        if not doc.exists:
            print(f"Document not found: {doc_id}")
            return (jsonify({'error': 'Document not found'}), 404, headers)
        
        raw = doc.to_dict()
        next_review_field = f'nextReview{language.capitalize()}'
        srs_field = f'srs{language.capitalize()}'
        due_before = raw.get(next_review_field)  # aware UTC datetime, or None
        card = current_card(raw, language)

        # The Anki buttons under the sentence. `preview` returns the due time each of the four would
        # give the word now, for the labels; `grade` applies one, the same way an LLM-graded reply is
        # scheduled, with no reply to grade. They live here because this function stays warm.
        button = request_json.get('grade')
        if request_json.get('preview') or button is not None:
            now = datetime.now(timezone.utc)
            if request_json.get('preview'):
                options = {g: _ts(srs.schedule(card, g, now, due_before)[1]) for g in BUTTONS}
                print(json.dumps({'preview': options, 'card': card, 'due_before': due_before},
                                 default=str, ensure_ascii=False))
                return (jsonify({'success': True, 'options': options, 'serverNow': _ts(now)}), 200, headers)
            if button not in BUTTONS:
                return (jsonify({'error': f'grade must be one of {", ".join(BUTTONS)}'}), 400, headers)
            new_card, next_review = srs.schedule(card, button, now, due_before)
            print("\n=== Scheduling (button) ===")
            print(json.dumps({'grade': button, 'due_before': due_before, 'card_before': card,
                              'card_after': new_card, 'next_review': next_review},
                             indent=2, default=str, ensure_ascii=False))
            doc_ref.update({next_review_field: next_review, srs_field: new_card})
            return (jsonify({'success': True, 'grade': button, 'nextReview': _ts(next_review), 'serverNow': _ts(now)}), 200, headers)

        vocab_data = dict(raw)
        # Convert Firestore timestamps to ISO format strings
        timestamp_fields = ['timestamp', 'nextReviewMandarin', 'nextReviewCantonese']
        for field in timestamp_fields:
            if field in vocab_data and vocab_data[field]:
                vocab_data[field] = vocab_data[field].isoformat() if hasattr(vocab_data[field], 'isoformat') else None
        # default=str: the srs maps hold a datetime (`last`) that json can't encode on its own.
        print(f"Vocabulary Data: {json.dumps(vocab_data, indent=2, default=str, ensure_ascii=False)}")
        
        # Get the generated question and new parameters from the request
        generated_question = request_json.get('generatedQuestion')
        requires_alternative = request_json.get('requiresAlternative', False)  # NEW: from generate_vocab_question
        target_word = request_json.get('targetWord')  # NEW: from generate_vocab_question
        
        print(f"\n=== Values from generate_vocab_question ===")
        print(f"requiresAlternative: {requires_alternative}")
        print(f"targetWord: {target_word}")
        
        # Evaluate the answer
        evaluation = grade_answer(
            user_answer,
            vocab_data['simplified'],
            language,
            vocab_data,
            generated_question,
            requires_alternative,  # NEW: pass through
            target_word  # NEW: pass through
        )
        
        # Schedule it the way Anki would (srs.py: SM-2, default deck options).
        now = datetime.now(timezone.utc)
        grade = srs.grade_from(evaluation, had_difficulty)
        new_card, next_review = srs.schedule(card, grade, now, due_before)
        print("\n=== Scheduling ===")
        print(json.dumps({'grade': grade, 'had_difficulty': had_difficulty, 'due_before': due_before,
                          'card_before': card, 'card_after': new_card, 'next_review': next_review},
                         indent=2, default=str, ensure_ascii=False))

        doc_ref.update({next_review_field: next_review, srs_field: new_card})

        timestamp = Timestamp()
        timestamp.FromDatetime(next_review)

        response = {
            'success': True,
            'evaluation': evaluation,
            'grade': grade,
            'nextReview': {
                'seconds': timestamp.seconds,
                'nanoseconds': timestamp.nanos
            },
        }
        
        return (jsonify(response), 200, headers)

    except Exception as e:
        print(f'\n=== Error Processing Request ===')
        print(f'Error: {str(e)}')
        print(f'Error Type: {type(e).__name__}')
        import traceback
        print(f'Traceback:\n{traceback.format_exc()}')
        return (jsonify({'error': str(e)}), 500, headers)

def _expected_ext_token() -> str:
    global _sm, _cached_ext_token
    if _cached_ext_token:
        return _cached_ext_token
    env_tok = os.getenv("EXTENSION_TOKEN", "").strip()
    if env_tok:
        _cached_ext_token = env_tok
        return _cached_ext_token
    if _sm is None:
        _sm = secretmanager.SecretManagerServiceClient()
    name = f"projects/{LLM_PROJECT}/secrets/{EXTENSION_TOKEN_SECRET}/versions/latest"
    resp = _sm.access_secret_version(name=name)
    _cached_ext_token = resp.payload.data.decode("utf-8").strip()
    return _cached_ext_token


def verify_bearer(auth_header: str, expected: str) -> bool:
    if not auth_header or not expected:
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), expected)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_edit_distance_one(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] != longer[j]:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
        else:
            i += 1
            j += 1
    return True


def lexical_near_candidates(simplified: str, existing_words: list[str], limit: int = 30) -> list[str]:
    """Fast deterministic pass (<1ms) so substrings, overlaps, and 1-char typos are never missed."""
    subs, typos, overlaps = [], [], []
    seen = set()
    new_chars = set(simplified)
    for ex in existing_words:
        if not ex or ex == simplified or ex in seen:
            continue
        is_sub = (len(ex) >= 2 and ex in simplified) or (len(simplified) >= 2 and simplified in ex)
        if is_sub:
            seen.add(ex)
            subs.append(ex)
            continue
        is_typo = len(ex) >= 3 and len(simplified) >= 3 and _is_edit_distance_one(ex, simplified)
        if is_typo:
            seen.add(ex)
            typos.append(ex)
            continue
        is_overlap = len(ex) >= 2 and len(simplified) >= 2 and len(set(ex) & new_chars) >= 2
        if is_overlap:
            seen.add(ex)
            overlaps.append(ex)
    return (subs + typos + overlaps)[:limit]


def _load_vocab_index(db_client) -> dict[str, str]:
    key = id(db_client)
    now_m = time.monotonic()
    cached = _vocab_cache.get(key)
    if cached and (now_m - cached["at"]) < VOCAB_CACHE_TTL_SEC:
        return cached["by_word"]

    by_word = {}
    vocab_col = db_client.collection("vocabulary")
    stream = vocab_col.select(["simplified"]).stream()
    for snap in stream:
        data = snap.to_dict() or {}
        w = str(data.get("simplified") or "").strip()
        if w and w not in by_word:
            by_word[w] = snap.id
    _vocab_cache[key] = {"at": now_m, "by_word": by_word}
    return by_word


def _llm_near_matches(
    simplified: str,
    lex_candidates: list[str],
    existing_words: list[str],
    sentence: str = "",
    language: str = "",
) -> list[dict]:
    system_prompt = (
        "You check a learner's Chinese vocabulary list for near-duplicates before adding a new word or phrase. "
        "You receive NEW_WORD, optional CONTEXT, LEXICAL_CANDIDATES (overlapping entries already found in the list), "
        "and EXISTING_LIST (space-separated Simplified Chinese entries). "
        "Return up to 3 entries copied verbatim from EXISTING_LIST that are genuinely close to NEW_WORD: "
        "1) substring or morphological variants (e.g. 完备性 vs 完备, 暴饮 vs 暴饮暴食, 贪污腐败 vs 腐败), "
        "2) Cantonese/Mandarin equivalents or 1-character typos of the same expression, "
        "3) direct near-synonyms with almost the same meaning and usage. "
        "Exclude unrelated words that merely share a character or loose metaphorical overlap with a different meaning or domain (e.g. 中立 vs 对立, 量子纠缠 vs 缠绕). "
        "Return an empty list if nothing is genuinely close. "
        'Return JSON only: {"matches": [{"word": "<exact entry from EXISTING_LIST>", "reason": "<3-6 word English reason>"}]}'
    )
    user_lines = [f"NEW_WORD: {simplified}"]
    if language:
        user_lines.append(f"LANGUAGE: {language}")
    if sentence:
        user_lines.append(f"CONTEXT_SENTENCE: {sentence}")
    user_lines.append(f"LEXICAL_CANDIDATES: {json.dumps(lex_candidates, ensure_ascii=False)}")
    user_lines.append("EXISTING_LIST:\n" + " ".join(existing_words))
    user_content = "\n".join(user_lines)

    _creds.refresh(google.auth.transport.requests.Request())
    req_body = {
        "model": GRADE_MODEL,
        "reasoning_effort": GRADE_REASONING_EFFORT,
        "temperature": 0,
        "max_tokens": 1024,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    }
    print(f"near_match request ({GRADE_MODEL}): word={simplified} lex={lex_candidates} total_existing={len(existing_words)}")
    resp = requests.post(
        _LLM_URL,
        timeout=30,
        headers={"Authorization": f"Bearer {_creds.token}", "Content-Type": "application/json"},
        json=req_body,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"{GRADE_MODEL} returned {resp.status_code}: {resp.text}")
    raw_content = resp.json()["choices"][0]["message"]["content"]
    print(f"near_match response ({GRADE_MODEL}): {raw_content}")
    parsed = json.loads(raw_content)
    return parsed.get("matches") if isinstance(parsed, dict) and isinstance(parsed.get("matches"), list) else []


def find_near_matches(db_client, simplified: str, sentence: str = "", language: str = "") -> list[dict]:
    by_word = _load_vocab_index(db_client)
    existing_words = [w for w in by_word.keys() if w != simplified]
    if not existing_words:
        return []
    lex = lexical_near_candidates(simplified, existing_words)
    raw_matches = _llm_near_matches(simplified, lex, existing_words, sentence=sentence, language=language)
    out = []
    seen = set()
    for item in raw_matches:
        if not isinstance(item, dict):
            continue
        w = str(item.get("word") or "").strip()
        if not w or w == simplified or w in seen or w not in by_word:
            continue
        seen.add(w)
        reason = str(item.get("reason") or "").strip()[:80]
        out.append({"id": by_word[w], "simplified": w, "reason": reason})
        if len(out) >= 3:
            break
    return out


def _apply_existing_update(vocab_col, doc_id: str, existing_data: dict, language: str, now: datetime, source_entry: dict, sentence: str, translation: str, source_url: str, source_title: str) -> None:
    cap = language.capitalize()
    next_review_field = f"nextReview{cap}"
    srs_field = f"srs{cap}"
    mastered_field = f"mastered_{language}"
    source_field = f"source{cap}"

    existing_card = existing_data.get(srs_field)
    update = {
        next_review_field: now,
        srs_field: srs.learning_card(existing_card if isinstance(existing_card, dict) else None),
        mastered_field: False,
    }
    if sentence:
        update[language] = sentence
        update[source_field] = source_entry
    elif source_url or source_title or translation:
        prev_src = dict(existing_data.get(source_field) or {})
        prev_src.update({k: v for k, v in source_entry.items() if v})
        update[source_field] = prev_src
    vocab_col.document(doc_id).update(update)


def upsert_vocab(db_client, payload: dict, now: datetime) -> dict:
    raw_word = str(payload.get("word") or "").strip()
    language = str(payload.get("language") or "").strip().lower()
    target_doc_id = str(payload.get("targetDocId") or "").strip()
    force = bool(payload.get("force", False))

    if not target_doc_id and (not raw_word or len(raw_word) > 32):
        raise ValueError("word is required (1-32 chars)")
    if language not in ALLOWED_LANGUAGES:
        raise ValueError("language must be 'mandarin' or 'cantonese'")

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

    # 1. Explicit update of a chosen near-match document
    if target_doc_id:
        snap = vocab_col.document(target_doc_id).get()
        if not snap.exists:
            raise ValueError("target document not found")
        existing_data = snap.to_dict() or {}
        _apply_existing_update(
            vocab_col, snap.id, existing_data, language, now,
            source_entry, sentence, translation, source_url, source_title,
        )
        return {
            "success": True,
            "id": snap.id,
            "simplified": str(existing_data.get("simplified") or _t2s.convert(raw_word)),
            "language": language,
            "created": False,
            "updatedExisting": True,
            "nextReview": _ts(now),
        }

    simplified = _t2s.convert(raw_word)

    # 2. Exact match after Traditional -> Simplified normalization
    existing_snap = next(vocab_col.where("simplified", "==", simplified).limit(1).stream(), None)
    if existing_snap is not None:
        existing_data = existing_snap.to_dict() or {}
        _apply_existing_update(
            vocab_col, existing_snap.id, existing_data, language, now,
            source_entry, sentence, translation, source_url, source_title,
        )
        return {
            "success": True,
            "id": existing_snap.id,
            "simplified": simplified,
            "language": language,
            "created": False,
            "nextReview": _ts(now),
        }

    # 3. Near-match check before creating a new document (unless force=True)
    if not force:
        matches = find_near_matches(db_client, simplified, sentence=sentence, language=language)
        if matches:
            return {
                "success": True,
                "needsConfirm": True,
                "created": False,
                "simplified": simplified,
                "language": language,
                "matches": matches,
            }

    # 4. Create new document
    doc_ref = vocab_col.document()
    new_doc = {
        "simplified": simplified,
        "mandarin": sentence if language == "mandarin" else "",
        "cantonese": sentence if language == "cantonese" else "",
        "timestamp": now,
        next_review_field: now,
        srs_field: srs.learning_card(None),
        mastered_field: False,
    }
    if sentence or source_url or source_title or translation:
        new_doc[source_field] = source_entry
    doc_ref.set(new_doc)
    cached = _vocab_cache.get(id(db_client))
    if cached is not None:
        cached["by_word"][simplified] = doc_ref.id
    return {
        "success": True,
        "id": doc_ref.id,
        "simplified": simplified,
        "language": language,
        "created": True,
        "nextReview": _ts(now),
    }


@functions_framework.http
def update_review_time(request):
    """Update review time, or (when action == 'add_vocab') add/schedule a captured word with Bearer auth."""
    if request.method == 'OPTIONS':
        headers = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST',
            'Access-Control-Allow-Headers': 'Content-Type, Authorization',
            'Access-Control-Max-Age': '3600'
        }
        return ('', 204, headers)

    headers = {'Access-Control-Allow-Origin': '*'}

    try:
        request_json = request.get_json(silent=True) or {}
        if request_json.get('action') == 'add_vocab' or ('word' in request_json and 'docId' not in request_json):
            try:
                expected = _expected_ext_token()
            except Exception as e:
                print(f"add_vocab auth secret load failed: {e}")
                return (jsonify({'error': 'server auth config unavailable'}), 500, headers)
            if not verify_bearer(request.headers.get('Authorization', ''), expected):
                print("add_vocab: unauthorized request rejected")
                return (jsonify({'error': 'unauthorized'}), 401, headers)
            print(f"add_vocab request: {json.dumps(request_json, ensure_ascii=False)}")
            try:
                result = upsert_vocab(db, request_json, _utcnow())
            except ValueError as ve:
                print(f"add_vocab bad request: {ve}")
                return (jsonify({'error': str(ve)}), 400, headers)
            print(f"add_vocab response: {json.dumps(result, ensure_ascii=False)}")
            return (jsonify(result), 200, headers)

        print(f"Request JSON: {json.dumps(request_json, ensure_ascii=False)}")
        doc_id = request_json.get('docId')
        language = request_json.get('language')
        new_review_time = request_json.get('newReviewTime')
        learning = bool(request_json.get('learning', False))

        if not all([doc_id, language, new_review_time]):
            return (jsonify({'error': 'Missing required fields'}), 400, headers)

        # Parse the ISO string and preserve exact time. The client sends UTC without an offset.
        review_time = datetime.fromisoformat(new_review_time)
        if review_time.tzinfo is None:
            review_time = review_time.replace(tzinfo=timezone.utc)

        doc_ref = db.collection('vocabulary').document(doc_id)
        next_review_field = f'nextReview{language.capitalize()}'
        update = {next_review_field: review_time}
        # learning=True (drawer "Schedule" and "Unmark") puts the word into learning step 0, so it
        # comes up at the front of the queue when it falls due. Without it (the date picker) only the
        # due time changes, like Anki's "Set due date".
        if learning:
            srs_field = f'srs{language.capitalize()}'
            snap = doc_ref.get()
            existing = (snap.to_dict() or {}).get(srs_field) if snap.exists else None
            update[srs_field] = srs.learning_card(existing if isinstance(existing, dict) else None)
        print(f"Update: {json.dumps(update, default=str, ensure_ascii=False)}")
        doc_ref.update(update)

        # Convert datetime to Timestamp for response
        timestamp = Timestamp()
        timestamp.FromDatetime(review_time)
        print(f"\n=== Time Values ===")
        print(f"Input ISO string: {new_review_time}")
        print(f"Parsed datetime: {review_time}")
        print(f"Timestamp: seconds={timestamp.seconds}, nanos={timestamp.nanos}")
        
        return (jsonify({
            'success': True,
            'nextReview': {
                'seconds': timestamp.seconds,
                'nanoseconds': timestamp.nanos
            }
        }), 200, headers)

    except Exception as e:
        print(f'Error updating review time: {str(e)}')
        return (jsonify({'error': str(e)}), 500, headers)
