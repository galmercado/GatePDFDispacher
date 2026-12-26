"""Automation API (/api/v1): another system - a Google Apps Script, a Python job - creates matches and adds ticket PDFs.

Authentication: a key in `Authorization: Bearer <key>` (or `X-API-Key`). Keys are created and revoked on the API keys page; only
their hashes are stored. The old single TICKETS_API_KEY from .env keeps working. Every answer is JSON: {"ok": true, ...} or
{"ok": false, "error": "..."} with a matching HTTP status. Calls that carry a `ref` are idempotent: sending the same one again
changes nothing, so a job can safely retry."""
import asyncio
import base64
import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import __version__, config, data
from .database import get_db
from .inbox import match_or_create_event
from .models import ApiKey, AppSetting, Attendee, Event, SpareTicket, Ticket, utcnow
from .pdfs import DriveError, _letters, canonical_opponent, fetch_drive_pdf, parse_ticket_header, read_ticket_meta
from .services import PdfProcessingError, add_ticket_pdf, ticket_status

router = APIRouter()
KEY_PREFIX = "gk_"


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"ok": False, "error": exc.message}, status_code=exc.status)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(db: Session, name: str) -> tuple[ApiKey, str]:
    """A new key: returns the row and the plain key (never stored, show it once)."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(name=" ".join(name.split())[:64] or "API key", prefix=key[:10], key_hash=hash_key(key))
    db.add(row)
    db.commit()
    return row, key


def authenticate(request: Request, db: Session = Depends(get_db)) -> str:
    """Dependency: the name of the key that made the call, or an ApiError (503 when no key exists at all, 401 for a wrong one)."""
    given = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    has_keys = db.query(ApiKey.id).first() is not None                  # a revoked key still counts: the answer is then 401, not "off"
    if not has_keys and not config.TICKETS_API_KEY:
        raise ApiError(503, "The API is switched off: create a key on the API keys page (admins) first.")
    if not given:
        raise ApiError(401, "Missing API key: send it as 'Authorization: Bearer <key>'.")
    row = db.query(ApiKey).filter(ApiKey.key_hash == hash_key(given), ApiKey.revoked.is_(False)).first()
    if row is not None:
        row.last_used_at = utcnow()
        db.commit()
        return row.name
    if config.TICKETS_API_KEY and secrets.compare_digest(given.encode(), config.TICKETS_API_KEY.encode()):
        return "TICKETS_API_KEY"
    raise ApiError(401, "Wrong or revoked API key.")


# --------------------------------------------------------------------------- reading the request

class Params:
    """The fields of a call, whether it came as JSON or as a multipart/form post, plus the PDF if it was uploaded."""

    def __init__(self, fields: dict, content: bytes | None, filename: str):
        self.fields, self.content, self.filename = fields, content, filename

    def get(self, name: str, default: str = "") -> str:
        value = self.fields.get(name)
        return default if value is None else str(value).strip()


async def read_params(request: Request) -> Params:
    ctype = request.headers.get("content-type", "").lower()
    if "json" in ctype:
        try:
            body = await request.json()
        except ValueError:
            raise ApiError(400, "The body is not valid JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "The JSON body must be an object.")
        content, filename = None, str(body.get("filename") or "")
        if body.get("file_base64"):
            try:
                content = base64.b64decode(str(body["file_base64"]).split(",", 1)[-1], validate=False)
            except ValueError:
                raise ApiError(400, "file_base64 is not valid base64.")
        return Params(body, content, filename)
    form = await request.form() if ("form" in ctype or "multipart" in ctype) else {}
    fields, content, filename = {}, None, ""
    for key, value in form.items():
        if hasattr(value, "filename") and hasattr(value, "read"):
            if key == "file" and value.filename:
                content, filename = await value.read(config.MAX_PDF_BYTES + 1), value.filename
        else:
            fields[key] = value
    return Params(fields, content, filename)


def parse_when(text: str) -> datetime | None:
    """'2026-12-30', '2026-12-30T20:30', '30/12/2026 20:30', '30.12.26' -> datetime (date only = no time of day)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "").split("+")[0])
    except ValueError:
        pass
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})(?:[ T]+(\d{1,2}):(\d{2}))?$", text)
    if m:
        d, mo, y, hh, mm = m.groups()
        try:
            return datetime(int(y) + (2000 if int(y) < 100 else 0), int(mo), int(d), int(hh or 0), int(mm or 0))
        except ValueError:
            pass
    raise ApiError(422, f"date: cannot read “{text}” - use 2026-12-30 or 2026-12-30T20:30.")


# --------------------------------------------------------------------------- matches

def event_json(db: Session, event: Event) -> dict:
    status = ticket_status(db, event.id)
    assigned = db.query(func.count(Ticket.id)).filter(Ticket.event_id == event.id, Ticket.file_path != "").scalar()
    return {"event_id": event.id, "name": event.name, "date": event.event_date.isoformat(timespec="minutes"), "location": event.location,
            "ref": event.api_ref, "guests": db.query(func.count(Attendee.id)).filter(Attendee.event_id == event.id).scalar(),
            "assigned_pages": assigned, "spare_pages": status["spare"], "ticket_pages": assigned + status["spare"],
            "tickets_missing": status["missing"]}


def find_or_create_event(db: Session, *, opponent: str, when: datetime | None, has_time: bool, location: str, name: str, ref: str,
                         allow_create: bool = True) -> tuple[Event | None, bool]:
    """The match for these details: by `ref` (the outside job's own key), else the same opponent on the same day; created when it
    does not exist. Returns (event, created); event is None only when it does not exist and cannot be created."""
    if ref:
        found = db.query(Event).filter(Event.api_ref == ref).first()
        if found is not None:
            return found, False
    key = _letters(canonical_opponent(opponent)) if opponent else ""
    games = [e for e in db.query(Event).order_by(Event.event_date).all() if key and key in _letters(e.name)]
    if when is not None:
        for event in games:
            if event.event_date.date() == when.date():
                if ref and not event.api_ref:
                    event.api_ref = ref
                    db.commit()
                return event, False
    elif games:                                                            # no date given: the next game against that team
        upcoming = [e for e in games if e.event_date >= utcnow() - timedelta(days=1)]
        if upcoming:
            return upcoming[0], False
    if not allow_create or when is None or not (opponent or name):
        return None, False
    rival = canonical_opponent(opponent) if opponent else ""
    event = Event(name=name or f"{data.HOME_TEAM} {data.VERSUS} {rival}", location=location or data.DEFAULT_LOCATION,
                  event_date=when if has_time else when.replace(hour=20, minute=0), api_ref=ref or None)
    db.add(event)
    db.commit()
    return event, True


@router.get("/api/v1/ping")
def ping(key: str = Depends(authenticate)):
    """Check the key and the address: {"ok": true, "key": "<name of the key>", "version": ...}."""
    return {"ok": True, "key": key, "version": __version__}


@router.get("/api/v1/events")
def list_events(upcoming: int = 1, limit: int = 50, key: str = Depends(authenticate), db: Session = Depends(get_db)):
    query = db.query(Event)
    if upcoming:
        query = query.filter(Event.event_date >= utcnow() - timedelta(days=1))
    events = query.order_by(Event.event_date).limit(max(1, min(limit, 200))).all()
    return {"ok": True, "events": [event_json(db, e) for e in events]}


@router.get("/api/v1/events/{event_id}")
def get_event(event_id: int, key: str = Depends(authenticate), db: Session = Depends(get_db)):
    event = db.get(Event, event_id)
    if event is None:
        raise ApiError(404, "No such event.")
    return {"ok": True, **event_json(db, event)}


@router.post("/api/v1/events")
async def create_event(request: Request, key: str = Depends(authenticate), db: Session = Depends(get_db)):
    """Create a match (or return the existing one - same `ref`, or same opponent on the same day).
    Fields: opponent (or name), date, location, ref."""
    p = await read_params(request)
    opponent, name = p.get("opponent"), p.get("name")
    if not opponent and not name:
        raise ApiError(422, "Send `opponent` (e.g. הפועל אילת) or a full `name`.")
    raw_when = p.get("date")
    when = parse_when(raw_when)
    if when is None:
        raise ApiError(422, "Send `date` (2026-12-30 or 2026-12-30T20:30).")
    event, created = find_or_create_event(db, opponent=opponent, when=when, has_time=bool(when.hour or when.minute), location=p.get("location"),
                                          name=name, ref=p.get("ref"))
    return JSONResponse({"ok": True, "created": created, **event_json(db, event)}, status_code=201 if created else 200)


# --------------------------------------------------------------------------- tickets

@router.post("/api/tickets")
@router.post("/api/v1/tickets")
async def add_tickets(request: Request, key: str = Depends(authenticate), db: Session = Depends(get_db)):
    """Add a ticket PDF to a match and hand its pages to the guests. The PDF comes as `file` (multipart), as `file_base64` (JSON)
    or as `url` (a Google Drive link the server downloads itself). The match is: `event_id`, or `opponent` (+ `date`, `location`,
    `name`, `event_ref` - created when it does not exist), or a `header` like 'קיבלת כרטיסים למכבי ת"א - הפועל אילת - לא מסומן'
    (opponent from the header, date and venue from the first page). `ref` makes the call idempotent. `priority` names a category
    to serve first."""
    p = await read_params(request)
    try:
        if p.content is not None:
            content = p.content
            if len(content) > config.MAX_PDF_BYTES:
                raise ApiError(413, f"File is too large ({config.MAX_PDF_BYTES // (1024 * 1024)} MB max).")
        elif p.get("url"):
            content = await fetch_drive_pdf(p.get("url"))
        else:
            raise ApiError(422, "Send the PDF as `file`, `file_base64` or a Google Drive link as `url`.")
        if not content.lstrip().startswith(b"%PDF"):
            raise ApiError(422, "That is not a PDF file.")

        ref = p.get("ref")
        meta = read_ticket_meta(content)
        header_info = None
        event, created = None, False
        if p.get("event_id"):
            event = db.get(Event, int(p.get("event_id")) if p.get("event_id").isdigit() else 0)
            if event is None:
                raise ApiError(404, "No such event (event_id).")
        elif p.get("opponent") or p.get("name"):
            when = parse_when(p.get("date")) or meta["when"]
            event, created = find_or_create_event(
                db, opponent=p.get("opponent"), when=when, has_time=bool(when and (when.hour or when.minute)) if when else False,
                location=p.get("location") or meta["location"], name=p.get("name"), ref=p.get("event_ref"))
            if event is None:
                raise ApiError(422, "No date: send `date`, or make sure the first page of the PDF shows it.")
        else:
            header = p.get("header") or p.filename
            try:
                header_info = parse_ticket_header(header)
            except ValueError as exc:
                raise ApiError(422, f"Say which match this is: send `event_id`, or `opponent` and `date`, or a `header`. ({exc})")
            event, created, problem = match_or_create_event(db, header_info, meta)
            if event is None:
                raise ApiError(422, problem)
            if p.get("event_ref") and not event.api_ref:
                event.api_ref = p.get("event_ref")
                db.commit()

        if ref and db.get(AppSetting, f"ref.{event.id}.{ref}"):
            return {"ok": True, "duplicate": True, "created_event": False, "event_id": event.id, "event": event.name,
                    "message": f"`ref` {ref} was already added to this match - nothing changed."}
        digest = f"tkh.{event.id}.{hashlib.sha256(content).hexdigest()[:24]}"
        if db.get(AppSetting, digest) and (db.query(Ticket).filter(Ticket.event_id == event.id).first()
                                           or db.query(SpareTicket).filter(SpareTicket.event_id == event.id).first()):
            return {"ok": True, "duplicate": True, "created_event": created, "event_id": event.id, "event": event.name,
                    "message": "This exact file was uploaded before - nothing changed."}
        result = await asyncio.to_thread(add_ticket_pdf, db, event.id, content, False, None, p.get("priority"))
    except DriveError as exc:
        raise ApiError(422, str(exc))
    except PdfProcessingError as exc:
        raise ApiError(422, str(exc))
    db.merge(AppSetting(key=digest, value=utcnow().isoformat()))
    if ref:
        db.merge(AppSetting(key=f"ref.{event.id}.{ref}", value=utcnow().isoformat()))
    db.commit()
    return {"ok": True, "duplicate": False, "created_event": created, "event_id": event.id, "event": event.name,
            "date": event.event_date.isoformat(timespec="minutes"), "location": event.location,
            "opponent": (header_info or {}).get("opponent") or p.get("opponent"), "seating": (header_info or {}).get("seating", ""),
            "pages": result["pages"], "assigned": result["assigned"], "assigned_by_category": result.get("by_category", {}),
            "spare": result["spare"], "missing": result["missing"],
            "duplicate_pages": [{"page": n, "same_code_as": of} for n, of in result["duplicates"]],
            "pages_without_readable_code": result["unreadable"]}
