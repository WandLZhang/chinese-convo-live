# Extension Vocab Capture Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable one-click and hotkey saving of hovered Chinese vocabulary (with its original sentence and source link) from an upgraded `browser-dictionary` Chrome extension (with built-in YouTube subtitle overlay) straight to the front of the `chinese-convo-live` queue, and display/use that saved sentence in `chinese-convo-live`.

**Architecture:** `chinese-convo-live` adds an authenticated `convo_live_add_vocab` Cloud Function (Secret Manager bearer token, OpenCC `t2s` dedup, SM-2 learning step 0 due `now`), extends `convo_live_generate_question` with an optional `exampleSentence` sense anchor, and renders saved `sourceMandarin`/`sourceCantonese` context on the React practice bubble. `subtitle-everything/browser-dictionary` adds interactive tooltip pinning + **+ Convo Live** button + `a` hotkey + fullscreen mounting in `dict-core.js`, a `MAIN`/`ISOLATED` YouTube subtitle overlay pair (`youtube-bridge.js` + `youtube-overlay.js`), and service-worker proxies + settings UI in `background.js` / `popup.html` / `popup.js`.

**Tech Stack:** Python 3.12 (Cloud Functions gen2, Firestore, Secret Manager, OpenCC), React 18 / TypeScript / Vite / Vitest, Chrome Extension Manifest V3 (vanilla JS, Node `assert` tests).

**Spec:** `docs/superpowers/specs/2026-12-28-extension-vocab-capture-design.md`

## Global Constraints
- Both repos (`WandLZhang/chinese-convo-live`, `WandLZhang/subtitle-everything`) are public: zero hardcoded secrets, API keys, personal project IDs, or personal emails in tracked files.
- `convo_live_add_vocab` requires `Authorization: Bearer <token>` verified via `hmac.compare_digest` against Secret Manager `convo-live-extension-token`, deployed with `--memory=256Mi --timeout=30s --max-instances=3`.
- Extension DOM uses DOM node creation only (zero `innerHTML`) for Trusted Types compatibility on YouTube and VSCode webviews.
- All extension network calls run in `background.js` (never from content scripts) to avoid host-page CSP blocks.
- Zero visible borders around UI containers, cards, tooltips, rows, or pills; separate surfaces with tonal contrast, soft ambient shadow, and whitespace.

## Review Focus
1. Traditional hover word (`沉淪`) already stored in Firestore as simplified (`沉沦`) — must convert via `opencc t2s` and update the existing doc rather than creating a duplicate.
2. Previously mastered word re-saved from a show — must clear `mastered_<lang>` to `False` and set `srs<Lang>` to `learning` step 0 due `now` so it resurfaces immediately instead of staying hidden.
3. Missing or wrong `Authorization` header on `convo_live_add_vocab` — must return `401` before touching Firestore.
4. Clicking a subtitle word on YouTube to pin the tooltip — must stop click propagation on the overlay so YouTube does not toggle play/pause, and mount `#bd-pop` inside `document.fullscreenElement` when fullscreen.
5. Navigating between YouTube videos in YouTube's SPA (without full page reload) — must clear the previous episode's cues/tracks and re-initialize for the new `v=` video ID cleanly.

---

### Task 1: Authenticated `convo_live_add_vocab` Cloud Function (`chinese-convo-live`)

**Files:**
- Create: `functions/convo_live_add_vocab/main.py`
- Create: `functions/convo_live_add_vocab/requirements.txt`
- Create: `functions/convo_live_add_vocab/test_add_vocab.py`
- Modify: `scripts/deploy_functions.sh`

**Interfaces:**
- Consumes: Firestore `vocabulary` collection schema (`simplified`, `mandarin`, `cantonese`, `nextReview<Lang>`, `srs<Lang>`, `mastered_<lang>`, `timestamp`) and Secret Manager secret `convo-live-extension-token`.
- Produces: HTTP `POST /convo_live_add_vocab` with `Authorization: Bearer <token>`, JSON body `{word, language, sentence?, translation?, sourceUrl?, sourceTitle?}` -> `200` `{success: true, id, simplified, language, created, nextReview: {seconds, nanoseconds}}` (or `401`/`400`). Also writes per-language `sourceMandarin`/`sourceCantonese` `{sentence, translation, url, title, savedAt}` on the Firestore doc.

- [ ] **Step 1: Write failing unit tests in `functions/convo_live_add_vocab/test_add_vocab.py`**
  - `test_rejects_missing_or_wrong_bearer_token` (401, zero Firestore calls)
  - `test_creates_new_mandarin_vocab_due_now_in_learning_state` (sets `simplified`, `mandarin`, `sourceMandarin`, `nextReviewMandarin == now`, `srsMandarin.state == 'learning'`, leaves `nextReviewCantonese` absent)
  - `test_deduplicates_traditional_word_against_existing_simplified_doc` (`沉淪` updates existing `沉沦` doc, preserves other language's sentence & SRS, clears `mastered_cantonese` to `False`, updates `cantonese` & `sourceCantonese`, sets learning step 0 due `now`)
  - `test_validates_required_word_and_language` (400 when `word` empty or `language` not in `mandarin`/`cantonese`)

- [ ] **Step 2: Run unit tests to verify failure**
  - Run: `python3 -m unittest discover -s functions/convo_live_add_vocab -p "test_*.py" -v`
  - Expected: FAIL (`ModuleNotFoundError: No module named 'main'`)

- [ ] **Step 3: Implement `functions/convo_live_add_vocab/main.py`, `requirements.txt`, and wire `scripts/deploy_functions.sh`**
  - Implement `verify_bearer(auth_header, expected_token)`, `normalize_word(word)`, `learning_card(existing)`, `upsert_vocab(db_client, payload, now)`, and `@functions_framework.http def convo_live_add_vocab(request)` with full payload logging and CORS (`Access-Control-Allow-Headers: Content-Type, Authorization`).
  - Add `convo_live_add_vocab|convo_live_add_vocab|convo_live_add_vocab|256Mi|30|public|3` (with `--max-instances` support) to `scripts/deploy_functions.sh`.

- [ ] **Step 4: Run unit tests to verify pass**
  - Run: `python3 -m unittest discover -s functions/convo_live_add_vocab -p "test_*.py" -v`
  - Expected: PASS (all 4 tests OK)

- [ ] **Step 5: Commit Task 1**
  - Commit `functions/convo_live_add_vocab/` and `scripts/deploy_functions.sh`.

---

### Task 2: Sense-Anchored Question Generation & Saved-Sentence Display (`chinese-convo-live`)

**Files:**
- Modify: `functions/convo_live_generate_question/main.py`
- Modify: `functions/convo_live_generate_question/test_generate_question.py`
- Modify: `frontend/src/types.ts`
- Modify: `frontend/src/services/questions.ts`
- Modify: `frontend/src/services/questions.test.ts`
- Modify: `frontend/src/services/prefetch.ts`
- Modify: `frontend/src/services/prefetch.test.ts`
- Modify: `frontend/src/hooks/useConversation.ts`
- Modify: `frontend/src/components/ConversationView.tsx`
- Modify: `frontend/src/styles/index.css`

**Interfaces:**
- Consumes: `sourceMandarin` / `sourceCantonese` (`VocabSource`) written by Task 1 on Firestore `vocabulary` docs.
- Produces: `build_prompt(..., example_sentence=None)` in `convo_live_generate_question/main.py`, `GenerateQuestionParams.exampleSentence?: string`, `VocabSource` on `VocabEntry`, and borderless saved-sentence reveal inside `AssistantBubble`.

- [ ] **Step 1: Write failing backend and frontend tests**
  - In `test_generate_question.py`: `test_build_prompt_includes_example_sentence_anchor_mandarin_and_cantonese` (verifies `example_sentence` is woven into both Mandarin and Cantonese prompts when supplied and omitted when empty).
  - In `frontend/src/services/questions.test.ts` and `prefetch.test.ts`: verify `exampleSentence` from `vocab.sourceMandarin` / `vocab.sourceCantonese` is forwarded to `generateQuestion` (and omitted when absent).

- [ ] **Step 2: Run tests to verify failure**
  - Run backend unit test + `(cd frontend && npm test)`
  - Expected: FAIL on new tests.

- [ ] **Step 3: Implement backend `exampleSentence` prompt anchor + frontend types, forwarding, and borderless UI card**
  - Update `build_prompt` and `convo_live_generate_question` to read `exampleSentence`.
  - Add `VocabSource` and `sourceMandarin?` / `sourceCantonese?` to `VocabEntry` in `types.ts`.
  - Pass `exampleSentence` from `useConversation.ts` and `prefetch.ts` into `generateQuestion`.
  - In `ConversationView.tsx`, add a quiet borderless saved-sentence reveal (bookmark icon button next to the word chip, defaulting visible or 1-tap toggle — show a subtle borderless tonal origin line under the chip row with the original subtitle sentence, optional translation, and source link) using tonal background and whitespace only (zero borders).

- [ ] **Step 4: Run tests and production frontend build**
  - Run backend unit tests + `(cd frontend && npm test && npm run build)`
  - Expected: ALL PASS, clean `tsc -b && vite build`.

- [ ] **Step 5: Commit Task 2**
  - Commit backend and frontend changes.

---

### Task 3: Interactive Tooltip Save Button, Fullscreen Mount & Sentence Extraction (`subtitle-everything/browser-dictionary`)

**Files:**
- Modify: `browser-dictionary/dict-core.js`
- Modify: `browser-dictionary/dict-core.test.js`

**Interfaces:**
- Consumes: `opts.saveWord({word, language, sentence, translation, sourceUrl, sourceTitle}) -> Promise<{ok, created?, error?}>` injected by `content.js`.
- Produces: `BrowserDict.extractSentence(text, index)` and upgraded `BrowserDict.attach(doc, opts)` supporting fullscreen popup mounting, borderless dark glass styling, click-to-pin tooltip with **+ Convo Live** pill button, `a` hotkey while hovering, and `data-bd-sentence`/`data-bd-translation`/`data-bd-lang` attribute reading.

- [ ] **Step 1: Write failing unit tests in `browser-dictionary/dict-core.test.js`**
  - `extractSentence` splits cleanly on Chinese/English sentence punctuation (`。！？!?\n`) and caps length around hovered index.
  - Clicking a hovered word pins `#bd-pop` (`pointerEvents: 'auto'`) and renders the **+ Convo Live** button; clicking the button invokes `opts.saveWord` with `{word, language, sentence, translation, sourceUrl, sourceTitle}` and transitions button text to `Saved ✓`.
  - Pressing `a` while hovering a word triggers `opts.saveWord` directly (and is ignored inside `INPUT`/`TEXTAREA`/contentEditable).
  - `ensurePop` mounts inside `doc.fullscreenElement` when active and removes borders (`border: 0` / no `border: 1px`).

- [ ] **Step 2: Run `node dict-core.test.js` to verify failure**
  - Expected: FAIL (`extractSentence is not a function`).

- [ ] **Step 3: Implement upgrades in `browser-dictionary/dict-core.js`**
  - Add `extractSentence(text, index)`, `contextForNode(node, index, mode, doc)`, fullscreen mount helper, borderless tooltip + tonal **+ Convo Live** button, click-to-pin + click-outside/Esc dismiss, and `a` hotkey.

- [ ] **Step 4: Run `node dict-core.test.js` to verify pass**
  - Expected: PASS.

- [ ] **Step 5: Commit Task 3**
  - Commit `browser-dictionary/dict-core.js` and `browser-dictionary/dict-core.test.js`.

---

### Task 4: YouTube Auto-Overlay, Service-Worker Proxies & Settings Popup (`subtitle-everything/browser-dictionary`)

**Files:**
- Create: `browser-dictionary/youtube-bridge.js`
- Create: `browser-dictionary/youtube-overlay.js`
- Create: `browser-dictionary/youtube-overlay.test.js`
- Modify: `browser-dictionary/background.js`
- Modify: `browser-dictionary/content.js`
- Modify: `browser-dictionary/popup.html`
- Modify: `browser-dictionary/popup.js`
- Modify: `browser-dictionary/manifest.json`
- Modify: `browser-dictionary/README.md`

**Interfaces:**
- Consumes: `BrowserDict.attach` with `opts.saveWord` from Task 3; `POST /convo_live_add_vocab` from Task 1.
- Produces: Complete MV3 extension (`v1.1.0`) with `bd-translate` and `bd-add-vocab` service-worker handlers, YouTube `MAIN` world bridge (`youtube-bridge.js`), `ISOLATED` world subtitle overlay (`youtube-overlay.js`) with SPA navigation + click-propagation suppression + `data-bd-*` attributes, and borderless popup settings UI (`ytEnabled`, `geminiKey`, `convoUrl`, `convoToken`).

- [ ] **Step 1: Write failing logic tests in `browser-dictionary/youtube-overlay.test.js`**
  - Test language detection (`yue`/`zh-HK` → `{lang: 'cantonese', reading: 'jy'}`, `zh-Hans`/`zh-CN`/`zh` → `{lang: 'mandarin', reading: 'py'}`).
  - Test `parseJson3` cue overlap trimming + binary-search cue lookup `findCueAt`.
  - Test SPA video ID change resets cues/state cleanly.

- [ ] **Step 2: Run `node youtube-overlay.test.js` to verify failure**
  - Expected: FAIL.

- [ ] **Step 3: Implement `youtube-bridge.js`, `youtube-overlay.js`, `background.js`, `content.js`, `popup.html`, `popup.js`, `manifest.json`, and `README.md`**
  - Wire `bd-add-vocab` and `bd-translate` (`gemini-3.5-flash-lite` with JSON schema + single-line fallback) in `background.js` with full request/response payload logging.
  - Wire `saveWord` in `content.js` via `chrome.runtime.sendMessage({type: 'bd-add-vocab', ...})`.
  - Build `youtube-bridge.js` (`world: MAIN`, `run_at: document_start`, `*://www.youtube.com/*`) and `youtube-overlay.js` (`world: ISOLATED`, `run_at: document_idle`, `*://www.youtube.com/*`), stopping click propagation on the subtitle box so clicking a word pins the tooltip without pausing YouTube.
  - Update `popup.html` / `popup.js` with borderless tonal inputs for YouTube subtitles toggle, Gemini key, Convo Live URL, and Convo Live token (stored in `chrome.storage.local`).

- [ ] **Step 4: Run all `subtitle-everything` tests**
  - Run: `node browser-dictionary/dict-core.test.js && node browser-dictionary/youtube-overlay.test.js && node hkanime-w-cantocaption/dict.test.js && node hkanime-w-cantocaption/overlay.test.js`
  - Expected: ALL PASS.

- [ ] **Step 5: Commit Task 4**
  - Commit all `browser-dictionary/` files.

---

### Task 5: Live Deployment, Secret Provisioning & End-to-End Verification

- [ ] **Step 1: Provision `convo-live-extension-token` in `wz-convo-live` Secret Manager and grant runtime SA `secretAccessor`**
  - Save the generated token `chmod 600` at `~/.config/williszhang-secrets/convo_live_extension_token.txt` (never in any git repo).
- [ ] **Step 2: Deploy `convo_live_add_vocab` and updated `convo_live_generate_question` to `wz-convo-live` (`us-east4`)**
  - Verify `401` on unauthenticated `POST`, and `200` on authenticated test `POST` + clean up the test doc afterward (or verify real end-to-end write/read).
- [ ] **Step 3: Build and deploy `chinese-convo-live` frontend to Firebase Hosting (`wz-chinese-convo-live.web.app`)**
- [ ] **Step 4: Scan both repos for secrets and internal terms, and push to `origin`**
- [ ] **Step 5: Write concise one-time Chrome extension load/setup instructions (or stage local helper) for Willis's Mac**
