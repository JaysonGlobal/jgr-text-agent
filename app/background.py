"""Runs every minute inside the web service: appointment reminders and queued first texts to website leads."""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .conversation import send_first_text, send_text, within_outbound_hours
from .db import Appointment, Conversation, SessionLocal
from .rules import SETTINGS, TZ, estimator_by_email
from .tools import ToolContext

log = logging.getLogger(__name__)


def _time_label(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%I:%M %p").lstrip("0").replace(":00", "")


def due_reminders(now: datetime) -> None:
    """Morning-of reminder and 1-hour-before reminder, each with the estimator's photo."""
    t = SETTINGS["texting"]
    mh, mm = map(int, t["morningReminderTime"].split(":"))
    hour_before = timedelta(minutes=t["hourBeforeMinutes"])
    from .services import get_services
    services = get_services()
    with SessionLocal() as session:
        appts = session.scalars(select(Appointment).where(
            Appointment.status == "booked", Appointment.start_utc > now,
            Appointment.start_utc < now + timedelta(hours=20))).all()
        for ap in appts:
            conv = ap.conversation
            start = ap.start_utc if ap.start_utc.tzinfo else ap.start_utc.replace(tzinfo=timezone.utc)
            local = start.astimezone(TZ)
            first = (conv.lead or {}).get("first_name", "")
            est = estimator_by_email(ap.estimator_email) or {"first": ap.estimator_name.split()[0]}
            photo = ToolContext(session, conv, services).photo_url(est)
            street = ap.address.split(",")[0]
            hour_due = start - now <= hour_before
            morning_at = local.replace(hour=mh, minute=mm)
            # Morning-of reminder, unless the visit is so early that the 1-hour reminder covers it.
            if (not ap.morning_sent and not hour_due and now >= morning_at
                    and start - morning_at > hour_before + timedelta(minutes=15)):
                send_text(session, services, conv,
                          f"Good morning{' ' + first if first else ''}! Reminder: {est['first']} from Jayson Global "
                          f"Roofing is coming today at {_time_label(start)} to {street}. Please be home, as "
                          f"{est['first']} may need access to your attic to check the ventilation. Reply here if anything changes.",
                          author="system", media_url=photo)
                ap.morning_sent = True
            elif not ap.hour_sent and hour_due:
                send_text(session, services, conv,
                          f"Hi{' ' + first if first else ''}, {est['first']} from Jayson Global Roofing will be at "
                          f"{street} in about an hour ({_time_label(start)}). See you soon!",
                          author="system", media_url=photo)
                ap.hour_sent = ap.morning_sent = True
        session.commit()


def queued_first_texts(now: datetime) -> None:
    if not within_outbound_hours(now):
        return
    from .services import get_services
    with SessionLocal() as session:
        ids = session.scalars(select(Conversation.id).where(Conversation.pending_first_text.is_(True))).all()
    for cid in ids:
        send_first_text(cid, get_services())


def lead_inbox(now: datetime) -> None:
    from .emailleads import poll_lead_inbox
    poll_lead_inbox(now)


def shared_rules(now: datetime) -> None:
    from .rulesfile import refresh_if_due
    refresh_if_due(now)


def email_tags(now: datetime) -> None:
    from .emailleads import retry_tags
    retry_tags(now)


def loop_forever(stop: threading.Event) -> None:
    while not stop.is_set():
        now = datetime.now(timezone.utc)
        for job in (shared_rules, lead_inbox, email_tags, due_reminders, queued_first_texts):
            try:
                job(now)
            except Exception:
                log.exception("background job %s failed", job.__name__)
        stop.wait(60)


def start_background() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=loop_forever, args=(stop,), daemon=True, name="jgr-background").start()
    return stop
