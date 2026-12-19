"""Emails to the office when a lead is booked, created, or needs a person."""
import html
import logging

from .config import config

log = logging.getLogger(__name__)


def inbox_link(conv_id: int) -> str:
    return f"{config.public_base_url}/admin/c/{conv_id}"


def alert_staff(services, conv, subject: str, lines: list[str], urgent: bool = False) -> None:
    prefix = "[URGENT] " if urgent else ""
    lead = conv.lead or {}
    rows = "".join(f"<li>{html.escape(str(x))}</li>" for x in lines)
    details = "".join(f"<tr><td><b>{html.escape(k)}</b></td><td>{html.escape(str(v))}</td></tr>"
                      for k, v in lead.items() if v not in (None, ""))
    job = (f'<p><a href="https://app.jobtread.com/jobs/{conv.jobtread_job_id}">Open the JobTread job</a></p>'
           if conv.jobtread_job_id else "")
    body = (f"<p><b>Text from {html.escape(conv.phone)}</b></p><ul>{rows}</ul>{job}"
            f'<p><a href="{inbox_link(conv.id)}">Open the conversation in the text inbox</a> '
            f"(reply or take over there).</p><table>{details}</table>")
    try:
        services.graph.send_mail(services.cfg.staff_alert_emails, f"{prefix}[TEXT] {subject}", body)
    except Exception as e:  # an alert failure must never break the conversation
        log.error("staff alert email failed: %s", e)
