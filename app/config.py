"""Environment settings (secrets and switches). Set these in Render > Environment.

Business rules (estimators, postal codes, hours) live in settings.json instead.
"""
import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


@dataclass
class Config:
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", "sqlite:///./local.db"))
    public_base_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"))

    # Twilio
    twilio_account_sid: str = field(default_factory=lambda: os.environ.get("TWILIO_ACCOUNT_SID", ""))
    twilio_auth_token: str = field(default_factory=lambda: os.environ.get("TWILIO_AUTH_TOKEN", ""))
    twilio_from_number: str = field(default_factory=lambda: os.environ.get("TWILIO_FROM_NUMBER", ""))
    twilio_messaging_service_sid: str = field(default_factory=lambda: os.environ.get("TWILIO_MESSAGING_SERVICE_SID", ""))
    validate_twilio_signature: bool = field(default_factory=lambda: _bool("VALIDATE_TWILIO_SIGNATURE", True))

    # Claude
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""))
    claude_model: str = field(default_factory=lambda: os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5"))

    # JobTread
    jobtread_grant_key: str = field(default_factory=lambda: os.environ.get("JOBTREAD_GRANT_KEY", ""))
    jobtread_org_id: str = field(default_factory=lambda: os.environ.get("JOBTREAD_ORG_ID", "22P3rsmawtV2"))
    jobtread_writes: bool = field(default_factory=lambda: _bool("JOBTREAD_WRITES", False))

    # Microsoft 365 (Entra app with Calendars.ReadWrite + Mail.Send application permissions)
    ms_tenant_id: str = field(default_factory=lambda: os.environ.get("MS_TENANT_ID", ""))
    ms_client_id: str = field(default_factory=lambda: os.environ.get("MS_CLIENT_ID", ""))
    ms_client_secret: str = field(default_factory=lambda: os.environ.get("MS_CLIENT_SECRET", ""))
    alert_from_mailbox: str = field(default_factory=lambda: os.environ.get("ALERT_FROM_MAILBOX", "estimates@jaysonglobal.com"))
    staff_alert_emails: list[str] = field(default_factory=lambda: _list("STAFF_ALERT_EMAILS") or ["estimates@jaysonglobal.com"])

    # Staff inbox login
    admin_username: str = field(default_factory=lambda: os.environ.get("ADMIN_USERNAME", "jgr"))
    admin_password: str = field(default_factory=lambda: os.environ.get("ADMIN_PASSWORD", ""))

    # Inbox watcher: lead emails in this mailbox get a first text (blank = off)
    lead_inbox: str = field(default_factory=lambda: os.environ.get("LEAD_INBOX", ""))
    # Shared rules file written by the Lead Intake page (SharePoint site "JGR Automations"). Blank = off.
    rules_site_id: str = field(default_factory=lambda: os.environ.get("RULES_SITE_ID", ""))
    rules_file_path: str = field(default_factory=lambda: os.environ.get("RULES_FILE_PATH", "lead-rules.json"))

    # Website form
    webform_secret: str = field(default_factory=lambda: os.environ.get("WEBFORM_SECRET", ""))

    # Test mode: only these phone numbers get replies, and every booking goes on TEST_CALENDAR_EMAIL
    test_mode: bool = field(default_factory=lambda: _bool("TEST_MODE", True))
    test_phones: list[str] = field(default_factory=lambda: _list("TEST_PHONES"))
    test_calendar_email: str = field(default_factory=lambda: os.environ.get("TEST_CALENDAR_EMAIL", "jonathan@jaysonglobal.com"))

    # Background loop (reminders, queued first texts)
    run_background_loop: bool = field(default_factory=lambda: _bool("RUN_BACKGROUND_LOOP", True))
    debounce_seconds: float = field(default_factory=lambda: float(os.environ.get("DEBOUNCE_SECONDS", "3")))


config = Config()
