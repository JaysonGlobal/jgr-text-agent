"""Inbox watcher: turns website lead emails in estimates@ into a first text.

Currently understands the Webmint/Typeform "New Homeowner Project Inquiry" email. Each email is handled
once (tracked in the database). Only leads that ticked the consent box are texted.
"""
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .db import KeyValue, ProcessedEmail, SessionLocal

log = logging.getLogger(__name__)

WATERMARK_KEY = "lead_inbox_watermark"
# The form email is tagged "Claude Completed" only once the lead is booked or handed to the office with a
# JobTread job (see tools.py). Emails that never get that far stay untagged so the office can follow up.
CAT_DONE = "Claude Completed"
STARTED_KEY = "lead_inbox_started"
LABELS = {
    "full name": "name", "name": "name", "email": "email", "phone": "phone",
    "property location (primary)": "street", "property location": "street", "address": "street",
    "nearest city": "city", "city": "city", "postal code": "postal_code",
    "project type": "project_type", "start timeline": "timeline", "additional notes": "notes",
    "consent": "consent",
}


def is_lead_email(msg: dict) -> bool:
    subj = (msg.get("subject") or "").lower()
    return "project inquiry" in subj and ("typeform" in subj or "thewebmint" in (msg.get("from") or "").lower())


def _plain(body: str) -> str:
    if "<" in body and ">" in body:
        body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</tr>", "\n", body)
        body = re.sub(r"<[^>]+>", " ", body)
    return html.unescape(body)


def parse_lead_email(body: str) -> dict:
    """Pull 'Label: value' fields out of the email text."""
    fields: dict[str, str] = {}
    text = _plain(body)
    for line in text.splitlines():
        m = re.match(r"\s*\*?\s*([A-Za-z ()]+?)\s*:\s*(.+?)\s*$", line)
        if not m:
            continue
        key = LABELS.get(m.group(1).strip().lower())
        if key and key not in fields:
            fields[key] = m.group(2).strip().strip("*").strip()
    # some mail clients put the label and value on separate lines
    if "name" not in fields:
        for label, key in LABELS.items():
            m = re.search(rf"(?im)^\s*{re.escape(label)}\s*:?\s*\n\s*(.+)$", text)
            if m and key not in fields:
                fields[key] = m.group(1).strip()
    if fields.get("email", "").startswith("mailto:"):
        fields["email"] = fields["email"][7:]
    fields["email"] = re.sub(r"\s*<.*?>", "", fields.get("email", "")).strip() if fields.get("email") else ""
    return fields


def lead_to_webform(fields: dict, subject: str) -> dict:
    details = []
    for key, label in [("project_type", "Project type"), ("timeline", "Start timeline"), ("notes", "Notes")]:
        if fields.get(key):
            details.append(f"{label}: {fields[key]}")
    return {
        "name": fields.get("name", ""), "phone": fields.get("phone", ""), "email": fields.get("email", ""),
        "street": fields.get("street", ""), "city": fields.get("city", ""),
        "postal_code": fields.get("postal_code", ""),
        "customer_type": "homeowner" if "homeowner" in subject.lower() else None,
        "message": "; ".join(details), "source_label": "Website form (Typeform)",
    }


def consent_given(fields: dict) -> bool:
    c = (fields.get("consent") or "").lower()
    return any(w in c for w in ("accept", "yes", "agree", "true"))


def tag_source_email(services, conv) -> bool:
    """Tag the website-form email that started this conversation as handled. Never raises."""
    src = (conv.state or {}).get("source_email")
    if not src or src.get("tagged"):
        return False
    try:
        services.graph.add_category(src["mailbox"], src["graph_id"], CAT_DONE, src.get("categories"))
    except Exception as e:      # tagging is a nicety; never stop the conversation over it
        log.warning("could not tag lead email for conversation %s (will retry): %s", conv.id, e)
        _queue_retry(conv.id)
        return False
    st = dict(conv.state or {})
    st["source_email"] = {**src, "tagged": True}
    conv.state = st
    return True


RETRY_KEY = "tag_retry_queue"


def _queue_retry(conv_id: int) -> None:
    with SessionLocal() as s:
        kv = s.get(KeyValue, RETRY_KEY)
        q = json.loads(kv.value) if kv and kv.value else {}
        q.setdefault(str(conv_id), datetime.now(timezone.utc).isoformat())
        if kv is None:
            s.add(KeyValue(key=RETRY_KEY, value=json.dumps(q)))
        else:
            kv.value = json.dumps(q)
        s.commit()


def retry_tags(now: datetime, services=None) -> int:
    """Try again to tag emails whose tag failed (e.g. Microsoft hiccup). Gives up after a day."""
    from .db import Conversation
    from .services import get_services
    services = services or get_services()
    with SessionLocal() as s:
        kv = s.get(KeyValue, RETRY_KEY)
        q = json.loads(kv.value) if kv and kv.value else {}
    if not q:
        return 0
    done, keep = 0, {}
    for cid, since in q.items():
        with SessionLocal() as s:
            conv = s.get(Conversation, int(cid))
            src = (conv.state or {}).get("source_email") if conv else None
            if not src or src.get("tagged"):
                continue
            try:
                services.graph.add_category(src["mailbox"], src["graph_id"], CAT_DONE, src.get("categories"))
            except Exception as e:
                if now - datetime.fromisoformat(since) < timedelta(days=1):
                    keep[cid] = since
                else:
                    log.error("gave up tagging lead email for conversation %s: %s", cid, e)
                continue
            st = dict(conv.state or {})
            st["source_email"] = {**src, "tagged": True}
            conv.state = st
            s.commit()
            done += 1
    with SessionLocal() as s:
        kv = s.get(KeyValue, RETRY_KEY)
        kv.value = json.dumps(keep)
        s.commit()
    return done


def poll_lead_inbox(now: datetime, services=None) -> int:
    """Check the lead inbox for new form emails and start a text conversation for each. Returns count texted."""
    from .conversation import record_webform, send_first_text
    from .services import get_services
    services = services or get_services()
    mailbox = services.cfg.lead_inbox
    if not mailbox:
        return 0
    with SessionLocal() as session:
        wm = session.get(KeyValue, WATERMARK_KEY)
        if wm is None:       # first run: start from now, never text old leads
            session.add(KeyValue(key=WATERMARK_KEY, value=now.isoformat()))
            session.add(KeyValue(key=STARTED_KEY, value=now.isoformat()))
            session.commit()
            return 0
        since = datetime.fromisoformat(wm.value) - timedelta(minutes=10)
        st = session.get(KeyValue, STARTED_KEY)
        started_at = datetime.fromisoformat(st.value) if st else None
        if started_at and since < started_at:
            since = started_at   # never reach back past the moment the watcher was switched on
    msgs = services.graph.inbox_messages_since(mailbox, since)
    started = 0
    newest = None
    for msg in msgs:
        newest = max(newest, msg["received"]) if newest else msg["received"]
        with SessionLocal() as session:
            if session.get(ProcessedEmail, msg["id"]):
                continue
            result = "ignored (not a lead email)"
            conv_id = None
            if is_lead_email(msg):
                fields = parse_lead_email(msg["body"])
                if not fields.get("phone"):
                    result = "lead email without a phone number"
                elif not consent_given(fields):
                    result = "no texting consent"
                else:
                    result = "pending"
            session.add(ProcessedEmail(message_id=msg["id"][:255], received_at=msg["received"], result=result))
            session.commit()
        if result == "pending":
            form = lead_to_webform(fields, msg["subject"])
            if msg.get("graph_id"):
                form["source_email"] = {"mailbox": mailbox, "graph_id": msg["graph_id"],
                                        "categories": msg.get("categories") or []}
            conv_id = record_webform(form)
            with SessionLocal() as session:
                pe = session.get(ProcessedEmail, msg["id"][:255])
                pe.result = f"texted (conversation {conv_id})" if conv_id else "already in a conversation"
                session.commit()
            texted = bool(conv_id) and send_first_text(conv_id, services)
            if texted:
                started += 1
            with SessionLocal() as session:
                pe = session.get(ProcessedEmail, msg["id"][:255])
                if conv_id and not texted:
                    pe.result = f"not texted (conversation {conv_id}; test mode, after hours or error)"
                session.commit()
            log.info("lead email %s -> %s (texted=%s)", msg["subject"], conv_id, texted)
    if newest:
        with SessionLocal() as session:
            wm = session.get(KeyValue, WATERMARK_KEY)
            if datetime.fromisoformat(wm.value) < newest:
                wm.value = newest.isoformat()
                session.commit()
    return started
