"""Where is the order-book collector's push thread when it is far behind?

One look, on purpose. It reads how far the newest stored book is behind the
exchange (one bounded, indexed, read-only query), and only if that lag is
over the threshold does it take a few `py-spy dump --native` snapshots of
the collector. Below the threshold it writes one line and exits, so on a
healthy day the collector is never paused.

    uv run scripts/bench/ob_stall_dump.py                 # the 10:15 look
    uv run scripts/bench/ob_stall_dump.py --force         # dump regardless

What a dump can and cannot tell:

* The leaf frame in ntdll/KERNELBASE is trustworthy -- NtWriteFile (writing
  pages), NtFlushBuffersFile (fsync at commit or checkpoint), NtLockFile /
  NtDelayExecution (waiting for another connection's lock), NtReadFile
  (faulting pages in). That is the question this script exists to answer.
* Names inside sqlite3.dll are NOT trustworthy: the DLL ships without
  symbols, so py-spy prints the nearest export. Read those lines as
  "inside sqlite3", nothing more.
* Three snapshots are three samples. They can show what the thread is doing
  when it is stuck; they cannot give a share of time.

Cost: each dump paused a stand-in process for under 0.2 s (measured
2026-12-02, three runs: 0.17 / 0.20 / 0.18 s wall for the whole py-spy
call). The lag query rides idx_obsnap_code_ts and is aborted after 3 s.
"""
import argparse
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psutil

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "db" / "order_book.db"
OUT_DIR = ROOT / "logs" / "ob_stall"
ET = ZoneInfo("America/New_York")
COLLECTOR_SCRIPT = "order_book_collector.py"
LAG_ROWS = 12
LAG_QUERY_S = 3.0
LAG_SQL = ("SELECT ts, svr_bid_ts, svr_ask_ts FROM ob_snapshots "
           "WHERE code = ? AND ts >= ? ORDER BY ts DESC LIMIT ?")
_PY_FRAME = re.compile(r"\(\S+\.py:\d+\)\s*$")


class Tee:
    """Print and keep a copy: the scheduled run has no console to read."""

    def __init__(self, path: Path):
        self._fh = path.open("w", encoding="utf-8")

    def __call__(self, text: str = "") -> None:
        print(text, flush=True)
        self._fh.write(text + "\n")
        self._fh.flush()


def newest_lag(code: str, day: str) -> tuple[float | None, str]:
    """Seconds the newest stored book is behind the exchange, and a note.

    lag = local write time (`ts`, naive ET) - max(svr_bid_ts, svr_ask_ts).
    The median over the newest few rows is reported: one row can carry a
    stale server stamp on the quiet side of the book. None means the lag
    could not be read; the note says why.
    """
    if not DB.exists():
        return None, f"{DB} does not exist"
    con = None
    try:
        con = sqlite3.connect(f"{DB.resolve().as_uri()}?mode=ro", uri=True,
                              timeout=2.0)
        deadline = time.monotonic() + LAG_QUERY_S
        con.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 20000)
        args = (code, f"{day} 00:00:00", LAG_ROWS)
        plan = con.execute("EXPLAIN QUERY PLAN " + LAG_SQL, args).fetchall()
        if not any("idx_obsnap_code_ts" in str(r) for r in plan):
            return None, f"index not used, refusing to scan: {plan}"
        rows = con.execute(LAG_SQL, args).fetchall()
    except sqlite3.Error as exc:
        return None, f"query failed: {exc}"
    finally:
        if con is not None:
            con.close()
    lags = []
    for ts_s, svr_bid, svr_ask in rows:
        stamps = [v for v in (svr_bid, svr_ask) if v]
        if not stamps:
            continue
        wrote = datetime.fromisoformat(ts_s).replace(tzinfo=ET).timestamp()
        lags.append(wrote - max(stamps))
    if not lags:
        return None, f"no row with a server stamp among {len(rows)} for {day}"
    lags.sort()
    return lags[len(lags) // 2], (
        f"newest row {rows[0][0]}; lag over {len(lags)} rows "
        f"min {lags[0]:.1f} median {lags[len(lags) // 2]:.1f} "
        f"max {lags[-1]:.1f} s")


_DISK_COUNTERS = [
    r"\PhysicalDisk(*)\Avg. Disk sec/Write",
    r"\PhysicalDisk(*)\Avg. Disk sec/Read",
    r"\PhysicalDisk(*)\Current Disk Queue Length",
    r"\PhysicalDisk(*)\Disk Writes/sec",
    r"\PhysicalDisk(*)\% Idle Time",
]
_DISK_STEP_S = 5


def disk_sampler(seconds: float) -> subprocess.Popen:
    """Start typeperf on the disk counters; read it with disk_report.

    Windows' own performance counters, because psutil's read_time and
    write_time only move in whole seconds here and read 0.0 for both disks
    over a 15 s sample (tried first, 2026-12-02). Reads counters only.
    """
    samples = max(2, round(seconds / _DISK_STEP_S))
    return subprocess.Popen(
        ["typeperf", *_DISK_COUNTERS, "-si", str(_DISK_STEP_S),
         "-sc", str(samples)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace")


def disk_report(proc: subprocess.Popen) -> list[str]:
    """Mean and worst sample per disk and counter.

    The direct ruler for "is the disk slow": the databases are on
    PhysicalDisk 0 (D: E: F:), a 7200 rpm disk that has been logging bad
    blocks (System log, disk event 7) since 2026-11-12. Quiet-evening
    reference for it, 2026-12-02 22:20: 1.1 ms per write, 9 ms per read,
    queue 0.25, 94% idle.
    """
    try:
        text, _ = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()
        return ["disk counters: typeperf did not finish"]
    rows = [ln for ln in text.splitlines() if ln.startswith('"')]
    if len(rows) < 2:
        return ["disk counters: no samples (" + text.strip()[:120] + ")"]
    split = lambda ln: [c.strip('"') for c in ln.split('","')]
    head = split(rows[0])[1:]
    cols = [[] for _ in head]
    for ln in rows[1:]:
        for k, cell in enumerate(split(ln)[1:len(head) + 1]):
            try:
                cols[k].append(float(cell))
            except ValueError:
                pass
    out = [f"disk counters, {len(rows) - 1} samples {_DISK_STEP_S} s apart "
           f"(seconds for 'sec/', mean / worst):"]
    for name, vals in sorted(zip(head, cols)):
        if not vals or "_Total" in name:
            continue
        label = name.split("PhysicalDisk")[-1]
        out.append(f"  PhysicalDisk{label:<46} {sum(vals) / len(vals):10.4f} "
                   f"/ {max(vals):10.4f}")
    return out


def collector_processes() -> list[psutil.Process]:
    """Real collector interpreters, newest first.

    The venv python.exe is a shim that starts the real interpreter as its
    child, so every collector shows up twice; py-spy must be pointed at the
    child. A process counts as real when none of its children is also a
    collector.
    """
    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "create_time"]):
        cmd = proc.info["cmdline"] or []
        if any(COLLECTOR_SCRIPT in part for part in cmd):
            found.append(proc)
    pids = {p.pid for p in found}
    leaves = []
    for proc in found:
        try:
            kids = {c.pid for c in proc.children()}
        except psutil.Error:
            continue
        if not kids & pids:
            leaves.append(proc)
    leaves.sort(key=lambda p: p.info["create_time"], reverse=True)
    return leaves


def summarise(dump: str) -> list[str]:
    """One block per thread: state, native leaf, first few Python frames."""
    out = []
    blocks = re.split(r"(?m)^(?=Thread )", dump)
    for block in blocks:
        lines = block.strip().splitlines()
        if not lines or not lines[0].startswith("Thread "):
            continue
        frames = [ln.strip() for ln in lines[1:] if ln.strip()]
        native = [f for f in frames if not _PY_FRAME.search(f)]
        python = [f for f in frames if _PY_FRAME.search(f)]
        out.append(lines[0])
        out.append(f"    native leaf : {' <- '.join(native[:3]) or '(none)'}")
        in_sqlite = sum("sqlite3.dll" in f for f in native)
        if in_sqlite:
            out.append(f"    inside sqlite3.dll ({in_sqlite} frames)")
        out.append(f"    python      : {' <- '.join(python[:4]) or '(none)'}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--code", default="US.QQQ")
    ap.add_argument("--threshold", type=float, default=300.0,
                    help="dump only when the lag exceeds this many seconds")
    ap.add_argument("--dumps", type=int, default=3)
    ap.add_argument("--gap", type=float, default=20.0,
                    help="seconds between dumps")
    ap.add_argument("--disk-secs", type=float, default=15.0,
                    help="length of the disk activity sample")
    ap.add_argument("--force", action="store_true",
                    help="dump even when the lag is under the threshold")
    args = ap.parse_args()

    now = datetime.now(ET)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = now.strftime("%Y-%m-%d_%H%M%S")
    say = Tee(OUT_DIR / f"{stem}_summary.txt")
    say(f"ob_stall_dump {now:%Y-%m-%d %H:%M:%S} ET  code={args.code} "
        f"threshold={args.threshold:.0f}s force={args.force}")

    lag, note = newest_lag(args.code, now.strftime("%Y-%m-%d"))
    say(f"lag: {'unknown' if lag is None else f'{lag:.1f} s'}  ({note})")
    # Taken on every run, dump or not: fifteen seconds of what the disks
    # are doing right now. It reads counters only and touches no database.
    for line in disk_report(disk_sampler(args.disk_secs)):
        say(line)
    if not args.force and (lag is None or lag <= args.threshold):
        say("under the threshold (or unreadable) -- no dump taken, "
            "collector not touched")
        return 0

    pyspy = shutil.which("py-spy")
    if pyspy is None:
        # A Task Scheduler run does not always inherit the user's PATH.
        fallback = Path.home() / ".local" / "bin" / "py-spy.exe"
        pyspy = str(fallback) if fallback.exists() else None
    if pyspy is None:
        say("py-spy not found on PATH -- no dump taken")
        return 2
    procs = collector_processes()
    if not procs:
        say("no order-book collector process found -- no dump taken")
        return 2
    target = procs[0]
    started = datetime.fromtimestamp(target.info["create_time"])
    say(f"target pid {target.pid} (started {started:%m-%d %H:%M:%S}); "
        f"{len(procs)} real collector process(es) found")
    for other in procs[1:]:
        say(f"  also running, NOT dumped: pid {other.pid}")

    during = disk_sampler(args.dumps * args.gap)
    for i in range(1, args.dumps + 1):
        t0 = time.monotonic()
        run = subprocess.run([pyspy, "dump", "--native", "--pid",
                              str(target.pid)],
                             capture_output=True, text=True, errors="replace")
        took = time.monotonic() - t0
        stamp = datetime.now(ET)
        raw = OUT_DIR / f"{stem}_dump{i}.txt"
        raw.write_text(run.stdout + ("\n--- stderr ---\n" + run.stderr
                                     if run.stderr.strip() else ""),
                       encoding="utf-8")
        say(f"\n== dump {i}/{args.dumps} at {stamp:%H:%M:%S} "
            f"(py-spy rc={run.returncode}, {took:.2f} s) -> {raw.name}")
        if run.returncode != 0:
            say("   " + (run.stderr.strip().splitlines() or ["no output"])[-1])
        for line in summarise(run.stdout):
            say(line)
        if i < args.dumps:
            time.sleep(args.gap)
    say("")
    for line in disk_report(during):
        say(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
