import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db as dbmod
from app.rules import TZ
from app.main import app
from tests.conftest import FakeLLM, text_block, tool_block

PHONE = "+17805551234"
PHOTO = Path(__file__).resolve().parents[1] / "app" / "static" / "estimators" / "john.jpg"


def sms(client, body, sid):
    return client.post("/twilio/sms", data={"From": PHONE, "Body": body, "MessageSid": sid, "NumMedia": "0"})


def last_tool_result(llm):
    msgs = llm.calls[-1]["messages"]
    return [json.loads(r["content"]) for r in msgs[-1]["content"]]


def test_full_booking_flow(services):
    PHOTO.write_bytes(b"jpg")
    try:
        services.llm = FakeLLM([
            [tool_block(1, "save_lead_details", {"work_type": "roof_replacement", "summary": "New shingle roof"})],
            [text_block("Hi! I'm JGR's automated assistant. What's your name and address? Reply STOP to opt out.")],
            [tool_block(2, "save_lead_details", {"first_name": "Pat", "last_name": "Lee", "email": "Pat@X.com",
                                                 "street": "123 Main St NW", "city": "Edmonton"}),
             tool_block(3, "check_postal_code", {"postal_code": "t6e1a1"})],
            [tool_block(4, "get_available_times", {})],
            [text_block("John can come Mon at 10, Tue at 8 or Wed at 8. Which works?")],
            [tool_block(5, "book_site_visit", {"slot_id": "S1"})],
            [text_block("You're booked!")],
        ])
        with TestClient(app) as client:
            assert sms(client, "Hi, I need a new roof", "SMa").status_code == 200
            assert services.sms.sent[-1]["body"].startswith("Hi! I'm JGR")
            sms(client, "Pat Lee, 123 Main St NW Edmonton T6E 1A1, Pat@X.com", "SMb")
            check = last_tool_result(services.llm)[0]
            assert check["times"] and check["estimator"] == "John"
            sms(client, "The first one", "SMc")
            booked = last_tool_result(services.llm)[0]
            assert booked["booked"] is True, booked
            assert services.sms.sent[-1]["body"] == "You're booked!"
            assert services.sms.sent[-1]["media"] == "https://agent.example.com/static/estimators/john.jpg"
            # Twilio retry of the same message is ignored
            n = len(services.llm.calls)
            sms(client, "The first one", "SMc")
            assert len(services.llm.calls) == n
        ev = services.graph.events[0]
        assert ev["mailbox"] == "johnr@jaysonglobal.com" and ev["attendees"] == [("pat@x.com", "Pat Lee")]
        jt = services.jobtread.created[0]
        assert jt["booked"] and jt["assignment"].estimator["name"] == "John Ruthven"
        assert jt["lead"]["postal_code"] == "T6E 1A1" and "Pat Lee" in jt["transcript"]
        assert any("Visit booked" in m["subject"] for m in services.graph.mails)
        with dbmod.SessionLocal() as s:
            ap = s.scalars(select(dbmod.Appointment)).one()
            assert ap.estimator_name == "John Ruthven" and ap.jobtread_job_id == "JOB1"
    finally:
        PHOTO.unlink(missing_ok=True)


def test_cannot_book_service_job_by_text(services):
    services.llm = FakeLLM([
        [tool_block(1, "save_lead_details", {"work_type": "roof_repair", "postal_code": "T6E 1A1"}),
         tool_block(2, "get_available_times", {})],
        [text_block("ok")],
    ])
    with TestClient(app) as client:
        sms(client, "my roof is leaking", "SM1")
        res = last_tool_result(services.llm)
        assert "error" in res[1]
    assert services.graph.events == []


def test_office_lead_and_staff_takeover(services):
    services.llm = FakeLLM([
        [tool_block(1, "save_lead_details", {"first_name": "Sam", "street": "1 Bow Tr", "city": "Calgary",
                                             "postal_code": "T2E 1A1", "work_type": "roof_replacement"}),
         tool_block(2, "create_lead_for_office", {"reason": "Calgary lead"})],
        [text_block("Thanks Sam, our Calgary office will be in touch.")],
    ])
    with TestClient(app) as client:
        sms(client, "New roof in Calgary, Sam, 1 Bow Tr T2E 1A1", "SM1")
        assert services.jobtread.created[0]["assignment"].sales_rep == "Hassan Mehedi"
        assert services.jobtread.created[0]["booked"] is None
        n_llm = len(services.llm.calls)
        sms(client, "Thanks!", "SM2")                     # staff owns it now: no AI call, one ack
        assert len(services.llm.calls) == n_llm
        assert "passed your message" in services.sms.sent[-1]["body"]
        # staff reply from the inbox
        with dbmod.SessionLocal() as s:
            cid = s.scalars(select(dbmod.Conversation.id)).one()
        r = client.post(f"/admin/c/{cid}/reply", data={"body": "Hi Sam, Hassan here."}, auth=("jgr", "pw"))
        assert r.status_code == 200
        assert services.sms.sent[-1]["body"] == "Hi Sam, Hassan here."
        assert client.get("/admin").status_code == 401
        assert "Sam" in client.get("/admin", auth=("jgr", "pw")).text


def test_stop_opts_out(services):
    services.llm = FakeLLM([[text_block("hello")]])
    with TestClient(app) as client:
        sms(client, "STOP", "SM1")
        sms(client, "hi again", "SM2")
    assert services.sms.sent == [] and services.llm.calls == []


def test_agent_error_hands_off(services):
    class Boom:
        def __init__(self):
            self.messages = self

        def create(self, **kw):
            raise RuntimeError("api down")
    services.llm = Boom()
    with TestClient(app) as client:
        sms(client, "hello", "SM1")
    assert "passed it to our office" in services.sms.sent[-1]["body"]
    assert any("[CHECK]" in m["subject"] for m in services.graph.mails)


def test_reminders(services, monkeypatch):
    from app import background
    with dbmod.SessionLocal() as s:
        conv = dbmod.Conversation(phone=PHONE, lead={"first_name": "Pat"}, state={})
        s.add(conv)
        s.flush()
        start = datetime(2026, 12, 22, 14, 0, tzinfo=TZ).astimezone(timezone.utc)   # 2pm Alberta
        s.add(dbmod.Appointment(conversation_id=conv.id, estimator_email="johnr@jaysonglobal.com",
                                estimator_name="John Ruthven", calendar_email="johnr@jaysonglobal.com",
                                start_utc=start, end_utc=start + timedelta(hours=1), address="123 Main St NW, Edmonton"))
        s.commit()
    background.due_reminders(start - timedelta(hours=8))          # 6am: too early
    assert services.sms.sent == []
    background.due_reminders(start - timedelta(hours=6))          # 8am: morning reminder
    assert "coming today at 2 PM" in services.sms.sent[-1]["body"]
    background.due_reminders(start - timedelta(hours=3))          # nothing new
    assert len(services.sms.sent) == 1
    background.due_reminders(start - timedelta(minutes=55))       # hour-before reminder
    assert "in about an hour" in services.sms.sent[-1]["body"] and len(services.sms.sent) == 2
    background.due_reminders(start - timedelta(minutes=30))
    assert len(services.sms.sent) == 2


def test_webform_first_text(services, monkeypatch):
    from app import conversation
    monkeypatch.setattr(conversation, "within_outbound_hours", lambda now: True)
    services.llm = FakeLLM([[text_block("Hi Dana, thanks for contacting JGR! Reply STOP to opt out.")]])
    with TestClient(app) as client:
        assert client.post("/webform", json={"name": "Dana Ray", "phone": "780-555-1234"}).status_code == 403
        r = client.post("/webform", headers={"X-Webform-Secret": "sekret"},
                        json={"name": "Dana Ray", "phone": "780-555-1234", "message": "Need eavestroughs"})
        assert r.status_code == 200
    assert services.sms.sent[-1]["body"].startswith("Hi Dana")
    with dbmod.SessionLocal() as s:
        conv = s.scalars(select(dbmod.Conversation)).one()
        assert conv.lead["last_name"] == "Ray" and conv.lead["lead_source"] == "Website"
