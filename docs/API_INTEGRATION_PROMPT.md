# Prompt: integrate a system with the Gate ticketing API

Copy everything inside the box below into an AI assistant (or give it to a developer) together with your key and address.
Replace `<BASE_URL>` and `<API_KEY>` (create the key on the site: key icon -> *API keys*).

```text
You are integrating a system with the "Gate" ticket-dispatch API of a basketball fan club (Maccabi Tel Aviv). The API lets an outside
system create matches ("events") and add the match's ticket PDFs, which the Gate server then splits into single-ticket pages,
checks for duplicate QR codes, compresses, and hands out to the registered guests. Write the integration code I ask for, in the
language I name, following this specification exactly. Do not invent endpoints or fields.

BASE URL: <BASE_URL>        (https only)
API KEY:  <API_KEY>         (read it from an environment variable / secret store, never hard-code or log it)

AUTHENTICATION
- Send the key on EVERY request:  Authorization: Bearer <API_KEY>     (the header  X-API-Key: <API_KEY>  also works).
- Every answer is JSON:  success {"ok": true, ...}   failure {"ok": false, "error": "<human readable reason>"}.
- Status codes: 200 ok / existing, 201 created, 400 malformed JSON or base64, 401 missing/wrong/revoked key, 404 unknown event,
  413 PDF too large (limit 200 MB), 422 invalid or missing data (the "error" text says what), 503 no API key exists yet,
  5xx server problem. Do NOT retry 4xx answers (fix the request). DO retry network errors and 5xx - safely, see "ref" below.

ENDPOINTS
1) GET /api/v1/ping
   -> {"ok": true, "key": "<name of the key>", "version": "..."}   Use it to check the address and the key.

2) POST /api/v1/events        create a match, or return the existing one            (JSON body or form fields)
   fields: opponent  (team name, Hebrew, e.g. "הפועל אילת")  or  name (a full custom event name) - one of them is required
           date      REQUIRED. "2026-12-30", "2026-12-30T20:30" or "30/12/2026 20:30"  (local Israel time; date only = 20:00)
           location  optional (default: the home arena)
           ref       optional match key of YOUR system (e.g. your own job/match id). The same ref always returns the same match.
   Without a ref, a match is "the same" when the opponent and the calendar day are the same.
   -> 201 when created, 200 when it already existed:
      {"ok": true, "created": bool, "event_id": 12, "name": "מכבי תל אביב נגד הפועל אילת", "date": "2026-12-30T20:30",
       "location": "...", "ref": "...", "guests": 0, "assigned_pages": 0, "spare_pages": 0, "ticket_pages": 0, "tickets_missing": 0}

3) POST /api/v1/tickets       add one ticket PDF to a match
   The PDF - exactly one of:
     file         multipart/form-data file field named "file"             (best for files up to ~40 MB)
     file_base64  JSON string (plus optional "filename")                     (Content-Type: application/json)
     url          a Google Drive link of the PDF; the SERVER downloads it, nothing passes through your system.
                  The file must be shared as "Anyone with the link"; use this for big files.
   Which match - first rule that applies (priority order):
     event_id                         an existing match (404 if unknown)
     opponent [+ date, location, name, event_ref]   find the match for that opponent and day, create it if new.
                                      If date is omitted it is read from the PDF's first page; 422 if neither has one.
     header                           text like  קיבלת כרטיסים למכבי ת"א - הפועל אילת - לא מסומן  (opponent from the text; date and venue
                                      from the PDF's first page). If nothing is sent, the uploaded file name is used as the header.
   Optional:
     ref        IDEMPOTENCY KEY for this file (e.g. the Drive file id). Sending the same ref for the same match again changes nothing
                and returns "duplicate": true  -> your job may retry or re-run freely.
     event_ref  key of YOUR match, used when this call has to create it (same meaning as "ref" on POST /events).
     priority   a guest category to serve first: חבר ארגון | מצטרף | פלוס | פתוח. Default order: חבר ארגון, מצטרף, פלוס, פתוח.
   -> 200:
      {"ok": true, "duplicate": false, "created_event": bool, "event_id": 12, "event": "<name>", "date": "...", "location": "...",
       "pages": 30,                      pages stored from this PDF
       "assigned": 24, "assigned_by_category": {"חבר ארגון": 20, "מצטרף": 4},   pages given to guests now
       "spare": 6,                       pages stored but not yet given to anyone (no guest waiting)
       "missing": 0,                     tickets guests still lack
       "duplicate_pages": [{"page": 3, "same_code_as": "page 1"}],   pages skipped because their QR code is already in the match
       "pages_without_readable_code": 0}
   A "duplicate": true answer means nothing was added (same ref, or exactly the same file was uploaded before).

4) GET /api/v1/events[?upcoming=1|0&limit=50]   matches, earliest first (default: upcoming only, max limit 200)
   GET /api/v1/events/{event_id}                 one match  -> same fields as the event object above
   Use them to verify: after an upload, "tickets_missing" should be 0 and "spare_pages" the extras.

RULES AND BEHAVIOUR YOU MUST RESPECT
- Only PDFs. One call = one PDF; a PDF may contain many pages (one ticket per page). Splitting is done by the server.
- Processing a big PDF takes time (reading QR codes + compression: roughly 0.3 s per page). Use a long HTTP timeout (15 minutes)
  and do not run several uploads for the same match in parallel - send them one after the other.
- Always send a stable `ref` (e.g. the Drive file id or your own record id). Mark a file "done" in your system only after a 200 answer.
- Event names are generated by the server ("מכבי תל אביב נגד <opponent>"); opponents are matched to the club's list even with spelling
  variants (קרית/קריית, ת"א/תל אביב), so send the opponent as written in your source.
- Never put the API key in a URL, a log line or client-side code.

EXAMPLES
curl -X POST "<BASE_URL>/api/v1/events" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"opponent":"הפועל אילת","date":"2026-12-30T20:30","ref":"match-2026-12-30"}'
curl -X POST "<BASE_URL>/api/v1/tickets" -H "Authorization: Bearer $KEY" \
     --form-string "opponent=הפועל אילת" --form-string "date=2026-12-30" --form-string "ref=drive-1AbC" -F "file=@tickets.pdf;type=application/pdf"
curl -X POST "<BASE_URL>/api/v1/tickets" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"url":"https://drive.google.com/file/d/<id>/view","event_id":12,"ref":"drive-<id>"}'

Python (requests):
  r = requests.post(f"{BASE}/api/v1/tickets", headers={"Authorization": f"Bearer {KEY}"},
                    data={"opponent": "הפועל אילת", "date": "2026-12-30", "ref": file_id},
                    files={"file": ("t.pdf", open("t.pdf", "rb"), "application/pdf")}, timeout=900)
  r.raise_for_status(); print(r.json())
Google Apps Script:
  UrlFetchApp.fetch(BASE + "/api/v1/tickets", {method: "post", headers: {Authorization: "Bearer " + KEY},
     payload: {opponent: "הפועל אילת", date: "2026-12-30", ref: fileId, file: DriveApp.getFileById(fileId).getBlob()},
     muteHttpExceptions: true})
Ready-made clients exist in the repository: scripts/gate_client.py (Python) and scripts/gate_client.gs (Apps Script).

WHAT I WANT FROM YOU
Write <describe the integration: language, where it runs, how it finds the PDFs and how it knows the opponent and date>.
Include: reading the key from the environment, retries on network/5xx errors with backoff, no retry on 4xx, a stable ref, clear logging of
the "error" text, and a short test using GET /api/v1/ping. If anything about my source system is unclear, ask me before writing code.
```
