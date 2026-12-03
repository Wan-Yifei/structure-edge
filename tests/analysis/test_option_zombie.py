"""The scheduler restarts an option collector that is alive and storing nothing.

What happened: on 2026-12-02 the SPY collector lost its connection at
13:05:53, failed to reconnect at 13:06:19, and then stayed up -- writing
nothing -- until the window closed at 16:25. The scheduler only ever asked
`poll()`, which says "running", so it logged nothing about it for three
hours and nineteen minutes. The stock collectors have a no-writes restart;
the option path had none.

The ruler is PROGRESS, not age: did the newest stored print move between two
looks. Age would be wrong here because option_ticks.ts is exchange time, so
a collector that is merely behind would read as stale and be restarted,
throwing its backlog away. One test below exists for exactly that.

Built from stubs, as the other supervision tests are: a real SchedulerApp
opens a Tk window, a tray icon and an OpenD connection.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import analysis.scheduler as mod
from feeds.option_tick_store import OptionTickStore

ET = ZoneInfo("America/New_York")
ORDINARY = "2026-11-25"
HALF_SESSION = "2026-11-27"        # closes 13:00


class _Proc:
    def __init__(self, pid):
        self.pid = pid
        self.returncode = None

    def poll(self):
        return None                 # alive, which is the whole problem


class _Clock:
    """time.monotonic(), advanced by hand."""

    def __init__(self):
        self.now = 10_000.0

    def __call__(self):
        return self.now


class _App:
    """Enough of the app for the alive branch of _check_option_window."""

    def __init__(self, codes=("US.QQQ",)):
        self.cfg = {"option_window": {"enabled": True, "start": "07:30",
                                      "end": "16:25", "codes": list(codes)}}
        self._DEFAULT_OPTION = mod.SchedulerApp._DEFAULT_OPTION
        self._POST_CLOSE_PAD_MIN = mod.SchedulerApp._POST_CLOSE_PAD_MIN
        self._collector_running = True
        self._opt_procs: dict = {}
        self._launched_at: dict = {}
        self.opt_status_lbl = None
        self.launches: list[str] = []
        self.kills: list[str] = []
        self.logged: list[str] = []
        # What the tape reader answers, per underlying. A callable so a test
        # can make it move.
        self.tape: dict = {}
        self.sessions_asked: set = set()
        self.launch_times: list[float] = []

    # Real implementations: they are the subject.
    _option_codes = staticmethod(mod.SchedulerApp._option_codes)
    _hhmm = staticmethod(mod.SchedulerApp._hhmm)
    _option_window_active = mod.SchedulerApp._option_window_active
    _collector_backoff_ok = mod.SchedulerApp._collector_backoff_ok
    _died_young = mod.SchedulerApp._died_young
    _collector_failed = mod.SchedulerApp._collector_failed
    _collector_started = mod.SchedulerApp._collector_started
    _check_opt_zombie = mod.SchedulerApp._check_opt_zombie
    _opt_stale_minutes = mod.SchedulerApp._opt_stale_minutes
    _opt_prints_expected = staticmethod(mod.SchedulerApp._opt_prints_expected)
    _zombie_suspect = mod.SchedulerApp._zombie_suspect

    _opt_unknown = mod.SchedulerApp._opt_unknown

    def _opt_newest_detail(self, session, underlying):
        self.sessions_asked.add(session)
        answer = self.tape.get(underlying)
        answer = answer() if callable(answer) else answer
        return answer, ("stubbed unknown" if answer is None else "")

    def _launch_opt(self, code):
        self.launches.append(code)
        self.launch_times.append(mod.time_mod.monotonic())
        self._opt_procs[code] = _Proc(100 + len(self.launches))
        self._launched_at[f"opt:{code}"] = mod.time_mod.monotonic()

    def _kill_opt(self, codes=None):
        for c in (list(codes) if codes is not None else list(self._opt_procs)):
            if self._opt_procs.pop(c, None) is not None:
                self.kills.append(c)

    def _log(self, msg):
        self.logged.append(msg)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(mod.time_mod, "monotonic", c)
    return c


def _run(app, clock, day, start, minutes):
    """Tick once a second for *minutes*, as the scheduler does."""
    et = datetime.strptime(f"{day} {start}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
    for _ in range(int(minutes * 60)):
        mod.SchedulerApp._check_option_window(app, et)
        clock.now += 1.0
        et += timedelta(seconds=1)


def _started(app, clock, code="US.QQQ", up_minutes=60.0):
    """A collector that has already been up for *up_minutes*."""
    app._opt_procs[code] = _Proc(1)
    app._launched_at[f"opt:{code}"] = clock.now - up_minutes * 60


class TestASilentCollectorIsRestarted:

    def test_a_frozen_tape_gets_the_collector_restarted(self, clock):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "2026-11-25 10:00:00.000"      # never moves
        _run(app, clock, ORDINARY, "10:00", mod._OPT_ZOMBIE_MIN + 2)
        assert app.kills == ["US.QQQ"], app.logged
        assert app.launches == ["US.QQQ"], app.logged
        assert any("zombie" in l and "US.QQQ" in l for l in app.logged)

    def test_a_session_with_no_print_at_all_counts_as_silent(self, clock):
        """"" is "nothing stored yet", which after the threshold is the
        same failure seen from its first minute."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = ""
        _run(app, clock, ORDINARY, "10:00", mod._OPT_ZOMBIE_MIN + 2)
        assert app.launches == ["US.QQQ"], app.logged

    def test_it_is_not_restarted_before_the_threshold(self, clock):
        """The control for the test above: without it, a check that fires
        on the first look would pass too."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "2026-11-25 10:00:00.000"
        _run(app, clock, ORDINARY, "10:00", mod._OPT_ZOMBIE_MIN - 1)
        assert app.launches == [] and app.kills == [], app.logged


class TestAMovingTapeIsLeftAlone:

    def test_a_collector_that_keeps_storing_is_never_restarted(self, clock):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
        _run(app, clock, ORDINARY, "10:00", 30)
        assert app.launches == [] and app.kills == [], app.logged

    def test_a_collector_that_is_behind_but_moving_is_left_alone(self, clock):
        """THE REASON THE RULER IS PROGRESS. The newest print here is always
        half an hour older than the clock -- a backlog, which is what the
        order book collector had for three hours on 2026-12-02 -- and it
        advances every second. An age ruler restarts this collector and
        throws the backlog away."""
        app = _App()
        _started(app, clock)
        start = datetime(2026, 11, 25, 9, 30, tzinfo=ET)

        def behind():
            lagging = start + timedelta(seconds=clock.now - 10_000.0)
            return lagging.strftime("%Y-%m-%d %H:%M:%S")

        app.tape["US.QQQ"] = behind
        _run(app, clock, ORDINARY, "10:00", 30)
        assert app.launches == [] and app.kills == [], app.logged

    def test_an_unreadable_tape_never_causes_a_restart(self, clock):
        """None is "unknown" -- a busy database, a query past its deadline.
        Acting on it would restart a healthy collector for our own
        failure to look."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = None
        _run(app, clock, ORDINARY, "10:00", 30)
        assert app.launches == [] and app.kills == [], app.logged


class TestOnlyWhenPrintsAreExpected:

    @pytest.mark.parametrize("day,start", [
        (ORDINARY, "07:45"),         # pre-market leg: sparse by nature
        (ORDINARY, "16:01"),         # after the close, inside the pad
        (HALF_SESSION, "13:01"),     # half session: shut, window still open
    ])
    def test_silence_outside_regular_hours_is_not_judged(self, clock, day, start):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, day, start, 20)
        assert app.launches == [] and app.kills == [], app.logged

    def test_the_same_silence_inside_regular_hours_is_judged(self, clock):
        """The control: the three cases above must be passing because of
        the hour, not because nothing is ever restarted."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, HALF_SESSION, "10:00", 20)
        assert app.launches, app.logged

    def test_pre_market_silence_does_not_count_after_the_open(self, clock):
        """Up since 07:30 with a quiet tape, then prints from 09:30. The
        two hours before the open must not be charged to the first minutes
        after it."""
        app = _App()
        _started(app, clock, up_minutes=120)
        app.tape["US.QQQ"] = "last night's close"
        _run(app, clock, ORDINARY, "09:00", 30)          # up to 09:30
        app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
        _run(app, clock, ORDINARY, "09:30", 10)
        assert app.launches == [] and app.kills == [], app.logged


class TestTheBrake:

    def test_a_dead_feed_costs_one_restart_per_threshold_not_per_tick(self, clock):
        """A feed that stays dead must not become a restart every look.

        Two things hold the rate, and EITHER ALONE is enough: the silence is
        counted per process, so a new one starts from zero, and
        _zombie_suspect refuses a process younger than the threshold.
        Mutating one of them leaves every test here passing. With both
        gone the restarts come fifteen seconds apart, and since the limit
        on their number (three) keeps this test's count low, the one that
        fails for it is test_restarts_are_a_full_threshold_apart
        (verified). That is redundancy, not a gap in the tests.
        """
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, ORDINARY, "10:00", 60)
        assert 1 <= len(app.launches) <= 60 // mod._OPT_ZOMBIE_MIN, app.launches
        assert len(app.kills) == len(app.launches)

    def test_it_gives_up_after_a_few_restarts_that_changed_nothing(self, clock):
        """Two hours of a dead feed is three restarts and one line saying
        it has stopped trying -- not twenty-four restarts, each re-picking
        the contracts."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, ORDINARY, "10:00", 120)
        assert len(app.launches) == mod._OPT_ZOMBIE_MAX_RESTARTS, app.launches
        gave_up = [l for l in app.logged if "giving up" in l]
        assert len(gave_up) == 1, app.logged

    def test_restarts_are_a_full_threshold_apart(self, clock):
        """The limit on the NUMBER of restarts must not be the only thing
        holding the rate: three restarts fifteen seconds apart and then
        silence would satisfy it."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, ORDINARY, "10:00", 120)
        gaps = [b - a for a, b in zip(app.launch_times, app.launch_times[1:])]
        assert len(gaps) == mod._OPT_ZOMBIE_MAX_RESTARTS - 1
        assert min(gaps) >= mod._OPT_ZOMBIE_MIN * 60, gaps

    def test_an_unreadable_look_does_not_clear_the_count(self, clock):
        """Only a NEW PRINT clears it. The first looks after the second
        restart cannot read the tape here; "could not look" is not "it
        stored something", and must not buy three more restarts."""
        app = _App()
        _started(app, clock)
        blind_looks = [0]

        def tape():
            if len(app.launches) == 2 and blind_looks[0] < 4:
                blind_looks[0] += 1
                return None
            return "frozen"

        app.tape["US.QQQ"] = tape
        _run(app, clock, ORDINARY, "10:00", 180)
        assert blind_looks[0] == 4                  # the blind spell happened
        assert len(app.launches) == mod._OPT_ZOMBIE_MAX_RESTARTS, app.launches

    def test_a_print_between_restarts_clears_the_count(self, clock):
        """The limit is on restarts that changed NOTHING. A collector that
        was restarted twice, stored again, and died again an hour later is
        a new failure and gets its restarts back."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, ORDINARY, "10:00", 12)             # two restarts
        assert len(app.launches) == 2, app.launches
        app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
        _run(app, clock, ORDINARY, "10:12", 3)
        app.tape["US.QQQ"] = "frozen again"
        _run(app, clock, ORDINARY, "10:15", 60)
        assert len(app.launches) == 2 + mod._OPT_ZOMBIE_MAX_RESTARTS, app.launches

    def test_the_count_does_not_carry_into_the_next_day(self, clock):
        """A feed dead on Tuesday is not a reason to leave Wednesday's
        collector unwatched, even if the newest print is still the same."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, "2026-11-24", "10:00", 60)
        assert len(app.launches) == mod._OPT_ZOMBIE_MAX_RESTARTS
        _run(app, clock, ORDINARY, "10:00", 60)
        assert len(app.launches) == 2 * mod._OPT_ZOMBIE_MAX_RESTARTS, app.launches


class TestBlindnessIsReported:
    """Unknown never restarts anything, so it is also the quiet way for the
    whole check to be off. It has to say so."""

    WORDS = "NOT being watched"

    def test_a_tape_that_stays_unreadable_is_reported_once(self, clock):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = None
        _run(app, clock, ORDINARY, "10:00", 60)
        said = [l for l in app.logged if self.WORDS in l]
        assert len(said) == 1, app.logged
        assert "stubbed unknown" in said[0]                 # carries the reason
        assert app.launches == [] and app.kills == []

    def test_a_short_unreadable_spell_is_not_reported(self, clock):
        """The control: a busy database for two minutes is not news."""
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = None
        _run(app, clock, ORDINARY, "10:00", mod._OPT_ZOMBIE_MIN - 2)
        app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
        _run(app, clock, ORDINARY, "10:03", 30)
        assert not [l for l in app.logged if self.WORDS in l], app.logged

    def test_two_short_spells_do_not_add_up(self, clock):
        """Readable in between resets the count: twice four minutes is not
        eight minutes of blindness."""
        app = _App()
        _started(app, clock)
        for start in ("10:00", "10:06"):
            app.tape["US.QQQ"] = None
            _run(app, clock, ORDINARY, start, mod._OPT_ZOMBIE_MIN - 1)
            app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
            _run(app, clock, ORDINARY, start, 2)
        assert not [l for l in app.logged if self.WORDS in l], app.logged

    def test_outside_regular_hours_nothing_is_reported(self, clock):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = None
        _run(app, clock, ORDINARY, "07:45", 60)
        assert not [l for l in app.logged if self.WORDS in l], app.logged


class TestOneSymbolDoesNotAnswerForAnother:

    def test_only_the_silent_symbol_is_restarted(self, clock):
        """2026-12-02 exactly: SPY dead, QQQ fine, both under one
        scheduler."""
        app = _App(codes=("US.QQQ", "US.SPY"))
        _started(app, clock, "US.QQQ")
        _started(app, clock, "US.SPY")
        app.tape["US.QQQ"] = lambda: f"tick at {clock.now:.0f}"
        app.tape["US.SPY"] = "2026-11-25 13:05:53.000"
        _run(app, clock, ORDINARY, "13:06", mod._OPT_ZOMBIE_MIN + 2)
        assert app.kills == ["US.SPY"], app.logged
        assert app.launches == ["US.SPY"], app.logged


# ── the tape reader, against the real schema ────────────────────────────────

def _contract(code, underlying):
    return {"code": code, "underlying": underlying, "expiry": "2026-11-25",
            "strike": 600.0, "opt_type": "CALL"}


def _print(code, ts):
    return {"code": code, "ts": ts, "price": 1.0, "volume": 1,
            "direction": "BUY"}


@pytest.fixture
def tape(tmp_path):
    """A database built by the collector's own store, so a schema change
    there breaks this test instead of the watchdog."""
    path = tmp_path / "option_ticks.db"
    store = OptionTickStore(path)
    store.upsert_contracts([_contract("US.QQQ1", "US.QQQ"),
                            _contract("US.QQQ2", "US.QQQ"),
                            _contract("US.SPY1", "US.SPY")])
    store.record_subscriptions(ORDINARY, ["US.QQQ1", "US.QQQ2", "US.SPY1"])
    yield store, path
    store.close()


class TestTheTapeReader:

    read = staticmethod(mod.SchedulerApp._opt_newest_print)

    def test_it_reports_the_newest_print_of_the_underlying(self, tape):
        store, path = tape
        store.insert_ticks([_print("US.QQQ1", "2026-11-25 10:00:01.000"),
                            _print("US.QQQ2", "2026-11-25 10:00:07.000"),
                            _print("US.QQQ1", "2026-11-25 10:00:03.000")])
        assert self.read(ORDINARY, "US.QQQ", path) == "2026-11-25 10:00:07.000"

    def test_another_underlyings_prints_do_not_count(self, tape):
        """Otherwise a live QQQ tape hides a dead SPY one, which is the
        case this whole check exists for."""
        store, path = tape
        store.insert_ticks([_print("US.SPY1", "2026-11-25 13:05:53.000"),
                            _print("US.QQQ1", "2026-11-25 15:00:00.000")])
        assert self.read(ORDINARY, "US.SPY", path) == "2026-11-25 13:05:53.000"

    def test_it_moves_when_a_print_arrives(self, tape):
        store, path = tape
        store.insert_ticks([_print("US.QQQ1", "2026-11-25 10:00:01.000")])
        before = self.read(ORDINARY, "US.QQQ", path)
        store.insert_ticks([_print("US.QQQ2", "2026-11-25 10:00:02.000")])
        assert self.read(ORDINARY, "US.QQQ", path) != before

    def test_no_print_yet_is_empty_not_unknown(self, tape):
        _store, path = tape
        assert self.read(ORDINARY, "US.QQQ", path) == ""

    def test_a_missing_database_is_unknown(self, tmp_path):
        assert self.read(ORDINARY, "US.QQQ", tmp_path / "nope.db") is None

    def test_a_file_that_is_not_a_database_is_unknown(self, tmp_path):
        bad = tmp_path / "option_ticks.db"
        bad.write_bytes(b"not a database at all" * 100)
        assert self.read(ORDINARY, "US.QQQ", bad) is None

    def test_a_statement_that_writes_is_refused(self, tape, monkeypatch):
        """The collector's data cannot be re-collected. The connection is
        opened writable -- a mode=ro URI cannot open an unheld WAL file --
        so query_only is the only thing standing between this and it.

        Shown by handing the reader a DELETE in place of its query: it must
        come back "unknown" with SQLite's refusal as the reason, and the
        rows must still be there.
        """
        store, path = tape
        monkeypatch.setattr(
            mod, "_OPT_NEWEST_SQL",
            "DELETE FROM option_subscriptions WHERE session = ? AND ? <> ''")
        newest, why = mod.SchedulerApp._opt_newest_detail(
            ORDINARY, "US.QQQ", path)
        assert newest is None
        assert "readonly" in why.lower(), why
        monkeypatch.undo()
        assert self.read(ORDINARY, "US.QQQ", path) == ""    # still subscribed

    def test_no_subscription_under_the_key_is_unknown_not_silent(self, tape):
        """A session key that matches nothing is OUR failure to see. Read
        as "nothing stored" it would restart a healthy collector every
        threshold, all session."""
        store, path = tape
        store.insert_ticks([_print("US.QQQ1", "2026-11-25 10:00:01.000")])
        newest, why = mod.SchedulerApp._opt_newest_detail(
            "20261125", "US.QQQ", path)
        assert newest is None
        assert "20261125" in why, why

    def test_an_underlying_nobody_subscribed_is_unknown_too(self, tape):
        _store, path = tape
        assert self.read(ORDINARY, "US.IWM", path) is None


class TestTheCeiling:
    """The query runs on the Tk thread. Built at production size -- 100
    subscribed contracts -- because the ceiling is checked every N VM steps
    and a three-contract query can finish before the first check."""

    @pytest.fixture
    def big_tape(self, tmp_path):
        path = tmp_path / "option_ticks.db"
        store = OptionTickStore(path)
        codes = [f"US.QQQ{i:03d}" for i in range(100)]
        store.upsert_contracts([_contract(c, "US.QQQ") for c in codes])
        store.record_subscriptions(ORDINARY, codes)
        store.insert_ticks([_print(c, f"2026-11-25 10:00:{i % 60:02d}.000")
                            for i, c in enumerate(codes)])
        yield path
        store.close()

    def test_a_query_past_its_ceiling_is_unknown(self, big_tape, monkeypatch):
        monkeypatch.setattr(mod, "_OPT_ZOMBIE_QUERY_S", -1.0)   # already past
        newest, why = mod.SchedulerApp._opt_newest_detail(
            ORDINARY, "US.QQQ", big_tape)
        assert newest is None
        assert "interrupt" in why.lower(), why

    def test_the_same_query_inside_its_ceiling_answers(self, big_tape):
        """The control: the test above must fail for the ceiling, not for
        the fixture."""
        assert (mod.SchedulerApp._opt_newest_print(ORDINARY, "US.QQQ", big_tape)
                == "2026-11-25 10:00:59.000")


class TestTheSessionKey:
    """The one seam the stubs cannot see: the key _opt_stale_minutes builds
    from the clock has to be the one the subscriptions were recorded under.
    The collector records `datetime.now(ET).strftime("%Y-%m-%d")`; the
    fixture uses that literal, so this pins the scheduler's side only."""

    def test_the_real_reader_finds_the_session_the_clock_names(self, tape, clock):
        store, path = tape
        store.insert_ticks([_print("US.QQQ1", "2026-11-25 10:00:01.000")])
        app = _App()
        _started(app, clock)
        app._opt_newest_detail = (
            lambda s, u: mod.SchedulerApp._opt_newest_detail(s, u, path))
        et = datetime(2026, 11, 25, 10, 0, 5, tzinfo=ET)
        assert app._opt_stale_minutes("US.QQQ", et) == 0.0
        assert app._opt_blind == {}                 # it was readable

    def test_the_stubbed_runs_ask_for_that_same_key(self, clock):
        app = _App()
        _started(app, clock)
        app.tape["US.QQQ"] = "frozen"
        _run(app, clock, ORDINARY, "10:00", 2)
        assert app.sessions_asked == {ORDINARY}
