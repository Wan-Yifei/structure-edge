"""SQLite-backed order book snapshot storage (WAL mode — concurrent reader + writer safe).

Schema:
    ob_snapshots(code TEXT, ts TEXT, bids TEXT, asks TEXT,
                 svr_bid_ts REAL, svr_ask_ts REAL)

One row per snapshot. bids/asks are JSON arrays of [price, volume] pairs,
ordered as the feed delivered them. ts is ISO-8601: '2026-05-30 09:30:00.123456'.

Two clocks are stored, and they are not interchangeable. `ts` is this
machine's wall clock when the push was handled; svr_bid_ts / svr_ask_ts are
the quote server's, as unix epoch seconds, per side because a push can
refresh one side only. Writes record both; reads hand back one, the aligned
time -- see SERVER_LEAD_SECS and _aligned_ts for which and why. Range
arguments and the values returned by latest_ts() / earliest_ts() stay in the
stored frame, because that is what the index is built on.

This replaced a row-per-price-level table, which cost 120 rows per snapshot
for a 60+60 book and repeated the 26-byte ts and the code on every one of
them. Measured on SOXL 2026-09-21: the feed pushes 6.7 distinct books a
second during regular hours, so that schema wanted 803 rows/s -- about
1.9 GB per code per session. That is what forced the collector's 2s write
throttle, which was discarding 93% of the book updates it received. One row
per snapshot makes the same feed 6.7 rows/s.

The old order_book_snapshots table is not read or written any more. It is
left in place rather than dropped automatically; see drop_legacy_table().
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import pathlib
import threading
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

_DEFAULT_DB = pathlib.Path(__file__).parent.parent / "db" / "order_book.db"

_ET = ZoneInfo("America/New_York")

_SETUP_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS ob_snapshots (
    code TEXT NOT NULL,
    ts   TEXT NOT NULL,
    bids TEXT NOT NULL,
    asks TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obsnap_code_ts ON ob_snapshots (code, ts);
"""
# Deliberately NOT keyed on (code, ts). Two consecutive pushes can carry
# genuinely different books and still land on the same timestamp: the feed
# bursts several books per ~300ms cadence tick (12-19ms apart, measured) and
# datetime.now() on Windows only advances in ~15.6ms steps. A (code, ts)
# primary key made the second one REPLACE the first -- caught in testing as
# 30 pushes becoming 9 stored snapshots, which in production would have been
# silent loss of exactly the fast-moving books worth keeping.
#
# Rows are therefore identified by their implicit rowid, which also gives
# insertion order for free: readers below break ts ties with it rather than
# relying on MAX(ts) to name a single row.


# Snapshots retained per code by prune(). The feed delivers 6.7 distinct
# books a second at the regular-hours peak (measured, SOXL 2026-09-21), so
# this is roughly 50 minutes of history -- comfortably more than the heatmap's
# 240-column window asks for, at about 36 MB per code. The old row-based
# budget of 1000 came out to 8 snapshots.
_DEFAULT_KEEP_SNAPSHOTS = 20_000


# Rows prune() deletes per transaction, and so per hold of the lock.
#
# This number does not change how much work a prune does. It changes how
# long the SDK's push thread can be kept out at a stretch, which is the
# thing that was actually hurting: a steady-state cycle deletes ~800 rows
# and the deletion floor is ~3.3 ms/row of cold page reads, so one
# undivided DELETE blocks inserts for ~2.6 s and the whole cycle measured
# ~5 s. At 50 the worst wait is ~0.17 s.
#
# Not smaller, because each chunk is its own transaction and the WAL
# pages are paid per chunk. A 400-row prune over 20,000 rows carrying
# production's ~1,411 B of JSON each, after a TRUNCATE checkpoint:
#
#     chunk=  1    1,010 pages *      (1,617 with autocheckpoint off)
#     chunk= 10      249
#     chunk= 50       56
#     chunk=400       10
#
# * capped, not measured: SQLite's default wal_autocheckpoint is 1000
#   pages, so chunk=1 is a high-water mark sitting on the threshold
#   rather than a reading. Only that row is affected -- the other three
#   never reach 1000 and are identical with autocheckpoint off.
#
# So 50 writes ~5.6x the WAL of one undivided delete, and 10 would write
# ~25x. The curve is monotone and roughly 1/chunk ABOVE chunk=10; below
# that the cap and page rewriting take it off any clean law, so do not
# extrapolate it.
#
# NOT because of fsync: _SETUP_SQL sets synchronous=NORMAL, and in WAL
# mode that does not sync on commit (0.022 ms/commit against 0.023 for
# OFF and 0.504 for FULL -- NORMAL and OFF within 5%, FULL 20x both).
# An earlier version of this comment blamed fsync and claimed a knee
# "below ~10"; there is no knee, and the timings it was read off came
# from a warm temporary database whose delete floor is 0.010 ms/row
# against production's 3.3 ms/row of cold page reads -- a régime where
# prune does not run. (These WAL and commit figures are all from a
# temporary database on C:; the live file is on a 7200 rpm E:, where
# FULL would be milliseconds rather than 0.5 ms. The conclusion that
# NORMAL does not sync does not depend on that.)
#
# Not larger: 50 chunks of the production floor is ~0.17 s, already a
# sixth of a second of somebody else's latency.
#
# Watch after deploying: the extra WAL is ~5 MiB per checkpoint interval
# against ~16 MiB from the inserts, so prune's share of the WAL goes
# from ~6% to ~25%. It shows up as `wal=N` in the collector's
# "WAL checkpoint (PASSIVE)" line.
_PRUNE_CHUNK = 50


# Seconds to subtract from a snapshot's server receive stamp to put it on the
# same clock as the tape.
#
# `ts` is this machine's wall clock, and on an undisciplined Windows host that
# free-runs: measured 2026-11-01..11-03 at -39 +/- 1 ms/h, with Windows
# stepping it back into line only every day or two. Filing books under it
# therefore slides against the tape by most of a column of the heatmap's 1 s
# grid per day, in one direction, until the next step.
#
# The server stamps do not have that problem -- they are taken on the quote
# server, so the only thing between them and the tape's exchange stamps is
# transport, and transport measured constant. On US.SOXL 2026-11-03
# 09:35-13:35 ET, five 10-minute windows put the best alignment at
# +0.20..+0.25 s, sd 0.02, flat across the four hours; the same windows scored
# against `ts` slid from +0.05 to -0.05 over the same stretch.
#
# Two limits, both worth re-checking before leaning harder on this:
#   - only 4.5 hours of one session has been measured, so "constant across
#     days" is untested rather than established
#   - Qot_UpdateOrderBook.proto documents svrRecvTime*Timestamp as Hong Kong
#     only. US.SOXL carries it on every push and it behaves correctly, but
#     that is outside what the protocol promises -- missing_server_ts_rate()
#     exists so a silent withdrawal does not go unnoticed.
SERVER_LEAD_SECS = 0.22

# How far a row's aligned timestamp can sit from its stored one. Only the
# clock error contributes, and the largest correction Windows has had to make
# on this host is 1.65 s, so this is a generous bound rather than a tuned one.
# It is used to widen an index-friendly range scan on the stored `ts` before
# filtering exactly on the aligned value.
_ALIGN_MARGIN = timedelta(seconds=5)

# Candidate rows snapshot_at_or_before() pulls before picking by aligned time.
# The feed pushes 6.7 distinct books a second at the regular-hours peak, so
# this is about 30 s of book -- six times _ALIGN_MARGIN, which is what it has
# to cover.
_AT_OR_BEFORE_SCAN = 200


def _ts_str(ts) -> str:
    if isinstance(ts, datetime):
        return ts.isoformat(sep=" ")
    return str(ts)


def _newer_svr(a: float | None, b: float | None) -> float | None:
    """The later of a row's two server stamps; None when neither is set.

    A push that refreshes one side only leaves the other side's cached stamp
    behind, so the later of the two is the age of the freshest information in
    the row. In practice they agree to the millisecond -- the median of
    svr_bid_ts - svr_ask_ts was 0.000 for every hour of 2026-11-03 -- so this
    matters only for genuinely one-sided pushes.
    """
    vals = [v for v in (a, b) if v]
    return max(vals) if vals else None


def _aligned_ts(ts_s: str, svr_bid: float | None,
                svr_ask: float | None) -> datetime:
    """The time a snapshot should be filed under, as a naive ET datetime.

    The server stamp minus SERVER_LEAD_SECS when the row has one; otherwise
    the stored `ts` unchanged, which is every row written before 2026-11-03
    00:46. Those keep exactly the behaviour they had -- this cannot repair
    them, since what they would need is the clock error at the moment they
    were written.
    """
    svr = _newer_svr(svr_bid, svr_ask)
    if svr is None:
        return datetime.fromisoformat(ts_s)
    return datetime.fromtimestamp(svr - SERVER_LEAD_SECS,
                                  _ET).replace(tzinfo=None)


def _et_offset_secs(when: datetime) -> int:
    """Seconds to add to a naive-ET `strftime('%s', ts)` to get a true epoch.

    SQLite has no notion of a timezone and reads a stored timestamp as UTC, so
    its epoch for an ET string is wrong by the ET offset. Server stamps are
    already true epochs, which is why a bucket key mixing the two has to put
    them in the same frame first.

    Supplied per query rather than per row: it only applies to rows with no
    server stamp, i.e. ones written before 2026-11-03, and a single query
    spanning a DST change AND reaching back that far would need two. Such a
    query would misplace the pre-cutover rows by an hour; it stops being
    possible once the retention window has rolled past 2026-11-03.
    """
    off = _ET.utcoffset(when)
    return -int(off.total_seconds()) if off else 0


class OrderBookStore:
    """Read/write access to order_book.db.

    WRITES ARE LOCKED, READS ARE NOT, and that asymmetry is safe because
    of who calls what, NOT because unlocked reads are harmless. Three
    separate facts, kept apart here because an earlier draft ran them
    together and used the first to vouch for the other two:

      1. A reader ON ITS OWN CONNECTION is not blocked by a writer.
         Measured: 0.925s -> 1.05s for a large read while an uncommitted
         280,000-row DELETE was open, and a 53ms median -> 63ms for small
         queries. This is the WAL property, and it is all these numbers
         say.
      2. A read on the SAME connection as an in-flight write is NOT
         merely slower -- it returns the wrong answer. Measured on a
         300,000-row table with that same uncommitted DELETE open: the
         read came back with 20,000 rows. It sees the writer's
         uncommitted intermediate state.
      3. Two threads issuing nothing but SELECTs on one connection raise
         `InterfaceError: bad parameter or other API misuse` within
         seconds. At the pysqlite object level "reads need no lock" is
         simply false.

    So what makes this class safe today is the CALL GRAPH, and it was
    checked rather than assumed: every reader -- dom_window,
    liq_hm_window (x3), trade_viewer_qt (x2) and four scripts -- opens
    its own connection with `with OrderBookStore(..., read_only=True)`,
    and the collector's process never reads at all (the watchdog prunes
    and checkpoints, the SDK thread inserts, and prune's `codes` comes
    from configuration rather than from store.codes()).

    CACHING A STORE AND SHARING IT ACROSS THREADS BREAKS ALL OF THIS
    IMMEDIATELY. That is worth saying out loud because "stop reopening
    the database on every repaint" is the obvious next viewer
    optimisation, and it is exactly the change this class cannot take as
    written.

    One more edge, independent of threads: any transaction left open on
    this connection makes checkpoint() fail with "database table is
    locked" -- including a read cursor that has not been drained. Every
    read method here drains immediately (fetchall, or a fetchone on a
    temporary cursor), so the hazard needs a read still in flight on
    another thread, not merely a read somewhere in the process.
    """

    def __init__(self, db_path: str | pathlib.Path = _DEFAULT_DB,
                 read_only: bool = False):
        self._path = pathlib.Path(db_path)
        self._read_only = read_only
        # check_same_thread=False hands out a connection Python will not
        # police, so this class has to. Reentrant because the guarded
        # methods nest: prune() enumerates the codes and deletes under one
        # hold, and _write() is taken inside it.
        self._lock = threading.RLock()
        if read_only:
            # mode=ro, not a bare connect. Both branches used to call the
            # SAME sqlite3.connect, so read_only=True skipped the schema
            # setup and nothing else -- it handed back a fully writable
            # connection while its name promised the opposite. Checked
            # 2026-12-01 on the old code: a CREATE TABLE through a
            # read_only=True store succeeded. On the fixed connection that
            # same CREATE TABLE raises "attempt to write a readonly
            # database".
            #
            # That CREATE TABLE is the WHOLE of the evidence. An earlier
            # draft also cited "PRAGMA query_only read 0", which proves
            # nothing: query_only reads 0 on BOTH connections. mode=ro is
            # enforced by the VFS opening the file read-only, not by that
            # flag, so the reading is identical on the broken and the fixed
            # side and cannot tell them apart.
            #
            # Every viewer and the DOM window open the collector's live
            # database this way.
            #
            # A missing file now raises instead of being created empty.
            # That is wanted: a reader that creates the file gets a
            # database whose first query fails with "no such table",
            # which is a worse way to find out the path is wrong.
            self._con = sqlite3.connect(
                f"{self._path.resolve().as_uri()}?mode=ro", uri=True,
                check_same_thread=False)
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self._path),
                                        check_same_thread=False)
            # _SETUP_SQL opens with PRAGMA journal_mode=WAL, and a PRAGMA
            # inside an OPEN transaction does not do what it says.
            # Measured: with a write transaction open,
            # `PRAGMA journal_mode=WAL` returns 'delete' and leaves the
            # mode at 'delete', silently; the `synchronous=NORMAL` on the
            # next line is louder and raises "Safety level may not be
            # changed inside a transaction".
            #
            # Running it from inside _write() is nonetheless fine, and
            # NO MECHANISM IS CLAIMED HERE for why. Three different ones
            # were written into this comment and two were measured false:
            # "executescript's implicit COMMIT rescues it" (it does
            # commit, but that is not what makes this work), and "it
            # depends on this block staying first, before any insert"
            # (with a write transaction genuinely open, executescript
            # still leaves journal_mode 'wal'). The guess rate here is
            # bad enough that the honest thing is a test rather than a
            # story: test_a_fresh_database_is_in_wal_mode asserts the
            # outcome, because for journal_mode the failure is silent.
            with self._write() as con:
                con.executescript(_SETUP_SQL)
            self._ensure_columns()

    @contextlib.contextmanager
    def _write(self):
        """Hold the connection for one write and commit it, as a unit.

        THE BUG THIS EXISTS FOR. One store, one sqlite3 connection, used by
        two threads of analysis/order_book_collector.py: the SDK push
        thread calls insert_snapshot, and the watchdog thread calls prune
        and the checkpoint. Neither file held a lock -- grep for Lock() in
        either found nothing.

        BOTH LAYERS BROKE, and an earlier draft of this docstring said only
        one did ("the damage is not at the C level"). That was wrong and is
        retracted. Running the unguarded code 30 times under two threads
        failed 30/30, and 16 of those 30 raised

            SystemError: error return without exception set

        which is pysqlite's own object state, not a transaction outcome --
        the C-level mutex serializes each sqlite3_step, but nothing
        serializes the Python object across statements.

        The transaction layer is the half that is easy to state. Each writer
        ran `execute` then `commit` as two separate steps (CPython's
        commit() is itself two: read sqlite3_get_autocommit, then issue
        COMMIT), so the watchdog's commit could land between the push
        thread's insert and its commit, and the push thread's commit then
        found nothing to end.

        THIS IS NOT A NEW BUG, and an earlier draft of this docstring made
        it look like one by quoting "four times on 2026-12-01" from a
        fifteen-minute window. Counted properly in
        logs/analysis/scheduler.log: 101 times on 2026-12-01 alone, on
        138 separate days, the earliest 2026-06-02. Even the window that
        was quoted has five lines, not four -- 19:57:40 was left out.

            19:56:33 Prune failed: cannot commit - no transaction is active
            19:57:40 WAL checkpoint failed: database table is locked
            20:00:54 Prune failed: error return without exception set
            20:08:26 WAL checkpoint failed: database table is locked
            20:10:39 sqlite3.OperationalError: cannot commit ...

        Six months of this read as intermittent flakiness because nobody
        put a denominator under it.

        The third of those has a SINGLE-THREADED cause, which is harder
        evidence than any interleaving story and was found only by running
        it. The old prune() opened its transaction on the first DELETE and
        committed only `if deleted`; a cycle that deleted nothing therefore
        returned with the write transaction still open, and the next
        checkpoint ran into it. Reproduced against git HEAD:

            OLD: prune deleted=0 -> in_transaction True
                 checkpoint -> OperationalError: database table is locked
            NEW: prune deleted=0 -> in_transaction False
                 checkpoint -> (0, 12, 12)

        The quieter half is worse than the errors: an insert swept into the
        watchdog's open DELETE is invisible to every OTHER connection until
        that DELETE commits. The heatmap reads on its own connection, so a
        run of snapshots stops arriving and then lands at once -- which is
        what a flat stretch on the heatmap looks like.

        Commit happens here and nowhere else, so "statement without its
        commit" is not a shape this class can be written in any more.

        The commit is INSIDE the try. Outside it -- where it was first
        written -- a commit that raises skips the rollback, leaves the
        transaction open, and hands it to the next writer: precisely the
        shape above, reintroduced by the guard meant to remove it.
        """
        with self._lock:
            try:
                yield self._con
                self._con.commit()
            except BaseException:
                self._con.rollback()
                raise

    def checkpoint(self, mode: str = "PASSIVE") -> tuple:
        """Run a WAL checkpoint under the same lock as the writes.

        Public because the collector used to reach in and run the PRAGMA on
        store._con directly, which is how the watchdog thread got at the
        connection without the lock at all. The 3-tuple SQLite returns
        (busy, wal_pages, moved_pages) is handed back rather than dropped:
        a PASSIVE checkpoint that cannot reset the WAL reports busy=1 and
        is otherwise indistinguishable from one that did.

        Not wrapped in _write: a checkpoint must not run inside a write
        transaction, and committing after it would open one.
        """
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"unknown checkpoint mode: {mode}")
        with self._lock:
            return self._con.execute(
                f"PRAGMA wal_checkpoint({mode})").fetchone()

    def _ensure_columns(self) -> None:
        """Add columns to a database created before they existed.

        Same shape as TickStore._ensure_columns: ALTER TABLE ADD COLUMN is
        metadata-only in SQLite, so it is instant whatever the table size,
        and a failure here must not stop the collector -- the column simply
        stays absent until a restart adds it.
        """
        try:
            with self._write() as con:
                cols = {r[1] for r in con.execute(
                    "PRAGMA table_info(ob_snapshots)")}
                for name, decl in (("svr_bid_ts", "REAL"),
                                   ("svr_ask_ts", "REAL")):
                    if name not in cols:
                        con.execute(
                            f"ALTER TABLE ob_snapshots "
                            f"ADD COLUMN {name} {decl}")
        except Exception as exc:
            print(f"[OrderBookStore] could not add columns: {exc}", flush=True)

    # ── write ──────────────────────────────────────────────────────────────────

    def insert_snapshot(self, code: str, ts,
                        bids: list[tuple[float, int]],
                        asks: list[tuple[float, int]],
                        svr_bid_ts: float | None = None,
                        svr_ask_ts: float | None = None) -> int:
        """Insert one full order book snapshot atomically.

        bids / asks: list of (price, volume) tuples.

        svr_bid_ts / svr_ask_ts are the quote server's own clock for the push
        each side came from, per side because a push can refresh one side
        only. `ts` is still written exactly as before and still what the
        indexed range scans use; what changed is that reads now hand back the
        aligned time derived from these, so a row written without them falls
        back to `ts` and behaves as it always did.

        They exist because `ts` comes off an undisciplined local clock that
        free-runs at -39 ms/h, while the tape carries the exchange's -- an
        offset that measured -0.5 to -1.35 s across three sessions and grows
        between the irregular occasions Windows corrects it.

        Returns total rows inserted.
        """
        b = [[float(p), int(v)] for p, v in bids]
        a = [[float(p), int(v)] for p, v in asks]
        if not b and not a:
            return 0
        with self._write() as con:
            con.execute(
                "INSERT INTO ob_snapshots (code, ts, bids, asks, "
                "svr_bid_ts, svr_ask_ts) VALUES (?, ?, ?, ?, ?, ?)",
                (code, _ts_str(ts), json.dumps(b, separators=(",", ":")),
                 json.dumps(a, separators=(",", ":")),
                 (float(svr_bid_ts) if svr_bid_ts else None),
                 (float(svr_ask_ts) if svr_ask_ts else None)),
            )
        # Levels, not rows. One row is written now, but callers use this as
        # "how much book did I capture" -- the collector's session counter and
        # its first-snapshot log both read it that way.
        return len(b) + len(a)

    # ── read ───────────────────────────────────────────────────────────────────

    # Every read goes through one of the methods below rather than a
    # hand-rolled SELECT. The heatmap, the DOM window and two scripts each
    # used to open their own connection and spell out the same
    # "SELECT ts, side, price, volume FROM order_book_snapshots" -- six copies
    # of the row shape, which means six places to fix for any schema change.

    def _rows(self, sql: str, params: list) -> list[dict]:
        """Run a query returning (ts, bids, asks) and flatten it to level dicts.

        The single place that knows how a stored snapshot maps to the dicts
        readers expect -- which is why the schema change reaches exactly one
        function instead of the six hand-rolled SELECTs there used to be.
        Readers still see one dict per price level, bids before asks, so
        nothing downstream had to change.

        `ts` on the returned dicts is the ALIGNED time (see _aligned_ts), not
        the stored one, because every reader of these dicts goes on to put
        them beside tape data. The stored value is still what the SQL ranges
        filter on, so a query's two edges can admit or drop a row by up to the
        clock error; a range of any length wears that only at its ends, while
        filing every row under the local clock wore it throughout.
        """
        out: list[dict] = []
        for ts_s, bids_j, asks_j, sb, sa in self._con.execute(
                sql, params).fetchall():
            ts = _aligned_ts(ts_s, sb, sa)
            for side, payload in (("BID", bids_j), ("ASK", asks_j)):
                for price, volume in json.loads(payload):
                    out.append({"ts": ts, "side": side,
                                "price": float(price), "volume": float(volume)})
        return out

    def _snapshots(self, sql: str, params: list) -> list[list[dict]]:
        """Like _rows, but one list per stored snapshot rather than one flat
        list. Grouping happens by row, never by timestamp -- see the DDL note
        on why two snapshots can share one."""
        out: list[list[dict]] = []
        for ts_s, bids_j, asks_j, sb, sa in self._con.execute(
                sql, params).fetchall():
            ts = _aligned_ts(ts_s, sb, sa)
            group: list[dict] = []
            for side, payload in (("BID", bids_j), ("ASK", asks_j)):
                for price, volume in json.loads(payload):
                    group.append({"ts": ts, "side": side,
                                  "price": float(price), "volume": float(volume)})
            out.append(group)
        return out

    def query_snapshots(self, code: str, start: datetime, end: datetime,
                        end_inclusive: bool = False) -> list[dict]:
        """Rows for *code* between *start* and *end*, oldest first.

        end_inclusive exists because the callers disagreed: the viewer's
        date-window loads were written against a half-open end, the DOM
        window's against a closed one. Rather than quietly change either,
        both keep the bound they had.
        """
        op = "<=" if end_inclusive else "<"
        return self._rows(
            "SELECT ts, bids, asks, svr_bid_ts, svr_ask_ts FROM ob_snapshots "
            f"WHERE code = ? AND ts >= ? AND ts {op} ? ORDER BY ts",
            [code, _ts_str(start), _ts_str(end)],
        )

    def latest_snapshot(self, code: str) -> list[dict]:
        """Every row of the newest snapshot for *code* -- one full book."""
        # ORDER BY ... LIMIT 1, not ts = MAX(ts): duplicate timestamps are
        # possible (see the DDL note), and MAX(ts) would return both books
        # fused into one 240-level "snapshot".
        return self._rows(
            "SELECT ts, bids, asks, svr_bid_ts, svr_ask_ts FROM ob_snapshots "
            "WHERE code = ? ORDER BY ts DESC, rowid DESC LIMIT 1",
            [code],
        )

    def snapshot_at_or_before(self, code: str, ts: datetime) -> list[dict]:
        """The newest snapshot at or before *ts* -- the book as of that moment.

        *ts* is compared against the aligned time, since the callers ask this
        with a moment taken from the tape. The scan still runs on the stored
        `ts` so the index drives it: take a short run of candidates from past
        the margin and pick the newest whose aligned time qualifies.
        """
        groups = self._snapshots(
            "SELECT ts, bids, asks, svr_bid_ts, svr_ask_ts FROM ("
            "  SELECT rowid, ts, bids, asks, svr_bid_ts, svr_ask_ts "
            "  FROM ob_snapshots "
            "  WHERE code = ? AND ts <= ? "
            "  ORDER BY ts DESC, rowid DESC LIMIT ?)"
            " ORDER BY ts DESC, rowid DESC",
            [code, _ts_str(ts + _ALIGN_MARGIN), _AT_OR_BEFORE_SCAN],
        )
        best: list[dict] = []
        for group in groups:
            if group and group[0]["ts"] <= ts and (
                    not best or group[0]["ts"] > best[0]["ts"]):
                best = group
        return best

    def last_n_snapshots(self, code: str, n: int) -> list[list[dict]]:
        """The last *n* snapshots for *code*, oldest first, one list each.

        One query rather than the 1 + n the callers used to issue: pull every
        row whose ts is in the newest n timestamps, then group. At ~120 rows a
        snapshot that is a round trip per snapshot saved.
        """
        # One row IS one snapshot, so this groups by row rather than by ts.
        # Grouping by ts would fuse two same-timestamp books into one.
        return self._snapshots(
            "SELECT ts, bids, asks, svr_bid_ts, svr_ask_ts FROM ("
            "  SELECT rowid, ts, bids, asks, svr_bid_ts, svr_ask_ts "
            "  FROM ob_snapshots "
            "  WHERE code = ? ORDER BY ts DESC, rowid DESC LIMIT ?)"
            " ORDER BY ts, rowid",
            [code, n],
        )

    def bucketed_snapshots(self, code: str, start: datetime, end: datetime,
                           bucket_secs: int) -> list[list[dict]]:
        """One snapshot per *bucket_secs* window in [start, end), oldest first.

        For drawing a long stretch of the heatmap: a column covers bucket_secs
        of time and shows the book as it stood at the end of that window, so
        pulling every snapshot in the range and throwing almost all of them
        away is pure cost. The whole retained history is ~535k snapshots; at a
        30s bucket this returns ~3.8k of them.

        The bucket representative is MAX(rowid), which is the newest row in the
        window -- rowid is insertion order, and that matches what the live path
        paints, since it repaints a column in place as new pushes arrive.

        Measured against the full table (SQLite, 535k snapshots): 0.46s at a
        60s bucket, 0.49s at 30s, 0.61s at 5s. A 1s bucket is 73s and 192MB --
        it selects 105k snapshots, which is both unusable and undrawable, so
        callers are expected to coarsen the bucket for long ranges rather than
        this method silently capping it.

        Selecting by a materialised id list instead of this nested subquery
        collapses past a few thousand buckets: `rowid IN (?,?,...)` with 11k
        parameters measured 51s against 42ms for the same query at 3.8k.
        """
        if bucket_secs < 1:
            bucket_secs = 1
        # The bucket key is the ALIGNED time, not the stored one. Labelling a
        # column with one clock while deciding its contents with another is
        # how a 1 s grid ends up a column out: the two disagree by the clock
        # error, which is the whole thing being corrected here.
        #
        # The two frames are reconciled inside the CAST rather than outside
        # it. A server stamp is already a true epoch; strftime reads the
        # stored string as UTC, so the rows without a server stamp need the ET
        # offset added before the two can share a divisor.
        #
        # The scan bound stays on the stored `ts` so the (code, ts) index
        # still drives it, widened by _ALIGN_MARGIN and trimmed exactly
        # afterwards.
        groups = self._snapshots(
            "SELECT ts, bids, asks, svr_bid_ts, svr_ask_ts FROM ob_snapshots "
            "WHERE rowid IN ("
            "    SELECT MAX(rowid) FROM ob_snapshots "
            "    WHERE code = ? AND ts >= ? AND ts < ? "
            "    GROUP BY CAST(COALESCE("
            "        MAX(COALESCE(svr_bid_ts, svr_ask_ts),"
            "            COALESCE(svr_ask_ts, svr_bid_ts)) - ?,"
            "        strftime('%s', ts) + ?) / ? AS INT)"
            ") ORDER BY rowid",
            [code, _ts_str(start - _ALIGN_MARGIN),
             _ts_str(end + _ALIGN_MARGIN),
             SERVER_LEAD_SECS, _et_offset_secs(start), bucket_secs],
        )
        # Sorted by aligned time rather than returned in rowid order: a caller
        # painting these left to right needs them monotonic on the axis it
        # labels, and rowid is insertion order on the other clock.
        return sorted((g for g in groups if g and start <= g[0]["ts"] < end),
                      key=lambda g: g[0]["ts"])

    def latest_ts(self, code: str | None = None) -> datetime | None:
        """Newest snapshot timestamp, for *code* or across every code.

        PASS A CODE. The index is (code, ts), so the per-code form seeks
        straight to the answer, while the global form has to walk every
        code's run of the covering index to find out which one holds the
        maximum. EXPLAIN QUERY PLAN prints SEARCH ... USING COVERING
        INDEX for both, which reads reassuringly and is not: the proof
        that the global form cannot avoid the walk is that SELECT
        DISTINCT code alone costs 299 ms. Measured 2026-11-29 on
        2,745,567 rows / 7.6 GB:

            latest_ts("US.SOXL")   0.01-0.5 ms
            latest_ts()            320-347 ms warm, about 60 s COLD

        The cold figure is a single observation on one machine -- E: is a
        7200 rpm spinning disk and the box has 31.8 GB of RAM, enough for
        the whole file to stay in the page cache once it is warm. Treat
        it as "about a minute", not as a measurement to five digits.

        Cold is not the rare case: it is every process that starts before
        the page cache is warm. The scheduler's collector watchdog called
        the global form on the Tk main thread and froze the window for
        roughly a minute at launch; it now runs a per-code MAX(ts) of its
        own, at 0.6-6.6 ms including opening and closing the connection.
        Nothing on a UI thread may call this without a code.

        No cheap global maximum exists here: GROUP BY code costs 428-500
        ms and SELECT DISTINCT code 299-344 ms. A caller that needs the
        newest across names should pass each code it knows and take the
        max of those -- two seeks instead of one walk.
        """
        if code:
            r = self._con.execute(
                "SELECT MAX(ts) FROM ob_snapshots WHERE code = ?",
                [code]).fetchone()
        else:
            r = self._con.execute(
                "SELECT MAX(ts) FROM ob_snapshots").fetchone()
        return datetime.fromisoformat(r[0]) if r and r[0] else None

    def earliest_ts(self, code: str | None = None) -> datetime | None:
        """Oldest snapshot timestamp, for *code* or across every code.

        SAME TRAP AS latest_ts -- read its docstring. MIN over ts with no
        code in the predicate walks the covering index exactly as MAX
        does. Every caller today passes a code, so this is not a live
        bug; it is the other half of a pair, and only one half had a
        warning when the pair cost a minute of frozen UI.
        """
        if code:
            r = self._con.execute(
                "SELECT MIN(ts) FROM ob_snapshots WHERE code = ?",
                [code]).fetchone()
        else:
            r = self._con.execute(
                "SELECT MIN(ts) FROM ob_snapshots").fetchone()
        return datetime.fromisoformat(r[0]) if r and r[0] else None

    def missing_server_ts_rate(self, code: str,
                               since: datetime | None = None
                               ) -> tuple[int, int]:
        """(rows with no server stamp, rows looked at) for *code*.

        Qot_UpdateOrderBook.proto documents svrRecvTime*Timestamp as Hong Kong
        only. US.SOXL carries it on every push today, but that is behaviour
        outside what the protocol promises, not a guarantee. If it were
        withdrawn the rows would keep arriving and _aligned_ts would quietly
        fall back to the local clock, so the alignment would decay with
        nothing failing and no error logged. This is what notices.

        Counting rows written before 2026-11-03 00:46 as "missing" is correct
        -- they are -- so pass *since* when asking about the live feed.
        """
        sql = ("SELECT COUNT(*), "
               "SUM(CASE WHEN svr_bid_ts IS NULL AND svr_ask_ts IS NULL "
               "         THEN 1 ELSE 0 END) "
               "FROM ob_snapshots WHERE code = ?")
        params: list = [code]
        if since is not None:
            sql += " AND ts >= ?"
            params.append(_ts_str(since))
        total, missing = self._con.execute(sql, params).fetchone()
        return int(missing or 0), int(total or 0)

    def codes(self) -> list[str]:
        """Every code with at least one stored snapshot, sorted."""
        return [r[0] for r in self._con.execute(
            "SELECT DISTINCT code FROM ob_snapshots ORDER BY code")]

    def query_date(self, code: str, day: date) -> list[dict]:
        start = datetime(day.year, day.month, day.day)
        end   = datetime(day.year, day.month, day.day, 23, 59, 59, 999999)
        return self.query_snapshots(code, start, end)

    def available_dates(self, code: str) -> list[date]:
        cur = self._con.execute(
            "SELECT DISTINCT date(ts) FROM ob_snapshots "
            "WHERE code = ? ORDER BY 1",
            [code],
        )
        return [date.fromisoformat(r[0]) for r in cur.fetchall()]

    def snapshot_count(self, code: str | None = None) -> int:
        """Number of stored snapshots, for *code* or across every code.

        Renamed from row_count with the schema: a row is a snapshot now, so
        the old name would have quietly changed meaning by a factor of ~120
        while still reading as correct at every call site.
        """
        if code:
            return self._con.execute(
                "SELECT COUNT(*) FROM ob_snapshots WHERE code = ?",
                [code],
            ).fetchone()[0]
        return self._con.execute(
            "SELECT COUNT(*) FROM ob_snapshots"
        ).fetchone()[0]

    def prune(self, keep: int = _DEFAULT_KEEP_SNAPSHOTS,
              codes: list[str] | None = None,
              chunk: int = _PRUNE_CHUNK) -> int:
        """Keep only the most recent *keep* SNAPSHOTS per code.

        Snapshots, not rows -- the distinction used to matter and was wrong.
        Under the row-per-level table a "keep 1000 rows" budget bought 1000/120
        = 8 snapshots of a 60+60 book, i.e. under 20 seconds of history, and
        the retained depth silently shrank as the book got deeper. That is why
        the heatmap's pre-fill could only ever find a handful of columns.

        codes: restrict pruning to this subset (e.g. so a caller can run this
        twice with different *keep* values per code group, mirroring
        TickStore.prune_older_than's codes-list pattern). Defaults to every
        code currently in the table.

        chunk: rows deleted per transaction. See _PRUNE_CHUNK.

        Returns snapshots deleted.

        WHAT THIS COSTS THE PUSH THREAD, which is the reason for the
        shape below. The collector's watchdog calls this every 60 s and
        the SDK's push thread calls insert_snapshot; they share _lock, so
        for as long as a prune holds it the feed is stalled. Measured on
        the live database, 2026-12-02:

            SDK "Push callback use too much time", daily median
                11-17..12-02:  3.1 - 5.2 s, no trend
                (3.1 - 4.6 excluding four part-days). THE SAMPLE IS
                LEFT-TRUNCATED: the SDK logs this line only at >= 2 s
                (open_context_base.py, _push_handler_time_warn = 2), so
                it is the median of the stalls bad enough to be
                reported, not the median stall. Checked: zero lines
                under 2 s in fourteen days.

                JUDGE THIS CHANGE BY THE COUNT PER DAY, not by that
                median. 1,100 - 1,900, counting only [ob_collector]
                proto=3013 lines -- scheduler.log carries the same
                warning from the tick collector (proto=3011, ~50/day),
                which prune cannot touch. If chunking works, the stalls
                it removes fall below 2 s and leave the sample
                altogether, and the median of what is left can sit
                still or even rise.
            watchdog loop body (interval between two `Pruned` log lines
                minus its own 60 s wait), last 60 cycles:  5.0 s

        and the 5 s splits in two, both measured from the read side:

            the NOT IN scan and probe, both codes          2.75 s
            cold table-page reads for the ~800 deleted rows 2.6 s
                                                      total ~5.3 s

        The first half is what the cutoff below removes. THE SECOND HALF
        IS NOT REMOVABLE by any SQL: deleting a row means touching that
        row's own page, those pages were written ~6.7 days ago, and they
        are scattered over a 7 GB file on a 7200 rpm disk (3.3 ms/row,
        median of ten non-overlapping 400-row blocks). So this is not a
        fix that makes prune fast -- the floor is ~2.6 s. It is a fix
        that stops prune holding the lock for all of it.

        ONE HOLD IS STILL UNINTERRUPTIBLE: the cutoff lookup. `LIMIT 1
        OFFSET keep` walks keep index entries, which is linear in the
        OFFSET -- 1.6 / 10.3 / 16.7 ms at offsets of 20k / 80k / 200k,
        settling at ~75 ns an entry, so ~103-115 ms at the live keep of
        1,372,680, and 0.14 s measured warm against
        the real file. Cold, just after a collector restart on a 7 GB
        database and a 7200 rpm disk, expect considerably worse. So the
        worst single wait a push can see is that lookup plus one chunk,
        not one chunk.

        AND THE DAMAGE WAS NOT ONLY A STALL. The handler takes `ts` with
        datetime.now() on the line before it calls insert_snapshot, so a
        push that the SDK queued while a prune held the lock is stamped
        when its callback finally RUNS, not when the book arrived. The
        queue then drains in a burst and a run of books that were seconds
        apart lands with timestamps tens of milliseconds apart. (An
        earlier draft of this paragraph said the stamp was taken "before
        it blocks" and then drew the opposite conclusion from it; if that
        had been true no compression could happen.) Measured
        against the server's own clock, which the local block cannot
        move: in the 6 s after a prune, ts - svr_ts has p90 3.92 s and a
        max of 11.50 s, against p90 0.12 s / max 0.32 s in a control
        window 30 s later. Both codes agree to 0.01 s (11.50 / 11.49),
        which is what one shared lock looks like. `ts` is the index
        column, the heatmap's range key and this method's own sort key.
        """
        # A negative keep is refused rather than passed through. The old
        # NOT IN form treated it as "no limit" (SQLite reads LIMIT -1 that
        # way) and so deleted nothing; the cutoff form below reads
        # OFFSET -1 as OFFSET 0 and would delete THE WHOLE TABLE. Nothing
        # calls it with a negative today -- keep comes from _keep_for_hours
        # on a positive constant -- so this guard is here because the two
        # spellings disagree about it, not because anyone asked.
        if keep < 0:
            return 0
        chunk = max(1, chunk)

        # NO lock held across the whole method, which is the change. The
        # enumeration takes it, and each chunk takes it again inside
        # _write(); between chunks it is free, and a waiting
        # insert_snapshot gets in. Holding it across the loop -- as this
        # did -- would make the chunking decorative.
        if codes is None:
            with self._lock:
                codes = [r[0] for r in self._con.execute(
                    "SELECT DISTINCT code FROM ob_snapshots"
                ).fetchall()]

        deleted = 0
        for code in codes:
            # The cutoff is the FIRST row that must go, not the last one
            # kept: OFFSET keep steps past the keep newest and lands on
            # the one after. Hence `<=` below, and this is not a detail --
            # with `<` it keeps keep+1 rows. Checked by brute force
            # against the old NOT IN over shapes including ties on ts,
            # a clock that stepped backwards, several codes interleaved,
            # keep=0 and keep past the end: `<` disagreed on 45 of 60
            # cases, `<=` on none.
            #
            # (ts, rowid) is a row value, the same ordering key the old
            # ORDER BY ts DESC, rowid DESC used, which is why the two
            # keep the same rows. SQLite has had row values since 3.15;
            # this runs on 3.47.1.
            with self._lock:
                cut = self._con.execute(
                    "SELECT ts, rowid FROM ob_snapshots WHERE code = ? "
                    "ORDER BY ts DESC, rowid DESC LIMIT 1 OFFSET ?",
                    [code, keep],
                ).fetchone()
            if cut is None:
                continue        # fewer than `keep` rows for this code

            # The cutoff stays usable while other threads insert between
            # chunks -- but as a MARGIN, not an invariant, and the
            # difference is worth stating because the old single DELETE
            # did not need one. A new row's rowid always exceeds the
            # cutoff's, so `(ts, rowid) <= cut` can only catch it if its
            # ts is strictly older than the cutoff's. That is possible:
            # staged deliberately with a 4,000-row table, keep=2,000 and
            # an inserter writing ts 3,000 s in the past, 86 of 86
            # concurrent inserts were eaten.
            #
            # What makes it safe here is distance. At the COLLECTOR's
            # retention settings the cutoff is 6.5 h old (default) or
            # 61.5 h (the two live codes); at THIS MODULE's own
            # _DEFAULT_KEEP_SNAPSHOTS it is ~50 min. Those are different
            # numbers and an earlier version of this comment attributed
            # the collector's to "the default keep", eight times too
            # generous for a caller taking the default here.
            #
            # Against that: a Windows clock step, at most 1.65 s
            # measured. Margin ~1,800x at 50 min, ~134,000x at 61.5 h.
            #
            # The 11.5 s figure above is NOT the other side of this.
            # It is ts - svr_ts, the local stamp running LATE, which
            # moves a row away from the cutoff rather than toward it.
            # And the pushes drain through one SDK thread, so within a
            # code the stamps stay ordered however compressed they are.
            # Backward motion has one source only, the clock step.
            #
            # rowid reuse needs the row holding the MAX rowid to be
            # deleted -- not the whole table. keep >= 1 leaves each
            # code's newest row, so the maximum survives and no reuse
            # occurs. The exception is the staged backward-clock case
            # above, where the row being eaten IS the maximum.
            while True:
                with self._write() as con:
                    # Not `DELETE ... LIMIT`: this interpreter's SQLite is
                    # not built with SQLITE_ENABLE_UPDATE_DELETE_LIMIT and
                    # rejects that as a syntax error. The subselect does
                    # the same job and still drives (code, ts).
                    n = con.execute(
                        "DELETE FROM ob_snapshots WHERE rowid IN ("
                        "  SELECT rowid FROM ob_snapshots "
                        "  WHERE code = ? AND (ts, rowid) <= (?, ?) "
                        "  ORDER BY ts LIMIT ?"
                        ")",
                        [code, cut[0], cut[1], chunk],
                    ).rowcount
                deleted += n
                if n < chunk:
                    break
        return deleted

    def drop_legacy_table(self) -> bool:
        """Drop the pre-schema-change order_book_snapshots table, if present.

        Not called automatically: it is the user's data, and the file does not
        shrink until a VACUUM anyway. Returns whether a table was dropped.
        """
        with self._lock:
            row = self._con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='order_book_snapshots'").fetchone()
            if not row:
                return False
            with self._write() as con:
                con.execute("DROP TABLE order_book_snapshots")
        return True

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def close(self) -> None:
        """Close the connection, waiting for any write in progress.

        Under the lock for the same reason the writes are: closing a
        connection while another thread is mid-statement on it is the one
        remaining way to reach the C object from two threads at once. No
        failure was reproduced from this -- every store in the tree is
        closed by the thread that built it, or by a `with` block on one
        thread -- so this is the cheap half of "not disproved is not safe",
        not a fix for anything observed.
        """
        with self._lock:
            self._con.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
