"""The actions the AI agent can take. Each one checks the business rules itself, so the AI
cannot book or create anything the rules don't allow."""
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .alerts import alert_staff
from .db import Appointment
from . import coverage
from .rules import SETTINGS, TZ, assign, normalize_postal, pretty_phone
from .scheduling import Slot, open_slots, pick_offers

log = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")

WORK_TYPES = list(SETTINGS["workTypes"].keys())

TOOL_DEFS = [
    {
        "name": "save_lead_details",
        "description": "Save details the customer has given. Call it every time you learn something new "
                       "(only include fields you learned). Saved details survive the whole conversation.",
        "input_schema": {"type": "object", "properties": {
            "first_name": {"type": "string"}, "last_name": {"type": "string"},
            "email": {"type": "string"},
            "street": {"type": "string", "description": "Street address incl. unit, e.g. '123 Main St NW'"},
            "city": {"type": "string"}, "postal_code": {"type": "string"},
            "work_type": {"type": "string", "enum": WORK_TYPES},
            "roof_type": {"type": "string", "enum": ["Shingles", "Metal", "Stone Coated Steel", "Euroshield",
                                                     "Concrete Tile", "Cedar Shakes", "Flat Roof"]},
            "customer_type": {"type": "string", "enum": ["homeowner", "builder", "property_manager", "commercial"]},
            "insurance_claim": {"type": "boolean"}, "active_leak": {"type": "boolean"},
            "lead_source": {"type": "string", "description": "How they heard about us, using one of: "
                            + ", ".join(SETTINGS["leadSources"]["job"])},
            "summary": {"type": "string", "description": "Short description of the work, e.g. "
                        "'Full shingle replacement, house + detached garage'"},
            "access_notes": {"type": "string"},
        }},
    },
    {
        "name": "check_postal_code",
        "description": "Check a postal code: service area, branch, estimator, and whether a visit can be "
                       "booked by text for the work type saved so far. Call after you have the postal code "
                       "and the type of work.",
        "input_schema": {"type": "object", "properties": {"postal_code": {"type": "string"}},
                         "required": ["postal_code"]},
    },
    {
        "name": "get_available_times",
        "description": "Get up to 3 open site-visit times for the assigned estimator. Only works when "
                       "check_postal_code said the visit can be booked by text. Optionally narrow to a date or "
                       "time of day the customer asked for. Offer the returned labels exactly.",
        "input_schema": {"type": "object", "properties": {
            "preferred_date": {"type": "string", "description": "YYYY-MM-DD"},
            "time_of_day": {"type": "string", "enum": ["any", "morning", "afternoon", "evening"]}}},
    },
    {
        "name": "book_site_visit",
        "description": "Book one of the offered times after the customer picks it. Requires first and last "
                       "name, email, street, city, postal code and work type to be saved. Creates the Outlook "
                       "invite and the JobTread job.",
        "input_schema": {"type": "object", "properties": {"slot_id": {"type": "string"}},
                         "required": ["slot_id"]},
    },
    {
        "name": "create_lead_for_office",
        "description": "For new work that can't be booked by text (repairs/leaks, inspections, insurance "
                       "claims, builders, property managers, commercial, Calgary, uncovered postal codes, or "
                       "the customer wants a call instead): creates the JobTread lead and alerts the office. "
                       "Needs at least a name and address. After this, tell the customer the office will "
                       "contact them.",
        "input_schema": {"type": "object", "properties": {
            "reason": {"type": "string"}, "urgent": {"type": "boolean"}}, "required": ["reason"]},
    },
    {
        "name": "hand_off_to_staff",
        "description": "Pass the conversation to the office with no new lead: existing customers or open "
                       "jobs, questions about current work, rescheduling or cancelling, complaints, anything "
                       "you're unsure about, or the customer asks for a person. The agent stops replying.",
        "input_schema": {"type": "object", "properties": {
            "reason": {"type": "string"}, "urgent": {"type": "boolean"}}, "required": ["reason"]},
    },
]

REQUIRED_FOR_BOOKING = ["first_name", "last_name", "email", "street", "city", "postal_code", "work_type"]


class ToolContext:
    def __init__(self, session, conv, services, now: datetime | None = None):
        self.session, self.conv, self.services = session, conv, services
        self.now = now or datetime.now(timezone.utc)
        self.media_url: str | None = None    # set when the next text should carry the estimator's photo

    # ------------- helpers -------------
    def _lead(self) -> dict:
        return dict(self.conv.lead or {})

    def _set_state(self, **kw):
        st = dict(self.conv.state or {})
        st.update(kw)
        self.conv.state = st

    def _assignment(self):
        lead = self._lead()
        a = assign(lead.get("postal_code"), lead.get("work_type"), lead.get("customer_type"))
        return coverage.apply(a, self.now)

    def _calendar_mailbox(self, est: dict) -> str:
        cfg = self.services.cfg
        return cfg.test_calendar_email if cfg.test_mode else est["email"]

    def transcript(self) -> str:
        lines = []
        for m in self.conv.messages:
            who = {"customer": "Customer", "agent": "JGR (AI)", "staff": "JGR staff"}.get(m.author, m.author)
            t = m.created_at.astimezone(TZ).strftime("%b %d %I:%M %p") if m.created_at else ""
            lines.append(f"{t} {who}: {m.body}")
        return "\n".join(lines)

    def photo_url(self, est: dict | None) -> str | None:
        if not est or not est.get("photo") or not (STATIC / "estimators" / est["photo"]).exists():
            return None
        return f"{self.services.cfg.public_base_url}/static/estimators/{est['photo']}"

    def _existing_account_id(self) -> str | None:
        matches = (self.conv.state or {}).get("jobtread_matches") or []
        if len(matches) == 1 and not matches[0].get("openJobs"):
            return matches[0].get("accountId")
        return None

    def _create_jobtread_lead(self, booked_label: str | None, visit=None) -> dict:
        if self.conv.jobtread_job_id:
            return {"jobId": self.conv.jobtread_job_id, "already": True}
        lead = self._lead()
        lead["phone"] = self.conv.phone
        try:
            res = self.services.jobtread.create_lead(lead, self._assignment(), booked_label, self.transcript(),
                                                     existing_account_id=self._existing_account_id(), visit=visit)
        except Exception as e:
            log.exception("JobTread create failed")
            alert_staff(self.services, self.conv, "[CHECK] JobTread job NOT created for a text lead",
                        [f"Error: {e}", "Please create this lead by hand."], urgent=True)
            return {"jobId": None, "error": str(e)}
        if res.get("jobId"):
            self.conv.jobtread_job_id = res["jobId"]
        return res

    # ------------- tools -------------
    def run(self, name: str, args: dict) -> dict:
        fn = getattr(self, f"tool_{name}", None)
        if not fn:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**(args or {}))
        except TypeError as e:
            return {"error": f"bad arguments: {e}"}

    def tool_save_lead_details(self, **fields) -> dict:
        lead = self._lead()
        for k, v in fields.items():
            if v in (None, ""):
                continue
            if k == "postal_code":
                v = normalize_postal(v) or v
            if k == "email":
                v = v.strip().lower()
            lead[k] = v
        self.conv.lead = lead
        missing = [k for k in REQUIRED_FOR_BOOKING if not lead.get(k)]
        return {"saved": sorted(fields.keys()), "still_missing_for_booking": missing}

    def tool_check_postal_code(self, postal_code: str) -> dict:
        p = normalize_postal(postal_code)
        if not p:
            return {"valid": False, "message": "That doesn't look like a Canadian postal code (e.g. T6E 1A1)."}
        lead = self._lead()
        lead["postal_code"] = p
        self.conv.lead = lead
        a = self._assignment()
        return {"valid": True, "postal_code": p, "in_service_area": a.in_service_area, "branch": a.branch,
                "area": a.area, "estimator": a.estimator["first"] if a.estimator else None,
                "can_book_by_text": a.can_book_online, "explanation": a.reason,
                "work_type_known": bool(lead.get("work_type"))}

    def tool_get_available_times(self, preferred_date: str | None = None, time_of_day: str = "any") -> dict:
        a = self._assignment()
        if not a.can_book_online:
            return {"error": "Can't book by text for this lead.", "explanation": a.reason}
        b = SETTINGS["booking"]
        mailbox = self._calendar_mailbox(a.estimator)
        end = self.now + timedelta(days=b["daysAhead"] + 1)
        try:
            busy = self.services.graph.busy_times(mailbox, self.now, end)
        except Exception as e:
            log.exception("calendar read failed")
            alert_staff(self.services, self.conv, "[CHECK] Text agent could not read a calendar",
                        [f"Calendar: {mailbox}", f"Error: {e}"], urgent=False)
            return {"times": [], "error": "Calendar unavailable right now. Use create_lead_for_office so the "
                                          "office books the visit, and tell the customer the office will "
                                          "text or call to set a time."}
        slots = open_slots(busy, self.now)
        pdate = None
        if preferred_date:
            try:
                pdate = date.fromisoformat(preferred_date)
            except ValueError:
                pdate = None
        offers = pick_offers(slots, pdate, time_of_day or "any")
        if not offers and pdate:
            offers = pick_offers(slots, None, time_of_day or "any")
        if not offers:
            return {"times": [], "message": f"No open times in the next {b['daysAhead']} days. "
                                            "Use create_lead_for_office so the office books it."}
        offered = [{"id": f"S{i + 1}", "start": s.start.isoformat(), "end": s.end.isoformat(),
                    "label": s.label(), "estimator_email": a.estimator["email"]} for i, s in enumerate(offers)]
        self._set_state(offered=offered)
        return {"estimator": a.estimator["first"], "visit_length_minutes": b["apptMinutes"],
                "times": [{"slot_id": o["id"], "label": o["label"]} for o in offered]}

    def tool_book_site_visit(self, slot_id: str) -> dict:
        lead = self._lead()
        missing = [k for k in REQUIRED_FOR_BOOKING if not lead.get(k)]
        if missing:
            return {"booked": False, "error": "Missing details", "missing": missing}
        if any(ap.status == "booked" for ap in self.conv.appointments):
            return {"booked": False, "error": "This customer already has a visit booked. Hand off to staff "
                                              "if they want to change it."}
        a = self._assignment()
        if not a.can_book_online:
            return {"booked": False, "error": a.reason}
        offer = next((o for o in (self.conv.state or {}).get("offered", []) if o["id"] == slot_id), None)
        if not offer or offer["estimator_email"] != a.estimator["email"]:
            return {"booked": False, "error": "Unknown or stale time. Call get_available_times again."}
        start, end = datetime.fromisoformat(offer["start"]), datetime.fromisoformat(offer["end"])
        mailbox = self._calendar_mailbox(a.estimator)
        try:
            busy = self.services.graph.busy_times(mailbox, start - timedelta(hours=1), end + timedelta(hours=1))
        except Exception as e:
            log.exception("calendar re-check failed")
            return {"booked": False, "error": "Calendar unavailable right now. Use create_lead_for_office so "
                                              "the office books the visit."}
        if not _still_free(busy, start, end):
            self._set_state(offered=[])
            return {"booked": False, "error": "That time was just taken. Apologize and offer new times."}

        est = a.estimator
        name = f"{lead['first_name']} {lead['last_name']}"
        address = f"{lead['street']}, {lead['city']}, AB {lead['postal_code']}"
        label = Slot(start, end).label()
        job = self._create_jobtread_lead(label, visit=(start, end))
        job_line = f'<p>JobTread: <a href="{job["url"]}">job {job.get("number")}</a></p>' if job.get("url") else ""
        body = (f"<p>Site visit for <b>{name}</b> — {lead.get('summary') or SETTINGS['workTypes'][lead['work_type']]['label']}</p>"
                f"<p>Phone: {pretty_phone(self.conv.phone)}<br>Address: {address}</p>{job_line}"
                f"<p>Booked by the JGR text assistant. Homeowner has been asked to be home for the visit.</p>")
        subject = f"Site Visit - {name} - {lead['street']} (Jayson Global Roofing)"
        attendees = [(lead["email"], name)]
        try:
            event_id = self.services.graph.create_event(mailbox, subject, body, start, end, address, attendees)
        except Exception as e:
            log.exception("calendar booking failed")
            alert_staff(self.services, self.conv, f"[CHECK] Calendar booking FAILED for {name}",
                        [f"Wanted: {label} with {est['name']}", f"Error: {e}", "Please book by hand."], urgent=True)
            self._mark_handed_off()
            return {"booked": False, "error": "Calendar problem. Tell the customer the office will confirm "
                                              "their time shortly. The office has been alerted."}

        local_start = start.astimezone(TZ)
        mh, mm = map(int, SETTINGS["texting"]["morningReminderTime"].split(":"))
        morning_dt = local_start.replace(hour=mh, minute=mm)
        appt = Appointment(conversation_id=self.conv.id, estimator_email=est["email"], estimator_name=est["name"],
                           calendar_email=mailbox, start_utc=start, end_utc=end, address=address,
                           graph_event_id=event_id, jobtread_job_id=job.get("jobId"),
                           morning_sent=self.now >= morning_dt,
                           hour_sent=start - self.now <= timedelta(minutes=90))
        self.session.add(appt)
        self._set_state(offered=[], booked={"label": label, "estimator": est["name"]})
        self._done_with_job(job)
        self.media_url = self.photo_url(est)
        alert_staff(self.services, self.conv, f"Visit booked: {name} with {est['first']} {label}",
                    [f"Booked {label} with {est['name']}", f"Address: {address}",
                     f"Work: {lead.get('summary') or lead['work_type']}",
                     "JobTread job created." if job.get("jobId") else "JobTread job NOT created - see log."])
        return {"booked": True, "when": label, "estimator": est["first"], "estimator_phone": est["phone"],
                "address": address, "invite_sent_to": lead["email"],
                "note": "Confirm the time and address, say an invite was emailed, and ask them to be home "
                        "(the estimator may need attic access to check ventilation, and will walk them through "
                        "options). Mention reminder texts."}

    def _done_with_job(self, job: dict) -> None:
        if job.get("jobId") or job.get("skipped"):
            from .emailleads import tag_source_email
            tag_source_email(self.services, self.conv)

    def _mark_handed_off(self) -> None:
        self.conv.status = "handed_off"
        self._set_state(handed_off_at=self.now.isoformat())

    def tool_create_lead_for_office(self, reason: str, urgent: bool = False) -> dict:
        lead = self._lead()
        if not (lead.get("first_name") or lead.get("last_name")) or not lead.get("street"):
            return {"created": False, "error": "Need at least a name and street address first."}
        a = self._assignment()
        job = self._create_jobtread_lead(None)
        self._mark_handed_off()
        self._done_with_job(job)
        self.conv.handoff_reason = reason
        self.conv.urgent = bool(urgent or lead.get("active_leak"))
        who = a.estimator["name"] if a.estimator else "Unassigned"
        alert_staff(self.services, self.conv, f"New lead for the office: {lead.get('first_name', '')} "
                    f"{lead.get('last_name', '')} ({who})",
                    [f"Reason: {reason}", f"Assignment: {a.reason}",
                     "JobTread job created." if job.get("jobId") else
                     ("JobTread writes are off (test)." if job.get("skipped") else "JobTread job NOT created.")],
                    urgent=self.conv.urgent)
        return {"created": True, "assigned_to": who,
                "note": "Tell the customer the office will contact them (soon, if urgent). Stop asking questions."}

    def tool_hand_off_to_staff(self, reason: str, urgent: bool = False) -> dict:
        self._mark_handed_off()
        self.conv.handoff_reason = reason
        self.conv.urgent = bool(urgent)
        alert_staff(self.services, self.conv, f"Text needs a person: {reason[:80]}", [f"Reason: {reason}"],
                    urgent=urgent)
        return {"handed_off": True, "note": "Tell the customer a team member will text or call them shortly."}


def _still_free(busy, start, end) -> bool:
    gap = timedelta(minutes=SETTINGS["booking"]["minGapMinutes"])
    return not any(start - gap < x.end and x.start < end + gap for x in busy)
