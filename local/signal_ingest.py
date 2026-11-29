#!/opt/venv/bin/python
"""
Signal ingestion (runs on the convo-live-signal VM, hourly via cron), and the topic grouping that the
workstation feed for the other apps imports.

`signal-cli receive` -> the run's messages are grouped by conversation: one group, or one person, with the
owner's own messages from their phone (sync messages, sender "me") alongside the incoming ones. One LLM_MODEL
call per conversation sorts the new messages into topics. A topic is kept only if, taken as a whole, it has
something to talk about. A topic whose subject is sensitive (health, intimate life, family conflict, money,
legal trouble, grief, confidences, credentials) is dropped whole, a single sensitive message is dropped from its
topic, and a digit backstop runs after the model. A kept topic is one Firestore `context_entries` doc with a
title, a summary and its latest messages as written, each with sender, time, the message it replies to and a
shared link. New messages that continue a conversation's open topic (its last message under 12 hours earlier)
join it. An edit updates the stored copy; a sender's delete-for-everyone removes it.
A Firestore TTL policy deletes every entry 30 days after `createdAt` (scripts/setup_infra.sh).
Uses the VM's attached SA (convo-live-signal: datastore.user + aiplatform.user).
"""
import datetime
import hashlib
import json
import os
import shutil
import subprocess

import google.auth
import google.auth.transport.requests
import requests
from google.cloud import firestore

# cron runs with a bare PATH (/usr/bin:/bin) that omits /usr/local/bin, so resolve signal-cli's
# absolute path here — a bare "signal-cli" raised FileNotFoundError on every cron run.
SIGNAL_CLI = shutil.which("signal-cli") or "/usr/local/bin/signal-cli"
SIGNAL_ACCOUNTS = "/root/.local/share/signal-cli/data/accounts.json"
_creds, _adc_project = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
PROJECT = os.getenv("PROJECT_ID") or _adc_project or "your-gcp-project"  # on the VM: derived from ADC
LLM_MODEL = "google/gemini-3.5-flash-lite"
LLM_URL = (f"https://aiplatform.googleapis.com/v1/projects/{PROJECT}"
            "/locations/global/endpoints/openapi/chat/completions")
db = firestore.Client(project=PROJECT)
UTC = datetime.timezone.utc
TOPIC_OPEN = datetime.timedelta(hours=12)  # a topic takes new messages until its conversation is quiet this long
TOPIC_MESSAGES = 15                        # a topic keeps its latest messages
REFS_KEPT = 300                            # message ids remembered per topic, so a re-run never adds one twice

SENSITIVE_KINDS = (
    "- credential: a password, passcode, PIN, 2FA or one-time code, credential or API key; a financial "
    "account, card, routing or CVV number; an SSN, national ID, passport or driver's license number; or "
    "a full home address.\n"
    "- health: anyone's illness, injury, diagnosis, test result, medication, therapy, mental health, "
    "disability, pregnancy or fertility, including a message that implies one, such as a support group, "
    "clinic, therapist or program someone belongs to.\n"
    "- intimate: sex, dating or an intimate relationship.\n"
    "- conflict: trouble in a marriage or a family, or a child's troubles at school.\n"
    "- money: money trouble or debt, or what the user or someone they know earns or owes.\n"
    "- legal: legal trouble, the police, a lawsuit or immigration status.\n"
    "- grief: a death, a funeral or someone's grief.\n"
    "- confidential: anything said in confidence; work matters that aren't public; a job search, "
    "application, interview or offer of the user or someone they know (news about jobs in general is "
    "fine).\n")

TOPIC_SYS = (
    "You sort the new messages from one conversation into topics for a language-learning app, which turns "
    "each kept topic into a conversation prompt, such as asking the user about what was said. The "
    "conversation is a chat, an email thread, or the chat-list previews of one conversation.\n"
    "Input: source (the app: signal, whatsapp, messenger, messages, google_chat or email); chat (the group's "
    "name, or null for a conversation with one person); conversation (only for previews: the conversation's "
    "name); open_topic (the topic this conversation was on in the last 12 hours, with its title and latest "
    "messages; null if none); messages (the new messages in order, each with i, its index; sender, where "
    "\"me\" is the user; to; text, where an email's subject is its first line; replyTo; link; preview, true "
    "when text is only a chat-list preview that may be cut off and whose sender isn't known). \"@me\" in a "
    "text is the user.\n"
    "1. Group the new messages into topics. Messages about one subject belong together even when each is "
    "short, like a question and its answer. A message that continues open_topic's subject goes in a topic "
    "with continues_open true.\n"
    "2. Keep a topic when, taken as a whole, a friend could ask a specific follow-up question about it: news "
    "about someone, a plan or an event, a trip, an opinion, a story, a question with real substance, or an "
    "article, newsletter or announcement with something in it to talk about. Where it came from doesn't "
    "matter: anything that reached the user counts, newsletters and a business's mail included, as long as "
    "it isn't sensitive. Don't keep a topic that holds only greetings, thanks, acknowledgments, emoji or "
    "logistics with no story. Messages that continue open_topic need no more content than that.\n"
    "3. Set a topic's sensitive to true, with its kind, when its subject is one of the kinds below. When only "
    "some of its messages hold one, list those messages in sensitive_messages with their kind instead:\n"
    + SENSITIVE_KINDS +
    "Everyday news, plans, trips, opinions, jokes and stories stay eligible.\n"
    "4. For each kept topic, write a title of 6 words or fewer and a summary: one English sentence of 25 "
    "words or fewer naming who said or did what, calling the user 'the user'. A topic that continues "
    "open_topic gets a title and summary for the whole topic.\n"
    "5. For each preview message, work out who wrote it: \"me\" for the user (a line starting You:), else "
    "the name shown, else the conversation's name. Put it in senders. For previews, also say whether the "
    "conversation is a group (is_group).\n"
    'Return only a JSON object: {"topics": [{"messages": [indexes], "continues_open": true or false, '
    '"keep": true or false, "sensitive": true or false, "kind": "a kind above, or empty", "title": "...", '
    '"summary": "...", "reason": "why, in 12 words or fewer"}], "sensitive_messages": [{"i": index, '
    '"kind": "..."}], "senders": {"index": "name"}, "is_group": true or false}. Every new message appears '
    'in one topic or in sensitive_messages.')


def _token():
    _creds.refresh(google.auth.transport.requests.Request())
    return _creds.token


def _llm_json(system, payload, max_tokens):
    r = requests.post(LLM_URL, timeout=120,
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"},
        json={"model": LLM_MODEL, "temperature": 0, "max_tokens": max_tokens,
              "response_format": {"type": "json_object"},
              "messages": [{"role": "system", "content": system},
                           {"role": "user", "content": json.dumps(payload, ensure_ascii=False, default=str)}]})
    if r.status_code != 200:
        raise RuntimeError(f"{LLM_MODEL} returned {r.status_code}: {r.text}")
    content = r.json()["choices"][0]["message"].get("content")
    if not content:
        raise RuntimeError(f"{LLM_MODEL} returned no content: {r.text}")
    return json.loads(content)


def split_topics(source, chat, open_topic, items, conversation=None):
    """LLM_MODEL's grouping of one conversation's new messages into topics (see TOPIC_SYS)."""
    payload = {"source": source, "chat": chat, "open_topic": open_topic,
               **({"conversation": conversation} if conversation else {}),
               "messages": [{"i": i, "sender": it["sender"], "to": it.get("to"), "text": it["text"],
                             "replyTo": it.get("replyTo"), "link": it.get("link"),
                             **({"preview": True} if it.get("preview") else {})}
                            for i, it in enumerate(items)]}
    return _llm_json(TOPIC_SYS, payload, 2000)


def _looks_sensitive(text):
    """Deterministic safety net under the LLM screen (not semantic parsing): true if a long digit run
    (card/account/routing, 11+) or an SSN-shaped 3-2-4 group is in the text."""
    groups, cur = [], ""
    for ch in text:
        if ch.isdigit():
            cur += ch
        else:
            if cur:
                groups.append(cur)
                cur = ""
    if cur:
        groups.append(cur)
    if any(len(g) >= 11 for g in groups):
        return True
    return any(len(groups[i]) == 3 and len(groups[i + 1]) == 2 and len(groups[i + 2]) == 4
               for i in range(len(groups) - 2))


def _scannable(item):
    """Every stored text field, with link tokens left out: a URL's long post ID isn't an account number."""
    parts = [item["text"], (item.get("replyTo") or {}).get("text") or "",
             (item.get("link") or {}).get("title") or "", (item.get("link") or {}).get("description") or ""]
    words = " ".join(parts).split()
    return " ".join(w for w in words if "://" not in w)  # a link can sit inside "(...)" or "<...>"


def _message(it):
    """A stored message: the words as written, who sent it, when, and what it answers or shares."""
    return {"ref": str(it["ref"])[:300], "sender": it["sender"], "to": it.get("to"), "text": it["text"][:2000],
            "sentAt": it["sentAt"], "replyTo": it.get("replyTo"), "link": it.get("link"),
            "preview": bool(it.get("preview"))}


def _transcript(messages):
    return "\n".join(f"{m['sender']}: {m['text']}" for m in messages)


def _topic_fields(messages, title, summary):
    """The fields that follow a topic's messages. `quote` and `sender` keep older clients working."""
    last = messages[-1]
    return {"messages": messages, "quote": _transcript(messages), "title": title or "",
            "text": summary or _transcript(messages)[:200], "sender": last["sender"], "to": last.get("to"),
            "sentAt": last["sentAt"], "lastAt": last["sentAt"],
            "preview": any(m.get("preview") for m in messages)}


def ingest_conversation(source, conv, chat, partner, items, emit, conversation=None):
    """Sort one conversation's new messages into topics and store the kept ones. Each item holds ref, sentAt
    (an aware datetime), sender, to, text, replyTo, link and preview. `chat` names a group; `partner` names
    the one person in a direct conversation. For chat-list previews, pass `conversation` (its name) and the
    model says which it is. `emit` logs a payload dict; sensitive messages are logged by kind only."""
    counts = {}

    def count(key, n=1):
        counts[key] = counts.get(key, 0) + n

    key = f"{source}:{conv}"
    col = db.collection("context_entries")
    topics = list(col.where(filter=firestore.FieldFilter("conv", "==", key)).stream())
    known = {r for d in topics for r in (d.to_dict().get("refs") or [])}
    items = sorted((it for it in items if str(it["ref"])[:300] not in known), key=lambda it: it["sentAt"])
    if not items:
        return counts
    latest = max(topics, key=lambda d: d.to_dict().get("lastAt") or datetime.datetime.min.replace(tzinfo=UTC),
                 default=None)
    open_doc = None
    if latest is not None and latest.to_dict().get("lastAt") is not None:
        if items[0]["sentAt"] - latest.to_dict()["lastAt"] <= TOPIC_OPEN:
            open_doc = latest
    open_topic = None
    if open_doc is not None:
        od = open_doc.to_dict()
        open_topic = {"title": od.get("title"),
                      "messages": [{"sender": m["sender"], "text": m["text"]} for m in (od.get("messages") or [])[-6:]]}
    verdict = split_topics(source, chat, open_topic, items, conversation)
    if conversation:  # a preview stream: the model says whether it's a group
        chat, partner = (conversation, None) if verdict.get("is_group") is True else (None, conversation)
    senders = {str(k): str(v) for k, v in (verdict.get("senders") or {}).items()}
    placed = set()
    for x in verdict.get("sensitive_messages") or []:
        try:
            i = int(x.get("i"))
        except (TypeError, ValueError, AttributeError):
            continue
        if 0 <= i < len(items) and i not in placed:
            placed.add(i)
            count("sensitive")
            emit({"source": source, "conv": key, "action": "dropped", "sensitive": True,
                  "kind": str(x.get("kind") or "")[:20]})
    for t in verdict.get("topics") or []:
        idx = []
        for i in t.get("messages") or []:
            try:
                i = int(i)
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(items) and i not in placed:
                idx.append(i)
                placed.add(i)
        if not idx:
            continue
        if t.get("sensitive") is True:
            # Never log a sensitive message, not even inside the model's reason; the kind is enough.
            count("sensitive", len(idx))
            emit({"source": source, "conv": key, "action": "dropped", "sensitive": True,
                  "kind": str(t.get("kind") or "")[:20], "messages": len(idx)})
            continue
        msgs = []
        for i in idx:
            it = dict(items[i])
            if it.get("preview"):
                it["sender"] = senders.get(str(i)) or conversation or "someone"
            if _looks_sensitive(_scannable(it)):
                count("sensitive")
                emit({"source": source, "conv": key, "action": "dropped", "sensitive": True, "backstop": True})
                continue
            msgs.append(_message(it))
        if not msgs:
            continue
        title, summary = str(t.get("title") or "")[:80], str(t.get("summary") or "")[:300]
        if t.get("continues_open") is True and open_doc is not None:
            od = open_doc.to_dict()
            merged = ((od.get("messages") or []) + msgs)[-TOPIC_MESSAGES:]
            refs = ((od.get("refs") or []) + [m["ref"] for m in msgs])[-REFS_KEPT:]
            fields = _topic_fields(merged, title or od.get("title"), summary or od.get("text"))
            open_doc.reference.update({**fields, "refs": refs})
            open_doc = open_doc.reference.get()
            count("appended", len(msgs))
            emit({"source": source, "conv": key, "action": "appended", "topic": open_doc.id,
                  "title": fields["title"], "messages": msgs, "verdict": t})
        elif t.get("keep") is True:
            doc = col.document()
            doc.set({**_topic_fields(msgs[-TOPIC_MESSAGES:], title, summary), "kind": "topic",
                     "source": source, "conv": key, "chat": chat, "partner": partner,
                     "refs": [m["ref"] for m in msgs][-REFS_KEPT:], "firstAt": msgs[0]["sentAt"],
                     "sourceRef": key[:300], "createdAt": firestore.SERVER_TIMESTAMP,
                     "usedCantoneseAt": None, "usedMandarinAt": None})
            count("topics")
            count("kept", len(msgs))
            emit({"source": source, "conv": key, "action": "new_topic", "topic": doc.id, "title": title,
                  "chat": chat, "partner": partner, "messages": msgs, "verdict": t})
        else:
            count("dropped", len(msgs))
            emit({"source": source, "conv": key, "action": "dropped", "messages": msgs, "verdict": t})
    unplaced = len(items) - len(placed)
    if unplaced:
        count("unplaced", unplaced)
        emit({"source": source, "conv": key, "action": "unplaced", "count": unplaced})
    return counts


def _topic_with(ref):
    hits = list(db.collection("context_entries")
                .where(filter=firestore.FieldFilter("refs", "array_contains", str(ref))).limit(1).stream())
    return hits[0] if hits else None


def _legacy_doc(ref):
    """A Signal message stored on its own, before topics (2026-11-23 to 29): doc id from its timestamp."""
    return db.collection("context_entries").document(
        "e" + hashlib.sha1(f"signal:{ref}".encode("utf-8")).hexdigest()[:20])


def _rewrite(doc, msgs):
    if not msgs:
        doc.reference.delete()
        return
    d = doc.to_dict()
    doc.reference.update(_topic_fields(msgs, d.get("title"), d.get("text")))


def remove_message(ref, emit):
    """The sender deleted a message for everyone, so take it out of its topic (or delete the old entry)."""
    doc = _topic_with(ref)
    if doc is not None:
        _rewrite(doc, [m for m in (doc.to_dict().get("messages") or []) if m.get("ref") != str(ref)])
        emit({"action": "removed", "topic": doc.id, "ref": str(ref), "why": "sender deleted it"})
        return True
    legacy = _legacy_doc(ref)
    if legacy.get().exists:
        legacy.delete()
        emit({"action": "removed", "ref": str(ref), "why": "sender deleted it"})
        return True
    return False


def edit_message(source, chat, item, emit):
    """An edit replaces the stored copy. The edited words get the same screen as a new message: if they're
    sensitive now, the message leaves its topic."""
    doc = _topic_with(item["ref"])
    if doc is None:
        legacy = _legacy_doc(item["ref"])
        if legacy.get().exists:
            legacy.delete()  # the old one-message entries can't be re-screened cheaply; drop the stale copy
            emit({"action": "removed", "ref": str(item["ref"]), "why": "edited before topics existed"})
        return False
    v = split_topics(source, chat, None, [item])
    flagged = (any(t.get("sensitive") is True for t in v.get("topics") or [])
               or bool(v.get("sensitive_messages")) or _looks_sensitive(_scannable(item)))
    msgs = doc.to_dict().get("messages") or []
    if flagged:
        msgs = [m for m in msgs if m.get("ref") != str(item["ref"])]
        emit({"action": "removed", "topic": doc.id, "ref": str(item["ref"]), "why": "edit is sensitive"})
    else:
        for m in msgs:
            if m.get("ref") == str(item["ref"]):
                m.update(text=item["text"][:2000], replyTo=item.get("replyTo"), link=item.get("link"))
        emit({"action": "edited", "topic": doc.id, "ref": str(item["ref"]), "text": item["text"]})
    _rewrite(doc, msgs)
    return True


# ---- Signal ----

def _accounts():
    """[(number, uuid)] of the linked account(s), from signal-cli's own account file."""
    try:
        with open(SIGNAL_ACCOUNTS) as f:
            return [(a.get("number"), a.get("uuid")) for a in json.load(f).get("accounts", [])]
    except FileNotFoundError:
        return []


def _names(number, accounts):
    """uuid/number -> the contact's name; the linked account itself -> "me"."""
    out = subprocess.run([SIGNAL_CLI, "-a", number, "-o", "json", "listContacts"],
                         capture_output=True, text=True, timeout=120).stdout
    names = {}
    for c in json.loads(out or "[]"):
        prof = c.get("profile") or {}
        name = (c.get("name") or c.get("nickName")
                or " ".join(x for x in (prof.get("givenName"), prof.get("familyName")) if x)).strip()
        for key in (c.get("uuid"), c.get("number")):
            if key and name:
                names[key] = name
    for num, uuid in accounts:
        for key in (num, uuid):
            if key:
                names[key] = "me"
    return names


def _who(names, uuid, number):
    return names.get(uuid) or names.get(number) or "someone"


def _render_mentions(text, mentions, names):
    """Signal puts U+FFFC where an @mention goes; write the person's name there. start and length
    count UTF-16 code units, so splice in UTF-16."""
    if not text or not mentions:
        return text
    u = text.encode("utf-16-le")
    for m in sorted(mentions, key=lambda m: m.get("start", 0), reverse=True):
        s = 2 * m.get("start", 0)
        e = s + 2 * m.get("length", 0)
        u = u[:s] + f"@{_who(names, m.get('uuid'), m.get('number'))}".encode("utf-16-le") + u[e:]
    return u.decode("utf-16-le")


def _item(env, dm, names, sent=None):
    """The message as the app stores it, or None when it has no text (reactions, stickers, photos).
    `sent` is the sync record of a message the owner sent from their phone; it names the recipient."""
    text = _render_mentions(dm.get("message"), dm.get("mentions"), names)
    if not text or not text.strip():
        return None
    group = dm.get("groupInfo")
    if sent is not None:
        sender = "me"
        to = None if group else _who(names, sent.get("destinationUuid"), sent.get("destinationNumber"))
    else:
        sender = env.get("sourceName") or _who(names, env.get("sourceUuid"), env.get("sourceNumber"))
        to = None
    q = dm.get("quote") or {}
    reply = None
    if q.get("text"):
        reply = {"author": _who(names, q.get("authorUuid"), q.get("authorNumber")),
                 "text": _render_mentions(q.get("text"), q.get("mentions"), names)}
    pv = (dm.get("previews") or [{}])[0] or {}
    link = ({"url": pv.get("url"), "title": pv.get("title"), "description": pv.get("description")}
            if pv.get("url") else None)
    return {"sender": sender, "to": to, "text": text, "replyTo": reply, "link": link}


def _conversation(env, dm, sent, item):
    """(conversation id, chat, partner): the group, Note to Self, or the one person on the other side."""
    group = dm.get("groupInfo")
    if group:
        return f"g:{group.get('groupId')}", group.get("groupName") or "a group chat", None
    if sent is not None:
        if item["to"] == "me":
            return "self", "Note to Self", None
        return f"u:{sent.get('destinationUuid') or sent.get('destinationNumber')}", None, item["to"]
    return f"u:{env.get('sourceUuid') or env.get('sourceNumber')}", None, item["sender"]


def _emit(payload):
    print(json.dumps(payload, ensure_ascii=False, default=str))


def main():
    accounts = _accounts()
    if not accounts or not accounts[0][0]:
        print("no linked signal account")
        return
    number = accounts[0][0]
    names = _names(number, accounts)
    out = subprocess.run([SIGNAL_CLI, "-a", number, "-o", "json", "receive"],
                         capture_output=True, text=True, timeout=180).stdout
    counts = {}
    groups = {}  # conversation id -> {"chat", "partner", "items"}
    for line in out.splitlines():
        try:
            env = json.loads(line).get("envelope", {})
        except ValueError:
            continue
        sent = (env.get("syncMessage") or {}).get("sentMessage")
        if sent:  # sent from the owner's phone: the data message's fields sit on `sent` itself
            dm, ts, edit = sent, sent.get("timestamp"), sent.get("editMessage")
        else:
            dm, ts, edit = env.get("dataMessage"), env.get("timestamp"), env.get("editMessage")
        if edit:  # an edit replaces the stored copy of the original message
            dm, ts = edit.get("dataMessage"), edit.get("targetSentTimestamp")
        if not dm or not ts:
            continue
        gone = (dm.get("remoteDelete") or {}).get("timestamp")
        if gone:  # the sender deleted it for everyone, so drop our copy too
            if remove_message(gone, _emit):
                counts["removed"] = counts.get("removed", 0) + 1
            for g in groups.values():
                g["items"] = [it for it in g["items"] if it["ref"] != str(gone)]
            continue
        item = _item(env, dm, names, sent)
        if not item:
            continue
        conv, chat, partner = _conversation(env, dm, sent, item)
        item.update(ref=str(ts), sentAt=datetime.datetime.fromtimestamp(int(ts) / 1000, tz=UTC))
        if edit:
            pending = [it for g in groups.values() for it in g["items"] if it["ref"] == str(ts)]
            if pending:  # edited before this run stored it
                pending[0].update(text=item["text"], replyTo=item["replyTo"], link=item["link"])
            else:
                try:
                    edit_message("signal", chat, item, _emit)
                except Exception as ex:  # noqa: BLE001
                    print(f"signal edit {ts} failed: {ex}")
            continue
        groups.setdefault(conv, {"chat": chat, "partner": partner, "items": []})["items"].append(item)
    for conv, g in groups.items():
        try:
            for k, n in ingest_conversation("signal", conv, g["chat"], g["partner"], g["items"], _emit).items():
                counts[k] = counts.get(k, 0) + n
        except Exception as ex:  # noqa: BLE001 — one conversation failing must not stop the others
            counts["failed"] = counts.get("failed", 0) + len(g["items"])
            print(f"signal conversation {conv} failed: {ex}")
    print(f"signal ingest: {json.dumps(counts)}")


if __name__ == "__main__":
    main()
