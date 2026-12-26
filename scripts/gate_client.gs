/**
 * Google Apps Script client for the Gate automation API.
 *
 * Setup (once):
 *   1. Script editor -> Project Settings -> Script properties: add  GATE_URL = https://gatetickets.duckdns.org
 *                                                                   GATE_KEY = gk_...   (API keys page of the site)
 *   2. Run gatePing() once and accept the permissions - it logs {ok:true,...} when the key and address are right.
 *   3. Put your own folder id in WATCH_FOLDER_ID and add a time-driven trigger for gateProcessFolder (e.g. every 15 minutes).
 *
 * Every PDF is sent with its Drive file id as `ref`, so it is added exactly once - even if a run is repeated or fails half way.
 */
var WATCH_FOLDER_ID = 'PUT-YOUR-FOLDER-ID-HERE';
var MAX_BLOB_BYTES = 40 * 1024 * 1024;   // UrlFetchApp sends at most 50 MB; bigger files are fetched by the server from Drive instead

function gateProps_() {
  var p = PropertiesService.getScriptProperties();
  var url = (p.getProperty('GATE_URL') || '').replace(/\/+$/, ''), key = p.getProperty('GATE_KEY');
  if (!url || !key) throw new Error('Set GATE_URL and GATE_KEY in the script properties.');
  return {url: url, key: key};
}

function gateCall_(method, path, payload) {
  var cfg = gateProps_();
  var opts = {method: method, headers: {Authorization: 'Bearer ' + cfg.key}, muteHttpExceptions: true};
  if (payload) opts.payload = payload;            // an object with a Blob = multipart; a JSON string needs contentType
  var res = UrlFetchApp.fetch(cfg.url + path, opts);
  var body;
  try { body = JSON.parse(res.getContentText()); } catch (e) { body = {ok: false, error: res.getContentText().slice(0, 300)}; }
  body.status = res.getResponseCode();
  if (body.status >= 400 || body.ok === false) throw new Error('Gate API ' + body.status + ': ' + body.error);
  return body;
}

function gatePing() { Logger.log(JSON.stringify(gateCall_('get', '/api/v1/ping'))); }

/** Create (or find) the match: opponent + date, e.g. gateCreateEvent('הפועל אילת', '2026-12-30T20:30'). */
function gateCreateEvent(opponent, dateIso, location, ref) {
  return gateCall_('post', '/api/v1/events', {opponent: opponent, date: dateIso, location: location || '', ref: ref || ''});
}

/**
 * Send one Drive PDF. `match` says which match it is: {event_id: 12} or {opponent: '...', date: '2026-12-30T20:30'}
 * or {header: 'קיבלת כרטיסים למכבי ת"א - הפועל אילת - לא מסומן'}; leave it empty to use the file name as the header.
 */
function gateAddDriveFile(fileId, match) {
  var file = DriveApp.getFileById(fileId), fields = {ref: fileId};
  Object.keys(match || {}).forEach(function (k) { fields[k] = String(match[k]); });
  if (!match || (!match.event_id && !match.opponent && !match.header)) fields.header = file.getName().replace(/\.pdf$/i, '');
  if (file.getSize() <= MAX_BLOB_BYTES) {
    fields.file = file.getBlob().setName(file.getName());                   // the PDF itself, as a multipart upload
  } else {
    file.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);   // too big to post: the server downloads it from Drive
    fields.url = file.getUrl();
  }
  return gateCall_('post', '/api/v1/tickets', fields);
}

/** Scheduled job: every PDF in the folder that was not sent yet. Name the files like the Gate subject, or edit matchFor_. */
function gateProcessFolder() {
  var done = PropertiesService.getScriptProperties();
  var files = DriveApp.getFolderById(WATCH_FOLDER_ID).getFilesByType(MimeType.PDF);
  while (files.hasNext()) {
    var f = files.next();
    if (done.getProperty('done.' + f.getId())) continue;
    try {
      var r = gateAddDriveFile(f.getId(), matchFor_(f));
      Logger.log(f.getName() + ' -> ' + (r.duplicate ? 'already there' : r.pages + ' pages, event ' + r.event_id + (r.created_event ? ' (new)' : '')));
      done.setProperty('done.' + f.getId(), new Date().toISOString());
    } catch (e) {
      Logger.log(f.getName() + ' FAILED: ' + e.message);                    // not marked done: the next run tries again
    }
  }
}

/** Decide the match of a file. The default reads the name: "קיבלת כרטיסים למכבי ת"א - הפועל אילת - לא מסומן". */
function matchFor_(file) {
  return {header: file.getName().replace(/\.pdf$/i, '')};
}
