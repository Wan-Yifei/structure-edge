"""The range tick profile is bounded by the bars it covers.

WHY THIS EXISTS. _fit_profile_y sets the panel's Y from min(prices) to
max(prices) with no outlier protection. The protection lives one layer
up, in _draw_tick_profile, and only runs when the caller supplies the
bars' own high/low:

    if y_lo is not None and y_hi is not None and prices:
        eps = max((y_hi - y_lo) * 0.01, 0.001)
        prices = [p for p in prices if y_lo - eps <= p <= y_hi + eps]

The single-candle path has always passed the candle's high/low.
_show_range_tick_profile passed nothing, so for a range selection the
filter never ran at all.

Measured 2026-11-30 on QQQ: 516,073 prints that day, 11 of them outside
640-668 -- odd lots and AVERAGE_PRICE reports of 6 to 60 shares, the
lowest 612.82, the highest 671.19. Those 11 stretched the panel's Y to
roughly 608-670 while the six 4h bars on screen spanned about 13
points, so the real distribution was a sliver at the top of the panel.

WHAT EACH GROUP GUARDS:

  * the bounds could stop being passed, which is the whole bug;
  * they could be taken from the wrong bars -- a sub-range must use its
    own bars and not the whole frame's extremes;
  * the magnitude could stop mattering, so the cost of NOT bounding is
    measured rather than asserted from the formula.
"""

import os

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6.QtWidgets")

import pyqtgraph as pg                                        # noqa: E402
from PyQt6.QtWidgets import QApplication                      # noqa: E402

from analysis.trade_viewer_qt import TradeViewerQt            # noqa: E402

# The six 4h bars from the 2026-11-30 screenshot, and the real outlier
# prints from that day's tape.
BARS = pd.DataFrame({
    "time_key": [f"2026-11-30 {h:02d}:00:00" for h in (8, 12, 16, 20)]
                + ["2026-12-01 00:00:00", "2026-12-01 04:00:00"],
    "low":  [653.39, 654.10, 655.02, 656.11, 657.13, 658.00],
    "high": [657.80, 659.44, 661.20, 663.75, 662.90, 660.30],
})
OUTLIERS = (612.82, 615.51, 618.40, 622.53, 631.14, 669.72, 671.19)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _Stub:
    """Enough of the window for _show_range_tick_profile and nothing more.

    Building a real TradeViewerQt starts QThreads and an OpenD context
    that keep the process alive (project_qt_test_pitfalls).
    """

    _show_range_tick_profile = TradeViewerQt._show_range_tick_profile
    _bucket_keys = TradeViewerQt._bucket_keys

    def __init__(self, klines: pd.DataFrame, prices) -> None:
        self._klines = klines
        self._candle_mins = 240
        keys = self._bucket_keys(klines, self._candle_mins)
        # Every bar carries the same price ladder, so which bars the
        # bounds come from is the only thing under test.
        self._ticks = {k: {p: {"buy": 1, "sell": 0, "neutral": 0}
                           for p in prices}
                       for k in keys}
        self.calls: list[dict] = []

    def _draw_tick_profile(self, pd_, header, y_lo=None, y_hi=None):
        self.calls.append({"n": len(pd_), "header": header,
                           "y_lo": y_lo, "y_hi": y_hi})


class _Spin:
    def __init__(self, v: int) -> None:
        self._v = v

    def value(self) -> int:
        return self._v


class _Drawer:
    """Enough of the window to run the real _draw_tick_profile."""

    _draw_tick_profile = TradeViewerQt._draw_tick_profile
    _fit_profile_y = TradeViewerQt._fit_profile_y

    def __init__(self) -> None:
        self._tick_profile_widget = pg.PlotWidget()
        self._tick_profile_widget.resize(240, 400)
        self._tick_profile_hline = pg.InfiniteLine(pos=0, angle=0)
        self._tick_top_n = _Spin(3)

    @staticmethod
    def _ind(name: str) -> bool:
        # Size buckets and the VP branch off: this fixture carries no
        # buy_s/buy_m/buy_l breakdown, and VP takes a different path.
        return False


class TestTheBoundsReachTheDrawCall:

    def test_they_are_the_covered_bars_extent(self, qapp):
        stub = _Stub(BARS, [655.0, 656.0] + list(OUTLIERS))
        stub._show_range_tick_profile(0, 5)

        call, = stub.calls
        assert call["y_lo"] == pytest.approx(BARS["low"].min())    # 653.39
        assert call["y_hi"] == pytest.approx(BARS["high"].max())   # 663.75

    def test_a_sub_range_uses_only_its_own_bars(self, qapp):
        stub = _Stub(BARS, [655.0])
        stub._show_range_tick_profile(0, 1)

        call, = stub.calls
        assert call["y_lo"] == pytest.approx(653.39)
        assert call["y_hi"] == pytest.approx(659.44)

    def test_a_negative_i0_is_the_caller_s_to_prevent(self, qapp):
        """Documented, not defended.

        .iloc with a negative start wraps to the end of the frame, so a
        guard here looks worth having -- but the only caller,
        _rebuild_range_profile, already clamps i0 to [0, n-1], and a
        negative one raises in the keys[idx] lookup above before any of
        this runs. A guard would be unreachable code justified by a
        scenario that cannot occur; this records why there isn't one.
        """
        stub = _Stub(BARS, [655.0])
        with pytest.raises(KeyError):
            stub._show_range_tick_profile(-2, 2)
        assert stub.calls == []


class TestNothingElseOverwritesTheFit:
    """The panel's own fit has to survive the next pan of the chart.

    7a868a1 (2026-10-24) took the "copy the chart's Y" out of the two
    drawing paths, but the sigRangeChanged slot kept doing it, so the
    fit held only until the user moved the chart. Two mechanisms
    disagreed and the one you saw was whichever ran last.
    """

    class _Win:
        _on_main_range_changed = TradeViewerQt._on_main_range_changed

        def __init__(self) -> None:
            self.y_calls: list[tuple] = []
            self.x_calls: list[tuple] = []
            win = self

            class _Panel:
                @staticmethod
                def setYRange(lo, hi, padding=None):
                    win.y_calls.append((lo, hi))

            self._tick_profile_widget = _Panel()

        def _autorange_cumulative_subplots(self, xlo, xhi) -> None:
            self.x_calls.append((xlo, xhi))

    def test_a_pan_does_not_restyle_the_tick_profile_y(self):
        win = self._Win()
        win._on_main_range_changed(None, [(100.0, 160.0), (600.0, 700.0)])
        assert win.y_calls == []

    def test_the_cumulative_subplots_are_still_refitted(self):
        """The other half of the slot, which must not be lost with it."""
        win = self._Win()
        win._on_main_range_changed(None, [(100.0, 160.0), (600.0, 700.0)])
        assert win.x_calls == [(100.0, 160.0)]


class TestTheBoundsActuallyChangeThePanel:
    """End to end through the real _fit_profile_y, on a real widget.

    The two tests above would pass against bounds that are computed and
    then ignored. This one prices what the bounding is worth.
    """

    @staticmethod
    def _y_span(qapp, prices, y_lo=None, y_hi=None) -> float:
        """Through the REAL _draw_tick_profile, filter and all.

        An earlier version of this helper re-implemented the eps filter
        itself. It passed against a build with the filter deleted, which
        makes it a test of the test. Drive the shipped code instead.
        """
        drawer = _Drawer()
        drawer._draw_tick_profile(
            {p: {"buy": 10, "sell": 5, "neutral": 2} for p in prices},
            "Range  6 bars", y_lo=y_lo, y_hi=y_hi)
        lo, hi = drawer._tick_profile_widget.getViewBox().viewRange()[1]
        return hi - lo

    def test_unbounded_the_outliers_set_the_scale(self, qapp):
        inside = [653.5 + i * 0.5 for i in range(21)]        # 653.5-663.5
        span = self._y_span(qapp, inside + list(OUTLIERS))
        assert span > 60.0              # 612.82 to 671.19, plus 10% pad

    def test_bounded_the_scale_is_the_bars(self, qapp):
        inside = [653.5 + i * 0.5 for i in range(21)]
        span = self._y_span(qapp, inside + list(OUTLIERS),
                            y_lo=653.39, y_hi=663.75)
        assert span < 15.0              # 10.36 of bars, plus 10% pad

    @staticmethod
    def _y_hi(prices, y_lo, y_hi) -> float:
        drawer = _Drawer()
        drawer._draw_tick_profile(
            {p: {"buy": 10, "sell": 5, "neutral": 2} for p in prices},
            "Range  6 bars", y_lo=y_lo, y_hi=y_hi)
        return drawer._tick_profile_widget.getViewBox().viewRange()[1][1]

    def test_a_print_just_past_a_wick_is_kept(self, qapp):
        """eps is 1% of the span -- about 10 cents on these bars -- so
        the filter is for prints that traded nowhere near, not for one
        that printed a few cents through the high."""
        inside = [653.5 + i * 0.5 for i in range(21)]
        kept = self._y_hi(inside + [663.80], 653.39, 663.75)
        assert kept > 663.80

    def test_a_print_far_past_it_is_dropped(self, qapp):
        inside = [653.5 + i * 0.5 for i in range(21)]
        dropped = self._y_hi(inside + [671.19], 653.39, 663.75)
        assert dropped < 666.0
