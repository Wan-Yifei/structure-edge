"""Liquidity Heatmap — independent floating window.

Real-time resting order book depth as price × time heatmap.
  - X-axis: real wall-clock time, independent of K-line bars
  - Y-axis: price (same units as main chart)
  - Each column: one OB snapshot (latest state at that moment)
  - New columns appended on the right; old columns scroll off the left
  - Iceberg / spoof markers overlaid on the heatmap
  - Crosshair synced with the main Trade Viewer via pin_timestamp()
"""
from __future__ import annotations

import bisect
import math
from collections import deque
from itertools import chain
import pathlib
import sqlite3
import sys
import time
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import numpy as np
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_ET = ZoneInfo("America/New_York")

from PyQt6.QtCore    import (
    Qt, QObject, QRectF, QThread, QTimer, pyqtSignal, pyqtSlot,
)
from PyQt6.QtGui     import QColor, QFont, QPainterPath
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QLabel,
    QPushButton, QSpinBox, QToolBar, QVBoxLayout, QWidget,
)
import pyqtgraph as pg

from analysis.qt_axis import set_ticks_if_changed
# Must follow the pyqtgraph import and precede any scene construction:
# patches a 0.14.0 bug where a garbage-collected InfiniteLine aborts the
# process from inside a C++ virtual. See analysis/pg_patches.py.
from analysis import pg_patches as _pg_patches  # noqa: F401

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from analysis import viewer_config as vcfg
from analysis.qt_axis_cache import cache_grid_axes
from analysis.qt_widgets import fit_all_spins
from feeds.order_book_store import SERVER_LEAD_SECS

# ── palette (matches trade_viewer_qt) ──────────────────────────────────────────
_BG   = "#0d1117"
_FG   = "#b0bec5"
# Secondary ink for legend notes that explain an ABSENCE. Dimmer than
# _FG so it reads as a footnote rather than as another legend entry,
# and deliberately not a side colour: nothing on the chart is being
# named here, so borrowing teal or red would imply a mark that is not
# there.
_MUTED = "#78909c"
_GRID = "#263238"
_TEAL = "#26a69a"   # bid side (also bull color in green-up / Western convention)
_RED  = "#ef5350"   # ask side (also bull color in red-up / CN convention)

# Background for any label laid over the heatmap. A plain QColor tuple rather
# than a ready-made brush: building Qt paint objects at import time, before
# QApplication exists, is asking for trouble.
_LABEL_FILL_RGBA = (13, 17, 23, 200)

# How bright a level must render before Walls will label it, on the same 0-1
# scale the colour ramp uses (its bands sit at 0.25 / 0.5 / 0.75, so this is
# the amber band and up). Labels are gated on rendered brightness rather than
# raw size so they land on exactly the bands the eye picks out -- and so the
# Gamma control thins them out along with the picture, instead of the two
# disagreeing about what counts as a wall.
# Minimum *average* rendered brightness before Walls will label a row, on the
# colour ramp's 0-1 scale. Average, not peak: ranking on the largest size a bin
# ever reached picks out flashes, which is the opposite of what the comment
# here used to claim. Measured live, a one-column spike at $161.38 reached a
# peak of 1,578 and ranked third, with its row averaging 0.04 brightness --
# invisible -- while the solid band at $160.26 averaged 0.16 and ranked fifth.
# The average is literally how much of the band is painted, so it ranks the
# bands the eye actually picks out, and Gamma still thins the labels with the
# picture because the average is taken after the gamma curve.
_WALL_MIN_BRIGHT = 0.05

# Wall labels print white rather than in the side's colour: teal on teal bands
# and red on red ones was the same hue as the thing being labelled and hard to
# read. The side still shows, as the B/A prefix and as the box's border.
_WALL_TEXT_COL = "#ffffff"

# A wall still holding this much of its peak prints one number. Below it the
# label shows "now / peak", because the ranking is on the peak over the whole
# visible window and a wall that has been eaten keeps that rank -- and its old
# number -- until the column it peaked in scrolls off. Reading 20,000 off a
# level that now holds 500 is worse than not labelling it at all.
_WALL_INTACT_FRAC = 0.9

# How long a level may sit completely empty and still keep its label.
# Ranking on mean brightness alone lets a consumed wall hold its slot until its
# lit columns scroll off -- up to 5/6 of the visible window, measured -- and a
# teal "0 / 2,303" stranded over what is now a red ask band is just clutter.
# Dropping it costs nothing: the freed slot is taken by the next candidate
# almost every time (label count fell 10,068 -> 10,031 over a 3h replay) while
# the share of labels reading zero went 35.6% -> 14.3% on the bid side.
# Proportional to the window so a day-long replay still shows its history,
# with a floor so a tightly zoomed view does not cut to nothing.
#
# The floor was 30s, which meant it -- not the proportion -- governed every
# live view: a 4-minute span is 12s at 5%, so the floor overrode it, and a
# 10-minute span landed on 30s either way. Thirty seconds does not keep up
# with the book. Measured on SOXL 2026-10-14 09:30-11:15, price moves a
# median 19 cents in 30s (p90 54) against 11 cents in 12s (p90 34), so the
# label was marking a level the market had long left -- while holding one of
# the top_n slots, which the note above says is taken by a live candidate
# almost every time it frees up.
#
# At 5.0 the proportion governs anything from a 2-minute span up and nothing
# changes for views of 10 minutes or more; only the tight live spans speed up.
_WALL_MAX_EMPTY_FRAC = 0.05
_WALL_MAX_EMPTY_SECS = 5.0

# Labels rank by DISTANCE to the touch, not by brightness. Brightness still
# decides what counts as a wall at all (with Min.Vol), but a big wall a dollar
# away does not help a decision being made at the touch, and there are only
# top_n slots.
#
# That makes the volume gate load-bearing on its own, so it must not move when
# Gamma does -- Gamma is a display control, and a brightness-coupled gate made
# the label set jump for a reason unrelated to the book. Min.Vol (shares) is
# the gate; _WALL_MIN_BRIGHT stays only to drop what is not drawn at all.
#
# The gate is a percentile of what is in view, not a share count, and NOT the
# Min.Vol spinbox: that one filters the grid itself (liq_hm_window line ~1554)
# plus the iceberg/spoof/imbalance detectors, so raising it to gate labels
# would erase most of the heatmap -- 89% of levels sit under 1,000 shares.
#
# A percentile also travels between sessions, which a share count does not.
# Measured on SOXL 2026-10-14, the p90 level is 1,041 shares in regular hours,
# 1,000 after hours and 325 overnight -- the book thins twentyfold by median
# and any fixed number is wrong in two of the three.
#
# Taken over the LATEST SNAPSHOT's levels, not over the grid bins in view: a
# zoomed-in view can hold only a handful of lit bins, and the 90th percentile
# of six numbers is just the largest of them, which gated everything out. The
# snapshot is also independent of zoom, so the same wall qualifies however the
# chart is framed.
#
# Min.Vol still raises it when set: the gate is the larger of the two.
_WALL_GATE_PCT = 90.0

# One exception to the distance rule: a level that dwarfs everything else in
# view keeps a label however far away it is. Without it the 73,000-share bid
# at 116.00 on 2026-10-14 went unlabelled until price had nearly reached it.
#
# "Dwarfs" needs a number, because TOP1 is routinely bigger than TOP2 -- the
# median ratio is 1.64, so a 1.5x or 2x rule would fire half the time and stop
# being an exception. At 3x it fires 18% of the time, and when it does the
# level sits a median 49 cents out, exactly where the distance rule would
# otherwise drop it.
_WALL_TOP1_RATIO = 3.0

# A label that falls out of the nearest top_n survives until it falls out of
# top_n + this. Price oscillating between two levels would otherwise flicker
# labels on and off. Rank slack rather than a timer: no time constant to tune,
# and the set stays "the nearest few" instead of holding something stale.
_WALL_RANK_SLACK = 2

# Widest half-band for which "pulled" / "eaten" still means something. A bin
# aggregates every level inside it, and the prints matched against it are the
# ones inside the same band, so the two agree as long as the band stays a few
# ticks wide; past that the suffix starts crediting a neighbour's volume to
# this wall.
#
# This used to be one cent, which no instrument it was written for could
# reach. The window spans at least +/-1% of mid and is cut into N_PRICE bins,
# so at the default 100 bins a $103 stock has a half-band of $0.021 -- the
# suffix could never appear on SOXL at any zoom the user actually runs. Three
# cents is three ticks at US equity tick size and clears that default while
# still refusing a quarter-dollar band.
_WALL_FATE_MAX_HALF = 0.03

# The gate compares HALF a band, but every message to the reader quotes a
# whole band ("$0.134/band" is what the legend shows). Derived, never written
# out a second time: a separate literal is exactly how the legend and the
# Bins tooltip came to announce a $0.03 cut-off while the gate enforced
# $0.06 -- and while the "needs Bins >= N" advice beside them, computed from
# the real figure, said something the stated threshold contradicted.
_WALL_FATE_MAX_BAND = 2 * _WALL_FATE_MAX_HALF

_DB_PATH = pathlib.Path(__file__).parent.parent / "db" / "order_book.db"

# OpenD endpoint for the heatmap's own ORDER_BOOK subscription (same
# defaults as feeds/fetcher.py and the collectors).
_OPEND_HOST = "127.0.0.1"
_OPEND_PORT = 11111

# Re-subscribe if a feed that HAD been delivering goes this long without a
# push. order_book_collector.py learned the same lesson (its _watchdog
# re-subscribes on a data timeout): an OpenD subscription can stop delivering
# without any error surfacing, and a frozen heatmap looks exactly like a quiet
# book, so nothing about the picture tells you it happened.
#
# Only silence *after* the feed has proven itself counts. Before the first
# push there is nothing to distinguish "subscription is dead" from "market is
# closed", and re-subscribing on that would churn all night for no reason --
# the DB fallback already covers that case.
_PUSH_STALE_SECS = 90.0

# Padding on both ends of a database range, to cover the two clocks a range
# query straddles: latest_ts()/earliest_ts() answer in the frame the index is
# built on (the stored local clock), while bucketed_snapshots() trims its
# result in the aligned frame. The two differ by the local clock error, which
# grows about 40 ms an hour and reached 1.6 s before the last correction. A
# one-second bound used to be enough because the two frames were the same one;
# without this pad the newest column silently stops being drawn once the
# machine has drifted more than a second.
_RANGE_CLOCK_PAD = timedelta(seconds=10)

# How long a price-band rebuild waits before refilling the window from the
# database. Long enough that a burst of rebuilds costs one query -- the open
# produced two inside four minutes on 2026-11-05 -- and short enough that the
# panel is not visibly empty while it waits. The query itself measured 0.37 s
# for an hour at a 1 s bucket.
_REFILL_DEBOUNCE_MS = 600

# How long a render waits so a BURST of pushes costs one render, not one each.
#
# _on_push used to render on every push. The budget it was written against is
# in _on_tick: "~3.3 pushes/s (measured)" -- which was the stale number, not
# the feed: feeds.order_book_store already recorded 6.7 books/s at the RTH
# peak. Re-measured 2026-11-24 from db/order_book.db, RTH 09:30-11:50, where
# the two live symbols stored 60,454 snapshots (US.QQQ, 7.2/s) and 57,422
# (US.SOXL, 6.8/s). Taken over the whole day instead -- overnight and
# pre-market included, as the first version of this comment did -- the same
# tables hold 236,379 and 229,060, which averages a misleading 5.6/s across
# hours when there is nothing to push.
#
# The rate is only half of it. They arrive in BURSTS: the median gap between
# two stored snapshots is 14 ms against 304 ms at p95, i.e. several books land
# within a few milliseconds and then nothing for ~300 ms. Collapsing a burst
# into one repaint is most of what this buys. The ceiling it sets -- 10
# renders a second -- is still more than a grid whose columns are
# Col(s) = 1 s wide can show.
_RENDER_COALESCE_MS = 100

# How long a marker redraw waits, for the same reason and a different cost.
#
# Here the call rate was never the problem: _redraw_orderflow_markers reruns
# iceberg, spoof, stacked-imbalance and absorption detection FROM SCRATCH over
# the whole _raw_snaps window, so one call is expensive. One Col(s) tick fires
# it twice -- once from _on_tick, then again from _on_absorb_ready when the
# tick's own _load_absorb_ticks worker returns -- and coalescing is what
# removes the second full pass. py-spy on the live viewer, 3001 samples over
# 25 s on 2026-11-24, put the detectors reached through this function at 14.2%
# of the whole process, the largest single block.
#
# 250 ms is a quarter of a default column, so markers still re-anchor well
# inside the roll they belong to, which is the invariant
# tests/analysis/test_liq_hm_marker_refresh.py exists to guard.
_MARKER_COALESCE_MS = 250


def _clock_correction(svr_bid: float | None, svr_ask: float | None,
                      now: float) -> float:
    """Seconds to add to this machine's clock to get the aligned one.

    *svr_bid* / *svr_ask* are the merged book's two server stamps, *now* the
    time.time() the push was handled at. The later of the two stamps wins, on
    the same reasoning as feeds.order_book_store._newer_svr: a push that
    refreshes one side leaves the other side's cached stamp standing.

    Returns 0.0 when the push carried neither -- a feed that does not send
    them leaves the old behaviour in place rather than being guessed at. A
    zero stamp counts as absent; the proto uses it to mean "unchanged".
    """
    vals = [v for v in (svr_bid, svr_ask) if v]
    if not vals:
        return 0.0
    return max(vals) - SERVER_LEAD_SECS - now

# Spoof marker symbols — explicit QPainterPath so orientation is version-agnostic.
# Qt painter Y increases downward: y=-0.5 is visually top, y=+0.5 is visually bottom.
def _make_triangle(up: bool) -> QPainterPath:
    path = QPainterPath()
    if up:   # ▲  apex at top
        path.moveTo( 0.0, -0.5)
        path.lineTo( 0.5,  0.5)
        path.lineTo(-0.5,  0.5)
    else:    # ▼  apex at bottom
        path.moveTo( 0.0,  0.5)
        path.lineTo( 0.5, -0.5)
        path.lineTo(-0.5, -0.5)
    path.closeSubpath()
    return path

_SYM_UP   = _make_triangle(True)   # bid spoof  ▲
_SYM_DOWN = _make_triangle(False)  # ask spoof  ▼

N_PRICE      = 100   # price bins (y-resolution)
COL_SECS_DEF = 1     # seconds per column -- ORDER_BOOK is push-driven, not
                      # polled, so 1s keeps the heatmap visually current;
                      # adjustable via the "Col(s)" spinbox (range 1-300)
# Ceiling on columns drawn when replaying history from the database. The grid
# itself is cheap (100 bins x 8 B x 2 sides = 1.6 KB a column), but the query
# is not: a 1s bucket over the retained history selects 105k snapshots and
# measured 73s / 192MB, against 0.6s for anything 5s or coarser. Ranges are
# coarsened to land under this, which also keeps columns above a pixel wide --
# 4000 of them already exceeds the panel's width.
MAX_HIST_COLS = 4000

# Preset ranges for the history replay, in seconds. None = everything retained.
# Index into this list IS the combo box's index -- _on_hist_range_changed
# reads HIST_RANGES[idx] -- so "Live" has to stay first, and the rest stay in
# ascending order because that is the order the dropdown shows.
#
# 1h is the longest range that still draws a column per second at the default
# Col(s): 2h already has to coarsen to 2 s to stay under MAX_HIST_COLS.
HIST_RANGES = [("Live", 0), ("30m", 1800), ("1h", 3600), ("2h", 7200),
               ("6h", 21600), ("1d", 86400), ("All", None)]

# After this long in one query, the status line stops saying only "loading"
# and starts saying why. Short enough that a warm 1d (3.06 s, see
# _HistoryWorker) never shows it, long enough that a cold 30m does -- and a
# cold 30m is already 78-139 s, which is where "is it frozen?" starts.
_HIST_SLOW_HINT_SECS = 20

MAX_COLS_DEF = 240  # columns kept in memory  (4 min at 1 s/col -- raise via
                      # the "History" spinbox, range 60-1440, for more
                      # lookback at the cost of a wider/denser grid)
_NEAR_TOUCH_MIN_LEVELS = 5    # always keep at least this many levels/side,
                              # even if the very first gap looks large
_NEAR_TOUCH_MAX_LEVELS = 60   # hard cap. The comment here used to call this
                              # "a full L2 snapshot's per-side depth", which
                              # it is not: measured over 64,020 one-sided
                              # calls, 87.3% arrive with more than 60 levels
                              # and QQQ runs a median of 96 a side (max 115).
                              # So this clamps almost always, and the cutoff
                              # search below it only decides anything on the
                              # books that stop short of 60 on their own.
_NEAR_TOUCH_MAD_MULT   = 8.0  # gap must exceed median + this many MADs to
                              # count as an outlier -- generous on purpose,
                              # this only needs to catch a level that's
                              # dramatically farther out than its neighbours
                              # (e.g. a stub quote $65 away), not flag normal
                              # unevenness in real resting-depth spacing
_WINDOW_SHRINK_FACTOR  = 0.5  # rebuild (tighten) if the freshly-computed
                              # near-touch band is narrower than this
                              # fraction of the current window -- otherwise
                              # a window only ever grows: once an early wide
                              # snapshot (e.g. a stub order that has since
                              # been cancelled) sets a wide band, the book
                              # can stay genuinely tight forever after while
                              # price never drifts close enough to the old
                              # band's edges to trigger the grow-only checks
                              # below, leaving most of the view permanently
                              # empty around a thin sliver of real depth


# ── data helpers ───────────────────────────────────────────────────────────────

def _query_latest_snapshot(code: str) -> list[dict]:
    """Return all rows from the most recent OB push for *code*.

    Row count depends on the account's quote depth entitlement (e.g. up to
    60 BID + 60 ASK for US LV2) -- no LIMIT is applied here, so whatever the
    collector stored for that timestamp comes back in full.

    This used to say the store "uses a plain sqlite3 connection (no URI
    mode) to avoid Windows path issues". That is no longer true: read_only
    now opens `<uri>?mode=ro` precisely because the plain connection was
    writable, so read_only=True named one thing and did another. The
    Windows path worry it recorded did not materialise -- Path.as_uri()
    handles the drive letter and the spaces -- and the explicit
    _DB_PATH.exists() check below is what keeps the stricter connection
    from raising on a machine where the collector has never run.

    ts is included so callers can use it for iceberg/spoof detection.
    """
    if not _DB_PATH.exists():
        return []
    try:
        from feeds.order_book_store import OrderBookStore
        with OrderBookStore(_DB_PATH, read_only=True) as store:
            return store.latest_snapshot(code)
    except Exception:
        return []


_TICK_DB_PATH = pathlib.Path(__file__).parent.parent / "db" / "ticks.db"


def _query_ticks(code: str, start: datetime, end: datetime) -> list[dict]:
    """Return tick records for *code* in [start, end) from ticks.db."""
    if not _TICK_DB_PATH.exists():
        return []
    try:
        from feeds.tick_store import TickStore
        store = TickStore(_TICK_DB_PATH, read_only=True)
        rows  = store.query_ticks(code, start, end)
        store.close()
        return rows
    except Exception as exc:
        print(f"[QueryTicks] ERROR: {exc}", flush=True)
        return []


# ── background query workers ──────────────────────────────────────────────────

class _AbsorbTickWorker(QThread):
    """Load ticks for the current display window in a background thread."""
    done = pyqtSignal(list)   # emits list[dict]

    def __init__(self, code: str, start: datetime, end: datetime) -> None:
        super().__init__()
        self._code  = code
        self._start = start
        self._end   = end

    def run(self) -> None:
        self.done.emit(_query_ticks(self._code, self._start, self._end))


class _SnapshotWorker(QThread):
    """Fetch the latest OB snapshot in a background thread to avoid UI stalls."""
    done = pyqtSignal(list)   # emits list[dict] (may be empty)

    def __init__(self, code: str) -> None:
        super().__init__()
        self._code = code

    def run(self) -> None:
        self.done.emit(_query_latest_snapshot(self._code))


class _WindowPrefillWorker(QThread):
    """Fetch one snapshot per Col(s) bucket to fill the live rolling window.

    The old pre-fill asked for the last 5 snapshots -- under a second of chart
    at the feed's ~6/s. Leaving a replay therefore dropped straight back to a
    blank panel that took max_cols seconds to rebuild, losing whatever had
    happened in between. Bucketing by Col(s) instead fills every visible column
    from the collector's database in one query: 240 columns measured 25ms,
    1440 columns 138ms.
    """
    done = pyqtSignal(list)   # emits list[list[dict]], oldest first

    def __init__(self, code: str, cols: int, bucket_secs: int) -> None:
        super().__init__()
        self._code = code
        self._cols = cols
        self._bucket = max(1, bucket_secs)

    def run(self) -> None:
        out: list = []
        try:
            from feeds.order_book_store import OrderBookStore
            with OrderBookStore(_DB_PATH, read_only=True) as store:
                newest = store.latest_ts(self._code)
                if newest is not None:
                    start = newest - timedelta(
                        seconds=self._cols * self._bucket)
                    out = store.bucketed_snapshots(
                        self._code, start - _RANGE_CLOCK_PAD,
                        newest + _RANGE_CLOCK_PAD, self._bucket)
                    # The pad can hand back more columns than the window
                    # holds; the newest are the ones worth keeping, and
                    # _push_column would roll the rest off anyway.
                    out = out[-self._cols:]
        except Exception as exc:
            print(f"[liqhm] window prefill failed: {exc}", flush=True)
        self.done.emit(out)


class _HistoryWorker(QThread):
    """Run the replay's range query off the GUI thread.

    _load_history used to make this call inline, so the whole window was
    dead for its duration -- no repaint, no pan, and no way back to Live.
    What it costs is almost entirely the page cache: the 30m preset that
    started this measured 78-139 s cold against 0.4 s warm. (Those two are
    carried over from the session that found it and were NOT re-measured
    here. A cold 6h was timed at 171 s on 2026-12-01, but at a bucket of 1,
    which no preset sends -- see below -- so it is not a preset's cost
    either. The long presets have no clean cold number at all: 1d came back
    in 69 minutes and All in 98, both with another scan of the same file
    running, which makes them an upper bound on a contended machine rather
    than what the preset costs. Do not quote them as the preset's cost.)

    Threading only pays if the blocking part lets go of the GIL. It does:
    sqlite3 releases it around its own stepping, and the Python half that
    follows -- json.loads per row, a median 120 dicts a snapshot over a
    recent window on QQQ and ~172 reaching back over older ones -- holds it
    only between interpreter switches.

    Measured 2026-12-01 against this database, WARM, which is the hard case:
    cold the sqlite read dominates and the GIL is released for all of it.
    The metric is the gap between ticks of a 20 ms GUI-thread QTimer, since
    what "froze" means is the longest stall and a mean rate hides it. An
    idle arm is there because 20 ms on Windows is not free. Every preset,
    with the bucket derived the way run() derives it:

        preset  bucket   cols   query   idle MAX   threaded MAX   blocking
        30m       1     1,808   0.25 s   21.5 ms      26.1 ms     0 ticks
        6h        6     3,602   1.03 s   21.7 ms      40.4 ms     0 ticks
        1d       22     3,878   3.06 s   21.4 ms      54.7 ms     0 ticks
        All     142     2,139   9.05 s   21.7 ms      29.4 ms     0 ticks

    No stall over 100 ms anywhere in the threaded column. "0 ticks" is not
    shorthand: the blocking arm's single gap is the whole query, 8.8 s on
    All, and that is the thing being removed.

    What bounds the threaded column is not the warm/cold choice but
    MAX_HIST_COLS: since bucket > span / 4000, no range at any Col(s) can
    return 4000 columns. The widest preset is 1d, not All -- All coarsens
    itself to a 142 s bucket and comes back with half as many columns -- so
    1d is where that ceiling is actually tested. An earlier run of this
    probe hardcoded bucket 1 and so measured 21,606 columns for "6h": that
    configuration does score worse (93% with one ~200 ms stall), but no
    preset can ask for it.

    Every arm ran under QT_QPA_PLATFORM=offscreen, so this is the rate at
    which queued work reached the GUI thread, not a repaint rate. The main
    thread is close to idle during a replay anyway -- the column timer and
    the feed are both stopped -- but the on-screen figure is untested.

    A result that is no longer wanted is dropped by _retire_worker's
    disconnect and nothing else -- see _on_history_ready for why there is no
    generation counter beside it.
    """
    done = pyqtSignal(object)   # (snaps, bucket, error message | None)

    def __init__(self, code: str, secs, col_secs: int) -> None:
        super().__init__()
        self._code     = code
        self._secs     = secs       # None means "everything retained"
        self._col_secs = col_secs   # Col(s), read on the GUI thread

    def run(self) -> None:
        # Imported here, not at module scope, so a test can monkeypatch the
        # store: the name is looked up when run() executes rather than bound
        # once at import.
        from feeds.order_book_store import OrderBookStore
        try:
            with OrderBookStore(_DB_PATH, read_only=True) as store:
                newest = store.latest_ts(self._code)
                oldest = store.earliest_ts(self._code)
                if newest is None or oldest is None:
                    self.done.emit(([], 0,
                                    "no stored snapshots for this code"))
                    return
                start = oldest if self._secs is None else max(
                    oldest, newest - timedelta(seconds=self._secs))
                span = max(1.0, (newest - start).total_seconds())
                bucket = max(self._col_secs, int(span // MAX_HIST_COLS) + 1)
                # bucketed_snapshots materialises its result, so this
                # outlives the connection the `with` is about to close.
                snaps = store.bucketed_snapshots(
                    self._code, start - _RANGE_CLOCK_PAD,
                    newest + _RANGE_CLOCK_PAD, bucket)
        except Exception as exc:
            self.done.emit(([], 0, f"history query failed: {exc}"))
            return
        self.done.emit((snaps, bucket, None))


class _PushBridge(QObject):
    """Carries ORDER_BOOK pushes from the moomoo SDK thread to the GUI thread.

    The SDK calls on_recv_rsp on its own socket thread. Touching widgets or
    numpy grids from there is a data race, so the handler does nothing but
    merge and emit; Qt delivers the signal as a queued connection, so the slot
    runs on the GUI thread. This is what lets the heatmap repaint on the push
    itself instead of polling the database for it.
    """
    # code, snap rows, push wall-clock, clock correction in seconds.
    #
    # The correction is (aligned time - this machine's time) for this push, or
    # 0.0 when the push carried no server stamp. The wall-clock stays raw
    # because _PUSH_STALE_SECS compares it against time.time(); the correction
    # travels beside it so the column this push paints is filed on the same
    # clock as the database path's columns.
    snapshot = pyqtSignal(str, object, float, float)


# Keep-alive list for workers whose owner discarded them while still running.
_PENDING_WORKERS: list[QThread] = []


def _retire_worker(worker: QThread) -> None:
    """Detach a worker whose result is no longer wanted.

    Dropping the last Python reference to a QThread while it is still
    running calls its C++ destructor on a live thread, which makes Qt abort
    the process with "QThread: Destroyed while thread is still running".
    These workers run one blocking read with no event loop, so they always
    finish on their own shortly; just disconnect the signal (so no stale
    callback touches a dead window) and, if still running, hold a reference
    until `finished` confirms the OS thread actually exited.
    """
    try:
        worker.done.disconnect()
    except Exception:
        pass
    if worker.isRunning():
        _PENDING_WORKERS.append(worker)
        worker.finished.connect(lambda: _PENDING_WORKERS.remove(worker))


# ── color renderers ────────────────────────────────────────────────────────────

_COLOR_NORM_PCT = 99.0   # brightness reference = this percentile, not the max


def _percentile_norm(log_g: np.ndarray, pct: float = _COLOR_NORM_PCT) -> np.ndarray:
    """Normalize log-volume to [0, 1], clipped, using a high percentile of the
    nonzero values as the "100% bright" reference instead of the single max.

    Normalizing against grid.max() means one outlier block (a big resting
    order, an iceberg, a large snapshot elsewhere in the loaded history)
    sets the brightness ceiling for the *entire* heatmap -- ordinary top-of-
    book size near the current touch is real and present in the data but
    renders too dim to see next to it (reported: "no orders near the touch
    but the order book shows them"). The 99th percentile is still driven by
    genuinely large levels, just not by a single extreme one; anything above
    it clips to full brightness rather than desaturating everything below.
    """
    nonzero = log_g[log_g > 0]
    if nonzero.size == 0:
        return log_g
    ref = float(np.percentile(nonzero, pct))
    if ref <= 0:
        ref = float(log_g.max())
    return np.clip(log_g / ref, 0.0, 1.0).astype(np.float32)


def _hot_rgba(grid: np.ndarray, gamma: float = 1.0) -> np.ndarray | None:
    """Combined bid+ask: black → purple → amber → yellow.

    gamma > 1 suppresses midtones — only the densest zones remain bright.
    gamma < 1 boosts midtones — weaker zones become more visible.
    """
    if grid.max() <= 0:
        return None
    log_g = np.log1p(grid)
    norm  = _percentile_norm(log_g)
    if gamma != 1.0:
        np.power(norm, gamma, out=norm)
    rgba  = np.zeros((*norm.shape, 4), dtype=np.uint8)

    m = norm < 0.25
    t = norm[m] / 0.25
    rgba[m, 0] = (t * 60).astype(np.uint8)
    rgba[m, 2] = (t * 140).astype(np.uint8)

    m = (norm >= 0.25) & (norm < 0.5)
    t = (norm[m] - 0.25) / 0.25
    rgba[m, 0] = (60  + t * 100).astype(np.uint8)
    rgba[m, 2] = (140 + t * 60 ).astype(np.uint8)

    m = (norm >= 0.5) & (norm < 0.75)
    t = (norm[m] - 0.5) / 0.25
    rgba[m, 0] = (160 + t * 95 ).astype(np.uint8)
    rgba[m, 1] = (t   * 80     ).astype(np.uint8)
    rgba[m, 2] = (200 - t * 200).astype(np.uint8)

    m = norm >= 0.75
    t = (norm[m] - 0.75) / 0.25
    rgba[m, 0] = 255
    rgba[m, 1] = (80 + t * 155).astype(np.uint8)
    rgba[m, 2] = 0

    rgba[..., 3]         = np.clip((norm * 200 + 20).astype(np.uint8), 0, 220)
    rgba[norm < 0.02, 3] = 0
    return rgba


def _single_rgba(grid: np.ndarray, hex_color: str,
                 gamma: float = 1.0) -> np.ndarray | None:
    """Single-hue intensity map for bid or ask separately.

    Computed on the OCCUPIED cells only, which is most of the saving here.
    The grid is mostly empty by construction: the painted band is
    `(hi - lo) + max(hi - lo, mid * 2%)` wide while near-touch depth spans a
    fraction of that, so on QQQ about 9.7% of cells hold anything. Running
    log1p, the percentile normalisation and the gamma curve over the whole
    720x240 array spent most of its time on zeros.

    The result is byte-identical, not merely close, and that is a property
    of the arithmetic rather than a tolerance:

      * log1p(0) is exactly 0, so an empty cell contributes nothing to the
        percentile either way -- _percentile_norm already selects on
        `log_g > 0`, and log1p(x) > 0 exactly when x > 0.
      * 0 / ref clips to 0.0, and 0 ** gamma is 0 for any gamma > 0, so an
        empty cell normalises to 0.
      * alpha for a 0 is 0 twice over: int(0 * 180) is 0, and the
        `norm < 0.02` cut would zero it regardless.

    So an empty cell is alpha 0 under both versions, and the RGB channels
    are a constant fill either way. Pinned in
    tests/analysis/test_liq_hm_grid_fidelity.py against the dense version,
    with np.array_equal and no tolerance.

    Input is accumulated volume, so non-negative. A negative cell would put
    a NaN through log1p in the old version and be treated as empty here;
    nothing in the grid can produce one (_paint_column only ever adds).

    Measured on a real 720x240 QQQ grid at gamma 5.0: 7.085 ms -> 1.549 ms
    per side. The win shrinks as the grid fills -- 5.4x at 10% occupancy,
    1.6x at 55%, 1.1x at 91% -- and never turns into a loss.
    """
    if grid.max() <= 0:
        return None
    occupied = grid > 0
    vals = np.log1p(grid[occupied])
    ref  = float(np.percentile(vals, _COLOR_NORM_PCT))
    if ref <= 0:
        # Unreachable while grid.max() > 0 -- kept because the dense version
        # has the same fallback and this has to match it, not improve on it.
        ref = float(vals.max())
    norm = np.clip(vals / ref, 0.0, 1.0).astype(np.float32)
    if gamma != 1.0:
        np.power(norm, gamma, out=norm)
    c     = QColor(hex_color)
    rgba  = np.zeros((*grid.shape, 4), dtype=np.uint8)
    rgba[..., 0] = c.red()
    rgba[..., 1] = c.green()
    rgba[..., 2] = c.blue()
    alpha = np.clip((norm * 180).astype(np.uint8), 0, 180)
    alpha[norm < 0.02] = 0
    # reshape(-1, 4), NOT rgba[..., 3].ravel(): the alpha channel of a 3-D
    # array is a strided view, and ravel() on a non-contiguous view returns
    # a COPY -- the assignment would land in a temporary and be discarded,
    # leaving every cell at alpha 0. reshape on the contiguous base gives a
    # real view, so this writes through.
    rgba.reshape(-1, 4)[occupied.ravel(), 3] = alpha
    return rgba


def _bright_norm(src: np.ndarray, gamma: float) -> np.ndarray:
    """`_percentile_norm(log1p(src)) ** gamma`, on the occupied cells only.

    The same saving _single_rgba takes, for the brightness the wall
    ranking reads. The grid is mostly empty by construction -- measured on
    the real QQQ grid, 10.8% of bid cells and 11.9% of ask cells hold
    anything, 22.4% when the two are combined -- so running log1p, the
    percentile normalisation and the gamma curve over the whole 720x240
    array spends most of its time on zeros.

    SCATTERED BACK, NOT RETURNED SPARSE, and that is the one thing this
    differs from _single_rgba in. The caller takes
    `norm[lo:hi].mean(axis=0)`, so an empty cell is in the DENOMINATOR and
    has to be present as a zero. In _single_rgba an empty cell only ever
    becomes alpha 0, which is why that one can leave the array alone.

    THE EQUALITY IS BYTE-FOR-BYTE, and it is a property of the arithmetic
    rather than a tolerance:

      * log1p(0) is exactly 0, and log1p(x) > 0 exactly when x > 0, so
        `log_g[log_g > 0]` and `log1p(src[src > 0])` select the same values
        in the same C order -- the percentile sees an identical array and
        returns an identical `ref`. (Checked down to subnormals: no
        positive input is flattened to 0 by log1p, which would otherwise
        put an extra zero into the percentile's input.)
      * 0 / ref clips to 0.0, and 0 ** gamma is 0 for any gamma > 0, so an
        empty cell normalises to 0 either way.
      * when nothing is positive, _percentile_norm returns its input
        untouched -- float64 from log1p, not float32 -- so this returns
        log1p(src) rather than a zero array of its own.

    TWO PRECONDITIONS, both held by the callers rather than by the maths:

      * `src >= 0`. It is accumulated volume and _paint_column only ever
        adds. A NaN or a value below -1 would put a NaN through the dense
        version and be treated as empty here.
      * `gamma > 0`. np.power(0, 0) is 1, which would make every empty
        cell full-bright in the dense version and leave it at 0 here. The
        control's range starts at 0.2, and
        test_the_gamma_control_cannot_reach_zero is what keeps it there --
        the same dependency _single_rgba has already been shipping.

    WHY THE TEST FOR THIS CANNOT BE COPIED FROM _single_rgba's. That one
    compares `(norm * 180).astype(uint8)` with everything under 0.02
    zeroed, which quantises the last ulp away. What comes out of here is
    compared against _WALL_MIN_BRIGHT and then sorted, so one ulp can flip
    which level gets a label. The equivalence test asserts on the returned
    array AND on the `mean(axis=0)` the caller takes from it.

    Measured on the bench, five interleaved rounds against the dense form:
    the wall-label path's own time falls about 47%, around 2.1 s per 300
    simulated seconds, with the 1,257 labels' text and coordinates
    byte-identical in every round. Total CPU moves -4.1% with a paired
    interval of [-8.2%, +0.0%] -- not demonstrated at that sample size,
    and not the reason for the change.
    """
    nz = src > 0
    vals = np.log1p(src[nz])
    if vals.size == 0:
        return np.log1p(src)
    ref = float(np.percentile(vals, _COLOR_NORM_PCT))
    if ref <= 0:
        # Unreachable while anything is positive -- kept because the dense
        # version has the same fallback and this has to match it, not
        # improve on it. Its `log_g.max()` over the whole grid is this
        # `vals.max()` whenever no cell is negative.
        ref = float(vals.max())
    v = np.clip(vals / ref, 0.0, 1.0).astype(np.float32)
    if gamma != 1.0:
        np.power(v, gamma, out=v)
    norm = np.zeros(src.shape, dtype=np.float32)
    norm[nz] = v
    return norm


def _near_touch_cutoff(
    prices_from_touch: list[float],
    min_keep: int = _NEAR_TOUCH_MIN_LEVELS,
    max_keep: int = _NEAR_TOUCH_MAX_LEVELS,
    mad_mult: float = _NEAR_TOUCH_MAD_MULT,
) -> list[float]:
    """Keep consecutive depth levels outward from the touch until a gap that's
    a clear outlier relative to the typical inter-level spacing seen so far.

    prices_from_touch: one side's levels, nearest-to-touch first (bids sorted
    descending or asks sorted ascending). Returns a prefix of that list --
    everything from the first outlier gap onward is dropped.

    Adaptive alternative to a fixed level count: a tightly-clustered book
    keeps more levels (more of the real depth is visible), a book with a
    stub/block order sitting far from the touch cuts off right before it,
    regardless of what position that happened to be at. Median + MAD (not
    mean/stddev) because a single huge outlier gap would otherwise blow out
    the very average it's being compared against.

    HOW OFTEN AND HOW BIG. This docstring used to say "O(n) on <=60 levels,
    called only when the price band is first set or rebuilt (not on every
    tick) -- negligible cost either way". All four claims were wrong, and
    they are why the function went unexamined:

      * It runs on EVERY push. _maybe_init_price_range calls it twice (one
        side each) before any of its own conditions are tested, and _on_push
        calls that unconditionally -- about 6.5 times a second.
      * 87.3% of one-sided calls arrive with more than max_keep levels
        (64,020 calls, US.QQQ and US.SOXL, six days). QQQ runs a median of
        96 levels a side, up to 115.
      * The loop is O(n^2) -- each iteration re-examines every gap so far.
        It measures near-linear up to n=320 though, so the quadratic term is
        not what cost anything in this range.
      * It was 3.4-3.9 ms per push, 1.6-1.8% of a core at QQQ's push rate.
        Not negligible. Almost all of it was np.median's per-call overhead,
        repeated ~82 times a push over arrays of at most 115 elements.

    TWO SHORTCUTS, BOTH EXACT. Neither changes which levels are kept; see
    tests/analysis/test_near_touch_cutoff.py, which holds the old
    implementation as an oracle and compares against it.

      * `threshold >= med` always (gaps are absolute, so med >= 0; with
        mad > 0 the threshold adds a non-negative term, and with mad == 0 it
        is max(med*5, 0.05)). A gap no larger than the median therefore
        cannot break, and the second median -- the MAD -- need not be
        computed at all. That skips it on 74% of iterations. The guard on
        mad_mult only matters for a negative multiplier, which no caller
        passes but which would invert the inequality.
      * Once `keep` reaches max_keep the answer is fixed: keep never
        decreases and the return value is clamped to it either way. 47.5%
        of calls get there.

    Holding the gaps sorted makes the median a lookup rather than a
    partition. Together: 3.4-3.9 ms per push down to 0.084.

    WHAT THE RULE ACTUALLY IS, IN PRODUCTION. On a one-cent grid the gap
    multiset is dominated by 0.01, so `mad` is zero on 93.3% of iterations
    and the branch that decides 64.7% of breaks is the fallback,
    `gap > max(5 * median_gap, $0.05)`. Turning mad_mult does nothing most
    of the time -- worth knowing before tuning it.

    Input is prices: positive and finite. With a NaN among an odd number of
    gaps np.median forces NaN through while a sort does not, so the oracle
    in the test file and this implementation are only claimed to agree on
    finite input.
    """
    n = len(prices_from_touch)
    if n <= min_keep:
        return prices_from_touch
    gaps = [abs(b - a) for a, b in zip(prices_from_touch,
                                       prices_from_touch[1:])]
    keep = min_keep
    if keep < max_keep:
        hist = sorted(gaps[:min_keep - 1])
        for i in range(min_keep - 1, len(gaps)):
            gap = gaps[i]
            bisect.insort(hist, gap)
            k = len(hist)
            med = (hist[k // 2] if k % 2
                   else (hist[k // 2 - 1] + hist[k // 2]) / 2)
            if gap > med or mad_mult < 0.0:
                devs = sorted([abs(x - med) for x in hist])
                mad = (devs[k // 2] if k % 2
                       else (devs[k // 2 - 1] + devs[k // 2]) / 2)
                threshold = (med + mad_mult * mad if mad > 0
                             else max(med * 5.0, 0.05))
                if gap > threshold:
                    break
            keep = i + 2   # i+1 gaps examined so far -> i+2 prices included
            if keep >= max_keep:
                break
    return prices_from_touch[:min(keep, max_keep)]


def _calc_col_mid(snap: list[dict]) -> float | None:
    """Compute mid-price from one OB snapshot.  Returns None when snap is empty."""
    bid_prices = [r["price"] for r in snap if r["side"] == "BID"]
    ask_prices = [r["price"] for r in snap if r["side"] == "ASK"]
    col_bid = max(bid_prices) if bid_prices else None
    col_ask = min(ask_prices) if ask_prices else None
    if col_bid is not None and col_ask is not None:
        return (col_bid + col_ask) / 2.0
    return col_bid if col_bid is not None else col_ask


def _calc_depth_label(snap: list[dict],
                      best_bid: float, best_ask: float,
                      target: float) -> str:
    """Return depth-to-cursor annotation string.

    '[spread]' when target is inside the spread.
    'eat↑ N'  when target is above best_ask (N = ask volume to consume).
    'eat↓ N'  when target is below best_bid (N = bid volume to consume).
    """
    if best_bid < target < best_ask:
        return "[spread]"
    if target >= best_ask:
        vol = sum(
            r["volume"] for r in snap
            if r["side"] == "ASK" and best_ask <= r["price"] <= target
        )
        return f"eat↑ {vol:,.0f}"
    vol = sum(
        r["volume"] for r in snap
        if r["side"] == "BID" and target <= r["price"] <= best_bid
    )
    return f"eat↓ {vol:,.0f}"


def _blend(color_rgb: tuple, alpha: float) -> str:
    """Blend color onto chart background at given alpha; return hex string."""
    bg = (13, 17, 23)  # _BG = "#0d1117"
    r = int(bg[0] * (1 - alpha) + color_rgb[0] * alpha)
    g = int(bg[1] * (1 - alpha) + color_rgb[1] * alpha)
    b = int(bg[2] * (1 - alpha) + color_rgb[2] * alpha)
    return f"#{r:02x}{g:02x}{b:02x}"


# ── custom time axis ───────────────────────────────────────────────────────────

class _TimeAxisItem(pg.AxisItem):
    """Bottom axis showing HH:MM labels derived from column timestamps."""

    def __init__(self) -> None:
        super().__init__(orientation="bottom")
        self._col_ts: list[datetime] = []

    def update_timestamps(self, ts_list: list[datetime]) -> None:
        self._col_ts = ts_list[:]

    def tickStrings(self, values, scale, spacing) -> list[str]:
        result = []
        for v in values:
            i = int(round(v))
            if 0 <= i < len(self._col_ts):
                result.append(self._col_ts[i].strftime("%H:%M"))
            else:
                result.append("")
        return result


# ── main window ────────────────────────────────────────────────────────────────

class LiqHmWindow(QWidget):
    """Floating liquidity heatmap: resting OB depth as a real-time price×time image.

    Iceberg and spoof markers are overlaid on the same price×time canvas so
    that detected order-flow events can be read in context of resting liquidity.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("Liquidity Heatmap")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(1000, 460)

        self._code: str  = ""
        self._live: bool = True
        # Push path. _ob_ctx/_ob_sub_code are None until a subscription is up;
        # when it is, the DB poll timer stops fetching and only rolls columns,
        # and _on_push does the painting. _push_ok records whether the feed has
        # actually delivered, so a silent subscribe failure can fall back to
        # polling rather than leaving a frozen heatmap.
        self._ob_ctx = None
        self._ob_sub_code: str | None = None
        self._push_bridge = _PushBridge(self)
        self._push_bridge.snapshot.connect(self._on_push)
        # Seconds of history being replayed from the DB, or None for "all".
        # Live mode is _hist_secs is False -- distinct from 0/None, both of
        # which are meaningful range values.
        self._hist_secs: object = False
        # Column width of the current replay, in seconds. Wider than Col(s),
        # since ranges are coarsened -- anything that reasons about how much
        # time a column covers has to use this one while replaying.
        self._hist_bucket: int = 0
        self._push_ok: bool = False
        self._last_push_ts: float = 0.0   # time.time() of the last push
        # Seconds to add to this machine's clock to get the aligned one. Set
        # from each push that carries a server stamp; stays 0.0 on a feed that
        # does not, which is the old behaviour.
        self._clock_corr: float = 0.0

        # Rolling grid (index 0 = oldest visible column)
        # BOTH dimensions here can disagree with the controls that
        # actually govern them, and neither constant is consulted again:
        # the stored settings are max_cols=720 against MAX_COLS_DEF=240,
        # and the bin count is derived from the price window rather than
        # from N_PRICE at all. This array is safe for exactly one reason --
        # _bin_size is still 0.0, and every reader of the grid except
        # _paint_column is behind a `bin_size <= 0` guard. _paint_column is
        # reachable only through _push_column, and nothing pushes before
        # set_code() has run -- which calls _reset_grid() in the same
        # breath as setting _code, reallocating from the controls.
        #
        # (Not "every caller of _push_column runs _maybe_init_price_range
        # first": the push branch of _on_tick does not. The guarantee comes
        # from set_code, not from the call sites.)
        self._bid_grid = np.zeros((MAX_COLS_DEF, N_PRICE), dtype=np.float64)
        self._ask_grid = np.zeros((MAX_COLS_DEF, N_PRICE), dtype=np.float64)
        self._col_ts:  list[datetime] = []

        # Raw snapshot buffer for iceberg / spoof / imbalance detection,
        # held ONE LIST PER COLUMN rather than as one flat list of rows.
        # Each row is still {ts, seq, side, price, volume}.
        #
        # Why per column. The flat list was trimmed by rebuilding it --
        # `[s for s in self._raw_snaps if s["ts"] >= cutoff]` -- once per
        # column roll, which at Col(s)=1 is once a second over ~840k rows
        # (720 columns x ~1,170 rows on QQQ): 63 ms of GUI thread per second
        # spent copying a list to drop its oldest 0.1%. Grouped by column the
        # same trim is a popleft. The second reader paying for the flat shape
        # was detect_stacked_imbalance, which walks every row on every redraw
        # to find the few that are not already in its per-column cache --
        # 43 ms a pass against 0.1 ms when whole columns can be skipped.
        #
        # One entry per column, ALWAYS, including columns that record no rows
        # (see _push_column's is_fill). That is what keeps index i here the
        # same column as index i in _col_ts, so the two can be popped
        # together and never drift. Everything that writes _col_ts must write
        # here too -- including _load_history, which appends to _col_ts
        # directly instead of going through _push_column.
        self._snap_cols: deque[list[dict]] = deque()
        # Rows currently held, maintained incrementally. `has_book` asks
        # whether there is a book at all, and len(self._snap_cols) is the
        # wrong answer to that: a replay fills _col_ts with columns that
        # deliberately record nothing, so the deque is non-empty while the
        # book is empty.
        self._snap_rows: int = 0
        # Arrival order within a column, since every push in one shares that
        # column's timestamp. Initialised here as well as in _reset_grid:
        # __init__ never calls _reset_grid, so a future append path that runs
        # before the first reset would raise AttributeError. Unreachable today
        # (_needs_init gates the bulk fill, and a bare _push_column dies on
        # bin_size == 0 first), which is exactly why it is worth pinning.
        self._snap_seq: int = 0
        # Stacked-imbalance zones already computed, one entry per column.
        # Created on first use, because orderflow_detect is imported lazily
        # here as it is everywhere else in this file, and DROPPED rather than
        # emptied wherever _raw_snaps is -- so no reset path needs an import
        # either. See StackedImbalanceCache for what it may and may not hold.
        self._simb_cache = None

        # Best bid / ask from the most recent snapshot (盘口)
        self._best_bid: float | None = None
        self._best_ask: float | None = None
        self._red_up: bool = True  # mirrors trade_viewer red-up convention

        # Per-column mid-price for the price path line (None = no data that column)
        self._mid_prices: list[float | None] = []

        # Live mid from the most recent update_quote() call — appended to path tail
        self._live_mid: float | None = None

        # Latest OB snapshot — cached for fast depth-to-cursor calculation
        self._latest_snap: list[dict] = []

        # Price range (auto-detected from first snapshot)
        self._price_min: float = 0.0
        self._price_max: float = 0.0
        self._bin_size:  float = 0.0

        # Overlay items managed on _plot_widget
        self._iceberg_items: list = []
        self._spoof_items:   list = []
        self._simb_items:    list = []
        self._absorb_items:  list = []
        self._wall_items:    list = []
        # Prices labelled on the previous redraw, per side, so a label that
        # slips out of the nearest top_n gets rank slack before it is
        # dropped -- see _WALL_RANK_SLACK.
        self._wall_prev:     dict = {}

        # Tick cache + worker for absorption bubble overlay
        self._absorb_ticks:         list[dict]               = []
        self._absorb_worker:        _AbsorbTickWorker | None = None
        self._absorb_reload_pending: bool                    = False
        # Tracks the newest tick ts already in cache; None = need full reload.
        self._absorb_last_ts:       datetime | None          = None

        # Background query workers (one at a time each)
        self._worker:      _SnapshotWorker | None      = None
        self._bulk_worker: _WindowPrefillWorker | None = None
        self._hist_worker: _HistoryWorker | None       = None
        # The range moved while a query was in flight: re-issue on delivery
        # rather than run two scans of the same file at once.
        self._hist_reload_pending: bool                = False
        # True after _reset_grid(); cleared after initial bulk pre-fill completes
        self._needs_init:  bool                        = False
        # Timestamp of the last snapshot pushed; used to skip duplicate polls
        self._last_snap_ts: datetime | None            = None

        self._build_toolbar()
        self._build_chart()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._toolbar)
        layout.addWidget(self._legend_lbl)
        layout.addWidget(self._plot_widget)

        # Set only while _on_bulk_ready sizes the band from the fill it was
        # just handed, so that rebuild cannot ask for another fill.
        self._in_bulk_fill = False
        # Single-shot: a price-band rebuild asks for a database refill
        # through this rather than directly, so a burst of rebuilds costs
        # one query instead of one each. See _maybe_init_price_range.
        self._refill_timer = QTimer(self)
        self._refill_timer.setSingleShot(True)
        self._refill_timer.timeout.connect(self._refill_after_rebuild)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        # Counts up in the status line, once a second, while a replay query
        # is in flight.
        #
        # The status line already said "loading 1d ...", and that sentence
        # was read as a frozen window -- correctly, in the sense that there
        # was no way to tell it apart from one. A long preset on a cold page
        # cache is minutes: _HistoryWorker measured a 30m preset at 78-139 s
        # and a 1d at 69 minutes on a contended machine.
        #
        # A moving number is not decoration here. This timer runs on the GUI
        # thread, so digits that advance ARE the evidence that the GUI
        # thread is not the blocked one -- which is the thing the user is
        # actually trying to find out, and which a static label cannot say.
        self._hist_tick = QTimer(self)
        self._hist_tick.timeout.connect(self._on_hist_tick)
        self._hist_started: float | None = None
        self._hist_label   = ""
        # No `self._hist_overlay = None` here: _build_chart() already ran
        # (line ~1120) and the banner is one of the items it created, so an
        # initialiser at this point destroys it. The readers getattr-guard
        # instead, which they need anyway for the paths that run during
        # set_code before the chart exists.
        # Coalescing timers. Single-shot, and armed only when not already
        # armed -- see _schedule_render for why the usual restart-on-every-
        # call debounce would starve here.
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render)
        self._marker_timer = QTimer(self)
        self._marker_timer.setSingleShot(True)
        self._marker_timer.timeout.connect(self._redraw_orderflow_markers)

    # ── construction ───────────────────────────────────────────────────────────

    def _build_toolbar(self) -> None:
        def _lbl(text: str) -> QLabel:
            w = QLabel(text)
            w.setStyleSheet(f"color:{_FG};padding:0 4px;")
            return w

        # ── Row 1: core display controls ──────────────────────────────────────
        row1 = QToolBar()
        row1.setMovable(False)

        self._bid_ask_cb = QCheckBox("Bid/Ask")
        self._bid_ask_cb.setChecked(vcfg.liq("bid_ask"))
        self._bid_ask_cb.setToolTip(
            "Checked: teal = Bid, red = Ask (shown separately)\n"
            "Unchecked: combined with black → purple → yellow colormap")
        self._bid_ask_cb.stateChanged.connect(self._on_controls_changed)
        row1.addWidget(self._bid_ask_cb)

        row1.addWidget(_lbl("Gamma:"))
        self._gamma_spin = QDoubleSpinBox()
        self._gamma_spin.setRange(0.2, 10.0)
        self._gamma_spin.setSingleStep(0.1)
        self._gamma_spin.setDecimals(1)
        self._gamma_spin.setValue(vcfg.liq("gamma"))
        self._gamma_spin.setToolTip(
            "Colour gamma correction.\n"
            ">1: suppresses sparse zones — only the densest orders stay bright.\n"
            "<1: boosts dim zones — reveals weaker order clusters.")
        self._gamma_spin.valueChanged.connect(self._on_gamma_changed)
        row1.addWidget(self._gamma_spin)

        self._price_path_cb = QCheckBox("Price")
        self._price_path_cb.setChecked(vcfg.liq("price_path"))
        self._price_path_cb.setToolTip(
            "Overlay the mid-price path ((bid+ask)/2) per column as a white line.")
        self._price_path_cb.stateChanged.connect(self._on_price_path_changed)
        row1.addWidget(self._price_path_cb)

        row1.addSeparator()
        row1.addWidget(_lbl("Min.Vol:"))
        self._min_vol_spin = QSpinBox()
        self._min_vol_spin.setRange(0, 1_000_000)
        self._min_vol_spin.setSingleStep(100)
        self._min_vol_spin.setValue(vcfg.liq("min_vol"))
        self._min_vol_spin.setToolTip(
            "Minimum volume to include in heatmap and detection.\n"
            "Spoof detection: 0 = auto (median of latest snapshot levels)"
        )
        self._min_vol_spin.valueChanged.connect(self._on_controls_changed)
        row1.addWidget(self._min_vol_spin)

        row1.addSeparator()
        row1.addWidget(_lbl("Col(s):"))
        self._col_secs_spin = QSpinBox()
        self._col_secs_spin.setRange(1, 300)
        self._col_secs_spin.setSingleStep(1)
        self._col_secs_spin.setValue(vcfg.liq("col_secs"))
        self._col_secs_spin.setToolTip(
            "Seconds per column.\n"
            "With the ORDER_BOOK push feed up this is purely the time-axis\n"
            "resolution: the newest column repaints on every push, so the\n"
            "heatmap responds at feed speed whatever this is set to.\n"
            "Without the feed it also doubles as the poll interval against\n"
            "order_book.db, which is the original behaviour.")
        self._col_secs_spin.valueChanged.connect(self._on_col_secs_changed)
        row1.addWidget(self._col_secs_spin)

        row1.addSeparator()
        row1.addWidget(_lbl("History:"))
        self._max_cols_spin = QSpinBox()
        self._max_cols_spin.setRange(60, 1440)
        self._max_cols_spin.setSingleStep(60)
        self._max_cols_spin.setValue(vcfg.liq("max_cols"))
        self._max_cols_spin.setToolTip("Number of columns kept in memory")
        self._max_cols_spin.valueChanged.connect(self._on_max_cols_changed)
        row1.addWidget(self._max_cols_spin)

        row1.addSeparator()
        row1.addWidget(_lbl("Replay:"))
        self._hist_combo = QComboBox()
        for label, _secs in HIST_RANGES:
            self._hist_combo.addItem(label)
        self._hist_combo.setFixedWidth(64)
        self._hist_combo.setToolTip(
            "Redraw the heatmap from the collector's database instead of the\n"
            "rolling live buffer, so you can scroll back through a whole\n"
            "session. Columns are coarsened to fit the range. Aggressor\n"
            "bubbles are rebuilt from ticks; iceberg/spoof/imbalance need\n"
            "consecutive books and stay off. Back to Live to resume.")
        self._hist_combo.currentIndexChanged.connect(self._on_hist_range_changed)
        row1.addWidget(self._hist_combo)

        row1.addSeparator()
        row1.addWidget(_lbl("Bins:"))
        self._n_price_spin = QSpinBox()
        self._n_price_spin.setRange(20, 500)
        self._n_price_spin.setSingleStep(20)
        self._n_price_spin.setValue(vcfg.liq("n_price"))
        self._n_price_spin.setToolTip(
            "Price bins in the window -- a FLOOR, not the exact count.\n\n"
            "The window follows the near-touch book, with a floor of "
            "+/-1% of\nprice. Which of the two decides it varies by "
            "symbol, so one fixed\ncount gives very different bands: "
            "measured, SOXL $0.024 (its own book\nis wider than the floor, "
            "and the band does not move with price) and\nQQQ $0.146 (the "
            "floor decides it in every snapshot).\n\n"
            "The wall labels need <= $0.06 per band, so the count is raised "
            "above\nthis floor whenever the band would miss that.\n\n"
            "So on a high-priced symbol the grid can be finer than the "
            "number\nshown here, and nudging this up one step may change "
            "nothing you can\nsee. The legend's $X/band is always the real "
            "figure.\n\n"
            "Raising it further still works -- finer than the gate needs is "
            "your\ncall. It costs grid memory and render time, and past "
            "about one cent\nper band most rows are structurally empty."
        )
        self._n_price_spin.valueChanged.connect(self._on_n_price_changed)
        row1.addWidget(self._n_price_spin)

        row1.addSeparator()
        reset_btn = QPushButton("⟲ Reset")
        reset_btn.setToolTip("Reset zoom to full view (double-click chart also resets)")
        reset_btn.setFixedWidth(70)
        reset_btn.clicked.connect(self._reset_view)
        row1.addWidget(reset_btn)

        row1.addSeparator()
        self._pin_btn = QPushButton("📌 Pin")
        self._pin_btn.setCheckable(True)
        self._pin_btn.setFixedWidth(60)
        self._pin_btn.setToolTip("Keep this window on top of all other windows")
        self._pin_btn.toggled.connect(self._on_pin_toggled)
        row1.addWidget(self._pin_btn)

        # ── Row 2: detection overlay controls ─────────────────────────────────
        row2 = QToolBar()
        row2.setMovable(False)

        self._ice_cb = QCheckBox("Iceberg")
        self._ice_cb.setChecked(vcfg.liq("iceberg"))
        self._ice_cb.setToolTip(
            "Purple line: price level where resting volume repeatedly drops then\n"
            "refreshes — hallmark of a hidden large order refilling at a fixed price.")
        self._ice_cb.stateChanged.connect(self._on_controls_changed)
        row2.addWidget(self._ice_cb)

        row2.addWidget(_lbl("Min.Ref:"))
        self._ice_min_ref_spin = QSpinBox()
        self._ice_min_ref_spin.setRange(1, 50)
        self._ice_min_ref_spin.setSingleStep(1)
        self._ice_min_ref_spin.setValue(vcfg.liq("ice_min_ref"))
        self._ice_min_ref_spin.setToolTip("Minimum refreshes to classify as iceberg")
        self._ice_min_ref_spin.valueChanged.connect(self._on_controls_changed)
        row2.addWidget(self._ice_min_ref_spin)

        row2.addSeparator()

        self._spoof_cb = QCheckBox("Spoof")
        self._spoof_cb.setChecked(vcfg.liq("spoof"))
        self._spoof_cb.setToolTip(
            "Orange ▲/▼: large order that appears then vanishes without execution.\n"
            "▲ = bid spoof (false buy pressure)  ▼ = ask spoof (false sell pressure)")
        self._spoof_cb.stateChanged.connect(self._on_controls_changed)
        row2.addWidget(self._spoof_cb)

        row2.addWidget(_lbl("Max.Dur(s):"))
        self._spoof_dur_spin = QSpinBox()
        self._spoof_dur_spin.setRange(3, 300)
        self._spoof_dur_spin.setSingleStep(5)
        self._spoof_dur_spin.setValue(vcfg.liq("spoof_dur"))
        self._spoof_dur_spin.setToolTip("Max seconds a large order can live before being flagged")
        self._spoof_dur_spin.valueChanged.connect(self._on_controls_changed)
        row2.addWidget(self._spoof_dur_spin)

        row2.addSeparator()

        self._wall_cb = QCheckBox("Walls")
        self._wall_cb.setChecked(vcfg.liq("wall"))
        self._wall_cb.setToolTip(
            "Label the thickest resting levels with their exact price and size.\n"
            "Ranked by the largest size each price reached anywhere in the\n"
            "visible window -- the bright bands -- not by one snapshot's peak,\n"
            "so a level that briefly flashed does not outrank a standing wall.")
        self._wall_cb.stateChanged.connect(self._on_controls_changed)
        row2.addWidget(self._wall_cb)

        row2.addWidget(_lbl("N:"))
        self._wall_n_spin = QSpinBox()
        self._wall_n_spin.setRange(1, 10)
        self._wall_n_spin.setValue(vcfg.liq("wall_n"))
        self._wall_n_spin.setToolTip(
            "How many walls to label on EACH side -- bid and ask are counted\n"
            "separately, so N=3 labels up to 3 + 3.\n\n"
            "Ranked by distance to the touch, not by size: a wall a dollar\n"
            "away does not help a decision being made at the touch, and the\n"
            "heatmap still paints its band either way.\n\n"
            "One extra label per side is possible: a level at least 3x the\n"
            "next biggest in view keeps its label however far out it sits.\n"
            "So N=3 shows at most 4 a side, 8 in all, and only about a fifth\n"
            "of the time.")
        self._wall_n_spin.valueChanged.connect(self._on_controls_changed)
        row2.addWidget(self._wall_n_spin)

        # A third row, not a longer second one. The window's minimum
        # width is its widest row, so every control added to the
        # longest row raises the floor for the whole window -- and at
        # 1273 px two of these windows no longer fit side by side on a
        # 2560 px screen. Imbalance and Aggressor move down together
        # because they are the two groups that carry their own spin
        # boxes; splitting anywhere else leaves row2 just as wide.
        row3 = QToolBar()
        row3.setMovable(False)

        self._simb_cb = QCheckBox("Imbalance")
        self._simb_cb.setChecked(vcfg.liq("imbalance"))
        self._simb_cb.setToolTip(
            "Lime bar   = bullish stacked imbalance (bid dominates N consecutive depth levels)\n"
            "Pink bar   = bearish stacked imbalance (ask dominates N consecutive depth levels)\n"
            "Bid/ask levels paired by depth rank; missing side counts as 0.")
        self._simb_cb.stateChanged.connect(self._on_controls_changed)
        row3.addWidget(self._simb_cb)

        row3.addWidget(_lbl("Lvl:"))
        self._simb_levels_spin = QSpinBox()
        self._simb_levels_spin.setRange(2, 10)
        self._simb_levels_spin.setSingleStep(1)
        self._simb_levels_spin.setValue(vcfg.liq("simb_levels"))
        self._simb_levels_spin.setToolTip("Minimum consecutive imbalanced depth levels")
        self._simb_levels_spin.valueChanged.connect(self._on_controls_changed)
        row3.addWidget(self._simb_levels_spin)

        row3.addWidget(_lbl("Ratio:"))
        self._simb_ratio_spin = QDoubleSpinBox()
        self._simb_ratio_spin.setRange(1.5, 20.0)
        self._simb_ratio_spin.setSingleStep(0.5)
        self._simb_ratio_spin.setValue(vcfg.liq("simb_ratio"))
        self._simb_ratio_spin.setDecimals(1)
        self._simb_ratio_spin.setToolTip("bid/ask (or ask/bid) volume ratio threshold per level")
        self._simb_ratio_spin.valueChanged.connect(self._on_controls_changed)
        row3.addWidget(self._simb_ratio_spin)

        row3.addWidget(_lbl("Depth:"))
        self._simb_depth_spin = QSpinBox()
        self._simb_depth_spin.setRange(3, 50)
        self._simb_depth_spin.setSingleStep(1)
        self._simb_depth_spin.setValue(vcfg.liq("simb_depth"))
        self._simb_depth_spin.setToolTip(
            "Max depth ranks to analyse (top-of-book only).\n"
            "Deep orders far from the spread are noise — keep this at 5–15.")
        self._simb_depth_spin.valueChanged.connect(self._on_controls_changed)
        row3.addWidget(self._simb_depth_spin)

        row3.addSeparator()

        self._absorb_cb = QCheckBox("Aggressor")
        self._absorb_cb.setChecked(vcfg.liq("absorb"))
        self._absorb_cb.setToolTip(
            "Gold bubble   = dominant BUY aggression (net buyers > threshold).\n"
            "Purple bubble = dominant SELL aggression (net sellers > threshold).\n"
            "Bubble size encodes net delta volume.  Reads ticks.db.\n"
            "Whether the flow was absorbed is for the user to judge from the heatmap.")
        self._absorb_cb.stateChanged.connect(self._on_absorb_changed)
        row3.addWidget(self._absorb_cb)

        row3.addWidget(_lbl("MinΔ:"))
        self._absorb_min_vol_spin = QSpinBox()
        self._absorb_min_vol_spin.setRange(10, 100_000)
        self._absorb_min_vol_spin.setSingleStep(10)
        self._absorb_min_vol_spin.setValue(vcfg.liq("absorb_min_vol"))
        self._absorb_min_vol_spin.setToolTip(
            "Minimum |buy_vol − sell_vol| per column to show a bubble.")
        self._absorb_min_vol_spin.valueChanged.connect(self._on_absorb_changed)
        row3.addWidget(self._absorb_min_vol_spin)

        # ── Three-row toolbar container ──────────────────────────────────────────
        self._toolbar = QWidget()
        tb_lay = QVBoxLayout(self._toolbar)
        tb_lay.setContentsMargins(0, 0, 0, 0)
        tb_lay.setSpacing(0)
        tb_lay.addWidget(row1)
        tb_lay.addWidget(row2)
        tb_lay.addWidget(row3)

        # Before the floor is taken: Windows 11 lays a spin box's two arrow
        # buttons out side by side rather than stacked, which needs about
        # 58 px of chrome against the 28 px the pinned widths here assumed --
        # every box in both rows was painting its arrows over its digits.
        # The widths are computed from the style now, so the floor below has
        # to be measured after them or it describes a layout that never
        # reaches the screen. This window has no stylesheet of its own, so
        # there is nothing else to wait for.
        #
        # Rooted at _toolbar rather than at self: the rows have only just
        # become children of it, and _toolbar itself is not a child of the
        # window until the layout below is built. Rooted at self this finds
        # no spin boxes and silently does nothing -- which still looked
        # right, because without the hardcoded widths Qt's own sizeHint
        # takes over and it over-reports the chrome by 28 px. The assert is
        # here because that failure mode is invisible on screen.
        fitted = fit_all_spins(self._toolbar)
        assert fitted, "no spin boxes found to fit -- wrong root?"

        # row1/row2/row3 are QToolBar instances used purely as a convenient
        # addWidget()/addSeparator() container here -- they were never docked
        # via addToolBar(), so Qt's native toolbar overflow chevron (which
        # only engages for toolbars managed by a QMainWindow toolbar area)
        # never applies. Without it, shrinking the window just clips the
        # widest row's trailing controls off the edge with no way to reach
        # them. Floor the window width at the widest row's natural size so
        # that state is never reachable.
        widest = max(row1.sizeHint().width(), row2.sizeHint().width(),
                     row3.sizeHint().width())
        self.setMinimumWidth(widest + 16)

        # Legend bar — separate row below toolbar so it never gets truncated
        self._legend_lbl = QLabel()
        self._legend_lbl.setStyleSheet(
            f"background:{_BG};color:{_FG};padding:2px 8px;font-size:8pt;")
        self._update_legend()

    def _build_chart(self) -> None:
        self._time_axis = _TimeAxisItem()
        self._plot_widget = pg.PlotWidget(
            background=_BG,
            axisItems={"bottom": self._time_axis},
        )
        pi = self._plot_widget.getPlotItem()
        # Wall labels carry a view-coordinate x, so a zoom or pan leaves them
        # behind. Live mode re-renders every second and masks it; a replay is
        # static and would strand them off-screen.
        pi.vb.sigRangeChanged.connect(lambda *_: self._pin_wall_labels())
        pi.showGrid(x=True, y=True, alpha=0.15)
        pi.setMenuEnabled(False)
        pi.getAxis("left").setTextPen(_FG)
        pi.getAxis("bottom").setTextPen(_FG)
        cache_grid_axes([pi], who="liqhm")

        self._img_combined = pg.ImageItem()
        self._img_bid      = pg.ImageItem()
        self._img_ask      = pg.ImageItem()
        for img in (self._img_combined, self._img_bid, self._img_ask):
            img.setZValue(-10)
            self._plot_widget.addItem(img)

        _cross_pen = pg.mkPen("#ffffff", width=1, style=Qt.PenStyle.DashLine)

        # Vertical line — set by pin_timestamp() from main chart OR local mouse
        self._vline = pg.InfiniteLine(angle=90, movable=False, pen=_cross_pen)
        self._vline.setVisible(False)
        self._plot_widget.addItem(self._vline)

        # Horizontal line — follows mouse within this window
        self._hline = pg.InfiniteLine(angle=0, movable=False, pen=_cross_pen)
        self._hline.setVisible(False)
        self._plot_widget.addItem(self._hline)

        _lbl_fill = pg.mkBrush(QColor(13, 17, 23, 200))  # semi-transparent _BG

        # Price label anchored to left edge at cursor Y
        self._price_lbl = pg.TextItem(anchor=(0.0, 0.5),
                                      color="#ffffff", fill=_lbl_fill)
        self._price_lbl.setZValue(50)
        self._price_lbl.setVisible(False)
        self._plot_widget.addItem(self._price_lbl, ignoreBounds=True)

        # Time label anchored just above the bottom axis at cursor X
        self._time_lbl = pg.TextItem(anchor=(0.5, 1.0),
                                     color="#ffffff", fill=_lbl_fill)
        self._time_lbl.setZValue(50)
        self._time_lbl.setVisible(False)
        self._plot_widget.addItem(self._time_lbl, ignoreBounds=True)

        # "Still loading" banner, centred over whatever the view is showing.
        #
        # On the chart, not only in the legend bar: during a replay load the
        # chart keeps showing the PREVIOUS grid, so the one surface the eye
        # is on is the one surface that says nothing. The legend bar is 8pt
        # and shares its label with the colour key, which is how a status
        # line can be present and still not be read.
        #
        # ignoreBounds, or this item's position would feed the auto-range it
        # is positioned from.
        self._hist_overlay = pg.TextItem(anchor=(0.5, 0.5), fill=_lbl_fill)
        self._hist_overlay.setZValue(60)
        self._hist_overlay.setVisible(False)
        self._plot_widget.addItem(self._hist_overlay, ignoreBounds=True)

        # Mid-price path line — connects (bid+ask)/2 per column
        self._price_path_item = pg.PlotCurveItem(
            pen=pg.mkPen(color=(255, 255, 255, 180), width=1.5),
            connect="finite",
        )
        self._price_path_item.setZValue(8)
        self._plot_widget.addItem(self._price_path_item)

        # Best bid / ask horizontal lines (盘口)
        # White dashed so they're visible in both Combined and Bid/Ask colormap modes.
        _quote_fill = pg.mkBrush(QColor(*_LABEL_FILL_RGBA))
        self._bid_line = pg.InfiniteLine(
            angle=0, movable=False,
            pen=pg.mkPen(_TEAL, width=1, style=Qt.PenStyle.DashLine),
        )
        self._bid_line.setVisible(False)
        self._bid_line.setZValue(20)
        self._plot_widget.addItem(self._bid_line)

        self._bid_label = pg.TextItem(anchor=(0.0, 0.0), color=_TEAL, fill=_quote_fill)
        self._bid_label.setZValue(21)
        self._bid_label.setVisible(False)
        self._plot_widget.addItem(self._bid_label, ignoreBounds=True)

        self._ask_line = pg.InfiniteLine(
            angle=0, movable=False,
            pen=pg.mkPen(_RED, width=1, style=Qt.PenStyle.DashLine),
        )
        self._ask_line.setVisible(False)
        self._ask_line.setZValue(20)
        self._plot_widget.addItem(self._ask_line)

        self._ask_label = pg.TextItem(anchor=(0.0, 1.0), color=_RED, fill=_quote_fill)
        self._ask_label.setZValue(21)
        self._ask_label.setVisible(False)
        self._plot_widget.addItem(self._ask_label, ignoreBounds=True)

        # Mouse tracking
        self._plot_widget.scene().sigMouseMoved.connect(self._on_mouse_move)

    # ── public API ─────────────────────────────────────────────────────────────

    def set_code(self, code: str) -> None:
        if code == self._code:
            return
        self._stop_push()   # the old code's subscription says nothing about this one
        if self._hist_secs is not False:
            # Leave replay, or the window is stranded: _reset_grid below clears
            # the replayed columns while _hist_secs still says "replaying", so
            # every later set_live() stands down and the feed never comes back.
            # The combo is reset without its signal, since the grid reset and
            # the caller's own set_live() already do what it would have done.
            self._hist_secs = False
            self._hist_bucket = 0
            self._hist_combo.blockSignals(True)
            self._hist_combo.setCurrentIndex(0)
            self._hist_combo.blockSignals(False)
        self._code = code
        self.setWindowTitle(f"Liquidity Heatmap  —  {code}")
        self._reset_grid()

    def set_live(self, live: bool) -> None:
        self._live = live
        if self._hist_secs is not False:
            # A replay owns the grid. The main viewer calls this on every
            # refresh cycle -- once a second at the current floor -- and
            # re-arming the feed here wiped the replay within a second of
            # loading it: the first live push carries a near-touch band a few
            # dollars wide, _maybe_init_price_range compares it against the
            # replay band (a day is ~$25) and fires the too_wide rebuild,
            # which zeroes the grid and empties _col_ts. Reported as the 1D
            # replay flashing up and reverting to live, while 30m survived --
            # 30m band is $1.75, close enough to live to not trip the check.
            return
        if live and self._code:
            self._start_push(self._code)
            if self._needs_init:
                # Fill every visible column from the DB; _on_bulk_ready
                # starts the timer once it lands.
                self._start_prefill()
            else:
                self._timer.start(self._col_secs_spin.value() * 1000)
                self._on_tick()
        else:
            self._timer.stop()

    def _start_push(self, code: str) -> bool:
        """Subscribe to ORDER_BOOK for *code*. Returns True if the feed is up.

        A second ORDER_BOOK subscription alongside order_book_collector.py
        counts against the OpenD quota. The main viewer already does exactly
        this for TICKER while tick_collector.py runs, so the pattern is known
        to work -- but if it fails here the heatmap must keep working, so the
        caller falls back to polling the collector's database.
        """
        if self._ob_sub_code == code and self._ob_ctx is not None:
            return True
        self._stop_push()
        try:
            from moomoo import OpenQuoteContext, OrderBookHandlerBase, RET_OK, SubType
            from feeds.order_book_merge import OrderBookMerger

            bridge = self._push_bridge
            merger = OrderBookMerger()

            class _Handler(OrderBookHandlerBase):
                def on_recv_rsp(self, rsp_pb):
                    ret, data = super().on_recv_rsp(rsp_pb)
                    if ret != RET_OK or data is None:
                        return ret, data
                    c = data.get("code", "")
                    now = time.time()
                    # The SDK's unpacker drops these -- OrderBookQuery reads
                    # only the string-valued svrRecvTime* fields, never the
                    # doubles -- so they come off the protobuf directly, the
                    # same way order_book_collector.py takes them.
                    svr_bid = svr_ask = None
                    try:
                        s2c = rsp_pb.s2c
                        if s2c.HasField("svrRecvTimeBidTimestamp"):
                            svr_bid = s2c.svrRecvTimeBidTimestamp
                        if s2c.HasField("svrRecvTimeAskTimestamp"):
                            svr_ask = s2c.svrRecvTimeAskTimestamp
                    except Exception:
                        svr_bid = svr_ask = None
                    merged = merger.merge(c, data.get("Bid", []),
                                          data.get("Ask", []), now,
                                          svr_bid=svr_bid, svr_ask=svr_ask)
                    if merged is None:
                        return ret, data
                    bids, asks = merged
                    # Read back from the merger, not from the push: a push
                    # that refreshed one side only leaves the other side's
                    # cached stamp standing, and the book being painted is
                    # the merged one.
                    cb, ca = merger.svr_times(c)
                    corr = _clock_correction(cb, ca, now)
                    # Shaped like the DB rows every other path here consumes,
                    # so _paint_column/_calc_col_mid need no special case.
                    rows = [{"side": "BID", "price": p, "volume": v} for p, v in bids]
                    rows += [{"side": "ASK", "price": p, "volume": v} for p, v in asks]
                    bridge.snapshot.emit(c, rows, now, corr)
                    return ret, data

            ctx = OpenQuoteContext(host=_OPEND_HOST, port=_OPEND_PORT)
            ctx.set_handler(_Handler())
            ret, msg = ctx.subscribe([code], [SubType.ORDER_BOOK], subscribe_push=True)
            if ret != RET_OK:
                ctx.close()
                print(f"[liqhm] ORDER_BOOK subscribe failed ({msg}) — "
                      f"falling back to polling order_book.db", flush=True)
                return False
            self._ob_ctx = ctx
            self._ob_sub_code = code
            self._push_ok = False   # set on the first delivered push
            print(f"[liqhm] ORDER_BOOK push subscribed: {code}", flush=True)
            return True
        except Exception as exc:
            print(f"[liqhm] ORDER_BOOK subscribe error ({exc}) — "
                  f"falling back to polling order_book.db", flush=True)
            self._stop_push()
            return False

    def _resubscribe_push(self) -> None:
        """A feed that was delivering has gone quiet -- rebuild it.

        Drops _push_ok so the DB fallback takes over immediately rather than
        leaving the heatmap frozen while the new subscription warms up; the
        first push that arrives flips it back. The merger is rebuilt with the
        context, so no side cached from before the gap is carried across it --
        after 90s of silence a cached side says nothing about the book now.
        """
        print(f"[liqhm] no ORDER_BOOK push for {_PUSH_STALE_SECS:.0f}s — "
              f"re-subscribing {self._code}", flush=True)
        self._push_ok = False
        self._last_push_ts = 0.0
        self._stop_push()
        if self._code:
            self._start_push(self._code)

    def _stop_push(self) -> None:
        """Drop the subscription and its context, if any."""
        if self._ob_ctx is not None:
            try:
                self._ob_ctx.close()
            except Exception:
                pass
        self._ob_ctx = None
        self._ob_sub_code = None
        self._push_ok = False

    def _on_push(self, code: str, rows: list, now: float,
                 corr: float = 0.0) -> None:
        """A merged ORDER_BOOK snapshot, on the GUI thread. Repaint and render.

        Repaints the rightmost column rather than appending one: the x axis
        stays a uniform Col(s)-wide grid (the timer still rolls it), while the
        newest column tracks the book as fast as the feed moves. Appending per
        push would make the time axis non-uniform and unreadable.
        """
        if code != self._code or not self._live or not rows:
            return
        if self._hist_secs is not False:
            # Belt and braces. _stop_push() should mean nothing arrives here
            # during a replay, but a push that slipped through would run
            # _maybe_init_price_range against the replay's much wider band and
            # rebuild the grid out from under it.
            return
        self._push_ok = True
        self._last_push_ts = now
        if corr:
            # Held rather than used once: the timer's fill columns have no
            # push of their own to take a stamp from, and filing them on the
            # raw local clock while the real ones carry the aligned time
            # would put the two kinds of column on different clocks within
            # the same grid. Replaced on every push, so it tracks the drift
            # instead of being measured once at startup.
            self._clock_corr = corr
        # Must run BEFORE deciding append-vs-repaint: a price-window rebuild in
        # here wipes _col_ts/_mid_prices/_raw_snaps (see _maybe_init_price_range),
        # so a column index taken beforehand can be past the end afterwards --
        # which is exactly what it did, IndexError on _mid_prices[-1].
        self._maybe_init_price_range(rows)
        if not self._col_ts:
            # No column yet -- session start, or the rebuild just cleared them.
            # Append one for the live edge to live in.
            self._push_column(rows)
        else:
            col = len(self._col_ts) - 1
            self._mid_prices[-1] = self._paint_column(col, rows)
            # Every push is genuine book data, so it belongs in _raw_snaps --
            # unlike the timer's fill column. Each one carries a sequence
            # number because they all share this column's timestamp: the
            # detectors sort their entries, and on a tie that sort used to
            # fall through to volume, which replaced the arrival order with
            # an ascending ramp. This comment used to claim detection "now
            # sees every refresh the feed reports" -- it saw them sorted by
            # size instead.
            ts = self._col_ts[-1]
            # Into the column already open, which _push_column guarantees
            # exists here: _col_ts is non-empty on this branch and the two
            # are appended together.
            here = self._snap_cols[-1]
            for row in rows:
                self._snap_seq += 1
                here.append({
                    "ts": ts, "seq": self._snap_seq, "side": row["side"],
                    "price": row["price"], "volume": row["volume"],
                })
            self._snap_rows += len(rows)
            self._latest_snap = rows
        # Scheduled, not immediate: the feed bursts, and painting the column
        # above is what has to happen per push -- drawing the result of it
        # does not. See _RENDER_COALESCE_MS.
        self._schedule_render()

    def pin_timestamp(self, ts: datetime) -> None:
        """Move vertical crosshair to the column nearest *ts*."""
        if not self._col_ts:
            self._vline.setVisible(False)
            return
        # Binary search on sorted col_ts
        i = bisect.bisect_left(self._col_ts, ts)
        if i == 0:
            idx = 0
        elif i >= len(self._col_ts):
            idx = len(self._col_ts) - 1
        else:
            before = (ts - self._col_ts[i - 1]).total_seconds()
            after  = (self._col_ts[i] - ts).total_seconds()
            idx    = i - 1 if before <= after else i
        self._vline.setValue(idx + 0.5)
        self._vline.setVisible(True)

    # ── internals ──────────────────────────────────────────────────────────────

    def _reset_grid(self) -> None:
        # Discard any in-flight bulk fetch for the old code
        if self._bulk_worker is not None:
            _retire_worker(self._bulk_worker)
            self._bulk_worker = None
        # Discard stale absorb worker so its callback can't overwrite the new code's ticks
        if self._absorb_worker is not None:
            _retire_worker(self._absorb_worker)
            self._absorb_worker = None
        # Same for a replay query. Its result belongs to whatever code and
        # range were showing before the reset -- painting it would put one
        # symbol's book on screen under another's name, and leave the window
        # in replay mode with the feed stood down. The disconnect inside
        # _retire_worker is the ONLY thing that stops it, including for a
        # result already queued for delivery; see _on_history_ready.
        if self._hist_worker is not None:
            _retire_worker(self._hist_worker)
            self._hist_worker = None
        self._hist_reload_pending = False
        # Nothing is coming back for this grid any more, so the banner would
        # otherwise sit over the new one counting a query nobody wants.
        self._stop_hist_tick()
        self._absorb_ticks   = []
        self._absorb_last_ts = None
        self._needs_init = True

        self._timer.stop()
        # A rebuild scheduled before this reset belongs to the grid that just
        # went away. Left armed, it would fire into the new one and restart
        # the column timer on top of whatever fill is in flight -- the state
        # the stop in _maybe_init_price_range exists to avoid.
        self._refill_timer.stop()
        # Armed against the grid that is being thrown away: _render would
        # repaint from arrays this is about to reallocate, and a marker pass
        # would run the detectors over snapshots that no longer belong to the
        # code being shown.
        self._render_timer.stop()
        self._marker_timer.stop()
        self._push_ok = False
        max_cols = self._max_cols_spin.value()
        n_price  = self._n_price_spin.value()
        self._bid_grid  = np.zeros((max_cols, n_price), dtype=np.float64)
        self._ask_grid  = np.zeros((max_cols, n_price), dtype=np.float64)
        self._col_ts      = []
        self._snap_cols   = deque()
        self._snap_rows   = 0
        # Arrival order inside a column. The column timestamp is shared by
        # every push in it, so without this the detectors cannot tell which
        # book came first and fall back to sorting by volume.
        self._snap_seq    = 0
        self._simb_cache  = None
        self._mid_prices  = []
        self._latest_snap = []
        self._last_snap_ts = None
        self._price_min = 0.0
        self._price_max = 0.0
        self._bin_size  = 0.0
        self._best_bid  = None
        self._best_ask  = None
        self._live_mid  = None
        # Rank slack is granted by price, and the prices of one symbol mean
        # nothing for the next.
        self._wall_prev.clear()
        for img in (self._img_combined, self._img_bid, self._img_ask):
            img.clear()
        self._price_path_item.setData([], [])
        self._vline.setVisible(False)
        self._hline.setVisible(False)
        self._price_lbl.setVisible(False)
        self._time_lbl.setVisible(False)
        self._bid_line.setVisible(False)
        self._bid_label.setVisible(False)
        self._ask_line.setVisible(False)
        self._ask_label.setVisible(False)
        self._clear_overlay_items()
        self._update_legend()   # bin_size reset to 0 -- drop the stale "$/band" reading

    def _depth_to_cursor(self, target: float) -> str:
        """Return depth-to-cursor annotation, or '' when data is unavailable."""
        if not self._latest_snap or self._best_bid is None or self._best_ask is None:
            return ""
        return _calc_depth_label(
            self._latest_snap, self._best_bid, self._best_ask, target
        )

    def _column_tick_delta(self, col: int) -> float | None:
        """Executed buy_vol - sell_vol from raw ticks belonging to column
        `col` -- the actual traded delta for that period, projected onto the
        heatmap's time axis under the cursor. Only depends on which column
        (time) the cursor is over, not which price row.

        Bucketed the *same way* detect_aggressor_bubbles() assigns ticks to
        columns -- bisect against the actual recorded column timestamps
        (col_ts[col] <= tick_ts < col_ts[col+1]), not an assumed fixed
        Col(s)-second width, which can drift slightly from real column
        spacing (timer jitter). Matching bucketing means hovering on/near a
        bubble reads exactly that bubble's own delta.

        Needs _absorb_ticks to be cached -- the same tick cache "Aggressor"
        bubbles use -- so it returns None until Aggressor has been enabled
        at least once this session (no extra background load is triggered
        from mouse-move, which fires far too often for that).
        """
        if not self._absorb_ticks or not (0 <= col < len(self._col_ts)):
            return None
        col_start = self._col_ts[col]
        col_end   = self._col_ts[col + 1] if col + 1 < len(self._col_ts) else None
        ts_list   = [t["ts"] for t in self._absorb_ticks]
        lo = bisect.bisect_left(ts_list, col_start)
        hi = bisect.bisect_left(ts_list, col_end) if col_end is not None else len(ts_list)
        buy = sell = 0.0
        for tk in self._absorb_ticks[lo:hi]:
            d = tk.get("direction", "NEUTRAL")
            if d == "BUY":
                buy += float(tk["volume"])
            elif d == "SELL":
                sell += float(tk["volume"])
        return buy - sell

    def _on_mouse_move(self, pos) -> None:
        """Update local crosshair when cursor is inside the plot."""
        if not self._plot_widget.sceneBoundingRect().contains(pos):
            self._hline.setVisible(False)
            self._price_lbl.setVisible(False)
            self._time_lbl.setVisible(False)
            return

        pt = self._plot_widget.getPlotItem().vb.mapSceneToView(pos)
        x, y = pt.x(), pt.y()
        col = int(round(x))

        # Horizontal line + price label (executed tick delta, bucketed the
        # same way as aggressor bubbles so it matches a bubble's own delta
        # when hovering on/near it, + depth-to-cursor annotation)
        self._hline.setPos(y)
        self._hline.setVisible(True)
        tick_delta  = self._column_tick_delta(col)
        delta_str   = f"  Δ{tick_delta:+,.0f}" if tick_delta is not None else ""
        depth_str   = self._depth_to_cursor(y)
        lbl_text    = f"{y:.2f}{delta_str}  {depth_str}" if depth_str else f"{y:.2f}{delta_str}"
        # The row under the cursor, in the pinned labels' own words. Only a
        # few rows can carry a standing label -- the rest of the picture is
        # bands with no name on them, and the question they raise ("how big
        # is THAT one") had no way to be asked. Hovering asks it.
        for line in self._hovered_rows(y):
            lbl_text += chr(10) + line
        self._price_lbl.setText(lbl_text)
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
        ylo, yhi = self._plot_widget.getPlotItem().vb.viewRange()[1]
        self._price_lbl.setPos(xlo + (xhi - xlo) * 0.005, y)
        self._price_lbl.setVisible(True)

        # Vertical line + time label (local mouse — independent of main chart sync)
        self._vline.setPos(x)
        self._vline.setVisible(True)
        if 0 <= col < len(self._col_ts):
            ts_str = self._col_ts[col].strftime("%H:%M:%S")
        else:
            ts_str = ""
        self._time_lbl.setText(ts_str)
        self._time_lbl.setPos(x, ylo + (yhi - ylo) * 0.02)
        self._time_lbl.setVisible(bool(ts_str))

    def _on_tick(self) -> None:
        """One Col(s) boundary.

        With the push feed up this only advances the time axis: it rolls a new
        rightmost column seeded from the last known book, which _on_push then
        repaints as the feed moves. The DB is not read at all -- that round
        trip, plus the collector's write throttle, is exactly the latency this
        path exists to remove.

        Without the feed (subscribe failed, or it has not delivered yet) it
        falls back to the original behaviour: query the collector's database in
        a background thread.
        """
        if not self._code:
            return
        if self._push_ok:
            if time.time() - self._last_push_ts > _PUSH_STALE_SECS:
                self._resubscribe_push()
            else:
                self._push_column(self._latest_snap or [], is_fill=True)
                self._render()
                # Overlays are positioned by column index, so they go stale the
                # moment a column rolls. _on_snap_ready did this for the poll
                # path; the push path dropped it, which left aggressor bubbles
                # frozen at the column they were first drawn on while the grid
                # scrolled out from under them (reported, with Reset not
                # helping because it only rescales the view).
                #
                # Here rather than in _on_push: a push does not move any
                # column, so redrawing markers and re-querying absorb ticks on
                # each one would be wasted work. The rate this reasoning was
                # written against, "~3.3 pushes/s (measured)", is now 6.8-7.2/s
                # -- see _RENDER_COALESCE_MS -- which only strengthens it.
                #
                # Scheduled rather than immediate because _load_absorb_ticks
                # below comes back into _on_absorb_ready, which asks for a
                # redraw again: this tick wants one pass over the detectors,
                # not two.
                self._schedule_orderflow_redraw()
                self._load_absorb_ticks()
                return
        if self._worker is not None and self._worker.isRunning():
            return   # previous query still in flight — skip this tick
        self._worker = _SnapshotWorker(self._code)
        self._worker.done.connect(self._on_snap_ready)
        self._worker.start()

    def _on_snap_ready(self, snap: list) -> None:
        """Called in main thread when background query completes."""
        if not snap:
            return
        snap_ts = snap[0]["ts"]
        new_data = snap_ts != self._last_snap_ts
        if new_data:
            self._last_snap_ts = snap_ts
            self._maybe_init_price_range(snap)
        prev_n = len(self._col_ts)
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0] if prev_n > 0 else (0, 0)
        # Always push a column so the time axis keeps advancing. When the
        # book hasn't actually changed since the last tick (common once
        # polling faster than ORDER_BOOK pushes arrive, e.g. Col(s)=1 during
        # a quiet moment), forward-fill with the last known snapshot instead
        # of an empty one -- otherwise the grid/price-path gets a visible gap
        # for every tick that landed between two real pushes. is_fill=True
        # keeps this out of _raw_snaps so iceberg/spoof detection (which
        # looks for volume *refreshing* at a price) doesn't mistake a
        # repeated stale snapshot for a genuine refresh.
        self._push_column(snap if new_data else self._latest_snap,
                          ts=snap_ts, is_fill=not new_data)
        new_n = len(self._col_ts)
        self._render()
        # Auto-follow: while the rolling buffer is still filling up (column
        # count still growing), the newest column's index keeps advancing,
        # so a view left at its initial position falls behind and needs a
        # manual drag to see new data -- keep it pinned to the right edge
        # as long as it was already there, same as the main chart's
        # auto-scroll. Once the buffer hits capacity the column count stops
        # growing (new columns roll in at the same fixed rightmost index),
        # so this naturally stops firing and a user's manual zoom/pan is
        # left alone.
        visible = xhi - xlo
        max_cols = self._max_cols_spin.value()
        if new_n > prev_n > 0 and xhi >= prev_n - 2 and visible < max_cols - 1:
            # visible < max_cols excludes the default full-buffer-width view
            # (set once at n<=1) -- that already shows every column at once
            # and never needs to shift; only a genuinely zoomed-in view can
            # fall behind the newest column.
            new_xhi = new_n + 0.5
            self._plot_widget.setXRange(new_xhi - visible, new_xhi, padding=0)
        # Unconditional, not gated on new_data: a column rolls on *every* tick
        # (see the forward-fill above), and overlays are positioned by column
        # index, so an unchanged book still moves every marker's correct
        # position one column left. Gating this on new_data left the price path
        # advancing while the bubbles stayed pinned to the column they were
        # drawn on -- visible in after-hours, where the book can sit still for
        # many ticks at a stretch. The push path in _on_tick already calls both
        # on every tick for the same reason.
        self._redraw_orderflow_markers()
        self._load_absorb_ticks()

    def _maybe_init_price_range(self, snap: list[dict]) -> None:
        """Set/rebuild the visible price band from the levels *near the touch*.

        A full L2 snapshot can carry up to 60 BID + 60 ASK levels ("120挡").
        Using min/max over *all* of them lets one deep, far-from-touch resting
        order (common on a volatile leveraged ETF) blow the window out to
        cover its entire depth -- e.g. a stock trading at $145 with a lone
        level down at $80 forces an $80-170 window, crushing all the actually
        useful near-touch depth into a sliver a few pixels tall. This tool is
        for watching near-touch depth move, not visualizing a single distant
        block order, so the window is sized from each side's levels out to
        the first outlier gap (_near_touch_cutoff) rather than a fixed count
        -- a tightly-clustered book keeps more of its real depth visible, a
        book with a stub order far from the touch cuts off right before it.
        Anything past the cutoff just falls outside the bin range and isn't
        painted (same as it always has been for out-of-range levels).
        """
        bids = sorted((r["price"] for r in snap if r["side"] == "BID"), reverse=True)
        asks = sorted(r["price"] for r in snap if r["side"] == "ASK")
        near_prices = _near_touch_cutoff(bids) + _near_touch_cutoff(asks)
        if not near_prices:
            return
        lo  = min(near_prices)
        hi  = max(near_prices)
        mid = (lo + hi) / 2
        span = max(hi - lo, mid * 0.02)   # at least ±1% of mid price
        new_min = lo  - span * 0.5
        new_max = hi  + span * 0.5

        n_price = self._bins_for_window(new_max - new_min)
        if self._bin_size == 0.0:
            # Reallocated HERE, which this branch did not used to do.
            # It was correct only while n_price was whatever _reset_grid
            # had allocated with. Now that the count comes from the window,
            # a mismatch sends every level past the end of the array --
            # _paint_column drops those with a silent `continue`, so the
            # panel goes black with no error, and nothing recovers it: the
            # window itself is fine, so touch_outside / too_wide / out_lo /
            # out_hi all stay quiet. Modelled: 240 bins against a 100-wide
            # grid puts the book at bins 115-124, 0 of 41 levels painted.
            #
            # max_cols from the spin box, not MAX_COLS_DEF: _push_column
            # decides when to roll from that same control, and a grid with
            # a different row count rolls in the wrong place.
            self._price_min = new_min
            self._price_max = new_max
            self._bin_size  = (new_max - new_min) / n_price
            max_cols = self._max_cols_spin.value()
            self._bid_grid = np.zeros((max_cols, n_price), dtype=np.float64)
            self._ask_grid = np.zeros((max_cols, n_price), dtype=np.float64)
            # Defensive and cheap: bin_size == 0 implies no columns, since
            # the only place that zeroes it also clears them. A no-op today;
            # it pins that invariant instead of leaving it to be re-derived
            # from four separate early returns.
            if self._col_ts:
                self._clear_columns()
            self._update_legend()   # bin_size just became known -- show it
        else:
            # Rebuild trigger threshold is a fraction of *price* (mid), not
            # of the current window's own width. It used to be the latter
            # (out_lo/out_hi as a fraction of price_max - price_min) --
            # harmless back when the window always covered full 120-level
            # depth (tens of dollars wide, so 30% of it was a large, rare
            # move), but the near-touch-only window above is deliberately
            # tight (a few dollars), so that same 30%-of-window math now
            # trips on a ~1% price move -- reported as the heatmap
            # constantly wiping and losing history on completely ordinary
            # intraday movement. A window this tight for resolution and a
            # trigger this sensitive for stability can't both be relative
            # to the same (now-tiny) number.
            out_lo = (self._price_min - lo) / mid
            out_hi = (hi - self._price_max) / mid
            # A sharp, fast move (e.g. an aggressive sweep consuming several
            # levels at once) can push the touch itself completely outside
            # the window in a single tick, before cumulative drift crosses
            # the 5% threshold above -- the swept side then renders as
            # "missing" only because it no longer has any bin to land in,
            # not because the data is actually gone (reported: bid vanished
            # right where a large sell aggressor hit, recovered once a
            # reset happened to catch up). Force a rebuild immediately
            # whenever the *current* best bid/ask itself is unrenderable,
            # regardless of the 5% drift check, so a fast move never has to
            # wait for the next unrelated rebuild to become visible again.
            cur_best_bid = bids[0] if bids else None
            cur_best_ask = asks[0] if asks else None
            touch_outside = (
                (cur_best_bid is not None and cur_best_bid < self._price_min) or
                (cur_best_ask is not None and cur_best_ask > self._price_max)
            )
            cur_width = self._price_max - self._price_min
            new_width = new_max - new_min
            too_wide = cur_width > 0 and new_width < cur_width * _WINDOW_SHRINK_FACTOR
            if out_lo > 0.05 or out_hi > 0.05 or touch_outside or too_wide:
                self._price_min = new_min
                self._price_max = new_max
                self._bin_size  = (new_max - new_min) / n_price
                max_cols = self._max_cols_spin.value()
                self._bid_grid   = np.zeros((max_cols, n_price), dtype=np.float64)
                self._ask_grid   = np.zeros((max_cols, n_price), dtype=np.float64)
                self._clear_columns()
                self._update_legend()   # bin_size just changed on rebuild
                # Everything the grid just lost is still in the collector's
                # database. The live feed alone repaints it one column a
                # second -- twelve minutes at the default window -- which is
                # why restarting the window appeared to "fix" this while
                # waiting did not: startup refills from the database and a
                # rebuild did not. Ask for the same refill here.
                #
                # Debounced, because the open can rebuild repeatedly
                # (2026-11-05 SOXL: too_wide at 09:31 as the band collapsed
                # 7.36 -> 1.57, touch_outside at 09:34) and one query is
                # enough for all of them.
                #
                # The column timer stops meanwhile so the fill columns it
                # rolls are not thrown away by the refill 600 ms later. It is
                # not what keeps the grid ordered: _on_push appends its own
                # column as soon as the wipe empties _col_ts, several times a
                # second. That column is newer than everything the refill
                # then paints to the right of it, and what makes it harmless
                # is _on_bulk_ready clearing the columns before it paints.
                if (self._live and self._code
                        and self._hist_secs is False
                        and not self._in_bulk_fill):
                    self._needs_init = True
                    self._timer.stop()
                    self._refill_timer.start(_REFILL_DEBOUNCE_MS)

    def _clear_columns(self) -> None:
        """Drop every painted column, keeping the current price band.

        The band rebuild and the database refill both need this, and both
        need it to clear the same set. _absorb_ticks is the one that is easy
        to miss: it feeds detect_aggressor_bubbles() with (tick, column
        index) pairs, and an index means nothing once columns renumber from
        0. Worse, the bubble markers already drawn from stale entries are
        never removed -- only _redraw_orderflow_markers' own clear-then-draw
        does that -- so they sit at their old data coordinates forever,
        reported as "aggressor bubbles stuck on screen, not updating".

        Dropping the ticks has to drop the high-water mark with them. The
        next _load_absorb_ticks() reads _absorb_last_ts to decide between a
        full window query and an incremental one, so a surviving mark asks
        only for ticks newer than it -- and the columns a refill then paints
        are all OLDER than that, which is why the database fill arrived with
        no bubbles on it. An in-flight worker carries its own mark, so it is
        retired here too rather than being allowed to land on a cleared grid.
        """
        if self._absorb_worker is not None:
            _retire_worker(self._absorb_worker)
            self._absorb_worker = None
        self._bid_grid[:]    = 0.0
        self._ask_grid[:]    = 0.0
        self._col_ts         = []
        self._snap_cols      = deque()
        self._snap_rows      = 0
        self._snap_seq       = 0
        self._simb_cache     = None
        self._mid_prices     = []
        self._absorb_ticks   = []
        self._absorb_last_ts = None
        self._clear_overlay_items()

    def _start_prefill(self) -> bool:
        """Fill every visible column from the collector's database.

        False when one is already in flight: _on_bulk_ready clears
        _needs_init, so a second worker would only repeat the query.

        "In flight" is `_bulk_worker is not None`, not isRunning(). A worker
        that has emitted its result is already stopped while its queued
        callback waits on the GUI thread, so isRunning() would wave a second
        one through -- and then the first callback runs, sets _bulk_worker to
        None, and drops the last reference to a thread that IS running. Qt
        aborts the process for that ("QThread: Destroyed while thread is
        still running"). Both the callback and _reset_grid clear the slot, so
        it cannot stay occupied.
        """
        if not self._code:
            return False
        if self._bulk_worker is not None:
            return False
        self._bulk_worker = _WindowPrefillWorker(
            self._code, self._max_cols_spin.value(),
            self._col_secs_spin.value())
        self._bulk_worker.done.connect(self._on_bulk_ready)
        self._bulk_worker.start()
        return True

    def _refill_after_rebuild(self) -> None:
        """Debounce target for a price-band rebuild (see _maybe_init_price_range)."""
        if not (self._live and self._code) or self._hist_secs is not False:
            return
        if self._needs_init and self._start_prefill():
            return          # _on_bulk_ready restarts the column timer
        # Nothing to fill, or a fill is already running: put the column timer
        # back, because scheduling this stopped it.
        if not self._timer.isActive():
            self._timer.start(self._col_secs_spin.value() * 1000)

    def _paint_column(self, col: int, snap: list[dict]) -> float | None:
        """Write *snap* into grid column *col* and return that column's mid.

        Clears the column first. For an appended column that is a no-op (the
        row is already zero), but it is what makes repainting the live
        rightmost column correct: without it, a price level that has since
        left the book would keep its last volume painted there forever.

        Levels are ADDED into their bin, not assigned. A bin is wider than a
        tick: the price span is at least +/-1% of mid divided by n_price,
        which on SOXL measures about 2.76 cents against a 1-cent tick, so most
        nonzero bins hold two or three price levels. Assigning let whichever
        level was written last win. Measured over 23 RTH days: 90% of nonzero
        bins held more than one level, the grid showed 39% of the shares
        actually resting in the band, and the rank correlation between what
        was displayed and what was there was 0.61 -- an ordering error, not a
        scale factor a normalizer could absorb. The clear above is what keeps
        += from accumulating repeated pushes into the same live column.

        Also refreshes _best_bid/_best_ask, each held over when this snapshot
        has no levels on that side (a merged snapshot can legitimately be
        one-sided -- see feeds.order_book_merge).
        """
        min_vol = self._min_vol_spin.value()
        self._bid_grid[col] = 0.0
        self._ask_grid[col] = 0.0
        for row in snap:
            if row["volume"] < min_vol:
                continue
            p_bin = int((row["price"] - self._price_min) / self._bin_size)
            if not (0 <= p_bin < self._bid_grid.shape[1]):
                continue
            if row["side"] == "BID":
                self._bid_grid[col, p_bin] += row["volume"]
            else:
                self._ask_grid[col, p_bin] += row["volume"]

        bid_prices = [r["price"] for r in snap if r["side"] == "BID"]
        ask_prices = [r["price"] for r in snap if r["side"] == "ASK"]
        col_bid = max(bid_prices) if bid_prices else None
        col_ask = min(ask_prices) if ask_prices else None
        self._best_bid = col_bid if col_bid is not None else self._best_bid
        self._best_ask = col_ask if col_ask is not None else self._best_ask
        return _calc_col_mid(snap)

    def _push_column(self, snap: list[dict],
                     ts: datetime | None = None,
                     is_fill: bool = False) -> None:
        """Append one OB snapshot as the rightmost column, rolling if full.

        *ts*: use for historical pre-fill (DB timestamp); omit for live updates
        (wall-clock time is used).
        *is_fill*: `snap` is the last known snapshot repeated because the book
        hasn't actually changed since -- still paints the grid/price-path (so
        the heatmap stays visually continuous), but does not record entries
        into _raw_snaps or overwrite _latest_snap, since those feed iceberg/
        spoof detection which look for volume genuinely refreshing.
        """
        max_cols = self._max_cols_spin.value()

        if len(self._col_ts) >= max_cols:
            self._bid_grid = np.roll(self._bid_grid, -1, axis=0)
            self._ask_grid = np.roll(self._ask_grid, -1, axis=0)
            self._bid_grid[-1] = 0.0
            self._ask_grid[-1] = 0.0
            self._col_ts.pop(0)
            if self._mid_prices:
                self._mid_prices.pop(0)
            # Drop the column's rows with the column. One popleft, where the
            # flat buffer rebuilt the whole list on every roll -- see the
            # note on _snap_cols. Popped unconditionally and paired with the
            # _col_ts.pop above rather than filtered by timestamp: a fill
            # column can carry the PREVIOUS column's timestamp (_on_snap_ready
            # repeats the last book under its own stamp when nothing changed),
            # so a cutoff comparison does not identify one column.
            #
            # Unconditional, and that is the point: `if self._snap_cols:`
            # would let a deque that had fallen out of step with _col_ts keep
            # running, popping the wrong column from here on with nothing
            # said. The invariant is supposed to hold on every path, so the
            # failure mode worth having is the loud one.
            assert len(self._snap_cols) == len(self._col_ts) + 1, (
                f"{len(self._snap_cols)} snapshot columns against "
                f"{len(self._col_ts)} grid columns: something wrote _col_ts "
                f"without writing _snap_cols")
            self._snap_rows -= len(self._snap_cols.popleft())

        col    = len(self._col_ts)
        # _clock_corr, not a bare now(): a column with no stamp of its own
        # still has to land on the same clock as the ones that do, or the
        # timer's fill columns and the feed's real ones drift apart inside
        # one grid. See _on_push.
        col_ts = ts if ts is not None else (
            datetime.now(_ET).replace(tzinfo=None)
            + timedelta(seconds=self._clock_corr))
        self._col_ts.append(col_ts)
        self._mid_prices.append(self._paint_column(col, snap))

        # Appended even for a fill column, which leaves it empty. The slot
        # has to exist either way: _snap_cols[i] is _col_ts[i], and that is
        # what lets the trim above pop the two together.
        rows: list[dict] = []
        self._snap_cols.append(rows)

        if not is_fill:
            for row in snap:
                self._snap_seq += 1
                rows.append({
                    "ts":     col_ts,
                    "seq":    self._snap_seq,
                    "side":   row["side"],
                    "price":  row["price"],
                    "volume": row["volume"],
                })
            self._snap_rows += len(rows)
            self._latest_snap = snap   # cache for depth-to-cursor calculation

    def _on_bulk_ready(self, snapshots: list) -> None:
        """Push historical pre-fill columns then switch to the normal timer."""
        self._needs_init  = False
        self._bulk_worker = None
        if self._hist_secs is not False:
            # A replay started while this was in flight. Its five live columns
            # belong to the other mode, and the timer restart at the bottom
            # would put the feed back on top of the replayed grid -- which is
            # how a fast replay could still end up live a second later.
            return
        # One band, taken from the newest snapshot, rather than re-deriving it
        # per column: _maybe_init_price_range wipes the grid when it decides to
        # rebuild, so calling it 240 times mid-fill would throw away most of
        # what had just been painted. The newest book is also the right one to
        # scale by -- this is the live view, about to continue from there.
        snapshots = [sn for sn in snapshots if sn]
        if snapshots:
            # _in_bulk_fill so the rebuild this may trigger does not schedule
            # another fill on top of the one being delivered.
            self._in_bulk_fill = True
            try:
                self._maybe_init_price_range(snapshots[-1])
            finally:
                self._in_bulk_fill = False
            # The fill covers the whole window up to the newest stored
            # snapshot, so it is authoritative. Anything the live feed
            # appended while it was in flight is both redundant and newer
            # than what is about to be painted to the right of it.
            self._clear_columns()
        for snap in snapshots:
            self._push_column(snap, ts=snap[0]["ts"])
        if self._col_ts:
            self._render()
            self._redraw_orderflow_markers()
            self._load_absorb_ticks()
            self._reset_view()   # fit view to the freshly loaded pre-fill data
        # Start normal one-by-one updates
        if self._live and self._code:
            self._timer.start(self._col_secs_spin.value() * 1000)
            self._on_tick()

    def _schedule_render(self) -> None:
        """Ask for a render soon, so a burst of pushes costs one.

        Armed only when it is not already armed, which bounds the wait at
        _RENDER_COALESCE_MS from the FIRST push of a burst. Restarting the
        timer on every call -- the usual debounce -- would starve outright:
        pushes arrive ~140 ms apart on average and ~14 ms apart inside a
        burst, so the deadline would keep being pushed back and the grid
        would stop repainting exactly while the feed was busiest.
        """
        if not self._render_timer.isActive():
            self._render_timer.start(_RENDER_COALESCE_MS)

    def _schedule_orderflow_redraw(self) -> None:
        """Ask for a marker redraw soon, collapsing duplicates into one.

        Same arming rule and the same reason as _schedule_render.

        Used by _on_tick and _on_absorb_ready, the pair that fire together
        on one column tick. Everything else still calls
        _redraw_orderflow_markers directly, for two different reasons:
        a control a user just moved (_on_controls_changed,
        _on_absorb_changed, _reset_view) would read as broken answering a
        quarter second late, while _on_snap_ready and _on_bulk_ready are
        automatic but deliberately left alone -- the first is the DB-poll
        fallback whose exact redraw-per-roll count
        test_liq_hm_marker_refresh.py guards against a bug reported twice,
        and the second runs once per bulk fill. Those synchronous calls do not
        cancel a redraw already armed, so a user action during a pending one
        costs at most one extra pass; the cancel is not put inside
        _redraw_orderflow_markers because test_liq_hm_grid_fidelity.py calls
        that function unbound on a SimpleNamespace holding only the
        attributes it touches, where self._marker_timer does not exist.
        """
        if not self._marker_timer.isActive():
            self._marker_timer.start(_MARKER_COALESCE_MS)

    def _render(self) -> None:
        # Whoever asked for this one, a scheduled render is now redundant.
        self._render_timer.stop()
        n = len(self._col_ts)
        if n == 0 or self._bin_size == 0.0:
            return

        rect     = QRectF(0.0, self._price_min,
                          float(n), self._price_max - self._price_min)
        bid_view = self._bid_grid[:n]
        ask_view = self._ask_grid[:n]

        gamma = self._gamma_spin.value()
        if self._bid_ask_cb.isChecked():
            self._img_combined.setVisible(False)
            for img, grid, color in (
                (self._img_bid, bid_view, _TEAL),
                (self._img_ask, ask_view, _RED),
            ):
                rgba = _single_rgba(grid, color, gamma)
                if rgba is not None:
                    img.setImage(rgba)
                    img.setRect(rect)
                    img.setVisible(True)
                else:
                    img.setVisible(False)
        else:
            self._img_bid.setVisible(False)
            self._img_ask.setVisible(False)
            rgba = _hot_rgba(bid_view + ask_view, gamma)
            if rgba is not None:
                self._img_combined.setImage(rgba)
                self._img_combined.setRect(rect)
                self._img_combined.setVisible(True)
            else:
                self._img_combined.setVisible(False)

        self._time_axis.update_timestamps(self._col_ts)
        max_cols = self._max_cols_spin.value()
        # Minimum tick gap = max_cols // 10 so labels are never crowded even
        # when only a few columns of data exist in the full-width view. A
        # replayed range can hold far more columns than the live buffer, so
        # take whichever is larger or a day's worth would print 150 labels.
        step = max(max(n, max_cols) // 10, 1)
        # Guarded, but NOT for the chart's reason, and the difference is
        # the whole reason this needed measuring before it was written.
        #
        # The chart skips ~98% because its tick list barely moves:
        # len(klines) sat at 2701/2702 for a whole session. Nothing like
        # that is true here. _add_column pops index 0 once the buffer is
        # full, so every column shifts the list and the DATETIME at a fixed
        # index differs on every single render -- a guard that compared
        # timestamps would never fire once.
        #
        # What repeats is the LABEL. These are strftime("%H:%M"), so a
        # given tick only changes when its column crosses a minute, while
        # _render_timer fires every _RENDER_COALESCE_MS = 100 ms whether a
        # column arrived or not. Those two rates are independent, and that
        # is the whole of it: pushes are set by label turnover, renders by
        # the timer. Driven on a real window at the live settings (History
        # 720, Col(s) 1), 600 renders:
        #
        #     unguarded   600 real setTicks / 600 renders   100.0%
        #     guarded       5 real setTicks / 600 renders     0.8%
        #
        # Do NOT restate this per column -- an earlier version of this
        # comment counted one render per column, got 91.9%, and claimed
        # Col(s) did not move it. In that caliber Col(s)=12 and 60 give
        # 0.0%; the number was an artifact of the denominator. The thing
        # that really does not move is the absolute push count: 106 over
        # the same span at 1, 5, 10 and 20 renders per column.
        #
        # The basis is the frame counts. v0.107.4 said this push had been
        # benched off this window once and shown nothing beyond noise,
        # citing test_axis_cache.py::test_the_time_axis_under_real_renders
        # -- that test drove _render on an EMPTY window and measured 0
        # out of 0, so there is no such null result. Retracted; the
        # counts are what is left, and they are these:
        # MOOMOO_AXIS_PROBE's complete 2026-12-01 morning log put
        # this window at 36,678 frames, 27,271 of them invalidating an
        # axis (74.4%), against the chart's 17,601 / 301 (1.7%) -- the
        # chart's guard had already landed. Its per-axis table attributes
        # 27,269 of those 27,271 to THIS axis alone. What that saves in
        # milliseconds is still NOT measured; the redundancy is.
        set_ticks_if_changed(
            self._plot_widget.getPlotItem().getAxis("bottom"),
            [[(i, self._col_ts[i].strftime("%H:%M"))
              for i in range(0, n, step)]])

        if n <= 1:
            self._plot_widget.setXRange(0, max_cols + self._right_margin_cols(), padding=0)
            self._plot_widget.setYRange(self._price_min, self._price_max, padding=0)

        # Mid-price path line
        if self._price_path_cb.isChecked() and self._mid_prices:
            self._update_price_path(n)
            self._price_path_item.setVisible(True)
        else:
            self._price_path_item.setVisible(False)

        # Update best bid/ask spread lines
        if self._best_bid is not None:
            self._set_quote_line(self._bid_line, self._bid_label, self._best_bid, "B")
        if self._best_ask is not None:
            self._set_quote_line(self._ask_line, self._ask_label, self._best_ask, "A")

        # Auto-follow: _price_min/_price_max (and the view Y-range set from
        # them at n<=1) only get refreshed on a full grid rebuild, which is
        # gated by a 30%-of-band dead zone (see _maybe_init_price_range) --
        # below that threshold price can already sit outside the still-fixed
        # view for a while, so the heatmap appears to drift off the top/
        # bottom of the window well before any rebuild fires. Re-center
        # (same zoom span, no rebuild) whenever price nears/passes the edge.
        if n > 1 and self._best_bid is not None and self._best_ask is not None:
            self._follow_price_view((self._best_bid + self._best_ask) / 2)

    def _follow_price_view(self, price: float) -> None:
        """Re-center the Y-range around `price` if it has drifted near/past
        the edge of the current view, preserving the view's zoom span so a
        manual zoom isn't fought every tick."""
        ylo, yhi = self._plot_widget.getPlotItem().vb.viewRange()[1]
        span = yhi - ylo
        if span <= 0:
            return
        margin = span * 0.1
        if ylo + margin <= price <= yhi - margin:
            return
        self._plot_widget.setYRange(price - span / 2, price + span / 2, padding=0)

    def set_red_up(self, red_up: bool) -> None:
        """Sync bid/ask line colors with the main chart's red-up convention.

        red-up=True  (CN): ask=RED  bid=TEAL
        red-up=False (WS): ask=TEAL bid=RED
        """
        self._red_up = red_up
        bid_col = _TEAL if red_up else _RED
        ask_col = _RED  if red_up else _TEAL
        self._bid_line.setPen(pg.mkPen(bid_col, width=1, style=Qt.PenStyle.DashLine))
        self._bid_label.setColor(bid_col)
        self._ask_line.setPen(pg.mkPen(ask_col, width=1, style=Qt.PenStyle.DashLine))
        self._ask_label.setColor(ask_col)
        if self._best_bid is not None:
            self._set_quote_line(self._bid_line, self._bid_label, self._best_bid, "B")
        if self._best_ask is not None:
            self._set_quote_line(self._ask_line, self._ask_label, self._best_ask, "A")

    def _set_quote_line(
        self,
        line: pg.InfiniteLine,
        label: pg.TextItem,
        price: float,
        prefix: str,
    ) -> None:
        """Position a bid/ask InfiniteLine and its price label at the left edge of the view."""
        line.setValue(price)
        line.setVisible(True)
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
        label.setText(f"{prefix} {price:.2f}")
        label.setPos(xlo + (xhi - xlo) * 0.005, price)
        label.setVisible(True)

    def _update_price_path(self, n: int | None = None) -> None:
        """Rebuild the price path curve, appending the live mid as a trailing point."""
        if n is None:
            n = len(self._col_ts)
        if not self._mid_prices:
            return
        xs = np.arange(n, dtype=np.float64) + 0.5
        ys = np.array(
            [m if m is not None else np.nan for m in self._mid_prices[:n]],
            dtype=np.float64,
        )
        if self._live_mid is not None:
            xs = np.append(xs, float(n))
            ys = np.append(ys, self._live_mid)
        self._price_path_item.setData(xs, ys)

    @pyqtSlot(float, float)
    def update_quote(self, bid: float, ask: float) -> None:
        """Update Best Bid/Ask spread lines only.

        Called from get_market_snapshot (regular-session data) — does NOT
        touch _live_mid to avoid a mismatch with after-hours OB prices.
        """
        if bid > 0:
            self._best_bid = bid
            self._set_quote_line(self._bid_line, self._bid_label, bid, "B")
        if ask > 0:
            self._best_ask = ask
            self._set_quote_line(self._ask_line, self._ask_label, ask, "A")

    @pyqtSlot(float, float)
    def update_live_price(self, bid: float, ask: float) -> None:
        """Update the price path trailing point from real-time QUOTE subscription.

        Only called from the QUOTE push handler so the mid always reflects the
        correct session (extended hours included).  Safe to invoke via
        QMetaObject.invokeMethod from a non-Qt thread.
        """
        if bid > 0 and ask > 0:
            self._live_mid = (bid + ask) / 2
            if self._price_path_cb.isChecked() and self._mid_prices:
                self._update_price_path()

    # ── iceberg / spoof detection and drawing ──────────────────────────────────

    def _build_bucket_to_idx(self) -> dict:
        """Map each column's exact timestamp to its column index.

        Detection functions place an event at the exact column it occurred
        in. This used to go through candle_start(ts, cm) with cm floored to
        1 minute -- fine when each column spanned tens of seconds, but at
        Col(s)=1 a single minute covers 60 actual columns, so every event
        detected anywhere within that minute got pinned to the *first* of
        those 60 columns regardless of when within that minute it actually
        happened. Two genuinely different moments (price having moved
        substantially between them) would then be drawn at the same
        x-position (reported: two imbalance markers, one at an ask price one
        at a bid price, both appearing at the same column). _raw_snaps
        entries are always tagged with the exact column timestamp they were
        recorded under (see _push_column), so a direct dict lookup gives
        exact per-column placement regardless of col_secs -- no coarsening.
        """
        return {ts: i for i, ts in enumerate(self._col_ts)}

    def _flat_snaps(self) -> list[dict]:
        """Every recorded book row, oldest column first, in arrival order.

        For the two detectors that cannot skip work by column: both walk a
        level's whole history, and detect_spoofs iterates its argument four
        separate times, so neither can take a generator.

        This is a real cost -- measured at 25.9 ms on a 894k-row window --
        and it is only paid when the Iceberg or Spoof box is ticked. Both
        are off by default, and both already cost far more than this inside
        the detector itself: 660 ms and 2,314 ms on the same window, so the
        two copies built here are 1.7% of what they feed.

        That ratio is what makes calling it twice acceptable, and it is the
        first thing that stops being true if the per-column rows become
        arrays: this would turn from copying pointers into rebuilding
        dicts. Merge the two calls then, not now.
        """
        return list(chain.from_iterable(self._snap_cols))

    def _redraw_orderflow_markers(self) -> None:
        self._clear_overlay_items()
        if self._bin_size == 0.0:
            return
        # Iceberg, spoof and imbalance all read the book buffer; aggressor
        # bubbles read ticks and do not. Bailing out on an empty book used to
        # take the bubbles with it, which is why a replay -- where the buffer
        # is deliberately empty on purpose -- detected bubbles and drew none.
        #
        # The row count, not `bool(self._snap_cols)`: a replay holds one
        # empty list per replayed column, so the deque is full while the book
        # is empty and the deque's truth value would turn all three of these
        # back on over exactly the columns they are meant to skip.
        has_book = self._snap_rows > 0

        bucket_to_idx = self._build_bucket_to_idx()
        min_vol = self._min_vol_spin.value()
        # The GRID's width. These three use it only to bound-check
        # `0 <= p_bin < n_price`, so passing the control's value while
        # the grid runs wider discards every marker above that index --
        # on QQQ the touch sits at bins 112-116, which is all of them.
        n_price = self._bid_grid.shape[1]

        if has_book and self._ice_cb.isChecked():
            from analysis.orderflow_detect import detect_icebergs
            icebergs = detect_icebergs(
                self._flat_snaps(), bucket_to_idx, self._bin_size, self._price_min,
                n_price,
                min_refreshes=self._ice_min_ref_spin.value(),
                vol_threshold=min_vol,
                best_bid=self._best_bid,
                best_ask=self._best_ask,
                col_secs=self._col_secs_spin.value(),
            )
            self._draw_iceberg_markers(icebergs)

        if has_book and self._spoof_cb.isChecked():
            from analysis.orderflow_detect import detect_spoofs
            spoofs = detect_spoofs(
                self._flat_snaps(),
                bucket_to_idx, self._bin_size, self._price_min,
                n_price,
                min_vol=float(min_vol),   # 0 → auto median of latest snapshot
                max_duration_secs=self._spoof_dur_spin.value(),
            )
            self._draw_spoof_markers(spoofs)

        if has_book and self._simb_cb.isChecked():
            from analysis.orderflow_detect import (
                StackedImbalanceCache, detect_stacked_imbalance)
            if self._simb_cache is None:
                self._simb_cache = StackedImbalanceCache()
            simbs = detect_stacked_imbalance(
                # None, and the columns instead: this is the one reader that
                # can skip whole columns it has already evaluated, so handing
                # it a flattened list would put back the full-window walk the
                # per-column cache exists to avoid.
                None,
                bucket_to_idx, self._bin_size, self._price_min,
                n_price,
                snap_cols=self._snap_cols,
                min_levels=self._simb_levels_spin.value(),
                imbalance_ratio=self._simb_ratio_spin.value(),
                # Deliberately NOT min_vol. That spinbox is the heatmap's
                # display filter, and feeding it here corrupts the detector in
                # two different ways, neither visible from the control.
                # Below the threshold a level is DROPPED from the list, so
                # every rank beneath it shifts up and rank k stops meaning
                # "k levels from the touch" on both sides at once -- which is
                # the entire premise of pairing by rank. A moderate filter
                # therefore pushes the trigger rate DOWN while quietly
                # changing what is being compared.
                # Then, once a side holds fewer than max_depth levels, the
                # zero-fill applies: a missing rank is 0 volume, an infinite
                # ratio, fully imbalanced -- and the rate jumps far ABOVE
                # baseline, nearly all of it division by zero.
                # Two runs, both SOXL RTH at a 5s stride, 7 days and 1 day:
                #   MinVol    0     500    1000   2000   3000
                #   7 days  16.8%   5.2%    4.5%  37.2%     --
                #   1 day    4.5%   1.7%    0.4%   2.1%  43.1%
                # The shape is the same and the breakpoint is not: where a
                # side runs short depends on how deep the book is that day.
                # That is the point -- the control is non-monotonic and its
                # turning point moves, so no user could predict it.
                # Every level participates here at its real size.
                min_vol=0.0,
                max_depth=self._simb_depth_spin.value(),
                cache=self._simb_cache,
                # The newest column, and only it, is still taking pushes --
                # they all carry its timestamp. Anything older can be reused.
                # Taken by position, not as max(_col_ts): _clock_corr is
                # re-measured on every push, so a column's stamp can step
                # backwards and the newest one need not be the largest.
                live_ts=self._col_ts[-1] if self._col_ts else None,
            )
            self._draw_simb_markers(simbs)

        self._draw_wall_labels()

        if self._absorb_cb.isChecked() and self._absorb_ticks:
            from analysis.orderflow_detect import detect_aggressor_bubbles
            bubbles = detect_aggressor_bubbles(
                self._absorb_ticks,
                self._col_ts,
                self._mid_prices,
                col_secs=self._col_secs_spin.value(),
                min_delta_vol=float(self._absorb_min_vol_spin.value()),
            )
            self._draw_absorb_bubbles(bubbles)

    def _draw_iceberg_markers(self, icebergs: list[tuple]) -> None:
        """Bright-purple horizontal line segments at detected iceberg price levels.

        Brightness encodes refresh intensity (more refreshes = brighter).
        """
        if not icebergs:
            return
        max_ref = max(ice[3] for ice in icebergs)
        N_TIERS = 5
        tier_xs: dict[int, list] = {t: [] for t in range(N_TIERS)}
        tier_ys: dict[int, list] = {t: [] for t in range(N_TIERS)}
        for (bar_start, bar_end, price, n_ref) in icebergs:
            tier = min(int((n_ref - 1) / max(max_ref, 1) * N_TIERS), N_TIERS - 1)
            tier_xs[tier] += [float(bar_start), float(bar_end) + 0.9]
            tier_ys[tier] += [price, price]

        for tier in range(N_TIERS):
            if not tier_xs[tier]:
                continue
            alpha = int(70 + 185 * tier / max(N_TIERS - 1, 1))
            pen   = pg.mkPen(color=(224, 64, 251, alpha), width=2)
            item  = pg.PlotCurveItem(
                x=np.array(tier_xs[tier]),
                y=np.array(tier_ys[tier]),
                pen=pen, connect="pairs",
            )
            item.setZValue(10)
            self._plot_widget.addItem(item)
            self._iceberg_items.append(item)

    def _draw_spoof_markers(self, spoofs: list[tuple]) -> None:
        """Orange ▲/▼ triangles at detected spoof events + dotted duration line."""
        if not spoofs:
            return
        ORANGE = (255, 140, 0, 210)
        up_xs, up_ys     = [], []
        down_xs, down_ys = [], []
        line_xs, line_ys = [], []

        for (appear_bar, disappear_bar, price, side) in spoofs:
            if side == "BID":
                up_xs.append(float(appear_bar))
                up_ys.append(price)
            else:
                down_xs.append(float(appear_bar))
                down_ys.append(price)
            line_xs += [float(appear_bar), float(disappear_bar) + 0.9]
            line_ys += [price, price]

        outline = pg.mkPen("white", width=1)
        if up_xs:
            scat = pg.ScatterPlotItem(
                x=up_xs, y=up_ys,
                symbol=_SYM_UP, size=15,
                pen=outline,
                brush=pg.mkBrush(*ORANGE),
            )
            scat.setZValue(11)
            self._plot_widget.addItem(scat)
            self._spoof_items.append(scat)

        if down_xs:
            scat = pg.ScatterPlotItem(
                x=down_xs, y=down_ys,
                symbol=_SYM_DOWN, size=15,
                pen=outline,
                brush=pg.mkBrush(*ORANGE),
            )
            scat.setZValue(11)
            self._plot_widget.addItem(scat)
            self._spoof_items.append(scat)

        if line_xs:
            line = pg.PlotCurveItem(
                x=np.array(line_xs), y=np.array(line_ys),
                pen=pg.mkPen(color=ORANGE, width=1,
                             style=Qt.PenStyle.DotLine),
                connect="pairs",
            )
            line.setZValue(10)
            self._plot_widget.addItem(line)
            self._spoof_items.append(line)

    def _draw_simb_markers(self, simbs: list[tuple]) -> None:
        """Vertical bars at stacked-imbalance zones.

        Lime = bullish (BID dominates); pink = bearish (ASK dominates).
        Each bar spans [price_lo, price_hi] at the snapshot's column.
        mean_ratio is returned by the detector but not drawn -- every bar is
        painted at the same opacity.
        """
        if not simbs:
            return

        # Measured as OKLab dE x100 against each side's own heatmap band at
        # its brightest (alpha 180), which is where a stacked imbalance is
        # most likely to sit: lime on teal scores 37.4. Pink A200 scored only
        # 15.7 on the ask band -- same red family, close lightness -- so the
        # bearish bar was less than half as visible as the bullish one.
        # Pink 100 keeps pink meaning bearish but separates by LIGHTNESS
        # instead of hue: 29.5 against the band, 26.2 from the lime bar.
        # White (43.1) is the price path, the crosshair and the wall labels;
        # yellow (39.7) separates well but sits 11.5 from lime, and bull vs
        # bear is the one pair that must never be confusable.
        _BID_COL = (178, 255,  89)   # Lime A200 — dE 37.4 vs the teal band
        _ASK_COL = (248, 187, 208)   # Pink 100  — dE 29.5 vs the red band

        bid_xs: list[float] = []
        bid_ys: list[float] = []
        ask_xs: list[float] = []
        ask_ys: list[float] = []

        for bar_idx, price_lo, price_hi, direction, mean_ratio in simbs:
            cx = float(bar_idx) + 0.45   # centre of the column
            if direction == "BID":
                bid_xs += [cx, cx, np.nan]
                bid_ys += [price_lo, price_hi, np.nan]
            else:
                ask_xs += [cx, cx, np.nan]
                ask_ys += [price_lo, price_hi, np.nan]

        for xs, ys, col in (
            (bid_xs, bid_ys, _BID_COL),
            (ask_xs, ask_ys, _ASK_COL),
        ):
            if not xs:
                continue
            item = pg.PlotCurveItem(
                x=np.array(xs, dtype=np.float64),
                y=np.array(ys, dtype=np.float64),
                pen=pg.mkPen(color=(*col, 220), width=5),
                connect="finite",
            )
            item.setZValue(12)
            self._plot_widget.addItem(item)
            self._simb_items.append(item)

    def _draw_absorb_bubbles(self, bubbles: list[tuple]) -> None:
        """Draw ScatterPlotItem bubbles at aggressor events on the price path.

        Gold   = dominant BUY aggression (net buyers exceeded threshold).
        Purple = dominant SELL aggression (net sellers exceeded threshold).
        Bubble size scales with net delta volume (8–30 px range).
        Hovering a bubble shows a tooltip with direction and net delta volume.
        """
        if not bubbles:
            return
        _GOLD   = (255, 160,   0, 200)   # gold   — buy aggressor
        _PURPLE = (171,  71, 188, 200)   # purple — sell aggressor

        max_vol = max(b[3] for b in bubbles)
        outline = pg.mkPen("white", width=0.5)
        spots = []
        for col_idx, price, direction, vol in bubbles:
            size  = 8.0 + 22.0 * (vol / max_vol)
            color = _GOLD if direction == "BUY" else _PURPLE
            spots.append({
                "pos":   (float(col_idx) + 0.5, price),
                "size":  size,
                "pen":   outline,
                "brush": pg.mkBrush(*color),
                "data":  {"direction": direction, "vol": vol, "price": price},
            })

        scat = pg.ScatterPlotItem(spots=spots, hoverable=True, tip=None)
        scat.setZValue(12)
        scat.sigHovered.connect(self._on_absorb_hovered)
        self._plot_widget.addItem(scat)
        self._absorb_items.append(scat)

    def _on_absorb_hovered(self, scatter, points, ev) -> None:
        from PyQt6.QtWidgets import QToolTip
        from PyQt6.QtGui import QCursor
        if len(points) == 0:
            QToolTip.hideText()
            return
        d = points[0].data()
        label = "BUY aggressor" if d["direction"] == "BUY" else "SELL aggressor"
        QToolTip.showText(
            QCursor.pos(),
            f"{label}\nPrice: {d['price']:.2f}\nΔvol: {d['vol']:,.0f}")

    def _load_absorb_ticks(self) -> None:
        """Trigger background tick load for the current display window."""
        if not self._absorb_cb.isChecked() or not self._code or not self._col_ts:
            return
        if self._absorb_worker is not None and self._absorb_worker.isRunning():
            # Record that the window has advanced; re-load immediately after the
            # current worker finishes so bubbles stay current during busy markets.
            self._absorb_reload_pending = True
            return
        self._absorb_reload_pending = False
        # A replay column spans its bucket, not Col(s); using the live value
        # here would pad the query by a second either side of a range whose
        # columns are half a minute wide.
        col_secs = self._hist_bucket or self._col_secs_spin.value()
        if self._absorb_last_ts is None:
            # Full load: query the entire visible window.
            start = self._col_ts[0] - timedelta(seconds=col_secs)
        else:
            # Incremental: fetch only ticks strictly after the last cached one.
            start = self._absorb_last_ts + timedelta(milliseconds=1)
        end = self._col_ts[-1] + timedelta(seconds=col_secs * 2)
        self._absorb_worker = _AbsorbTickWorker(self._code, start, end)
        self._absorb_worker.done.connect(self._on_absorb_ready)
        self._absorb_worker.start()

    def _on_absorb_ready(self, ticks: list) -> None:
        """Receive ticks from background worker; merge into cache incrementally."""
        if ticks:
            # Append new ticks and update the high-water mark.
            self._absorb_ticks.extend(ticks)
            self._absorb_last_ts = ticks[-1]["ts"]
            # Trim entries that have scrolled off the left edge of the heatmap.
            if self._col_ts:
                cutoff = self._col_ts[0]
                self._absorb_ticks = [t for t in self._absorb_ticks
                                      if t["ts"] >= cutoff]
        # The other half of the pair _on_tick starts: coalesced so the
        # worker returning does not buy a second full detection pass over the
        # same window the tick already asked about.
        self._schedule_orderflow_redraw()
        if self._absorb_reload_pending:
            self._load_absorb_ticks()

    def _on_absorb_changed(self) -> None:
        """Checkbox or MinΔ changed: redraw if ticks are cached, else load from DB."""
        self._update_legend()
        if self._absorb_cb.isChecked():
            if self._absorb_ticks:
                # Ticks already cached — threshold change only, redraw immediately.
                self._redraw_orderflow_markers()
            else:
                self._load_absorb_ticks()
        else:
            for item in self._absorb_items:
                self._plot_widget.removeItem(item)
            self._absorb_items.clear()

    def _draw_wall_labels(self) -> None:
        """Write each thick resting level's price and size next to its band.

        The heatmap shows where size sits but not what price that is -- reading
        a band off the axis is guesswork on a 100-bin scale. This labels the
        biggest ones outright.

        Ranked on the largest size a price bin reached anywhere in the visible
        window, not on the newest column: the bands that read as walls are the
        ones that persisted, and a one-snapshot flash should not outrank them.
        Bins are merged when adjacent so a wall spanning two bins is labelled
        once, at its heavier half.

        A candidate must also render at _WALL_MIN_BRIGHT or above, computed
        through the same log -> percentile -> gamma pipeline as the image and
        over the same grid the active mode draws (combined, or one side). Size
        alone would label levels the current Gamma has faded to black, and miss
        bright ones; this way raising Gamma culls the labels with the picture.

        Finally, a level that has been empty throughout the grace period is
        dropped however bright its history still reads -- see
        _WALL_MAX_EMPTY_SECS.
        """
        if not self._wall_cb.isChecked() or self._bin_size <= 0:
            return
        n_cols = len(self._col_ts)
        if n_cols == 0:
            return

        top_n = self._wall_n_spin.value()
        min_vol = float(self._min_vol_spin.value())
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
        lo = max(0, int(np.floor(xlo)))
        hi = min(n_cols, int(np.ceil(xhi)))
        if hi <= lo:
            lo, hi = 0, n_cols

        gamma = self._gamma_spin.value()
        combined = not self._bid_ask_cb.isChecked()
        col_secs = self._hist_bucket or self._col_secs_spin.value()
        grace = max(_WALL_MAX_EMPTY_SECS,
                    (hi - lo) * col_secs * _WALL_MAX_EMPTY_FRAC)
        # +1: the newest column itself is the first one that can be empty.
        grace_lo = max(lo, hi - 1 - int(grace / max(col_secs, 1e-9)))

        # Levels of the live book, for the wall gate below.
        snap_vols = np.array(
            [r["volume"] for r in (self._latest_snap or [])
             if r.get("volume", 0) > 0], dtype=float)

        # The touch that distances are measured from. None before the first
        # snapshot arrives, which the ranking below falls back for.
        mid = (None if self._best_bid is None or self._best_ask is None
               else (self._best_bid + self._best_ask) / 2.0)

        # Computed once when both sides share it. With Bid/Ask combined the
        # two iterations below are handed the SAME array -- bid+ask over the
        # same columns -- so the previous shape ran an identical pipeline
        # twice and discarded one result. Checked in the running window
        # rather than argued from the code: over 179 combined redraws both
        # iterations' source hashed the same, 179 times out of 179.
        #
        # `if combined else None`, NOT an unconditional call. In split mode
        # a combined grid would be built and never read, and every
        # equivalence test would still pass -- only a call count notices
        # that, which is why there is one.
        shared = (_bright_norm(self._bid_grid[:n_cols]
                               + self._ask_grid[:n_cols], gamma)
                  if combined else None)

        for grid, side, colour in ((self._bid_grid, "B", _TEAL),
                                   (self._ask_grid, "A", _RED)):
            # Brightness as drawn. The reference percentile spans the whole
            # painted grid [:n], not the zoomed slice, because that is what the
            # renderer normalises against -- panning must not relabel.
            norm = (shared if shared is not None
                    else _bright_norm(grid[:n_cols], gamma))
            bright = norm[lo:hi].mean(axis=0)       # how much of the row is lit

            peak = grid[lo:hi].max(axis=0)          # largest size per price bin
            cur = grid[hi - 1]                      # newest column still in view

            # What counts as a wall: the top decile of the live book, or
            # Min.Vol if the user has set it higher. Too few levels to take a
            # percentile of (an empty or barely-started book) leaves the gate
            # off rather than guessing.
            gate = max(min_vol, 1.0)
            if snap_vols.size >= 20:
                gate = max(gate,
                           float(np.percentile(snap_vols, _WALL_GATE_PCT)))

            cands: list[tuple[float, int, float]] = []   # (distance, bin, peak)
            for bi in range(len(peak)):
                v = float(peak[bi])
                if v < gate or bright[bi] < _WALL_MIN_BRIGHT:
                    continue
                # Gone for the whole grace period: history, not liquidity.
                if not grid[grace_lo:hi, bi].any():
                    continue
                p = self._price_min + (bi + 0.5) * self._bin_size
                cands.append((abs(p - mid) if mid else 0.0, bi, v))

            if mid:
                cands.sort(key=lambda c: c[0])      # nearest the touch first
            else:
                # No touch yet (no snapshot): fall back to the old ranking
                # rather than ordering by a distance to nothing.
                cands.sort(key=lambda c: -bright[c[1]])

            # Rank slack is INCUMBENCY, not an extra slot: a label already up
            # keeps its place against a newcomer that is marginally nearer,
            # and only loses it once it has slipped _WALL_RANK_SLACK places.
            # Granting extra slots instead would have done nothing -- the
            # nearest top_n always fill the budget, so the straggler never
            # got drawn.
            prev = self._wall_prev.get(side, set())

            def _eff(item):
                rank, c = item
                p = self._price_min + (c[1] + 0.5) * self._bin_size
                return rank - (_WALL_RANK_SLACK if round(p, 4) in prev else 0)

            ranked = sorted(enumerate(cands), key=_eff)
            chosen = [c for _, c in ranked[:top_n]]

            # The one exception to distance: a wall that dwarfs the rest keeps
            # its label wherever it is. Peak, not current size -- it is the
            # biggest thing that formed in view -- and the grace check above
            # has already dropped it if it has since been empty throughout.
            # Placed FIRST so a full slate of near walls cannot crowd it out.
            if len(cands) >= 2:
                by_size = sorted(cands, key=lambda c: -c[2])
                if by_size[0][2] >= _WALL_TOP1_RATIO * max(by_size[1][2], 1.0):
                    if by_size[0] in chosen:
                        chosen.remove(by_size[0])
                    chosen.insert(0, by_size[0])

            # The second exception: the BRIGHTEST band always keeps a label,
            # however far out it sits. Brightness and peak size disagree, and
            # the giant rule above only catches the second -- brightness is
            # how much of the row stayed lit, so a moderate wall standing for
            # four minutes outranks a larger one that lived ten seconds.
            # Labelling the short-lived one and not the band the eye actually
            # picks out leaves the most visible thing on the panel unnamed,
            # which is what the labels are for. Unconditional: no ratio to
            # clear, because "the brightest" is already a single row.
            if cands:
                by_bright = max(cands, key=lambda c: bright[c[1]])
                if by_bright in chosen:
                    chosen.remove(by_bright)
                chosen.insert(0, by_bright)

            placed: list[int] = []
            shown: set[float] = set()
            for _, bi, v in chosen:
                # top_n near, plus the giant and the brightest.
                if len(placed) >= top_n + 2:
                    break
                # Skip a bin touching one already labelled: one wall, one label.
                if any(abs(int(bi) - q) <= 1 for q in placed):
                    continue
                placed.append(int(bi))
                price = self._price_min + (int(bi) + 0.5) * self._bin_size
                shown.add(round(price, 4))
                lbl = pg.TextItem(
                    text=self._row_label(grid, int(bi), lo, hi, side),
                    color=_WALL_TEXT_COL,
                    fill=pg.mkBrush(QColor(*_LABEL_FILL_RGBA)),
                    border=pg.mkPen(colour, width=1),
                    anchor=(1.0, 0.5),          # right edge of the text at the x
                )
                lbl.setFont(QFont("Monospace", 7))
                lbl.setZValue(14)
                self._plot_widget.addItem(lbl, ignoreBounds=True)
                self._wall_items.append(lbl)
                # y is fixed; x is re-pinned on every range change, see below.
                lbl.setPos(self._wall_label_x(), price)

            # What the next redraw grants rank slack to. Keyed by price, not
            # bin: a rebuilt price axis renumbers the bins.
            self._wall_prev[side] = shown

    def _row_label(self, grid, bi: int, lo: int, hi: int, side: str) -> str:
        """One row's book line, in the same words the pinned labels use.

        Shared rather than re-formatted at the hover site: two spellings of
        the same fact is how a panel starts disagreeing with itself.
        Returns '' for a row that held nothing in view.

        The grid only knows the bin, so the price is its centre. That is
        sub-penny while the band is narrow, but a day-long replay spreads
        ~$25 over 100 bins and a bare "164.00" would then be anywhere in a
        quarter-dollar, hence the +/- once it matters.

        Size reads "now / peak" rather than peak alone: peak would keep
        showing a wall that has since been eaten, and a level trading far
        below its peak is itself the thing worth seeing.
        """
        if self._bin_size <= 0 or hi <= lo or not (0 <= bi < grid.shape[1]):
            return ""
        peak = float(grid[lo:hi, bi].max())
        if peak <= 0:
            return ""
        cur = float(grid[hi - 1, bi])
        half = self._bin_size / 2
        price = self._price_min + (bi + 0.5) * self._bin_size
        px = f"{price:.2f}" if half <= 0.01 else f"{price:.2f}±{half:.2f}"
        size_txt = (f"{peak:,.0f}" if cur >= peak * _WALL_INTACT_FRAC
                    else f"{cur:,.0f} / {peak:,.0f}")
        fate = self._wall_fate(grid, bi, lo, hi, peak, cur, half, side)
        return f"{side} {px}  {size_txt}{fate}"

    def _hovered_rows(self, y: float) -> list[str]:
        """Book lines for the price row under the cursor, bid then ask.

        Both sides are reported when both held size there: a level that was
        a bid and later an ask is the ordinary way a price gets traded
        through, and showing only one of them would hide half of it.
        """
        if self._bin_size <= 0:
            return []
        n_cols = len(self._col_ts)
        if n_cols == 0:
            return []
        bi = int((y - self._price_min) / self._bin_size)
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
        lo = max(0, int(np.floor(xlo)))
        hi = min(n_cols, int(np.ceil(xhi)))
        if hi <= lo:
            lo, hi = 0, n_cols
        out = []
        for grid, side in ((self._bid_grid, "B"), (self._ask_grid, "A")):
            if grid is None or bi >= grid.shape[1] or bi < 0:
                continue
            txt = self._row_label(grid, bi, lo, hi, side)
            if txt:
                out.append(txt)
        return out

    def _bins_needed_for_gate(self, width: float) -> int:
        """Bins a `width`-dollar window needs before the band clears the
        pulled/eaten gate, rounded up to a step the control can hold.

        One function, because there are two callers that must never
        disagree: _wall_fate_min_bins puts this number in the legend as
        advice, and _bins_for_window acts on it. Two copies drifted the
        first time one of them gained a floating-point guard -- the legend
        said 280 while the grid ran 300.

        The guard: ceil() answers in exact arithmetic, the gate asks in
        floating point. A 16.8 window gives 280, and 16.8/280/2 is
        0.030000000000000002 -- one ULP over the 0.03 half-band, so the
        suffix stays suppressed after paying for all 280 bins. Step up
        until the division the gate itself performs comes out under.
        """
        step = self._n_price_spin.singleStep() or 1
        # Both callers guard this today, but a zero or negative width here
        # is a ZeroDivisionError in the loop below rather than an answer,
        # and nothing in the signature says the caller must check.
        if width <= 0:
            return self._n_price_spin.value()
        need = math.ceil(math.ceil(width / _WALL_FATE_MAX_BAND) / step) * step
        cap = self._n_price_spin.maximum()
        while need <= cap and width / need / 2 > _WALL_FATE_MAX_HALF:
            need += step
        return need

    def _bins_for_window(self, width: float) -> int:
        """Bins for a window `width` dollars wide: the floor, raised if the
        band would otherwise be too wide for pulled/eaten to mean anything.

        Same arithmetic as _wall_fate_min_bins, which computes the advice;
        this one acts on it so the user does not have to.

        PURE -- it does not touch the spin box. That stays the user's floor
        and every caller recomputes from it, so the count drops back when
        the window narrows or the symbol changes. Writing the control would
        make this a one-way ratchet: one wide pre-market book would pin it
        at the maximum for the session and carry that into the next symbol.

        Falls back to the FLOOR, not the maximum, when even the maximum
        cannot clear the gate. Spending 500 bins of grid and render time to
        still not get the suffix buys nothing, and the legend's "too wide at
        any Bins" is the honest thing to show there.

        CALLERS MUST REALLOCATE THE GRIDS with the number this returns, in
        the same breath as setting _bin_size. A count that differs from the
        grid's real width sends every level past the end of the array, and
        _paint_column drops those with a silent `continue`.
        """
        spin = self._n_price_spin
        cur = spin.value()
        if width <= 0:
            return cur
        need = self._bins_needed_for_gate(width)
        if need <= cur:
            return cur
        return need if need <= spin.maximum() else cur

    def _wall_fate_min_bins(self) -> int | None:
        """Bins needed before `_wall_fate` would speak, or None if unreachable.

        The suffix is gated on the half-band, which is the window width over
        Bins -- so the cure is a Bins setting, and the user has no way to
        work that out from a band width and a constant neither of which is
        on screen. Rounded UP to the spin box's own step, because a value it
        cannot be set to is not advice.

        None when even the maximum will not do it. That is a real case, not
        a defensive branch: the window is `(hi-lo) + max(hi-lo, mid*2%)`
        wide, so a book whose near-touch depth spreads past 2% of price
        outruns any Bins this spin box offers. Naming a number the spin box
        would silently clamp is worse than saying it cannot be reached.

        Tracks the CURRENT window, so it moves when the book does. It is the
        floor for what is on screen now, not a setting that stays right.

        Width comes from `bin_size * bins`, NOT from price_max - price_min.
        Those are equal after a rebuild sets all three together, but not in
        between: setting the Bins spin box calls _reset_grid, and a window
        read mid-reset advised "unreachable" for a window that needed 240.
        The gate judges bin_size, so the advice is derived from bin_size and
        the two cannot drift apart.
        """
        if self._bin_size <= 0:
            return None
        # The GRID's width, not the control's value: the two are no
        # longer guaranteed to be the same number, and this function's own
        # docstring says it must not drift from what the gate judges.
        #
        # NOT a bug that was observed. With the derived count in place the
        # only state that reaches this line is the fall-back one -- where
        # even the maximum cannot clear the gate, so _bins_for_window
        # returns the floor and the grid is exactly that wide. Reading the
        # control would give the same answer there. This reads the grid so
        # the function does not depend on that coincidence holding.
        width = self._bin_size * self._bid_grid.shape[1]
        need = self._bins_needed_for_gate(width)
        return need if need <= self._n_price_spin.maximum() else None

    def _wall_fate(self, grid, bi: int, lo: int, hi: int,
                   peak: float, now: float, half: float, side: str) -> str:
        """Why a wall shrank: ' pulled 86%' or ' eaten 73%', or '' if unknown.

        A level that loses size either traded away or was withdrawn, and a
        snapshot shows only the sum. Matching the loss against what printed AT
        that price separates them: on 2026-10-14 a 73,072-share bid at 116.00
        vanished in 588 ms with not one share printing there -- withdrawn,
        whole. Two hours earlier a level took 2,518 shares and held, which is
        the opposite event and looks identical in the depth alone.

        Returns '' rather than guessing in three cases:

          wide bins   the label already reads '116.00±0.25' when the band is
                      wide, and "traded at that price" means nothing across a
                      quarter of a dollar. The cut-off is _WALL_FATE_MAX_HALF;
                      see there for why it is not one cent.
          no feed     ticks are only loaded while Aggressor is on, so the
                      suffix rides on that checkbox -- and on a load having
                      FINISHED, since an empty list means "nothing traded
                      there" once it has and "not yet" before. Those are
                      opposite answers: a level that vanished with no prints
                      at its price is the purest withdrawal there is.
          no loss     an intact wall has nothing to explain.

        NEUTRAL volume is excluded: off-exchange prints consume no displayed
        size, so counting them would read withdrawal as consumption. Only the
        side that can hit this book counts -- sells into a bid, buys into an
        ask.

        An estimate, not an observation. Levels refilling and being hit again
        inside one column net out, and a print cannot be tied to the order it
        hit without per-order data; a 6.6/s snapshot cannot see a level that
        appears and fills between frames.
        """
        lost = peak - now
        if lost <= 0 or half > _WALL_FATE_MAX_HALF:
            return ""
        # The size column shows the peak alone once a wall is this close to
        # whole, i.e. it reports no loss. Explaining a loss the field beside
        # it has just denied -- against a peak that is then not on the label
        # at all -- is the two disagreeing in public.
        if now >= peak * _WALL_INTACT_FRAC:
            return ""
        if not self._absorb_cb.isChecked() or self._absorb_last_ts is None:
            return ""
        col = grid[lo:hi, bi]
        if not col.any():
            return ""
        t0 = self._col_ts[lo + int(np.argmax(col))]
        price = self._price_min + (bi + 0.5) * self._bin_size
        want = "SELL" if side == "B" else "BUY"
        traded = 0.0
        for tk in reversed(self._absorb_ticks):     # newest first, stop at t0
            if tk["ts"] < t0:
                break
            if tk.get("direction") != want:
                continue
            if abs(tk["price"] - price) <= half:
                traded += tk["volume"]
        pulled = max(lost - min(lost, traded), 0.0)
        frac = pulled / lost
        # The percentage is OF THE LOSS, not of the order, and written beside
        # "300 / 1,020" a bare "pulled 100%" reads as "all of it went" while
        # 300 is still visibly resting. Naming the lost amount puts the
        # denominator on screen; at the extremes the share is dropped
        # altogether, because there is nothing to apportion.
        # Both shares, always. Two numbers summing to 100 are self-evidently
        # a split, and the lost amount beside them says of what -- neither
        # fact has to be worked out. Dropping the pair at the extremes was
        # shorter and read as a missing field: one column in two formats
        # makes the reader ask why this row differs before reading it.
        return (f"  −{lost:,.0f}  "
                f"{frac:.0%} pulled / {1.0 - frac:.0%} eaten")

    def _wall_label_x(self) -> float:
        """X for the right-hand wall labels, just inside the view's right edge."""
        xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
        return xhi - (xhi - xlo) * 0.012

    def _pin_wall_labels(self) -> None:
        """Re-seat the wall labels after a zoom or pan.

        Their x is a view coordinate, so it goes stale the moment the range
        changes. Live mode re-renders every second and hides that, but a replay
        is static -- there the labels would drift off the edge and stay there.
        Only the x moves; this never re-runs the detection.
        """
        if not self._wall_items:
            return
        x = self._wall_label_x()
        for lbl in self._wall_items:
            lbl.setPos(x, lbl.pos().y())

    def _clear_overlay_items(self) -> None:
        for item in (self._iceberg_items + self._spoof_items
                     + self._simb_items + self._absorb_items
                     + self._wall_items):
            self._plot_widget.removeItem(item)
        self._iceberg_items.clear()
        self._spoof_items.clear()
        self._simb_items.clear()
        self._absorb_items.clear()
        self._wall_items.clear()

    def _update_legend(self) -> None:
        n = 5
        max_a = 180 / 255
        parts: list[str] = []

        # Price-axis resolution: each band's height in $ (bin_size), so it's
        # never a mystery how much price range one row of the heatmap covers.
        # A band spans [price_min + i*bin_size, price_min + (i+1)*bin_size) --
        # i.e. its *lower* edge is the exact bin boundary; read it as covering
        # bin_size upward from wherever its bottom edge sits. The crosshair's
        # own price readout is continuous (not snapped to band edges).
        if self._bin_size > 0:
            parts.append(
                f'<font color="{_FG}">${self._bin_size:.3f}/band</font>&nbsp;&nbsp;'
            )
            # Why the wall labels carry no 'pulled / eaten' here. Reported as
            # "QQQ never shows it", and the honest answer was unreachable
            # from the UI: the gate is a half-band against a constant, and
            # neither number is on screen. The band width IS on screen, right
            # here, so the explanation belongs beside it rather than in a
            # tooltip on some other control.
            #
            # Stated whatever the Aggressor checkbox says. That checkbox is
            # visible and its effect is guessable; this gate is neither, and
            # listing every gate that could be shut would cost more width
            # than it buys.
            if self._bin_size / 2 > _WALL_FATE_MAX_HALF:
                need = self._wall_fate_min_bins()
                cure = (f'needs Bins&nbsp;≥&nbsp;{need}' if need is not None
                        else 'too wide at any Bins')
                parts.append(
                    f'<font color="{_MUTED}">no pulled/eaten: band &gt; '
                    f'${_WALL_FATE_MAX_BAND:.2f} — {cure}</font>&nbsp;&nbsp;'
                )

        # Colormap section — use <font> tags (safest Qt HTML subset)
        if self._bid_ask_cb.isChecked():
            teal = (38, 166, 154)
            red  = (239, 83, 80)
            t_cells = "".join(
                f'<font color="{_blend(teal, max_a*(i+1)/n)}">■</font>'
                for i in range(n))
            r_cells = "".join(
                f'<font color="{_blend(red, max_a*(i+1)/n)}">■</font>'
                for i in range(n))
            parts.append(
                f'{t_cells}&nbsp;<font color="{_TEAL}">Bid</font>'
                f'&nbsp;&nbsp;'
                f'{r_cells}&nbsp;<font color="{_RED}">Ask</font>'
                f'&nbsp;&nbsp;<font color="{_FG}">Lo→Hi</font>'
            )
        else:
            # #333 instead of #111 so the "Empty" square is faintly visible
            hot = ["#333333", "#300080", "#6010c8", "#ffa726", "#ffff00"]
            cells = "".join(f'<font color="{c}">■</font>' for c in hot)
            parts.append(
                f'{cells}&nbsp;<font color="{_FG}">Empty→Low→Med→High→Peak</font>'
            )

        # Best bid / ask spread
        parts.append(
            f'&nbsp;&nbsp;<font color="{_TEAL}">-- Best Bid</font>'
            f'&nbsp;&nbsp;<font color="{_RED}">-- Best Ask</font>'
        )

        if self._ice_cb.isChecked():
            parts.append(f'&nbsp;&nbsp;<font color="#e040fb">-- Iceberg</font>')

        if self._spoof_cb.isChecked():
            parts.append(
                f'&nbsp;&nbsp;<font color="orange">▲ Bid spoof&nbsp;▼ Ask spoof</font>'
            )

        if self._simb_cb.isChecked():
            parts.append(
                f'&nbsp;&nbsp;<font color="#b2ff59">| Bullish imbalance</font>'
                f'&nbsp;&nbsp;<font color="#f8bbd0">| Bearish imbalance</font>'
            )

        if self._absorb_cb.isChecked():
            parts.append(
                f'&nbsp;&nbsp;<font color="#ffa000">●</font>'
                f'&nbsp;<font color="{_FG}">BUY aggressor</font>'
                f'&nbsp;&nbsp;<font color="#ab47bc">●</font>'
                f'&nbsp;<font color="{_FG}">SELL aggressor</font>'
            )

        self._legend_lbl.setText("".join(parts))

    # ── control callbacks ──────────────────────────────────────────────────────

    def _on_gamma_changed(self) -> None:
        self._render()   # pure visual change — no overlay recalculation needed

    def _on_price_path_changed(self) -> None:
        self._render()   # toggle visibility only

    def _on_controls_changed(self) -> None:
        self._update_legend()
        self._render()
        self._redraw_orderflow_markers()

    def _on_col_secs_changed(self) -> None:
        if self._hist_secs is not False:
            self._load_history(self._hist_secs)   # it is the replay bucket floor
            return
        if self._live and self._timer.isActive():
            self._timer.start(self._col_secs_spin.value() * 1000)

    def _on_hist_range_changed(self, idx: int) -> None:
        label, secs = HIST_RANGES[idx]
        if label == "Live":
            self._hist_secs = False
            self._hist_bucket = 0
            self._reset_grid()
            if self._live and self._code:
                self.set_live(True)
            return
        self._hist_secs = secs
        self._load_history(secs)

    def _load_history(self, secs) -> None:
        """Redraw the whole grid from the database rather than the live buffer.

        The live path keeps a rolling window in memory -- 240 columns, four
        minutes at 1s -- and everything older is gone. The collector has been
        storing every snapshot all along, so scrolling back is a query, not a
        bigger buffer: holding a day at 1s would be 138MB of grid plus ~600MB
        of raw levels, against ~6MB here.

        One column per time bucket, coarsened so the range fits MAX_HIST_COLS.
        Live updates stop while replaying: the columns are historical and a new
        one appended at the right edge would sit at the wrong time scale.

        This half only ASKS. _HistoryWorker runs the query and
        _on_history_ready paints what comes back. The query used to run
        right here, which is why picking 30m on a cold cache froze the
        window for a minute or more.

        The feed is stood down at request time rather than on delivery
        because it is already gone either way: every caller sets
        _hist_secs before calling, and that is what _on_push and _on_tick
        gate on. Stopping it here just makes it explicit.
        """
        if not self._code:
            return
        self._stop_push()
        self._timer.stop()

        # Before the early return below, so switching range while a query
        # is in flight says so: otherwise the label sits on the range the
        # user has already moved off until the first one lands.
        self._start_hist_tick(self._hist_combo.currentText())

        if self._hist_worker is not None:
            # One scan at a time WITHIN a replay. The longest preset covers
            # everything the collector has kept, and three of those over
            # the same file makes all three slower -- so record that the
            # request moved and re-issue when this one lands.
            #
            # It does NOT hold across a trip through Live. _retire_worker
            # disconnects but cannot stop sqlite, so "30m (cold) -> Live ->
            # 1h" leaves the first scan running and starts a second: the
            # slot is clear, the thread is not. Cancelling it properly means
            # sqlite3.Connection.interrupt() from the retire path, which
            # races the worker's own close ("bad things will likely happen",
            # per SQLite's own docs) and needs a lock to do safely. Not done
            # here; the window at least stays usable either way, which it
            # did not before.
            #
            # No parameter is kept with the flag: every caller passes
            # self._hist_secs (_on_hist_range_changed assigns it first, the
            # two spinboxes hand it straight back), so what was asked for is
            # always readable off the window.
            self._hist_reload_pending = True
            return

        self._hist_reload_pending = False
        self._hist_worker = _HistoryWorker(
            self._code, secs, self._col_secs_spin.value())
        self._hist_worker.done.connect(self._on_history_ready)
        self._hist_worker.start()

    def _on_history_ready(self, result: object) -> None:
        """Paint the replay the worker fetched. Runs on the GUI thread.

        Everything from here down used to sit inline in _load_history; the
        reasons are unchanged, only re-indented under a callback.

        THERE IS NO GENERATION COUNTER, and one was written here first. A
        result whose request has been superseded -- the user went back to
        Live, switched symbol, or closed the window mid-query -- is dropped
        by _retire_worker's disconnect alone. Measured 2026-12-01, staging
        the exact race (emit from the worker thread, disconnect on the GUI
        thread before the loop runs, then run it): the slot fired 200/200
        without the disconnect and 0/200 with it.

        The invariant that makes a counter pointless is NOT "everything
        that moves on also retires the worker" -- the three paths that
        re-issue a range (the combo, Col(s), the bin count) retire nothing.
        It is that every path does ONE of two things: retire the worker, or
        set _hist_reload_pending, which is checked below and discards the
        result just as thoroughly. A counter sits behind both. A mutation
        run proved it: the check was deleted and every test still passed.
        """
        snaps, bucket, err = result

        # Before the reload-pending branch, which re-enters _load_history and
        # restarts the clock: what the user is waiting on from here is the
        # NEW request, not the one that just landed.
        self._stop_hist_tick()

        worker, self._hist_worker = self._hist_worker, None
        if worker is not None:
            # Not a bare `= None`: dropping the last reference to a QThread
            # that has emitted but not yet exited aborts the process.
            _retire_worker(worker)

        if self._hist_reload_pending:
            # The range or the bucket floor moved while this was in flight.
            # Painting it would show a grid the user has already navigated
            # away from, and cost a full repaint to do it.
            self._load_history(self._hist_secs)
            return

        # No "did we leave replay mode" guard here, though one looks owed.
        # Both assignments of _hist_secs = False -- set_code and the combo's
        # Live branch -- call _reset_grid() straight after, which retires
        # this worker, so a result from before the switch never arrives.
        # A check would be unreachable, and it would also break a direct
        # _load_history() call that never set _hist_secs at all, which is
        # how test_liq_hm_snap_buffer.py drives the replay.

        if err:
            self._set_hist_status(err)
            return

        if not snaps:
            self._set_hist_status("no snapshots in that range")
            return

        # One band over the whole range, taken from the mid path rather than
        # the levels. The live band comes from a single snapshot's near-touch
        # depth, which over hours leaves most of the replay outside it --
        # price moves further than the book is deep.
        #
        # Percentiles, not min/max: the stored history carries a handful of
        # junk levels (a 0.0 and a 66568.05 among 3.1M), and a single one of
        # them taken as a bound stretches a $12 day into a $158 band and
        # crushes the whole chart into a sliver. 63 bad levels are enough to
        # ruin every replay if the scale is a min().
        mids = [m for m in (_calc_col_mid(sn) for sn in snaps)
                if m is not None and m > 0]
        if not mids:
            self._set_hist_status("no usable prices in that range")
            return
        lo_m, hi_m = (float(x) for x in np.percentile(mids, [0.5, 99.5]))
        pad = max((hi_m - lo_m) * 0.25, 0.02)
        lo, hi = lo_m - pad, hi_m + pad
        if hi <= lo:
            hi = lo + 0.01

        self._hist_bucket = bucket
        # From THIS window. A replay can span a very different price
        # range than whatever the live panel is showing.
        n_price = self._bins_for_window(hi - lo)
        self._price_min, self._price_max = lo, hi
        self._bin_size = (hi - lo) / n_price

        n = len(snaps)
        self._bid_grid = np.zeros((n, n_price), dtype=np.float64)
        self._ask_grid = np.zeros((n, n_price), dtype=np.float64)
        self._col_ts = []
        self._mid_prices = []
        # Emptied on purpose: the book buffer feeds iceberg/spoof/imbalance,
        # which look for a level refreshing between consecutive books.
        # Consecutive here are a bucket apart, so the signal is not there to
        # find, and keeping the levels would cost ~145 dicts a column.
        #
        # The deque is refilled with one EMPTY list per column in the loop
        # below, because this is the one place that appends to _col_ts
        # without going through _push_column. Leaving it empty here would
        # leave len(_snap_cols) == 0 against len(_col_ts) == n for the whole
        # replay -- which breaks nothing while the replay runs (_on_push is
        # gated off by _hist_secs and the column timer is stopped) and then
        # has the trim popping the wrong column later. _snap_rows stays 0,
        # which is what keeps has_book False.
        self._snap_cols = deque()
        self._snap_rows = 0
        self._snap_seq = 0
        self._simb_cache = None
        self._absorb_ticks = []
        self._clear_overlay_items()

        for i, snap in enumerate(snaps):
            self._col_ts.append(snap[0]["ts"])
            self._snap_cols.append([])
            self._mid_prices.append(self._paint_column(i, snap))

        self._render()
        self._plot_widget.setXRange(0, n, padding=0)
        self._plot_widget.setYRange(lo, hi, padding=0)
        self._update_legend()

        # Aggressor bubbles do come back. They are built from ticks, which the
        # bucketing never touched, and detect_aggressor_bubbles() assigns each
        # tick to a column by bisecting col_ts -- so uneven, bucket-wide
        # columns are fine. Iceberg/spoof/imbalance stay dark because they read
        # _raw_snaps, which a replay leaves empty on purpose: they look for a
        # level refreshing between consecutive books, and consecutive here are
        # a bucket apart. Nothing has to disable them; there is just no input.
        #
        # A full reload, not the incremental top-up the live path uses: the
        # high-water mark belongs to a different time range entirely.
        self._absorb_last_ts = None
        self._absorb_ticks = []
        self._load_absorb_ticks()

        note = ("aggressor on -- MinΔ is per column, so raise it for wide buckets"
                if self._absorb_cb.isChecked() else "aggressor off")
        self._set_hist_status(
            f"replay {n:,} cols @ {bucket}s  "
            f"{self._col_ts[0]:%m-%d %H:%M} - {self._col_ts[-1]:%m-%d %H:%M}"
            f"  (drag to scroll, {note})")

    def _set_hist_status(self, msg: str, log: bool = True) -> None:
        """Put one line in the legend bar, and by default on the console.

        log=False exists for the once-a-second progress tick: the console
        line is for reading after the fact, and one per second over a
        69-minute query buries everything the collector and the feed print
        beside it.
        """
        if log:
            print(f"[liqhm] {msg}", flush=True)
        if hasattr(self, "_legend_lbl") and self._legend_lbl is not None:
            self._legend_lbl.setText(msg)

    def _start_hist_tick(self, label: str) -> None:
        """Start counting up for a replay query that has just been issued."""
        self._hist_label   = label
        self._hist_started = time.monotonic()
        self._on_hist_tick(log=True)   # 0:00 now, not in a second's time
        self._hist_tick.start(1000)

    def _stop_hist_tick(self) -> None:
        """Stop counting and clear the banner.

        getattr-guarded for the same reason _set_hist_status is: _reset_grid
        runs from set_code, which a caller can reach before __init__ has
        finished building the chart.
        """
        if getattr(self, "_hist_tick", None) is not None:
            self._hist_tick.stop()
        self._hist_started = None
        if getattr(self, "_hist_overlay", None) is not None:
            self._hist_overlay.setVisible(False)

    def _on_hist_tick(self, log: bool = False) -> None:
        if self._hist_started is None:
            self._hist_tick.stop()
            return
        secs = int(time.monotonic() - self._hist_started)
        clock = f"{secs // 60}:{secs % 60:02d}"
        hint = ""
        if secs >= _HIST_SLOW_HINT_SECS:
            # Both halves are load-bearing. "cold cache" says the wait is
            # disk, not a hang; the second half says what switching range
            # does and does not buy, because _retire_worker disconnects the
            # result but cannot stop sqlite -- so abandoning a 1d does not
            # give the disk back to the 30m that replaces it.
            hint = ("  --  cold cache, reading GB off disk. Changing range "
                    "abandons the result, but cannot stop the scan.")
        self._set_hist_status(f"loading {self._hist_label} ... {clock}{hint}",
                              log=log)

        overlay = getattr(self, "_hist_overlay", None)
        if overlay is None:
            return
        # Re-centred every tick rather than once: the view can be panned or
        # zoomed while the query runs -- the whole point of moving it off
        # the GUI thread -- and a banner left at the old centre drifts off
        # screen exactly when it is being watched.
        (x0, x1), (y0, y1) = \
            self._plot_widget.getPlotItem().getViewBox().viewRange()
        overlay.setHtml(
            f'<div style="color:#ffffff;font-size:11pt;">'
            f'loading {self._hist_label} &nbsp;{clock}</div>')
        overlay.setPos((x0 + x1) / 2, (y0 + y1) / 2)
        overlay.setVisible(True)

    def _on_max_cols_changed(self) -> None:
        if self._hist_secs is not False:
            return   # the replay grid is sized by its range, not this
        self._reset_grid()
        if self._live and self._code:
            self.set_live(True)

    def _on_n_price_changed(self) -> None:
        if self._hist_secs is not False:
            self._load_history(self._hist_secs)   # bins resize the replay grid
            return
        self._reset_grid()
        if self._live and self._code:
            self.set_live(True)

    def _right_margin_cols(self) -> float:
        """Blank columns to leave to the right of the newest data.

        Without this, the rolling buffer's default/reset view spans exactly
        [0, max_cols] -- since the newest column is always painted at index
        max_cols-1 once the buffer is full, "now" sits flush against the
        right edge with nothing to visually mark it as "the current moment"
        rather than just where the chart happens to stop. 5% of the buffer
        width (min 5 columns) matches the main K-line chart's own "+3 bars"
        breathing-room convention.
        """
        return max(5, round(self._max_cols_spin.value() * 0.05))

    def _reset_view(self) -> None:
        """Restore X/Y ranges to the full data bounds (undo any zoom/pan).

        Also repaints the overlays. Reset is what you press when the display
        looks wrong, and rescaling alone left stale markers exactly where they
        were -- reported as "Reset does nothing" while aggressor bubbles sat
        frozen on an old column.
        """
        n = len(self._col_ts)
        if n == 0 or self._bin_size == 0.0:
            return
        self._plot_widget.setXRange(
            0, max(n, self._max_cols_spin.value()) + self._right_margin_cols(),
            padding=0)
        self._plot_widget.setYRange(self._price_min, self._price_max, padding=0)
        self._redraw_orderflow_markers()

    def _on_pin_toggled(self, checked: bool) -> None:
        flags = self.windowFlags()
        if checked:
            self.setWindowFlags(flags | Qt.WindowType.WindowStaysOnTopHint)
        else:
            self.setWindowFlags(flags & ~Qt.WindowType.WindowStaysOnTopHint)
        self.show()

    def mouseDoubleClickEvent(self, event) -> None:
        """Double-click anywhere on the window resets the zoom."""
        self._reset_view()
        super().mouseDoubleClickEvent(event)

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def closeEvent(self, event) -> None:
        self._timer.stop()
        # Otherwise a rebuild armed moments before the close starts a
        # database worker against a window that is tearing down.
        self._refill_timer.stop()
        self._render_timer.stop()
        self._marker_timer.stop()
        self._hist_tick.stop()
        self._stop_push()
        for w in (self._worker, self._bulk_worker, self._absorb_worker,
                  self._hist_worker):
            if w is not None:
                _retire_worker(w)
        super().closeEvent(event)


# ── standalone test ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from core.sdk_log import quiet_sdk_file_log
    from core.sdk_patches import patch_close_reason
    # see core/sdk_log.py: a stale shared SDK log file wedges
    # the push thread and tears holes in the live chart
    quiet_sdk_file_log()
    patch_close_reason()
    import sys
    from PyQt6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    w = LiqHmWindow()
    w.set_code("US.SOXL")
    w.set_live(True)
    w.show()
    sys.exit(app.exec())
