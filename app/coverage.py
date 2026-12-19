"""Area coverage: while an estimator is away, send their new leads to someone else.

Managers set this in the Lead Intake page (Settings > Coverage); it reaches the text agent through the
shared rules file (see rulesfile.py). /admin/coverage shows what is in effect.
Leads that come in during those dates (Alberta time) go to the covering estimator for booking and JobTread.
When the dates end, leads go back to the usual estimator automatically.
Covering by "office" means the leads stay Unassigned and the office books them.
"""
import json
import uuid
from datetime import date, datetime, timezone

from .db import KeyValue, SessionLocal
from .rules import SETTINGS, TZ, estimator_by_email

KEY = "coverage_rules"
OFFICE = "office"


def load_rules() -> list[dict]:
    """Coverage set in the Lead Intake page (shared rules file). Falls back to rules saved here."""
    if "coverage" in SETTINGS:
        return list(SETTINGS["coverage"])
    with SessionLocal() as s:
        kv = s.get(KeyValue, KEY)
        return json.loads(kv.value) if kv and kv.value else []


def save_rules(rules: list[dict]) -> None:
    with SessionLocal() as s:
        kv = s.get(KeyValue, KEY)
        if kv is None:
            s.add(KeyValue(key=KEY, value=json.dumps(rules)))
        else:
            kv.value = json.dumps(rules)
        s.commit()


def add_rule(away_email: str, cover_email: str, start: date, end: date, note: str = "") -> dict:
    if end < start:
        raise ValueError("The end date is before the start date.")
    if away_email.lower() == cover_email.lower():
        raise ValueError("Pick someone else to cover.")
    if not estimator_by_email(away_email):
        raise ValueError("Unknown estimator.")
    if cover_email != OFFICE and not (estimator_by_email(cover_email) or {}).get("active"):
        raise ValueError("The covering estimator isn't active.")
    rule = {"id": uuid.uuid4().hex[:8], "away": away_email.lower(), "cover": cover_email.lower(),
            "start": start.isoformat(), "end": end.isoformat(), "note": note.strip()}
    rules = load_rules()
    rules.append(rule)
    save_rules(rules)
    return rule


def delete_rule(rule_id: str) -> None:
    save_rules([r for r in load_rules() if r["id"] != rule_id])


def active_rule(away_email: str, today: date, rules: list[dict] | None = None) -> dict | None:
    rules = load_rules() if rules is None else rules
    for r in rules:
        if r["away"] == away_email.lower() and r["start"] <= today.isoformat() <= r["end"]:
            return r
    return None


def today_local(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(TZ).date()


def apply(assignment, now: datetime | None = None, rules: list[dict] | None = None, settings: dict = SETTINGS):
    """Swap the estimator on an Assignment if their area is being covered today."""
    est = assignment.estimator
    if not est:
        return assignment
    r = active_rule(est["email"], today_local(now), rules)
    if not r:
        return assignment
    work_bookable = assignment.can_book_online or (assignment.work_bookable and not est.get("bookOnline"))
    until = date.fromisoformat(r["end"]).strftime("%b %-d")
    if r["cover"] == OFFICE:
        assignment.estimator = None
        assignment.can_book_online = False
        assignment.reason = f"{est['name']} is away until {until}; the office books these visits."
        return assignment
    cover = estimator_by_email(r["cover"], settings)
    if not cover or not cover.get("active"):
        return assignment
    assignment.estimator = cover
    assignment.can_book_online = bool(cover.get("bookOnline") and work_bookable)
    assignment.reason = (f"{est['name']} is away until {until}; {cover['name']} is covering. "
                         + ("Visit can be booked by text." if assignment.can_book_online
                            else "The office books this visit."))
    return assignment
