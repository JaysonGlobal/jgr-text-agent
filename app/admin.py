"""Staff text inbox: see every conversation, reply as a person, take over or hand back to the AI.

Open https://<your-render-address>/admin and log in with ADMIN_USERNAME / ADMIN_PASSWORD.
"""
import html
import secrets
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select

from .config import config
from .conversation import _lock_for, send_text
from .db import Conversation, SessionLocal
from . import coverage
from .rules import SETTINGS, TZ, estimator_by_email, pretty_phone
from .services import get_services

router = APIRouter(prefix="/admin")
security = HTTPBasic()

STATUS_LABEL = {"agent": ("AI answering", "#0b7a3e"), "staff": ("Staff", "#b45309"),
                "handed_off": ("With office (AI answers questions)", "#1d4ed8"),
                "opted_out": ("Opted out", "#6b7280")}

CSS = """<style>
body{font-family:Segoe UI,Arial,sans-serif;margin:0;background:#f5f5f4;color:#1c1917}
header{background:#2b2b2b;color:#fff;padding:12px 20px;font-size:18px;font-weight:600;border-bottom:3px solid #00a3d9}
main{max-width:980px;margin:20px auto;padding:0 16px}
table{width:100%;border-collapse:collapse;background:#fff}
td,th{padding:8px 10px;border-bottom:1px solid #e7e5e4;text-align:left;font-size:14px;vertical-align:top}
a{color:#7a1f2b}
.badge{color:#fff;border-radius:10px;padding:2px 8px;font-size:12px;white-space:nowrap}
.bubble{max-width:75%;padding:8px 12px;border-radius:12px;margin:6px 0;white-space:pre-wrap;font-size:14px}
.in{background:#fff;border:1px solid #e7e5e4}
.out{background:#dbeafe;margin-left:auto}
.staff{background:#fde68a;margin-left:auto}
.system{background:#e7e5e4;margin:6px auto;font-size:12px}
.meta{font-size:11px;color:#78716c}
.cols{display:grid;grid-template-columns:2fr 1fr;gap:16px}
.card{background:#fff;border:1px solid #e7e5e4;border-radius:8px;padding:12px}
textarea{width:100%;box-sizing:border-box;font:inherit;padding:8px}
button{background:#7a1f2b;color:#fff;border:0;border-radius:6px;padding:8px 14px;font:inherit;cursor:pointer}
button.alt{background:#57534e}
</style>"""


def require_staff(creds: HTTPBasicCredentials = Depends(security)) -> str:
    ok = (config.admin_password and secrets.compare_digest(creds.username, config.admin_username)
          and secrets.compare_digest(creds.password, config.admin_password))
    if not ok:
        raise HTTPException(401, "Login required", headers={"WWW-Authenticate": "Basic"})
    return creds.username


def _when(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ).strftime("%b %d %I:%M %p")


def _badge(status: str, urgent: bool = False) -> str:
    label, color = STATUS_LABEL.get(status, (status, "#6b7280"))
    u = ' <span class="badge" style="background:#b91c1c">URGENT</span>' if urgent else ""
    return f'<span class="badge" style="background:{color}">{label}</span>{u}'


@router.get("", response_class=HTMLResponse)
def inbox(user: str = Depends(require_staff)):
    with SessionLocal() as s:
        convs = s.scalars(select(Conversation).order_by(Conversation.updated_at.desc()).limit(200)).all()
        rows = []
        for c in convs:
            lead = c.lead or {}
            name = f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or "(no name yet)"
            last = c.messages[-1] if c.messages else None
            preview = html.escape((last.body if last else "")[:90])
            booked = (c.state or {}).get("booked")
            rows.append(f'<tr><td><a href="/admin/c/{c.id}">{html.escape(name)}</a><br>'
                        f'<span class="meta">{pretty_phone(c.phone)}</span></td>'
                        f"<td>{_badge(c.status, c.urgent)}</td>"
                        f"<td>{preview}<br><span class='meta'>{_when(last.created_at if last else None)}</span></td>"
                        f"<td>{html.escape(booked['label'] + ' · ' + booked['estimator']) if booked else ''}</td></tr>")
    test = " — TEST MODE" if config.test_mode else ""
    return (f"<html><head><title>JGR text inbox</title>{CSS}</head><body><header>JGR text inbox{test} &nbsp; "
            f'<a href="/admin/coverage" style="color:#fff;font-size:14px;font-weight:400">Area coverage</a></header>'
            f"<main><table><tr><th>Customer</th><th>Status</th><th>Last message</th><th>Visit</th></tr>"
            f"{''.join(rows) or '<tr><td colspan=4>No conversations yet.</td></tr>'}</table></main></body></html>")


@router.get("/c/{conv_id}", response_class=HTMLResponse)
def thread(conv_id: int, user: str = Depends(require_staff)):
    with SessionLocal() as s:
        c = s.get(Conversation, conv_id)
        if not c:
            raise HTTPException(404)
        bubbles = []
        for m in c.messages:
            cls = {"customer": "in", "agent": "out", "staff": "staff"}.get(m.author, "system")
            who = {"customer": "Customer", "agent": "AI assistant", "staff": "Staff"}.get(m.author, "System")
            media = (f'<br><a href="{html.escape(m.media_url)}" target="_blank">photo</a>' if m.media_url else "")
            bubbles.append(f'<div class="bubble {cls}">{html.escape(m.body)}{media}'
                           f'<div class="meta">{who} · {_when(m.created_at)}</div></div>')
        lead = "".join(f"<tr><td><b>{html.escape(k)}</b></td><td>{html.escape(str(v))}</td></tr>"
                       for k, v in (c.lead or {}).items() if v not in (None, ""))
        job = (f'<p><a href="https://app.jobtread.com/jobs/{c.jobtread_job_id}" target="_blank">Open JobTread job</a></p>'
               if c.jobtread_job_id else "<p class='meta'>No JobTread job yet.</p>")
        reason = f"<p class='meta'>Hand-off reason: {html.escape(c.handoff_reason)}</p>" if c.handoff_reason else ""
        toggle = ("" if c.status == "opted_out" else
                  f'<form method="post" action="/admin/c/{c.id}/status"><input type="hidden" name="status" '
                  f'value="{"agent" if c.status == "staff" else "staff"}"><button class="alt">'
                  f'{"Hand back to AI" if c.status == "staff" else "Take over (stop the AI)"}</button></form>')
        reply = ("<p class='meta'>Customer opted out (replied STOP). Texts can't be sent.</p>"
                 if c.status == "opted_out" else
                 f'<form method="post" action="/admin/c/{c.id}/reply"><textarea name="body" rows="3" '
                 f'placeholder="Type a text to the customer. Sending takes over from the AI."></textarea>'
                 f"<p><button>Send text</button></p></form>")
        return (f"<html><head><title>{pretty_phone(c.phone)}</title>{CSS}</head><body>"
                f'<header><a href="/admin" style="color:#fff">← Inbox</a> &nbsp; {pretty_phone(c.phone)}</header>'
                f'<main><div class="cols"><div class="card">{"".join(bubbles)}<hr>{reply}</div>'
                f'<div class="card"><p>{_badge(c.status, c.urgent)}</p>{reason}{toggle}{job}'
                f"<table>{lead}</table></div></div></main></body></html>")


@router.post("/c/{conv_id}/reply")
def staff_reply(conv_id: int, body: str = Form(...), user: str = Depends(require_staff)):
    with _lock_for(conv_id):
        with SessionLocal() as s:
            c = s.get(Conversation, conv_id)
            if not c:
                raise HTTPException(404)
            if c.status != "opted_out":
                c.status = "staff"
                send_text(s, get_services(), c, body, author="staff")
            s.commit()
    return RedirectResponse(f"/admin/c/{conv_id}", status_code=303)


@router.post("/c/{conv_id}/status")
def set_status(conv_id: int, status: str = Form(...), user: str = Depends(require_staff)):
    if status not in ("agent", "staff"):
        raise HTTPException(400)
    with _lock_for(conv_id):
        with SessionLocal() as s:
            c = s.get(Conversation, conv_id)
            if c and c.status != "opted_out":
                c.status = status
                if status == "agent":
                    c.urgent = False
            s.commit()
    return RedirectResponse(f"/admin/c/{conv_id}", status_code=303)


def _est_name(email: str) -> str:
    if email == coverage.OFFICE:
        return "Office (unassigned)"
    e = estimator_by_email(email)
    return e["name"] if e else email


@router.get("/coverage", response_class=HTMLResponse)
def coverage_page(error: str = "", user: str = Depends(require_staff)):
    from .rulesfile import status as rules_status
    shared = bool(config.rules_site_id)
    today = coverage.today_local()
    rules = sorted(coverage.load_rules(), key=lambda r: r["start"])
    rows = []
    for r in rules:
        if r["end"] < today.isoformat():
            status = "<span class='meta'>Ended</span>"
        elif r["start"] <= today.isoformat():
            status = '<span class="badge" style="background:#0b7a3e">Active now</span>'
        else:
            status = "<span class='meta'>Upcoming</span>"
        rows.append(f"<tr><td>{html.escape(_est_name(r['away']))}</td><td>{html.escape(_est_name(r['cover']))}</td>"
                    f"<td>{r['start']} to {r['end']}</td><td>{html.escape(r.get('note', ''))}</td><td>{status}</td>"
                    + ("<td></td></tr>" if shared else
                       f'<td><form method="post" action="/admin/coverage/{html.escape(r["id"])}/delete" style="margin:0">'
                       f'<button class="alt">Remove</button></form></td></tr>'))
    ests = [e for e in SETTINGS["estimators"] if e.get("active") and e.get("fsas")]
    away_opts = "".join(f'<option value="{e["email"]}">{html.escape(e["name"])}</option>' for e in ests)
    cover_opts = "".join(f'<option value="{e["email"]}">{html.escape(e["name"])}</option>'
                         for e in SETTINGS["estimators"] if e.get("active"))
    cover_opts += f'<option value="{coverage.OFFICE}">Office books them (unassigned)</option>'
    err = f"<p style='color:#b91c1c'>{html.escape(error)}</p>" if error else ""
    if shared:
        st = rules_status()
        when = (f"last read from {st['source']} at "
                f"{_when(datetime.fromtimestamp(st['applied_at'], timezone.utc))}" if st["applied_at"] else "not read yet")
        if st.get("updated_by"):
            when += f" (saved in Lead Intake by {st['updated_by']})"
        problem = (f"<p style='color:#b91c1c'>Couldn't reach the rules file just now: {html.escape(st['error'])}. "
                   f"Using the last copy.</p>" if st.get("error") else "")
        form_html = (f"<div class='card'><p><b>Coverage is set in the Lead Intake page:</b> Settings → "
                     f"<i>Coverage (estimator away)</i>, then Save settings. The text agent picks it up within "
                     f"a few minutes, along with estimators, postal codes and booking hours.</p>"
                     f"<p class='meta'>Rules {html.escape(when)}.</p>{problem}</div><br>")
    else:
        form_html = None
    return (f"<html><head><title>Area coverage</title>{CSS}</head><body>"
            f'<header><a href="/admin" style="color:#fff">← Inbox</a> &nbsp; Area coverage</header><main>'
            f"<p>When an estimator is away, their area's new text leads go to whoever covers for them "
            f"(booking on that person's calendar and assigned to them in JobTread). Dates are inclusive, Alberta time. "
            f"After the end date, leads go back to the usual estimator.</p>{err}"
            f"{form_html if form_html is not None else _coverage_form(away_opts, cover_opts, today)}"
            f"<table><tr><th>Away</th><th>Covered by</th><th>Dates</th><th>Note</th><th></th><th></th></tr>"
            f"{''.join(rows) or '<tr><td colspan=6>No coverage set.</td></tr>'}</table></main></body></html>")


def _coverage_form(away_opts: str, cover_opts: str, today) -> str:
    return (f'<div class="card"><form method="post" action="/admin/coverage">'
            f"<p><b>Away:</b> <select name='away'>{away_opts}</select> &nbsp; "
            f"<b>Covered by:</b> <select name='cover'>{cover_opts}</select></p>"
            f"<p><b>From</b> <input type='date' name='start' value='{today.isoformat()}' required> "
            f"<b>to</b> <input type='date' name='end' required> &nbsp; "
            f"<b>Note</b> <input name='note' placeholder='e.g. vacation' style='width:220px'></p>"
            f"<p><button>Add coverage</button></p></form></div><br>")


@router.post("/coverage")
def coverage_add(away: str = Form(...), cover: str = Form(...), start: str = Form(...), end: str = Form(...),
                 note: str = Form(""), user: str = Depends(require_staff)):
    from urllib.parse import quote
    if config.rules_site_id:
        return RedirectResponse("/admin/coverage?error=" + quote("Coverage is set in the Lead Intake page now."),
                                status_code=303)
    try:
        coverage.add_rule(away, cover, date.fromisoformat(start), date.fromisoformat(end), note)
    except ValueError as e:
        return RedirectResponse(f"/admin/coverage?error={quote(str(e))}", status_code=303)
    return RedirectResponse("/admin/coverage", status_code=303)


@router.post("/coverage/{rule_id}/delete")
def coverage_delete(rule_id: str, user: str = Depends(require_staff)):
    coverage.delete_rule(rule_id)
    return RedirectResponse("/admin/coverage", status_code=303)
