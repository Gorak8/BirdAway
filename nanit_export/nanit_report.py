#!/usr/bin/env python3
"""Build charts and clean app-ready files from a nanit_export.py export.

    python3 nanit_report.py                 # reads ./nanit_data, writes ./nanit_report/
    python3 nanit_report.py --data nanit_data --out nanit_report --timeline-days 42

Writes to the output folder:
    report.html          charts (open in any browser; works offline)
    <baby>_daily.csv     one row per day   (also .json)
    <baby>_entries.csv   one row per entry: sleep, feed, diaper, medication (also .json)
    <baby>_all_data.json daily rows and entries together in one file
    <baby>_log.csv       every event as date, time, end_time, activity, detail, amounts (for a spreadsheet)
    <baby>_log_recent.csv  the same, for the last RECENT_LOG_DAYS days only

Standard library only (Python 3.9+). Times are in this computer's local timezone.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

ML_PER_OZ = 29.5735
RECENT_LOG_DAYS = 3  # today, yesterday and the day before: enough to redo any late edits in the app
CAMERA_SLEEP = {"auto_sleep", "semi_auto_sleep"}


# --------------------------------------------------------------------------- loading


def _f(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts)


def day_start(d: date) -> float:
    return datetime.combine(d, dtime.min).timestamp()


def interval(r: dict) -> tuple[float, float] | None:
    start = _f(r.get("begin_ts")) or _f(r.get("time"))
    if start is None:
        return None
    end = _f(r.get("end_ts")) or _f(r.get("end_time"))
    if end is None:
        dur = _f(r.get("duration")) or _f(r.get("net_duration"))
        end = start + dur if dur else None
    if end is None or end <= start:
        return None
    return start, end


def split_by_day(start: float, end: float) -> dict[date, float]:
    """Seconds of [start, end) falling on each local calendar day."""
    out: dict[date, float] = {}
    d = local(start).date()
    while True:
        lo, hi = max(start, day_start(d)), min(end, day_start(d + timedelta(days=1)))
        if hi > lo:
            out[d] = out.get(d, 0) + hi - lo
        if day_start(d + timedelta(days=1)) >= end:
            return out
        d += timedelta(days=1)


def build_entries(care: list[dict]) -> list[dict]:
    rows = []
    for r in care:
        t = _f(r.get("time"))
        typ = r.get("type")
        if t is None or not typ:
            continue
        e: dict[str, Any] = {
            "start_local": local(t).isoformat(timespec="seconds"),
            "end_local": "",
            "start_unix": int(t),
            "end_unix": "",
            "category": "other",
            "type": typ,
            "source": "logged",
            "amount_ml": "",
            "amount_oz": "",
            "duration_min": "",
            "detail": "",
            "note": (r.get("comment") or "").replace("\n", " ").strip(),
        }
        if typ in CAMERA_SLEEP or typ == "sleep":
            e["category"] = "sleep"
            e["source"] = "camera" if typ in CAMERA_SLEEP else "logged"
            iv = interval(r)
            if iv:
                e["end_local"] = local(iv[1]).isoformat(timespec="seconds")
                e["end_unix"] = int(iv[1])
            dur = _f(r.get("net_duration")) or _f(r.get("duration")) or (iv[1] - iv[0] if iv else None)
            if dur:
                e["duration_min"] = round(dur / 60, 1)
        elif typ == "bottle_feed":
            e["category"] = "feed"
            ml = _f(r.get("feed_amount"))
            if ml is not None:
                e["amount_ml"] = round(ml, 1)
                e["amount_oz"] = round(ml / ML_PER_OZ, 2)
            e["detail"] = "bottle"
        elif typ == "nursing":
            e["category"] = "feed"
            left, right = _f(r.get("left_duration")) or 0, _f(r.get("right_duration")) or 0
            e["duration_min"] = round((left + right) / 60, 1)
            e["detail"] = f"nursing L{round(left / 60)}m R{round(right / 60)}m"
        elif typ == "pumping":
            e["category"] = "pumping"
            ml = (_f(r.get("left_amount")) or 0) + (_f(r.get("right_amount")) or 0)
            e["amount_ml"] = round(ml, 1)
            e["amount_oz"] = round(ml / ML_PER_OZ, 2)
        elif typ == "diaper_change":
            e["category"] = "diaper"
            e["detail"] = r.get("change_type") or ""
        elif typ == "medication":
            e["category"] = "medication"
            amt = r.get("amount")
            unit = r.get("unit") or ""
            e["detail"] = " ".join(str(x) for x in (r.get("medication_name"), amt if amt is not None else "", unit) if x)
        rows.append(e)
    rows.sort(key=lambda e: e["start_unix"])
    return rows


NIGHT_FROM = dtime(19, 0)  # the night before a date starts at 7pm the previous evening...
NIGHT_UNTIL = dtime(7, 0)  # ...and takes in camera sleep that starts before 7am on the date
WAKING_GAP_S = 10 * 60  # an awake gap of 10+ minutes between night sleep sessions counts as a waking
BEDTIME_MIN_S = 10 * 60  # bedtime = start of the first night session at least this long


def night_summary(d: date, sessions: list[tuple[float, float]]) -> dict[str, Any]:
    """The night that ends on the morning of d, from camera sleep sessions."""
    lo = datetime.combine(d - timedelta(days=1), NIGHT_FROM).timestamp()
    hi = datetime.combine(d, NIGHT_UNTIL).timestamp()
    night = sorted(s for s in sessions if lo <= s[0] < hi)
    if not night:
        return {"bedtime": "", "wake_time": "", "night_sleep_hours": 0, "night_wakings": 0}
    bed = next((s[0] for s in night if s[1] - s[0] >= BEDTIME_MIN_S), night[0][0])
    gaps = sum(1 for a, b in zip(night, night[1:]) if b[0] - a[1] >= WAKING_GAP_S)
    return {
        "bedtime": local(bed).strftime("%H:%M"),
        "wake_time": local(night[-1][1]).strftime("%H:%M"),
        "night_sleep_hours": round(sum(e - s for s, e in night) / 3600, 2),
        "night_wakings": gaps,
    }


def build_daily(care: list[dict], through: date) -> list[dict]:
    days: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    sessions: list[tuple[float, float]] = []
    for r in care:
        t = _f(r.get("time"))
        typ = r.get("type")
        if t is None:
            continue
        d = days[local(t).date()]
        if typ in CAMERA_SLEEP:
            iv = interval(r)
            if iv:
                sessions.append(iv)
                d["sleep_sessions"] += 1
                for day, secs in split_by_day(*iv).items():
                    days[day]["sleep_hours"] += secs / 3600
        elif typ == "sleep":
            d["logged_naps"] += 1
            d["logged_nap_hours"] += (_f(r.get("net_duration")) or _f(r.get("duration")) or 0) / 3600
        elif typ == "bottle_feed":
            d["bottle_feeds"] += 1
            d["bottle_ml"] += _f(r.get("feed_amount")) or 0
        elif typ == "nursing":
            d["nursing_sessions"] += 1
            d["nursing_min"] += ((_f(r.get("left_duration")) or 0) + (_f(r.get("right_duration")) or 0)) / 60
        elif typ == "pumping":
            d["pumped_ml"] += (_f(r.get("left_amount")) or 0) + (_f(r.get("right_amount")) or 0)
        elif typ == "diaper_change":
            d["diapers"] += 1
            ct = r.get("change_type")
            if ct in ("pee", "poo", "mixed", "dry"):
                d[f"diaper_{ct}"] += 1
        elif typ == "medication":
            d["medications"] += 1
    if not days:
        return []
    first, last = min(days), max(max(days), through)
    cols = ["bottle_feeds", "bottle_ml", "bottle_oz", "nursing_sessions", "nursing_min", "diapers",
            "diaper_pee", "diaper_poo", "diaper_mixed", "diaper_dry", "sleep_hours", "sleep_sessions",
            "logged_naps", "logged_nap_hours", "pumped_ml", "medications"]
    out = []
    d = first
    while d <= last:
        v = days.get(d, {})
        row: dict[str, Any] = {"date": d.isoformat(), "weekday": d.strftime("%a"), "partial_day": d >= through}
        for c in cols:
            x = v.get("bottle_ml", 0) / ML_PER_OZ if c == "bottle_oz" else v.get(c, 0)
            row[c] = round(x, 2) if c.endswith(("_ml", "_oz", "_hours", "_min")) else int(x)
            if c == "sleep_sessions":
                row.update(night_summary(d, sessions))
        out.append(row)
        d += timedelta(days=1)
    return out


LOG_ACTIVITY = {"bottle_feed": "Bottle", "nursing": "Nursing", "diaper_change": "Diaper",
                "medication": "Medication", "pumping": "Pumping", "sleep": "Sleep", "auto_sleep": "Sleep",
                "semi_auto_sleep": "Sleep"}


def build_log(entries: list[dict]) -> list[dict]:
    """One spreadsheet-friendly row per event: date, start/end clock times, what happened."""
    rows = []
    for e in entries:
        start = datetime.fromtimestamp(e["start_unix"])
        end = datetime.fromtimestamp(e["end_unix"]) if e["end_unix"] != "" else None
        if end is not None:
            minutes = round((end - start).total_seconds() / 60, 1)  # logged sleeps carry unreliable durations
        else:
            minutes = e["duration_min"]
        rows.append({
            "date": start.date().isoformat(),
            "time": start.strftime("%H:%M"),
            "end_time": end.strftime("%H:%M") if end else "",
            "activity": LOG_ACTIVITY.get(e["type"], e["type"]),
            "detail": "" if e["detail"] == "bottle" else e["detail"],
            "amount_oz": e["amount_oz"],
            "amount_ml": e["amount_ml"],
            "minutes": minutes,
            "source": e["source"],
            "note": e["note"],
        })
    return rows


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        if not rows:
            return
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------- charts (inline SVG)

W, PAD_L, PAD_R, PAD_T, PAD_B = 880, 44, 16, 14, 28
esc = html.escape


def nice_max(v: float) -> tuple[float, float]:
    """Return (axis max, tick step) with ~4 clean ticks."""
    if v <= 0:
        return 1, 0.25
    raw = v / 4
    mag = 10 ** len(str(int(raw))) / 10 if raw >= 1 else 0.1
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    n = int(v / step) + (0 if v % step == 0 else 1)
    return n * step, step


def fmt(x: float, dp: int = 1) -> str:
    return f"{x:,.{dp}f}".rstrip("0").rstrip(".") if dp else f"{x:,.0f}"


def rolling(vals: list[float], n: int = 7) -> list[float | None]:
    out: list[float | None] = []
    for i in range(len(vals)):
        out.append(sum(vals[i - n + 1 : i + 1]) / n if i >= n - 1 else None)
    return out


def x_axis_dates(days: list[str], x_of, y0: float) -> str:
    parts = []
    for i, d in enumerate(days):
        dd = date.fromisoformat(d)
        if dd.day == 1 or (i == 0 and dd.day < 25):
            parts.append(f'<text class="tick" x="{x_of(i):.1f}" y="{y0 + 18}" text-anchor="middle">{dd.strftime("%b %-d")}</text>')
        elif dd.weekday() == 0 and len(days) <= 120:
            parts.append(f'<line class="minor" x1="{x_of(i):.1f}" x2="{x_of(i):.1f}" y1="{y0}" y2="{y0 + 4}"/>')
    return "".join(parts)


def daily_trend(days: list[str], vals: list[float], unit: str, dp: int, label: str) -> str:
    """Daily values as small dots, 7-day average as the line. One measure, one axis."""
    H = 240
    y0 = H - PAD_B
    avg = rolling(vals)
    ymax, step = nice_max(max(vals + [v for v in avg if v is not None] + [0.001]))
    n = len(days)
    pw = W - PAD_L - PAD_R

    def x(i):
        return PAD_L + (i + 0.5) * pw / n

    def y(v):
        return y0 - v / ymax * (y0 - PAD_T)

    g = []
    t = 0.0
    while t <= ymax + 1e-9:
        g.append(f'<line class="grid" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
                 f'<text class="tick" x="{PAD_L - 6}" y="{y(t) + 4:.1f}" text-anchor="end">{fmt(t, 1)}</text>')
        t += step
    g.append(f'<line class="axis" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y0}" y2="{y0}"/>')
    g.append(x_axis_dates(days, x, y0))
    dots = "".join(f'<circle class="dot" cx="{x(i):.1f}" cy="{y(v):.1f}" r="3"/>' for i, v in enumerate(vals))
    pts = [(x(i), y(v)) for i, v in enumerate(avg) if v is not None]
    line = ""
    if len(pts) > 1:
        line = '<path class="line" d="M' + " L".join(f"{a:.1f},{b:.1f}" for a, b in pts) + '"/>'
        lx, ly = pts[-1]
        line += f'<circle class="end" cx="{lx:.1f}" cy="{ly:.1f}" r="4.5"/>'
        line += f'<text class="label" x="{lx - 8:.1f}" y="{ly - 14:.1f}" text-anchor="end">{fmt(avg[-1], dp)} {unit}</text>'
    hits = []
    for i, d in enumerate(days):
        a = f"{fmt(avg[i], dp)} {unit}" if avg[i] is not None else "–"
        tip = f"{date.fromisoformat(d).strftime('%a %b %-d')}|{label}: {fmt(vals[i], dp)} {unit}|7-day average: {a}"
        hits.append(f'<rect class="hit" x="{x(i) - pw / n / 2:.1f}" y="{PAD_T}" width="{pw / n:.2f}" height="{y0 - PAD_T}" '
                    f'data-tip="{esc(tip)}" data-x="{x(i):.1f}"/>')
    return (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(label)} per day">'
            f'{"".join(g)}<line class="cross" x1="0" x2="0" y1="{PAD_T}" y2="{y0}"/>{dots}{line}{"".join(hits)}</svg>')


def weekly_diapers(daily: list[dict]) -> tuple[str, list[list[str]]]:
    kinds = [("diaper_pee", "Pee", 1), ("diaper_poo", "Poo", 2), ("diaper_mixed", "Mixed", 3), ("diaper_dry", "Dry", 4)]
    weeks: dict[date, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    ndays: dict[date, int] = defaultdict(int)
    for r in daily:
        d = date.fromisoformat(r["date"])
        wk = d - timedelta(days=d.weekday())
        ndays[wk] += 1
        for k, _, _ in kinds:
            weeks[wk][k] += r[k]
    wks = sorted(weeks)
    H = 240
    y0 = H - PAD_B
    tot = [sum(weeks[w].values()) for w in wks]
    ymax, step = nice_max(max(tot + [1]))
    pw = W - PAD_L - PAD_R
    slot = pw / max(len(wks), 1)
    bw = min(24, slot * 0.6)

    def y(v):
        return y0 - v / ymax * (y0 - PAD_T)

    g = []
    t = 0.0
    while t <= ymax + 1e-9:
        g.append(f'<line class="grid" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
                 f'<text class="tick" x="{PAD_L - 6}" y="{y(t) + 4:.1f}" text-anchor="end">{fmt(t, 0)}</text>')
        t += step
    g.append(f'<line class="axis" x1="{PAD_L}" x2="{W - PAD_R}" y1="{y0}" y2="{y0}"/>')
    table = []
    for i, w in enumerate(wks):
        cx = PAD_L + (i + 0.5) * slot
        base = y0
        segs = [(k, name, s, weeks[w][k]) for k, name, s in kinds if weeks[w][k]]
        partial = " (partial week)" if ndays[w] < 7 else ""
        tip = f"Week of {w.strftime('%b %-d')}{partial}|" + "|".join(f"{name}: {weeks[w][k]}" for k, name, _ in kinds) + f"|Total: {tot[i]}"
        for j, (k, name, s, v) in enumerate(segs):
            top = y(sum(weeks[w][kk] for kk, *_ in kinds[: [kk for kk, *_ in kinds].index(k) + 1]))
            h = base - top - (2 if j < len(segs) - 1 else 0)
            if j == len(segs) - 1:  # rounded data-end on the top segment only
                r = min(4, h / 2)
                g.append(f'<path class="s{s}" d="M{cx - bw / 2:.1f},{base:.1f} V{top + r:.1f} Q{cx - bw / 2:.1f},{top:.1f} {cx - bw / 2 + r:.1f},{top:.1f} '
                         f'H{cx + bw / 2 - r:.1f} Q{cx + bw / 2:.1f},{top:.1f} {cx + bw / 2:.1f},{top + r:.1f} V{base:.1f} Z"/>')
            else:
                g.append(f'<rect class="s{s}" x="{cx - bw / 2:.1f}" y="{top + 2:.1f}" width="{bw:.1f}" height="{max(h, 0):.1f}"/>')
            base = top
        g.append(f'<text class="label" x="{cx:.1f}" y="{y(tot[i]) - 6:.1f}" text-anchor="middle">{tot[i]}</text>')
        if i % max(1, len(wks) // 8) == 0:
            g.append(f'<text class="tick" x="{cx:.1f}" y="{y0 + 18}" text-anchor="middle">{w.strftime("%b %-d")}</text>')
        g.append(f'<rect class="hit" x="{cx - slot / 2:.1f}" y="{PAD_T}" width="{slot:.1f}" height="{y0 - PAD_T}" data-tip="{esc(tip)}"/>')
        table.append([w.strftime("%b %-d") + partial] + [str(weeks[w][k]) for k, *_ in kinds] + [str(tot[i])])
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Diapers per week by type">{"".join(g)}</svg>', table


def sleep_timeline(care: list[dict], ndays: int, today: date) -> tuple[str, int]:
    """One row per day, midnight to midnight: camera-detected sleep as bars, bottles as dots."""
    first = today - timedelta(days=ndays - 1)
    rows = [first + timedelta(days=i) for i in range(ndays)]
    RH, GAP, TOP = 12, 4, 22
    H = TOP + len(rows) * (RH + GAP) + 6
    L = 70
    pw = W - L - PAD_R

    def x(secs):
        return L + secs / 86400 * pw

    g = []
    for hr in range(0, 25, 3):
        xx = x(hr * 3600)
        g.append(f'<line class="grid" x1="{xx:.1f}" x2="{xx:.1f}" y1="{TOP - 4}" y2="{H - 6}"/>')
        lab = "12am" if hr in (0, 24) else "12pm" if hr == 12 else f"{hr % 12}{'am' if hr < 12 else 'pm'}"
        g.append(f'<text class="tick" x="{xx:.1f}" y="{TOP - 9}" text-anchor="middle">{lab}</text>')
    idx = {d: i for i, d in enumerate(rows)}
    for i, d in enumerate(rows):
        yy = TOP + i * (RH + GAP)
        if i % 7 == 0 or i == len(rows) - 1:
            g.append(f'<text class="tick" x="{L - 8}" y="{yy + RH - 2}" text-anchor="end">{d.strftime("%b %-d")}</text>')
    bars, dots = [], []
    for r in care:
        if r.get("type") in CAMERA_SLEEP:
            iv = interval(r)
            if not iv:
                continue
            for d, secs in split_by_day(*iv).items():
                if d not in idx:
                    continue
                s = max(iv[0], day_start(d)) - day_start(d)
                yy = TOP + idx[d] * (RH + GAP)
                tip = (f"Sleep|{local(iv[0]).strftime('%a %b %-d %-I:%M %p')} → {local(iv[1]).strftime('%-I:%M %p')}"
                       f"|{fmt((iv[1] - iv[0]) / 3600, 1)} h")
                bars.append(f'<rect class="s1 hitmark" x="{x(s):.1f}" y="{yy}" width="{max(x(s + secs) - x(s) - 1, 1.5):.1f}" '
                            f'height="{RH}" rx="2" data-tip="{esc(tip)}"/>')
        elif r.get("type") == "bottle_feed":
            t = _f(r.get("time"))
            d = local(t).date() if t else None
            if d in idx:
                ml = _f(r.get("feed_amount")) or 0
                tip = f"Bottle|{local(t).strftime('%a %b %-d %-I:%M %p')}|{fmt(ml / ML_PER_OZ, 1)} oz ({fmt(ml, 0)} ml)"
                yy = TOP + idx[d] * (RH + GAP) + RH / 2
                dots.append(f'<circle class="feed hitmark" cx="{x(t - day_start(d)):.1f}" cy="{yy:.1f}" r="4" data-tip="{esc(tip)}"/>')
    svg = (f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Sleep and bottle timeline, last {ndays} days">'
           f'{"".join(g)}{"".join(bars)}{"".join(dots)}</svg>')
    return svg, H


def table_html(head: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{esc(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f'<details><summary>Show data table</summary><div class="tw"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div></details>'


def tile(label: str, now: float, prev: float | None, unit: str, dp: int) -> str:
    delta = ""
    if prev:
        ch = (now - prev) / prev * 100
        arrow = "▲" if ch > 0.5 else "▼" if ch < -0.5 else "■"
        delta = f'<div class="delta">{arrow} {fmt(abs(ch), 0)}% vs previous 7 days</div>'
    return f'<div class="tile"><div class="tl">{esc(label)}</div><div class="tv">{fmt(now, dp)}<span> {esc(unit)}</span></div>{delta}</div>'


CSS = """
.viz-root{color-scheme:light;--surface-1:#fff;--page:#f9f9f9;--text-primary:#191919;--text-secondary:#666;
--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--surface-1:#191919;
--page:#0b0b0b;--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);
--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05}}
*{box-sizing:border-box}body{margin:0}
.viz-root{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--page);color:var(--text-primary);
padding:24px;min-height:100vh;font-variant-numeric:tabular-nums}
.wrap{max-width:940px;margin:0 auto}h1{font-size:22px;margin:0 0 4px}.sub{color:var(--text-secondary);font-size:14px;margin:0 0 20px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:16px}
.tile,.card{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.tl{font-size:13px;color:var(--text-secondary)}.tv{font-size:28px;font-weight:600;margin-top:4px}.tv span{font-size:14px;font-weight:400;color:var(--text-secondary)}
.delta{font-size:12px;color:var(--text-secondary);margin-top:4px}
.card{margin-bottom:16px}.card h2{font-size:16px;margin:0 0 2px}.card p{font-size:13px;color:var(--text-secondary);margin:0 0 10px}
svg{width:100%;height:auto;display:block;overflow:visible}
.grid{stroke:var(--grid);stroke-width:1}.axis{stroke:var(--axis);stroke-width:1}.minor{stroke:var(--axis)}
.tick{fill:var(--text-secondary);font-size:11px}.label{fill:var(--text-primary);font-size:12px;font-weight:600}
.dot{fill:var(--s1);opacity:.35}.line{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.end{fill:var(--s1);stroke:var(--surface-1);stroke-width:2}
.s1{fill:var(--s1)}.s2{fill:var(--s2)}.s3{fill:var(--s3)}.s4{fill:var(--s4)}
.feed{fill:var(--s2);stroke:var(--surface-1);stroke-width:2}
.hit{fill:transparent}.cross{stroke:var(--axis);stroke-width:1;visibility:hidden}
.hitmark:hover{opacity:.8}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:12px;color:var(--text-secondary);margin:0 0 8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.legend i.ln{height:2px;width:14px;border-radius:1px;vertical-align:3px}.legend i.dt{border-radius:50%;opacity:.35}
details{margin-top:8px;font-size:13px}summary{cursor:pointer;color:var(--text-secondary)}
.tw{max-height:320px;overflow:auto;margin-top:8px}table{border-collapse:collapse;width:100%;font-size:12px}
th,td{text-align:right;padding:4px 8px;border-bottom:1px solid var(--grid)}th:first-child,td:first-child{text-align:left}
th{position:sticky;top:0;background:var(--surface-1);color:var(--text-secondary);font-weight:500}
#tip{position:fixed;pointer-events:none;background:var(--surface-1);color:var(--text-primary);border:1px solid var(--border);
border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 16px rgba(0,0,0,.15);display:none;z-index:9;line-height:1.5}
#tip b{display:block;margin-bottom:2px}.foot{font-size:12px;color:var(--text-secondary);margin-top:8px}
"""

JS = """
const tip=document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el=>{
  const svg=el.ownerSVGElement, cross=svg&&svg.querySelector('.cross');
  el.addEventListener('mousemove',e=>{
    const [h,...rest]=el.dataset.tip.split('|');
    tip.innerHTML='<b>'+h+'</b>'+rest.join('<br>');tip.style.display='block';
    const r=tip.getBoundingClientRect();let x=e.clientX+14,y=e.clientY+14;
    if(x+r.width>innerWidth-8)x=e.clientX-r.width-14;if(y+r.height>innerHeight-8)y=e.clientY-r.height-14;
    tip.style.left=x+'px';tip.style.top=y+'px';
    if(cross&&el.dataset.x){cross.setAttribute('x1',el.dataset.x);cross.setAttribute('x2',el.dataset.x);cross.style.visibility='visible'}
  });
  el.addEventListener('mouseleave',()=>{tip.style.display='none';if(cross)cross.style.visibility='hidden'});
});
"""


def report_html(name: str, daily: list[dict], care: list[dict], timeline_days: int) -> str:
    daily = [r for r in daily if not r["partial_day"]]  # an unfinished day would drag the averages down
    days = [r["date"] for r in daily]
    last7, prev7 = daily[-7:], daily[-14:-7]

    def avg(rows, k):
        return sum(r[k] for r in rows) / len(rows) if rows else 0

    tiles = "".join([
        tile("Bottle per day", avg(last7, "bottle_oz"), avg(prev7, "bottle_oz") or None, "oz", 1),
        tile("Bottles per day", avg(last7, "bottle_feeds"), avg(prev7, "bottle_feeds") or None, "", 1),
        tile("Sleep per day (camera)", avg(last7, "sleep_hours"), avg(prev7, "sleep_hours") or None, "h", 1),
        tile("Diapers per day", avg(last7, "diapers"), avg(prev7, "diapers") or None, "", 1),
    ])
    oz = [r["bottle_oz"] for r in daily]
    sl = [r["sleep_hours"] for r in daily]
    trend_tbl = table_html(["Date", "Bottle oz", "Bottles", "Sleep h", "Sleep sessions", "Diapers"],
                           [[r["date"], fmt(r["bottle_oz"], 1), str(r["bottle_feeds"]), fmt(r["sleep_hours"], 1),
                             str(r["sleep_sessions"]), str(r["diapers"])] for r in reversed(daily)])
    diap_svg, diap_rows = weekly_diapers(daily)
    tl_svg, _ = sleep_timeline(care, min(timeline_days, len(daily)), date.fromisoformat(days[-1]))
    legend_trend = '<div class="legend"><span><i class="dt" style="background:var(--s1)"></i>Each day</span><span><i class="ln" style="background:var(--s1)"></i>7-day average</span></div>'
    legend_diap = '<div class="legend">' + "".join(
        f'<span><i style="background:var(--s{s})"></i>{n}</span>' for n, s in (("Pee", 1), ("Poo", 2), ("Mixed", 3), ("Dry", 4))) + "</div>"
    legend_tl = '<div class="legend"><span><i style="background:var(--s1)"></i>Asleep (camera)</span><span><i class="dt" style="background:var(--s2);opacity:1"></i>Bottle</span></div>'
    span = f"{date.fromisoformat(days[0]).strftime('%b %-d, %Y')} – {date.fromisoformat(days[-1]).strftime('%b %-d, %Y')}"
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(name)} – Nanit report</title><style>{CSS}</style></head><body><div class="viz-root"><div class="wrap">
<h1>{esc(name)}'s Nanit report</h1><p class="sub">{span} (full days only) · last 7 days compared with the 7 before · made {datetime.now().strftime('%b %-d, %Y %-I:%M %p')}</p>
<div class="tiles">{tiles}</div>
<div class="card"><h2>Bottle intake</h2><p>Ounces per day</p>{legend_trend}{daily_trend(days, oz, "oz", 1, "Bottle")}</div>
<div class="card"><h2>Sleep</h2><p>Hours asleep per day, as detected by the camera (sessions crossing midnight are split between the days)</p>{legend_trend}{daily_trend(days, sl, "h", 1, "Sleep")}{trend_tbl}</div>
<div class="card"><h2>Sleep and bottles by time of day</h2><p>Last {min(timeline_days, len(days))} days, one row per day, midnight to midnight. Hover a bar or dot for times.</p>{legend_tl}{tl_svg}</div>
<div class="card"><h2>Diapers per week</h2><p>Weeks start Monday</p>{legend_diap}{diap_svg}{table_html(["Week of", "Pee", "Poo", "Mixed", "Dry", "Total"], diap_rows)}</div>
<p class="foot">From your Nanit Care Logs and camera sleep detection. Bottle amounts are converted at 29.57 ml per oz.</p>
</div><div id="tip"></div></div><script>{JS}</script></body></html>"""


def main() -> int:
    p = argparse.ArgumentParser(description="Charts and app-ready files from a nanit_export.py export.")
    p.add_argument("--data", default="nanit_data", help="export folder (default ./nanit_data)")
    p.add_argument("--out", default="nanit_report", help="output folder (default ./nanit_report)")
    p.add_argument("--timeline-days", type=int, default=42, help="days in the time-of-day chart (default 42)")
    args = p.parse_args()
    data, out = Path(args.data), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    care_all = json.loads((data / "care_logs.json").read_text())
    info = data / "export_info.json"
    meta = json.loads(info.read_text()) if info.exists() else {}
    exported = datetime.fromisoformat(meta["exported_at"]) if "exported_at" in meta else datetime.now()
    through = exported.date()  # the export day itself is unfinished: marked partial_day
    names = sorted({r.get("baby_name") or r.get("baby_uid") for r in care_all})
    for name in names:
        care = [r for r in care_all if (r.get("baby_name") or r.get("baby_uid")) == name]
        slug = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "baby"
        daily = build_daily(care, through)
        entries = build_entries(care)
        if not daily:
            print(f"{name}: no care-log data, skipped")
            continue
        write_csv(out / f"{slug}_daily.csv", daily)
        (out / f"{slug}_daily.json").write_text(json.dumps(daily, indent=2))
        write_csv(out / f"{slug}_entries.csv", entries)
        (out / f"{slug}_entries.json").write_text(json.dumps(entries, indent=2))
        log = build_log(entries)
        write_csv(out / f"{slug}_log.csv", log)
        recent_from = (through - timedelta(days=RECENT_LOG_DAYS - 1)).isoformat()
        write_csv(out / f"{slug}_log_recent.csv", [r for r in log if r["date"] >= recent_from])
        combined = {
            "baby": str(name),
            "exported_at": exported.isoformat(),
            "timezone": meta.get("timezone"),
            "first_day": daily[0]["date"],
            "last_day": daily[-1]["date"],
            "notes": "daily = one row per day (partial_day marks a day that was not over at export time); "
            "entries = every logged event. Overlapping camera sleep sessions are merged.",
            "daily": daily,
            "entries": entries,
        }
        (out / f"{slug}_all_data.json").write_text(json.dumps(combined, indent=2))
        report = out / ("report.html" if len(names) == 1 else f"{slug}_report.html")
        report.write_text(report_html(str(name), daily, care, args.timeline_days), encoding="utf-8")
        print(f"{name}: {len(daily)} days, {len(entries)} entries -> {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
