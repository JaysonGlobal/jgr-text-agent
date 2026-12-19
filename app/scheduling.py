"""Finds open site-visit times on an estimator's calendar."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from .rules import SETTINGS, TZ


@dataclass
class Busy:
    start: datetime   # aware
    end: datetime
    is_site_visit: bool = False


@dataclass
class Slot:
    start: datetime   # aware, UTC
    end: datetime

    def label(self) -> str:
        loc = self.start.astimezone(TZ)
        hour = loc.strftime("%I:%M %p").lstrip("0").replace(":00", "")
        return f"{loc.strftime('%a %b')} {loc.day} at {hour}"


def _overlaps(a0, a1, b0, b1) -> bool:
    return a0 < b1 and b0 < a1


def open_slots(busy: list[Busy], now: datetime, settings: dict = SETTINGS) -> list[Slot]:
    """All open appointment start times in the booking window, earliest first."""
    b = settings["booking"]
    appt = timedelta(minutes=b["apptMinutes"])
    gap = timedelta(minutes=b["minGapMinutes"])
    step = timedelta(minutes=b["slotStepMinutes"])
    earliest = now + timedelta(hours=b["minLeadHours"])
    holidays = {date.fromisoformat(d) for d in b.get("holidays", [])}
    today = now.astimezone(TZ).date()

    slots: list[Slot] = []
    for offset in range(b["daysAhead"] + 1):
        d = today + timedelta(days=offset)
        wd = d.weekday()
        if d in holidays or (wd == 5 and not b["bookSaturdays"]) or (wd == 6 and not b["bookSundays"]):
            continue
        day_start = datetime.combine(d, time(b["dayStartHour"]), TZ)
        day_end = datetime.combine(d, time(b["dayEndHour"]), TZ)
        visits_that_day = sum(1 for x in busy if x.is_site_visit and x.start.astimezone(TZ).date() == d)
        if visits_that_day >= b["maxVisitsPerDay"]:
            continue
        t = day_start
        while t + appt <= day_end:
            s, e = t.astimezone(timezone.utc), (t + appt).astimezone(timezone.utc)
            if s >= earliest and not any(_overlaps(s - gap, e + gap, x.start, x.end) for x in busy):
                slots.append(Slot(s, e))
            t += step
    return slots


def pick_offers(slots: list[Slot], preferred_date: date | None = None, time_of_day: str = "any",
                n: int = 3) -> list[Slot]:
    """Choose a few times to offer: spread across days, or spread within a requested day."""
    def tod_ok(s: Slot) -> bool:
        h = s.start.astimezone(TZ).hour
        return {"morning": h < 12, "afternoon": 12 <= h < 17, "evening": h >= 17}.get(time_of_day, True)

    pool = [s for s in slots if tod_ok(s)]
    if preferred_date:
        pool = [s for s in pool if s.start.astimezone(TZ).date() == preferred_date]
        picked: list[Slot] = []
        for s in pool:                       # at least 2 hours apart within the day
            if all(abs((s.start - p.start).total_seconds()) >= 7200 for p in picked):
                picked.append(s)
            if len(picked) == n:
                break
        return picked
    picked, days = [], set()
    for s in pool:                           # first open time on each of the next few days
        d = s.start.astimezone(TZ).date()
        if d not in days:
            picked.append(s)
            days.add(d)
        if len(picked) == n:
            break
    return picked
