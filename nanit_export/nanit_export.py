#!/usr/bin/env python3
"""Export your own Nanit account data to JSON and CSV for analysis.

Uses the unofficial Nanit cloud REST API (api.nanit.com), as mapped by the
open-source projects wealthystudent/ha-nanit (aionanit), indiefan/home_assistant_nanit
and gregory-m/nanit. Nanit can change this API at any time.

Standard library only (Python 3.9+). No third-party packages needed.

    python3 nanit_export.py login                     # once: email, password, 2FA code
    python3 nanit_export.py babies                    # list babies on the account
    python3 nanit_export.py export --days 30          # last 30 days -> ./nanit_data/
    python3 nanit_export.py export --since 2025-01-01 --until 2025-06-30 --format csv

What is exported, per baby:
    care_logs     /babies/{uid}/calendar   Care Logs (bottle, nursing, diaper, pumping,
                                           manual sleep) and camera sleep sessions
                                           (auto_sleep / semi_auto_sleep)
    sleep_events  /babies/{uid}/feed       Sleep timeline: FELL_ASLEEP, WOKE_UP,
                                           PUT_IN_BED, REMOVED, VISIT, ...
    messages      /babies/{uid}/messages   Recent motion / sound alerts (newest N only)
    daily_summary computed locally         One row per day: sleep hours, feeds, diapers...
"""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

DEFAULT_BASE_URL = "https://api.nanit.com"
DEFAULT_SESSION = Path.home() / ".nanit-export" / "session.json"
HEADERS = {
    "nanit-api-version": "1",
    "User-Agent": "Nanit/767 CFNetwork/1498.700.2 Darwin/23.6.0",
    "Accept": "application/json",
}
CALENDAR_CHUNK_DAYS = 7  # large ranges silently drop camera sleep sessions
CALENDAR_OVERLAP_S = 86400  # sessions crossing a window edge are returned by neither window
FEED_MAX_ROWS = 50  # /feed returns at most this many rows (the newest) per call
TIMEOUT = 30
RETRY_WAITS = (5, 20, 60)  # seconds to wait before each retry of a failed GET


class NanitError(Exception):
    pass


class AuthError(NanitError):
    pass


# --------------------------------------------------------------------------- HTTP


def _request(method: str, url: str, headers: dict[str, str], body: Any = None) -> tuple[int, Any]:
    data = None
    hdrs = dict(headers)
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    # GETs are safe to repeat: retry timeouts, network errors and 5xx a few times.
    attempts = len(RETRY_WAITS) + 1 if method == "GET" else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as err:  # non-2xx, including Nanit's 482 "MFA required"
            status, raw = err.code, err.read()
            if status >= 500 and attempt < attempts - 1:
                time.sleep(RETRY_WAITS[attempt])
                continue
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            if attempt < attempts - 1:
                time.sleep(RETRY_WAITS[attempt])
                continue
            reason = getattr(err, "reason", err)
            raise NanitError(f"Network error after {attempts} tries: {reason}") from None
        break
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw.decode(errors="replace")
    return status, parsed


class NanitClient:
    def __init__(self, session_path: Path, base_url: str = DEFAULT_BASE_URL, verbose: bool = False):
        self.session_path = session_path
        self.base_url = base_url.rstrip("/")
        self.verbose = verbose
        self.session: dict[str, Any] = {}
        if session_path.exists():
            self.session = json.loads(session_path.read_text())

    # ---- session storage
    def _save(self) -> None:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.session_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.session, indent=2))
        os.chmod(tmp, 0o600)  # the refresh token is full account access
        tmp.replace(self.session_path)

    # ---- auth
    def login(self, email: str, password: str, mfa_prompt) -> None:
        url = f"{self.base_url}/login"
        status, body = _request("POST", url, HEADERS, {"email": email, "password": password})
        if isinstance(body, dict) and body.get("mfa_token"):
            code = mfa_prompt()
            status, body = _request(
                "POST",
                url,
                HEADERS,
                {
                    "email": email,
                    "password": password,
                    "mfa_token": body["mfa_token"],
                    "mfa_code": code,
                },
            )
        if status == 401:
            raise AuthError("Login rejected: check email / password / code.")
        if not isinstance(body, dict) or "access_token" not in body:
            raise AuthError(f"Login failed (HTTP {status}): {_err_text(body)}")
        self.session = {
            "access_token": body["access_token"],
            "refresh_token": body["refresh_token"],
            "obtained_at": int(time.time()),
        }
        self._save()

    def refresh(self) -> None:
        if not self.session.get("refresh_token"):
            raise AuthError("Not logged in. Run: nanit_export.py login")
        status, body = _request(
            "POST",
            f"{self.base_url}/tokens/refresh",
            {**HEADERS, "Authorization": self.session.get("access_token", "")},
            {"refresh_token": self.session["refresh_token"]},
        )
        if status in (401, 404):
            raise AuthError("Session expired. Run: nanit_export.py login")
        if not isinstance(body, dict) or "access_token" not in body:
            raise NanitError(f"Token refresh failed (HTTP {status}): {_err_text(body)}")
        self.session.update(
            access_token=body["access_token"],
            refresh_token=body["refresh_token"],
            obtained_at=int(time.time()),
        )
        self._save()

    # ---- GET with auto-refresh and polite retry
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.session.get("access_token"):
            raise AuthError("Not logged in. Run: nanit_export.py login")
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        refreshed = False
        for attempt in range(5):
            if self.verbose:
                print(f"  GET {path} {params or ''}", file=sys.stderr)
            status, body = _request(
                "GET", url, {**HEADERS, "Authorization": self.session["access_token"]}
            )
            if status == 401 and not refreshed:
                self.refresh()
                refreshed = True
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2**attempt, 30))
                continue
            if status == 403:
                raise NanitError(f"{path}: HTTP 403 (likely needs a Nanit Insights subscription)")
            if not 200 <= status < 300:
                raise NanitError(f"{path}: HTTP {status}: {_err_text(body)}")
            return body
        raise NanitError(f"{path}: gave up after repeated HTTP {status}")

    # ---- endpoints
    def babies(self) -> list[dict]:
        return (self.get("/babies") or {}).get("babies", [])

    def calendar(self, baby_uid: str, start: int, end: int) -> list[dict]:
        """Care logs and camera sleep sessions that start within [start, end].

        Nanit only returns a session lying wholly inside the requested window, and
        large windows drop sessions too, so ask in small pieces that overlap by a day
        on each side, then de-duplicate and keep what starts in range.
        """
        rows: dict[str, dict] = {}
        lo = start
        step = CALENDAR_CHUNK_DAYS * 86400
        while lo <= end:
            hi = min(lo + step - 1, end)
            params = {"start": lo - CALENDAR_OVERLAP_S, "end": hi + CALENDAR_OVERLAP_S}
            body = self.get(f"/babies/{baby_uid}/calendar", params) or {}
            for row in body.get("calendar", []):
                rows[row.get("uid") or json.dumps(row, sort_keys=True)] = row
            lo = hi + 1
        merged = _merge_camera_sleep(list(rows.values()))
        kept = [r for r in merged if isinstance(r.get("time"), (int, float)) and start <= r["time"] <= end]
        return sorted(kept, key=lambda r: r["time"])

    def feed(self, baby_uid: str, start: int, end: int) -> list[dict]:
        """Page backwards through the sleep timeline: each call returns the newest 50."""
        rows: dict[str, dict] = {}
        hi = end
        while hi >= start:
            body = self.get(f"/babies/{baby_uid}/feed", {"start": start, "end": hi}) or {}
            batch = body.get("feed", [])
            new = 0
            for row in batch:
                key = row.get("uid") or json.dumps(row, sort_keys=True)
                if key not in rows:
                    rows[key] = row
                    new += 1
            if len(batch) < FEED_MAX_ROWS or new == 0:
                break
            if self.verbose is False:
                print(f"    sleep_events: {len(rows)} so far...", file=sys.stderr, flush=True)
            oldest = min(int(r.get("time") or hi) for r in batch)
            hi = oldest if oldest < hi else hi - 1  # inclusive bounds; dedupe handles overlap
        return sorted(rows.values(), key=lambda r: r.get("time") or 0)

    def messages(self, baby_uid: str, limit: int) -> list[dict]:
        return (self.get(f"/babies/{baby_uid}/messages", {"limit": limit}) or {}).get("messages", [])


def _merge_camera_sleep(rows: list[dict]) -> list[dict]:
    """Merge overlapping camera sleep sessions into one.

    Nanit builds auto_sleep sessions per request and splits any that cross the
    window's edge, so overlapping requests return the same sleep whole and in pieces.
    """
    def span(r: dict) -> tuple[float, float] | None:
        b = r.get("begin_ts") or r.get("time")
        e = r.get("end_ts")
        if not isinstance(b, (int, float)):
            return None
        if not isinstance(e, (int, float)):
            d = r.get("duration")
            e = b + d if isinstance(d, (int, float)) else None
        return (b, e) if e is not None and e >= b else None

    other, sleep = [], []
    for r in rows:
        sp = span(r) if r.get("type") == "auto_sleep" else None
        (sleep if sp else other).append((sp, r))
    out: list[dict] = [r for _, r in other]
    cur: dict | None = None
    for (b, e), r in sorted(sleep, key=lambda x: (x[0][0], -x[0][1])):
        if cur is not None and b <= cur["end_ts"]:
            if e > cur["end_ts"]:
                cur["end_ts"] = e
                cur["duration"] = cur["end_ts"] - cur["begin_ts"]
            continue
        cur = {**r, "begin_ts": b, "time": b, "end_ts": e, "duration": e - b}
        out.append(cur)
    return out


def _err_text(body: Any) -> str:
    if isinstance(body, dict):
        return str(body.get("error_description") or body.get("error") or body.get("message") or body)[:300]
    return str(body)[:300]


# --------------------------------------------------------------------------- data shaping

_SIGNED = re.compile(r"X-Amz-|Signature=|[?&]token=", re.I)


def scrub(obj: Any) -> Any:
    """Drop signed media URLs (time-limited links to your video clips / images)."""
    if isinstance(obj, dict):
        return {
            k: scrub(v)
            for k, v in obj.items()
            if not (isinstance(v, str) and (k.endswith("_url") or _SIGNED.search(v)))
        }
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    return obj


def flatten(row: dict, prefix: str = "") -> dict:
    out: dict[str, Any] = {}
    for k, v in row.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        elif isinstance(v, list):
            out[key] = json.dumps(v)
        else:
            out[key] = v
    return out


def add_times(rows: Iterable[dict], tz, fields=("time", "end_time", "end_ts")) -> list[dict]:
    """Add human-readable local timestamps next to Unix-second fields."""
    out = []
    for r in rows:
        r = dict(r)
        for f in fields:
            v = r.get(f)
            if isinstance(v, (int, float)) and 0 < v < 1e10:
                r[f"{f}_local"] = datetime.fromtimestamp(v, tz).isoformat(timespec="seconds")
        out.append(r)
    return out


def write_csv(path: Path, rows: list[dict]) -> None:
    flat = [flatten(r) for r in rows]
    cols: list[str] = []
    for r in flat:
        for k in r:
            if k not in cols:
                cols.append(k)
    # put the most useful columns first
    lead = [c for c in ("baby_name", "type", "key", "time_local", "end_time_local", "time") if c in cols]
    cols = lead + [c for c in cols if c not in lead]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(flat)


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")


def _num(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


CAMERA_SLEEP = {"auto_sleep", "semi_auto_sleep"}


def daily_summary(baby: dict, care_logs: list[dict], feed: list[dict], tz, start: date, end: date) -> list[dict]:
    """One row per local calendar day. Sessions are counted on the day they start."""
    days: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for r in care_logs:
        t = r.get("time")
        if not isinstance(t, (int, float)):
            continue
        d = days[datetime.fromtimestamp(t, tz).date().isoformat()]
        typ = r.get("type") or "unknown"
        if typ in CAMERA_SLEEP:
            d["camera_sleep_sessions"] += 1
            d["camera_sleep_hours"] += _num(r.get("net_duration") or r.get("duration")) / 3600
        elif typ == "sleep":
            d["logged_sleep_sessions"] += 1
            d["logged_sleep_hours"] += _num(r.get("net_duration") or r.get("duration")) / 3600
        elif typ == "bottle_feed":
            d["bottle_feeds"] += 1
            d["bottle_ml"] += _num(r.get("feed_amount"))
        elif typ == "nursing":
            d["nursing_sessions"] += 1
            d["nursing_minutes"] += (_num(r.get("left_duration")) + _num(r.get("right_duration"))) / 60
        elif typ == "pumping":
            d["pumping_sessions"] += 1
            d["pumped_ml"] += _num(r.get("left_amount")) + _num(r.get("right_amount"))
        elif typ == "diaper_change":
            d["diapers"] += 1
            ct = r.get("change_type")
            if ct:
                d[f"diapers_{ct}"] += 1
        else:
            d[f"log_{typ}"] += 1
    for r in feed:
        t = r.get("time")
        if not isinstance(t, (int, float)) or r.get("deleted_at") or r.get("is_hidden") or r.get("obsolete"):
            continue
        d = days[datetime.fromtimestamp(t, tz).date().isoformat()]
        key = (r.get("key") or "unknown").lower()
        d[f"events_{key}"] += 1

    cols: list[str] = []
    for v in days.values():
        for k in v:
            if k not in cols:
                cols.append(k)
    cols.sort()
    out = []
    day = start
    while day <= end:
        v = days.get(day.isoformat(), {})
        row: dict[str, Any] = {"baby_name": baby.get("name"), "date": day.isoformat()}
        for c in cols:
            x = v.get(c, 0)
            row[c] = round(x, 2) if c.endswith(("_hours", "_minutes", "_ml")) else int(x)
        out.append(row)
        day += timedelta(days=1)
    return out


# --------------------------------------------------------------------------- commands


def _tz(name: str | None):
    if not name:
        return datetime.now().astimezone().tzinfo
    if ZoneInfo is None:
        raise SystemExit("--tz needs Python 3.9+")
    return ZoneInfo(name)


def cmd_login(client: NanitClient, args) -> None:
    email = args.email or os.environ.get("NANIT_EMAIL") or input("Nanit email: ").strip()
    password = os.environ.get("NANIT_PASSWORD") or getpass.getpass("Nanit password: ")

    def prompt():
        return input("2FA code (check your email/SMS): ").strip()

    client.login(email, password, prompt)
    print(f"Logged in. Session saved to {client.session_path} (keep it private).")


def cmd_babies(client: NanitClient, args) -> None:
    for b in client.babies():
        cam = b.get("camera") or {}
        print(f"{b.get('uid')}\t{b.get('name')}\tcamera={cam.get('uid', '-')}")


def cmd_export(client: NanitClient, args) -> None:
    tz = _tz(args.tz)
    today = datetime.now(tz).date()
    end_d = date.fromisoformat(args.until) if args.until else today
    start_d = date.fromisoformat(args.since) if args.since else end_d - timedelta(days=args.days - 1)
    if start_d > end_d:
        raise SystemExit("--since is after --until")
    start = int(datetime.combine(start_d, datetime.min.time(), tz).timestamp())
    end = int(datetime.combine(end_d + timedelta(days=1), datetime.min.time(), tz).timestamp()) - 1

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fmts = {"json", "csv"} if args.format == "both" else {args.format}

    babies = client.babies()
    if args.baby:
        babies = [b for b in babies if args.baby in (b.get("uid"), b.get("name"))]
        if not babies:
            raise SystemExit(f"No baby matching {args.baby!r}. Try the 'babies' command.")
    if not babies:
        raise SystemExit("No babies on this account.")

    combined: dict[str, list[dict]] = defaultdict(list)
    print(f"Exporting {start_d} .. {end_d} ({tz}) for {len(babies)} baby(ies)", file=sys.stderr)
    for b in babies:
        uid, name = b["uid"], b.get("name") or b["uid"]
        tag = {"baby_uid": uid, "baby_name": name}
        print(f"- {name}", file=sys.stderr)

        def fetch(label, fn):
            try:
                rows = fn()
                print(f"    {label}: {len(rows)} rows", file=sys.stderr)
                return rows
            except NanitError as err:
                print(f"    {label}: skipped ({err})", file=sys.stderr)
                return []

        care = fetch("care_logs", lambda: client.calendar(uid, start, end))
        feed_start = start if args.feed_days == 0 else max(start, end + 1 - args.feed_days * 86400)
        feed = fetch("sleep_events", lambda: client.feed(uid, feed_start, end))
        msgs = [] if args.messages == 0 else fetch("messages", lambda: client.messages(uid, args.messages))

        combined["babies"].append(scrub(b))
        combined["care_logs"] += add_times([{**tag, **scrub(r)} for r in care], tz)
        combined["sleep_events"] += add_times([{**tag, **scrub(r)} for r in feed], tz)
        combined["messages"] += add_times([{**tag, **scrub(r)} for r in msgs], tz)
        combined["daily_summary"] += daily_summary(b, care, feed, tz, start_d, end_d)

    for name, rows in combined.items():
        if "json" in fmts:
            write_json(out / f"{name}.json", rows)
        if "csv" in fmts:
            write_csv(out / f"{name}.csv", rows)
    if "json" in fmts:
        write_json(
            out / "export_info.json",
            {
                "exported_at": datetime.now(tz).isoformat(timespec="seconds"),
                "since": start_d.isoformat(),
                "until": end_d.isoformat(),
                "timezone": str(tz),
                "counts": {k: len(v) for k, v in combined.items()},
            },
        )
    print(f"Wrote {', '.join(sorted(fmts))} files to {out.resolve()}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Export your Nanit data to JSON / CSV.")
    p.add_argument("--session", type=Path, default=Path(os.environ.get("NANIT_SESSION", DEFAULT_SESSION)),
                   help=f"session file (default {DEFAULT_SESSION})")
    p.add_argument("--base-url", default=os.environ.get("NANIT_BASE_URL", DEFAULT_BASE_URL), help=argparse.SUPPRESS)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("login", help="log in (handles 2FA) and save a refresh token")
    s.add_argument("--email")
    s.set_defaults(fn=cmd_login)

    s = sub.add_parser("babies", help="list babies on the account")
    s.set_defaults(fn=cmd_babies)

    s = sub.add_parser("export", help="export data")
    s.add_argument("--since", help="YYYY-MM-DD (default: --days ago)")
    s.add_argument("--until", help="YYYY-MM-DD (default: today)")
    s.add_argument("--days", type=int, default=30, help="days back when --since is omitted (default 30)")
    s.add_argument("--format", choices=["json", "csv", "both"], default="both")
    s.add_argument("--out", default="nanit_data", help="output folder (default ./nanit_data)")
    s.add_argument("--baby", help="only this baby (uid or name)")
    s.add_argument("--tz", help="IANA timezone for day boundaries, e.g. America/New_York (default: system)")
    s.add_argument("--feed-days", type=int, default=30,
                   help="days of the detailed sleep timeline to fetch; it is slow, ~2 days per minute "
                        "(default 30, 0 = the whole range)")
    s.add_argument("--messages", type=int, default=100, help="how many recent motion/sound alerts (0 = skip)")
    s.set_defaults(fn=cmd_export)

    args = p.parse_args(argv)
    client = NanitClient(args.session, args.base_url, args.verbose)
    try:
        args.fn(client, args)
    except AuthError as err:
        print(f"Auth error: {err}", file=sys.stderr)
        return 2
    except NanitError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
