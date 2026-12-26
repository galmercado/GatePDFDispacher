"""SQLAlchemy 2.0 ORM models."""
import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, DateTime, Enum, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Role(str, enum.Enum):
    admin = "admin"
    doorman = "doorman"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(Enum(Role), default=Role.doorman)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    location: Mapped[str] = mapped_column(String(255), default="")
    event_date: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    lines_tested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # pre-event WhatsApp line test done
    external_id: Mapped[str | None] = mapped_column(String(32), nullable=True)         # id of this game in the registration system
    api_ref: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)   # key of the outside job that created this match (idempotency)
    tickets_purged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # ticket PDFs deleted after the retention period

    attendees: Mapped[list["Attendee"]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )
    tickets: Mapped[list["Ticket"]] = relationship(
        back_populates="event", cascade="all, delete-orphan"
    )


class Attendee(Base):
    __tablename__ = "attendees"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    phone: Mapped[str] = mapped_column(String(32), index=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    age: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Legacy column kept so databases created before categories existed keep working; unused.
    ticket_type: Mapped[str] = mapped_column(String(64), default="Standard")
    category: Mapped[str] = mapped_column(String(32), default="פתוח", index=True)
    adult_count: Mapped[int] = mapped_column(Integer, default=1)   # מבוגר tickets
    youth_count: Mapped[int] = mapped_column(Integer, default=0)   # נוער tickets
    ticket_count: Mapped[int] = mapped_column(Integer, default=1)  # always adult_count + youth_count
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_ref: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)   # reservation id in the registration system
    shirt_hold: Mapped[int] = mapped_column(Integer, default=0)   # tickets held back until an admin confirms the shirt was paid for
    admitted_adult: Mapped[int] = mapped_column(Integer, default=0)   # tickets let in so far (partial entry)
    admitted_youth: Mapped[int] = mapped_column(Integer, default=0)
    checked_in: Mapped[bool] = mapped_column(Boolean, default=False)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    event: Mapped[Event] = relationship(back_populates="attendees")
    tickets: Mapped[list["Ticket"]] = relationship(
        back_populates="attendee", cascade="all, delete-orphan", order_by="Ticket.page_number"
    )

    @property
    def admitted_total(self) -> int:
        return (self.admitted_adult or 0) + (self.admitted_youth or 0)

    @property
    def remaining_adult(self) -> int:
        return max(0, self.adult_count - (self.admitted_adult or 0))

    @property
    def remaining_youth(self) -> int:
        return max(0, self.youth_count - (self.admitted_youth or 0))

    @property
    def remaining_total(self) -> int:
        return self.remaining_adult + self.remaining_youth

    @property
    def fully_admitted(self) -> bool:
        return self.ticket_count > 0 and self.admitted_total >= self.ticket_count

    @property
    def partially_admitted(self) -> bool:
        return 0 < self.admitted_total < self.ticket_count

    @property
    def held(self) -> int:
        """Tickets currently held back for a missing shirt (never more than what is still to come)."""
        return max(0, min(self.shirt_hold or 0, self.remaining_total))

    @property
    def releasable(self) -> int:
        """Tickets that may be handed out right now."""
        return self.remaining_total - self.held


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (UniqueConstraint("event_id", "page_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    attendee_id: Mapped[int] = mapped_column(
        ForeignKey("attendees.id", ondelete="CASCADE"), index=True
    )
    page_number: Mapped[int] = mapped_column(Integer)
    file_path: Mapped[str] = mapped_column(String(512))
    qr_code: Mapped[str] = mapped_column(String(600), default="", index=True)    # what the page's QR code / barcode says ("" = none readable)
    file_hash: Mapped[str] = mapped_column(String(64), default="")              # SHA-256 of the stored PDF file
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # sent via WhatsApp / shown as QR
    send_failed: Mapped[bool] = mapped_column(Boolean, default=False)   # WhatsApp reported that the message was not delivered
    claim_token: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, default=lambda: uuid.uuid4().hex
    )

    event: Mapped[Event] = relationship(back_populates="tickets")
    attendee: Mapped[Attendee] = relationship(back_populates="tickets")


class SpareTicket(Base):
    """An uploaded ticket page not yet assigned to anyone. Assigned automatically (lowest page
    first) to guests who are missing tickets; a new claim token is issued on assignment."""

    __tablename__ = "spare_tickets"
    __table_args__ = (UniqueConstraint("event_id", "page_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    page_number: Mapped[int] = mapped_column(Integer)
    file_path: Mapped[str] = mapped_column(String(512))
    qr_code: Mapped[str] = mapped_column(String(600), default="", index=True)
    file_hash: Mapped[str] = mapped_column(String(64), default="")


class SentMessage(Base):
    """A ticket message delivered over WhatsApp, kept so it can be deleted for everyone later."""

    __tablename__ = "sent_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    attendee_id: Mapped[int] = mapped_column(ForeignKey("attendees.id", ondelete="CASCADE"), index=True)
    ticket_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # which WhatsApp number sent it
    remote_jid: Mapped[str] = mapped_column(String(64))
    message_id: Mapped[str] = mapped_column(String(128))
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    status: Mapped[str] = mapped_column(String(16), default="sent", index=True)  # sent | deleted | expired
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    delete_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)  # scheduled removal
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ImportIssue(Base):
    """A guest-list row that failed validation. The valid rows are imported right away; these wait
    here until the admin fixes them (and adds the guest) or skips them."""

    __tablename__ = "import_issues"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(32))          # e.g. "Row 7"
    data: Mapped[str] = mapped_column(Text)                 # JSON: the row's values as strings
    errors: Mapped[str] = mapped_column(Text)               # JSON: list of messages
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OrphanMessage(Base):
    """A ticket message whose event was deleted. Kept (without any link to the event) so the scheduled
    random deletion on WhatsApp still happens."""

    __tablename__ = "orphan_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remote_jid: Mapped[str] = mapped_column(String(64))
    message_id: Mapped[str] = mapped_column(String(128))
    sent_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="sent", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    delete_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WhatsAppLine(Base):
    """One WhatsApp number = one Evolution API instance. Sending uses the first healthy line (by priority);
    a line is switched to 'failed' when it errors while another line delivers the same message."""

    __tablename__ = "whatsapp_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(64))
    instance_name: Mapped[str] = mapped_column(String(64), unique=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)   # pending|active|failed|disabled
    connection: Mapped[str] = mapped_column(String(16), default="unknown")           # open|connecting|close|missing|unknown
    daily_cap: Mapped[int] = mapped_column(Integer, default=150)
    sent_today: Mapped[int] = mapped_column(Integer, default=0)
    sent_day: Mapped[str] = mapped_column(String(10), default="")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    profile_set: Mapped[bool] = mapped_column(Boolean, default=False)          # name + picture applied to the WhatsApp account
    profile_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    fail_streak: Mapped[int] = mapped_column(Integer, default=0)               # consecutive messages WhatsApp refused to deliver
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Member(Base):
    """Phone book of organisation members (חברי ארגון): used to fill in missing phone numbers on import."""

    __tablename__ = "members"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    name_key: Mapped[str] = mapped_column(String(255), unique=True, index=True)   # normalised name, for matching
    phone: Mapped[str] = mapped_column(String(32))
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TicketBundle(Base):
    """One link (one QR code) that downloads a ZIP of several of an order's ticket PDFs. Dies with a new
    claim-token rotation (un-admit) or when the guest is removed."""

    __tablename__ = "ticket_bundles"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: uuid.uuid4().hex)
    attendee_id: Mapped[int] = mapped_column(ForeignKey("attendees.id", ondelete="CASCADE"), index=True)
    ticket_ids: Mapped[str] = mapped_column(Text)            # JSON list
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TicketSource(Base):
    """A WhatsApp number whose PDF files are taken as tickets (configured on the Ticket inbox page)."""

    __tablename__ = "ticket_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(64))
    phone: Mapped[str] = mapped_column(String(32), unique=True, index=True)          # digits as WhatsApp reports them
    event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)             # fixed match; None = detect from the file
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InboxEntry(Base):
    """Every PDF that arrived on WhatsApp: what was done with it (stored as tickets, rejected, or from an unknown sender)."""

    __tablename__ = "inbox_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    instance: Mapped[str] = mapped_column(String(64), default="")
    sender: Mapped[str] = mapped_column(String(64), default="", index=True)          # digits
    sender_name: Mapped[str] = mapped_column(String(128), default="")
    message_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    file_name: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(16), default="unknown")   # accepted | duplicate | rejected | error | unknown
    detail: Mapped[str] = mapped_column(Text, default="")
    event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pages: Mapped[int] = mapped_column(Integer, default=0)


class DispatchBatch(Base):
    """A test-console run: tickets sent to chosen numbers on WhatsApp (guests of a match, or the pages of a split PDF)."""

    __tablename__ = "dispatch_batches"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))                      # guests | split
    title: Mapped[str] = mapped_column(String(160), default="")
    event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    redirect_phone: Mapped[str] = mapped_column(String(32), default="")  # test mode: everything goes to this number
    state: Mapped[str] = mapped_column(String(12), default="draft", index=True)   # draft | running | done
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class DispatchItem(Base):
    """One ticket page and who it goes to."""

    __tablename__ = "dispatch_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("dispatch_batches.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(255), default="")
    phone: Mapped[str] = mapped_column(String(32), default="")
    file_path: Mapped[str] = mapped_column(String(512), default="")
    qr_code: Mapped[str] = mapped_column(String(600), default="")
    ticket_id: Mapped[int | None] = mapped_column(Integer, nullable=True)         # the guest's ticket (guest batches)
    attendee_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    index_of: Mapped[str] = mapped_column(String(16), default="1/1")             # "2/3": ticket 2 of the guest's 3
    status: Mapped[str] = mapped_column(String(12), default="queued", index=True)   # queued | sending | sent | failed | skipped
    detail: Mapped[str] = mapped_column(Text, default="")
    line_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    remote_jid: Mapped[str] = mapped_column(String(64), default="")
    message_id: Mapped[str] = mapped_column(String(128), default="")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    unsent: Mapped[bool] = mapped_column(Boolean, default=False)


class ApiKey(Base):
    """A key for the automation API (/api/v1). Only a hash is stored; the key itself is shown once, when it is created."""

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    prefix: Mapped[str] = mapped_column(String(12))                       # first characters, to recognise the key in the list
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
