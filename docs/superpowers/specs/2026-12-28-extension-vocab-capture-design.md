# Extension Vocab Capture Design

## Intent and Why
Hovering an unfamiliar Chinese word while watching a YouTube show or reading a webpage should let the learner save that word, its original sentence, and its video or page link straight into `chinese-convo-live` for immediate practice — without copying scripts into DevTools on every episode.

## Goals, Non-Goals, and Anti-Goals
- **Goals:**
  - Extend the existing `browser-dictionary` Chrome extension (`subtitle-everything/browser-dictionary`) with an automatic YouTube subtitle overlay (Chinese + Gemini English + draggable position + fullscreen hover popup) and an interactive **+ Convo Live** save button (plus `a` hotkey) inside the hover tooltip on YouTube and ordinary webpages.
  - Add an authenticated `convo_live_add_vocab` Cloud Function on `chinese-convo-live` that normalizes Traditional/Simplified words, deduplicates against Firestore `vocabulary`, stores the original sentence in both the existing `mandarin`/`cantonese` field and a per-language `sourceMandarin`/`sourceCantonese` object (`{sentence, translation, url, title, savedAt}`), and schedules the word in Anki learning step 0 due `now` so it jumps immediately to the front of the queue.
  - Display the saved original sentence (plus optional translation and source link) on the practice card in `chinese-convo-live`, and pass it to `convo_live_generate_question` as a sense anchor so generated sentences drill the same meaning seen in the show.
- **Non-goals:**
  - Replacing Firebase Hosting / Firestore rules for the main web app.
  - Publishing to the Chrome Web Store in this pass (remains load-unpacked from `browser-dictionary/`).
  - Re-architecting `mobile-audio` or `hkanime-w-cantocaption`.
- **Anti-goals:**
  - No hardcoded API keys, auth tokens, or personal project IDs in either public repo (`WandLZhang/chinese-convo-live`, `WandLZhang/subtitle-everything`).
  - No unauthenticated write endpoint on `chinese-convo-live`.
  - No visible borders around UI containers, cards, tooltips, or buttons; separate surfaces with tonal contrast, soft ambient shadow, and whitespace.

## Constraints
- Both repos are public GitHub repositories: all secrets live in GCP Secret Manager (`convo-live-extension-token`) or Chrome extension `chrome.storage.local`.
- Chrome MV3 content scripts are subject to host-page CSP and Trusted Types (YouTube, VSCode webviews): all network calls (dictionary, Gemini translation, Convo Live save) run in the extension service worker (`background.js`), and all tooltip/overlay DOM uses DOM node APIs (never `innerHTML`).
- YouTube caption URLs carry signed session tokens (`pot`) and player APIs live in the page's MAIN JS world: a thin `MAIN` world bridge (`youtube-bridge.js`, `run_at: document_start`) intercepts `timedtext` URLs and talks to the `ISOLATED` world overlay (`youtube-overlay.js`) via `window.postMessage`.
- `convo_live_add_vocab` verifies `Authorization: Bearer <token>` with constant-time comparison against Secret Manager `convo-live-extension-token`, and deploys with bounded memory (`256Mi`), timeout (`30s`), and max instances (`3`).

## Approaches Considered
1. **Extend existing `browser-dictionary` Chrome extension + authenticated `convo_live_add_vocab` Cloud Function (Chosen):** Eliminates per-video DevTools pasting, solves YouTube CSP/Trusted Types cleanly via the service worker, works across both YouTube subtitles and ordinary webpages, and keeps Traditional-to-Simplified dedup + SM-2 learning scheduling on the server.
2. **Keep DevTools paste script + Cloud Function:** Faster one-off test, but forces manual DevTools pasting on every video and exposes credentials in pasted snippets.
3. **Direct Firestore REST from the extension:** Avoids a new function, but pushes OpenCC Traditional-to-Simplified dedup and `srs.py` learning-card state logic into JavaScript and requires Firebase OAuth token refresh inside the extension.

## Approved Design Summary
1. **`chinese-convo-live` backend (`functions/convo_live_evaluate_answer/main.py` -> `convo_live_update_review_time` with `action: "add_vocab"`):** Authenticated `POST` handler accepting `{action: "add_vocab", word, language, sentence, translation?, sourceUrl?, sourceTitle?}` with `Authorization: Bearer <token>` verified in constant time against Secret Manager `convo-live-extension-token`. Converts `word` to simplified (`opencc t2s`), upserts in `vocabulary` (preserving existing fields on the other language), clears `mastered_<lang>`, writes `mandarin`/`cantonese` + `sourceMandarin`/`sourceCantonese`, and sets `nextReview<Lang> = now` and `srs<Lang> = srs.learning_card(existing)` so `selectNextVocab()` serves it immediately.
2. **`chinese-convo-live` question generator + frontend:** `convo_live_generate_question` accepts optional `exampleSentence` and anchors the prompt to that sense/usage. `types.ts`, `vocabRepo.ts`, `questions.ts`, `prefetch.ts`, `useConversation.ts`, and `ConversationView.tsx` carry and display the saved original sentence (with translation and link) on a borderless tonal card inside `AssistantBubble`.
3. **`subtitle-everything/browser-dictionary` extension:**
   - `dict-core.js`: Fullscreen-safe popup mounting (`fullscreenElement || body`), borderless dark glass styling, sentence extraction (`extractSentence` + `data-bd-sentence`/`data-bd-translation`/`data-bd-lang` override), click-to-pin tooltip with **+ Convo Live** pill button, and `a` hotkey while hovering.
   - `youtube-bridge.js` (`MAIN`, `document_start`) + `youtube-overlay.js` (`ISOLATED`, `document_idle`): Automatic YouTube Chinese subtitle overlay (signed `timedtext` track fetch with fallback to rendered `.ytp-caption-segment` mirroring for purchased/Crunchyroll titles), SPA navigation support, auto language detection (`yue`/`zh-HK` → Cantonese/jyutping, `zh*` → Mandarin/pinyin), and Gemini `gemini-3.5-flash-lite` translation proxied through `background.js`.
   - `background.js` + `popup.html` / `popup.js`: Service-worker proxies for `bd-translate` and `bd-add-vocab`, plus borderless popup settings for YouTube overlay toggle, Gemini API key, Convo Live URL, and Convo Live bearer token in `chrome.storage.local`.
