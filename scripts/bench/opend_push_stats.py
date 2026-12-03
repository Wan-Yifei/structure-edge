"""OpenD's own per-minute count of what it pushed to each API connection.

Reads the GTWLog files (plain .log, and the zipped .logs rotations) and
parses every PrintC2APushStatistics block. Connection ids change across
restarts, so a connection is classified by what it is subscribed to:

    ob      SOXL + QQQ OrderBook           (order_book_collector)
    tick    SOXL + QQQ Ticker, no option   (tick_collector)
    optQ    QQQ option contracts           (option collector, QQQ)
    optS    SPY option contracts           (option collector, SPY)
    viewer  anything else (Basic / KL / a lone OrderBook)

Log time is HKT; printed here as ET (HKT - 13 h in December). Files are
only read, never written.
"""
import io
import re
import sys
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG = Path.home() / "AppData/Roaming/com.moomoo.OpenD/Log"
ET = timezone(timedelta(hours=-5))
HEAD = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\((\d+)\.\d+\) \| .*PrintC2APushStatistics")
STAMP = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\(\d+\.\d+\) \| ")
CONN = re.compile(r"ConnID = (\d+):")
CODE = re.compile(r"\[Code = ([A-Z0-9.]+): ([^\]]+)\]")
KIND = re.compile(r"([A-Za-z_0-9]+)\((\d+)\)")
OPT = re.compile(r"^([A-Z]+)\d{6}[CP]\d+$")


def streams():
    for path in sorted(LOG.glob("GTWLog_*")):
        if path.suffix == ".log":
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                yield path.name, fh
        elif path.suffix == ".logs":
            try:
                with zipfile.ZipFile(path) as zf:
                    for name in zf.namelist():
                        with zf.open(name) as raw:
                            yield f"{path.name}:{name}", io.TextIOWrapper(
                                raw, encoding="utf-8", errors="replace")
            except zipfile.BadZipFile:
                print(f"not a zip: {path.name}", file=sys.stderr)


def blocks(fh):
    """Yield (epoch, text of the block) for each statistics print."""
    epoch, buf = None, []
    for line in fh:
        m = HEAD.match(line)
        if m:
            if epoch is not None:
                yield epoch, "".join(buf)
            epoch, buf = int(m.group(1)), []
            continue
        if epoch is None:
            continue
        if STAMP.match(line):
            yield epoch, "".join(buf)
            epoch, buf = None, []
        else:
            buf.append(line)
    if epoch is not None:
        yield epoch, "".join(buf)


def classify(codes: dict) -> str:
    under = {OPT.match(c).group(1) for c in codes if OPT.match(c)}
    if "QQQ" in under:
        return "optQ"
    if "SPY" in under:
        return "optS"
    if under:
        return "optOther"
    kinds = {k for v in codes.values() for k in v}
    if kinds == {"OrderBook"} and len(codes) >= 2:
        return "ob"
    if kinds == {"Ticker"}:
        return "tick"
    return "viewer"


def parse(text: str) -> dict:
    """{role: {metric: count}} for one block."""
    out = defaultdict(lambda: defaultdict(int))
    parts = CONN.split(text)            # ['', id1, body1, id2, body2, ...]
    for i in range(1, len(parts) - 1, 2):
        codes = {}
        for code, kinds in CODE.findall(parts[i + 1]):
            codes[code] = {k: int(n) for k, n in KIND.findall(kinds)}
        if not codes:
            continue
        role = classify(codes)
        for code, kinds in codes.items():
            for k, n in kinds.items():
                key = k if role.startswith("opt") else f"{code}.{k}"
                out[role][key] += n
            if role.startswith("opt"):
                out[role]["contracts"] += 1
    return out


rows = {}
for name, fh in streams():
    for epoch, text in blocks(fh):
        rows[epoch] = parse(text)

day = sys.argv[1] if len(sys.argv) > 1 else "2026-12-02"
step = int(sys.argv[2]) if len(sys.argv) > 2 else 10
agg = defaultdict(lambda: defaultdict(float))
count = defaultdict(int)
for epoch in sorted(rows):
    t = datetime.fromtimestamp(epoch, ET)
    if t.strftime("%Y-%m-%d") != day or not (9 <= t.hour < 17):
        continue
    slot = t.replace(minute=t.minute - t.minute % step, second=0)
    count[slot] += 1
    r = rows[epoch]
    agg[slot]["ob.QQQ"] += r["ob"].get("QQQ.OrderBook", 0)
    agg[slot]["ob.SOXL"] += r["ob"].get("SOXL.OrderBook", 0)
    agg[slot]["tick.QQQ"] += r["tick"].get("QQQ.Ticker", 0)
    agg[slot]["tick.SOXL"] += r["tick"].get("SOXL.Ticker", 0)
    agg[slot]["optQ"] += r["optQ"].get("Ticker", 0)
    agg[slot]["optS"] += r["optS"].get("Ticker", 0)
    agg[slot]["view.ob"] += sum(v for k, v in r["viewer"].items()
                                if k.endswith(".OrderBook"))
    agg[slot]["view.other"] += sum(v for k, v in r["viewer"].items()
                                   if not k.endswith(".OrderBook"))

cols = ["ob.QQQ", "ob.SOXL", "tick.QQQ", "tick.SOXL", "optQ", "optS",
        "view.ob", "view.other"]
print(f"{day}: OpenD pushes PER MINUTE (mean over the {step}-min slot), ET")
print("slot   n  " + "".join(f"{c:>11}" for c in cols) + "      ALL")
for slot in sorted(agg):
    n = count[slot]
    vals = [agg[slot][c] / n for c in cols]
    print(f"{slot:%H:%M} {n:3d}  " + "".join(f"{v:11.0f}" for v in vals)
          + f"{sum(vals):9.0f}")
print(f"blocks parsed in all files: {len(rows)}")
