"""Checks the exact Pave calls made when creating a lead (with JobTread mocked out)."""
import json

import httpx

from app.config import Config
from app.jobtread import JobTread
from app.rules import assign


def test_create_lead_sends_expected_pave_calls():
    calls = []

    def handler(request):
        body = json.loads(request.content)["query"]
        assert body["$"]["grantKey"] == "gk"
        op = [k for k in body if k != "$"][0]
        calls.append((op, body[op]["$"]))
        created = {"createAccount": {"createdAccount": {"id": "A1"}},
                   "createContact": {"createdContact": {"id": "C1"}},
                   "createLocation": {"createdLocation": {"id": "L1"}},
                   "createJob": {"createdJob": {"id": "J1", "number": "75000"}}}
        return httpx.Response(200, json={op: created.get(op, {})})

    cfg = Config(jobtread_grant_key="gk", jobtread_writes=True)
    jt = JobTread(cfg)
    jt.http = httpx.Client(transport=httpx.MockTransport(handler))
    lead = {"first_name": "Pat", "last_name": "Lee", "email": "pat@x.com", "street": "123 Main St NW",
            "city": "Edmonton", "postal_code": "T6E 1A1", "phone": "+17805551234", "work_type": "roof_replacement",
            "lead_source": "Google", "summary": "New shingle roof"}
    res = jt.create_lead(lead, assign("T6E 1A1", "roof_replacement", "homeowner"), "Mon Dec 21 at 10 AM", "t")
    assert res == {"jobId": "J1", "number": "75000", "url": "https://app.jobtread.com/jobs/J1"}
    ops = [c[0] for c in calls]
    assert ops == ["createAccount", "createContact", "createLocation", "createJob", "createAce", "createDailyLog"]
    args = dict(calls)
    assert args["createAccount"]["customFieldValues"] == {"Type": "Retail", "Status": "Prospect", "Branch": "Edmonton",
                                                         "Lead Source": "Google", "Sales Person": "John"}
    assert args["createContact"]["customFieldValues"] == {"Phone": "(780) 555-1234", "Email": "pat@x.com"}
    assert args["createLocation"]["name"] == "123 Main St NW, Edmonton"
    assert args["createLocation"]["address"] == "123 Main St NW, Edmonton, AB T6E 1A1"
    jf = args["createJob"]["customFieldValues"]
    assert jf["Sales Rep"] == "John Ruthven" and jf["Estimate Status"] == "Site Visit Scheduled"
    assert jf["Job Type"] == "RR" and jf["Scope of Project"] == "Roofing" and jf["Lead Source"] == "Google"
    assert args["createAce"]["assignee"] == {"membership": {"membershipId": "22PKN7REn8gP"}}
    assert args["createDailyLog"]["customFieldValues"] == {"Type Of Daily Log": "Contact Notes"}


def test_writes_off_creates_nothing():
    jt = JobTread(Config(jobtread_writes=False))
    jt.http = httpx.Client(transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("called"))))
    res = jt.create_lead({"first_name": "X"}, assign("T6E", "roof_repair", "homeowner"), None, "")
    assert res["skipped"]
