from datetime import date, datetime, timedelta, timezone

from app.rules import TZ, assign, normalize_postal, to_e164
from app.scheduling import Busy, open_slots, pick_offers


def test_postal_normalizing():
    assert normalize_postal("t6e1a1") == "T6E 1A1"
    assert normalize_postal(" T5T 4M2 ") == "T5T 4M2"
    assert normalize_postal("12345") is None
    assert to_e164("(780) 555-1234") == "+17805551234"


def test_assignment_rules():
    a = assign("T6E 1A1", "roof_replacement", "homeowner")
    assert a.estimator["name"] == "John Ruthven" and a.can_book_online and a.branch == "Edmonton"
    assert a.job_type == "RR" and a.scope == "Roofing"
    v = assign("T5T 4M2", "siding", "homeowner")
    assert v.estimator["name"] == "Vincent Roberts" and v.can_book_online
    c = assign("T2E 1A1", "roof_replacement", "homeowner")
    assert c.estimator["name"] == "Hassan Mehedi" and not c.can_book_online and c.branch == "Calgary"
    svc = assign("T6E 1A1", "roof_repair", "homeowner")
    assert svc.estimator is None and svc.sales_rep == "Unassigned" and svc.job_type == "SVC"
    b = assign("T6E 1A1", "roof_replacement", "builder")
    assert b.estimator is None and not b.can_book_online
    out = assign("S4P 1A1", "roof_replacement", "homeowner")
    assert not out.in_service_area and out.branch == "Undetermined"


def _local(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=TZ).astimezone(timezone.utc)


def test_open_slots_respects_busy_gap_and_lead_time():
    now = _local(2026, 12, 21, 7)                      # Monday 7am
    busy = [Busy(_local(2026, 12, 21, 12), _local(2026, 12, 21, 13), True)]
    slots = open_slots(busy, now)
    mon = [s for s in slots if s.start.astimezone(TZ).date() == date(2026, 12, 21)]
    starts = [s.start.astimezone(TZ).strftime("%H:%M") for s in mon]
    assert starts[0] == "10:00"                        # 3h lead time
    assert "11:00" not in starts and "12:00" not in starts and "13:00" not in starts  # 15-min gap around busy
    assert "13:30" in starts and starts[-1] == "18:00"
    days = {s.start.astimezone(TZ).date() for s in slots}
    assert date(2026, 12, 24) not in days and date(2026, 12, 25) not in days   # holidays
    assert date(2026, 12, 27) not in days                                      # Sunday


def test_max_visits_per_day():
    now = _local(2026, 12, 21, 7)
    busy = [Busy(_local(2026, 12, 22, 8 + 2 * i), _local(2026, 12, 22, 9 + 2 * i), True) for i in range(5)]
    assert not [s for s in open_slots(busy, now) if s.start.astimezone(TZ).date() == date(2026, 12, 22)]


def test_pick_offers_spreads_days_or_within_day():
    now = _local(2026, 12, 21, 7)
    slots = open_slots([], now)
    offers = pick_offers(slots)
    assert len({o.start.astimezone(TZ).date() for o in offers}) == 3
    same_day = pick_offers(slots, date(2026, 12, 22), "afternoon")
    assert len(same_day) == 3 and all(12 <= o.start.astimezone(TZ).hour < 17 for o in same_day)
    assert offers[0].label().startswith("Mon Dec 21 at 10")
