"""Handles incoming texts and website leads, decides whether the AI or a person answers, and sends replies."""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .agent import run_agent_turn
from .alerts import alert_staff
from .db import Conversation, Message, SessionLocal, get_or_create_conversation, utcnow
from .config import config
from .rules import SETTINGS, TZ, normalize_postal, to_e164

log = logging.getLogger(__name__)

STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt out"}
START_WORDS = {"start", "unstop", "yes"}
_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()

FALLBACK_REPLY = ("Thanks for your message! I've passed it to our office and a team member will get back "
                  "to you shortly.")


def _lock_for(conv_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(conv_id, threading.Lock())


def with_greeting(conv: Conversation, reply: str) -> str:
    """Put the fixed greeting (settings.json > texting > greeting) in front of the first text we send."""
    if any(m.author in ("agent", "staff") for m in conv.messages):
        return reply
    greeting = SETTINGS["texting"].get("greeting", "").strip()
    return f"{greeting}\n\n{reply}".strip() if greeting else reply


def lookup_existing(services, phone: str):
    """JobTread customers with this phone. In test mode, test phones always look like brand-new customers."""
    if services.cfg.test_mode and phone in services.cfg.test_phones:
        return []
    return services.jobtread.find_by_phone(phone)


def allowed_to_text(cfg, phone: str) -> bool:
    return (not cfg.test_mode) or phone in cfg.test_phones


def within_outbound_hours(now: datetime) -> bool:
    t = SETTINGS["texting"]
    h = now.astimezone(TZ).hour
    return t["earliestOutboundHour"] <= h < t["latestOutboundHour"]


def send_text(session, services, conv: Conversation, body: str, author: str = "agent",
              media_url: str | None = None) -> Message | None:
    body = (body or "").strip()
    if not body:
        return None
    if conv.status == "opted_out":
        log.info("not texting %s: opted out", conv.phone[-4:])
        return None
    sid = None
    if allowed_to_text(services.cfg, conv.phone):
        try:
            sid = services.sms.send(conv.phone, body, media_url)
        except Exception as e:
            log.exception("Twilio send failed")
            alert_staff(services, conv, "[CHECK] A text could not be sent", [f"Error: {e}", f"Text: {body}"])
    else:
        log.warning("TEST_MODE: not texting %s (not in TEST_PHONES): %s", conv.phone, body)
    msg = Message(conversation_id=conv.id, direction="out", author=author, body=body, media_url=media_url,
                  twilio_sid=sid, handled=True)
    conv.updated_at = utcnow()
    session.add(msg)
    conv.messages.append(msg)
    return msg


# ---------------- inbound texts ----------------
def record_inbound(phone: str, body: str, sid: str | None, media_urls: list[str]) -> int | None:
    """Save an incoming text. Returns the conversation id to process, or None if nothing to do."""
    e164 = to_e164(phone) or phone
    with SessionLocal() as session:
        if sid and session.scalar(select(Message).where(Message.twilio_sid == sid)):
            return None                                   # Twilio retried a webhook we already have
        word = (body or "").strip().lower()
        if word == "reset" and config.test_mode and e164 in config.test_phones:
            # Test mode: a test phone texting RESET starts over as a brand-new customer
            old_conv = session.scalar(select(Conversation).where(Conversation.phone == e164))
            if old_conv:
                session.delete(old_conv)
                session.commit()
            return -1
        conv = get_or_create_conversation(session, e164)
        text = body or ""
        if media_urls:
            text += ("\n" if text else "") + f"[sent {len(media_urls)} photo(s)]"
        msg = Message(conversation_id=conv.id, direction="in", author="customer", body=text,
                      media_url=media_urls[0] if media_urls else None, twilio_sid=sid)
        session.add(msg)
        conv.updated_at = utcnow()
        if word in STOP_WORDS:
            conv.status, msg.handled = "opted_out", True
            session.commit()
            return None
        if word in START_WORDS and conv.status == "opted_out":
            conv.status = "agent"
        session.commit()
        return conv.id


def process_conversation(conv_id: int, services, debounce: float | None = None) -> None:
    """Answer any unanswered texts in a conversation (waits briefly so back-to-back texts get one reply)."""
    debounce = services.cfg.debounce_seconds if debounce is None else debounce
    if debounce:
        time.sleep(debounce)
    with _lock_for(conv_id):
        with SessionLocal() as session:
            conv = session.get(Conversation, conv_id)
            pending = [m for m in conv.messages if m.direction == "in" and not m.handled]
            if not pending or conv.status == "opted_out":
                return
            if not allowed_to_text(services.cfg, conv.phone):
                # Test mode: real customers' texts are saved for the office but the AI doesn't answer them.
                for m in pending:
                    m.handled = True
                log.warning("TEST_MODE: ignoring text from %s (not in TEST_PHONES)", conv.phone)
                session.commit()
                return
            try:
                _answer(session, conv, pending, services)
            except Exception as e:
                log.exception("agent failed on conversation %s", conv_id)
                session.rollback()
                conv = session.get(Conversation, conv_id)
                for m in conv.messages:
                    if m.direction == "in":
                        m.handled = True
                if conv.status in ("agent", "handed_off"):
                    conv.status = "staff"
                    conv.handoff_reason = f"Agent error: {e}"
                    send_text(session, services, conv, FALLBACK_REPLY)
                    alert_staff(services, conv, "[CHECK] Text agent error - please reply by hand", [str(e)],
                                urgent=True)
            session.commit()


def _answer(session, conv: Conversation, pending: list[Message], services) -> None:
    now = datetime.now(timezone.utc)
    for m in pending:
        m.handled = True

    if conv.status == "handed_off":
        # The office has the lead but nobody has replied yet: the AI still answers simple questions.
        alert_staff(services, conv, "Customer texted again (lead with the office)", [m.body for m in pending],
                    urgent=conv.urgent)
        try:
            since = datetime.fromisoformat((conv.state or {}).get("handed_off_at"))
        except (TypeError, ValueError):
            since = now
        def _utc(dt):
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        after = sum(1 for m in conv.messages if m.author == "agent" and m.created_at and _utc(m.created_at) >= since)
        if after <= SETTINGS["texting"].get("maxRepliesAfterHandoff", 6):
            reply, media = run_agent_turn(session, conv, services, now=now)
            send_text(session, services, conv, reply or "Thanks! I've passed that on to our team.", media_url=media)
            return
        conv.status = "staff"          # enough back-and-forth: leave it to a person

    if conv.status == "staff":
        # A person owns this thread. Let the office know; acknowledge at most every N hours.
        alert_staff(services, conv, "Customer replied (staff conversation)", [m.body for m in pending],
                    urgent=conv.urgent)
        hours = SETTINGS["texting"]["afterHandoffAckHours"]
        if not conv.last_ack_at or now - conv.last_ack_at > timedelta(hours=hours):
            last_staff = next((m for m in reversed(conv.messages) if m.author == "staff"), None)
            if not last_staff or now - last_staff.created_at > timedelta(hours=1):
                send_text(session, services, conv, "Thanks! I've passed your message to our team and someone "
                                                   "will get back to you shortly.")
                conv.last_ack_at = now
        return

    if "jobtread_matches" not in (conv.state or {}):
        try:
            matches = lookup_existing(services, conv.phone)
        except Exception as e:
            log.error("JobTread lookup failed: %s", e)
            matches = "lookup failed"
        st = dict(conv.state or {})
        st["jobtread_matches"] = matches
        conv.state = st

    agent_msgs = sum(1 for m in conv.messages if m.author == "agent")
    if agent_msgs >= SETTINGS["texting"]["maxAgentMessagesBeforeHandoff"] and not (conv.state or {}).get("booked"):
        conv.status, conv.handoff_reason = "staff", "Long conversation without a booking"
        send_text(session, services, conv, "Thanks for your patience! I'm passing this to a team member who "
                                           "will text or call you shortly.")
        alert_staff(services, conv, "Long text conversation needs a person", [conv.handoff_reason])
        return

    reply, media = run_agent_turn(session, conv, services, now=now)
    send_text(session, services, conv, with_greeting(conv, reply or FALLBACK_REPLY), media_url=media)


# ---------------- website form leads ----------------
def record_webform(data: dict) -> int | None:
    phone = to_e164(data.get("phone"))
    if not phone:
        return None
    with SessionLocal() as session:
        conv = get_or_create_conversation(session, phone, source="webform")
        lead = dict(conv.lead or {})
        name = (data.get("name") or "").strip()
        if name and not lead.get("first_name"):
            parts = name.split()
            lead["first_name"] = parts[0]
            if len(parts) > 1:
                lead["last_name"] = " ".join(parts[1:])
        for src, dst in [("first_name", "first_name"), ("last_name", "last_name"), ("email", "email"),
                         ("street", "street"), ("address", "street"), ("city", "city")]:
            if data.get(src) and not lead.get(dst):
                lead[dst] = str(data[src]).strip()
        if data.get("postal_code"):
            lead["postal_code"] = normalize_postal(data["postal_code"]) or data["postal_code"]
        lead.setdefault("lead_source", SETTINGS["leadSources"]["webFormDefault"])
        conv.lead = lead
        if data.get("customer_type") and not lead.get("customer_type"):
            lead["customer_type"] = data["customer_type"]
        conv.lead = lead
        note = f"{data.get('source_label') or 'Website form'} submitted. Details: " + (data.get("message") or "(none)")
        session.add(Message(conversation_id=conv.id, direction="in", author="system", body=note, handled=True))
        already_talking = any(m.direction == "out" for m in conv.messages)
        if already_talking or conv.status != "agent":
            # Don't start a second conversation with someone we're already texting; tell the office instead.
            session.commit()
            alert_staff(services_for_alert(), conv, "Form submitted by someone already in a text conversation",
                        [note])
            return None
        if data.get("source_email"):
            st = dict(conv.state or {})
            st["source_email"] = data["source_email"]
            conv.state = st
        conv.pending_first_text = True
        session.commit()
        return conv.id


def services_for_alert():
    from .services import get_services
    return get_services()


def send_first_text(conv_id: int, services) -> bool:
    """First outbound text for a website lead (only during outbound hours). True if a text went out."""
    with _lock_for(conv_id):
        with SessionLocal() as session:
            conv = session.get(Conversation, conv_id)
            if not conv.pending_first_text or conv.status != "agent":
                return False
            if not within_outbound_hours(datetime.now(timezone.utc)):
                return False
            conv.pending_first_text = False
            if not allowed_to_text(services.cfg, conv.phone):
                log.warning("TEST_MODE: not texting website lead %s", conv.phone)
                session.commit()
                return False
            sent = False
            try:
                if "jobtread_matches" not in (conv.state or {}):
                    try:
                        st = dict(conv.state or {})
                        st["jobtread_matches"] = lookup_existing(services, conv.phone)
                        conv.state = st
                    except Exception as e:
                        log.error("JobTread lookup failed: %s", e)
                reply, media = run_agent_turn(
                    session, conv, services,
                    extra_instruction="The customer just filled in the website contact form. Send the first text: "
                                      "confirm what they asked about and ask the next question you need. "
                                      "(The greeting is added automatically.)")
                sent = send_text(session, services, conv, with_greeting(conv, reply), media_url=media) is not None
            except Exception as e:
                log.exception("first text failed")
                session.rollback()
                conv = session.get(Conversation, conv_id)
                conv.pending_first_text = False
                conv.status = "staff"
                alert_staff(services, conv, "[CHECK] Website lead not texted - please follow up", [str(e)])
            session.commit()
            return sent
