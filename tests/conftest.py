import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DB = ROOT / "tests" / "test.db"
if DB.exists():
    DB.unlink()
os.environ.update({
    "DATABASE_URL": f"sqlite:///{DB}", "RUN_BACKGROUND_LOOP": "false", "VALIDATE_TWILIO_SIGNATURE": "false",
    "TEST_MODE": "false", "JOBTREAD_WRITES": "true", "ADMIN_PASSWORD": "pw", "WEBFORM_SECRET": "sekret",
    "DEBOUNCE_SECONDS": "0", "PUBLIC_BASE_URL": "https://agent.example.com",
})

import pytest  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from app import db as dbmod  # noqa: E402
from app.services import Services, set_services  # noqa: E402
from app.config import config  # noqa: E402


class FakeSMS:
    def __init__(self):
        self.sent = []

    def send(self, to, body, media_url=None):
        self.sent.append({"to": to, "body": body, "media": media_url})
        return f"SM{len(self.sent)}"

    def valid_signature(self, url, params, sig):
        return True


class FakeJT:
    def __init__(self):
        self.created, self.matches = [], []

    def find_by_phone(self, phone):
        return self.matches

    def create_lead(self, lead, a, booked_label, transcript, existing_account_id=None):
        self.created.append({"lead": lead, "assignment": a, "booked": booked_label, "transcript": transcript})
        return {"jobId": "JOB1", "number": "99999", "url": "https://app.jobtread.com/jobs/JOB1"}


class FakeGraph:
    def __init__(self):
        self.busy, self.events, self.mails = [], [], []

    def busy_times(self, mailbox, start, end):
        return list(self.busy)

    def create_event(self, mailbox, subject, body, start, end, location, attendees):
        self.events.append({"mailbox": mailbox, "subject": subject, "start": start, "attendees": attendees})
        return "EV1"

    def send_mail(self, to, subject, body):
        self.mails.append({"to": to, "subject": subject})


def text_block(t):
    return SimpleNamespace(type="text", text=t)


def tool_block(i, name, inp):
    return SimpleNamespace(type="tool_use", id=f"tu{i}", name=name, input=inp)


class FakeLLM:
    """Plays back a script. Each script step is a list of blocks (one Claude response)."""
    def __init__(self, steps=None):
        self.steps = list(steps or [])
        self.calls = []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        if not self.steps:
            return SimpleNamespace(content=[text_block("(no script)")])
        return SimpleNamespace(content=self.steps.pop(0))


@pytest.fixture()
def services():
    dbmod.Base.metadata.drop_all(dbmod.engine)
    dbmod.init_db()
    s = Services(sms=FakeSMS(), jobtread=FakeJT(), graph=FakeGraph(), llm=FakeLLM(), cfg=config)
    set_services(s)
    return s
