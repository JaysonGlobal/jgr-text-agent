"""JobTread (Pave API): look up existing customers and create text leads.

Creates the same records as the phone-lead script:
customer account -> contact -> location -> job, Job Access for the estimator, and a
"Contact Notes" daily log holding the text conversation.
"""
import logging
from datetime import datetime

import httpx

from .config import config
from .rules import (TZ, Assignment, digits, pretty_phone, valid_customer_lead_source,
                    valid_job_lead_source)

log = logging.getLogger(__name__)
PAVE = "https://api.jobtread.com/pave"


class JobTreadError(RuntimeError):
    pass


class JobTread:
    def __init__(self, cfg=config):
        self.cfg = cfg
        self.http = httpx.Client(timeout=30)

    def q(self, query: dict) -> dict:
        body = {"query": {"$": {"grantKey": self.cfg.jobtread_grant_key}, **query}}
        r = self.http.post(PAVE, json=body)
        if r.status_code >= 400:
            raise JobTreadError(f"JobTread {r.status_code}: {r.text[:500]}")
        return r.json()

    # ---------- lookups ----------
    def find_by_phone(self, phone: str) -> list[dict]:
        """Customer contacts whose Phone or Mobile matches, with their open jobs."""
        d = digits(phone)[-10:]
        if len(d) != 10:
            return []
        pattern = f"%{d[:3]}%{d[3:6]}%{d[6:]}%"
        res = self.q({"organization": {
            "$": {"id": self.cfg.jobtread_org_id},
            "contacts": {
                "$": {"size": 5,
                      "with": {"phoneMatch": {"_": "customFieldValues", "$": {"where": {"and": [
                          [["customField", "type"], "phoneNumber"], ["value", "like", pattern]]}}}},
                      "where": {"and": [[["account", "type"], "customer"], [["phoneMatch", "count"], ">", 0]]}},
                "nodes": {"id": {}, "name": {}, "account": {
                    "id": {}, "name": {},
                    "locations": {"$": {"size": 5}, "nodes": {
                        "id": {}, "name": {}, "address": {},
                        "jobs": {"$": {"size": 5, "where": ["closedOn", None]},
                                 "nodes": {"id": {}, "number": {}, "name": {}, "createdAt": {}}}}}}}}}})
        out = []
        for c in res.get("organization", {}).get("contacts", {}).get("nodes", []):
            acct = c.get("account") or {}
            open_jobs = []
            for loc in (acct.get("locations") or {}).get("nodes", []):
                for j in (loc.get("jobs") or {}).get("nodes", []):
                    open_jobs.append({"id": j["id"], "number": j.get("number"), "location": loc.get("name")})
            out.append({"contactId": c["id"], "contactName": c.get("name"), "accountId": acct.get("id"),
                        "accountName": acct.get("name"), "openJobs": open_jobs})
        return out

    # ---------- create ----------
    def create_lead(self, lead: dict, a: Assignment, booked_label: str | None, transcript: str,
                    existing_account_id: str | None = None) -> dict:
        """Create account/contact/location/job (+ access + daily log). Returns {jobId, number, url}."""
        name = f"{lead.get('first_name', '').strip()} {lead.get('last_name', '').strip()}".strip() or "Text Lead"
        street, city = (lead.get("street") or "").strip(), (lead.get("city") or "").strip()
        postal = (lead.get("postal_code") or "").strip()
        phone = pretty_phone(lead.get("phone"))

        if not self.cfg.jobtread_writes:
            log.warning("JOBTREAD_WRITES is off: would create lead for %s (%s)", name, a.sales_rep)
            return {"jobId": None, "number": None, "url": None, "skipped": True}

        account_id = existing_account_id
        if not account_id:
            acct_fields = {"Type": "Retail", "Status": "Prospect", "Branch": a.branch}
            cls = valid_customer_lead_source(lead.get("lead_source"))
            if cls:
                acct_fields["Lead Source"] = cls
            if a.estimator:
                acct_fields["Sales Person"] = a.estimator["salesPerson"]
            r = self.q({"createAccount": {"$": {"organizationId": self.cfg.jobtread_org_id, "type": "customer",
                                                "name": name, "suffixIfNecessary": True,
                                                "customFieldValues": acct_fields},
                                          "createdAccount": {"id": {}}}})
            account_id = r["createAccount"]["createdAccount"]["id"]

        contact_fields = {"Phone": phone}
        if lead.get("email"):
            contact_fields["Email"] = lead["email"].strip()
        r = self.q({"createContact": {"$": {"accountId": account_id, "name": name,
                                            "customFieldValues": contact_fields},
                                      "createdContact": {"id": {}}}})
        contact_id = r["createContact"]["createdContact"]["id"]

        full_address = ", ".join(x for x in [street, city, f"AB {postal}".strip()] if x)
        r = self.q({"createLocation": {"$": {"accountId": account_id, "contactId": contact_id,
                                             "address": full_address,
                                             "name": ", ".join(x for x in [street, city] if x)},
                                       "createdLocation": {"id": {}}}})
        location_id = r["createLocation"]["createdLocation"]["id"]

        job_fields = {"Branch": a.branch, "Job Type": a.job_type, "Sales Rep": a.sales_rep,
                      "Estimate Status": "Site Visit Scheduled" if booked_label else "New"}
        if a.scope:
            job_fields["Scope of Project"] = a.scope
        jls = valid_job_lead_source(lead.get("lead_source"))
        if jls:
            job_fields["Lead Source"] = jls
        if lead.get("roof_type"):
            job_fields["Roof Type"] = lead["roof_type"]
        description = (lead.get("summary") or "")[:500]
        r = self.q({"createJob": {"$": {"locationId": location_id, "description": description or None,
                                        "customFieldValues": job_fields},
                                  "createdJob": {"id": {}, "number": {}}}})
        job = r["createJob"]["createdJob"]

        if a.estimator:
            try:
                self.q({"createAce": {"$": {"targetType": "job", "targetId": job["id"], "notify": True,
                                            "assignee": {"membership": {"membershipId": a.estimator["jtMembershipId"]}}}}})
            except JobTreadError as e:   # never lose the lead over Job Access
                log.error("Job Access failed for job %s: %s", job["id"], e)

        notes = self.lead_notes(lead, a, booked_label) + "\n\n--- Text conversation ---\n" + transcript
        try:
            self.add_daily_log(job["id"], notes)
        except JobTreadError as e:
            log.error("Daily log failed for job %s: %s", job["id"], e)
        return {"jobId": job["id"], "number": job.get("number"), "url": f"https://app.jobtread.com/jobs/{job['id']}"}

    def add_daily_log(self, job_id: str, notes: str) -> None:
        if not self.cfg.jobtread_writes:
            return
        self.q({"createDailyLog": {"$": {"jobId": job_id, "date": datetime.now(TZ).date().isoformat(),
                                         "notes": notes[:9900], "notify": False,
                                         "customFieldValues": {"Type Of Daily Log": "Contact Notes"}},
                                   "createdDailyLog": {"id": {}}}})

    @staticmethod
    def lead_notes(lead: dict, a: Assignment, booked_label: str | None) -> str:
        lines = ["Lead from the JGR text agent (automated)."]
        if booked_label:
            lines.append(f"Site visit booked: {booked_label} with {a.estimator['name'] if a.estimator else '?'}")
        else:
            lines.append(f"Not booked: {a.reason}")
        for key, label in [("summary", "Work"), ("work_type", "Work type"), ("roof_type", "Roof type"),
                           ("insurance_claim", "Insurance claim"), ("active_leak", "Active leak"),
                           ("customer_type", "Customer type"), ("lead_source", "Heard about us"),
                           ("access_notes", "Access notes")]:
            if lead.get(key) not in (None, ""):
                lines.append(f"{label}: {lead[key]}")
        return "\n".join(lines)
