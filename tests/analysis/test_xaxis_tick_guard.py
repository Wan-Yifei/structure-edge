"""The x-axis tick push is skipped when the axis already holds that list.

WHY THIS EXISTS. pyqtgraph's AxisItem.setTicks is unconditional: it
assigns _tickLevels, sets picture = None and calls update(). So pushing
a list identical to the one already on the axis still throws away the
cached drawing and schedules a repaint.

_set_xaxis_ticks ran on every _render. Measured on 2026-11-30 (QQQ,
12:40-17:50) the chart re-rendered 26,431 times and invalidated an axis
on 26,220 frames -- one to one -- while len(klines) stayed at 2701/2702
and step stayed 270, so the tick list itself was the same object content
for over 98% of those pushes.

WHAT EACH GROUP GUARDS. Each is a way this could stop working with
nothing visibly wrong on screen:

  * the guard could stop guarding -- so the mechanism it exists for,
    the surviving QPicture, is asserted directly and not via a spy;
  * it could skip a push it must not skip, which is how a subplot
    toggled on after missing an update falls back to pyqtgraph's
    automatic ticks and labels raw bar indices (the v0.44.0-v0.45.2
    DCVD bug recorded in _set_xaxis_ticks' docstring);
  * _tickLevels is private to pyqtgraph and could be renamed, which
    must degrade to pushing every time, never to skipping wrongly;
  * the call site could stop routing through the guard.
"""

import os

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6.QtWidgets")

import pyqtgraph as pg                                        # noqa: E402
from PyQt6.QtWidgets import QApplication                      # noqa: E402

from analysis.trade_viewer_qt import TradeViewerQt            # noqa: E402

GUARD = TradeViewerQt._set_ticks_if_changed

T1 = [[(0, "11-30 09:30"), (270, "11-30 14:00")]]
T2 = [[(0, "11-30 09:30"), (270, "11-30 14:01")]]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def axis(qapp):
    return pg.AxisItem(orientation="bottom")


class TestTheGuardKeepsTheDrawing:
    """The mechanism, asserted on a real AxisItem rather than a spy.

    A spy on setTicks would pass even if pyqtgraph stopped dropping the
    picture, which is the only reason any of this matters.
    """

    def test_a_repeat_push_leaves_the_picture_alone(self, axis):
        GUARD(axis, T1)
        axis.picture = object()          # stand in for a rendered QPicture
        kept = axis.picture

        GUARD(axis, list(T1))            # equal content, different object

        assert axis.picture is kept

    def test_setTicks_without_the_guard_does_drop_it(self, axis):
        """The positive control. If this ever stops failing to keep the
        picture, pyqtgraph has changed and the guard is pointless."""
        axis.setTicks(T1)
        axis.picture = object()

        axis.setTicks(list(T1))

        assert axis.picture is None

    def test_a_changed_push_drops_it(self, axis):
        GUARD(axis, T1)
        axis.picture = object()

        GUARD(axis, T2)

        assert axis.picture is None
        assert axis._tickLevels == T2


class TestItNeverSkipsAPushTheAxisNeeds:

    def test_an_axis_that_missed_an_update_still_gets_it(self, qapp):
        """A subplot hidden while the ticks changed, then shown again.

        The reason the guard reads the axis's own _tickLevels instead of
        a copy kept on the window: a per-window copy would say "already
        pushed T2" for an axis that never received it.
        """
        shown, hidden = (pg.AxisItem(orientation="bottom"),
                         pg.AxisItem(orientation="bottom"))
        GUARD(shown, T1)
        GUARD(hidden, T1)

        GUARD(shown, T2)                 # hidden one is skipped by _ind()
        assert hidden._tickLevels == T1

        GUARD(hidden, T2)                # toggled back on
        assert hidden._tickLevels == T2

    def test_a_fresh_axis_is_always_pushed(self, axis):
        assert axis._tickLevels is None
        GUARD(axis, T1)
        assert axis._tickLevels == T1

    def test_positions_moving_under_identical_labels_still_pushes(self, axis):
        """Comparing the LABELS is not the same as comparing the list.

        The subplots are why. _set_xaxis_ticks sends the main plot real
        time strings but sends every subplot
        pos_only = [(i, "") for i, _ in ticks] -- every label is the empty
        string, so the positions carry all of the information. A guard
        that compared labels and ignored positions would skip those
        pushes for as long as the tick count held, and the subplots'
        grid lines would stay where the bars used to be.

        It is written out here because that mutation passed all of
        test_liqhm_tick_guard.py and every other test in this file: in
        the heatmap window the two comparisons do behave the same, which
        is exactly how a wrong guard gets shipped from the other side.
        """
        before = [[(0, ""), (10, ""), (20, "")]]
        after = [[(0, ""), (11, ""), (22, "")]]
        GUARD(axis, before)
        axis.picture = object()

        GUARD(axis, after)

        assert axis.picture is None
        assert axis._tickLevels == after

    def test_a_renamed_private_attribute_pushes_every_time(self, axis):
        """Degrade to the old behaviour, not to a wrong skip."""
        GUARD(axis, T1)
        del axis._tickLevels             # as a pyqtgraph rename would look
        axis.picture = object()

        GUARD(axis, T1)

        assert axis.picture is None
        assert axis._tickLevels == T1


class TestTheCallSiteRoutesThroughIt:
    """_set_xaxis_ticks itself, without building a TradeViewerQt.

    Constructing the real window starts QThreads and an OpenD context
    that keep the process alive (see project_qt_test_pitfalls). The
    method only touches _tf_combo, _ind and the plots, so a stand-in
    exercises the real code path.
    """

    @staticmethod
    def _viewer(qapp, rows: int):
        class _Combo:
            @staticmethod
            def currentText() -> str:
                return "1m"

        class _Stub:
            _tf_combo = _Combo()
            _set_ticks_if_changed = staticmethod(GUARD)
            _set_xaxis_ticks = TradeViewerQt._set_xaxis_ticks

            def __init__(self) -> None:
                for name in ("c", "v", "kd", "cvd", "adi", "dcvd", "oflow"):
                    setattr(self, f"_plot_{name}", pg.PlotItem())

            @staticmethod
            def _ind(_name: str) -> bool:
                return True

        stub = _Stub()
        klines = pd.DataFrame({
            "time_key": [f"2026-11-30 09:{m // 60:02d}:{m % 60:02d}"
                         for m in range(rows)],
        })
        return stub, klines

    # Every rewritten call site. Three of them is not enough: reverting
    # any single untested row to the unguarded setTicks leaves the whole
    # file green, which is the same shape of gap test_axis_cache.py's
    # TestTheMainChartIsActuallyWired was written to close.
    ROWS = ("c", "v", "kd", "cvd", "adi", "dcvd", "oflow")

    def test_a_second_render_with_the_same_bars_pushes_nothing(self, qapp):
        stub, klines = self._viewer(qapp, 120)
        stub._set_xaxis_ticks(klines)

        axes = {row: getattr(stub, f"_plot_{row}").getAxis("bottom")
                for row in self.ROWS}
        for ax in axes.values():
            ax.picture = object()
        kept = {row: ax.picture for row, ax in axes.items()}

        stub._set_xaxis_ticks(klines)

        assert {row: ax.picture for row, ax in axes.items()} == kept

    def test_a_new_bar_does_push(self, qapp):
        stub, klines = self._viewer(qapp, 120)
        stub._set_xaxis_ticks(klines)
        axes = {row: getattr(stub, f"_plot_{row}").getAxis("bottom")
                for row in self.ROWS}
        for ax in axes.values():
            ax.picture = object()

        _, longer = self._viewer(qapp, 121)
        stub._set_xaxis_ticks(longer)

        assert {row: ax.picture for row, ax in axes.items()} == {
            row: None for row in self.ROWS}

    def test_a_restep_that_moves_every_tick_pushes_all_seven(self, qapp):
        """The realistic form of the labels-vs-list case, end to end.

        step is max(1, n // 10), so 100 bars put ticks on 0, 10 ... 90
        and 110 bars put them on 0, 11 ... 99: ten ticks both times, not
        one of them in the same place. The LABELS are identical -- the
        stub's bars are one second apart, so both lists read six
        "11-30 09:00" then four "11-30 09:01" -- which means a guard
        comparing labels alone would skip all seven axes, main plot
        included, and leave visible time labels pinned to the wrong bars.
        """
        stub, short = self._viewer(qapp, 100)
        stub._set_xaxis_ticks(short)
        axes = {row: getattr(stub, f"_plot_{row}").getAxis("bottom")
                for row in self.ROWS}
        before = [[lbl for _, lbl in ax._tickLevels[0]]
                  for ax in axes.values()]
        for ax in axes.values():
            ax.picture = object()

        _, longer = self._viewer(qapp, 110)
        stub._set_xaxis_ticks(longer)

        after = [[lbl for _, lbl in ax._tickLevels[0]]
                 for ax in axes.values()]
        assert after == before, (
            "the premise is gone: a label changed, so this no longer "
            "isolates the position comparison")
        assert {row: ax.picture for row, ax in axes.items()} == {
            row: None for row in self.ROWS}
        assert [pos for pos, _ in
                stub._plot_c.getAxis("bottom")._tickLevels[0]] == [
            0, 11, 22, 33, 44, 55, 66, 77, 88, 99]

    def test_the_main_plot_keeps_its_labels_and_subplots_do_not(self, qapp):
        """The guard must not change what lands on the axes."""
        stub, klines = self._viewer(qapp, 120)
        stub._set_xaxis_ticks(klines)

        main = stub._plot_c.getAxis("bottom")._tickLevels[0]
        sub = stub._plot_cvd.getAxis("bottom")._tickLevels[0]

        assert [pos for pos, _ in main] == [pos for pos, _ in sub]
        assert all(label for _, label in main)
        assert not any(label for _, label in sub)
