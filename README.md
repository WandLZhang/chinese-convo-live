# chinese-convo-live

A conversational spaced-repetition trainer for **Cantonese and Mandarin**. It picks a vocab word
that is due for review, weaves it into a natural, colloquial sentence anchored to something from
your own life, and you reply in a chat. Your answer is graded inline (fluency + meaningful usage +
romanization + an improved rewrite) and the word is rescheduled. Text-to-speech reads each prompt.

It is a single-user app: every function and every Firestore document is gated to one owner account.

**Live demo:** https://wz-chinese-convo-live.web.app (owner-gated — sign-in is restricted to the
configured account, so a visitor cannot read any data).

---

## How it works

```
        due/new word ──► generate ──► colloquial sentence + your life + last exchange
                                         │  (Gemini 4 Carbon, LOW thinking, streamed + prefetched)
   you reply ──► grade (Flash-Lite) ──► fluent? meaningful? + rewrite + jyutping/pinyin ──► reschedule (SRS)
                                         ▲
   personalization DB (context_entries) ┘  built hourly, server-side, from Calendar/Gmail/Drive/Signal
```

### The colloquial-alternative design (Cantonese)

A formal written word is often not what a Cantonese speaker actually says. The **decision of which
word to use is precomputed, not left to the model at request time**:

1. An offline audit (`audit/`) reads each word's [Words.hk](https://words.hk) dictionary entry and
   applies fixed rules, in order:
   - the entry's example sentences use the word directly → **use the word**;
   - the entry lists a colloquial synonym (a `sim:` tag, or a spoken form inside the gloss) → **use that**;
   - neither → **use the word directly** (a signal it is already the spoken form).
2. The chosen colloquial form is stored as an `alt` field on the vocab document (only about 2% of
   words need one).
3. At request time the generator simply uses `alt` if present, else the word — **no RAG, no
   on-the-fly synonym guessing.** The `alt` path validates that the word actually appears (with a
   retry); the direct path mandates it in the prompt.

Why precompute instead of just handing the model the dictionary at request time and letting it pick
the colloquial word? Because that approach — which is what `bench/` measures — tops out around
55-60% even for the best model, too unreliable to ship. Moving the rule to an offline step makes the
runtime **deterministic**: the app uses the correct word by construction, not by the model's
judgment. (So that 55-60% describes the *rejected* design, not the shipped app, whose word choice is
100% by construction.)

### Models (all benchmark-selected — see `bench/`)

| Job | Choice | Why |
|---|---|---|
| Generation | **Gemini 4 Carbon** (Vertex `google-genai`, `ThinkingLevel.LOW`, streamed + prefetched) | top Gemini score in a 16-card dual-judge benchmark (4.16/5 overall, 4.25 Cantonese, 16/16 target hit, 3.68-4.36s p50 TTFT); frontend prefetches the next card so transitions are instant |
| Grading + translation | **Gemini 3.5 Flash-Lite** (Vertex OpenAI-compatible endpoint) | fastest model serving: 92% meaningful-usage and 83% fluent agreement with gold labels on the curated set, ~0.8s per grade, ~0.5s to the first translated token |
| Romanization | **ToJyutping / pypinyin** (libraries) | deterministic and instant — beats the LLM, especially jyutping tones |
| Text-to-speech | **Cloud TTS Chirp 3 HD** (`yue-HK`, `cmn-CN`) | ~0.6s both languages; replaced Gemini native-audio (4-6s, garbled Cantonese) |
| Speech-to-text (mic) | **SenseVoice** self-hosted (sherpa-onnx on Cloud Run) | best on REAL Cantonese in a 6-model benchmark (meaning 4.00/5 vs gemini-3.5-flash 3.67, chirp_3 3.75) and ~5x faster end to end: 0.85s warm, 0.95s after idle |

The functions derive their GCP project from Application Default Credentials, so **no project id is
hardcoded** — deploy them anywhere the models are enabled in Vertex (Claude Sonnet 5 for generation,
Gemini 3.5 Flash-Lite for grading and translation).

---

## Repository layout

```
frontend/                         Vite + React + TypeScript chat app (Firebase Hosting)
functions/
  convo_live_generate_question/   generate the colloquial sentence (Gemini 4 Carbon, streamed)
  convo_live_evaluate_answer/     grade the answer + schedule next review (evaluate_answer,
                                    update_review_time — two handlers, one source)
  convo_live_generate_audio/      Cloud TTS Chirp 3 HD -> base64 WAV
  convo_live_mark_word_mastered/  mark a word mastered
  convo_live_transcribe/          mic -> text (SenseVoice container on Cloud Run, NOT a function)
  convo_live_ingest_google/       hourly server-side Calendar/Gmail/Drive -> context_entries (private)
bench/                            latency + quality harness (generation, grading, TTS)
audit/                            offline Words.hk rule audit that computes the `alt` field
local/                            OAuth token mint + Signal VM reader (workstation/VM only)
scripts/                          setup_infra.sh, deploy_functions.sh
firestore.rules                   single-owner lockdown (default deny)
firestore.indexes.json           SRS composite indexes (nextReview{Mandarin,Cantonese} + timestamp)
```

---

## Setup from scratch

### Prerequisites
- `gcloud` (authenticated), `firebase-tools`, Node 18+, Python 3.12.
- A GCP project with billing, and access to Claude Sonnet 5 (generation) + Gemini 3.5 Flash-Lite (grading, translation) in Vertex Model Garden.

### 1. OAuth consent + client (console — needed only for personalization)
Create an OAuth consent screen (External, **Testing** mode; add your account as a test user) with
scopes `calendar.readonly`, `gmail.readonly`, `drive.metadata.readonly`. Create an **OAuth Client
ID** of type *Desktop app* for the token-mint flow. (The app itself uses Firebase Auth, not this
client — this is only for the server-side ingestion pipeline.)

### 2. Provision infrastructure
```bash
PROJECT_ID=your-gcp-project OWNER_EMAIL=you@example.com ./scripts/setup_infra.sh
firebase use your-gcp-project        # writes .firebaserc (gitignored)
```
This enables APIs, grants the runtime SA (build + Vertex + Firestore), creates the Firestore
database + indexes + rules, the Hosting site, and — unless `WITH_PERSONALIZATION=false` — the VPC,
Cloud NAT, Shielded Signal VM, and hourly Cloud Scheduler job. Set `WITH_PERSONALIZATION=false` to
run just the core app.

### 3. Frontend config
```bash
cp frontend/src/services/firebase.config.example.ts frontend/src/services/firebase.config.ts
# fill in your Firebase web app values + appConfig.ownerEmail + appConfig.region
```
`firebase.config.ts` is gitignored; it is the single source of project-specific frontend config
(the function base URL and owner email are derived from it). Update `firebase.json`'s `hosting.site`
to your own globally-unique site name.

### 4. Deploy
```bash
PROJECT_ID=your-gcp-project ./scripts/deploy_functions.sh
PROJECT_ID=your-gcp-project ./scripts/deploy_transcribe.sh   # Cloud Run container (speech-to-text)
(cd frontend && npm install && npm run build) && firebase deploy --only hosting
```
`deploy_transcribe.sh` prints the service URL — paste it into `appConfig.transcribeUrl`. Speech-to-text
ships as a **container** rather than a function because it needs the `ffmpeg` binary and bakes a 237 MB
model into the image. Known limitation: SenseVoice garbles English/proper nouns
("Crunchyroll" -> "CRUNCHY ROALD"), so the mic's ⏹ button drops the transcript into the input for review
before it is graded; ↑ transcribes and sends in one step.

### 5. (Optional) Personalization
```bash
PROJECT_ID=your-gcp-project OWNER_EMAIL=you@example.com \
  python local/mint_google_token.py /path/to/client_secret.json   # mints OAuth secrets
# re-run the secret-access + scheduler steps of setup_infra.sh now that the secrets/function exist
```
The Signal reader runs on the private VM (`local/signal_vm_startup.sh` installs signal-cli; link a
device with `local/signal_link.sh`, then `local/signal_ingest.py` runs hourly via cron). Each run
groups its messages by conversation, the ones people send and the ones the owner sends from their phone
alike. Gemini 3.5 Flash-Lite sorts each conversation's new messages into topics. It keeps a topic only
if, taken as a whole, it has something to talk about. It drops a topic whose subject is sensitive, and a
single message that holds a credential, a code, an account number or anything personally sensitive. A
kept topic is one entry: a title, a summary, and its latest 15 messages as written, each with sender,
time, the message it replies to and a shared link's preview. Messages that continue a topic from the
last 12 hours join it, and the generator gets the whole exchange. The Calendar/Gmail/Drive ingest
stores only a one-line summary per item, and drops an item that holds sensitive data or has nothing to
talk about. Entries can also come from WhatsApp, Messenger, Messages, Google Chat or email through a
feed outside this repo. It calls the same topic sorter (`ingest_conversation` in
`local/signal_ingest.py`), with `source` naming the app and `preview` marking a chat-list preview.
A Firestore TTL policy deletes every `context_entries` doc 30 days after it was saved, and the VM's
ingest log rotates out after 30 days.

---

## Local development

```bash
cd frontend
npm install
npm run dev      # http://localhost:5173
npm run build    # tsc -b && vite build -> frontend/dist
npm test         # vitest (SRS scheduling logic)
```

## Benchmarks

```bash
python -m venv bench/.venv && source bench/.venv/bin/activate && pip install -r bench/requirements.txt
PROJECT_ID=your-gcp-project RAG_PROJECT_ID=your-rag-corpus-project \
  python bench/bench_colloquial.py --n 20 --methods A,D   # generation: synonym recall + latency
PROJECT_ID=your-gcp-project python bench/bench_grading.py  # grading: label agreement + latency
PROJECT_ID=your-gcp-project python bench/bench_tts.py      # TTS: latency + round-trip STT accuracy
LLM_PROJECT=your-model-project \
  python bench/bench_generation.py --n 16                  # generation: judge panel + TTFT
```
`bench_colloquial` scores whether a model uses a Words.hk-attested colloquial synonym (objective,
against the dictionary) — it is what proved the precompute-the-`alt` design.

`bench_generation` is the one that picks the generation model: it imports the **real production
prompt** and runs it over real vocab + real context, then scores candidates with an anonymized,
comparative two-family LLM-judge panel on word usage/register, grammar and naturalness — the axis
recall + latency missed. TTFT is reported separately, since the sentence is streamed. Latest run
(n=16): Claude Sonnet 5 3.75 @ 0.70s TTFT vs Claude Opus 5 4.00 @ 5-11s TTFT (and only 8/16 completed
— capacity `overloaded_error`) vs grok-4.20 2.88 @ 0.45s. Sonnet 5 stays: a +0.25 quality edge does
not pay for a 7-15x TTFT regression on every turn. Gemini 3.5 Flash-Lite is the grader and translator.

Gemini needs care in this harness: it spends 600-700 *thinking* tokens before ~25 tokens of text, so a
small `max_tokens` truncates it into garbage (that, not quality, is why an early run scored it ~1/5).
Given room (n=10): gemini-3.6-flash 3.85 @ 6.6s TTFT — best quality but unusable for a streamed
sentence, and it leaked its scratchpad into one answer; with `thinking_budget=0` it drops to 3.45-3.50
@ 1.7-1.8s, i.e. level with Sonnet 5's 3.45 but at 2x the TTFT (0.80s). Hence `-nothink` candidate
variants in the script.
Note: results land in `bench/results/` and are gitignored — the prompts embed real personal facts.

## Security model

- `firestore.rules` denies everything except reads/writes from the one verified owner email.
- Public functions (generate, evaluate, audio, mark) only ever touch the `vocabulary` collection.
- The only function that reads personal data (`ingest_google`) is **private** — invocable solely by
  the scheduler's service account via OIDC — and writes to `context_entries`, which the rules gate
  to the owner. There is no endpoint through which a visitor can extract personal data.
- OAuth secrets live in Secret Manager (user-managed replication), never in code, env, or logs.
