"""
Benchmark the GENERATION step — the sentence the learner actually reads every turn.

Uses the REAL production prompt (imported from the deployed function) with REAL vocab words and REAL
personal-context topics from Firestore, so this measures the app as it actually runs.

Quality is reference-free (there is no gold "correct sentence"), so an anonymized + comparative
two-family LLM-judge panel scores each candidate on:
  1. Word usage & register (colloquial Cantonese 口語 / spoken Mandarin)
  2. Grammar & naturalness
  3. Relevance & speaker attribution (don't put another person's event on the learner)
Latency is reported separately (p50/p95 TTFT + total — the sentence streams).

Run:
  PROJECT_ID=your-gcp-project python3 bench/bench_generation.py --n 16
"""
import argparse
import concurrent.futures
import json
import os
import random
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict

# Reuse the deployed function's prompt builder verbatim — no drift between bench and production.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "functions", "convo_live_generate_question"))
from main import build_prompt, has_target, MAX_TOKENS  # noqa: E402

PROJECT_ID = os.getenv("PROJECT_ID") or os.getenv("LLM_PROJECT") or "your-gcp-project"
CLAUDE_JUDGE_PROJECT = os.getenv("CLAUDE_JUDGE_PROJECT") or PROJECT_ID

CANDIDATES = [
    {"id": "claude-sonnet-5", "vertex_id": "claude-sonnet-5", "family": "claude"},
    {"id": "gemini-3.8-flash-low", "vertex_id": "gemini-3.8-flash", "family": "gemini", "thinking_level": "LOW"},
    {"id": "gemini-4-carbon-low", "vertex_id": "gemini-4-carbon", "family": "gemini", "thinking_level": "LOW"},
    {"id": "gemini-3.1-pro-b0", "vertex_id": "gemini-3.1-pro-preview", "family": "gemini", "thinking_budget": 0},
    {"id": "gemini-3-flash-min", "vertex_id": "gemini-3-flash-preview", "family": "gemini", "thinking_level": "MINIMAL"},
    {"id": "gemini-3-flash-b0", "vertex_id": "gemini-3-flash-preview", "family": "gemini", "thinking_budget": 0},
    {"id": "gemini-3.6-flash-b0", "vertex_id": "gemini-3.6-flash", "family": "gemini", "thinking_budget": 0},
    {"id": "gemini-3.6-flash-min", "vertex_id": "gemini-3.6-flash", "family": "gemini", "thinking_level": "MINIMAL"},
    {"id": "gemini-3.6-flash-low", "vertex_id": "gemini-3.6-flash", "family": "gemini", "thinking_level": "LOW"},
    {"id": "gemini-3.5-lite-min", "vertex_id": "gemini-3.5-flash-lite", "family": "gemini", "thinking_level": "MINIMAL"},
    {"id": "gemini-3.5-lite-low", "vertex_id": "gemini-3.5-flash-lite", "family": "gemini", "thinking_level": "LOW"},
    {"id": "gemini-4-hydrogen-low", "vertex_id": "gemini-4-hydrogen", "family": "gemini", "thinking_level": "LOW"},
    {"id": "gemini-4-neon-low", "vertex_id": "gemini-4-neon", "family": "gemini", "thinking_level": "LOW"},
]

JUDGES = [
    {"id": "neon-judge", "vertex_id": "gemini-4-neon", "family": "gemini", "thinking_level": "LOW"},
    {"id": "opus48-judge", "vertex_id": "claude-opus-4-8", "family": "claude", "project": CLAUDE_JUDGE_PROJECT},
]

RUBRIC = """You are judging short CHINESE PRACTICE SENTENCES written for a language learner.
Every candidate received the SAME production prompt: write ONE natural, colloquial sentence that
USES a target vocabulary word, in the given language, tied to a real message/topic from the
learner's chats.

Score each candidate 1-5 (5 best) on overall quality, judged on:
1. WORD USAGE & REGISTER (most important) — contains the exact target word, used accurately and in
   a register a real speaker uses for THAT word. Forcing a formal word clumsily or using a wrong
   sense is a major flaw.
2. NATURALNESS & AUTHENTICITY — sounds like a real native speaker talking out loud, not a
   translation or robotic copy-paste of the chat log. For Cantonese it MUST be authentic Hong Kong
   colloquial 口語 in Traditional characters (嘅/喺/唔/佢/啲/咗) with NO Mandarin-only words (e.g.
   雪糕 not 冰淇淋, 睇 not 看). For Mandarin, natural spoken Mandarin.
3. GRAMMAR & SPEAKER ATTRIBUTION — grammatical and respects who said/did what in the prompt (do
   NOT blame or attribute someone else's words/event to the learner).
4. RELEVANCE — plausibly connects to the chat topic without copying raw URLs or English boilerplate
   verbatim like a bot.
Cap at 1 if the target word is absent, the language/script is wrong, romanization leaked, or it is
empty/garbled.

Be discriminating — use the full 1-5 range. Return ONLY valid JSON:
{"scores":{"A":{"overall":n,"rationale":"<=12 words"},...},"best":"X"}"""

_TOKEN_CACHE = {"token": None, "at": 0.0}


def _token():
    now = time.monotonic()
    if not _TOKEN_CACHE["token"] or now - _TOKEN_CACHE["at"] > 1800:
        _TOKEN_CACHE["token"] = subprocess.check_output(
            ["gcloud", "auth", "print-access-token"], text=True
        ).strip()
        _TOKEN_CACHE["at"] = now
    return _TOKEN_CACHE["token"]


def _fs_val(v):
    if "stringValue" in v:
        return v["stringValue"]
    if "booleanValue" in v:
        return v["booleanValue"]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "timestampValue" in v:
        return v["timestampValue"]
    if "nullValue" in v:
        return None
    if "arrayValue" in v:
        return [_fs_val(x) for x in v["arrayValue"].get("values", [])]
    if "mapValue" in v:
        return {k: _fs_val(val) for k, val in v["mapValue"].get("fields", {}).items()}
    return None


def _fs_get(path):
    url = f"https://firestore.googleapis.com/v1/projects/{PROJECT_ID}/databases/(default)/documents/{path}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {_token()}", "x-goog-user-project": PROJECT_ID},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _quote_from_entry(d):
    msgs = d.get("messages")
    if isinstance(msgs, list) and msgs:
        norm = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            sent = m.get("sentAt") or m.get("sentDate") or ""
            norm.append({
                "sender": m.get("sender"),
                "to": m.get("to"),
                "text": m.get("text") or "",
                "sentDate": str(sent)[:10] if sent else None,
            })
        if norm:
            return {
                "source": d.get("source") or "signal",
                "chat": d.get("chat"),
                "partner": d.get("partner"),
                "title": d.get("title"),
                "sender": d.get("sender") or norm[-1].get("sender"),
                "sentDate": str(d.get("sentAt") or norm[-1].get("sentDate") or "")[:10] or None,
                "text": "\n".join(f"{m['sender']}: {m['text']}" for m in norm),
                "messages": norm,
            }
    if d.get("quote"):
        return {
            "source": d.get("source") or "signal",
            "chat": d.get("chat"),
            "sender": d.get("sender"),
            "to": d.get("to"),
            "sentDate": str(d.get("sentAt") or "")[:10] or None,
            "text": d.get("quote"),
            "preview": bool(d.get("preview")),
        }
    return None


def load_items(n):
    """Load real vocab words (balanced Mandarin/Cantonese, including Cantonese alt words) + real context topics."""
    vocab_docs = _fs_get("vocabulary?pageSize=250").get("documents", [])
    vocab = [{k: _fs_val(v) for k, v in doc.get("fields", {}).items()} for doc in vocab_docs]
    vocab = [v for v in vocab if v.get("simplified")]

    ctx_docs = _fs_get("context_entries?pageSize=80").get("documents", [])
    entries = [{k: _fs_val(v) for k, v in doc.get("fields", {}).items()} for doc in ctx_docs]
    quotes = [_quote_from_entry(e) for e in entries]
    quotes = [q for q in quotes if q and q.get("text")]

    rnd = random.Random(42)
    with_alt = [v for v in vocab if isinstance(v.get("alt"), str) and v["alt"].strip()]
    without_alt = [v for v in vocab if v not in with_alt]
    rnd.shuffle(with_alt)
    rnd.shuffle(without_alt)
    rnd.shuffle(quotes)

    items = []
    # Include up to 2 Cantonese alt words if available so both direct and alt paths are covered.
    alt_idx = 0
    plain_idx = 0
    for i in range(n):
        language = "cantonese" if i % 2 else "mandarin"
        if language == "cantonese" and alt_idx < min(2, len(with_alt)):
            v = with_alt[alt_idx]
            alt_idx += 1
        else:
            v = without_alt[plain_idx % len(without_alt)]
            plain_idx += 1
        alt = v.get("alt") if language == "cantonese" else None
        quote = quotes[i % len(quotes)]
        system, target = build_prompt(
            v["simplified"], alt, language, "", "", quote=quote, today="2026-12-13"
        )
        items.append({
            "word": v["simplified"],
            "alt": alt,
            "target": target,
            "language": language,
            "system": system,
            "nudge": "開始。" if language == "cantonese" else "开始。",
        })
    return items


def generate(model, system, nudge, max_tokens=MAX_TOKENS):
    """Streamed generation -> (text, ttft, total, thoughts_tokens, out_tokens)."""
    t0 = time.monotonic()
    ttft = None
    chunks = []
    thoughts = None
    out_tok = None

    if model["family"] == "claude":
        url = (
            f"https://aiplatform.googleapis.com/v1/projects/{PROJECT_ID}/locations/global/"
            f"publishers/anthropic/models/{model['vertex_id']}:streamRawPredict"
        )
        body = {
            "anthropic_version": "vertex-2023-10-16",
            "max_tokens": min(max_tokens, 1200),
            "system": system,
            "messages": [{"role": "user", "content": nudge}],
            "stream": True,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                ev = json.loads(payload)
                etype = ev.get("type")
                if etype == "content_block_delta":
                    delta = ev.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        if ttft is None:
                            ttft = time.monotonic() - t0
                        chunks.append(delta["text"])
                elif etype == "message_delta":
                    out_tok = (ev.get("usage") or {}).get("output_tokens")
    else:
        url = (
            f"https://aiplatform.googleapis.com/v1/projects/{PROJECT_ID}/locations/global/"
            f"publishers/google/models/{model['vertex_id']}:streamGenerateContent?alt=sse"
        )
        gen_cfg = {"maxOutputTokens": max_tokens}
        if model.get("thinking_level"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": model["thinking_level"]}
        elif "thinking_budget" in model:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": model["thinking_budget"]}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": nudge}]}],
            "generationConfig": gen_cfg,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                obj = json.loads(payload)
                um = obj.get("usageMetadata") or {}
                if "thoughtsTokenCount" in um:
                    thoughts = um["thoughtsTokenCount"]
                if "candidatesTokenCount" in um:
                    out_tok = um["candidatesTokenCount"]
                for cand in obj.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        if not part.get("thought") and part.get("text"):
                            if ttft is None:
                                ttft = time.monotonic() - t0
                            chunks.append(part["text"])

    total = time.monotonic() - t0
    return "".join(chunks).strip(), ttft, total, thoughts, out_tok


def judge_group(judge, item, outputs):
    """Anonymized + comparative: all candidates for one item, shuffled, scored together."""
    order = list(outputs.items())
    random.Random(hash((item["word"], item["language"], judge["id"])) & 0xFFFFFFFF).shuffle(order)
    labels = [chr(ord("A") + i) for i in range(len(order))]
    blocks = "\n\n".join(
        f"### Candidate {lab}\n{txt or '(no output)'}" for lab, (_, txt) in zip(labels, order)
    )
    user = (
        f"Language: {item['language']}\nTarget word: {item['target']}\n"
        f"Production prompt given to every candidate:\n{item['system']}\n\n"
        f"{blocks}\n\nGrade every candidate now. JSON only."
    )

    jproj = judge.get("project") or PROJECT_ID
    if judge["family"] == "claude":
        url = (
            f"https://aiplatform.googleapis.com/v1/projects/{jproj}/locations/global/"
            f"publishers/anthropic/models/{judge['vertex_id']}:rawPredict"
        )
        body = {
            "anthropic_version": "vertex-2023-10-16",
            "max_tokens": 2000,
            "system": RUBRIC,
            "messages": [{"role": "user", "content": user}],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        txt = "".join(b.get("text", "") for b in raw.get("content", []) if b.get("type") == "text")
    else:
        url = (
            f"https://aiplatform.googleapis.com/v1/projects/{PROJECT_ID}/locations/global/"
            f"publishers/google/models/{judge['vertex_id']}:generateContent"
        )
        gen_cfg = {"maxOutputTokens": 4096, "temperature": 0}
        if judge.get("thinking_level"):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": judge["thinking_level"]}
        body = {
            "systemInstruction": {"parts": [{"text": RUBRIC}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": gen_cfg,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        cand = (raw.get("candidates") or [{}])[0]
        txt = "".join(
            p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought")
        )

    a, b = txt.find("{"), txt.rfind("}")
    parsed = json.loads(txt[a:b + 1])
    scores = parsed.get("scores", {})
    best = parsed.get("best")
    out = {}
    for lab, (mid, _) in zip(labels, order):
        sc = scores.get(lab) or {}
        out[mid] = {
            "overall": sc.get("overall"),
            "rationale": sc.get("rationale", ""),
            "is_best": lab == best,
        }
    return out


def pct(vals, p):
    if not vals:
        return float("nan")
    s = sorted(vals)
    idx = min(len(s) - 1, int(round((len(s) - 1) * p)))
    return s[idx]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=16)
    ap.add_argument("--models", default="", help="comma list of candidate ids (default: all)")
    ap.add_argument("--no-judge", action="store_true", help="skip judge scoring (speed only)")
    ap.add_argument("--out", default="bench/results/generation_models.jsonl")
    args = ap.parse_args()

    global CANDIDATES
    if args.models:
        want = {m.strip() for m in args.models.split(",")}
        CANDIDATES = [c for c in CANDIDATES if c["id"] in want]

    items = load_items(args.n)
    print(
        f"{len(items)} items (project={PROJECT_ID}) | candidates: {[c['id'] for c in CANDIDATES]}"
        f" | judges: {[] if args.no_judge else [j['id'] for j in JUDGES]}\n",
        flush=True,
    )
    os.makedirs(os.path.dirname(args.out), exist_ok=True)

    stats = defaultdict(lambda: {
        "ttft": [], "total": [], "thoughts": [], "ok": 0, "hit": 0,
        "q_all": [], "q_canto": [], "q_mand": [], "wins": 0,
    })

    def run_candidate(c, item):
        cid = c["id"]
        try:
            text, ttft, total, thoughts, out_tok = generate(c, item["system"], item["nudge"])
            hit = has_target(text, item["target"])
            return cid, text, {"ttft": ttft, "total": total, "thoughts": thoughts, "out": out_tok, "hit": hit}
        except Exception as e:  # noqa: BLE001
            err_s = str(e)
            if isinstance(e, urllib.error.HTTPError):
                err_s = f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:140]}"
            return cid, "", {"error": err_s}

    def run_item(idx, item):
        outputs = {}
        timings = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(CANDIDATES)) as pool:
            futs = [pool.submit(run_candidate, c, item) for c in CANDIDATES]
            for fut in concurrent.futures.as_completed(futs):
                cid, text, tm = fut.result()
                outputs[cid] = text
                timings[cid] = tm
        verdicts = {}
        if not args.no_judge:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(JUDGES)) as pool:
                jfuts = {pool.submit(judge_group, j, item, outputs): j["id"] for j in JUDGES}
                for fut in concurrent.futures.as_completed(jfuts):
                    jid = jfuts[fut]
                    try:
                        verdicts[jid] = fut.result()
                    except Exception as e:  # noqa: BLE001
                        err_s = str(e)
                        if isinstance(e, urllib.error.HTTPError):
                            err_s = f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')[:140]}"
                        print(f"    [{idx:2d}] judge {jid} failed: {err_s[:100]}", flush=True)
        return idx, item, outputs, timings, verdicts

    # Pre-warm gcloud token before fanning out threads.
    _token()
    with open(args.out, "w", encoding="utf-8") as f:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as outer:
            futs = [outer.submit(run_item, idx, item) for idx, item in enumerate(items, 1)]
            for fut in concurrent.futures.as_completed(futs):
                idx, item, outputs, timings, verdicts = fut.result()
                for c in CANDIDATES:
                    cid = c["id"]
                    text = outputs[cid]
                    tm = timings[cid]
                    if "error" in tm:
                        print(f"[{idx:2d}/{len(items)}] {item['language'][:3]} {item['target']:6s} {cid:22s} ERROR {tm['error'][:80]}", flush=True)
                        continue
                    s = stats[cid]
                    if tm["ttft"] is not None:
                        s["ttft"].append(tm["ttft"])
                    s["total"].append(tm["total"])
                    if tm["thoughts"] is not None:
                        s["thoughts"].append(tm["thoughts"])
                    if text:
                        s["ok"] += 1
                    if tm["hit"]:
                        s["hit"] += 1
                    print(
                        f"[{idx:2d}/{len(items)}] {item['language'][:3]} {item['target']:6s} {cid:22s} "
                        f"ttft={(tm['ttft'] or -1):5.2f}s tot={tm['total']:5.2f}s hit={'Y' if tm['hit'] else 'N'} {text[:52]}",
                        flush=True,
                    )
                for mid in outputs:
                    vals = [
                        v[mid]["overall"] for v in verdicts.values()
                        if isinstance(v.get(mid, {}).get("overall"), (int, float))
                    ]
                    if vals:
                        mean_v = statistics.mean(vals)
                        stats[mid]["q_all"].append(mean_v)
                        if item["language"] == "cantonese":
                            stats[mid]["q_canto"].append(mean_v)
                        else:
                            stats[mid]["q_mand"].append(mean_v)
                    stats[mid]["wins"] += sum(1 for v in verdicts.values() if v.get(mid, {}).get("is_best"))

                f.write(json.dumps({
                    "item": {k: item[k] for k in ("word", "alt", "target", "language")},
                    "outputs": outputs,
                    "timings": timings,
                    "verdicts": verdicts,
                }, ensure_ascii=False) + "\n")
                f.flush()

    print("\n=== SUMMARY (quality 1-5 | canto | mand | wins | hit | p50 TTFT | p95 TTFT | p50 tot | p50 thk) ===", flush=True)
    rows = []
    for c in CANDIDATES:
        cid = c["id"]
        s = stats[cid]
        q_all = statistics.mean(s["q_all"]) if s["q_all"] else float("nan")
        q_c = statistics.mean(s["q_canto"]) if s["q_canto"] else float("nan")
        q_m = statistics.mean(s["q_mand"]) if s["q_mand"] else float("nan")
        p50_thk = pct(s["thoughts"], 0.5) if s["thoughts"] else 0.0
        rows.append((q_all, cid, q_c, q_m, s["wins"], s["hit"], s["ok"], pct(s["ttft"], 0.5), pct(s["ttft"], 0.95), pct(s["total"], 0.5), p50_thk))
    for q_all, cid, q_c, q_m, w, hit, ok, p50t, p95t, p50a, p50_thk in sorted(rows, key=lambda r: (-(r[0] if r[0] == r[0] else -1), r[7])):
        print(
            f"  {cid:22s} q={q_all:4.2f} (yue={q_c:4.2f} cmn={q_m:4.2f}) wins={w:2d} "
            f"hit={hit:2d}/{len(items)} ok={ok:2d}/{len(items)} "
            f"ttft_p50={p50t:5.2f}s ttft_p95={p95t:5.2f}s tot_p50={p50a:5.2f}s thk_p50={p50_thk:4.0f}",
            flush=True,
        )
    print(f"\nraw -> {args.out}", flush=True)


if __name__ == "__main__":
    main()
