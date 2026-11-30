"""Where does the tick feed actually start and stop in each session?

Recorded as a BASELINE before the 2026-12-06 move to 23/5 trading, so the
same script run afterwards says whether the broker's delivery window moved
with the exchanges' or stayed where it was.

The exchanges' published change is: week opens Sunday 21:00 ET instead of
the current 20:00, a daily maintenance pause runs 20:00-21:00, and the
night session ends 03:55 (Nasdaq's 2026-11-20 trader alert) or 04:00
(most secondary reporting) -- Nasdaq says that cutoff may still change.
None of that is a statement about what moomoo pushes. config/schedule.json
currently tiles the day with overnight 20:00-04:00, premarket 04:00-09:30,
regular 09:30-16:00, afterhours 16:00-20:00, and nothing in the code tests
the day of week.

WHY ts RANGES AND NOT time(ts): the index is (code, ts). Wrapping the
column in a function throws the index away and walks a 16 GB table -- the
first attempt at this had to be killed. Every query below is a range on
the indexed column.

Usage:
    uv run scripts/session_boundary_baseline.py
    uv run scripts/session_boundary_baseline.py --start 2026-12-06 \
        --end 2026-12-13 --out doc/session_boundary_after_235.csv
"""
from __future__ import annotations

import argparse
import csv
import pathlib
import sqlite3
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta

DB = pathlib.Path(__file__).parent.parent / "db" / "ticks.db"

#: (name, start, end). An end <= start means the window wraps midnight and
#: starts on the PREVIOUS calendar day -- the same convention
#: analysis.scheduler.session_status uses.
SESSIONS = [
    ("overnight", time(20, 0), time(4, 0)),
    ("premarket", time(4, 0), time(9, 30)),
    ("regular", time(9, 30), time(16, 0)),
    ("afterhours", time(16, 0), time(20, 0)),
]


def window(d: date, start: time, end: time) -> tuple[str, str]:
    """ISO bounds for one session landing ON day *d*."""
    hi = datetime.combine(d, end)
    lo = datetime.combine(d if end > start else d - timedelta(days=1), start)
    return lo.isoformat(sep=" "), hi.isoformat(sep=" ")


def probe(con: sqlite3.Connection, code: str, lo: str, hi: str) -> dict:
    """First tick, last tick, count and volume in [lo, hi)."""
    first = con.execute(
        "SELECT ts FROM ticks WHERE code = ? AND ts >= ? AND ts < ? "
        "ORDER BY ts LIMIT 1", (code, lo, hi)).fetchone()
    if first is None:
        return {"n": 0, "vol": 0, "first": "", "last": ""}
    last = con.execute(
        "SELECT ts FROM ticks WHERE code = ? AND ts >= ? AND ts < ? "
        "ORDER BY ts DESC LIMIT 1", (code, lo, hi)).fetchone()
    n, vol = con.execute(
        "SELECT COUNT(*), SUM(volume) FROM ticks "
        "WHERE code = ? AND ts >= ? AND ts < ?", (code, lo, hi)).fetchone()
    return {"n": n, "vol": vol or 0, "first": first[0], "last": last[0]}


def offset_min(ts: str, boundary: datetime) -> float:
    """Minutes from *boundary* to *ts*; the number the baseline is about."""
    return (datetime.fromisoformat(ts) - boundary).total_seconds() / 60


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="", help="YYYY-MM-DD (default: all)")
    ap.add_argument("--end", default="", help="YYYY-MM-DD inclusive")
    ap.add_argument("--codes", default="US.QQQ,US.SOXL")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    if not DB.exists():
        print(f"no {DB}", file=sys.stderr)
        return 1
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.execute("PRAGMA query_only = 1")

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    rows: list[dict] = []

    for code in codes:
        lo_row = con.execute(
            "SELECT ts FROM ticks WHERE code = ? ORDER BY ts LIMIT 1",
            (code,)).fetchone()
        hi_row = con.execute(
            "SELECT ts FROM ticks WHERE code = ? ORDER BY ts DESC LIMIT 1",
            (code,)).fetchone()
        if lo_row is None:
            print(f"\n=== {code}: no ticks ===")
            continue
        d0 = date.fromisoformat(args.start) if args.start \
            else datetime.fromisoformat(lo_row[0]).date()
        d1 = date.fromisoformat(args.end) if args.end \
            else datetime.fromisoformat(hi_row[0]).date()

        print(f"\n=== {code}  {d0} .. {d1} ===")
        print(f"{'date':<12}{'dow':<5}{'session':<12}{'ticks':>9}{'shares':>12}"
              f"{'first':>10}{'+min':>8}{'last':>10}{'-min':>8}")
        d = d0
        while d <= d1:
            for name, s, e in SESSIONS:
                lo, hi = window(d, s, e)
                r = probe(con, code, lo, hi)
                rec = {"code": code, "date": d.isoformat(),
                       "dow": d.strftime("%a"), "session": name,
                       "win_start": lo, "win_end": hi, **r,
                       "first_off_min": "", "last_off_min": ""}
                if r["n"]:
                    fo = offset_min(r["first"], datetime.fromisoformat(lo))
                    lo_off = offset_min(r["last"], datetime.fromisoformat(hi))
                    rec["first_off_min"] = f"{fo:.2f}"
                    rec["last_off_min"] = f"{lo_off:.2f}"
                    print(f"{d.isoformat():<12}{d.strftime('%a'):<5}{name:<12}"
                          f"{r['n']:>9,}{r['vol']:>12,}"
                          f"{r['first'][11:19]:>10}{fo:>8.1f}"
                          f"{r['last'][11:19]:>10}{lo_off:>8.1f}")
                else:
                    print(f"{d.isoformat():<12}{d.strftime('%a'):<5}{name:<12}"
                          f"{'-':>9}")
                rows.append(rec)
            d += timedelta(days=1)

    # The hole the calendar gate is about: does anything print between the
    # Friday close and the Sunday open?
    print("\n=== weekend: Fri 20:00 -> Sun 20:00 ===")
    print(f"{'code':<10}{'weekend of':<14}{'ticks':>9}{'shares':>12}"
          f"{'first':>22}{'last':>22}")
    for code in codes:
        for rec in [r for r in rows if r["code"] == code
                    and r["dow"] == "Fri" and r["session"] == "afterhours"]:
            fri = date.fromisoformat(rec["date"])
            lo = datetime.combine(fri, time(20, 0)).isoformat(sep=" ")
            hi = datetime.combine(fri + timedelta(days=2),
                                  time(20, 0)).isoformat(sep=" ")
            r = probe(con, code, lo, hi)
            print(f"{code:<10}{fri.isoformat():<14}{r['n']:>9,}"
                  f"{r['vol']:>12,}{r['first'][:19]:>22}{r['last'][:19]:>22}")

    # Minute histogram across the two edges 12/6 is expected to move.
    print("\n=== minute-by-minute across the 20:00 open (all days pooled) ===")
    edge_report(con, codes, rows, time(20, 0), -5, 15, "overnight")
    print("\n=== minute-by-minute into the 04:00 close (all days pooled) ===")
    edge_report(con, codes, rows, time(4, 0), -15, 5, "premarket")

    if args.out:
        out = pathlib.Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        print(f"\nwrote {len(rows)} rows to {out}")
    return 0


def edge_report(con, codes, rows, edge: time, lo_m: int, hi_m: int,
                sess: str) -> None:
    """Pool ticks by minute offset from a session boundary, PAIRED by day.

    Only days with ticks on BOTH sides of the boundary are pooled, and the
    step across the boundary is reported per day rather than as one pooled
    ratio. Pooling every day that has data anywhere in the window compares
    two DIFFERENT sets of days: the before-side fills up with Fridays,
    whose after-side is necessarily empty, and the after-side with Sundays,
    whose before-side is necessarily empty. The first run of this script
    concluded "20:00 is not a boundary" from exactly that -- it was
    comparing Friday closes against Sunday opens, and it was wrong. The
    dropped-day weekday census below is what makes that visible.
    """
    n_before, n_after = -lo_m, hi_m
    for code in codes:
        days = sorted({r["date"] for r in rows
                       if r["code"] == code and r["session"] == sess})
        if not days:
            continue
        per_day: dict[str, dict[int, int]] = {}
        for ds in days:
            d = date.fromisoformat(ds)
            # The overnight window's 20:00 edge belongs to the PREVIOUS day.
            base = datetime.combine(
                d - timedelta(days=1) if sess == "overnight" else d, edge)
            counts: dict[int, int] = {}
            for m in range(lo_m, hi_m):
                lo = (base + timedelta(minutes=m)).isoformat(sep=" ")
                hi = (base + timedelta(minutes=m + 1)).isoformat(sep=" ")
                counts[m] = probe(con, code, lo, hi)["n"]
            per_day[ds] = counts

        def side(counts: dict[int, int], before: bool) -> int:
            return sum(v for m, v in counts.items() if (m < 0) == before)

        paired = [ds for ds in days
                  if side(per_day[ds], True) and side(per_day[ds], False)]
        dropped = [ds for ds in days if ds not in paired]
        print(f"  {code}  {len(paired)}/{len(days)} days have ticks on BOTH "
              f"sides -- pooling those only")
        if dropped:
            census = Counter(date.fromisoformat(ds).strftime("%a")
                             for ds in dropped)
            print(f"    dropped, one side empty: {dict(census)}")
        if not paired:
            continue
        for m in range(lo_m, hi_m):
            tot = sum(per_day[ds][m] for ds in paired)
            act = sum(1 for ds in paired if per_day[ds][m])
            print(f"    {edge.strftime('%H:%M')}{m:+03d} min  "
                  f"{tot:>7,} ticks  on {act:>2}/{len(paired)} days "
                  f"{'#' * min(40, act)}")
        # Per-minute rate on each side, one ratio per day, then the median.
        ratios = sorted((side(per_day[ds], False) / n_after)
                        / (side(per_day[ds], True) / n_before)
                        for ds in paired)
        up = sum(1 for r in ratios if r > 1)
        print(f"    per-day after/before rate ratio: median "
              f"{ratios[len(ratios) // 2]:.2f}  min {ratios[0]:.2f}  "
              f"max {ratios[-1]:.2f}  up on {up}/{len(ratios)} days")


if __name__ == "__main__":
    raise SystemExit(main())
