"""The sharp edges of the feed's day, recorded before the 2026-12-06 move to 23/5.

The first baseline (session_boundary_baseline.py) asked "does each configured
session get filled edge to edge?". That question is close to tautological:
config/schedule.json tiles the day with no gaps, so while the collector is up
and the tape is moving, every interior boundary fills by construction. It
measures the collector being online, not the market being open.

This records the edges that are NOT tautological:

  1. ODD_LOT's window. The ODD_LOT trade type exists only in [04:00, 20:00)
     and is absent all night -- 1 row in 40 symbol-nights, a boundary-equality
     case. It is binary, independent of volume, and needs only one night with
     any data to read. It has already shown it tracks the market calendar:
     on the 2026-11-27 half day it switched off at 16:59 instead of 19:59.
     If the night session moves to 21:00-03:55, this marker should move with
     it, and nothing about collector downtime can forge that.

  2. The weekend's two ends. Friday's last print and Sunday's first, which
     are the only session edges with genuine silence on one side.

  3. The 04:00 open, in BOTH units. Ticks and shares answer differently --
     the burst is mostly ODD_LOT switching on, not a liquidity event.

  4. The same three for order_book.db, a second and independent push channel.
     Whether the quote feed's windows move with the tape feed's is its own
     question, and there is no way to record a "before" for it after 12-06.

Deliberately excluded: 2026-11-30, a session still in progress when this ran.

Usage:
    uv run scripts/session_edge_markers.py
    uv run scripts/session_edge_markers.py --start 2026-12-06 --end 2026-12-20
"""
from __future__ import annotations

import argparse
import csv
import pathlib
import sqlite3
from datetime import date, datetime, time, timedelta

ROOT = pathlib.Path(__file__).parent.parent
TICKS = ROOT / "db" / "ticks.db"
OB = ROOT / "db" / "order_book.db"


def con_for(path: pathlib.Path) -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    c.execute("PRAGMA query_only = 1")
    return c


def edge(c, table, code, lo, hi, where="", newest=False):
    """First (or last) ts in [lo, hi), or None. Range predicates only: the
    index is (code, ts) and a function on the column walks the whole table."""
    order = "DESC" if newest else "ASC"
    r = c.execute(
        f"SELECT ts FROM {table} WHERE code = ? AND ts >= ? AND ts < ? {where} "
        f"ORDER BY ts {order} LIMIT 1",
        (code, lo.isoformat(sep=" "), hi.isoformat(sep=" "))).fetchone()
    return r[0] if r else None


def count(c, table, code, lo, hi, where=""):
    r = c.execute(
        f"SELECT COUNT(*) FROM {table} WHERE code = ? AND ts >= ? AND ts < ? {where}",
        (code, lo.isoformat(sep=" "), hi.isoformat(sep=" "))).fetchone()
    return r[0] if r else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-11-01")
    ap.add_argument("--end", default="2026-11-29")
    ap.add_argument("--codes", default="US.QQQ,US.SOXL")
    ap.add_argument("--out", default="doc/session_edge_markers.csv")
    args = ap.parse_args()

    codes = [s.strip() for s in args.codes.split(",") if s.strip()]
    d0, d1 = date.fromisoformat(args.start), date.fromisoformat(args.end)
    ct, cob = con_for(TICKS), con_for(OB)
    rows: list[dict] = []

    print("=== 1. ODD_LOT window (the sharp marker) ===")
    print(f"{'code':<9}{'date':<12}{'dow':<5}{'first ODD_LOT':>16}"
          f"{'last ODD_LOT':>16}{'night ODD_LOT rows':>20}")
    for code in codes:
        d = d0
        while d <= d1:
            day = datetime.combine(d, time(0, 0))
            on = edge(ct, "ticks", code, day + timedelta(hours=4),
                      day + timedelta(hours=12), "AND ttype = 'ODD_LOT'")
            off = edge(ct, "ticks", code, day + timedelta(hours=12),
                       day + timedelta(hours=20), "AND ttype = 'ODD_LOT'",
                       newest=True)
            night = count(ct, "ticks", code, day + timedelta(hours=20),
                          day + timedelta(hours=28), "AND ttype = 'ODD_LOT'")
            if on or off:
                print(f"{code:<9}{d.isoformat():<12}{d.strftime('%a'):<5}"
                      f"{(on or '--')[11:]:>16}{(off or '--')[11:]:>16}"
                      f"{night:>20}")
                rows.append({"kind": "odd_lot", "code": code,
                             "date": d.isoformat(), "dow": d.strftime("%a"),
                             "a": on or "", "b": off or "", "n": night})
            d += timedelta(days=1)

    print("\n=== 2. weekend ends (the only edges with real silence) ===")
    print(f"{'code':<9}{'weekend':<12}{'last Fri print':>26}"
          f"{'first Sun print':>26}{'ticks between':>15}")
    for code in codes:
        d = d0
        while d <= d1:
            if d.weekday() == 4:                      # Friday
                fri = datetime.combine(d, time(0, 0))
                last = edge(ct, "ticks", code, fri + timedelta(hours=12),
                            fri + timedelta(hours=20), newest=True)
                sun_lo = fri + timedelta(days=2, hours=19)
                first = edge(ct, "ticks", code, sun_lo,
                             sun_lo + timedelta(hours=9))
                gap = count(ct, "ticks", code, fri + timedelta(hours=20),
                            fri + timedelta(days=2, hours=20))
                print(f"{code:<9}{d.isoformat():<12}{(last or '--'):>26}"
                      f"{(first or '--'):>26}{gap:>15,}")
                rows.append({"kind": "weekend", "code": code,
                             "date": d.isoformat(), "dow": "Fri",
                             "a": last or "", "b": first or "", "n": gap})
            d += timedelta(days=1)

    print("\n=== 3. the 04:00 open, in both units ===")
    print(f"{'code':<9}{'date':<12}{'03:55-04:00':>14}{'04:00-04:05':>14}"
          f"{'x ticks':>9}{'sh 03:55':>12}{'sh 04:00':>12}{'x shares':>10}")
    for code in codes:
        d = d0
        while d <= d1:
            day = datetime.combine(d, time(0, 0))
            a, b = day + timedelta(hours=3, minutes=55), day + timedelta(hours=4)
            cc = day + timedelta(hours=4, minutes=5)
            n0 = count(ct, "ticks", code, a, b)
            n1 = count(ct, "ticks", code, b, cc)
            if n0 or n1:
                v0 = ct.execute(
                    "SELECT SUM(volume) FROM ticks WHERE code=? AND ts>=? AND ts<?",
                    (code, a.isoformat(sep=" "), b.isoformat(sep=" "))).fetchone()[0] or 0
                v1 = ct.execute(
                    "SELECT SUM(volume) FROM ticks WHERE code=? AND ts>=? AND ts<?",
                    (code, b.isoformat(sep=" "), cc.isoformat(sep=" "))).fetchone()[0] or 0
                print(f"{code:<9}{d.isoformat():<12}{n0:>14,}{n1:>14,}"
                      f"{(n1 / n0 if n0 else 0):>9.1f}{v0:>12,}{v1:>12,}"
                      f"{(v1 / v0 if v0 else 0):>10.1f}")
                rows.append({"kind": "open0400", "code": code,
                             "date": d.isoformat(), "dow": d.strftime("%a"),
                             "a": f"{n0}/{v0}", "b": f"{n1}/{v1}", "n": n1})
            d += timedelta(days=1)

    print("\n=== 4. the SAME edges on order_book.db (second channel) ===")
    print(f"{'code':<9}{'date':<12}{'first snap':>16}{'last snap':>16}"
          f"{'20:00 gap s':>13}{'04:00 gap s':>13}")
    for code in codes:
        d = d0
        while d <= d1:
            day = datetime.combine(d, time(0, 0))
            first = edge(cob, "ob_snapshots", code, day, day + timedelta(hours=12))
            last = edge(cob, "ob_snapshots", code, day + timedelta(hours=12),
                        day + timedelta(days=1), newest=True)
            # Seconds of silence straddling each boundary.
            def gap(bound: datetime) -> str:
                lo = edge(cob, "ob_snapshots", code, bound - timedelta(minutes=30),
                          bound, newest=True)
                hi = edge(cob, "ob_snapshots", code, bound,
                          bound + timedelta(minutes=30))
                if not lo or not hi:
                    return "--"
                return f"{(datetime.fromisoformat(hi) - datetime.fromisoformat(lo)).total_seconds():.1f}"
            if first or last:
                g20 = gap(day + timedelta(hours=20))
                g04 = gap(day + timedelta(hours=4))
                print(f"{code:<9}{d.isoformat():<12}{(first or '--')[11:]:>16}"
                      f"{(last or '--')[11:]:>16}{g20:>13}{g04:>13}")
                rows.append({"kind": "orderbook", "code": code,
                             "date": d.isoformat(), "dow": d.strftime("%a"),
                             "a": first or "", "b": last or "",
                             "n": f"gap20={g20} gap04={g04}"})
            d += timedelta(days=1)

    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["kind", "code", "date", "dow",
                                          "a", "b", "n"])
        w.writeheader()
        w.writerows(rows)
    print(f"\nwrote {len(rows)} rows to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
