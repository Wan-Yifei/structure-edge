"""One guard, shared by every window that pushes ticks to a pyqtgraph axis.

pyqtgraph's AxisItem.setTicks is unconditional (AxisItem.py:1066): it
assigns _tickLevels, drops the cached picture and calls update(). Pushing a
list identical to the one already on the axis therefore still costs a full
axis repaint on the next frame.

Lives in its own module because the two callers sit on different layers --
trade_viewer_qt imports liq_hm_window, never the reverse -- so neither can
own it without the other importing upward. A second copy was the
alternative, and a three-line guard duplicated across two files is one that
drifts the first time either side learns something.
"""
from __future__ import annotations


def set_ticks_if_changed(axis, levels: list) -> None:
    """setTicks, but only when the axis does not already hold `levels`.

    Compared against the axis's own `_tickLevels`, NOT a shadow copy kept
    on the window. A shadow copy goes stale the moment anything else sets
    ticks, or whenever a plot is toggled on after having missed a push, and
    the failure mode of a stale copy is an axis quietly falling back to
    pyqtgraph's automatic ticks -- which on an index-based x axis means
    labelling raw bar or column numbers. Reading the real attribute cannot
    desync.

    `_tickLevels` is private to pyqtgraph, so the getattr default is the
    fallback: should it ever be renamed, this pushes every time, which is
    exactly what the code did before the guard existed. It degrades to the
    old behaviour, never to a wrong skip.
    """
    if getattr(axis, "_tickLevels", None) == levels:
        return
    axis.setTicks(levels)
