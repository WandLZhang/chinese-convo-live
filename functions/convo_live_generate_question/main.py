"""
convo_live_generate_question — chinese-convo-live question generator.

Design (locked): the colloquial-alternative decision is PRE-COMPUTED into Firestore as `alt`
(see audit/). So at request time there is NO rule-sifting and NO RAG:
  - alt present  -> write a natural question using the colloquial word `alt` (meaning anchored
                   by the formal `word`), validated + retried so `alt` actually appears.
  - alt absent   -> write a natural question using `word` directly.
Output is the raw question text, streamed for the direct case; the alt case is
generated whole (so it can be validated) then emitted. The client already knows word/alt from
the Firestore doc, so no JSON metadata is returned — just the text.

Model: Gemini 4 Carbon on Vertex AI (`google-genai`, global endpoint) with `ThinkingLevel.LOW`
and a generous output token ceiling so internal thinking tokens never starve the visible
sentence. Benchmark-selected (2026-12-13, n=16 real Firestore cards, dual judge panel) as the
top Gemini model on both Chinese authenticity and speed (4.16/5, 4.25 Cantonese, 16/16 hit,
3.68-4.36s p50 TTFT); paired with frontend next-card prefetching for instant transitions.
"""
import datetime
import json
import logging
import os
import traceback

import functions_framework
import google.auth
import opencc
from google import genai
from google.genai.types import Content, GenerateContentConfig, Part, ThinkingConfig, ThinkingLevel
from flask import Response, jsonify, stream_with_context

# Force our own INFO handler: importing the anthropic SDK configures root logging, which makes a
# later logging.basicConfig a no-op and silently suppresses our INFO payload/output logs. An
# explicit handler guarantees the word/prompt/FINAL lines reach Cloud Logging (stderr).
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setLevel(logging.INFO)
    logger.addHandler(_handler)
logger.propagate = False

# Project = the deploy project (from ADC), overridable via PROJECT_ID — no project id is
# hardcoded. This is where Vertex AI is billed and served.
_, _adc_project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
LLM_PROJECT = os.getenv("PROJECT_ID") or _adc_project
GEN_MODEL = "gemini-4-carbon"
THINKING_LEVEL = ThinkingLevel.LOW
_client = genai.Client(vertexai=True, project=LLM_PROJECT, location="global")

# Vertex AI counts thinking tokens against max_output_tokens. Gemini 4 Carbon uses ~0-500
# thinking tokens at ThinkingLevel.LOW, so the old Sonnet 5 cap of 1200 risked starving visible
# output to "" (finish_reason=MAX_TOKENS). Unused max_output_tokens costs nothing.
# Exported so bench/ imports the SAME value as production.
MAX_TOKENS = 8192

CORS = {"Access-Control-Allow-Origin": "*"}
STREAM_HEADERS = {**CORS, "X-Accel-Buffering": "no", "Cache-Control": "no-cache"}
LANG = {"cantonese": "廣東話", "mandarin": "普通話"}
converter = opencc.OpenCC("s2t")  # simplified -> traditional (Cantonese output must be traditional)
_t2s = opencc.OpenCC("t2s")
# Sent before a rewritten sentence when the streamed one left out the word; the client shows what follows it.
RETRY_MARK = "\u001e"


def has_target(text, target):
    """True when the target word appears, in either script (the word and the output can differ)."""
    return bool(target) and (target in text or _t2s.convert(target) in _t2s.convert(text))


def _month_day(iso_date):
    """'2026-11-23' -> (11, 23); None when absent or malformed."""
    try:
        d = datetime.date.fromisoformat(str(iso_date))
        return d.month, d.day
    except ValueError:
        return None


# The app each kind of entry came from, as the prompt names it: (Mandarin, Cantonese). Texts and email get their
# own wording below.
APPS = {"signal": ("Signal", "Signal"), "whatsapp": ("WhatsApp", "WhatsApp"), "messenger": ("Messenger", "Messenger"),
        "google_chat": ("Google Chat", "Google Chat")}


def quote_block(quote, today, language):
    """A message, as written, with who sent it, where and when: one someone sent the learner, or one the learner
    sent (sender "me", with `to` naming the recipient of a direct message or email).
    `quote` = {source, preview, sender, to, chat (None = direct message), text, sentDate, replyTo, link}."""
    sender = quote.get("sender") or "someone"
    mine = sender == "me"
    to = quote.get("to")
    chat = quote.get("chat")
    sent = _month_day(quote.get("sentDate"))
    now = _month_day(today)
    reply = quote.get("replyTo") or {}
    link = quote.get("link") or {}
    link_text = link.get("title") or link.get("url")
    text = quote.get("text", "")
    source = quote.get("source") or "signal"
    cantonese = language == "cantonese"
    if source == "email":
        if cantonese:
            lines = (["我最近發咗封電郵：", f"收件人：{to or '一個朋友'}"] if mine
                     else ["最近有人發咗封電郵俾我：", f"寄件人：{sender}"])
        else:
            lines = (["我最近发了一封邮件：", f"收件人：{to or '一个朋友'}"] if mine
                     else ["最近有人给我发了一封邮件：", f"发件人：{sender}"])
    else:
        app_m, app_c = APPS.get(source, (source, source))
        if cantonese:
            if source == "messages":
                intro = "我最近發咗個短訊：" if mine else "最近有人發咗個短訊俾我："
            else:
                intro = f"我最近喺{app_c}度發咗條訊息：" if mine else f"最近有人喺{app_c}度發咗條訊息俾我："
            lines = ([intro, f"喺邊度發：{chat}" if chat else f"發咗俾：{to or '一個朋友'}"] if mine
                     else [intro, f"邊個發：{sender}", f"喺邊度發：{chat or '私訊'}"])
        else:
            if source == "messages":
                intro = "我最近发了一条短信：" if mine else "最近有人给我发了一条短信："
            else:
                intro = f"我最近在{app_m}上发了一条消息：" if mine else f"最近有人在{app_m}上给我发了一条消息："
            lines = ([intro, f"发在哪儿：{chat}" if chat else f"发给：{to or '一个朋友'}"] if mine
                     else [intro, f"发消息的人：{sender}", f"在哪儿发的：{chat or '私聊'}"])
    if cantonese:
        if sent:
            lines.append(f"日期：{sent[0]}月{sent[1]}號" + (f"（今日係{now[0]}月{now[1]}號）" if now else ""))
        if reply.get("text"):
            whom = "我" if reply.get("author") == "me" else reply.get("author") or "人哋"
            lines.append(f"呢條係回覆緊{whom}嘅訊息：「{reply['text']}」")
        if link_text:
            lines.append(f"訊息入面分享咗條連結：{link_text}")
        lines.append(f"{'我嘅' if mine else ''}原文：「{text}」")
        if quote.get("preview"):
            lines.append("（呢段係聊天列表嘅預覽，可能唔完整）")
        if "@me" in text:
            lines.append("（原文入面嘅「@me」即係我）")
    else:
        if sent:
            lines.append(f"日期：{sent[0]}月{sent[1]}日" + (f"（今天是{now[0]}月{now[1]}日）" if now else ""))
        if reply.get("text"):
            whom = "我" if reply.get("author") == "me" else reply.get("author") or "别人"
            lines.append(f"这条是在回{whom}的消息：「{reply['text']}」")
        if link_text:
            lines.append(f"消息里分享的链接：{link_text}")
        lines.append(f"{'我的' if mine else ''}原话：「{text}」")
        if quote.get("preview"):
            lines.append("（这是聊天列表里的预览，可能不完整）")
        if "@me" in text:
            lines.append("（原话里的“@me”指的是我）")
    return "\n".join(lines) + "\n"


TOPIC_CHARS = 1800  # the latest messages of a topic that fit in about this many characters reach the model


def topic_block(quote, today, language):
    """A topic: one conversation's messages about one subject, as written, with who said each and when.
    `quote` = {source, chat (a group's name), partner (the one person in a direct conversation), title, messages:
    [{sender, to, text, sentDate}]}."""
    cantonese = language == "cantonese"
    source = quote.get("source") or "signal"
    chat, partner, title = quote.get("chat"), quote.get("partner"), (quote.get("title") or "").strip()
    app_m, app_c = APPS.get(source, (source, source))
    if source == "messages":
        app_m, app_c = "短信", "短訊"
    if cantonese:
        if source == "email":
            intro = "最近有幾封電郵來來往往" + (f"，係同{partner}嘅" if partner else "")
        elif chat:
            intro = f"最近喺{app_c}嘅「{chat}」入面有段對話"
        else:
            intro = f"最近我喺{app_c}同{partner or '一個朋友'}有段對話"
        lines = [intro + (f"，講緊「{title}」：" if title else "：")]
    else:
        if source == "email":
            intro = "最近有一串邮件往来" + (f"，是和{partner}的" if partner else "")
        elif chat:
            intro = f"最近在{app_m}的「{chat}」里有一段对话"
        else:
            intro = f"最近我在{app_m}上和{partner or '一个朋友'}有一段对话"
        lines = [intro + (f"，聊的是「{title}」：" if title else "：")]
    said, size = [], 0
    for m in reversed(quote.get("messages") or []):
        md = _month_day(m.get("sentDate"))
        when = (f"{md[0]}月{md[1]}號" if cantonese else f"{md[0]}月{md[1]}日") if md else ""
        who = "我" if m.get("sender") == "me" else (m.get("sender") or ("人哋" if cantonese else "别人"))
        line = f"{who}" + (f"（{when}）" if when else "") + f"：「{m.get('text', '')}」"
        if said and size + len(line) > TOPIC_CHARS:
            break
        said.append(line)
        size += len(line)
    lines += reversed(said)
    # A group chat full of names made the model cast the learner as one of them (a dinner bet between two
    # friends came back as the learner's bet), so say plainly which lines are the learner's.
    lines.append("（淨係標住「我」嗰啲先係我講嘅，其他名都係人哋。）" if cantonese
                 else "（只有标着「我」的才是我说的，其他名字都是别人。）")
    if not any(m.get("sender") == "me" for m in quote.get("messages") or []):
        # The base prompt asks for something to say to the learner, so with no line of theirs the model made one
        # up for them. Give it the true angle: the learner only saw this.
        lines.append("（呢段對話我冇出聲，淨係睇到。可以問我點睇，但唔好講到好似係我嘅事。）" if cantonese
                     else "（这段对话我没说话，只是看到了。可以问我怎么看，但别说成是我的事。）")
    now = _month_day(today)
    if now:
        lines.append(f"（今日係{now[0]}月{now[1]}號）" if cantonese else f"（今天是{now[0]}月{now[1]}日）")
    if any("@me" in (m.get("text") or "") for m in quote.get("messages") or []):
        lines.append("（對話入面嘅「@me」即係我）" if cantonese else "（对话里的“@me”指的是我）")
    return "\n".join(lines) + "\n"


def build_prompt(word, alt, language, personal_context, conversation_context, quote=None, today=None, example_sentence=None):
    """One prompt for every turn: weave the SRS word (or its colloquial alt) into a natural,
    idiomatic sentence that fits the learner's life and the recent exchange. Statement or question
    — no '?' required. No turn-type branching; trust the model to connect things naturally.
    `quote` (a Signal message, see quote_block) replaces `personal_context` (a one-line summary from
    the older entries) when present, and the prompt says whose news it is.
    `example_sentence` (when saved from a show or webpage) anchors the sense/usage to practice."""
    sender = (quote or {}).get("sender") or "someone"
    mine = sender == "me"
    ex = (example_sentence or "").strip()
    if language == "cantonese":
        word_t = converter.convert(word)  # traditional so output stays traditional
        target = alt if alt else word_t
        alt_note = f"（口語，即係書面語「{word_t}」）" if alt else ""
        sense_note = f"參考語境（我之前喺呢句入面見過「{target}」）：「{ex}」。用同樣嘅意思同用法嚟寫。" if ex else ""
        recent = f"我哋啱啱傾緊：\n{conversation_context}\n" if conversation_context else ""
        if quote and quote.get("messages"):
            facts = topic_block(quote, today, language)
            tie = (f"如果「{target}」嘅意思同語氣啱傾呢段對話，先順手輕輕扣一筆；唔夾就唔好夾硬拉關係，直接講啱呢個詞嘅話題就得（陳述句或問句都得）。"
                   "如果提到對話入面嘅事，邊個講咗乜要分清楚，唔好將人哋嘅事當咗係我嘅。")
        elif quote:
            facts = quote_block(quote, today, language)
            tie = (f"如果「{target}」嘅意思同語氣啱傾呢條訊息，先順手輕輕扣一筆；唔夾就唔好夾硬拉關係，直接講啱呢個詞嘅話題就得（陳述句或問句都得）。" + (
                "呢條訊息係我自己發嘅。" if mine else
                f"如果提到訊息入面嘅事，訊息係{sender}講嘅，要講清楚係邊個講、邊個做，唔好將人哋嘅事當咗係我嘅。"))
        elif personal_context:  # a one-line summary from an older entry; it may be someone else's news
            facts = f"我最近知道嘅一件事（未必係我自己嘅事）：\n{personal_context}\n"
            tie = (f"如果「{target}」嘅意思同語氣啱傾呢件事，先順手輕輕扣一筆；唔夾就唔好夾硬拉關係，直接講啱呢個詞嘅話題就得（陳述句或問句都得）。"
                   "如果提到呢件事，要講清楚係邊個嘅事，唔好將人哋嘅事當咗係我嘅。")
        else:
            facts = ""
            tie = "自然咁接住啱啱傾嘅嘢，唔夾就直接開一句新話題（陳述句或問句都得）。"
        prompt = (f"你幫緊我練廣東話。{recent}{facts}{sense_note}"
                  f"寫一句簡短、自然又地道嘅口語廣東話（約15至28字，最多唔超過30字，一兩個短分句就夠，千祈唔好寫成長段或者鋪陳一大輪背景），"
                  f"句入面一定要自然、準確咁用到「{target}」{alt_note}，語氣同場合要符合呢個詞本身嘅用法（唔好生硬咁加「有啲」去弱化嚴重嘅詞）。"
                  f"{tie}淨係輸出嗰句，用繁體字，唔要jyutping、翻譯或者解釋。")
    else:
        target = word
        sense_note = f"参考语境（我之前在这句话里看到过「{word}」）：「{ex}」。用同样的意思和用法来写。" if ex else ""
        recent = f"我们刚在聊：\n{conversation_context}\n" if conversation_context else ""
        if quote and quote.get("messages"):
            facts = topic_block(quote, today, language)
            tie = (f"如果「{word}」的意思和语气适合聊这段对话，再顺带提一句；不搭就别硬凑，直接说适合这个词的话题就行（陈述句或问句都行）。"
                   "如果提到对话里的事，谁说了什么要分清楚，别把别人的事安到我头上。")
        elif quote:
            facts = quote_block(quote, today, language)
            tie = (f"如果「{word}」的意思和语气适合聊这条消息，再顺带提一句；不搭就别硬凑，直接说适合这个词的话题就行（陈述句或问句都行）。" + (
                "这条消息是我自己发的。" if mine else
                f"如果提到消息里的事，消息是{sender}发的，要说清楚是谁说的、谁做的，别把别人的事安到我头上。"))
        elif personal_context:  # a one-line summary from an older entry; it may be someone else's news
            facts = f"我最近知道的一件事（不一定是我自己的事）：\n{personal_context}\n"
            tie = (f"如果「{word}」的意思和语气适合聊这件事，再顺带提一句；不搭就别硬凑，直接说适合这个词的话题就行（陈述句或问句都行）。"
                   "如果提到这件事，要说清楚是谁的事，别把别人的事安到我头上。")
        else:
            facts = ""
            tie = "自然接上刚聊的内容，不搭就直接开个新话题（陈述句或问句都行）。"
        prompt = (f"你在帮我练普通话。{recent}{facts}{sense_note}"
                  f"写一句简短、自然又地道的口语普通话（约15到28个字，最多不超过30个字，一两个短分句就行，千万别写成长段落或铺垫一大堆背景），"
                  f"句子里一定要自然、准确地用到「{word}」，语气和场合要符合这个词原本的用法（别生硬地加「有点」去弱化严肃的词）。"
                  f"{tie}只输出那一句，不要拼音、翻译或者解释。")
    return prompt, target


def _gen_config(system, max_tokens):
    return GenerateContentConfig(
        system_instruction=system,
        max_output_tokens=max_tokens,
        thinking_config=ThinkingConfig(thinking_level=THINKING_LEVEL),
    )


def _log_usage(tag, resp):
    cand = (resp.candidates or [None])[0]
    finish = getattr(cand, "finish_reason", None)
    um = getattr(resp, "usage_metadata", None)
    thoughts = getattr(um, "thoughts_token_count", None)
    out = getattr(um, "candidates_token_count", None)
    total = getattr(um, "total_token_count", None)
    logger.info(f"{tag}: model={GEN_MODEL} finish={finish} thoughts={thoughts} out={out} total={total}")


def _gen_full(system, nudge, max_tokens):
    """Whole (non-streamed) generation — used by the alt path so the output can be validated."""
    resp = _client.models.generate_content(
        model=GEN_MODEL,
        contents=nudge,
        config=_gen_config(system, max_tokens),
    )
    _log_usage("gen_full", resp)
    return (resp.text or "").strip()


def _gen_rewrite(system, nudge, first, target, language, max_tokens):
    """One more try when a sentence left out the target word: show the model its sentence, name the word."""
    if not first.strip():
        return _gen_full(system, nudge, max_tokens)
    ask = (f"頭先嗰句冇用到「{target}」。重新寫過一句簡短口語（唔超過30字），句入面一定要自然咁原樣出現「{target}」。淨係輸出嗰句。"
           if language == "cantonese" else
           f"刚才那句没有用到「{target}」。重新写一句简短口语（不超过30个字），句子里一定要自然地原样出现「{target}」。只输出那一句。")
    resp = _client.models.generate_content(
        model=GEN_MODEL,
        contents=[
            Content(role="user", parts=[Part.from_text(text=nudge)]),
            Content(role="model", parts=[Part.from_text(text=first)]),
            Content(role="user", parts=[Part.from_text(text=ask)]),
        ],
        config=_gen_config(system, max_tokens),
    )
    _log_usage("gen_rewrite", resp)
    return (resp.text or "").strip()


def _gen_stream(system, nudge, max_tokens):
    """Token stream for the direct path (natural typewriter UX)."""
    last_chunk = None
    for chunk in _client.models.generate_content_stream(
        model=GEN_MODEL,
        contents=nudge,
        config=_gen_config(system, max_tokens),
    ):
        last_chunk = chunk
        if chunk.text:
            yield chunk.text
    if last_chunk is not None:
        _log_usage("gen_stream", last_chunk)


@functions_framework.http
def convo_live_generate_question(request):
    if request.method == "OPTIONS":
        return ("", 204, {**CORS, "Access-Control-Allow-Methods": "POST",
                          "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "3600"})
    try:
        req = request.get_json(silent=True) or {}
        logger.info(f"====== convo_live_generate_question ======\n{json.dumps(req, ensure_ascii=False)}")
        word = req.get("word")
        language = req.get("language", "cantonese")
        if not word:
            return (jsonify({"error": "word required"}), 400, CORS)
        alt = (req.get("alt") or "").strip() or None
        personal_context = (req.get("personalContext") or "").strip()
        conversation_context = (req.get("conversationContext") or "").strip()
        # A Signal message as written (entries saved since 2026-11-23); older entries send only the summary.
        quote = req.get("contextQuote")
        quote = quote if isinstance(quote, dict) and (quote.get("text") or "").strip() else None
        example_sentence = (req.get("exampleSentence") or "").strip() or None
        system, target = build_prompt(word, alt, language, personal_context, conversation_context,
                                      quote=quote, today=req.get("today"),
                                      example_sentence=example_sentence)
        max_tokens = MAX_TOKENS
        nudge = "開始。" if language == "cantonese" else "开始。"
        logger.info(f"word={word} alt={alt} language={language} target={target} "
                    f"pcLen={len(personal_context)} quote={'yes' if quote else 'no'} "
                    f"ccLen={len(conversation_context)}")
        logger.info(f"SYSTEM PROMPT:\n{system}")

        # ALT path: must actually contain `alt` -> generate whole, validate, retry, then emit.
        if alt and language == "cantonese":
            text = ""
            for attempt in range(2):  # 1 retry max — a word the model won't produce won't appear on retry either
                text = _gen_full(system, nudge, max_tokens)
                logger.info(f"alt-gen attempt {attempt}: {text}")
                if alt in text:
                    break
            else:
                logger.warning(f"alt '{alt}' not reproduced after retries for word '{word}'; emitting best effort")
            logger.info(f"FINAL (alt path): {text}")

            def gen_alt():
                yield text
            return Response(stream_with_context(gen_alt()), mimetype="text/plain; charset=utf-8",
                            headers=STREAM_HEADERS)

        # DIRECT path: real token streaming, then a check that the word made it in. A long quote can pull the
        # model off the word (1 of 25 sentences, 2026-11-24 to 27); then it rewrites once and the client swaps
        # the sentence after RETRY_MARK.
        def gen_stream():
            collected = []
            try:
                for delta in _gen_stream(system, nudge, max_tokens):
                    collected.append(delta)
                    yield delta
                first = "".join(collected)
                if not has_target(first, target):
                    logger.warning(f"target '{target}' missing from the streamed sentence, rewriting: {first}")
                    fixed = _gen_rewrite(system, nudge, first, target, language, max_tokens)
                    logger.info(f"REWRITE ({'has' if has_target(fixed, target) else 'STILL MISSING'} '{target}'): {fixed}")
                    collected = [fixed]
                    yield RETRY_MARK + fixed
            finally:
                logger.info(f"FINAL (stream path): {''.join(collected)}")
        return Response(stream_with_context(gen_stream()), mimetype="text/plain; charset=utf-8",
                        headers=STREAM_HEADERS)
    except Exception as e:  # noqa: BLE001
        status = getattr(e, "code", None)
        body = getattr(e, "response_json", None) or str(e)
        logger.error(f"error (model={GEN_MODEL}, status={status}): {body}\n{traceback.format_exc()}")
        return (jsonify({"error": str(e), "model": GEN_MODEL, "status": status, "body": body}), 500, CORS)
