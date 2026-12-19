"""Business rules: who gets a lead, what JobTread fields it gets, whether it can be booked online.

Mirrors the phone-lead script so text and phone leads land in JobTread the same way:
- Homeowner (retail) leads are assigned by postal code to the estimator whose list holds it.
- Service (SVC) and inspection jobs, builders, property managers, commercial work and postal codes
  nobody covers stay "Unassigned" for the office.
- Only assigned leads whose estimator has bookOnline=true, for bookable work types, can be booked by text.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
import zoneinfo
from zoneinfo import ZoneInfo

# Use the pip "tzdata" package (kept current in requirements.txt) rather than the server's own copy,
# so Alberta's time rules are always the latest. Alberta has been on UTC-6 year-round since 2026.
try:
    import tzdata  # noqa: F401
    zoneinfo.reset_tzpath(to=[])
except ImportError:
    pass

SETTINGS_PATH = Path(__file__).with_name("settings.json")


def load_settings(path: Path = SETTINGS_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


SETTINGS = load_settings()
TZ = ZoneInfo(SETTINGS["timezone"])

POSTAL_RE = re.compile(r"^\s*([A-Za-z]\d[A-Za-z])\s*-?\s*(\d[A-Za-z]\d)?\s*$")


def normalize_postal(postal: str | None) -> str | None:
    """'t6e 1a1' -> 'T6E 1A1'; 'T6E' -> 'T6E'. Returns None if it isn't a Canadian postal code."""
    if not postal:
        return None
    m = POSTAL_RE.match(postal)
    if not m:
        return None
    fsa, ldu = m.group(1).upper(), (m.group(2) or "").upper()
    return f"{fsa} {ldu}".strip()


def fsa_of(postal: str | None) -> str | None:
    p = normalize_postal(postal)
    return p[:3] if p else None


def estimator_for_fsa(fsa: str | None, settings: dict = SETTINGS) -> dict | None:
    if not fsa:
        return None
    for est in settings["estimators"]:
        if est.get("active") and fsa in est.get("fsas", []):
            return est
    return None


def estimator_by_email(email: str, settings: dict = SETTINGS) -> dict | None:
    for est in settings["estimators"]:
        if est["email"].lower() == (email or "").lower():
            return est
    return None


def area_info(fsa: str | None, settings: dict = SETTINGS) -> dict | None:
    if not fsa:
        return None
    return settings["fsaAreas"].get(fsa)


@dataclass
class Assignment:
    branch: str                 # Edmonton | Calgary | Undetermined
    area: str | None
    in_service_area: bool
    estimator: dict | None      # None = Unassigned
    can_book_online: bool
    job_type: str
    scope: str | None
    reason: str                 # plain-language reason, shown to the agent and staff
    work_bookable: bool = False # this type of work can be booked by text (ignoring who the estimator is)

    @property
    def sales_rep(self) -> str:
        return self.estimator["salesRep"] if self.estimator else "Unassigned"


def assign(postal_code: str | None, work_type: str | None, customer_type: str | None,
           settings: dict = SETTINGS) -> Assignment:
    fsa = fsa_of(postal_code)
    info = area_info(fsa, settings)
    wt = settings["workTypes"].get(work_type or "other", settings["workTypes"]["other"])
    branch = info["branch"] if info else "Undetermined"
    in_area = info is not None
    retail = (customer_type or "homeowner") == "homeowner"
    service_like = wt["jobType"] in ("SVC", "INSPECTION")

    est = estimator_for_fsa(fsa, settings) if (retail and not service_like) else None
    can_book = bool(est and est.get("bookOnline") and wt.get("bookable"))

    if not in_area:
        reason = "Postal code is outside our Edmonton and Calgary service areas (or missing)."
    elif not retail:
        reason = "Builder, property manager or commercial lead: office handles these."
    elif service_like:
        reason = "Service/repair or inspection job: stays Unassigned for the office."
    elif not est:
        reason = "No estimator covers this postal code."
    elif not wt.get("bookable"):
        reason = f"Assigned to {est['name']}, but this type of work is booked by the office."
    elif not est.get("bookOnline"):
        reason = f"Assigned to {est['name']}; the office books their visits."
    else:
        reason = f"Assigned to {est['name']}; visit can be booked by text."
    return Assignment(branch=branch, area=info["area"] if info else None, in_service_area=in_area,
                      estimator=est, can_book_online=can_book, job_type=wt["jobType"],
                      scope=wt.get("scope"), reason=reason,
                      work_bookable=bool(est and wt.get("bookable")))


def valid_job_lead_source(value: str | None, settings: dict = SETTINGS) -> str | None:
    if value and value in settings["leadSources"]["job"]:
        return value
    return settings["leadSources"].get("fallbackJob")


def valid_customer_lead_source(value: str | None, settings: dict = SETTINGS) -> str | None:
    return value if value and value in settings["leadSources"]["customer"] else None


def digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def to_e164(phone: str | None) -> str | None:
    d = digits(phone)
    if len(d) == 10:
        return "+1" + d
    if len(d) == 11 and d.startswith("1"):
        return "+" + d
    return None


def pretty_phone(phone: str | None) -> str:
    d = digits(phone)[-10:]
    if len(d) != 10:
        return phone or ""
    return f"({d[:3]}) {d[3:6]}-{d[6:]}"
