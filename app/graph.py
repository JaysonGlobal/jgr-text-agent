"""Microsoft 365 (Graph): read estimator calendars, create site-visit events, send staff alert emails.

Needs an Entra app registration with APPLICATION permissions Calendars.ReadWrite and Mail.Send
(admin consent). Ideally limit it to the estimator and estimates@ mailboxes with an
application access policy.
"""
import logging
import time
from datetime import datetime, timezone

import httpx

from .config import config
from .scheduling import Busy

log = logging.getLogger(__name__)
GRAPH = "https://graph.microsoft.com/v1.0"
SITE_VISIT_TAG = "[JGR Site Visit]"


def _parse_graph_dt(value: str) -> datetime:
    # Graph returns e.g. '2026-12-21T16:00:00.0000000' in the zone we asked for (UTC)
    return datetime.fromisoformat(value[:19]).replace(tzinfo=timezone.utc)


class Graph:
    def __init__(self, cfg=config):
        self.cfg = cfg
        self._token = None
        self._token_exp = 0.0
        self.http = httpx.Client(timeout=20)

    def _headers(self) -> dict:
        if not self._token or time.time() > self._token_exp - 60:
            r = self.http.post(
                f"https://login.microsoftonline.com/{self.cfg.ms_tenant_id}/oauth2/v2.0/token",
                data={"client_id": self.cfg.ms_client_id, "client_secret": self.cfg.ms_client_secret,
                      "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
            r.raise_for_status()
            data = r.json()
            self._token, self._token_exp = data["access_token"], time.time() + int(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}", "Prefer": 'outlook.timezone="UTC"'}

    def busy_times(self, mailbox: str, start: datetime, end: datetime) -> list[Busy]:
        params = {"startDateTime": start.astimezone(timezone.utc).isoformat(),
                  "endDateTime": end.astimezone(timezone.utc).isoformat(),
                  "$select": "subject,start,end,showAs,isCancelled,categories", "$top": "250"}
        r = self.http.get(f"{GRAPH}/users/{mailbox}/calendarView", params=params, headers=self._headers())
        r.raise_for_status()
        out = []
        for ev in r.json().get("value", []):
            if ev.get("isCancelled") or ev.get("showAs") == "free":
                continue
            subj = ev.get("subject") or ""
            visit = SITE_VISIT_TAG in subj or "site visit" in subj.lower() or "estimate" in subj.lower()
            out.append(Busy(_parse_graph_dt(ev["start"]["dateTime"]), _parse_graph_dt(ev["end"]["dateTime"]), visit))
        return out

    def create_event(self, mailbox: str, subject: str, body_html: str, start: datetime, end: datetime,
                     location: str, attendees: list[tuple[str, str]]) -> str:
        payload = {
            "subject": subject,
            "body": {"contentType": "HTML", "content": body_html},
            "start": {"dateTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "end": {"dateTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "location": {"displayName": location},
            "attendees": [{"emailAddress": {"address": a, "name": n}, "type": "required"} for a, n in attendees if a],
            "showAs": "busy",
            "categories": ["JGR Site Visit"],
        }
        r = self.http.post(f"{GRAPH}/users/{mailbox}/events", json=payload, headers=self._headers())
        r.raise_for_status()
        return r.json()["id"]

    def inbox_messages_since(self, mailbox: str, since: datetime, top: int = 25) -> list[dict]:
        """Inbox messages received at or after `since`, oldest first, with plain-text bodies."""
        headers = dict(self._headers())
        headers["Prefer"] = 'outlook.timezone="UTC", outlook.body-content-type="text"'
        params = {"$filter": f"receivedDateTime ge {since.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
                  "$orderby": "receivedDateTime asc", "$top": str(top),
                  "$select": "id,internetMessageId,subject,from,receivedDateTime,body,categories"}
        r = self.http.get(f"{GRAPH}/users/{mailbox}/mailFolders/inbox/messages", params=params, headers=headers)
        r.raise_for_status()
        out = []
        for m in r.json().get("value", []):
            out.append({"id": m.get("internetMessageId") or m["id"], "graph_id": m["id"],
                        "categories": m.get("categories") or [], "subject": m.get("subject") or "",
                        "from": ((m.get("from") or {}).get("emailAddress") or {}).get("address", ""),
                        "received": _parse_graph_dt(m["receivedDateTime"].rstrip("Z")),
                        "body": (m.get("body") or {}).get("content", "")})
        return out

    def add_category(self, mailbox: str, graph_id: str, category: str, existing: list[str] | None = None) -> None:
        """Tag an email with an Outlook category (needs Mail.ReadWrite)."""
        cats = list(dict.fromkeys([*(existing or []), category]))
        r = self.http.patch(f"{GRAPH}/users/{mailbox}/messages/{graph_id}", json={"categories": cats},
                            headers=self._headers())
        r.raise_for_status()

    def send_mail(self, to: list[str], subject: str, body_html: str) -> None:
        payload = {"message": {"subject": subject, "body": {"contentType": "HTML", "content": body_html},
                               "toRecipients": [{"emailAddress": {"address": a}} for a in to]},
                   "saveToSentItems": True}
        r = self.http.post(f"{GRAPH}/users/{self.cfg.alert_from_mailbox}/sendMail", json=payload,
                           headers=self._headers())
        r.raise_for_status()


    def read_site_file(self, site_id: str, path: str) -> bytes:
        """Download a file from a SharePoint site's Documents library (needs Sites.Selected read on that site)."""
        url = f"{GRAPH}/sites/{site_id}/drive/root:/{path.lstrip('/')}:/content"
        r = self.http.get(url, headers=self._headers(), follow_redirects=True)
        r.raise_for_status()
        return r.content
