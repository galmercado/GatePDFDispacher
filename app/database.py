"""SQLite engine (WAL mode), declarative Base and session dependency."""
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from . import config


class Base(DeclarativeBase):
    pass


def _prepare_sqlite_dir(url: str) -> None:
    if url.startswith("sqlite:///") and ":memory:" not in url:
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)


_prepare_sqlite_dir(config.DATABASE_URL)

engine: Engine = create_engine(
    config.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("PRAGMA synchronous=NORMAL;")
    cur.execute("PRAGMA foreign_keys=ON;")
    cur.execute("PRAGMA busy_timeout=30000;")
    cur.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def migrate(bind: Engine) -> None:
    """Add columns introduced after the first release to pre-existing databases (SQLite)."""
    insp = inspect(bind)
    names = insp.get_table_names()
    if "tickets" in names and "delivered_at" not in {c["name"] for c in insp.get_columns("tickets")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN delivered_at DATETIME"))
    if "sent_messages" in names and "ticket_id" not in {c["name"] for c in insp.get_columns("sent_messages")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE sent_messages ADD COLUMN ticket_id INTEGER"))
    for table in ("sent_messages", "orphan_messages"):
        if table in names and "line_id" not in {c["name"] for c in insp.get_columns(table)}:
            with bind.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN line_id INTEGER"))
    if "events" in names and "lines_tested_at" not in {c["name"] for c in insp.get_columns("events")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE events ADD COLUMN lines_tested_at DATETIME"))
    if "attendees" in names and "external_ref" not in {c["name"] for c in insp.get_columns("attendees")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE attendees ADD COLUMN external_ref VARCHAR(32)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_attendees_external_ref ON attendees (external_ref)"))
    if "whatsapp_lines" in names:
        line_cols = {c["name"] for c in insp.get_columns("whatsapp_lines")}
        with bind.begin() as conn:
            if "profile_set" not in line_cols:
                conn.execute(text("ALTER TABLE whatsapp_lines ADD COLUMN profile_set BOOLEAN NOT NULL DEFAULT 0"))
            if "profile_error" not in line_cols:
                conn.execute(text("ALTER TABLE whatsapp_lines ADD COLUMN profile_error TEXT"))
    for table in ("tickets", "spare_tickets"):
        if table in names and "qr_code" not in {c["name"] for c in insp.get_columns(table)}:
            with bind.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN qr_code VARCHAR(600) NOT NULL DEFAULT ''"))
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN file_hash VARCHAR(64) NOT NULL DEFAULT ''"))
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_qr_code ON {table} (qr_code)"))
    if "events" in names and "api_ref" not in {c["name"] for c in insp.get_columns("events")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE events ADD COLUMN api_ref VARCHAR(120)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_api_ref ON events (api_ref)"))
    if "tickets" in names and "send_failed" not in {c["name"] for c in insp.get_columns("tickets")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN send_failed BOOLEAN NOT NULL DEFAULT 0"))
    if "whatsapp_lines" in names and "fail_streak" not in {c["name"] for c in insp.get_columns("whatsapp_lines")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE whatsapp_lines ADD COLUMN fail_streak INTEGER NOT NULL DEFAULT 0"))
    if "attendees" in names and "shirt_hold" not in {c["name"] for c in insp.get_columns("attendees")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE attendees ADD COLUMN shirt_hold INTEGER NOT NULL DEFAULT 0"))
    if "events" in names and "tickets_purged_at" not in {c["name"] for c in insp.get_columns("events")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE events ADD COLUMN tickets_purged_at DATETIME"))
    if "events" in names and "external_id" not in {c["name"] for c in insp.get_columns("events")}:
        with bind.begin() as conn:
            conn.execute(text("ALTER TABLE events ADD COLUMN external_id VARCHAR(32)"))
    if "sent_messages" in insp.get_table_names():
        if "delete_at" not in {c["name"] for c in insp.get_columns("sent_messages")}:
            with bind.begin() as conn:
                conn.execute(text("ALTER TABLE sent_messages ADD COLUMN delete_at DATETIME"))
    if "attendees" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("attendees")}
    with bind.begin() as conn:
        if "category" not in cols:
            conn.execute(text("ALTER TABLE attendees ADD COLUMN category VARCHAR(32) NOT NULL DEFAULT 'פתוח'"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_attendees_category ON attendees (category)"))
        counts_added = False
        for col in ("adult_count", "youth_count"):
            if col not in cols:
                conn.execute(text(f"ALTER TABLE attendees ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"))
                counts_added = True
        if counts_added:  # every pre-existing ticket counts as an adult ticket
            conn.execute(text("UPDATE attendees SET adult_count = ticket_count"))
    _migrate_admission(bind)


def init_db() -> None:
    from . import models  # noqa: F401  (register tables)

    Base.metadata.create_all(bind=engine)
    migrate(engine)


def _migrate_admission(bind: Engine) -> None:
    """Partial entry: remember how many adult/youth tickets were let in. Already admitted guests count in full."""
    insp = inspect(bind)
    if "attendees" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("attendees")}
    if "admitted_adult" in cols:
        return
    with bind.begin() as conn:
        conn.execute(text("ALTER TABLE attendees ADD COLUMN admitted_adult INTEGER NOT NULL DEFAULT 0"))
        conn.execute(text("ALTER TABLE attendees ADD COLUMN admitted_youth INTEGER NOT NULL DEFAULT 0"))
        conn.execute(text("UPDATE attendees SET admitted_adult = adult_count, admitted_youth = youth_count "
                          "WHERE checked_in = 1"))
