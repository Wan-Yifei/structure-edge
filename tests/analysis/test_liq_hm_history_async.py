"""The replay range query runs off the GUI thread, and late results are dropped.

WHY THIS EXISTS. _load_history used to call the database inline. The query is
one scan of the collector's file and the reported case -- the 30m preset on a
cold page cache -- took 78-139 s (measured in an earlier session and carried
over, not re-measured here) with the whole window frozen for it: no repaint,
no pan, and no way back to Live. It now runs in _HistoryWorker and
_on_history_ready paints what comes back.

That split introduces a hazard the synchronous version could not have: a
result arriving after the request that asked for it stopped being the current
one. Three ways in:

  * the user goes back to Live, or switches symbol, while a long query runs.
    Both of those reset the grid, and painting the replay on top would put
    historical columns under a live heading with the feed stood down.
  * the user picks another range, or moves Col(s) or the bin count, which
    changes the bucket floor and so the query itself.
  * the window closes.

The defence is the disconnect inside _retire_worker, and nothing else. A
generation counter was written beside it first and then removed: a mutation
run deleted its check and left every test here green, because every path
that advances past a request also retires its worker, so the counter could
never fire. Qt drops a metacall that was already queued when the disconnect
landed -- measured 2026-12-01 by staging that exact race: the slot fired
200/200 with no disconnect and 0/200 with one.

That makes `_reset_grid` retiring the worker load bearing, and the three
tests below are what hold it in place. Every group is phrased against what
the grid ends up holding.

WHAT IS DELIBERATELY NOT TESTED HERE: that the GUI thread stays responsive
during the query. That is a property of sqlite3 and the interpreter releasing
the GIL, not of this file's control flow, and it was measured separately --
see _HistoryWorker's docstring.
"""

import os
import threading
import time
from datetime import datetime, timedelta

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QApplication             # noqa: E402

T0 = datetime(2026, 11, 24, 14, 0, 0)
MID = 141.0


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def win(qapp):
    from analysis.liq_hm_window import LiqHmWindow

    w = LiqHmWindow()
    w.set_code("US.SOXL")
    w._timer.stop()        # no column rolls of its own
    yield w
    from qt_window_teardown import destroy_window
    destroy_window(w)


def _rows(mid=MID):
    return ([{"side": "BID", "price": round(mid - 0.01 * i, 2),
              "volume": 100 + i} for i in range(3)]
            + [{"side": "ASK", "price": round(mid + 0.01 * (i + 1), 2),
                "volume": 400 + i} for i in range(3)])


def _snaps(n, mid=MID, step_min=1):
    return [[dict(r, ts=T0 + timedelta(minutes=i * step_min))
             for r in _rows(mid)] for i in range(n)]


class _Store:
    """A stand-in for OrderBookStore, instrumented and optionally blocked.

    One instance of the CLASS is shared across every worker in a test, since
    the worker constructs its own; the per-call state lives on the class.
    """

    snaps: list = []
    gate: threading.Event | None = None    # set -> bucketed_snapshots returns
    raise_with: Exception | None = None
    ts_none: bool = False                  # the code has nothing stored at all
    calls: list = []                       # (thread ident, bucket) per query

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def earliest_ts(self, code):
        if _Store.ts_none:
            return None
        return _Store.snaps[0][0]["ts"] if _Store.snaps else T0

    def latest_ts(self, code):
        if _Store.ts_none:
            return None
        return _Store.snaps[-1][0]["ts"] if _Store.snaps else T0

    def bucketed_snapshots(self, code, start, end, bucket):
        # Every argument, not just the bucket. An earlier version recorded
        # (thread, bucket) alone, and four mutations walked straight
        # through it: querying all of history whatever the preset,
        # hardcoding the symbol, and dropping the clock pad off either
        # edge. Nothing was watching what the worker actually asked for.
        _Store.calls.append({"ident": threading.get_ident(), "code": code,
                             "start": start, "end": end, "bucket": bucket})
        if _Store.gate is not None:
            assert _Store.gate.wait(10), "the test never released the query"
        if _Store.raise_with is not None:
            raise _Store.raise_with
        return _Store.snaps


@pytest.fixture()
def store(monkeypatch):
    """Install _Store and reset its class-level state for this test."""
    _Store.snaps = _snaps(4)
    _Store.gate = None
    _Store.raise_with = None
    _Store.ts_none = False
    _Store.calls = []
    import feeds.order_book_store as obs
    monkeypatch.setattr(obs, "OrderBookStore", _Store)
    yield _Store
    # Let anything still blocked finish, or the worker outlives the test.
    if _Store.gate is not None:
        _Store.gate.set()


def _pump(predicate, timeout_s=10.0):
    """Run the event loop until `predicate()` or the clock runs out."""
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
    QApplication.processEvents()
    return predicate()


def _await_idle(win):
    assert _pump(lambda: win._hist_worker is None), \
        "the replay query never came back"


def _request(win, secs=600):
    """What _on_hist_range_changed does, minus the combo."""
    win._hist_secs = secs
    win._load_history(secs)


class TestTheQueryLeavesTheGuiThread:
    """The point of the change. Everything else here guards its fallout."""

    def test_it_runs_on_another_thread(self, win, store):
        _request(win)
        _await_idle(win)

        assert len(store.calls) == 1, store.calls
        assert store.calls[0]["ident"] != threading.get_ident(), (
            "the query ran on the GUI thread -- the window is still frozen "
            "for its duration, which is the whole thing this changed")

    def test_load_history_returns_before_the_query_does(self, win, store):
        store.gate = threading.Event()
        _request(win)

        # Still blocked inside bucketed_snapshots, and we are running.
        assert _pump(lambda: len(store.calls) == 1), "the query never started"
        assert not win._col_ts, "the grid was painted before the query returned"

        store.gate.set()
        _await_idle(win)
        assert len(win._col_ts) == 4

    def test_the_result_paints_the_grid(self, win, store):
        _request(win)
        _await_idle(win)

        assert len(win._col_ts) == 4
        assert win._hist_bucket > 0
        assert win._bid_grid.shape[0] == 4

    def test_col_secs_is_the_bucket_floor(self, win, store):
        """The one value the worker has to be handed across the thread.

        It is a widget read, so it cannot happen inside run(); the spinbox
        belongs to the GUI thread. _on_col_secs_changed re-issues the query
        for exactly this reason, and without the floor a short range would
        come back at one column per second however wide the user set it.
        """
        win._col_secs_spin.setValue(30)
        _request(win, 600)         # 600 // 4000 + 1 == 1, so the floor wins
        _await_idle(win)

        assert store.calls[0]["bucket"] == 30, (
            f"the query bucketed at {store.calls[0]['bucket']}s, "
            f"not the 30s asked for")
        assert win._hist_bucket == 30


class TestTheWorkerAsksForWhatTheWindowWants:
    """What crosses the thread boundary, and therefore what can get lost.

    Four values are read on the GUI thread and handed to the worker: the
    symbol, the range, the bucket floor, and the clock pad on both edges.
    Everything else it needs it derives. Until this class existed none of
    them was checked -- the suite watched which thread the query ran on and
    nothing about what the query said, so a worker that asked for all of
    history, for a hardcoded symbol, or with the pad dropped passed every
    test in the file.
    """

    def test_the_range_asked_for_is_the_range_queried(self, win, store):
        from analysis.liq_hm_window import _RANGE_CLOCK_PAD

        store.snaps = _snaps(4, step_min=60)      # T0 .. T0+3h, wider than
        newest = store.snaps[-1][0]["ts"]         # either range below
        _request(win, 600)
        _await_idle(win)

        call = store.calls[0]
        assert call["start"] == newest - timedelta(seconds=600) \
            - _RANGE_CLOCK_PAD
        assert call["end"] == newest + _RANGE_CLOCK_PAD

    def test_a_longer_preset_reaches_further_back(self, win, store):
        """The pair, so "always query everything" cannot pass the one above."""
        store.snaps = _snaps(4, step_min=60)
        _request(win, 600)
        _await_idle(win)
        short = store.calls[0]["start"]

        store.calls.clear()
        _request(win, 7200)
        _await_idle(win)

        assert store.calls[0]["start"] < short, (
            "both presets queried the same window; the range is being "
            "ignored and every preset reads the whole retained history")

    def test_all_reaches_the_oldest_row(self, win, store):
        from analysis.liq_hm_window import _RANGE_CLOCK_PAD

        store.snaps = _snaps(4, step_min=60)
        oldest = store.snaps[0][0]["ts"]
        _request(win, None)                       # the "All" preset
        _await_idle(win)

        assert store.calls[0]["start"] == oldest - _RANGE_CLOCK_PAD

    def test_the_clock_pad_is_on_both_edges(self, win, store):
        """Widened on purpose: bucketed_snapshots scans on the stored ts
        while bucketing on the aligned one, and the two differ by the clock
        error this pad exists to absorb."""
        from analysis.liq_hm_window import _RANGE_CLOCK_PAD

        assert _RANGE_CLOCK_PAD > timedelta(0)
        store.snaps = _snaps(4, step_min=60)
        newest = store.snaps[-1][0]["ts"]
        _request(win, 600)
        _await_idle(win)

        call = store.calls[0]
        assert call["end"] - newest == _RANGE_CLOCK_PAD
        assert newest - timedelta(seconds=600) - call["start"] \
            == _RANGE_CLOCK_PAD

    def test_it_queries_the_window_s_own_symbol(self, win, store):
        _request(win)
        _await_idle(win)
        assert store.calls[0]["code"] == "US.SOXL"

        win.set_code("US.QQQ")
        store.calls.clear()
        _request(win)
        _await_idle(win)

        assert store.calls[0]["code"] == "US.QQQ", (
            "the worker is not reading the window's code, so a replay shows "
            "one symbol's book under another's name")

    def test_the_live_feed_is_stood_down_before_the_query(self, win, store):
        """Not after it lands. A push arriving mid-query would run
        _maybe_init_price_range against a band the replay is about to
        replace, and that rebuild zeroes the grid."""
        win._timer.start(1000)
        win._push_ok = True
        store.gate = threading.Event()
        _request(win)
        assert _pump(lambda: len(store.calls) == 1)

        assert not win._timer.isActive(), "the column timer still rolls"
        assert win._ob_ctx is None and not win._push_ok, "the feed is still up"

        store.gate.set()
        _await_idle(win)


class TestALateResultIsDropped:
    """A result whose request is no longer the current one must not paint."""

    def test_a_grid_reset_discards_it(self, win, store):
        store.gate = threading.Event()
        _request(win)
        assert _pump(lambda: len(store.calls) == 1)
        worker = win._hist_worker          # held: the reset drops the window's

        win._reset_grid()                  # what set_code and Live both call
        store.gate.set()
        # Wait on the thread itself, not on the window: _reset_grid clears
        # _hist_worker either way, so a predicate reading that would be
        # satisfied before the result had a chance to arrive -- and the test
        # would pass against a build that paints it.
        assert worker.wait(10), "the query thread never finished"
        for _ in range(20):
            QApplication.processEvents()

        assert not win._col_ts, (
            "a replay from before the reset painted over the fresh grid")

    def test_switching_symbol_discards_it(self, win, store):
        store.gate = threading.Event()
        _request(win)
        assert _pump(lambda: len(store.calls) == 1)

        win.set_code("US.QQQ")
        store.gate.set()
        QApplication.processEvents()
        time.sleep(0.2)
        QApplication.processEvents()

        assert not win._col_ts, (
            "one symbol's book painted under another symbol's name")
        assert win._hist_secs is False, "set_code left the window in replay mode"

    def test_closing_the_window_discards_it(self, qapp, store):
        from analysis.liq_hm_window import LiqHmWindow
        from qt_window_teardown import destroy_window

        w = LiqHmWindow()
        w.set_code("US.SOXL")
        w._timer.stop()
        store.gate = threading.Event()
        w._hist_secs = 600
        w._load_history(600)
        assert _pump(lambda: len(store.calls) == 1)

        destroy_window(w)          # must not abort or paint into a dead window
        store.gate.set()
        time.sleep(0.2)
        QApplication.processEvents()


class TestOverlappingRequests:
    """Col(s) and the bin spinbox can re-issue while a query is in flight."""

    def test_only_one_query_runs_at_a_time(self, win, store):
        store.gate = threading.Event()
        _request(win, 600)
        assert _pump(lambda: len(store.calls) == 1)

        _request(win, 1800)        # a second range while the first is blocked
        QApplication.processEvents()

        assert len(store.calls) == 1, (
            "two scans of the same file at once; the presets go up to the "
            "whole retained history and running them in parallel makes every "
            "one of them slower")
        assert win._hist_reload_pending

    def test_the_later_request_is_the_one_that_paints(self, win, store):
        store.gate = threading.Event()
        _request(win, 600)
        assert _pump(lambda: len(store.calls) == 1)

        _request(win, 1800)
        store.snaps = _snaps(7)    # the second query answers differently
        store.gate.set()
        _await_idle(win)

        assert len(store.calls) == 2, "the superseded request was never re-issued"
        assert len(win._col_ts) == 7, (
            "the grid shows the result of the request the user moved away "
            "from, not the one they asked for last")

    def test_the_worker_slot_is_freed_so_a_later_request_can_run(self, win, store):
        _request(win, 600)
        _await_idle(win)
        assert win._hist_worker is None

        store.snaps = _snaps(6)
        _request(win, 1800)
        _await_idle(win)

        assert len(store.calls) == 2
        assert len(win._col_ts) == 6


class TestFailuresReachTheUser:
    """The worker thread must not be where an exception stops."""

    def test_a_query_error_lands_on_the_status_line(self, win, store):
        store.raise_with = RuntimeError("database is locked")
        _request(win)
        _await_idle(win)

        text = win._legend_lbl.text()
        assert "history query failed" in text and "database is locked" in text
        assert not win._col_ts

    def test_a_code_with_nothing_stored_says_so(self, win, store):
        """The early return inside the worker, before any query runs."""
        store.ts_none = True
        _request(win)
        _await_idle(win)

        assert "no stored snapshots" in win._legend_lbl.text()
        assert store.calls == [], "it queried a code it had just been told is empty"

    def test_an_empty_range_says_so(self, win, store):
        """Rows exist for the code, none inside the window asked for."""
        store.snaps = []
        _request(win)
        _await_idle(win)

        assert "no snapshots in that range" in win._legend_lbl.text()
        assert len(store.calls) == 1

    def test_the_wait_is_visible_while_it_runs(self, win, store):
        store.gate = threading.Event()
        _request(win)
        assert _pump(lambda: len(store.calls) == 1)

        assert "loading" in win._legend_lbl.text(), (
            "nothing on screen says the window is working; the old code at "
            "least froze, which was its own kind of feedback")
        store.gate.set()
        _await_idle(win)


class TestThereIsNoLeftReplayModeGuard:
    """Documented, not defended -- the same shape as a guard removed in
    v0.107.6.

    `_on_history_ready` paints whatever reaches it. A check on
    `_hist_secs is False` looks owed, but both assignments of it (set_code,
    and the combo's Live branch) call _reset_grid() immediately after, and
    that retires the worker -- so a result from before the switch never
    arrives to be checked. The check would also break a direct
    _load_history() call that never set _hist_secs, which is how
    test_liq_hm_snap_buffer.py drives the replay.
    """

    def test_a_direct_call_still_paints(self, win, store):
        assert win._hist_secs is False
        win._load_history(600)     # no _hist_secs assignment
        _await_idle(win)

        assert len(win._col_ts) == 4

    def test_the_reset_is_what_stops_a_stale_result(self, win, store):
        """Pins the mechanism, so deleting it fails here as well as above.

        The three tests in TestALateResultIsDropped assert the consequence;
        this asserts the cause, because the consequence has an innocent
        explanation -- a grid that was never painted looks the same as one
        painted and then reset.
        """
        store.gate = threading.Event()
        _request(win)
        assert _pump(lambda: len(store.calls) == 1)
        worker = win._hist_worker
        assert worker is not None

        win._reset_grid()

        assert win._hist_worker is None, "_reset_grid left the query adopted"
        with pytest.raises(TypeError):
            # Already disconnected, so there is nothing left to disconnect.
            # That disconnect is the whole defence: Qt drops a metacall that
            # was queued before it, measured 200/200 vs 0/200.
            worker.done.disconnect()


class TestTheWaitCountsUp:
    """A static "loading" line cannot answer the question that gets asked.

    test_the_wait_is_visible_while_it_runs, above, pins that SOMETHING is on
    screen. That was already true on 2026-12-01 when a 1d replay got reported
    as a hung window: the legend said "loading 1d ...", the query was eight
    minutes into a scan that _HistoryWorker's own docstring puts at 69
    minutes on a contended machine, and nothing distinguished that sentence
    from the one a frozen window would be showing. py-spy had to be used to
    tell them apart.

    What distinguishes them is a number that MOVES, and it has to move on the
    GUI thread, because the GUI thread is the one whose health is in doubt.
    So these tests are about the clock advancing and the banner being on the
    chart -- not about the word "loading" being present, which the test above
    already covers and which was never the thing that was missing.
    """

    def test_the_clock_is_on_screen_before_the_first_second_passes(
            self, win, store):
        """0:00 immediately, not after the timer's first 1000 ms.

        The failure this rules out is subtle and would read as working: a
        tick started with .start(1000) and nothing else leaves the old text
        up for a second. On a query that returns in under a second -- every
        warm preset -- that is the ONLY state the user ever sees.
        """
        store.gate = threading.Event()
        _request(win)

        assert "0:00" in win._legend_lbl.text(), win._legend_lbl.text()
        store.gate.set()
        _await_idle(win)

    def test_the_clock_advances(self, win, store):
        store.gate = threading.Event()
        _request(win)
        first = win._legend_lbl.text()

        # Reach into the start time rather than sleep: the assertion is
        # about the arithmetic turning elapsed seconds into a clock, and a
        # test that waits 65 s to see 1:05 is a test nobody runs.
        win._hist_started -= 65
        win._on_hist_tick()

        assert "0:00" in first
        assert "1:05" in win._legend_lbl.text(), win._legend_lbl.text()
        store.gate.set()
        _await_idle(win)

    def test_a_short_wait_is_not_explained(self, win, store):
        store.gate = threading.Event()
        _request(win)

        assert "cold cache" not in win._legend_lbl.text()
        store.gate.set()
        _await_idle(win)

    def test_a_long_wait_says_why_and_what_giving_up_buys(self, win, store):
        """Both halves of the hint, because both were paid for.

        "cold cache" says the wait is disk rather than a hang. The second
        half says what changing range does: _retire_worker disconnects the
        result but cannot stop sqlite, so abandoning a 1d does not hand the
        disk back to the 30m that replaces it -- which is the thing a user
        would otherwise reasonably assume.
        """
        from analysis.liq_hm_window import _HIST_SLOW_HINT_SECS

        store.gate = threading.Event()
        _request(win)
        win._hist_started -= _HIST_SLOW_HINT_SECS + 1
        win._on_hist_tick()

        text = win._legend_lbl.text()
        assert "cold cache" in text, text
        assert "cannot stop the scan" in text, text
        store.gate.set()
        _await_idle(win)

    def test_the_banner_is_on_the_chart_not_only_in_the_legend_bar(
            self, win, store):
        """During a load the chart still shows the PREVIOUS grid, so the one
        surface being looked at is the one that otherwise says nothing."""
        store.gate = threading.Event()
        _request(win)

        assert win._hist_overlay.isVisible()
        assert "0:00" in win._hist_overlay.textItem.toPlainText()
        store.gate.set()
        _await_idle(win)

    def test_the_banner_follows_a_view_that_moves(self, win, store):
        """It is re-centred every tick, not placed once.

        The query runs off the GUI thread precisely so the view can be
        panned and zoomed while it runs; a banner pinned to the old centre
        leaves the screen exactly when it is being watched.
        """
        store.gate = threading.Event()
        _request(win)
        before = win._hist_overlay.pos()

        win._plot_widget.getPlotItem().getViewBox().setRange(
            xRange=(10_000, 20_000), yRange=(500, 600), padding=0)
        win._on_hist_tick()
        after = win._hist_overlay.pos()

        assert (after.x(), after.y()) != (before.x(), before.y())
        assert 10_000 <= after.x() <= 20_000
        assert 500 <= after.y() <= 600
        store.gate.set()
        _await_idle(win)

    def test_the_result_stops_the_clock_and_clears_the_banner(
            self, win, store):
        store.gate = threading.Event()
        _request(win)
        assert win._hist_tick.isActive() and win._hist_overlay.isVisible()

        store.gate.set()
        _await_idle(win)

        assert not win._hist_tick.isActive()
        assert not win._hist_overlay.isVisible()
        assert win._hist_started is None

    def test_an_error_stops_it_too(self, win, store):
        """Otherwise the banner outlives the query and counts for ever."""
        store.raise_with = RuntimeError("database is locked")
        _request(win)
        _await_idle(win)

        assert not win._hist_tick.isActive()
        assert not win._hist_overlay.isVisible()

    def test_going_back_to_live_clears_it(self, win, store):
        """_reset_grid is the path a user takes to abandon a long replay."""
        store.gate = threading.Event()
        _request(win)
        assert win._hist_tick.isActive()

        win._reset_grid()

        assert not win._hist_tick.isActive()
        assert not win._hist_overlay.isVisible()
        store.gate.set()

    def test_the_tick_does_not_print_once_a_second(self, win, store, capsys):
        """One console line per request, not one per second.

        A 69-minute query at one line a second is 4,140 lines burying
        everything the collector and the feed print beside it -- and those
        prints are how the rest of this system gets debugged.
        """
        store.gate = threading.Event()
        _request(win)
        capsys.readouterr()          # drop the one line the request logs

        for _ in range(5):
            win._on_hist_tick()

        assert "loading" not in capsys.readouterr().out
        store.gate.set()
        _await_idle(win)

    def test_the_request_itself_still_logs_one_line(self, win, store, capsys):
        """The control for the test above: it would pass just as well if the
        status line had stopped printing altogether."""
        store.gate = threading.Event()
        _request(win)

        assert "loading" in capsys.readouterr().out
        store.gate.set()
        _await_idle(win)
