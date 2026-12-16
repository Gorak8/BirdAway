"""Nanit -> Google Sheet refresher, run on Google Cloud Run.

One web endpoint, GET /refresh?key=<REFRESH_KEY>[&by=schedule]:
  1. reads the saved Nanit login (session.json) from Secret Manager
  2. runs nanit_export.py (pull from Nanit) and nanit_report.py (daily totals + event log)
  3. saves the Nanit login back to Secret Manager if Nanit rotated its token
  4. rewrites the Daily and Log tabs of the Google Sheet and records the outcome on the Status tab

Cloud Scheduler calls it on a timer; people can open the same link to refresh on demand.
The link only starts a refresh: it never shows any of the data.
Standard library only; Google APIs are called over REST with the service account's token
from the Cloud Run metadata server.

Environment:
  SHEET_ID         the spreadsheet to write (required)
  REFRESH_KEY      the secret part of the refresh link (required; from Secret Manager)
  SESSION_SECRET   Secret Manager secret holding session.json (default nanit-session)
  NANIT_SINCE      first day to export, YYYY-MM-DD (default 120 days ago)
  NANIT_TZ         IANA time zone for day boundaries (default America/New_York); set TZ to the same
  DAILY_TAB, LOG_TAB, STATUS_TAB   tab names (default Daily, Log, Status)
"""

from __future__ import annotations

import base64
import csv
import hmac
import html
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
SHEET_ID = os.environ.get("SHEET_ID", "")
REFRESH_KEY = os.environ.get("REFRESH_KEY", "").strip()
SESSION_SECRET = os.environ.get("SESSION_SECRET", "nanit-session")
TZ_NAME = os.environ.get("NANIT_TZ", "America/New_York")
DAILY_TAB = os.environ.get("DAILY_TAB", "Daily")
LOG_TAB = os.environ.get("LOG_TAB", "Log")
STATUS_TAB = os.environ.get("STATUS_TAB", "Status")
KEEP_SESSION_VERSIONS = 2  # older copies of the Nanit login are destroyed
REUSE_RESULT_S = 60  # a second tap within a minute gets the result of the run that just finished

METADATA = "http://metadata.google.internal/computeMetadata/v1"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class LoginExpired(Exception):
    pass


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- Google REST


def _http(method: str, url: str, headers: dict[str, str] | None = None, body: Any = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:500]
        raise RuntimeError(f"{method} {url.split('?')[0]} -> HTTP {err.code}: {detail}") from None
    return json.loads(raw) if raw else None


_tokens: dict[str, tuple[str, float]] = {}


def token(scope: str) -> str:
    tok, exp = _tokens.get(scope, ("", 0.0))
    if time.time() < exp - 60:
        return tok
    url = f"{METADATA}/instance/service-accounts/default/token?scopes={urllib.parse.quote(scope)}"
    body = _http("GET", url, {"Metadata-Flavor": "Google"})
    _tokens[scope] = (body["access_token"], time.time() + int(body.get("expires_in", 300)))
    return body["access_token"]


_project = ""


def project_id() -> str:
    global _project
    if not _project:
        req = urllib.request.Request(f"{METADATA}/project/project-id", headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            _project = resp.read().decode().strip()
    return _project


def google(method: str, url: str, scope: str, body: Any = None) -> Any:
    return _http(method, url, {"Authorization": f"Bearer {token(scope)}"}, body)


# ---- Secret Manager


def _secret_url() -> str:
    return f"https://secretmanager.googleapis.com/v1/projects/{project_id()}/secrets/{SESSION_SECRET}"


def read_session() -> bytes:
    body = google("GET", f"{_secret_url()}/versions/latest:access", CLOUD_SCOPE)
    return base64.b64decode(body["payload"]["data"])


def save_session(data: bytes) -> None:
    google("POST", f"{_secret_url()}:addVersion", CLOUD_SCOPE,
           {"payload": {"data": base64.b64encode(data).decode()}})
    listed = google("GET", f"{_secret_url()}/versions?filter=state:ENABLED", CLOUD_SCOPE) or {}
    versions = sorted(listed.get("versions", []), key=lambda v: int(v["name"].rsplit("/", 1)[1]), reverse=True)
    for v in versions[KEEP_SESSION_VERSIONS:]:  # an old login copy is still a working key: destroy it
        try:
            google("POST", f"https://secretmanager.googleapis.com/v1/{v['name']}:destroy", CLOUD_SCOPE, {})
        except RuntimeError as err:
            log(f"could not destroy {v['name']}: {err}")


# ---- Sheets


def _sheets(method: str, path: str, body: Any = None) -> Any:
    return google(method, f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_ID}{path}", SHEETS_SCOPE, body)


def _a1(tab: str, cell: str) -> str:
    return "'" + tab.replace("'", "''") + "'!" + cell


def _safe(v: str) -> str:
    # cells are entered like typed text (so dates and times stay dates and times);
    # never let a note from the app become a formula
    return "'" + v if v[:1] in ("=", "+", "@") else v


def _grid() -> dict[str, dict]:
    body = _sheets("GET", "?fields=sheets.properties")
    return {s["properties"]["title"]: s["properties"] for s in body.get("sheets", [])}


def write_tabs(tables: dict[str, list[list[str]]]) -> None:
    """Replace each tab's contents with its rows (header first); creates a missing tab."""
    grid = _grid()
    requests: list[dict] = []
    for tab, rows in tables.items():
        need_rows = len(rows) + 1
        need_cols = max((len(r) for r in rows), default=1)
        props = grid.get(tab)
        if props is None:
            requests.append({"addSheet": {"properties": {
                "title": tab, "gridProperties": {"rowCount": need_rows + 200, "columnCount": max(need_cols, 10),
                                                 "frozenRowCount": 1}}}})
            continue
        g = props.get("gridProperties", {})
        if g.get("rowCount", 0) < need_rows:
            requests.append({"appendDimension": {"sheetId": props["sheetId"], "dimension": "ROWS",
                                                 "length": need_rows - g.get("rowCount", 0) + 200}})
        if g.get("columnCount", 0) < need_cols:
            requests.append({"appendDimension": {"sheetId": props["sheetId"], "dimension": "COLUMNS",
                                                 "length": need_cols - g.get("columnCount", 0)}})
    if requests:
        _sheets("POST", ":batchUpdate", {"requests": requests})
    _sheets("POST", "/values:batchUpdate", {
        "valueInputOption": "USER_ENTERED",
        "data": [{"range": _a1(tab, "A1"), "values": [[_safe(c) for c in r] for r in rows]}
                 for tab, rows in tables.items()],
    })
    # clear what is left below the new rows and right of the new columns
    clears = []
    for tab, rows in tables.items():
        width = max((len(r) for r in rows), default=1)
        clears.append(_a1(tab, f"A{len(rows) + 1}:ZZ"))
        clears.append(_a1(tab, f"{_col(width + 1)}1:ZZ"))
    _sheets("POST", "/values:batchClear", {"ranges": clears})


def _col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def write_status(rows: list[list[str]]) -> None:
    try:
        write_tabs({STATUS_TAB: [["item", "value"]] + rows})
    except Exception as err:  # the status line must never hide the real error
        log(f"could not write status: {err}")


# --------------------------------------------------------------------------- the refresh


def _read_csv(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return [row for row in csv.reader(f)]


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "TZ": TZ_NAME, "PYTHONUNBUFFERED": "1"}
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=840)


def refresh(by: str) -> dict[str, Any]:
    started = datetime.now()
    since = os.environ.get("NANIT_SINCE") or (date.today() - timedelta(days=120)).isoformat()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        session = work / "session.json"
        original = read_session()
        session.write_bytes(original)
        os.chmod(session, 0o600)
        try:
            exp = _run([str(APP_DIR / "nanit_export.py"), "--session", str(session), "export",
                        "--since", since, "--until", date.today().isoformat(), "--tz", TZ_NAME,
                        "--out", str(work / "data"), "--feed-days", "1", "--messages", "0"], work)
        finally:
            # Nanit may have rotated the login while exporting: keep the new one even if the export failed
            if session.exists() and session.read_bytes() != original:
                save_session(session.read_bytes())
                log("saved the rotated Nanit login")
        log(exp.stderr[-2000:])
        if exp.returncode == 2 or (exp.returncode != 0 and "login" in exp.stderr.lower()):
            raise LoginExpired(exp.stderr.strip().splitlines()[-1] if exp.stderr.strip() else "login expired")
        if exp.returncode != 0:
            raise RuntimeError("Nanit export failed: " + (exp.stderr.strip().splitlines() or ["?"])[-1])
        rep = _run([str(APP_DIR / "nanit_report.py"), "--data", str(work / "data"), "--out", str(work / "report")],
                   work)
        log(rep.stdout[-1000:] + rep.stderr[-1000:])
        if rep.returncode != 0:
            raise RuntimeError("Report step failed: " + (rep.stderr.strip().splitlines() or ["?"])[-1])
        dailies = sorted((work / "report").glob("*_daily.csv"))
        if not dailies:
            raise RuntimeError("Nanit returned no care-log data")
        slug = dailies[0].name[: -len("_daily.csv")]
        daily = _read_csv(dailies[0])
        log_rows = _read_csv(work / "report" / f"{slug}_log.csv")
    write_tabs({DAILY_TAB: daily, LOG_TAB: log_rows})
    last = dict(zip(daily[0], daily[-1])) if len(daily) > 1 else {}
    result = {
        "ok": True,
        "finished": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "seconds": round((datetime.now() - started).total_seconds()),
        "through": last.get("date", ""),
        "last_event": " ".join(log_rows[-1][:2]) if len(log_rows) > 1 else "",
        "days": len(daily) - 1,
        "log_rows": len(log_rows) - 1,
        "by": by,
        "summary": {k: last.get(k, "") for k in ("bedtime", "wake_time", "night_sleep_hours", "night_wakings")},
    }
    write_status([
        ["last refresh", result["finished"]],
        ["result", "OK"],
        ["started by", by],
        ["data through", result["through"]],
        ["latest event in Log", result["last_event"]],
        ["days in Daily", str(result["days"])],
        ["rows in Log", str(result["log_rows"])],
        ["took (seconds)", str(result["seconds"])],
    ])
    return result


_lock = threading.Lock()
_last: dict[str, Any] = {}


def refresh_once(by: str) -> dict[str, Any]:
    asked = time.time()
    with _lock:  # one refresh at a time; Cloud Run runs at most one instance
        if _last.get("ok") and _last.get("at", 0) >= asked - REUSE_RESULT_S:
            return _last
        try:
            result = refresh(by)
        except LoginExpired as err:
            result = {"ok": False, "login": True, "error": str(err)}
        except Exception as err:
            traceback.print_exc()
            result = {"ok": False, "error": str(err)[:500]}
        if not result["ok"]:
            msg = ("Nanit login expired: run nanit_cloud/relogin.sh in Cloud Shell"
                   if result.get("login") else result["error"])
            write_status([
                ["last refresh", datetime.now().strftime("%Y-%m-%d %H:%M")],
                ["result", "FAILED: " + msg],
                ["started by", by],
                ["note", "Daily and Log still hold the last good refresh"],
            ])
        result["at"] = time.time()
        _last.clear()
        _last.update(result)
        return result


# --------------------------------------------------------------------------- web


PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Nanit refresh</title>
<style>body{{font:17px system-ui,sans-serif;max-width:32em;margin:2em auto;padding:0 1em;line-height:1.5}}
h1{{font-size:1.4em}} .ok{{color:#0a7a3e}} .bad{{color:#b3261e}} a{{color:#1a5fb4}}</style>
<h1 class={cls}>{title}</h1>{body}
<p><a href="https://docs.google.com/spreadsheets/d/{sheet}/edit">Open the sheet</a></p>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        key = (q.get("key") or [""])[0]
        if url.path != "/refresh" or not REFRESH_KEY or not hmac.compare_digest(key, REFRESH_KEY):
            self._send(404, "text/plain", "Not found")
            return
        by = "schedule" if (q.get("by") or [""])[0] == "schedule" else "link"
        res = refresh_once(by)
        if by == "schedule":
            self._send(200 if res["ok"] else 500, "application/json", json.dumps(res, default=str))
            return
        if res["ok"]:
            s = res["summary"]
            body = (f"<p>The sheet now has data through <b>{html.escape(res['through'])}</b> "
                    f"(latest event {html.escape(res['last_event'])}).</p>"
                    f"<p>Last night: bed {html.escape(s['bedtime'] or '–')}, up {html.escape(s['wake_time'] or '–')}, "
                    f"{html.escape(str(s['night_sleep_hours'] or '–'))} h, "
                    f"{html.escape(str(s['night_wakings'] or '–'))} wakings.</p>")
            page = PAGE.format(cls="ok", title="Updated", body=body, sheet=SHEET_ID)
        elif res.get("login"):
            page = PAGE.format(cls="bad", title="Nanit login expired", sheet=SHEET_ID,
                               body="<p>The sheet was not updated. Someone needs to log in to Nanit again "
                                    "(run <code>nanit_cloud/relogin.sh</code> in Cloud Shell).</p>")
        else:
            page = PAGE.format(cls="bad", title="Refresh failed", sheet=SHEET_ID,
                               body=f"<p>{html.escape(res['error'])}</p><p>Try again in a few minutes.</p>")
        self._send(200, "text/html; charset=utf-8", page)

    def _send(self, code: int, ctype: str, text: str) -> None:
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args: Any) -> None:  # keep the key out of the logs
        log(f"{self.command} {urllib.parse.urlparse(self.path).path} -> {args[1] if len(args) > 1 else ''}")


def main() -> None:
    if not SHEET_ID or not REFRESH_KEY:
        raise SystemExit("SHEET_ID and REFRESH_KEY must be set")
    port = int(os.environ.get("PORT", "8080"))
    log(f"listening on {port}")
    ThreadingHTTPServer(("", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
