"""Database: conversations, messages and booked appointments.

Uses Postgres on Render (DATABASE_URL) and a local SQLite file for development and tests.
"""
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Integer, String, Text,
                        create_engine, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from .config import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True)   # E.164
    # agent = the AI is answering; staff = a person has taken over; opted_out = replied STOP
    status: Mapped[str] = mapped_column(String(20), default="agent")
    source: Mapped[str] = mapped_column(String(20), default="sms")           # sms | webform
    lead: Mapped[dict] = mapped_column(JSON, default=dict)                    # details collected so far
    state: Mapped[dict] = mapped_column(JSON, default=dict)                   # offered slots, lookup results, flags
    jobtread_job_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    handoff_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    urgent: Mapped[bool] = mapped_column(Boolean, default=False)
    pending_first_text: Mapped[bool] = mapped_column(Boolean, default=False)
    last_ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    messages: Mapped[list["Message"]] = relationship(back_populates="conversation", order_by="Message.id",
                                                      cascade="all, delete-orphan")
    appointments: Mapped[list["Appointment"]] = relationship(back_populates="conversation",
                                                              cascade="all, delete-orphan")


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))        # in | out
    author: Mapped[str] = mapped_column(String(20))          # customer | agent | staff | system
    body: Mapped[str] = mapped_column(Text, default="")
    media_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    twilio_sid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    handled: Mapped[bool] = mapped_column(Boolean, default=False)   # inbound: agent has answered it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Appointment(Base):
    __tablename__ = "appointments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    estimator_email: Mapped[str] = mapped_column(String(120))
    estimator_name: Mapped[str] = mapped_column(String(120))
    calendar_email: Mapped[str] = mapped_column(String(120))    # where the event was put (test calendar in test mode)
    start_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    address: Mapped[str] = mapped_column(Text)
    graph_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    jobtread_job_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="booked")   # booked | cancelled
    morning_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    hour_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    conversation: Mapped[Conversation] = relationship(back_populates="appointments")


class ProcessedEmail(Base):
    """Lead emails the inbox watcher has already handled, so none is texted twice."""
    __tablename__ = "processed_emails"
    message_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KeyValue(Base):
    __tablename__ = "key_values"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


def _engine_url(url: str) -> str:
    # Render gives postgres://... ; SQLAlchemy + psycopg 3 wants postgresql+psycopg://...
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def make_engine(url: str | None = None):
    url = _engine_url(url or config.database_url)
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(url, **kwargs)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db(eng=None):
    Base.metadata.create_all(eng or engine)


def get_or_create_conversation(session, phone: str, source: str = "sms") -> Conversation:
    conv = session.scalar(select(Conversation).where(Conversation.phone == phone))
    if conv is None:
        conv = Conversation(phone=phone, source=source, lead={}, state={})
        session.add(conv)
        session.flush()
    return conv
