#!/usr/bin/env python3
"""Client for the Gate automation API: create matches and add ticket PDFs from a script or a scheduled job.

    pip install requests
    export GATE_URL=https://gatetickets.duckdns.org
    export GATE_KEY=gk_...                       # created on the site: API keys page (admins)

    python gate_client.py ping
    python gate_client.py event   --opponent "הפועל אילת" --date 2026-12-30T20:30 --ref my-job-42
    python gate_client.py tickets tickets.pdf --opponent "הפועל אילת" --date 2026-12-30T20:30 --ref drive-file-id
    python gate_client.py tickets --drive-url "https://drive.google.com/file/d/<id>/view" --header 'קיבלת כרטיסים למכבי ת"א - הפועל אילת - לא מסומן'
    python gate_client.py events

In Python:

    from gate_client import GateClient
    gate = GateClient("https://gatetickets.duckdns.org", key)
    result = gate.add_tickets("tickets.pdf", opponent="הפועל אילת", date="2026-12-30T20:30", ref=drive_file_id)

`ref` makes a call idempotent (the same ref is never added twice), so a job may retry freely; the client already retries
network errors and 5xx answers a few times.
"""
import argparse
import json
import os
import sys
import time


class GateError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status, self.message = status, message


class GateClient:
    def __init__(self, base_url: str, api_key: str, timeout: float = 900, retries: int = 3, session=None):
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.timeout, self.retries = timeout, retries
        if session is None:
            import requests
            session = requests.Session()
        self.session = session

    def _call(self, method: str, path: str, **kwargs):
        last = None
        for attempt in range(self.retries + 1):
            try:
                resp = self.session.request(method, self.base + path, headers=self.headers, timeout=self.timeout, **kwargs)
            except Exception as exc:                                  # network trouble: try again
                last = GateError(0, f"{exc.__class__.__name__}: {exc}")
            else:
                try:
                    body = resp.json()
                except ValueError:
                    body = {"ok": False, "error": resp.text[:300]}
                if resp.status_code < 400 and body.get("ok", True):
                    return body
                last = GateError(resp.status_code, str(body.get("error") or body))
                if resp.status_code < 500:                            # a real answer (bad key, bad data): retrying cannot help
                    raise last
            if attempt < self.retries:
                time.sleep(2 ** attempt * 2)
                for fh in (kwargs.get("files") or {}).values():       # rewind an uploaded file before the next try
                    if hasattr(fh[1], "seek"):
                        fh[1].seek(0)
        raise last

    def ping(self) -> dict:
        return self._call("GET", "/api/v1/ping")

    def events(self, upcoming: bool = True, limit: int = 50) -> list:
        """The matches, earliest first (upcoming ones by default)."""
        return self._call("GET", "/api/v1/events", params={"upcoming": int(upcoming), "limit": limit})["events"]

    def event(self, event_id: int) -> dict:
        return self._call("GET", f"/api/v1/events/{event_id}")

    def create_event(self, opponent: str = "", date: str = "", location: str = "", name: str = "", ref: str = "") -> dict:
        """The match for this opponent and day (created if it does not exist). Returns {'event_id', 'created', ...}."""
        fields = {k: v for k, v in dict(opponent=opponent, date=date, location=location, name=name, ref=ref).items() if v}
        return self._call("POST", "/api/v1/events", json=fields)

    def add_tickets(self, pdf_path: str | None = None, *, drive_url: str = "", event_id: int | None = None, opponent: str = "",
                    date: str = "", location: str = "", name: str = "", header: str = "", ref: str = "", event_ref: str = "",
                    priority: str = "") -> dict:
        """Add a PDF (a local file, or a Google Drive link the server downloads itself) to a match. Say which match with
        event_id, or opponent + date (created if new), or a header; see the API keys page of the site."""
        fields = {k: str(v) for k, v in dict(event_id=event_id or "", opponent=opponent, date=date, location=location, name=name,
                                              header=header, ref=ref, event_ref=event_ref, priority=priority, url=drive_url).items() if v}
        if pdf_path:
            with open(pdf_path, "rb") as fh:
                return self._call("POST", "/api/v1/tickets", data=fields, files={"file": (os.path.basename(pdf_path), fh, "application/pdf")})
        if not drive_url:
            raise ValueError("Give a pdf_path or a drive_url.")
        return self._call("POST", "/api/v1/tickets", json=fields)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Gate automation API client")
    ap.add_argument("--url", default=os.getenv("GATE_URL", ""), help="site address (or GATE_URL)")
    ap.add_argument("--key", default=os.getenv("GATE_KEY", ""), help="API key (or GATE_KEY)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping")
    sub.add_parser("events")
    ev = sub.add_parser("event")
    ev.add_argument("--opponent", default=""); ev.add_argument("--date", default=""); ev.add_argument("--location", default="")
    ev.add_argument("--name", default=""); ev.add_argument("--ref", default="")
    tk = sub.add_parser("tickets")
    tk.add_argument("pdf", nargs="?", default=None, help="a local PDF")
    tk.add_argument("--drive-url", default=""); tk.add_argument("--event-id", type=int); tk.add_argument("--opponent", default="")
    tk.add_argument("--date", default=""); tk.add_argument("--location", default=""); tk.add_argument("--name", default="")
    tk.add_argument("--header", default=""); tk.add_argument("--ref", default=""); tk.add_argument("--event-ref", default="")
    tk.add_argument("--priority", default="", help="a category to serve first, e.g. פתוח")
    args = ap.parse_args(argv)
    if not args.url or not args.key:
        ap.error("set GATE_URL and GATE_KEY (or --url / --key)")
    gate = GateClient(args.url, args.key)
    try:
        if args.cmd == "ping":
            out = gate.ping()
        elif args.cmd == "events":
            out = gate.events()
        elif args.cmd == "event":
            out = gate.create_event(args.opponent, args.date, args.location, args.name, args.ref)
        else:
            out = gate.add_tickets(args.pdf, drive_url=args.drive_url, event_id=args.event_id, opponent=args.opponent, date=args.date,
                                   location=args.location, name=args.name, header=args.header, ref=args.ref, event_ref=args.event_ref,
                                   priority=args.priority)
    except GateError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
