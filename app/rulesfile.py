"""Shared rules from the Lead Intake page.

The Lead Intake page is where managers edit estimators, postal codes, booking hours and coverage
(who covers for an estimator who is away). Each time they press "Save settings" it also writes
lead-rules.json to the "JGR Automations" SharePoint site. This module reads that file every few
minutes and applies it on top of settings.json, so the text agent follows the same rules as phone
bookings. If the file can't be read, the last good copy (kept in the database) is used; if there
has never been one, settings.json is used as it is.

Only these parts come from the file; everything else (texting, work types, lead sources, the
reminder wording) stays in settings.json.
"""
import copy
import json
import logging
import re
import time
from datetime import datetime

from .db import KeyValue, SessionLocal
from .rules import SETTINGS

log = logging.getLogger(__name__)
CACHE_KEY = "shared_rules_json"
REFRESH_SECONDS = 120
BASE = copy.deepcopy(SETTINGS)        # settings.json as shipped
_state = {"last_try": 0.0, "applied_at": None, "source": "settings.json", "error": None, "updated_by": None,
          "file_updated_at": None}

FSA = re.compile(r"^[A-Z]\d[A-Z]$")


def status() -> dict:
    return dict(_state)


def merge(base: dict, shared: dict) -> dict:
    """Return settings.json with the shared rules applied. Raises ValueError if the file looks wrong."""
    ests_in = shared.get("estimators")
    if not isinstance(ests_in, list) or not ests_in:
        raise ValueError("no estimators in the rules file")
    out = copy.deepcopy(base)
    old = {e["email"].lower(): e for e in base["estimators"]}
    ests = []
    for e in ests_in:
        email = str(e.get("email") or "").strip().lower()
        name = str(e.get("name") or "").strip()
        if not email or not name:
            continue
        prev = old.get(email, {})
        first = prev.get("first") or name.split()[0]
        ests.append({
            "name": name, "first": first, "email": email,
            "phone": e.get("phone") or prev.get("phone", ""),
            "jtMembershipId": e.get("jtMembershipId") or prev.get("jtMembershipId"),
            "salesRep": e.get("salesRep") or prev.get("salesRep") or name,
            "salesPerson": e.get("salesPerson") or prev.get("salesPerson") or first,
            "active": e.get("active") is not False,
            # "Book by text" is ticked per estimator in Lead Intake; it also needs their calendar on
            "bookOnline": bool(e.get("textBooking", prev.get("bookOnline", False))) and e.get("calendar") is not False,
            "photo": prev.get("photo") or f"{first.lower()}.jpg",
            "fsas": sorted({str(c).upper() for c in (e.get("fsas") or []) if FSA.match(str(c).upper())}),
        })
    if not any(e["active"] and e["fsas"] for e in ests):
        raise ValueError("no active estimator has postal codes")
    out["estimators"] = ests
    areas = {}
    for f in shared.get("fsaAreas") or []:
        code = str(f.get("code") or "").upper()
        if FSA.match(code):
            areas[code] = {"area": f.get("area") or code, "branch": f.get("branch") or "Edmonton"}
    if areas:
        out["fsaAreas"] = areas
    b = shared.get("booking") or {}
    bk = out["booking"]
    for src, dst, lo, hi in [("apptMinutes", "apptMinutes", 30, 240), ("dayStart", "dayStartHour", 5, 12),
                             ("dayEnd", "dayEndHour", 12, 22), ("minGap", "minGapMinutes", 0, 120)]:
        if isinstance(b.get(src), (int, float)):
            bk[dst] = int(min(hi, max(lo, b[src])))
    if isinstance(b.get("showSat"), bool):
        bk["bookSaturdays"] = b["showSat"]
    cov = []
    for r in shared.get("coverage") or []:
        try:
            start, end = str(r["start"])[:10], str(r["end"])[:10]
            datetime.fromisoformat(start), datetime.fromisoformat(end)
            if end < start:
                continue
            cov.append({"id": str(r.get("id") or f"{r['away']}-{start}"), "away": str(r["away"]).lower(),
                        "cover": str(r["cover"]).lower(), "start": start, "end": end, "note": str(r.get("note") or "")})
        except (KeyError, ValueError):
            continue
    out["coverage"] = cov
    return out


def apply(shared: dict, source: str) -> None:
    merged = merge(BASE, shared)
    SETTINGS.clear()
    SETTINGS.update(merged)            # in place: every module holding SETTINGS sees the change
    _state.update(applied_at=time.time(), source=source, error=None, updated_by=shared.get("updatedBy"),
                  file_updated_at=shared.get("updatedAt"))


def _save_cache(raw: str) -> None:
    with SessionLocal() as s:
        kv = s.get(KeyValue, CACHE_KEY)
        if kv is None:
            s.add(KeyValue(key=CACHE_KEY, value=raw))
        elif kv.value != raw:
            kv.value = raw
        s.commit()


def load_cached() -> None:
    """At start-up: use the last good copy until SharePoint answers."""
    try:
        with SessionLocal() as s:
            kv = s.get(KeyValue, CACHE_KEY)
            raw = kv.value if kv else None
        if raw:
            apply(json.loads(raw), "saved copy")
    except Exception as e:
        log.warning("saved rules copy unusable: %s", e)


def refresh(services=None) -> bool:
    from .services import get_services
    services = services or get_services()
    cfg = services.cfg
    if not cfg.rules_site_id:
        return False
    try:
        raw = services.graph.read_site_file(cfg.rules_site_id, cfg.rules_file_path).decode("utf-8-sig")
        shared = json.loads(raw)
        apply(shared, "SharePoint")
        _save_cache(raw)
        return True
    except Exception as e:
        _state["error"] = str(e)[:300]
        log.warning("could not refresh shared rules: %s", e)
        return False


def refresh_if_due(now=None, services=None) -> None:
    if time.time() - _state["last_try"] < REFRESH_SECONDS:
        return
    if _state["applied_at"] is None and _state["source"] == "settings.json":
        load_cached()
    _state["last_try"] = time.time()
    refresh(services)
