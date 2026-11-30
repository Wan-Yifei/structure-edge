"""The collector watchdog runs on the Tk main thread, so it must be cheap
-- and it must still be able to tell a dead collector from a live one.

2026-11-29, overnight: the scheduler window came up "not responding" and
stayed that way. py-spy on the frozen process put the main thread here:

    latest_ts            (feeds/order_book_store.py)
    _ob_db_stale_minutes (analysis/scheduler.py)
    _watchdog_collectors (analysis/scheduler.py)
    _tick                (analysis/scheduler.py)
    mainloop             (tkinter)

`SELECT MAX(ts) FROM ob_snapshots`, no code in the predicate, on
2,745,567 rows and 7.6 GB, every 15 scheduler ticks, on the thread that
paints the UI. Measured on the real databases:

    SELECT MAX(ts)                ~60 s cold, 320-347 ms warm
    SELECT MAX(ts) WHERE code=?        0.01-0.5 ms
    open + two seeks + close           0.6-6.6 ms

The index is (code, ts), so a maximum over ts with no code cannot seek.
Cold is the case that bites: the page cache is empty right after launch,
which is when the freeze was seen. (One observation, on a 7200 rpm
spinning disk with 31.8 GB of RAM in the box -- "about a minute", not a
precise number.)

TWO FIXES WERE TRIED AND ONLY THE SECOND SURVIVED REVIEW. The first
followed the tick side, which had already moved to the WAL file's mtime,
and extended that to both. mtime is 0.0069 ms and it survives the obvious
false positives -- but order_book_collector prunes on every watchdog tick
whether or not a snapshot arrived, and a prune that deletes rows commits
and dirties the WAL. In the 2026-11-29 log the OB collector logged 38
`NO DATA ... reconnecting` warnings while pruning ~5 times an hour for
ten hours: a write every ~12 minutes against a 15-minute threshold. The
mtime ruler would have switched the OB zombie check off in exactly the
case it exists for. So both sides now ask the data, per code.

WHAT THESE TESTS AIM AT. An earlier version of this file tested only the
helper and the two wrappers. Six mutations at the CALL SITES -- reverting
either `% 15` branch, passing the wrong key or threshold, and deleting
the `_launched_at` write in a launcher -- all survived 369 scheduler
tests. The last of those silently disables zombie detection altogether.
TestTheWatchdogItself and TestTheLaunchersRecordABirth exist for that
layer.
"""
from __future__ import annotations

import pathlib
import sqlite3
import sys
import time
from datetime import datetime, timedelta

import pytest

ROOT = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

import analysis.scheduler as sched                               # noqa: E402
from analysis.scheduler import SchedulerApp                      # noqa: E402

#: Both wrappers, because the defect lives in a wrapper every time. Each
#: test that could be aimed at the helper is parametrized over these
#: instead -- a draft that called the helper passed with the bug mutated
#: back in, and a later mutation (a wrapper turning None into 0.0) slipped
#: through the same gap in a different class.
WRAPPERS = ["_ob_db_stale_minutes", "_tick_db_stale_minutes"]
DBS = {"_ob_db_stale_minutes": ("order_book.db", "ob_snapshots"),
       "_tick_db_stale_minutes": ("ticks.db", "ticks")}

CODES = ["US.QQQ", "US.SOXL"]


class _WatchdogScannedEverything(BaseException):
    """Sentinel for "the watchdog ran a query with no code to seek on".

    BaseException, NOT Exception, and that is the whole point.
    _db_stale_minutes swallows `except Exception`, so an AssertionError
    raised inside it is caught and turned into a return of None. A test
    that then asserts "is not None" still fails, but for the wrong
    reason, and a mutant that returns something non-None after swallowing
    the sentinel passes.
    """


def _make_db(path: pathlib.Path, table: str, rows) -> None:
    """A real database, because the thing under test is a real query.

    *rows* is an iterable of (code, datetime).
    """
    con = sqlite3.connect(str(path))
    con.execute(f"CREATE TABLE {table} (code TEXT, ts TEXT)")
    con.execute(f"CREATE INDEX idx ON {table} (code, ts)")
    con.executemany(f"INSERT INTO {table} VALUES (?, ?)",
                    [(c, t.isoformat(sep=" ")) for c, t in rows])
    con.commit()
    con.close()


def _call(which, codes=CODES):
    app = object.__new__(SchedulerApp)
    app.cfg = {"targets": list(codes)}
    return getattr(SchedulerApp, which)(app)


@pytest.fixture
def db_dir(monkeypatch, tmp_path):
    """Point _db_stale_minutes at a temp directory.

    It resolves `db/` relative to analysis/scheduler.py, so the directory
    is faked by moving the module's idea of its own location.
    """
    fake_analysis = tmp_path / "analysis"
    fake_analysis.mkdir()
    (tmp_path / "db").mkdir()
    monkeypatch.setattr(sched, "__file__", str(fake_analysis / "scheduler.py"))
    return tmp_path / "db"


class TestItNeverScansTheWholeIndex:
    """The property that was violated. Everything else here is detail."""

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_every_query_names_a_code(self, db_dir, monkeypatch, which):
        """A SELECT MAX without `code` in it is the bug, whatever it returns.

        Asserting on elapsed time instead would pass on a warm cache,
        which is precisely the condition under which nobody noticed this
        for as long as it existed.
        """
        name, table = DBS[which]
        _make_db(db_dir / name, table, [("US.QQQ", datetime.now())])

        seen = []
        real_connect = sqlite3.connect

        class _Spy:
            def __init__(self, con):
                self._con = con

            def execute(self, sql, *a, **kw):
                seen.append(sql)
                upper = sql.upper()
                if "MAX(" in upper and "CODE = ?" not in upper:
                    raise _WatchdogScannedEverything(
                        f"global maximum on the Tk main thread: {sql!r} -- "
                        "the index is (code, ts) and this takes ~60 s cold")
                return self._con.execute(sql, *a, **kw)

            def close(self):
                self._con.close()

        monkeypatch.setattr(sqlite3, "connect",
                            lambda *a, **kw: _Spy(real_connect(*a, **kw)))
        _call(which)
        assert any("MAX(" in s.upper() for s in seen), (
            "no query was made at all; this test would then pass on an "
            "implementation that cannot detect a zombie")

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_the_store_wrapper_is_not_used(self, db_dir, monkeypatch, which):
        """OrderBookStore.latest_ts() with no code is the original defect,
        and its own docstring now says not to call it that way."""
        import feeds.order_book_store as obs

        def _explode(*a, **kw):
            raise _WatchdogScannedEverything(
                "the watchdog opened the order book store")

        monkeypatch.setattr(obs, "OrderBookStore", _explode)
        name, table = DBS[which]
        _make_db(db_dir / name, table, [("US.QQQ", datetime.now())])
        assert _call(which) is not None

    def test_it_is_fast_enough_to_run_on_a_paint_thread(self, db_dir):
        """Against a real database with a real index, on a warm cache.

        It cannot reproduce the cold-cache freeze -- Windows will not
        drop the page cache without a reboot -- so what it rules out is a
        design that is slow for some other reason: a scan, a sleep, a
        retry loop. The real measurement that justifies the fix is in
        _db_stale_minutes' docstring.
        """
        _make_db(db_dir / "order_book.db", "ob_snapshots",
                 [(c, datetime.now()) for c in CODES for _ in range(500)])
        t0 = time.perf_counter()
        for _ in range(50):
            _call("_ob_db_stale_minutes")
        per_call_ms = (time.perf_counter() - t0) * 1000 / 50
        assert per_call_ms < 20.0, f"{per_call_ms:.2f} ms per call"


class TestBothCollectorsAreAskedTheSameWay:
    """They drifted apart once and the UI froze. One function now, and a
    test that notices if a second implementation reappears."""

    def test_the_two_wrappers_are_the_same_code(self):
        """Bytecode, not source text.

        The previous version of this test read the source and asserted
        `"_db_stale_minutes(" in body`. That can never fail: the string
        `"_ob_db_stale_minutes("` CONTAINS `"_db_stale_minutes("`, so the
        wrapper's own `def` line satisfied it. Feeding it the pre-fix
        source -- the version that opened the store -- returns True for
        both wrappers. It was the only assertion in the file guarding
        against the two implementations diverging again, and it had zero
        power.

        Comparing code objects has power: any body a wrapper grows of its
        own changes co_code, and the only difference permitted between
        them is which database they name.
        """
        ob = SchedulerApp._ob_db_stale_minutes.__code__
        tick = SchedulerApp._tick_db_stale_minutes.__code__
        assert ob.co_code == tick.co_code, (
            "the two wrappers no longer run identical instructions; one "
            "has grown a body of its own, which is how the freeze got in")
        differing = set(ob.co_consts) ^ set(tick.co_consts)
        assert differing == {"order_book.db", "ticks.db"}, differing

    def test_each_wrapper_reads_its_own_database(self, db_dir):
        """DIFFERENT ages, on purpose.

        Writing both databases in the same instant and asserting the two
        answers match proves nothing: it is true of an implementation
        that reads the same file twice. Measured -- a mutant pointing the
        order-book wrapper at ticks.db survived the whole file.
        """
        now = datetime.now()
        _make_db(db_dir / "order_book.db", "ob_snapshots",
                 [("US.QQQ", now - timedelta(minutes=30))])
        _make_db(db_dir / "ticks.db", "ticks",
                 [("US.QQQ", now - timedelta(minutes=10))])

        ob = _call("_ob_db_stale_minutes")
        tick = _call("_tick_db_stale_minutes")
        assert ob is not None and tick is not None
        assert 29 < ob < 31, f"order book wrapper read {ob:.1f} min"
        assert 9 < tick < 11, f"tick wrapper read {tick:.1f} min"

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_the_codes_come_from_the_config(self, db_dir, which):
        """A wrapper with a hardcoded code list would answer about a
        symbol the user is no longer collecting."""
        name, table = DBS[which]
        now = datetime.now()
        _make_db(db_dir / name, table,
                 [("US.IWM", now), ("US.QQQ", now - timedelta(minutes=40))])
        assert 39 < _call(which, codes=["US.QQQ"]) < 41
        assert _call(which, codes=["US.IWM"]) < 1


class TestWhatTheNumberMeans:

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_a_missing_database_is_unknown_not_fresh(self, db_dir, which):
        """None, not 0. Zero reads as "written just now", and the
        watchdog would keep a dead collector alive for ever."""
        assert _call(which) is None

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_a_code_that_never_traded_is_unknown(self, db_dir, which):
        """SPY on its first morning has no rows at all. That is not
        evidence the collector is dead, so it must not read as stale."""
        name, table = DBS[which]
        _make_db(db_dir / name, table, [])
        assert _call(which, codes=["US.SPY"]) is None

    @pytest.mark.parametrize("which", WRAPPERS)
    def test_no_configured_codes_is_unknown(self, db_dir, which):
        name, table = DBS[which]
        _make_db(db_dir / name, table, [("US.QQQ", datetime.now())])
        assert _call(which, codes=[]) is None

    def test_the_newest_code_wins(self, db_dir):
        """One live symbol is enough to prove the collector is writing;
        a quiet second symbol must not drag the answer to stale.

        THE STALE CODE IS FIRST IN THE LIST, deliberately. With the fresh
        one first, an implementation that keeps whichever code it saw
        first instead of the maximum gives the same answer, and a mutant
        doing exactly that survived this file.
        """
        now = datetime.now()
        _make_db(db_dir / "ticks.db", "ticks",
                 [("US.SOXL", now - timedelta(hours=20)),
                  ("US.QQQ", now - timedelta(minutes=2))])
        stale = _call("_tick_db_stale_minutes",
                      codes=["US.SOXL", "US.QQQ"])
        assert stale is not None and stale < 3, (
            f"{stale:.1f} min -- the first code in the list was kept "
            "instead of the newest")

    def test_an_old_write_reads_as_old(self, db_dir):
        _make_db(db_dir / "ticks.db", "ticks",
                 [("US.QQQ", datetime.now() - timedelta(minutes=20))])
        stale = _call("_tick_db_stale_minutes")
        assert stale is not None and 19 < stale < 21, stale

    def test_a_damaged_database_is_unknown(self, db_dir):
        """Not a crash on the UI thread, and not a restart either."""
        (db_dir / "ticks.db").write_bytes(b"not a database")
        assert _call("_tick_db_stale_minutes") is None


class TestAYoungCollectorIsNotAZombie:
    """1,481 tick-collector restarts on 2026-11-29, 10:26:56 to 19:58:08,
    about one every fifteen seconds.

    The scheduler started at 10:26:42 on a Sunday morning and
    session_status answered `[REGULAR] Session ACTIVE`, so collectors
    were launched. No US equity trades on a Sunday morning, so ticks.db
    still held Friday's newest row and the watchdog read 877 minutes,
    rising to 1,448 by evening. That age belongs to the DATA, not to the
    process just started; comparing them restarts a fifteen-second-old
    collector for something that happened two days ago, and the
    replacement reads the same number fifteen seconds later.

    Raising the threshold cannot fix it -- the figure reached 1,448.
    """

    @staticmethod
    def _app(up_seconds=None, key="tick"):
        app = object.__new__(SchedulerApp)
        app._launched_at = {}
        if up_seconds is not None:
            import time as _t
            app._launched_at[key] = _t.monotonic() - up_seconds
        return app

    def test_a_just_started_collector_is_spared(self):
        app = self._app(up_seconds=15)
        assert SchedulerApp._zombie_suspect(app, "tick", 1446.0, 30) is False, (
            "a collector fifteen seconds old was blamed for 1,446 minutes "
            "of silence -- this is the 2026-11-29 restart loop")

    def test_one_that_has_been_up_past_the_threshold_is_not(self):
        app = self._app(up_seconds=45 * 60)
        assert SchedulerApp._zombie_suspect(app, "tick", 1446.0, 30) is True

    def test_the_boundary_is_the_threshold_itself(self):
        """Just under must be spared, just over must not. A condition that
        only fired far from the boundary would slow the loop down by an
        arbitrary amount rather than by one threshold per restart."""
        assert SchedulerApp._zombie_suspect(
            self._app(up_seconds=29.5 * 60), "tick", 999.0, 30) is False
        assert SchedulerApp._zombie_suspect(
            self._app(up_seconds=30.5 * 60), "tick", 999.0, 30) is True

    def test_each_collector_uses_its_own_birth(self):
        """The OB collector restarting must not make the tick collector
        look young, or the other way round."""
        app = self._app(up_seconds=45 * 60, key="ob")
        assert SchedulerApp._zombie_suspect(app, "ob", 99.0, 15) is True
        assert SchedulerApp._zombie_suspect(app, "tick", 99.0, 30) is False

    def test_a_collector_we_never_started_is_left_alone(self):
        """No birth recorded means the stale figure describes somebody
        else's process. Restarting on it is a guess."""
        assert SchedulerApp._zombie_suspect(
            self._app(), "tick", 1446.0, 30) is False

    def test_an_unknown_staleness_is_not_a_zombie(self):
        """None means the data could not be read -- unknown, which must
        not share a branch with "healthy" OR with "dead"."""
        assert SchedulerApp._zombie_suspect(
            self._app(up_seconds=10 * 3600), "tick", None, 30) is False

    def test_a_fresh_write_is_not_a_zombie_however_old_the_process(self):
        assert SchedulerApp._zombie_suspect(
            self._app(up_seconds=10 * 3600), "tick", 1.0, 30) is False


# ── The call sites ────────────────────────────────────────────────────────
#
# Everything above tests two functions in isolation. Six mutations at the
# layer below -- where those functions are actually wired in -- survived
# the whole scheduler suite before these existed.

class _FakeProc:
    """Alive, and never reaped."""

    def __init__(self):
        self.pid = 4242

    def poll(self):
        return None

    def terminate(self):
        pass


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture
def watchdog_app(monkeypatch):
    """A SchedulerApp wired for _watchdog_collectors and nothing else.

    `app.tk` must exist: SchedulerApp inherits tk.Misc.__getattr__, which
    forwards unknown attributes to self.tk, so `getattr(self,
    "_tick_stale_ticks", 0)` recurses for ever on a bare instance.
    """
    clock = _Clock()
    monkeypatch.setattr(sched.time_mod, "monotonic", clock.monotonic)
    monkeypatch.setattr(sched, "session_status", lambda cfg, s, et: "ACTIVE")

    app = object.__new__(SchedulerApp)
    app.tk = object()
    app.cfg = {"targets": CODES, "order_book_enabled": False}
    app._launched_at = {}
    app._relaunch_tries = {}
    app._relaunch_wait = {}
    app._proc = _FakeProc()
    app._ob_proc = None
    app.restarts = []
    app.logged = []
    app._log = lambda msg: app.logged.append(msg)
    app._died_young = lambda key: False
    app._tick_db_stale_minutes = lambda: 1446.0   # permanently stale
    app._ob_db_stale_minutes = lambda: 1446.0

    def _launch_tick():
        app.restarts.append(clock.t)
        app._proc = _FakeProc()
        app._launched_at["tick"] = clock.monotonic()

    app._launch_tick = _launch_tick
    app._launch_ob = lambda: None
    app.clock = clock
    return app


class TestTheWatchdogItself:
    """Drive the real _watchdog_collectors, not the helpers it calls."""

    @staticmethod
    def _run(app, hours, step_seconds=1.0):
        et = datetime(2026, 11, 29, 10, 26)
        app._launched_at["tick"] = app.clock.monotonic()
        for _ in range(int(hours * 3600 / step_seconds)):
            app.clock.advance(step_seconds)
            SchedulerApp._watchdog_collectors(app, et)
        return app.restarts

    def test_a_permanently_stale_database_no_longer_loops(self, watchdog_app):
        """The number the fix is worth, measured through the real branch.

        Before the uptime condition this produced a restart every ~15
        seconds for as long as the scheduler ran: 1,481 of them on
        2026-11-29. The condition does not stop the loop, it rate-limits
        it to one per threshold, and this pins that rate.
        """
        restarts = self._run(watchdog_app, hours=10)
        assert 18 <= len(restarts) <= 21, (
            f"{len(restarts)} restarts in 10 h; expected ~20, one per "
            "30-minute threshold")
        gaps = [b - a for a, b in zip(restarts, restarts[1:])]
        assert gaps, "need at least two restarts to measure a gap"
        assert min(gaps) >= 30 * 60, (
            f"shortest gap {min(gaps):.0f}s -- the brake does not hold")

    def test_the_first_restart_waits_out_the_threshold(self, watchdog_app):
        """The 2026-11-29 shape exactly: launch, then an immediately
        stale database. Nothing may happen for 30 minutes."""
        self._run(watchdog_app, hours=0.45)      # 27 minutes
        assert watchdog_app.restarts == [], (
            "restarted a collector younger than the threshold")

    def test_a_live_collector_is_never_restarted(self, watchdog_app):
        watchdog_app._tick_db_stale_minutes = lambda: 0.5
        assert self._run(watchdog_app, hours=10) == []

    def test_an_unreadable_database_causes_no_restart(self, watchdog_app):
        """None is unknown. Acting on it would restart a healthy
        collector whenever the disk hiccupped."""
        watchdog_app._tick_db_stale_minutes = lambda: None
        assert self._run(watchdog_app, hours=10) == []

    def test_the_threshold_is_thirty_minutes_not_zero(self, watchdog_app):
        """A mutant passing 0 as the threshold restores the old rate
        while keeping the new call shape."""
        watchdog_app._tick_db_stale_minutes = lambda: 1.0
        assert self._run(watchdog_app, hours=2) == [], (
            "a one-minute-old write triggered a restart; the tick "
            "threshold is 30 minutes")

    def test_losing_the_birth_record_does_not_reopen_the_loop(
            self, watchdog_app):
        """If a launcher ever stops writing _launched_at, this is what
        the watchdog must do: nothing. Deleting that line silently turns
        zombie detection off instead, and 369 tests stayed green."""
        def _launch_without_birth():
            watchdog_app.restarts.append(watchdog_app.clock.t)
            watchdog_app._proc = _FakeProc()

        watchdog_app._launch_tick = _launch_without_birth
        et = datetime(2026, 11, 29, 10, 26)
        for _ in range(3600):
            watchdog_app.clock.advance(1.0)
            SchedulerApp._watchdog_collectors(watchdog_app, et)
        assert watchdog_app.restarts == []

    def test_a_young_order_book_collector_is_spared_too(self, watchdog_app):
        """The same guarantee as the tick branch, asserted separately.

        The two branches are near-copies, and a mutant reverting only the
        OB one to `stale is not None and stale > 15` passed every other
        test here: every OB case in this file happened to use a collector
        already past its threshold, where both conditions agree.
        """
        app = watchdog_app
        app.cfg["order_book_enabled"] = True
        app._ob_proc = _FakeProc()
        ob_restarts = []
        app._launch_ob = lambda: ob_restarts.append(app.clock.t)
        app._launched_at["ob"] = app.clock.monotonic()   # just started

        et = datetime(2026, 11, 29, 10, 26)
        for _ in range(12 * 60):      # 12 minutes, inside the 15 threshold
            app.clock.advance(1.0)
            SchedulerApp._watchdog_collectors(app, et)

        assert ob_restarts == [], (
            "restarted an OB collector younger than its own threshold")

    def test_the_order_book_branch_uses_its_own_key_and_threshold(
            self, watchdog_app):
        """A mutant passing "tick" or 30 in the OB branch survived every
        other test in this file: the two branches look alike enough that
        only a case where they must differ can tell them apart.

        Here the OB collector has been up 20 minutes and the tick
        collector 2. That is past the OB threshold (15) and short of the
        tick one (30), so exactly one restart may happen.
        """
        app = watchdog_app
        app.cfg["order_book_enabled"] = True
        app._ob_proc = _FakeProc()
        ob_restarts = []
        app._launch_ob = lambda: ob_restarts.append(app.clock.t)
        app._launched_at["ob"] = app.clock.monotonic() - 20 * 60
        app._launched_at["tick"] = app.clock.monotonic() - 2 * 60

        et = datetime(2026, 11, 29, 10, 26)
        for _ in range(20):
            app.clock.advance(1.0)
            SchedulerApp._watchdog_collectors(app, et)

        assert len(ob_restarts) == 1, (
            f"{len(ob_restarts)} OB restarts; a 20-minute-old OB collector "
            "with a stale database is past its 15-minute threshold")
        assert app.restarts == [], (
            "the tick collector is 2 minutes old and its threshold is 30")


class TestTheLaunchersRecordABirth:
    """_zombie_suspect and _died_young both read _launched_at. Deleting
    the write in a launcher disables both, silently, with every other
    test still passing.

    BY CALLING THE LAUNCHER, not by reading the source for the line. A
    first draft asserted on the text of scheduler.py, which looks like
    the same check and is not: it reads the file on disk, so a mutation
    harness that exec's a modified source never reaches it, and so does
    anything else that changes behaviour without changing that line.
    """

    @pytest.fixture
    def launcher_app(self, monkeypatch):
        spawned = []

        class _Popen:
            def __init__(self, *a, **kw):
                self.pid = 777
                spawned.append(a)

            def poll(self):
                return None

        monkeypatch.setattr(sched.subprocess, "Popen", _Popen)
        monkeypatch.setattr(sched, "_kill_with_me", lambda pid: None)
        monkeypatch.setattr(sched.threading, "Thread",
                            lambda *a, **kw: type("T", (), {"start": lambda s: None})())

        app = object.__new__(SchedulerApp)
        app.tk = object()
        app.cfg = {"order_book_enabled": True}
        app._launched_at = {}
        app._proc = None
        app._ob_proc = None
        app._log = lambda msg: None
        app._tail_proc = lambda: None
        app._tail_ob_proc = lambda: None
        app.timeout_var = type("V", (), {"get": lambda s: "10"})()
        return app

    @pytest.mark.parametrize("fn,key", [("_launch_tick", "tick"),
                                        ("_launch_ob", "ob")])
    def test_the_launcher_records_a_birth(self, launcher_app, fn, key):
        before = time.monotonic()
        getattr(SchedulerApp, fn)(launcher_app)
        assert key in launcher_app._launched_at, (
            f"{fn} spawned a process without recording a birth; "
            "_zombie_suspect and _died_young both silently stop working")
        assert launcher_app._launched_at[key] >= before
