"""The heatmap's bottom axis must not be invalidated on every render.

pyqtgraph's setTicks is unconditional -- it assigns _tickLevels, drops the
cached picture and calls update() -- so pushing the list the axis already
holds still costs a full axis repaint on the next frame. _render pushed one
every pass.

Why this window and not just the chart: MOOMOO_AXIS_PROBE's complete
2026-12-01 morning log put LiqHmWindow at 36,678 frames, 27,271 of them
invalidating an axis (74.4%), against TradeViewerQt/chart's 17,601 / 301
(1.7%) -- the chart's guard (v0.107.4) had already landed. Its per-axis
table attributes 27,269 of those 27,271 to this window's bottom axis
alone. This window had become the one doing the painting.

The chart's REASONING does not transfer, and that is what these tests pin.
There, the tick list barely moves: len(klines) sat at 2701/2702 for a whole
session, so a guard that compares the list skips ~98% of pushes. Here
_add_column pops index 0 once the buffer is full, so the datetime at a
fixed index is different on every single render. What repeats is the LABEL
-- strftime("%H:%M") -- which only changes when a column crosses a minute,
while _render_timer fires every _RENDER_COALESCE_MS = 100 ms whether a
column arrived or not. Driven on a real window at the live settings
(History 720, Col(s) 1) over 600 renders: 600 real setTicks unguarded,
5 guarded.

So the tests below are not "the same list is skipped". They are: a render
whose COLUMNS MOVED but whose LABELS did not must skip, and a render that
crosses a minute must not. A guard that compared timestamps would pass the
first kind of test and be worthless in this window.

What is NOT claimed here: that this saves measurable milliseconds. The
frame counts are the basis; the saving is unmeasured, and the only
calibration of what one invalidation costs (+3.88 ms, [-2.04, +7.12])
crosses zero. The acceptance criterion is pre-specified and lives in the
CHANGELOG: the next probe run must put this window's invalidating share in
single digits, or the reasoning above is retracted whole.
"""
import os
from datetime import datetime, timedelta

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QApplication        # noqa: E402

from analysis.qt_axis import set_ticks_if_changed   # noqa: E402

T0 = datetime(2026, 12, 1, 9, 30, 0)
COLS = 120


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


@pytest.fixture()
def win(qapp):
    """A window with a grid wide enough to produce several ticks.

    The column timer is stopped: every test here drives _render by hand so
    the push count is exactly the number of renders, not that plus whatever
    the timer managed in between.
    """
    from analysis.liq_hm_window import LiqHmWindow

    w = LiqHmWindow()
    w.set_code("US.QQQ")
    w._timer.stop()
    w._render_timer.stop()
    # Belt and braces with the blockSignals in _set_max_cols below. That
    # helper stops one control from reaching db/order_book.db; this stops
    # all of them. Every path into a prefill is behind `self._live and
    # self._code` -- the two spinbox handlers, the refill timer, the
    # resize handler -- so clearing _live is the one edit that closes the
    # class of bug rather than the instance of it.
    w._live = False
    w._price_min, w._price_max = 100.0, 101.0
    w._bin_size = 0.01
    rows = w._bid_grid.shape[1]
    w._bid_grid = np.zeros((max(COLS, 1), rows), dtype=w._bid_grid.dtype)
    w._ask_grid = np.zeros((max(COLS, 1), rows), dtype=w._ask_grid.dtype)
    w._col_ts = [T0 + timedelta(seconds=i) for i in range(COLS)]
    yield w
    from qt_window_teardown import destroy_window
    destroy_window(w)


def _axis(win):
    return win._plot_widget.getPlotItem().getAxis("bottom")


def _set_max_cols(win, value):
    """Set History without letting the spinbox act on it.

    `setValue` emits valueChanged, which reaches _on_max_cols_changed ->
    _reset_grid() -> a prefill worker that scans db/order_book.db. That is
    a 7.6 GB file with a live collector writing to it, and the first
    version of this helper called setValue directly: the run hung for 48
    minutes on a single test before anyone looked. A test must not touch
    the production database, and a control that does I/O when you move it
    is not a way to set a value.
    """
    win._max_cols_spin.blockSignals(True)
    try:
        win._max_cols_spin.setValue(value)
    finally:
        win._max_cols_spin.blockSignals(False)


class _Counter:
    """Count real setTicks calls without replacing the axis.

    Wrapping setTicks rather than the guard: the guard could be bypassed by
    a future edit that calls setTicks directly, and a test that watched the
    guard would not notice.
    """

    def __init__(self, axis):
        self.axis = axis
        self.n = 0
        self._orig = axis.setTicks

    def __enter__(self):
        def counted(levels):
            self.n += 1
            return self._orig(levels)
        self.axis.setTicks = counted
        return self

    def __exit__(self, *exc):
        del self.axis.setTicks


class TestTheGuardIsOnThisWindowsAxis:

    def test_a_second_render_with_the_same_columns_pushes_nothing(self, win):
        win._render()
        with _Counter(_axis(win)) as c:
            win._render()
            win._render()
        assert c.n == 0, f"{c.n} redundant pushes in two identical renders"

    def test_the_first_render_does_push(self, win):
        """A positive control. Without it, a guard that skipped EVERY push
        would pass the test above and leave the axis labelling raw column
        indices.
        """
        with _Counter(_axis(win)) as c:
            win._render()
        assert c.n == 1


class TestColumnsMovingIsNotEnoughToPush:
    """The property the chart's guard does not have to care about.

    Every render here shifts the window by one column, so every timestamp
    at a fixed index is new. Only the rendered labels decide.
    """

    @staticmethod
    def _advance(win, seconds):
        win._col_ts = [t + timedelta(seconds=seconds) for t in win._col_ts]

    def test_a_shift_inside_one_minute_does_not_push(self, win):
        win._render()
        with _Counter(_axis(win)) as c:
            for _ in range(5):
                self._advance(win, 1)
                win._render()
        assert c.n == 0, (
            "the columns moved but no label changed, so the axis already "
            f"held this list -- {c.n} pushes")

    def test_crossing_a_minute_does_push(self, win):
        win._render()
        with _Counter(_axis(win)) as c:
            self._advance(win, 60)
            win._render()
        assert c.n == 1, "a label changed and the push was skipped"

    def test_the_labels_are_right_after_a_skip(self, win):
        """A skip must leave the axis holding the CORRECT list, not merely
        some list.

        The expected list is written out, NOT recomputed with the source's
        own `max(max(n, max_cols) // 10, 1)`. An expectation that shares a
        formula with the code it checks agrees with that code however the
        formula is wrong -- changing the divisor from 10 to 9 walked
        straight through the version of this test that recomputed it.

        History and the grid are both pinned to 120 columns -- the
        spinbox refuses anything under 60, which is how the first version
        of this test ended up asking for a step of 4 and getting 6 -- so
        the step is 12 and the ticks land on 0, 12, ... 108. T0 is
        09:30:00 and the columns are one second apart, so after a
        60-second shift column i reads 09:31:00 + i seconds: the first
        five ticks fall inside 09:31 and the last five inside 09:32.

        Written out by hand, every pair of them. Nothing here is derived
        from the source's expression.
        """
        _set_max_cols(win, COLS)
        win._render()
        self._advance(win, 60)
        win._render()
        assert _axis(win)._tickLevels == [[
            (0, "09:31"), (12, "09:31"), (24, "09:31"),
            (36, "09:31"), (48, "09:31"),
            (60, "09:32"), (72, "09:32"), (84, "09:32"),
            (96, "09:32"), (108, "09:32"),
        ]]

    def test_the_tick_count_stays_near_ten(self, win):
        """The divisor, and ONLY the divisor.

        What this does not pin: which of n, max_cols or max(n, max_cols)
        feeds it. The fixture sets both to COLS, so all three read the
        same number and the three spellings are indistinguishable here --
        mutating `max(n, max_cols)` to either operand alone left this
        green. The two tests below are what separate them; this one is
        left because a wrong divisor shows up as a label count that is
        not ten-ish, which is what the user would see.
        """
        _set_max_cols(win, COLS)
        win._render()
        assert len(_axis(win)._tickLevels[0]) == 10

    def test_fewer_columns_than_history_still_steps_by_history(self, win):
        """n < max_cols: the step must come from max_cols, not from n.

        This is the case the comment at the call site is about -- a
        part-filled buffer in the full-width view. Spacing by n would
        crowd ten labels into the left fraction of the axis.

        Sixty columns against a History of 120 gives a step of 12, so
        five ticks: 0, 12, 24, 36, 48. Spacing by n would give a step of
        6 and ten of them. Written out, not recomputed.
        """
        _set_max_cols(win, COLS)
        win._col_ts = win._col_ts[:COLS // 2]
        win._render()
        assert _axis(win)._tickLevels == [[
            (0, "09:30"), (12, "09:30"), (24, "09:30"),
            (36, "09:30"), (48, "09:30"),
        ]]

    def test_more_columns_than_history_steps_by_the_columns(self, win):
        """n > max_cols, which a replayed range produces: the step must
        come from n, not from max_cols.

        A hundred and twenty columns against a History of 60 gives a step
        of 12 and ten ticks. Spacing by max_cols would give a step of 6
        and twenty of them -- a day's worth of replay would print a
        hundred and fifty. T0 is 09:30:00 one second apart, so the first
        five land in 09:30 and the rest in 09:31. Written out.
        """
        _set_max_cols(win, COLS // 2)
        win._render()
        assert _axis(win)._tickLevels == [[
            (0, "09:30"), (12, "09:30"), (24, "09:30"),
            (36, "09:30"), (48, "09:30"),
            (60, "09:31"), (72, "09:31"), (84, "09:31"),
            (96, "09:31"), (108, "09:31"),
        ]]


class TestTheGuardItselfStillBehaves:
    """The shared helper's own contract, exercised through this window's
    axis rather than through the chart's -- the chart's copy of these is in
    tests/analysis/test_xaxis_tick_guard.py and would stay green if the
    import here resolved to something else.
    """

    def test_a_repeat_push_keeps_the_cached_picture(self, win):
        axis = _axis(win)
        levels = [[(0, "09:30")]]
        set_ticks_if_changed(axis, levels)
        axis.picture = object()
        keep = axis.picture
        set_ticks_if_changed(axis, levels)
        assert axis.picture is keep

    def test_a_raw_setTicks_drops_it(self, win):
        """The control for the test above: proves the picture is something
        setTicks really does drop, so surviving means the guard skipped.
        """
        axis = _axis(win)
        axis.setTicks([[(0, "09:30")]])
        axis.picture = object()
        axis.setTicks([[(0, "09:30")]])
        assert axis.picture is None

    def test_a_renamed_private_attribute_pushes_every_time(self, win):
        """_tickLevels is pyqtgraph's private name. If it is ever renamed
        the guard must degrade to pushing, never to skipping.
        """
        axis = _axis(win)
        levels = [[(0, "09:30")]]
        set_ticks_if_changed(axis, levels)
        del axis._tickLevels
        axis.picture = object()
        set_ticks_if_changed(axis, levels)
        assert axis.picture is None


class TestTheTwoWindowsShareOneGuard:
    """Two copies of a three-line guard is one that drifts. The chart
    reaches it through the class attribute it has always used.
    """

    def test_the_chart_s_staticmethod_is_this_function(self):
        from analysis.trade_viewer_qt import TradeViewerQt

        assert TradeViewerQt._set_ticks_if_changed is set_ticks_if_changed
