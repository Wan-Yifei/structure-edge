"""One connection, two threads, and a name that lied about writing.

TWO BUGS, both found on 2026-12-01 while chasing a replay that would not
come back.

  1. analysis/order_book_collector.py drives ONE OrderBookStore -- one
     sqlite3 connection, opened check_same_thread=False -- from two
     threads. The moomoo SDK's push thread calls insert_snapshot; the
     watchdog thread calls prune and the WAL checkpoint. Neither file
     held a lock; grep for Lock() in either returned nothing.

     BOTH LAYERS broke. An earlier draft of this docstring said the
     damage was "not at the C level, where Python's sqlite3 serializes
     for you"; that is retracted. Harness: two threads on one store, one
     looping insert_snapshot and one looping prune, 200 iterations each,
     repeated 30 times from a fresh database. All 30 runs raised, and 16
     raised SystemError: error return without exception set -- pysqlite's
     own object state, not a transaction outcome. (A second run of the
     same shape by a reviewer got 17/30 SystemError, 11 OperationalError,
     2 DatabaseError. The split moves with the harness; "every run
     fails" does not.)

     The transaction layer is the half that states easily: `execute` and
     `commit` were separate steps, so one thread's commit could land
     between the other's statement and its commit.

     NOT A ONE-DAY EVENT. An earlier draft said "four times that day",
     counted off one fifteen-minute window. The real counts from
     logs/analysis/scheduler.log: 101 on 2026-12-01, across 138 separate
     days, earliest 2026-06-02 -- and that window itself holds five
     lines, not four. Six months of it read as flakiness because nobody
     put a denominator under it, which is the same mistake the FIELD
     RESULT paragraph below is careful not to repeat.

     That last one also has a SINGLE-THREADED cause, which is harder
     evidence than any interleaving story: the old prune() committed only
     `if deleted`, so a cycle deleting nothing returned with its write
     transaction still open and the next checkpoint ran into it.
     Reproduced against git HEAD, deleted=0 -> in_transaction True ->
     "database table is locked"; on the patched code, False -> (0,12,12).

     FIELD RESULT, with a denominator. The collector has run on the
     patched store since 2026-12-01 23:56. Counting one watchdog cycle
     as one exposure (each writes a `Pruned N old snapshots` line):

         2026-12-01 23:00 .. 12-02 02:00   105 cycles,     0 errors
         baseline, 11-15..11-30 at 23/00/01  1,637 cycles, 128 errors
                                                      = 7.8% per cycle

     P(105 clean cycles | baseline) = 2e-4. Every comparable night
     window in the preceding fortnight had errors -- 11 on 11-15, 7 on
     11-16, 10 on 11-17, 17 on 11-26, 13 on 11-29 -- and 12-01 is the
     only zero. Write volume inside the window (415-421 snapshots
     deleted per cycle) is the same order as the 19-20h cycles that were
     failing, so "quieter hours" does not explain it.

     WHAT THIS DOES NOT SHOW: the checkpoint. Only 10 checkpoints ran in
     the window against a historical 6.4% failure rate, so P(0 failures)
     is about 0.52 -- a clean checkpoint log here is decoration, not
     evidence. And n=1 window: the code change and the process restart
     are still confounded, weakly (this bug is not cumulative, and the
     collector restarted daily through all 138 affected days). The
     out-of-sample test is the next full RTH session.

     The silent half matters more than the errors: an insert swept into
     the watchdog's open DELETE stays invisible to every other connection
     until that DELETE commits. The heatmap reads on its own connection,
     so snapshots stop arriving and then land in a clump -- which is what
     a flat stretch on the heatmap looks like.

  2. OrderBookStore(read_only=True) was not read-only. Both branches of
     __init__ called the same sqlite3.connect; read_only skipped the
     schema setup and nothing else. Verified against the old code: a
     CREATE TABLE through such a store succeeded, and on the fixed
     connection the same statement raises "attempt to write a readonly
     database". That CREATE TABLE is the whole of the evidence; an
     earlier draft also cited "PRAGMA query_only read 0", which is
     retracted -- query_only reads 0 on BOTH connections, so it cannot
     tell them apart. The viewers, the DOM window and the heatmap all
     open the collector's live database that way, so a bug in any of
     them could write into it.

WHAT THESE TESTS PIN. Not "the methods happen to take a lock today" --
that is a property every new method can quietly fail to have. The
invariant is asserted at the connection: any commit, and any statement
that writes, must happen with the lock held by the calling thread.
TestNoWriteEscapesTheLock drives every public writer through a proxy that
checks it.

BE PRECISE ABOUT WHAT THE ROSTER BUYS, because the first version of this
paragraph claimed more. test_every_method_is_classified forces a new
method to be CLASSIFIED; it does not force the lock to be checked. The
path of least resistance -- adding the name to _READERS -- is one line
and leaves the suite green with an unlocked writer in the class. That
was run, not reasoned: a method that inserts and commits with no lock
was injected three ways, and only "classified nowhere" went red.
What the roster really does is make the omission deliberate instead of
invisible. The thing that actually checks the lock is the proxy, and
the proxy only sees methods this file drives.

WHAT THESE TESTS DELIBERATELY DO NOT PIN. Four mutations survive this
file. They are listed because an unexplained survivor and an accepted one
look identical in a report, and the difference is the whole value of
running mutations at all:

  * drop_legacy_table() losing its outer hold, and prune()'s SELECT
    DISTINCT enumeration losing its own. Both are cheap caution around a
    read on a connection another thread may be writing. Reads are
    unlocked everywhere else by design, and a reviewer ran the
    enumeration unlocked against a concurrent inserter for 45 s across
    seven configurations without provoking anything. That is "not
    falsified", not "shown harmless" -- the same harness in a different
    shape fails 30 times out of 30 -- so the holds stay and this note
    says why no test guards them. Pinning them would mean asserting the
    nesting shape, which is the "checking what you already believe" the
    proxy exists to avoid.
  * close() losing its lock. Every store in the tree is closed by the
    thread that opened it, or by a `with` on one thread, so the race has
    no way to occur today. The lock is there because "not disproved" is
    not "safe", not because it fixed an observed failure.
  * moving PRAGMA journal_mode=WAL "into a transaction". This one is a
    MISLABELLED MUTATION, not a gap: it rewrites executescript into a
    loop of execute(), which opens no transaction, so journal_mode comes
    out 'wal' either way and the breakage it names cannot happen. It is
    kept in the set with this note rather than deleted, because deleting
    it would mean rediscovering the same non-problem next time.

prune() also used to appear here for an OUTER hold spanning its whole
loop. That one is gone rather than accepted: it was removed when prune
started deleting in chunks, because holding the lock across the loop is
exactly what makes chunking decorative. See
tests/feeds/test_order_book_prune_cutoff.py, which pins the release.

TWO survivors were NOT accepted and are gone. Moving the commit back
outside _write()'s try -- the bug the audit found, which nothing tested
until test_a_failing_commit_still_rolls_back. And adding an unlocked
public method, which now fails test_every_method_is_classified, though
only in the limited sense that paragraph above describes.
"""
import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from feeds.order_book_store import OrderBookStore

T0 = datetime(2026, 12, 1, 9, 30, 0)
BIDS = [(100.0, 5), (99.9, 3)]
ASKS = [(100.1, 4), (100.2, 2)]


@pytest.fixture()
def db(tmp_path):
    return tmp_path / "ob.db"


@pytest.fixture()
def store(db):
    s = OrderBookStore(db)
    yield s
    s.close()


def _fill(s, n=3, code="US.QQQ"):
    for i in range(n):
        s.insert_snapshot(code, T0 + timedelta(seconds=i), BIDS, ASKS)


class TestReadOnlyMeansReadOnly:

    def test_a_write_through_a_read_only_store_is_refused(self, db, store):
        _fill(store)
        ro = OrderBookStore(db, read_only=True)
        try:
            with pytest.raises(sqlite3.OperationalError):
                ro.insert_snapshot("US.QQQ", T0, BIDS, ASKS)
        finally:
            ro.close()

    def test_raw_ddl_through_a_read_only_store_is_refused(self, db, store):
        """The exact probe that proved the old one writable.

        insert_snapshot alone would pass against a connection that merely
        lacked the table; this asks for something SQLite will happily do
        on any writable connection.
        """
        _fill(store)
        ro = OrderBookStore(db, read_only=True)
        try:
            with pytest.raises(sqlite3.OperationalError):
                ro._con.execute("CREATE TABLE scratch (a INTEGER)")
        finally:
            ro.close()

    def test_it_can_still_read(self, db, store):
        """The positive control. A connection that refuses everything
        would pass both tests above and break every viewer."""
        _fill(store, 4)
        ro = OrderBookStore(db, read_only=True)
        try:
            assert len(ro.last_n_snapshots("US.QQQ", 10)) == 4
            assert ro.latest_ts("US.QQQ") is not None
        finally:
            ro.close()

    def test_a_missing_file_raises_instead_of_being_created(self, tmp_path):
        """The old branch created an empty database on a typo'd path, and
        the first query then failed with "no such table" somewhere far
        from the cause."""
        missing = tmp_path / "not_there.db"
        with pytest.raises(sqlite3.OperationalError):
            OrderBookStore(missing, read_only=True)
        assert not missing.exists(), "a reader created the database"

    def test_a_read_write_store_still_creates_one(self, tmp_path):
        """The other side of that: the collector must keep bootstrapping
        a fresh database, directory and all."""
        fresh = tmp_path / "new" / "ob.db"
        s = OrderBookStore(fresh)
        try:
            s.insert_snapshot("US.QQQ", T0, BIDS, ASKS)
            assert s.snapshot_count("US.QQQ") == 1
        finally:
            s.close()


class _LockWatch:
    """Wrap the store's connection and record unguarded writes.

    Wrapping the CONNECTION rather than the store's methods: a test that
    watched the methods would be checking the thing it already believes.
    Anything that reaches the database has to come through this object,
    including code written after today.

    `_is_owned()` answers "does the calling thread hold it", which is the
    question -- a plain `locked()` would also be true while some OTHER
    thread held it, and that is the failure, not the invariant.

    DEFAULT DENY, and it got here by failing the other way round. The
    first version listed the write VERBS and checked the first word, which
    let six of seven probe statements through: `DELETE\\n  FROM x` and
    `INSERT\\tINTO x` (split(" ") keeps the newline or tab attached to the
    verb), `COMMIT`, `VACUUM`, `PRAGMA user_version=7`, and
    `WITH c AS (...) DELETE FROM x`. Only the plain `INSERT INTO x VALUES
    (1)` was caught. An allowlist cannot be completed by thinking harder
    about SQL; a denylist can be completed by naming the two statements
    the read path actually issues.

    So: SELECT and EXPLAIN run unlocked, because the read methods are
    deliberately unlocked (see the class docstring on OrderBookStore).
    Everything else must hold the lock, including statements that are not
    writes at all -- PRAGMA, VACUUM, BEGIN, a read CTE. A read added with
    a `WITH` will fail here, which is the wanted direction: a false alarm
    gets looked at, a missed write does not.
    """

    ALLOWED_UNLOCKED = ("select", "explain")

    def __init__(self, store):
        self.store = store
        self.real = store._con
        self.violations: list[str] = []
        store._con = self                      # type: ignore[assignment]

    def _check(self, what: str) -> None:
        if not self.store._lock._is_owned():
            self.violations.append(what)

    def execute(self, sql, *a, **k):
        # .split() with no argument, so any run of whitespace separates --
        # a newline or a tab after the verb is what let `DELETE\n FROM`
        # through when this read .split(" ", 1).
        verb = (sql.lower().split() or [""])[0]
        if verb not in self.ALLOWED_UNLOCKED:
            self._check(f"execute: {sql.strip()[:40]}")
        return self.real.execute(sql, *a, **k)

    def executescript(self, sql, *a, **k):
        self._check("executescript")
        return self.real.executescript(sql, *a, **k)

    def executemany(self, sql, *a, **k):
        self._check(f"executemany: {sql.strip()[:40]}")
        return self.real.executemany(sql, *a, **k)

    def commit(self):
        self._check("commit")
        return self.real.commit()

    def rollback(self):
        return self.real.rollback()

    def close(self):
        return self.real.close()

    def restore(self):
        self.store._con = self.real


# Every method OrderBookStore has, classified. Neither list is the point:
# the point is that their UNION must equal what the class actually
# defines, so a method added later cannot be neither. An earlier version
# drove an explicit list and said in its docstring that "a future method
# without the lock will go red here" -- which was false, and a mutation
# adding exactly that method stayed green, because nothing was watching
# for new names at all.
_WRITERS = {"_write", "_ensure_columns", "insert_snapshot", "prune",
            "drop_legacy_table", "checkpoint", "close"}
_READERS = {"_rows", "_snapshots", "available_dates", "bucketed_snapshots",
            "codes", "earliest_ts", "last_n_snapshots", "latest_snapshot",
            "latest_ts", "missing_server_ts_rate", "query_date",
            "query_snapshots", "snapshot_at_or_before", "snapshot_count"}

# The writers this file drives through the proxy. _write is the guard
# itself and every driven call goes through it; close() ends the
# connection and so cannot be driven mid-suite.
_DRIVEN = _WRITERS - {"_write", "close"}


def _watch_calls(store, names):
    """Wrap `names` on `store` so the test can assert they really ran.

    Comparing _DRIVEN against a literal -- which is what this replaced --
    checks that someone edited two lists to match, not that any method
    was called. Both lists can agree perfectly while the body below
    drives nothing.
    """
    seen: set[str] = set()
    for name in names:
        original = getattr(store, name)

        def wrapper(*a, _n=name, _f=original, **k):
            seen.add(_n)
            return _f(*a, **k)

        setattr(store, name, wrapper)
    return seen


class TestNoWriteEscapesTheLock:
    """Every writer, driven through the proxy -- and the roster checked.

    Two halves, because either alone is weak. Driving the methods proves
    today's writers take the lock; checking the roster is what makes the
    claim survive a method added tomorrow.
    """

    def test_every_method_is_classified(self):
        from feeds.order_book_store import OrderBookStore

        actual = {n for n in vars(OrderBookStore) if not n.startswith("__")}
        known = _WRITERS | _READERS
        assert actual == known, (
            "a method was added or removed without being classified here. "
            f"unclassified={sorted(actual - known)} "
            f"stale={sorted(known - actual)}")

    def test_every_writer_holds_the_lock_when_it_commits(self, store):
        """Drives every writer, and RECORDS that it drove it.

        The recording is not bookkeeping. Without it, deleting any line
        from this body shrinks what the suite proves and nothing goes
        red: that was checked by deleting the prune and
        drop_legacy_table lines, after which this class stayed entirely
        green -- while M6 (prune writing outside the guard) is killed by
        this test and by nothing else.
        """
        _fill(store, 2)
        w = _LockWatch(store)
        seen = _watch_calls(store, _DRIVEN)
        try:
            store.insert_snapshot("US.QQQ", T0 + timedelta(seconds=9),
                                  BIDS, ASKS)
            store.prune(keep=1)
            store.drop_legacy_table()
            store.checkpoint("PASSIVE")
            store._ensure_columns()
        finally:
            w.restore()
        assert w.violations == []
        assert seen == _DRIVEN, (
            f"these writers were never driven: {sorted(_DRIVEN - seen)}")

    def test_the_proxy_can_see_a_violation(self, store):
        """The control. Without it, a proxy whose _check never fired
        would pass the test above however the store behaved.
        """
        w = _LockWatch(store)
        try:
            store._con.execute(
                "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                "VALUES ('X', '2026-12-01 09:30:00', '[]', '[]')")
            store._con.commit()
        finally:
            w.restore()
        assert len(w.violations) == 2

    @pytest.mark.parametrize("sql", [
        "INSERT INTO ob_snapshots (code, ts, bids, asks) VALUES "
        "('X','2026-12-01 09:30:00','[]','[]')",
        "DELETE\n  FROM ob_snapshots WHERE code = 'X'",
        "DELETE\tFROM ob_snapshots WHERE code = 'X'",
        "VACUUM",
        "PRAGMA user_version = 7",
        "PRAGMA wal_checkpoint(PASSIVE)",
        "WITH c AS (SELECT 1) DELETE FROM ob_snapshots WHERE code = 'X'",
    ])
    def test_the_proxy_catches_each_shape_that_once_slipped_past(
            self, store, sql):
        """Six of these seven went through the first version of the proxy.

        It matched the first word of sql.split(" ", 1) against a list of
        write verbs, so a newline or tab after the verb hid it, and
        VACUUM, PRAGMA, COMMIT and a CTE-led DELETE were not verbs it
        knew. Only the plain INSERT was caught. Each one is here by name
        rather than as "some writes": the allowlist was completed twice by
        reasoning and was wrong twice.
        """
        w = _LockWatch(store)
        try:
            store._con.execute(sql)
        finally:
            w.restore()
        assert w.violations, f"slipped past the proxy: {sql!r}"

    @pytest.mark.parametrize("sql", [
        "SELECT COUNT(*) FROM ob_snapshots",
        "  select code from ob_snapshots limit 1",
        "EXPLAIN QUERY PLAN SELECT * FROM ob_snapshots",
    ])
    def test_reads_are_allowed_through_unlocked(self, store, sql):
        """The other control. A proxy that flagged everything would pass
        the test above and make every read method a false alarm -- and
        reads are deliberately unlocked, see OrderBookStore's docstring.
        """
        w = _LockWatch(store)
        try:
            store._con.execute(sql)
        finally:
            w.restore()
        assert w.violations == []


class TestOneThreadAtATime:

    def test_no_other_thread_writes_inside_an_open_transaction(self, store):
        """The race, made deterministic.

        The second thread is launched and released exactly while the first
        holds a write open. Before the lock it would get in, commit, and
        leave the first thread's commit with no transaction to end -- the
        "cannot commit - no transaction is active" in the log. The timed
        wait asserts it does NOT get in; it is a negative, so
        test_the_other_thread_does_get_in_afterwards is its control.
        """
        _fill(store, 2)
        released = threading.Event()
        got_in = threading.Event()
        errors: list[BaseException] = []

        def other():
            released.wait(5)
            try:
                with store._write() as con:
                    con.execute("DELETE FROM ob_snapshots")
                got_in.set()
            except BaseException as exc:        # noqa: BLE001
                errors.append(exc)

        t = threading.Thread(target=other)
        t.start()
        with store._write() as con:
            con.execute(
                "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                "VALUES ('US.QQQ', '2026-12-01 09:40:00', '[]', '[]')")
            released.set()
            assert not got_in.wait(0.4), (
                "a second thread committed inside this transaction")
        t.join(5)
        assert not errors, errors

    def test_the_other_thread_does_get_in_afterwards(self, store):
        """The control for the wait above: the lock must be released, not
        merely held forever."""
        _fill(store, 2)
        got_in = threading.Event()

        def other():
            with store._write() as con:
                con.execute("DELETE FROM ob_snapshots")
            got_in.set()

        with store._write() as con:
            con.execute(
                "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                "VALUES ('US.QQQ', '2026-12-01 09:41:00', '[]', '[]')")
        t = threading.Thread(target=other)
        t.start()
        assert got_in.wait(5), "the lock was never released"
        t.join(5)

    def test_insert_and_prune_interleaved_raise_nothing(self, store):
        """The shape the collector actually runs: the SDK push thread
        inserting while the watchdog prunes, for a while.

        Timing-dependent by nature, so it is a smoke test and not the
        proof -- the deterministic one is above. It is here because it is
        the thing that actually broke, and it reproduced the logged error
        on the unguarded code.
        """
        errors: list[BaseException] = []
        stop = threading.Event()

        def inserter():
            i = 0
            while not stop.is_set():
                try:
                    store.insert_snapshot(
                        "US.QQQ", T0 + timedelta(seconds=i), BIDS, ASKS)
                except BaseException as exc:    # noqa: BLE001
                    errors.append(exc)
                    return
                i += 1

        def pruner():
            # Alternating codes=[...] and codes=None on purpose. The
            # collector only ever passes an explicit list, so the
            # `codes is None` branch -- which runs a SELECT DISTINCT on
            # the shared connection -- had never executed WITH ANOTHER
            # THREAD WRITING, in this file or in production. It is
            # covered functionally by
            # test_no_codes_arg_defaults_to_all in
            # tests/feeds/test_order_book_store.py; what was missing is
            # the contention, which is the only condition under which
            # that branch's lock matters at all.
            n = 0
            while not stop.is_set():
                try:
                    if n % 2:
                        store.prune(keep=20)
                    else:
                        store.prune(keep=20, codes=["US.QQQ"])
                except BaseException as exc:    # noqa: BLE001
                    errors.append(exc)
                    return
                n += 1

        threads = [threading.Thread(target=inserter),
                   threading.Thread(target=pruner)]
        for t in threads:
            t.start()
        threading.Event().wait(1.0)
        stop.set()
        for t in threads:
            t.join(5)
        assert not errors, errors
        assert store.snapshot_count("US.QQQ") > 0

    def test_a_failed_write_rolls_back_and_does_not_hold_the_lock(
            self, store):
        """An exception inside _write must leave the connection clean and
        the lock free, or one bad statement wedges the collector for the
        rest of the session."""
        _fill(store, 2)
        before = store.snapshot_count("US.QQQ")
        with pytest.raises(sqlite3.OperationalError):
            with store._write() as con:
                con.execute(
                    "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                    "VALUES ('US.QQQ', '2026-12-01 09:42:00', '[]', '[]')")
                con.execute("INSERT INTO no_such_table VALUES (1)")
        assert store.snapshot_count("US.QQQ") == before
        assert not store._lock._is_owned()
        assert store._lock.acquire(blocking=False)
        store._lock.release()


class TestAnInsertIsVisibleToOtherConnections:
    """The quiet half of bug 1, which no error message reports.

    A reader on its own connection cannot see an uncommitted insert. If
    an insert is swept into a long DELETE, the heatmap draws nothing new
    until that DELETE commits.
    """

    def test_a_committed_insert_is_immediately_visible(self, db, store):
        _fill(store, 2)
        reader = OrderBookStore(db, read_only=True)
        try:
            before = reader.snapshot_count("US.QQQ")
            store.insert_snapshot("US.QQQ", T0 + timedelta(seconds=30),
                                  BIDS, ASKS)
            assert reader.snapshot_count("US.QQQ") == before + 1
        finally:
            reader.close()

    def test_an_uncommitted_write_is_not_visible(self, db, store):
        """The control: proves the assertion above can fail, so that a
        store which never committed would be caught."""
        _fill(store, 2)
        reader = OrderBookStore(db, read_only=True)
        try:
            before = reader.snapshot_count("US.QQQ")
            with store._lock:
                store._con.execute(
                    "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                    "VALUES ('US.QQQ', '2026-12-01 09:50:00', '[]', '[]')")
                assert reader.snapshot_count("US.QQQ") == before
                store._con.rollback()
        finally:
            reader.close()


class TestCheckpoint:

    def test_it_returns_sqlite_s_three_counters(self, store):
        _fill(store, 3)
        out = store.checkpoint("PASSIVE")
        assert isinstance(out, tuple) and len(out) == 3
        assert all(isinstance(x, int) for x in out)

    def test_an_unknown_mode_is_refused_before_it_reaches_sql(self, store):
        """The mode is interpolated into the PRAGMA, so it must not be
        taken from anywhere unchecked."""
        with pytest.raises(ValueError):
            store.checkpoint("PASSIVE); DROP TABLE ob_snapshots --")

    def test_the_collector_goes_through_it(self):
        """The call site. The watchdog thread used to run the PRAGMA on
        store._con directly, which is how it touched the connection with
        no lock at all -- so the guard is worth nothing if that line
        comes back.
        """
        import pathlib
        # Anchored on this file, not the working directory: a cwd-relative
        # path makes the test pass or fail on where pytest was started,
        # which is not a property of the collector.
        src = (pathlib.Path(__file__).resolve().parents[2]
               / "analysis" / "order_book_collector.py").read_text(
            encoding="utf-8")
        assert "store.checkpoint(" in src
        # Comments stripped first. The first version of this matched the
        # raw text and failed on the comment at the call site that names
        # the old line to say why it is gone -- a check that punishes
        # documenting the hazard is a check nobody keeps.
        code = "\n".join(ln.split("#", 1)[0] for ln in src.splitlines())
        assert "store._con" not in code, (
            "the collector is reaching past the lock again")


class TestThreeThingsNoMutationCouldReach:
    """Each of these was a mutation that lived, or lived for the wrong
    reason, in the run that audited this patch."""

    def test_a_keyboard_interrupt_inside_a_write_still_rolls_back(
            self, store):
        """Pins `except BaseException`, not `except Exception`.

        Narrowing it survived the mutation run: nothing raised a
        BaseException that was not an Exception, so the two spellings
        were indistinguishable. They are not indistinguishable in the
        collector, which is a console process stopped with Ctrl-C -- and
        Ctrl-C during prune's DELETE is exactly when leaving the
        transaction open matters, because the next run opens the same
        file and inherits it.
        """
        _fill(store, 2)
        before = store.snapshot_count("US.QQQ")
        with pytest.raises(KeyboardInterrupt):
            with store._write() as con:
                con.execute(
                    "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                    "VALUES ('US.QQQ', '2026-12-01 09:43:00', '[]', '[]')")
                raise KeyboardInterrupt
        assert store.snapshot_count("US.QQQ") == before
        assert not store._con.in_transaction
        assert not store._lock._is_owned()

    def test_a_failing_commit_still_rolls_back(self, store):
        """Pins the commit INSIDE the try -- the one real bug the audit
        found, which nothing was testing.

        With `self._con.commit()` after the except block instead of in
        the try, a commit that raises skips the rollback entirely and
        returns with the transaction still open. The next writer then
        inherits it, which is the exact shape _write() exists to make
        unwriteable. The mutation moving that line back out survived the
        first run of the mutation set with every test green.
        """
        _fill(store, 2)
        real = store._con

        class _CommitBomb:
            def __init__(self, inner):
                self.inner = inner
                self.rolled_back = False

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def commit(self):
                raise sqlite3.OperationalError("disk I/O error")

            def rollback(self):
                self.rolled_back = True
                return self.inner.rollback()

        bomb = _CommitBomb(real)
        store._con = bomb                  # type: ignore[assignment]
        try:
            with pytest.raises(sqlite3.OperationalError):
                with store._write() as con:
                    con.execute(
                        "INSERT INTO ob_snapshots (code, ts, bids, asks) "
                        "VALUES ('US.QQQ', '2026-12-01 09:44:00', '[]', '[]')")
        finally:
            store._con = real

        assert bomb.rolled_back, (
            "the commit raised and nothing rolled back -- the write is "
            "still open on the connection")
        assert not real.in_transaction
        assert not store._lock._is_owned()

    def test_the_commit_bomb_is_otherwise_harmless(self, store):
        """The control. If __getattr__ were broken the test above would
        raise for a reason that has nothing to do with the commit."""
        _fill(store, 1)
        real = store._con

        class _Passthrough:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return getattr(self.inner, name)

        store._con = _Passthrough(real)    # type: ignore[assignment]
        try:
            store.insert_snapshot("US.QQQ", T0 + timedelta(seconds=44),
                                  BIDS, ASKS)
        finally:
            store._con = real
        assert store.snapshot_count("US.QQQ") == 2

    def test_prune_is_reentrant_and_returns(self, store):
        """Exercises the reentrant path. It does NOT pin RLock.

        That claim was made here and is retracted. The thread and the
        10 s join were supposed to turn the RLock->Lock deadlock into a
        named failure; they do not, for two reasons found by running it.
        The deadlocked daemon thread holds the lock for ever, so the
        fixture's own teardown -- store.close(), now also under the lock
        -- blocks too, and the red never gets out. And this is not even
        the first prune() in the file: test_every_writer_holds_the_lock
        calls it on the MAIN thread and hangs there first.

        The mutation run agrees: X3 (RLock -> Lock) is recorded as
        "KILLED (0 test(s)) -- HUNG, tree killed after 180s". Zero tests
        failed. RLock is pinned by a hang, which a mutation harness can
        detect and a test runner cannot. Anyone tightening this should
        give the suite a faulthandler timeout rather than believe this
        docstring's first version.

        What the test is still good for: prune() does return, which is
        what breaks if the nesting is rearranged into something that
        self-deadlocks on a reentrant lock too.
        """
        _fill(store, 4)
        out = {}

        def run():
            out["deleted"] = store.prune(keep=1)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive(), (
            "prune() did not return in 10s -- the lock is not reentrant, "
            "so prune's outer hold deadlocks against _write()'s")
        assert out["deleted"] == 3

    def test_a_fresh_database_is_in_wal_mode(self, tmp_path):
        """Nothing in tests/ asserted this before, and WAL is what the
        whole read-side argument rests on: under a rollback journal,
        writers DO block readers, and OrderBookStore's docstring stops
        being true.

        This pins the OUTCOME and deliberately not a mechanism. The
        mechanism was guessed twice and written into the source once:
        "executescript's implicit COMMIT is what saves the PRAGMA" is
        false -- measured, no transaction is open at that point at all.
        A test that asserted the mechanism would have had to be rewritten
        when the explanation changed; this one would not, and it is the
        silent failure that matters here anyway.
        """
        from feeds.order_book_store import OrderBookStore

        with OrderBookStore(tmp_path / "fresh.db") as s:
            mode = s._con.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal", f"journal_mode is {mode!r}, not wal"
