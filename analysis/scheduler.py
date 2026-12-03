"""
Market Session Scheduler — Tkinter GUI

Manages which US trading sessions the tick collector should run in.
Config is persisted to config/schedule.json.

Run:  uv run analysis/scheduler.py
      uv run main.py scheduler
"""

import json
import logging
import pathlib
import sqlite3
import subprocess
import sys
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime, time, timedelta, timezone
import threading
import time as time_mod
from typing import Sequence

import signal
import os

import pystray
from PIL import Image, ImageDraw

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from core import single_instance            # noqa: E402
from core.market_calendar import (        # noqa: E402
    is_trading_day, market_close_et)
# The collector's own post-close pad, so this window can be derived from it
# rather than restated. Safe to import: option_tick_collector defers every
# moomoo import into its functions.
from analysis.option_tick_collector import (                    # noqa: E402
    POST_CLOSE_PAD_MIN as _COLLECTOR_POST_CLOSE_PAD_MIN,
    _CONTRACTS_PER_CODE as _OPT_CONTRACTS_PER_CODE,
    _CHAIN_QUOTA as _OPT_CHAIN_QUOTA,
    _MAX_CHAINS as _OPT_MAX_CHAINS,
    lock_name as _opt_lock_name)
from core.sdk_log import quiet_sdk_file_log
from core.sdk_patches import patch_close_reason


# ── Keeping collectors from outliving us ──────────────────────────────────
#
# A scheduler that is killed -- or that hangs and gets killed -- used to
# leave its collectors running. They keep the single-instance lock, so the
# next scheduler cannot start its own, and nobody is reading their output
# any more. That is where tonight's restart loop began.
#
# A job object with KILL_ON_JOB_CLOSE dies with the process that made it,
# and takes everything assigned to it along. Measured on a real three-level
# tree (scheduler -> uv trampoline -> collector): killing the top with
# taskkill /F left nothing behind.
#
# How long a collector must survive for the start to count as successful.
# Under this it never got past startup -- relaunching immediately only
# repeats whatever killed it, which is the shape the refusal loop had.
# A module logger, for the few places that cannot reach self._log --
# _option_codes is a staticmethod and is called from the config read
# path before any instance exists.
log = logging.getLogger(__name__)

_COLLECTOR_MIN_LIFE_S = 30

#: Sentinel for "no fallback given", so that `fallback=None` can mean
#: "return None rather than a default" -- which is what lets the save path
#: refuse an unusable entry instead of persisting the default over it.
_UNSET = object()

#: What an option underlying looks like: MARKET.SYMBOL. Loose on the symbol
#: (letters, digits and dots all occur) and strict on the shape, which is
#: enough to reject the things people actually type -- a bare symbol, a
#: sentence, a pasted quote.
# US.SOXL, and US.BRK.B for a class share. NOT `[A-Z0-9.]+` for the
# symbol: that accepted "US.." and "US....." -- a shape check that passes
# a symbol with no characters in it, which then becomes a lock file named
# option_tick_collector_US__ and a code OpenD cannot resolve.
_CODE_RE = __import__("re").compile(
    r"^[A-Z]{2}\.[A-Z0-9]+(\.[A-Z0-9]+)*$")

# How long _kill_opt waits for ALL option collectors together. It was
# 10 seconds per child plus a 5-second terminate, serially, so N
# symbols froze the Tk thread for up to N x 20 -- while the children
# were shutting down in parallel anyway.
_OPT_STOP_GRACE_S = 15

# Minutes an option collector may go without storing a NEW print, inside
# regular hours, before it is taken for a zombie and restarted.
#
# The failure: the process is alive, so poll() says nothing, and it writes
# nothing. 2026-12-02 the SPY collector lost its connection at 13:05:53,
# failed to reconnect at 13:06:19 and then sat there until the window closed
# at 16:25 -- three hours and nineteen minutes of tape, with zero scheduler
# lines about it. That is the ONE instance on record. (2026-12-01 15:03-15:11
# looks similar in the option lines alone, but all four collectors lost
# OpenD together that afternoon and the whole machine went down without a
# clean shutdown minutes later -- System log, Kernel-Power 41 -- so that
# was the machine, not this failure.) The
# stock collectors have had a no-writes restart for a long time; this path
# had none.
#
# See _opt_stale_minutes for why the ruler is "did the newest print move"
# and not "how old is the newest print".
#
# WHY 5 -- A JUDGMENT, NOT A DERIVED NUMBER. Two measurements bound it from
# below, and they measure different things:
#   * The FEED does not go quiet: on exchange time over 09:30-16:00 the
#     longest gap between prints was 2.5 s / 4.8 s / 2.4 s for QQQ and
#     2.2 s / 5.5 s for SPY on 2026-11-30, 12-01 and 12-02.
#   * That says nothing about how long STORING can pause, which is what
#     this check actually times. The only evidence there is coarse: the
#     collectors' own telemetry counted new rows at every sample through
#     regular hours on 11-30 and 12-02 (the QQQ collector's line: 150
#     samples each, at most 201 s apart; the count it prints is for the
#     whole store, not per underlying). So: no storing
#     pause longer than about 3.5 minutes has been seen on those two
#     days, and nothing finer is known.
# Five is above both. Nothing measured says it could not be lower; a miss
# at five costs about five minutes of tape against the three hours lost on
# 12-02, and a false restart costs _OPT_STOP_GRACE_S of the Tk thread and a
# re-pick of the contracts. The collector has NO remedy of its own for this
# failure: check_not_blind only fires while its tick count is still zero.
# THE FEED MEASUREMENT IS TWO INDEX ETFS. A thin underlying could
# legitimately go five minutes without a print and would be restarted for
# it, once per threshold; measure before adding one.
_OPT_ZOMBIE_MIN = 5

# Scheduler ticks between two looks at the option tape -- the same cadence
# the tick and order book checks use.
_OPT_ZOMBIE_EVERY = 15

# Restarts without a single new print in between before the check gives up
# on a symbol for the day and says so. Whatever keeps the newest print from
# moving -- the feed down for everyone, or something this ruler cannot see
# -- is then not something a fourth restart fixes, and each restart re-picks
# the contracts.
_OPT_ZOMBIE_MAX_RESTARTS = 3

# Ceiling on the CPU side of the tape query, which runs on the Tk thread.
# Past it the answer is "unknown", and unknown is the one input that can
# never cause a restart. It is enforced from a progress handler, so it can
# stop a query that is stepping through too much; it CANNOT interrupt one
# blocked inside a single disk read. Measured warm on the live file,
# 100-150 subscribed contracts: 0.2-1.5 ms for the query, 4-14 ms for the
# whole call after hours, 3,300-4,900 VM steps. Cold is
# unmeasured; the pages it needs are the ones the collector is appending to.
_OPT_ZOMBIE_QUERY_S = 0.25

# VM steps between two looks at that ceiling. It has to be far below the
# query's whole length: at 5000 the handler was never called once and the
# ceiling did nothing (found in review, 2026-12-02).
_OPT_ZOMBIE_QUERY_STEPS = 100

# Prints are only EXPECTED from the cash open. The collector is up from
# 07:30, but the pre-market leg is sparse and stops at 09:25, so silence
# there says nothing about the process.
_OPT_RTH_OPEN = time(9, 30)

# The newest print among the contracts THIS SESSION subscribed to for one
# underlying: one (code, ts) index seek per subscribed contract, so the cost
# is set by the subscription count and not by how much tape the other
# underlyings have written. The count is how "subscribed, nothing stored
# yet" is told apart from "no subscription found under this session key".
_OPT_NEWEST_SQL = (
    "SELECT COUNT(*), "
    "MAX((SELECT MAX(ts) FROM option_ticks t WHERE t.code = s.code)) "
    "FROM option_subscriptions s JOIN option_contracts c ON c.code = s.code "
    "WHERE s.session = ? AND c.underlying = ?")

# Pure ctypes: pywin32 is not a dependency here and should not become one
# for twenty lines.
_JOB = None


def _kill_with_me(pid: int) -> None:
    """Assign `pid` to a job that closes when this process exits."""
    if os.name != "nt":
        return
    global _JOB
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        if _JOB is None:
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            _JOB = k32.CreateJobObjectW(None, None)
            if not _JOB:
                _JOB = None
                return

            class _LIMITS(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                            ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD),
                            ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t),
                            ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                            ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class _EXT(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", _LIMITS),
                            ("IoInfo", ctypes.c_byte * 48),
                            ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t),
                            ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = _EXT()
            info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject(
                _JOB, 9, ctypes.byref(info), ctypes.sizeof(info))

        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x0200 | 0x1000, False, pid)  # SET_QUOTA | SET_INFO
        if not h:
            return
        try:
            k32.AssignProcessToJobObject(_JOB, h)
        finally:
            k32.CloseHandle(h)
    except Exception:
        # Never let process bookkeeping stop a collector from starting: the
        # worst case without it is the orphan this exists to prevent, and
        # the next scheduler reports that clearly now.
        pass

# ── Paths ─────────────────────────────────────────────────────────────────────
CONFIG_PATH = pathlib.Path(__file__).parent.parent / "config" / "schedule.json"
LOG_PATH    = pathlib.Path(__file__).parent.parent / "logs" / "analysis" / "scheduler.log"

#: Which table carries the collector's rows, per database file. The
#: watchdog needs this because it asks "did this collector write?" with a
#: per-code seek rather than a global maximum -- see _db_stale_minutes.
#: The file names are the watchdog's own convention; the collectors take
#: a --db argument and nothing checks the two agree. If a path ever moves,
#: the watchdog goes silently blind, which is the failure shape of this
#: whole area. Not fixed here, recorded so the next reader sees it.
_WATCHDOG_TABLE = {
    "ticks.db":      "ticks",
    "order_book.db": "ob_snapshots",
}

# ── Colours (match orderflow palette) ────────────────────────────────────────
BG_DARK  = "#1a1a2e"
BG_BAR   = "#2a2a3e"
BG_EDIT  = "#333355"
BG_LOG   = "#0d0d1a"
FG       = "white"
GREEN    = "#26a69a"
RED      = "#ef5350"
YELLOW   = "#ffd700"
GREY     = "#888888"
DIM      = "#555577"

SESSION_ORDER = ["overnight", "premarket", "regular", "afterhours"]


# ── ET timezone helpers (no external deps) ────────────────────────────────────

def _is_edt(dt_utc: datetime) -> bool:
    """Return True if *dt_utc* falls in EDT (2nd Sun Mar → 1st Sun Nov)."""
    year = dt_utc.year

    def nth_sunday(month: int, n: int) -> datetime:
        d = datetime(year, month, 1, tzinfo=timezone.utc)
        d += timedelta(days=(6 - d.weekday()) % 7)   # first Sunday
        d += timedelta(weeks=n - 1)
        return d

    edt_start = nth_sunday(3, 2).replace(hour=7)    # 2 AM ET = 7 AM UTC
    edt_end   = nth_sunday(11, 1).replace(hour=6)   # 2 AM ET = 6 AM UTC (already back 1h)
    return edt_start <= dt_utc < edt_end


def utc_now() -> datetime:
    """Return the current UTC datetime with timezone info."""
    return datetime.now(tz=timezone.utc)


def et_now() -> datetime:
    """Return the current Eastern Time (EDT or EST depending on DST)."""
    utc = utc_now()
    offset = timedelta(hours=-4 if _is_edt(utc) else -5)
    return utc + offset


def beijing_now() -> datetime:
    """Return the current Beijing Time (UTC+8, no DST)."""
    utc = utc_now()
    return utc + timedelta(hours=8)


# ── Session state logic ───────────────────────────────────────────────────────

def _to_time(s: str) -> time:
    """Parse an 'HH:MM' string into a datetime.time object."""
    h, m = s.split(":")
    return time(int(h), int(m))


def session_status(cfg: dict, name: str, et: datetime) -> str:
    """
    Return one of: 'ACTIVE', 'STARTING_SOON', 'INACTIVE', 'DISABLED'.
    Handles overnight sessions that wrap midnight.
    """
    sess = cfg["sessions"][name]
    if not sess["enabled"]:
        return "DISABLED"

    prestart = cfg.get("prestart_minutes", 5)
    start_t  = _to_time(sess["start"])
    end_t    = _to_time(sess["end"])
    now_t    = et.time().replace(second=0, microsecond=0)

    # build datetime pairs relative to today for comparison
    today = et.date()
    dt_start = datetime.combine(today, start_t)
    dt_end   = datetime.combine(today, end_t)
    if end_t <= start_t:                         # overnight: end is next day
        if now_t >= start_t:
            dt_end = datetime.combine(today + timedelta(days=1), end_t)
        else:
            dt_start = datetime.combine(today - timedelta(days=1), start_t)

    dt_now    = datetime.combine(today, now_t)
    dt_trigger = dt_start - timedelta(minutes=prestart)

    if dt_start <= dt_now < dt_end:
        return "ACTIVE"
    if dt_trigger <= dt_now < dt_start:
        return "STARTING SOON"
    return "INACTIVE"


def next_event(cfg: dict, et: datetime) -> str:
    """Return a human-readable string for the next upcoming session trigger."""
    prestart  = cfg.get("prestart_minutes", 5)
    today     = et.date()
    upcoming  = []

    for name in SESSION_ORDER:
        sess = cfg["sessions"][name]
        if not sess["enabled"]:
            continue
        start_t   = _to_time(sess["start"])
        trigger_t = (datetime.combine(today, start_t) - timedelta(minutes=prestart)).time()
        dt_trigger = datetime.combine(today, trigger_t)
        if datetime.combine(today, et.time()) < dt_trigger:
            upcoming.append((dt_trigger, sess["label"]))

    if not upcoming:
        return "No more sessions today"
    upcoming.sort()
    dt, label = upcoming[0]
    delta = dt - datetime.combine(today, et.time())
    h, rem = divmod(int(delta.total_seconds()), 3600)
    m = rem // 60
    return f"{label}  (in {h}h {m:02d}m)"


# ── Stock Picker Dialog ───────────────────────────────────────────────────────

class StockPickerDialog(tk.Toplevel):
    """Popup for managing collection targets.

    Left panel: browse moomoo watchlist groups and tick stocks to add.
    Right panel: current target table (Code + Category) with add/delete controls.
    Adding a stock manually auto-saves immediately; watchlist changes require Save.
    """

    def __init__(self, parent, host: str = "127.0.0.1", port: int = 11111):
        super().__init__(parent)
        self._app        = parent
        self._host       = host
        self._port       = port
        self._selected: set[str]                    = set(parent.cfg.get("targets", []))
        self._categories: dict[str, str]            = dict(parent.cfg.get("target_categories", {}))
        self._groups: list[str]                     = []
        self._group_cache: dict[str, list[tuple[str, str]]] = {}
        self._check_vars: dict[str, tk.BooleanVar]  = {}
        self._current_group: str                    = ""

        self.title("Collection Targets")
        self.configure(bg=BG_DARK)
        self.geometry("860x560")
        self.resizable(True, True)
        self.transient(parent)
        self.grab_set()

        self._apply_tree_style()
        self._build_ui()
        self._load_groups()

    # ── Treeview dark-theme style ─────────────────────────────────────────────

    def _apply_tree_style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Targets.Treeview",
            background=BG_EDIT, foreground=FG, fieldbackground=BG_EDIT,
            rowheight=22, font=("Courier", 9), borderwidth=0)
        style.configure("Targets.Treeview.Heading",
            background=BG_BAR, foreground=GREY,
            font=("Helvetica", 9, "bold"), relief="flat")
        style.map("Targets.Treeview",
            background=[("selected", GREEN)],
            foreground=[("selected", FG)])

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # Status bar
        self._status_var = tk.StringVar(value="Connecting to OpenD…")
        tk.Label(self, textvariable=self._status_var, bg=BG_BAR, fg=YELLOW,
                 font=("Courier", 9), anchor="w", padx=8).pack(fill=tk.X)

        content = tk.Frame(self, bg=BG_DARK)
        content.pack(fill=tk.BOTH, expand=True, padx=8, pady=(6, 0))

        # ── Left: watchlist group browser ─────────────────────────────────────
        left = tk.Frame(content, bg=BG_DARK, width=180)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        left.pack_propagate(False)

        tk.Label(left, text="Watchlist Groups", bg=BG_DARK, fg=GREY,
                 font=("Helvetica", 9, "bold")).pack(anchor="w")
        self._group_lb = tk.Listbox(
            left, bg=BG_EDIT, fg=FG, selectbackground=GREEN, selectforeground=FG,
            font=("Courier", 9), activestyle="none", exportselection=False,
        )
        grp_sb = ttk.Scrollbar(left, orient="vertical", command=self._group_lb.yview)
        self._group_lb.configure(yscrollcommand=grp_sb.set)
        grp_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._group_lb.pack(fill=tk.BOTH, expand=True)
        self._group_lb.bind("<<ListboxSelect>>", self._on_group_select)

        tk.Label(left, text="↑ click group → check stocks →",
                 bg=BG_DARK, fg=DIM, font=("Helvetica", 8), wraplength=160
                 ).pack(anchor="w", pady=(4, 0))

        # ── Middle: stock checkboxes ──────────────────────────────────────────
        mid = tk.Frame(content, bg=BG_DARK, width=240)
        mid.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        mid.pack_propagate(False)

        tk.Label(mid, text="Stocks in group  (✓ = add)", bg=BG_DARK, fg=GREY,
                 font=("Helvetica", 9, "bold")).pack(anchor="w")

        box = tk.Frame(mid, bg=BG_EDIT, relief=tk.SUNKEN, bd=1)
        box.pack(fill=tk.BOTH, expand=True)

        self._canvas = tk.Canvas(box, bg=BG_EDIT, highlightthickness=0)
        s_sb = ttk.Scrollbar(box, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=s_sb.set)
        s_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._stock_inner = tk.Frame(self._canvas, bg=BG_EDIT)
        self._cwin = self._canvas.create_window((0, 0), window=self._stock_inner, anchor="nw")
        self._stock_inner.bind("<Configure>", lambda e: self._canvas.configure(
            scrollregion=self._canvas.bbox("all")))
        self._canvas.bind("<Configure>", lambda e: self._canvas.itemconfig(
            self._cwin, width=e.width))

        # ── Right: targets table ──────────────────────────────────────────────
        right = tk.Frame(content, bg=BG_DARK)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        hdr_row = tk.Frame(right, bg=BG_DARK)
        hdr_row.pack(fill=tk.X)
        tk.Label(hdr_row, text="Collection Targets", bg=BG_DARK, fg=GREY,
                 font=("Helvetica", 9, "bold")).pack(side=tk.LEFT, anchor="w")
        self._count_var = tk.StringVar(value="")
        tk.Label(hdr_row, textvariable=self._count_var, bg=BG_DARK, fg=DIM,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=6)

        tree_frame = tk.Frame(right, bg=BG_EDIT, relief=tk.SUNKEN, bd=1)
        tree_frame.pack(fill=tk.BOTH, expand=True)

        self._tree = ttk.Treeview(
            tree_frame,
            columns=("code", "category"),
            show="headings",
            style="Targets.Treeview",
            selectmode="browse",
        )
        self._tree.heading("code",     text="Code",     anchor="w")
        self._tree.heading("category", text="Category", anchor="w")
        self._tree.column("code",     width=110, minwidth=80,  stretch=False)
        self._tree.column("category", width=160, minwidth=100, stretch=True)
        tree_sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self._tree.yview)
        self._tree.configure(yscrollcommand=tree_sb.set)
        tree_sb.pack(side=tk.RIGHT, fill=tk.Y)
        self._tree.pack(fill=tk.BOTH, expand=True)

        # Delete selected row
        del_row = tk.Frame(right, bg=BG_DARK, pady=2)
        del_row.pack(fill=tk.X)
        tk.Button(del_row, text="Remove selected", bg=RED, fg=FG,
                  relief=tk.FLAT, command=self._remove_target
                  ).pack(side=tk.RIGHT)

        # ── Bottom bar: manual add + save/close ───────────────────────────────
        sep = tk.Frame(self, bg=DIM, height=1)
        sep.pack(fill=tk.X, padx=8, pady=(4, 0))

        bot = tk.Frame(self, bg=BG_DARK, pady=6)
        bot.pack(fill=tk.X, padx=8)

        tk.Label(bot, text="Add manually:", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT)

        self._add_var = tk.StringVar()
        add_entry = tk.Entry(bot, textvariable=self._add_var, width=12,
                             bg=BG_EDIT, fg=FG, insertbackground=FG,
                             font=("Courier", 9))
        add_entry.pack(side=tk.LEFT, padx=(4, 2))
        add_entry.bind("<Return>", lambda e: self._add_custom())

        tk.Label(bot, text="Category:", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(6, 2))
        self._cat_var = tk.StringVar()
        cat_entry = tk.Entry(bot, textvariable=self._cat_var, width=14,
                             bg=BG_EDIT, fg=FG, insertbackground=FG,
                             font=("Courier", 9))
        cat_entry.pack(side=tk.LEFT, padx=(0, 4))
        cat_entry.bind("<Return>", lambda e: self._add_custom())

        tk.Button(bot, text="+ Add", bg=BG_BAR, fg=FG, width=7,
                  relief=tk.FLAT, command=self._add_custom).pack(side=tk.LEFT, padx=(0, 20))

        tk.Button(bot, text="Save & Close", bg=GREEN, fg=FG, width=12,
                  relief=tk.FLAT, command=self._save).pack(side=tk.RIGHT, padx=(4, 0))
        tk.Button(bot, text="Close", bg=BG_BAR, fg=FG, width=8,
                  relief=tk.FLAT, command=self.destroy).pack(side=tk.RIGHT)

        self._refresh_target_tree()

    # ── API loading (background threads) ─────────────────────────────────────

    def _load_groups(self):
        threading.Thread(target=self._do_load_groups, daemon=True).start()

    def _do_load_groups(self):
        try:
            from moomoo import OpenQuoteContext, RET_OK
            ctx = OpenQuoteContext(host=self._host, port=self._port)
            ret, data = ctx.get_user_security_group()
            ctx.close()
            if ret == RET_OK:
                groups = data["group_name"].tolist()
                self.after(0, self._populate_groups, groups)
            else:
                self.after(0, self._status_var.set, f"Error: {data}")
        except Exception as exc:
            self.after(0, self._status_var.set, f"OpenD offline — manual entry still works ({exc})")

    def _populate_groups(self, groups: list[str]):
        self._groups = groups
        self._group_lb.delete(0, tk.END)
        for g in groups:
            self._group_lb.insert(tk.END, g)
        self._status_var.set(f"Loaded {len(groups)} groups — click a group to browse stocks")

    def _on_group_select(self, _event=None):
        sel = self._group_lb.curselection()
        if not sel:
            return
        group = self._groups[sel[0]]
        self._current_group = group
        if group in self._group_cache:
            self._show_stocks(self._group_cache[group])
        else:
            self._status_var.set(f"Loading {group}…")
            threading.Thread(target=self._do_load_stocks, args=(group,), daemon=True).start()

    def _do_load_stocks(self, group: str):
        try:
            from moomoo import OpenQuoteContext, RET_OK
            ctx = OpenQuoteContext(host=self._host, port=self._port)
            ret, data = ctx.get_user_security(group)
            ctx.close()
            if ret == RET_OK:
                names = data["stock_name"].tolist() if "stock_name" in data.columns else [""] * len(data)
                stocks = list(zip(data["code"].tolist(), names))
                self._group_cache[group] = stocks
                self.after(0, self._show_stocks, stocks)
                self.after(0, self._status_var.set, f"{group}: {len(stocks)} stocks  (check to add; group used as category)")
            else:
                self.after(0, self._status_var.set, f"Error loading {group}: {data}")
        except Exception as exc:
            self.after(0, self._status_var.set, f"Error: {exc}")

    # ── Stock checkboxes ──────────────────────────────────────────────────────

    def _show_stocks(self, stocks: list[tuple[str, str]]):
        for w in self._stock_inner.winfo_children():
            w.destroy()
        self._check_vars.clear()

        for code, name in stocks:
            var = tk.BooleanVar(value=(code in self._selected))
            self._check_vars[code] = var
            label = f"{code}   {name[:22]}" if name else code
            tk.Checkbutton(
                self._stock_inner, text=label, variable=var,
                bg=BG_EDIT, fg=FG, selectcolor=BG_DARK,
                activebackground=BG_EDIT, activeforeground=FG,
                font=("Courier", 9), anchor="w",
                command=lambda c=code, v=var: self._toggle(c, v),
            ).pack(fill=tk.X, padx=6, pady=1)

    def _toggle(self, code: str, var: tk.BooleanVar):
        if var.get():
            self._selected.add(code)
            # Use watchlist group name as category when adding via group browser
            if self._current_group and code not in self._categories:
                self._categories[code] = self._current_group
        else:
            self._selected.discard(code)
        self._refresh_target_tree()

    # ── Target tree helpers ───────────────────────────────────────────────────

    def _refresh_target_tree(self):
        self._tree.delete(*self._tree.get_children())
        for code in sorted(self._selected):
            cat = self._categories.get(code, "")
            self._tree.insert("", tk.END, iid=code, values=(code, cat))
        n = len(self._selected)
        self._count_var.set(f"({n} stock{'s' if n != 1 else ''})")

    def _remove_target(self):
        sel = self._tree.selection()
        if not sel:
            return
        code = sel[0]  # iid == code
        self._selected.discard(code)
        self._categories.pop(code, None)
        if code in self._check_vars:
            self._check_vars[code].set(False)
        self._refresh_target_tree()
        # Persist the removal immediately
        self._persist()
        self._status_var.set(f"Removed {code} from targets (existing DB data unchanged)")

    def _add_custom(self):
        raw  = self._add_var.get().strip().upper()
        cat  = self._cat_var.get().strip()
        if not raw:
            return
        code = raw if "." in raw else f"US.{raw}"
        is_new = code not in self._selected
        self._selected.add(code)
        if cat:
            self._categories[code] = cat
        elif code not in self._categories and self._current_group:
            self._categories[code] = self._current_group
        self._add_var.set("")
        self._refresh_target_tree()
        # Auto-persist: new codes are saved to config immediately
        self._persist()
        action = "Added to config" if is_new else "Already in targets"
        self._status_var.set(f"{action}: {code}  (category: {self._categories.get(code, '—')})")

    def _persist(self):
        """Write current targets and categories to config without closing the dialog."""
        self._app.cfg["targets"]            = sorted(self._selected)
        self._app.cfg["target_categories"]  = dict(self._categories)
        self._app.stocks_var.set(", ".join(sorted(self._selected)))
        self._app._save_config()

    def _save(self):
        self._persist()
        self.destroy()


# ── Main GUI ──────────────────────────────────────────────────────────────────

class SchedulerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Market Session Scheduler")
        self.configure(bg=BG_DARK)
        self.geometry("740x800")
        self.resizable(False, False)

        self.cfg = self._load_config()
        self._collector_running = False
        self._tick_job = None
        self._row_widgets: dict[str, dict] = {}
        self._proc:    subprocess.Popen | None = None
        self._ob_proc: subprocess.Popen | None = None
        self._tray:    pystray.Icon | None = None
        # When each collector was last started, for _died_young.
        self._launched_at: dict[str, float] = {}
        self._last_backup_minute: tuple | None = None
        self._last_classify_minute: tuple | None = None
        self._classify_proc: subprocess.Popen | None = None
        self._last_ladder_minute: tuple | None = None
        self._ladder_proc: subprocess.Popen | None = None
        self._last_holdout_minute: tuple | None = None
        self._holdout_proc: subprocess.Popen | None = None
        self._last_drill_minute: tuple | None = None
        self._drill_proc: subprocess.Popen | None = None
        # One per underlying. Was a single slot, which silently meant the
        # second symbol's process was never tracked, never tailed and never
        # stopped.
        self._opt_procs: dict[str, subprocess.Popen] = {}
        # Per underlying: (process, newest print seen, monotonic time it
        # last moved). See _opt_stale_minutes.
        self._opt_progress: dict[str, tuple] = {}
        self._opt_zombie_ticks: dict[str, int] = {}
        self._opt_zombie_strikes: dict[str, list] = {}
        self._opt_blind: dict[str, list] = {}
        self._last_opt_reconcile_minute: tuple | None = None
        # Which symbols have already been reconciled today, and for which
        # day. Per SYMBOL, because the minute claim below is what made a
        # failed Popen permanent: the cron matches one minute a day, so a
        # symbol that failed to launch inside it was never retried.
        self._opt_reconciled_on: tuple[object, set] = (None, set())
        self._opt_reconcile_proc: subprocess.Popen | None = None
        # Declared here rather than guarded with hasattr() at each use.
        # hasattr on a Tk subclass goes through Misc.__getattr__, which
        # delegates to the Tcl interpreter -- in a real window it quietly
        # returns False, but it makes this logic impossible to exercise
        # without a display, and the attempt to do so recursed until the
        # stack ran out. A plain None is checkable anywhere.
        self.opt_status_lbl = None
        self.opt_enabled_var = None

        self._build_clock()
        self._build_sessions()
        self._build_collectors()
        self._build_option_panel()
        self._build_stocks()
        self._build_backup()
        self._build_controls()
        self._build_log()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._setup_tray()
        self._tick()    # start clock + status loop

        # Auto-start if configured and a session is currently active/starting
        if self.cfg.get("autostart", False):
            et = et_now()
            if any(session_status(self.cfg, s, et) in ("ACTIVE", "STARTING SOON")
                   for s in SESSION_ORDER):
                self.after(200, self._start_scheduler)

    # ── Config I/O ───────────────────────────────────────────────────────────

    # Sides for off-exchange prints, written into db/tick_mid.db. Runs after
    # the after-hours session closes: order_book.db only retains a few days, so
    # a trading day has to be classified while its book is still there, and
    # nothing is gained by doing it mid-session when the day is incomplete.
    _DEFAULT_CLASSIFY = {
        "enabled": True,
        "cron":    "30 20 * * 1-5",
        "days":    3,
    }

    # Per-second order book LADDER into db/cache/book_ladder (parquet).
    # db/order_book.db is pruned by ROW COUNT -- about 1.4 days at the current
    # rate -- so a level's history is gone almost as soon as it arrives, and
    # feeds/depth_bars.py keeps only aggregates, which cannot say whether a
    # level that vanished was bought or withdrawn.
    #
    # Every six hours rather than once a night: a single daily run leaves no
    # margin against the 1.4-day window, and one missed run would lose a day
    # for good. Re-runs are cheap because append_day skips seconds already
    # archived, and idempotent because it only ever adds.
    _DEFAULT_LADDER = {
        "enabled": True,
        "cron":    "5 */6 * * *",
        "days":    2,
    }

    # Bottom-study holdout: one row per selected event, appended after the
    # close. 20:45 rather than with the ladder, because it needs the session's
    # klines complete and delta_bars rebuilt from a finished tick day -- and
    # because an append-only holdout gains nothing from running four times.
    _DEFAULT_HOLDOUT = {
        "enabled": True,
        "cron":    "45 20 * * 1-5",
        "days":    3,
    }

    # Drill questions: append the finished session to both question sets.
    # 21:00 so it lands after the holdout has rebuilt delta_bars for the day;
    # the two sets differ only in whether the decision sits on the marked low
    # or one bar past it, and they are kept apart on purpose.
    _DEFAULT_DRILL = {
        "enabled": True,
        "cron":    "0 21 * * 1-5",
        "keep":    600,
    }

    # The option tape collector runs on its OWN window, not on the four
    # stock sessions. Those four are chained 20:00 -> 04:00 -> 09:30 ->
    # 16:00 -> 20:00 with no weekday test, so a minute-by-minute scan finds
    # no moment when none of them is active -- which means the "session
    # ended and nothing else is running" condition that stops a collector
    # never fires. A collector hung off them would start once and never be
    # stopped, and therefore never re-pick its contracts: by Friday it would
    # still hold Monday's set, whose near expiry has since expired.
    #
    # This window closes every evening, so the collector is stopped, and
    # restarted next morning, and re-picks. Options trade 09:30-16:00 with
    # late prints to about 16:15; the margins are for pre-open selection and
    # for those late prints.
    _DEFAULT_OPTION = {
        "enabled":       False,   # OFF until a watched session proves it out
        # A LIST. `code` is still read (see _option_codes) so an existing
        # config keeps working, but everything written from here on is
        # `codes`. One process per underlying is a choice about isolation
        # and restarts -- it is NOT forced by the subscription quota, which
        # is what this comment used to claim.
        # The fallback when option_window is missing from the config -- and
        # it HAS gone missing before, for two weeks, unnoticed (v0.105.1).
        # It said US.SOXL until 2026-11-29, so a second disappearance would
        # have quietly started collecting a name that was dropped, healthily
        # and with nothing to show it was wrong.
        "codes":         ["US.QQQ"],
        "start":         "09:15",
        "end":           "16:25",
        # Both accept a number (every code) or a {code: value} map.
        # See _option_pct and _option_quotas. An empty quota means "every
        # code gets the collector's own per-code default". It used to mean
        # "divide the account-wide budget evenly", on the reading that the
        # account rationed 200 CONTRACTS. It rations 200 CHAINS, nobody is
        # over-subscribing anybody, and dividing bought nothing but fewer
        # strikes.
        "pct":           80.0,
        "quota":         {},
        "reconcile_cron": "50 16 * * 1-5",
    }

    _DEFAULT_BACKUP = {
        "enabled":          True,
        "cron":             "0 20 * * 1-5",
        "s3_bucket":        "",
        "aws_profile":      "default",
        "aws_endpoint_url": "",
        "tick_db":          "db/ticks.db",
        "order_book_db":    "db/order_book.db",
    }

    def _load_config(self) -> dict:
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            cfg.setdefault("target_categories", {})
            cfg.setdefault("order_book_enabled", True)
            cfg.setdefault("autostart", False)
            rb = cfg.setdefault("remote_backup", {})
            for k, v in self._DEFAULT_BACKUP.items():
                rb.setdefault(k, v)
            return cfg
        return {
            "prestart_minutes": 5,
            "data_timeout_minutes": 5,
            "autostart": False,
            "sessions": {
                "overnight":  {"enabled": False, "start": "20:00", "end": "04:00",
                               "label": "Overnight  20:00–04:00 ET"},
                "premarket":  {"enabled": True,  "start": "04:00", "end": "09:30",
                               "label": "Pre-market  04:00–09:30 ET"},
                "regular":    {"enabled": True,  "start": "09:30", "end": "16:00",
                               "label": "Regular  09:30–16:00 ET"},
                "afterhours": {"enabled": True,  "start": "16:00", "end": "20:00",
                               "label": "After-hours  16:00–20:00 ET"},
            },
            "targets": ["US.SNDK"],
            "target_categories": {},
            "order_book_enabled": True,
            "remote_backup": dict(self._DEFAULT_BACKUP),
            "tick_classify": dict(self._DEFAULT_CLASSIFY),
            "book_ladder": dict(self._DEFAULT_LADDER),
            "bottom_holdout": dict(self._DEFAULT_HOLDOUT),
            "drill": dict(self._DEFAULT_DRILL),
        }

    def _save_config(self):
        for name, widgets in self._row_widgets.items():
            self.cfg["sessions"][name]["enabled"] = bool(widgets["enabled"].get())
        self.cfg["prestart_minutes"]     = int(self.prestart_var.get())
        self.cfg["data_timeout_minutes"] = int(self.timeout_var.get())
        new_codes = [t.strip() for t in self.stocks_var.get().split(",") if t.strip()]
        existing = set(self.cfg.get("targets", []))
        for code in new_codes:
            if code not in existing:
                self._log(f"Auto-added new target: {code}")
        self.cfg["targets"] = sorted(set(new_codes))
        # Say so, because for sixteen hours it did not: the list used to
        # reach the file and stop there, while this field and a running
        # collector disagreed with nothing on screen to show it.
        if set(new_codes) != existing:
            self._targets_changed = sorted(set(new_codes))
        self.cfg.setdefault("target_categories", {})
        # Collectors
        self.cfg["order_book_enabled"] = bool(self.ob_var.get())
        self.cfg["autostart"]          = bool(self.autostart_var.get())

        if self.opt_enabled_var is not None:
            self.cfg["option_window"] = self._option_config_from_panel()
        # Remote backup
        rb = self.cfg.setdefault("remote_backup", {})
        rb["enabled"]          = bool(self.backup_enabled_var.get())
        rb["cron"]             = self.backup_cron_var.get().strip()
        rb["s3_bucket"]        = self.backup_s3_var.get().strip()
        rb["aws_profile"]      = self.backup_profile_var.get().strip()
        rb["aws_endpoint_url"] = self.backup_endpoint_var.get().strip()
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        # config/schedule.json is also written by analysis/signal_scanner.py,
        # under its own "scanner" key -- self.cfg was loaded once at this
        # process's startup, so its copy of "scanner" is whatever the Signal
        # Scanner had (if anything) at that moment. Writing self.cfg verbatim
        # would silently roll "scanner" back to that stale snapshot, discarding
        # any rules/targets set through that window since (confirmed: this is
        # what wiped the scanner's enabled/overrides to empty). Re-read what's
        # on disk right now and keep its "scanner" value untouched.
        on_disk = {}
        if CONFIG_PATH.exists():
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    on_disk = json.load(f)
            except Exception:
                pass
        merged = {**on_disk, **self.cfg}
        if "scanner" in on_disk:
            merged["scanner"] = on_disk["scanner"]
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2, ensure_ascii=False)
        self.cfg = merged
        self._log("Config saved.")
        changed = getattr(self, "_targets_changed", None)
        if changed:
            self._targets_changed = None
            running = any(p is not None and p.poll() is None
                          for p in (self._proc, self._ob_proc))
            self._log(
                f"Targets now {', '.join(changed)}"
                + ("  — running collectors pick this up within 60s"
                   if running else "  — will apply when the collector starts"))

    # ── UI builders ───────────────────────────────────────────────────────────

    def _build_clock(self):
        frame = tk.Frame(self, bg=BG_BAR, pady=8)
        frame.pack(fill=tk.X)

        self.et_var      = tk.StringVar(value="ET  --:--:--")
        self.bj_var      = tk.StringVar(value="BJ  --:--:--")
        self.next_var    = tk.StringVar(value="Next: —")

        tk.Label(frame, textvariable=self.et_var,   bg=BG_BAR, fg=YELLOW,
                 font=("Courier", 13, "bold")).pack(side=tk.LEFT, padx=16)
        tk.Label(frame, textvariable=self.bj_var,   bg=BG_BAR, fg=FG,
                 font=("Courier", 13)).pack(side=tk.LEFT, padx=8)
        tk.Label(frame, textvariable=self.next_var, bg=BG_BAR, fg=GREY,
                 font=("Courier", 10)).pack(side=tk.RIGHT, padx=16)

    def _build_sessions(self):
        outer = tk.LabelFrame(self, text=" Sessions ", bg=BG_DARK, fg=FG,
                              font=("Helvetica", 10, "bold"))
        outer.pack(fill=tk.X, padx=12, pady=(10, 4))

        hdr_cols = ["Session", "Start (ET)", "End (ET)", "Enabled", "Status"]
        widths   = [26,        10,            10,          8,         14]
        for col, (h, w) in enumerate(zip(hdr_cols, widths)):
            tk.Label(outer, text=h, bg=BG_DARK, fg=GREY,
                     font=("Helvetica", 9, "bold"), width=w, anchor="w"
                     ).grid(row=0, column=col, padx=4, pady=(2, 4), sticky="w")

        for row_i, name in enumerate(SESSION_ORDER, start=1):
            sess = self.cfg["sessions"][name]
            widgets = {}

            tk.Label(outer, text=sess["label"], bg=BG_DARK, fg=FG,
                     font=("Courier", 9), width=26, anchor="w"
                     ).grid(row=row_i, column=0, padx=4, pady=3, sticky="w")

            # start / end (editable)
            for col, key in [(1, "start"), (2, "end")]:
                var = tk.StringVar(value=sess[key])
                widgets[key] = var
                tk.Entry(outer, textvariable=var, width=8, bg=BG_EDIT,
                         fg=FG, insertbackground=FG, font=("Courier", 9)
                         ).grid(row=row_i, column=col, padx=4)

            # enabled toggle
            en_var = tk.BooleanVar(value=sess["enabled"])
            widgets["enabled"] = en_var
            cb = tk.Checkbutton(outer, variable=en_var, bg=BG_DARK,
                                fg=GREEN, selectcolor=BG_EDIT,
                                activebackground=BG_DARK, command=self._save_config)
            cb.grid(row=row_i, column=3, padx=4)

            # status label (updated by clock loop)
            status_var = tk.StringVar(value="—")
            widgets["status"] = status_var
            tk.Label(outer, textvariable=status_var, bg=BG_DARK,
                     font=("Courier", 9), width=14, anchor="w"
                     ).grid(row=row_i, column=4, padx=4, sticky="w")

            self._row_widgets[name] = widgets

    def _build_collectors(self):
        frame = tk.LabelFrame(self, text=" Collectors ", bg=BG_DARK, fg=FG,
                              font=("Helvetica", 10, "bold"))
        frame.pack(fill=tk.X, padx=12, pady=(2, 4))

        self.ob_var = tk.BooleanVar(value=self.cfg.get("order_book_enabled", True))
        tk.Checkbutton(
            frame, text="Order Book Collector  (bid/ask depth → order_book.db)",
            variable=self.ob_var, bg=BG_DARK, fg=FG, selectcolor=BG_EDIT,
            activebackground=BG_DARK, activeforeground=FG,
            font=("Helvetica", 9), command=self._save_config,
        ).pack(side=tk.LEFT, padx=8, pady=4)

        self.autostart_var = tk.BooleanVar(value=self.cfg.get("autostart", False))
        tk.Checkbutton(
            frame, text="Auto-start on launch (when session active)",
            variable=self.autostart_var, bg=BG_DARK, fg=FG, selectcolor=BG_EDIT,
            activebackground=BG_DARK, activeforeground=FG,
            font=("Helvetica", 9), command=self._save_config,
        ).pack(side=tk.LEFT, padx=(24, 8), pady=4)

    def _build_option_panel(self):
        """Its own row, and deliberately NOT part of self._row_widgets.

        _save_config walks that dict and writes straight into
        self.cfg["sessions"][name] with no guard, so an entry that is not a
        stock session raises KeyError and the whole save fails.
        """
        cfg = self.cfg.get("option_window", self._DEFAULT_OPTION)
        frame = tk.LabelFrame(self, text=" Option tape ", bg=BG_DARK, fg=FG,
                              font=("Helvetica", 10, "bold"))
        frame.pack(fill=tk.X, padx=12, pady=(2, 4))

        self.opt_enabled_var = tk.BooleanVar(value=bool(cfg.get("enabled", False)))
        tk.Checkbutton(
            frame,
            text="Option tape collector  (the tape CANNOT be re-fetched)",
            variable=self.opt_enabled_var, bg=BG_DARK, fg=FG,
            selectcolor=BG_EDIT, activebackground=BG_DARK, activeforeground=FG,
            font=("Helvetica", 9), command=self._save_config,
        ).pack(side=tk.LEFT, padx=8, pady=4)

        # Comma-separated, through the same normaliser the save path uses.
        self.opt_code_var = tk.StringVar(
            value=", ".join(self._option_codes(cfg)))
        self.opt_start_var = tk.StringVar(value=cfg.get("start", "09:15"))
        self.opt_end_var = tk.StringVar(value=cfg.get("end", "16:25"))
        for label, var, width in (("Codes:", self.opt_code_var, 24),
                                  ("Start:", self.opt_start_var, 6),
                                  ("End:", self.opt_end_var, 6)):
            tk.Label(frame, text=label, bg=BG_DARK, fg=FG,
                     font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(10, 3))
            e = tk.Entry(frame, textvariable=var, width=width, bg=BG_EDIT,
                         fg=FG, insertbackground=FG)
            e.pack(side=tk.LEFT)
            e.bind("<FocusOut>", lambda _e: self._save_config())

        self.opt_status_lbl = tk.Label(frame, text="", bg=BG_DARK, fg="#8888aa",
                                       font=("Helvetica", 8))
        self.opt_status_lbl.pack(side=tk.LEFT, padx=(14, 4))

    def _option_config_from_panel(self) -> dict:
        """Build option_window from the panel. Its own method so it can be
        tested: the save path is where the symbol-switch bug lived, and a
        test that re-implemented this branch would have killed nothing.

        Merged onto the defaults rather than written field by field: a
        config from before this panel existed has no option_window key, and
        reconcile_cron is not on the panel at all.
        """
        opt = dict(self._DEFAULT_OPTION)
        opt.update(self.cfg.get("option_window") or {})
        opt["enabled"] = bool(self.opt_enabled_var.get())

        # Through the normaliser, written as `codes`, and `code` dropped so
        # the two spellings cannot drift apart in a file that has both.
        #
        # An unusable entry is REFUSED, not normalised. The normaliser falls
        # back to the default so the collector can never silently collect
        # nothing -- but applying that fallback HERE would write the default
        # over a real config, which is this change's own bug in new clothes:
        # clear the box, press Start, and the symbol changes.
        typed = self._option_codes({"codes": self.opt_code_var.get()},
                                   fallback=None)
        if typed:
            opt["codes"] = typed
        else:
            kept = self._option_codes(self.cfg.get("option_window") or {})
            self._log(f"Option codes {self.opt_code_var.get()!r} are not "
                      f"usable — keeping {', '.join(kept)}")
            # The box must stop showing something that was not saved.
            self.opt_code_var.set(", ".join(kept))
            opt["codes"] = kept
        opt.pop("code", None)

        opt["start"] = self.opt_start_var.get().strip() or "09:15"
        opt["end"] = self.opt_end_var.get().strip() or "16:25"
        return opt

    @staticmethod
    def _option_codes(cfg: dict, fallback=_UNSET) -> list[str]:
        """The underlyings to collect, from either config spelling.

        ONE function for reading and for writing. The panel used to read
        `cfg.get("code", "US.SOXL")` into its entry while save wrote the
        entry back, so a config lacking that key showed the default and
        then PERSISTED it on the next save -- a symbol switch caused by
        pressing a button that says nothing about symbols.

        Accepts a `codes` list, a `code` string, or a comma/semicolon
        separated string from the entry box. Normalises case, strips
        blanks, and de-duplicates while keeping order -- two copies of one
        symbol would mean two collectors fighting over the same lock.
        """
        raw = cfg.get("codes")
        if not raw:
            # `not raw`, not `is None`. A hand-edited config holding BOTH
            # spellings with an empty list -- {"codes": [], "code": "US.QQQ"}
            # -- never looked at `code` and fell straight through to the
            # default, switching the symbol silently. That is the bug this
            # whole function exists to remove, surviving inside it.
            raw = cfg.get("code")
        if isinstance(raw, str):
            # Spaces separate too. The label says "Codes:", so typing
            # "US.SOXL US.QQQ" is the natural thing to do, and treating it
            # as ONE code produced a junk symbol and a "running 0/1".
            raw = raw.replace(";", ",").replace(" ", ",").split(",")
        out: list[str] = []
        for item in (raw or []):
            code = str(item).strip().upper().strip("'\"")
            if not code:
                continue
            if not _CODE_RE.match(code):
                # Dropped loudly. Silently accepting it produces a
                # collector that asks OpenD for a symbol that cannot
                # exist; silently dropping it produces a shorter list
                # nobody ordered.
                log.warning("ignoring unusable option code %r", code)
                continue
            if code not in out:
                out.append(code)
        if out:
            return out
        if fallback is not _UNSET:
            return fallback
        # The READ side falls back rather than returning empty: an empty
        # list reads as "collect nothing", and silently collecting nothing
        # is the failure this whole area keeps producing. The SAVE side
        # passes fallback=None so it can refuse instead of persisting a
        # default over a real config.
        return list(SchedulerApp._DEFAULT_OPTION["codes"])

    @staticmethod
    def _option_quotas(cfg: dict, codes: list[str]) -> dict[str, int]:
        """How many contracts each underlying may subscribe to.

        THESE ARE NOT SHARES OF AN ACCOUNT BUDGET. They were, for a month,
        and that was wrong about what the account actually limits. The
        account's option quota is counted in CHAINS (underlying x expiry),
        it is 200, and three underlyings at _MAX_CHAINS=8 spend 24 of it.
        Contracts are not rationed by the vendor at all -- see the collector
        module docstring for the 52 telemetry reads that settle the unit.

        What a contract cap still buys is local: tape rate, the greeks
        sweep and disk all scale with how many contracts are held, and a
        full QQQ 0DTE chain alone is 303. So each underlying gets a cap;
        they just do not have to add up to anything.

        `quota` accepts either shape:
          * a MAP {code: n} -- a cap per underlying, taken at face value.
            Codes left out get the collector's own default each. No
            proportional clamp: there is no shared pot to overdraw.
          * a NUMBER -- a TOTAL the caller wants divided between the codes,
            for someone who would rather bound the whole process group than
            each name. Still never "this many each". Dividing it is all
            that happens; there is no clamp, because evenly dividing a
            total can never exceed it (see the note where the clamp was).

        Whatever comes out, it only makes the CONFIG add up. What was
        actually taken is read back by the collector's verify_subscription
        right after it subscribes.
        """
        raw = cfg.get("quota")
        per_code = _OPT_CONTRACTS_PER_CODE
        # None means "no shared ceiling"; only the NUMBER spelling sets one.
        budget: int | None = None
        explicit: dict[str, int] = {}
        if isinstance(raw, dict):
            for code in codes:
                v = raw.get(code)
                if v is None:
                    continue
                try:
                    explicit[code] = max(1, int(v))
                except (TypeError, ValueError):
                    log.warning("option quota for %s is not a number: %r",
                                code, v)
        elif raw is not None:
            try:
                budget = max(1, int(raw))
            except (TypeError, ValueError):
                log.warning("option quota budget is not a number: %r", raw)

        out = dict(explicit)
        rest = [c for c in codes if c not in out]
        if rest:
            if budget is None:
                # No shared pot. A code nobody named gets the same default
                # one underlying on its own would get -- NOT the leftover of
                # a budget, which is what this did while the 200 was
                # believed to be contracts and account-wide.
                for code in rest:
                    out[code] = per_code
            else:
                left = budget - sum(out.values())
                if left < len(rest):
                    log.warning("option quota: %d left for %d underlying(s) "
                                "with no share of their own; giving each 1",
                                left, len(rest))
                share = max(1, left // len(rest))
                for code in rest:
                    out[code] = share

        # NO CLAMP, and this is not an omission. A clamp lived here for the
        # whole life of the 200-contract misreading, and it could not fire
        # usefully even then: with a NUMBER, `explicit` is empty, every code
        # gets max(1, budget // n), and n * (budget // n) <= budget always
        # holds. The only input that overran was budget < len(codes), where
        # the rescale divided back to 1 and changed nothing. Exhausted over
        # 1..6 codes x 59 budgets: it fired 15 times and altered 0 results.
        # The MAP spelling is deliberately uncapped -- see the docstring.
        return out

    @staticmethod
    def _warn_chain_budget(codes: list[str]) -> int:
        """Warn if the configured underlyings could outrun the REAL quota.

        The account's option budget is counted in chains -- one underlying
        plus one expiry, every strike and both sides, costs 1 per data type
        subscribed -- and each collector takes at most _MAX_CHAINS of them.
        So the worst case is len(codes) x _MAX_CHAINS, and with 8 and 200
        the 26th underlying is the first to warn -- 25 lands exactly on the
        quota, which is not over it.

        TWO THINGS THIS ASSUMES, both thin. Billing looks like "chains
        TOUCHED today and not yet expired" rather than chains currently
        held (see the collector docstring), so a day of re-picks costs more
        than one pick: 2026-11-27 held 12 at the open and touched 15 by the
        close. And the account figure has equalled the collectors' own
        chain counts exactly on the only two sessions with more than one
        underlying, which is the whole basis for ignoring everything else
        in the account. Neither moves the answer -- three underlyings land
        around 30-50 against 200 -- but both would matter at 20.

        Nothing here is expected to fire; if it ever does, the collector
        that loses is whichever subscribes last, and silently. Returns the
        worst case so a caller can log or test it.
        """
        worst = len(codes) * _OPT_MAX_CHAINS
        if worst > _OPT_CHAIN_QUOTA:
            log.warning(
                "option CHAIN budget: %d underlying(s) x %d expiries = %d "
                "against an account quota of %d. Chains are what the "
                "account rations, not contracts -- lower the expiry count "
                "or drop an underlying.",
                len(codes), _OPT_MAX_CHAINS, worst, _OPT_CHAIN_QUOTA)
        return worst

    @staticmethod
    def _option_pct(cfg: dict, codes: list[str]) -> dict[str, float]:
        """The moneyness pre-filter, per underlying.

        Per-code because the right width is a property of the underlying,
        not of the session: on a $600 index nearly all of the
        delta-weighted flow sits within a few percent of spot, while a 3x
        semiconductor ETF needs a wide window for a different reason --
        selection is centred on `last_price`, which is the previous REGULAR
        session's close, and SOXL has been 24% away from it at 09:15.

        A number applies to every code, which is what a single `pct` meant
        before this and stays the default.
        """
        raw = cfg.get("pct", 80.0)
        if isinstance(raw, dict):
            out = {}
            for code in codes:
                v = raw.get(code, 80.0)
                try:
                    out[code] = float(v)
                except (TypeError, ValueError):
                    log.warning("option pct for %s is not a number: %r",
                                code, v)
                    out[code] = 80.0
            return out
        try:
            return {c: float(raw) for c in codes}
        except (TypeError, ValueError):
            log.warning("option pct is not a number: %r", raw)
            return {c: 80.0 for c in codes}

    @staticmethod
    def _hhmm(text: str, fallback: str) -> time:
        try:
            h, m = str(text).strip().split(":")
            return time(int(h), int(m))
        except Exception:                                        # noqa: BLE001
            h, m = fallback.split(":")
            return time(int(h), int(m))

    # DERIVED from the collector's pad, not a second literal beside it.
    # The window must outlast the collector's own sampling window or the
    # watchdog kills it mid-sample, and a drift between two independent
    # numbers is exactly the kind of thing a test catches only if someone
    # remembers to keep the test.
    _POST_CLOSE_PAD_MIN = _COLLECTOR_POST_CLOSE_PAD_MIN + 5

    def _option_window_active(self, et: datetime) -> bool:
        """Is the option window open right now?

        Its own test, not session_status(): that one answers for the four
        stock sessions, and _watchdog_collectors returns early when none of
        them is active -- which would leave the option collector unwatched
        for anyone who turns the stock sessions off.

        prestart_minutes is deliberately NOT applied. It is a global knob,
        and letting it shift this window means the start time on the panel
        is not the start time that happens.
        """
        cfg = self.cfg.get("option_window", self._DEFAULT_OPTION)
        if not cfg.get("enabled", False):
            return False
        # Full closures, not just weekends. A holiday used to launch the
        # collector at 09:15, spend chain and snapshot calls against an
        # account-wide limit, and end with a 16:50 reconcile reporting every
        # contract as uncollected -- the one detector for a dropped
        # subscription, spent on a day the exchange was shut.
        if not is_trading_day(et.date()):
            return False
        start = self._hhmm(cfg.get("start"), "09:15")
        end = self._hhmm(cfg.get("end"), "16:25")
        # The configured end is a full-session figure. Clamp it to the
        # actual close so a 13:00 half session stops at 13:25 rather than
        # holding 200 subscriptions over three dead hours; clamping rather
        # than replacing keeps an end set EARLIER than the close honoured.
        half_end = (datetime.combine(et.date(), market_close_et(et.date()))
                    + timedelta(minutes=self._POST_CLOSE_PAD_MIN)).time()
        end = min(end, half_end)
        return start <= et.time() <= end

    def _build_stocks(self):
        frame = tk.Frame(self, bg=BG_DARK)
        frame.pack(fill=tk.X, padx=12, pady=4)

        tk.Label(frame, text="Stocks:", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(0, 6))
        self.stocks_var = tk.StringVar(value=", ".join(self.cfg.get("targets", [])))
        tk.Entry(frame, textvariable=self.stocks_var, width=28,
                 bg=BG_EDIT, fg=FG, insertbackground=FG).pack(side=tk.LEFT)
        tk.Button(frame, text="Manage…", bg=BG_BAR, fg=FG, width=9,
                  relief=tk.FLAT, command=self._open_stock_picker
                  ).pack(side=tk.LEFT, padx=6)

        tk.Label(frame, text="Pre-start:", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(8, 4))
        self.prestart_var = tk.IntVar(value=self.cfg.get("prestart_minutes", 5))
        tk.Spinbox(frame, from_=0, to=30, textvariable=self.prestart_var,
                   width=3, bg=BG_EDIT, fg=FG, buttonbackground=BG_BAR).pack(side=tk.LEFT)
        tk.Label(frame, text="min   No-data warn:", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(4, 4))
        self.timeout_var = tk.IntVar(value=self.cfg.get("data_timeout_minutes", 5))
        tk.Spinbox(frame, from_=1, to=60, textvariable=self.timeout_var,
                   width=3, bg=BG_EDIT, fg=FG, buttonbackground=BG_BAR).pack(side=tk.LEFT)
        tk.Label(frame, text="min", bg=BG_DARK, fg=FG,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(4, 0))

    def _build_backup(self):
        rb  = self.cfg.get("remote_backup", {})
        outer = tk.LabelFrame(self, text=" Remote Backup ", bg=BG_DARK, fg=FG,
                              font=("Helvetica", 10, "bold"))
        outer.pack(fill=tk.X, padx=12, pady=(2, 4))

        # Row 1: enable + cron + backup-now button
        row1 = tk.Frame(outer, bg=BG_DARK)
        row1.pack(fill=tk.X, padx=8, pady=(4, 2))

        self.backup_enabled_var = tk.BooleanVar(value=rb.get("enabled", True))
        tk.Checkbutton(
            row1, text="Enable", variable=self.backup_enabled_var,
            bg=BG_DARK, fg=FG, selectcolor=BG_EDIT,
            activebackground=BG_DARK, activeforeground=FG,
            font=("Helvetica", 9), command=self._save_config,
        ).pack(side=tk.LEFT)

        tk.Label(row1, text="Cron (ET):", bg=BG_DARK, fg=GREY,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(12, 4))
        self.backup_cron_var = tk.StringVar(value=rb.get("cron", "0 20 * * 1-5"))
        tk.Entry(row1, textvariable=self.backup_cron_var, width=16,
                 bg=BG_EDIT, fg=FG, insertbackground=FG,
                 font=("Courier", 9)).pack(side=tk.LEFT)
        tk.Label(row1, text="(min hr * * dow)", bg=BG_DARK, fg=DIM,
                 font=("Helvetica", 8)).pack(side=tk.LEFT, padx=(4, 0))

        tk.Button(row1, text="Backup Now", bg=BG_BAR, fg=FG,
                  relief=tk.FLAT, width=12,
                  command=lambda: threading.Thread(target=self._run_backup, daemon=True).start()
                  ).pack(side=tk.RIGHT)

        # Row 2: S3 bucket path
        row2 = tk.Frame(outer, bg=BG_DARK)
        row2.pack(fill=tk.X, padx=8, pady=2)
        tk.Label(row2, text="S3 Path:", bg=BG_DARK, fg=GREY, width=9, anchor="w",
                 font=("Helvetica", 9)).pack(side=tk.LEFT)
        self.backup_s3_var = tk.StringVar(value=rb.get("s3_bucket", ""))
        tk.Entry(row2, textvariable=self.backup_s3_var, width=46,
                 bg=BG_EDIT, fg=FG, insertbackground=FG,
                 font=("Courier", 9)).pack(side=tk.LEFT)
        tk.Label(row2, text="e.g. s3://bucket/data", bg=BG_DARK, fg=DIM,
                 font=("Helvetica", 8)).pack(side=tk.LEFT, padx=(6, 0))

        # Row 3: profile + endpoint
        row3 = tk.Frame(outer, bg=BG_DARK)
        row3.pack(fill=tk.X, padx=8, pady=(2, 6))
        tk.Label(row3, text="Profile:", bg=BG_DARK, fg=GREY, width=9, anchor="w",
                 font=("Helvetica", 9)).pack(side=tk.LEFT)
        self.backup_profile_var = tk.StringVar(value=rb.get("aws_profile", "default"))
        tk.Entry(row3, textvariable=self.backup_profile_var, width=14,
                 bg=BG_EDIT, fg=FG, insertbackground=FG,
                 font=("Courier", 9)).pack(side=tk.LEFT)
        tk.Label(row3, text="Endpoint:", bg=BG_DARK, fg=GREY,
                 font=("Helvetica", 9)).pack(side=tk.LEFT, padx=(12, 4))
        self.backup_endpoint_var = tk.StringVar(value=rb.get("aws_endpoint_url", ""))
        tk.Entry(row3, textvariable=self.backup_endpoint_var, width=30,
                 bg=BG_EDIT, fg=FG, insertbackground=FG,
                 font=("Courier", 9)).pack(side=tk.LEFT)
        tk.Label(row3, text="(blank = AWS)", bg=BG_DARK, fg=DIM,
                 font=("Helvetica", 8)).pack(side=tk.LEFT, padx=(6, 0))

    def _build_controls(self):
        frame = tk.Frame(self, bg=BG_DARK, pady=6)
        frame.pack(fill=tk.X, padx=12)

        tk.Button(frame, text="Save Config", bg=BG_BAR, fg=FG,
                  width=14, relief=tk.FLAT, command=self._save_config
                  ).pack(side=tk.LEFT, padx=(0, 8))

        self.run_btn = tk.Button(frame, text="▶  Start Scheduler", bg=GREEN, fg=FG,
                                 width=18, relief=tk.FLAT, command=self._start_scheduler)
        self.run_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.stop_btn = tk.Button(frame, text="■  Stop", bg=RED, fg=FG,
                                  width=10, relief=tk.FLAT, command=self._stop_scheduler,
                                  state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT)

        self._win_startup_btn = tk.Button(
            frame, text=self._win_startup_label(),
            bg=BG_BAR, fg=FG, width=20, relief=tk.FLAT,
            command=self._toggle_win_startup,
        )
        self._win_startup_btn.pack(side=tk.RIGHT, padx=(0, 4))

    def _build_log(self):
        frame = tk.LabelFrame(self, text=" Log ", bg=BG_DARK, fg=FG,
                              font=("Helvetica", 10, "bold"))
        frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=(4, 10))

        self.log_text = tk.Text(frame, bg=BG_LOG, fg=FG, font=("Courier", 9),
                                state=tk.DISABLED, height=10, wrap=tk.WORD)
        sb = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.config(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    # ── Clock / status loop ───────────────────────────────────────────────────

    def _tick(self):
        et = et_now()
        bj = beijing_now()
        self.et_var.set(f"ET  {et.strftime('%H:%M:%S')}")
        self.bj_var.set(f"BJ  {bj.strftime('%H:%M:%S')}")
        self.next_var.set(f"Next: {next_event(self.cfg, et)}")

        # sync start/end edits back to cfg and refresh status
        for name, widgets in self._row_widgets.items():
            try:
                self.cfg["sessions"][name]["start"] = widgets["start"].get()
                self.cfg["sessions"][name]["end"]   = widgets["end"].get()
                self.cfg["sessions"][name]["enabled"] = bool(widgets["enabled"].get())
            except Exception:
                pass

            st = session_status(self.cfg, name, et)
            color = {
                "ACTIVE":       GREEN,
                "STARTING SOON": YELLOW,
                "INACTIVE":     DIM,
                "DISABLED":     GREY,
            }.get(st, FG)
            widgets["status"].set(st)
            # update label colour dynamically
            for w in self.nametowidget(self.winfo_children()[0].winfo_name() if False else ".").winfo_children():
                pass  # colour update handled via StringVar; colour set below

            # update colour via grid slave lookup
            try:
                from tkinter import _default_root  # noqa: F401
            except Exception:
                pass

        # check if scheduler is running → fire callbacks
        if self._collector_running:
            self._check_session_transitions(et)
            # Watchdog: restart crashed collectors mid-session without waiting
            # for the next session boundary transition.
            self._watchdog_collectors(et)

        # check remote backup cron (independent of collector state)
        if self.cfg.get("remote_backup", {}).get("enabled"):
            self._check_backup_cron(et)

        # same, for the off-exchange classifier
        if self.cfg.get("tick_classify", self._DEFAULT_CLASSIFY).get("enabled"):
            self._check_classify_cron(et)

        # same, for the per-second order book ladder archive
        if self.cfg.get("book_ladder", self._DEFAULT_LADDER).get("enabled"):
            self._check_ladder_cron(et)

        # same, for the bottom-study holdout
        if self.cfg.get("bottom_holdout", self._DEFAULT_HOLDOUT).get("enabled"):
            self._check_holdout_cron(et)

        # same, for the daily drill questions
        if self.cfg.get("drill", self._DEFAULT_DRILL).get("enabled"):
            self._check_drill_cron(et)

        # The option tape, on its own window. Outside the stock-session
        # machinery on purpose -- that one is never idle, so a collector
        # attached to it would never be stopped and never re-pick its
        # contracts. Also outside _watchdog_collectors, which returns early
        # when no stock session is active.
        self._check_option_window(et)
        self._check_option_reconcile_cron(et)

        self._tick_job = self.after(1000, self._tick)

    def _check_option_window(self, et: datetime):
        """Start the option collector inside its window, stop it outside."""
        # The Start button governs this too. It sits outside the stock
        # collectors' own guard because the four stock sessions must not
        # decide when options run -- but "the scheduler is stopped" has to
        # mean everything is stopped, or Stop would leave a collector
        # running that nothing on screen accounts for.
        active = self._collector_running and self._option_window_active(et)
        codes = self._option_codes(self.cfg.get("option_window",
                                                self._DEFAULT_OPTION))

        if active:
            for code in codes:
                # `continue`, never `return`. Every branch below used to
                # return, which was correct for one symbol and abandons
                # every later symbol the moment the first one is refused,
                # dies young or is backed off.
                proc = self._opt_procs.get(code)
                if proc is not None and proc.poll() is None:
                    # Clear the escalation once it has survived startup.
                    # The option path had NO clearing point anywhere, so
                    # three refusals at 09:15 still cost 64 seconds after a
                    # crash at 15:00. "tick" and "ob" are cleared here too
                    # -- in the watchdog, not in their launch -- because a
                    # spawn is not yet a survival.
                    if not self._died_young(f"opt:{code}"):
                        self._collector_started(f"opt:{code}")
                    # Alive is not the same as collecting -- see
                    # _OPT_ZOMBIE_MIN.
                    self._check_opt_zombie(code, et)
                    continue
                key = f"opt:{code}"
                if proc is not None:                   # exited on its own
                    rc = proc.returncode
                    self._opt_procs.pop(code, None)
                    if rc == single_instance.EXIT_ALREADY_RUNNING:
                        # Expected while the Windows scheduled task still
                        # runs the same collector: whoever got the lock
                        # first owns the session, and the loser cost one
                        # lock attempt.
                        self._log(f"[opt {code}] another collector holds the "
                                  f"lock — leaving it alone")
                        self._collector_failed(
                            key, f"Option collector ({code})",
                            _opt_lock_name(code), "refused")
                        continue
                    if self._died_young(key):
                        # Recorded nowhere before: the option path skipped
                        # _collector_failed entirely, so every relaunch was
                        # "attempt 1" and the next tick -- about a second
                        # later -- tried again.
                        self._collector_failed(
                            key, f"Option collector ({code})",
                            _opt_lock_name(code), "died_young")
                    else:
                        self._log(f"[opt {code}] collector exited (rc={rc}) "
                                  f"— restarting")
                if not self._collector_backoff_ok(key):
                    continue
                self._launch_opt(code)
            # A symbol dropped from the config mid-session is stopped. Not
            # to free quota -- chains are not scarce -- but because it keeps
            # writing tape for a name nobody asked for, and its chains are
            # only released once it goes.
            if (stale := [c for c in self._opt_procs if c not in codes]):
                self._log(f"[opt] no longer configured: "
                          f"{', '.join(sorted(stale))} — stopping")
                self._kill_opt(stale)
        elif self._opt_procs:
            self._log("[opt] window closed — stopping collectors")
            self._kill_opt()

        if self.opt_status_lbl is not None:
            cfg = self.cfg.get("option_window", self._DEFAULT_OPTION)
            if not cfg.get("enabled", False):
                txt = "off"
            elif (live := [c for c, p in sorted(self._opt_procs.items())
                           if p.poll() is None]):
                txt = f"running {len(live)}/{len(codes)}: {', '.join(live)}"
            else:
                txt = "in window, not running" if active else "outside window"
            self.opt_status_lbl.config(text=txt)

    def _check_session_transitions(self, et: datetime):
        """Launch / stop the tick collector at session boundaries."""
        for name in SESSION_ORDER:
            st = session_status(self.cfg, name, et)
            prev = getattr(self, f"_prev_{name}", None)
            if st != prev:
                targets = ", ".join(self.cfg.get("targets", []))
                if st == "STARTING SOON":
                    self._log(f"[{name.upper()}]  Pre-start: launching collector for {targets}")
                    self._launch_collector()
                elif st == "ACTIVE":
                    self._log(f"[{name.upper()}]  Session ACTIVE")
                    # Always attempt launch: no-op if already running, restarts if a
                    # preceding session's INACTIVE transition just killed the collector.
                    self._launch_collector()
                elif st == "INACTIVE" and prev in ("ACTIVE", "STARTING SOON"):
                    other_active = any(
                        session_status(self.cfg, s, et) in ("ACTIVE", "STARTING SOON")
                        for s in SESSION_ORDER if s != name
                    )
                    if other_active:
                        self._log(f"[{name.upper()}]  Session ended — keeping collector (another session active)")
                    else:
                        self._log(f"[{name.upper()}]  Session ended — stopping collector")
                        self._kill_collector()
            setattr(self, f"_prev_{name}", st)

    def _collector_backoff_ok(self, key: str) -> bool:
        """True when enough ticks have passed to try `key` again.

        _tick runs about once a second and used to drive restarts directly,
        which is what let a refusal become a process every eight seconds
        with nothing slowing it down. Each failed attempt now doubles the
        wait, up to five minutes.
        """
        waits = getattr(self, "_relaunch_wait", None)
        if waits is None:
            waits = self._relaunch_wait = {}
        due = waits.get(key, 0)
        if due > 0:
            waits[key] = due - 1
            return False
        return True

    def _died_young(self, key: str) -> bool:
        """True when this collector did not survive its own startup.

        A process that ran for an hour and then died is a crash worth
        restarting at once. One that dies every time, seconds in, is a loop:
        relaunching it on the next tick just runs the same failure again,
        one process a second, which is what the refusal case did until it
        was given a backoff. The two look different in the log and are the
        same thing on the machine.
        """
        started = self._launched_at.get(key)
        if started is None:
            return False
        return (time_mod.monotonic() - started) < _COLLECTOR_MIN_LIFE_S

    def _collector_failed(self, key: str, label: str, name: str,
                          reason: str) -> None:
        """Note a failed start and say why, once per escalation.

        `reason` is "refused" or "died_young", taken from the exit code. It
        is passed in rather than worked out here: asking who holds the lock
        answers a different question, and a collector that crash-loops while
        some unrelated process holds the lock would be told it had been
        refused, which is the one thing it was not.
        """
        waits = getattr(self, "_relaunch_wait", None)
        if waits is None:
            waits = self._relaunch_wait = {}
        tries = getattr(self, "_relaunch_tries", None)
        if tries is None:
            tries = self._relaunch_tries = {}
        tries[key] = tries.get(key, 0) + 1
        waits[key] = min(8 * 2 ** (tries[key] - 1), 300)

        if reason == "refused":
            pid = None
            try:
                pid = single_instance.holder(name)
            except Exception:                               # noqa: BLE001
                pass
            where = f"PID {pid}" if pid else "another process"
            self._log(
                f"{label} refused to start: {where} already holds the "
                f"{name} lock. It is NOT one of mine -- a scheduler only "
                f"tracks what it started, and this lock outlived the one "
                f"that took it. Stop that process and the next attempt "
                f"will take."
            )
        else:
            self._log(
                f"{label} did not survive {_COLLECTOR_MIN_LIFE_S}s of "
                f"startup. Restarting at once would only repeat it, so the "
                f"next attempt is held off -- why it died is in the "
                f"[collector] lines above."
            )
        self._log(f"{label}: waiting {waits[key]}s before trying again "
                  f"(attempt {tries[key]})")

    def _collector_started(self, key: str) -> None:
        """A start that worked clears the escalation."""
        for attr in ("_relaunch_wait", "_relaunch_tries"):
            d = getattr(self, attr, None)
            if d:
                d.pop(key, None)

    def _watchdog_collectors(self, et: datetime) -> None:
        """Restart any collector that exited unexpectedly while a session is active."""
        any_active = any(
            session_status(self.cfg, s, et) in ("ACTIVE", "STARTING SOON")
            for s in SESSION_ORDER
        )
        if not any_active:
            return
        # Nothing running and a wait outstanding: this is the retry the
        # backoff exists for. Without it a refusal or a startup crash meant
        # that collector was gone for the rest of the session -- clearing
        # the process that held the lock would not bring it back.
        tries = getattr(self, "_relaunch_tries", None) or {}
        if ("tick" in tries and self._proc is None
                and self._collector_backoff_ok("tick")):
            self._launch_tick()
        if ("ob" in tries and self._ob_proc is None
                and self.cfg.get("order_book_enabled", True)
                and self._collector_backoff_ok("ob")):
            self._launch_ob()

        if self._proc is not None and self._proc.poll() is not None:
            # Exit code first: EXIT_ALREADY_RUNNING means another copy holds
            # the lock, and relaunching only earns another refusal. Measured:
            # the uv trampoline that Popen actually holds passes the child's
            # code through unchanged, so this is readable from here.
            if self._proc.returncode == single_instance.EXIT_ALREADY_RUNNING:
                self._proc = None
                self._collector_failed("tick", "Tick collector",
                                       "tick_collector", "refused")
            elif self._died_young("tick"):
                self._proc = None
                self._collector_failed("tick", "Tick collector",
                                       "tick_collector", "died_young")
            else:
                self._log("Tick collector exited unexpectedly — restarting")
                self._proc = None
                if self._collector_backoff_ok("tick"):
                    self._launch_tick()
        elif self._proc is not None:
            # Still up past the point where a refusal or a startup crash
            # would have shown: this start worked, so forget the escalation.
            if not self._died_young("tick"):
                self._collector_started("tick")
            # Process alive but moomoo connection may be dead — check ticks.db
            self._tick_stale_ticks = getattr(self, "_tick_stale_ticks", 0) + 1
            if self._tick_stale_ticks % 15 == 0:   # check every ~15 scheduler ticks
                stale = self._tick_db_stale_minutes()
                if self._zombie_suspect("tick", stale, 30):
                    self._log(
                        f"Tick collector zombie (no DB writes for {stale:.0f} min) — restarting"
                    )
                    self._proc.terminate()
                    self._proc = None
                    self._tick_stale_ticks = 0
                    self._launch_tick()
        if self.cfg.get("order_book_enabled", True):
            if self._ob_proc is not None and self._ob_proc.poll() is not None:
                if (self._ob_proc.returncode
                        == single_instance.EXIT_ALREADY_RUNNING):
                    self._ob_proc = None
                    self._collector_failed("ob", "OB collector",
                                           "order_book_collector", "refused")
                elif self._died_young("ob"):
                    self._ob_proc = None
                    self._collector_failed(
                        "ob", "OB collector", "order_book_collector",
                        "died_young")
                else:
                    self._log("OB collector exited unexpectedly — restarting")
                    self._ob_proc = None
                    if self._collector_backoff_ok("ob"):
                        self._launch_ob()
            elif self._ob_proc is not None:
                if not self._died_young("ob"):
                    self._collector_started("ob")
                # Process is alive but may have a dead moomoo connection — check
                # the DB for recent writes.  If no new row for >15 min, force-restart.
                self._ob_stale_ticks = getattr(self, "_ob_stale_ticks", 0) + 1
                if self._ob_stale_ticks % 15 == 0:   # check every ~15 scheduler ticks
                    stale = self._ob_db_stale_minutes()
                    if self._zombie_suspect("ob", stale, 15):
                        self._log(
                            f"OB collector zombie (no DB writes for {stale:.0f} min) — restarting"
                        )
                        self._ob_proc.terminate()
                        self._ob_proc = None
                        self._ob_stale_ticks = 0
                        self._launch_ob()

    def _zombie_suspect(self, key: str, stale: float | None,
                        threshold_min: float) -> bool:
        """Is this collector alive but not writing, and old enough to tell?

        THE SECOND CONDITION IS THE POINT. The staleness figure is the age
        of the newest ROW on the wall clock; the process is a separate
        thing with its own birth. Comparing them without checking the
        process is at least as old as the threshold mixes two time
        origins: a collector started fifteen seconds ago cannot be the one
        that has not written for thirty minutes, yet it was being
        restarted for it.

        2026-11-29: 1,481 tick-collector restarts between 10:26:56 and
        19:58:08, about one every fifteen seconds (231 per hour in the
        log). The scheduler started at 10:26:42 on a Sunday morning and
        session_status answered `[REGULAR] Session ACTIVE`, so collectors
        were launched; no US equity trades on a Sunday morning, so
        ticks.db still held Friday's newest row and the watchdog read 877
        minutes, rising through the day to 1,448. Restart, new process,
        same reading, fifteen seconds later.

        Raising the threshold cannot fix that: the figure reached 1,448.

        READ THAT PARAGRAPH BEFORE BLAMING THE OVERNIGHT SESSION. An
        earlier version of this docstring said the storm began when
        `overnight` opened at 20:00 ET, and used that to argue a calendar
        gate would be wrong. The log says otherwise -- the storm ENDED at
        19:58, right as the real overnight session opened. The trigger was
        REGULAR being ACTIVE at 10:26 on a Sunday. Across the whole log,
        51 days have storms of 400+ restarts: 46 are Friday, Saturday or
        Sunday, and of the five weekdays two are US market holidays
        (2026-06-18 Juneteenth, 2026-09-07 Labor Day). session_status
        (see above in this file) has no weekday or holiday test at all.

        So a calendar gate is NOT ruled out by evidence -- it is simply
        not what this change does, and it would be a behaviour change to
        the session machinery rather than a fix to the watchdog. The
        uptime condition below is correct independently of it: even on a
        genuine trading session, a collector that has been up for fifteen
        seconds is not the one that has been silent for thirty minutes.

        `_launched_at` is monotonic and written in exactly three places,
        all immediately after a successful Popen (_launch_tick,
        _launch_ob, _launch_opt), and each launcher returns early when its
        process is still alive. Nothing refreshes it per tick, so the
        uptime this reads really is this process's.

        THIS IS ALSO THE BRAKE, which is why the zombie path does not go
        through `_collector_backoff_ok` / `_collector_failed` as the other
        restart paths do. Review suggested it; it cannot work here. The
        same branch calls `_collector_started` on every tick, and that
        clears `_relaunch_tries`, so an escalation recorded by the zombie
        path is wiped a second later. `_collector_failed` would also log
        "did not survive 30s of startup", which is untrue of a process
        that has been up for half an hour.

        WHAT THE BRAKE IS WORTH, as a number rather than a claim: after a
        restart the process clock starts at zero, so a second restart
        cannot come before a full threshold has passed. Driving the real
        _watchdog_collectors over a simulated 49.7 hours with a permanently
        stale database gives 11,928 restarts before and 99 after -- one
        every 30.1 minutes instead of one every 15 seconds, a 99.2% cut.
        It does NOT reach zero, and nothing here claims it does. Ending
        the loop outright needs the session machinery to stop calling a
        Sunday morning REGULAR.
        """
        if stale is None or stale <= threshold_min:
            return False
        started = self._launched_at.get(key)
        if started is None:
            # Never launched by us this run: no birth to compare against,
            # and the stale figure is about some earlier process.
            return False
        up_min = (time_mod.monotonic() - started) / 60.0
        return up_min >= threshold_min

    @staticmethod
    def _db_stale_minutes(name: str, codes: Sequence[str]) -> float | None:
        """Minutes since the newest row for any of *codes*, or None.

        ONE function and ONE ruler for both collectors. They had one each
        and the two drifted into answering the same question by different
        means, which is what froze the UI.

        WHY NOT A GLOBAL MAXIMUM. The order book side used to open the
        store and run `SELECT MAX(ts) FROM ob_snapshots` -- no code in the
        predicate -- on the Tk main thread, every 15 scheduler ticks.
        Measured 2026-11-29 on 2,745,567 rows / 7.6 GB:

            SELECT MAX(ts)                ~60 s cold, 320-347 ms warm
            SELECT MAX(ts) WHERE code=?        0.01-0.5 ms
            GROUP BY code                        428-500 ms
            SELECT DISTINCT code                 299-344 ms

        The index is (code, ts). EXPLAIN QUERY PLAN says SEARCH USING
        COVERING INDEX, but with no code to seek on, SQLite must still
        walk every code's run to find the global maximum -- which is why
        even DISTINCT code costs 299 ms. There is no cheap global maximum
        on this schema; the caller has to name its codes, so it does.

        The cold figure is ONE observation on this machine: E: is a
        ST2000DM001 (2 TB 7200 rpm spinning disk) and the box has 31.8 GB
        of RAM, so the whole file sits in the page cache once warm. That
        is why the freeze only ever showed at launch, and why nobody hit
        it for as long as the code existed. Treat it as "about a minute",
        not as a precise number.

        WHY NOT THE FILE'S mtime, which the tick side used to use and
        which an earlier version of this fix extended to both. It is
        0.0069 ms and it survives the obvious false positives -- a reader
        opening and closing does not touch it, and an empty DELETE plus
        commit does not either. It fails on a false NEGATIVE that is not
        hypothetical: order_book_collector prunes on EVERY watchdog tick,
        independent of whether any snapshot arrived, and a prune that
        deletes rows commits and dirties the WAL. In the 2026-11-29 log
        the OB collector logged 38 `NO DATA ... reconnecting` warnings and
        kept pruning ~5 times an hour for ten hours straight -- a write
        roughly every 12 minutes against a 15-minute threshold. Under the
        mtime ruler the OB zombie check would have been switched off in
        exactly the situation it exists for.

        WHAT THIS MEASURES: that a target has rows with a recent ts. A
        code that has never traded contributes nothing (SPY, before its
        first session, returns NULL here); if NO code has a row, the
        answer is None, meaning unknown, and the watchdog does not act on
        it. That is deliberate -- see _zombie_suspect, where None is the
        one input that can never cause a restart.
        """
        table = _WATCHDOG_TABLE.get(name)
        if table is None:
            return None
        db_path = pathlib.Path(__file__).parent.parent / "db" / name
        if not db_path.exists():
            return None
        con = None
        try:
            # Opened writable, as the old path was: a `mode=ro` URI cannot
            # open a WAL database when no other connection holds it, which
            # is precisely the dead-collector case. query_only is the guard
            # that matters. Measured open + two seeks + close: 0.6-6.6 ms.
            con = sqlite3.connect(str(db_path), timeout=0.5)
            con.execute("PRAGMA query_only = 1")
            newest = None
            for code in codes:
                row = con.execute(
                    f"SELECT MAX(ts) FROM {table} WHERE code = ?", (code,)
                ).fetchone()
                if row is None or row[0] is None:
                    continue
                ts = datetime.fromisoformat(row[0])
                if newest is None or ts > newest:
                    newest = ts
            if newest is None:
                return None
            return (datetime.now() - newest).total_seconds() / 60
        except Exception:
            return None
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass

    @staticmethod
    def _opt_prints_expected(et: datetime) -> bool:
        """Is the option tape supposed to be moving right now?

        Regular hours only, and the real close rather than 16:00: on a half
        session the tape stops at 13:00 while the window stays open for its
        pad, and judging those minutes would restart a healthy collector
        for the exchange being shut.
        """
        day = et.date()
        if not is_trading_day(day):
            return False
        return _OPT_RTH_OPEN <= et.time() < market_close_et(day)

    @staticmethod
    def _opt_newest_detail(session: str, underlying: str,
                           db_path: pathlib.Path | None = None
                           ) -> tuple[str | None, str]:
        """The newest stored print for *underlying* this session, and why.

        The first value is "" when contracts are subscribed and nothing is
        stored yet, and None when the answer is unknown; the second says
        why it is unknown, for the log. The two are kept apart because they
        mean opposite things to the caller: "none yet" is a tape that is not
        moving, "unknown" is no evidence at all.

        Unknown covers: no database, a busy or unreadable one, a query past
        its ceiling -- and NO SUBSCRIPTION FOUND under this session key.
        That last one is our failure to see, not the collector's silence:
        if the key ever stops matching what the collector writes, calling
        it "nothing stored" would restart a healthy collector every
        threshold for the whole session.

        *db_path* is for tests; the scheduler always reads the live file.
        """
        if db_path is None:
            db_path = (pathlib.Path(__file__).parent.parent
                       / "db" / "option_ticks.db")
        db_path = pathlib.Path(db_path)
        if not db_path.exists():
            return None, f"{db_path.name} does not exist"
        con = None
        try:
            # Writable open plus query_only, for the reason _db_stale_minutes
            # gives: a mode=ro URI cannot open a WAL database nobody else
            # holds, which is the dead-collector case this exists for.
            con = sqlite3.connect(str(db_path), timeout=0.5)
            con.execute("PRAGMA query_only = 1")
            deadline = time_mod.monotonic() + _OPT_ZOMBIE_QUERY_S
            con.set_progress_handler(
                lambda: 1 if time_mod.monotonic() > deadline else 0,
                _OPT_ZOMBIE_QUERY_STEPS)
            row = con.execute(_OPT_NEWEST_SQL, (session, underlying)).fetchone()
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        if not row or not row[0]:
            return None, f"no subscription recorded for session {session!r}"
        return row[1] or "", ""

    @staticmethod
    def _opt_newest_print(session: str, underlying: str,
                          db_path: pathlib.Path | None = None) -> str | None:
        """_opt_newest_detail without the reason."""
        return SchedulerApp._opt_newest_detail(session, underlying, db_path)[0]

    def _opt_unknown(self, code: str, proc, why: str, now: float) -> None:
        """Say so, once per blind spell, when the tape stays unreadable.

        Unknown never causes a restart, which makes it the quiet way for
        this whole check to be switched off: a renamed column, a wrong
        session key or a locked file all look the same from outside --
        nothing ever happens. One line after a full threshold of it.
        """
        blind = getattr(self, "_opt_blind", None)
        if blind is None:
            blind = self._opt_blind = {}
        entry = blind.get(code)
        if entry is None or entry[0] is not proc:
            blind[code] = [proc, now, False]
            return
        if entry[2] or (now - entry[1]) / 60.0 < _OPT_ZOMBIE_MIN:
            return
        entry[2] = True
        self._log(f"[opt {code}] zombie check has been unable to read the "
                  f"tape for {(now - entry[1]) / 60.0:.0f} min ({why}) — "
                  f"this collector is NOT being watched")

    def _opt_stale_minutes(self, code: str, et: datetime) -> float | None:
        """Minutes since this collector last stored a NEW print, or None.

        PROGRESS, NOT AGE. The stock collectors are judged by the age of
        their newest row on the wall clock, and that ruler would be wrong
        here: option_ticks.ts is EXCHANGE time, so a collector that is
        behind -- alive, writing, working through a backlog -- shows a
        newest row minutes old and would be restarted for it, throwing the
        backlog away. That is not hypothetical: on 2026-12-02 the order
        book collector ran up to 34 minutes behind for three hours while
        writing the whole time.

        So the question asked is whether the newest print MOVED between two
        looks, timed on this process's own monotonic clock. A collector
        that is behind keeps moving it; one that has stopped does not.

        None means "no opinion" and can never cause a restart: outside
        regular hours, and whenever the tape could not be read. Nothing is
        recorded outside regular hours either, so the count starts at the
        first look after the open and the quiet pre-market leg is never
        charged to it.
        """
        seen = getattr(self, "_opt_progress", None)
        if seen is None:
            seen = self._opt_progress = {}
        blind = getattr(self, "_opt_blind", None)
        if blind is None:
            blind = self._opt_blind = {}
        if not self._opt_prints_expected(et):
            return None
        proc = self._opt_procs.get(code)
        now = time_mod.monotonic()
        # The session key is the ET date, as the collector writes it
        # (option_tick_collector.main: session_day).
        newest, why = self._opt_newest_detail(et.strftime("%Y-%m-%d"), code)
        if newest is None:
            self._opt_unknown(code, proc, why, now)
            return None
        blind.pop(code, None)
        prev = seen.get(code)
        # A different process starts from zero: the silence that got its
        # predecessor restarted is not this one's.
        if prev is None or prev[0] is not proc or prev[1] != newest:
            seen[code] = (proc, newest, now)
            return 0.0
        return (now - prev[2]) / 60.0

    def _check_opt_zombie(self, code: str, et: datetime) -> None:
        """Restart an option collector that is alive and storing nothing.

        Goes through _zombie_suspect for the same reason the stock
        collectors do: the process has to be at least as old as the silence
        it is blamed for, which is also the brake -- after a restart the
        next one cannot come before a full threshold has passed.

        The stop is _kill_opt. Expect it to cost the Tk thread the whole
        _OPT_STOP_GRACE_S: 13 stops in the log up to 2026-12-02 ended in
        terminate, healthy collectors included, so the clean exit is the
        exception here and not the rule.

        It gives up after _OPT_ZOMBIE_MAX_RESTARTS restarts with no new
        print in between, until the tape moves or the day changes.
        """
        ticks = getattr(self, "_opt_zombie_ticks", None)
        if ticks is None:
            ticks = self._opt_zombie_ticks = {}
        strikes = getattr(self, "_opt_zombie_strikes", None)
        if strikes is None:
            strikes = self._opt_zombie_strikes = {}
        ticks[code] = ticks.get(code, 0) + 1
        if ticks[code] % _OPT_ZOMBIE_EVERY:
            return
        stale = self._opt_stale_minutes(code, et)
        newest = self._opt_progress.get(code, (None, None, None))[1]
        # [restarts, newest print when last restarted, day, said so]
        strike = strikes.get(code)
        if strike is not None and (
                strike[2] != et.date()
                or (stale is not None and newest != strike[1])):
            strikes.pop(code)           # it stored something: a clean slate
            strike = None
        if not self._zombie_suspect(f"opt:{code}", stale, _OPT_ZOMBIE_MIN):
            return
        if strike is not None and strike[0] >= _OPT_ZOMBIE_MAX_RESTARTS:
            if not strike[3]:
                strike[3] = True
                self._log(f"[opt {code}] restarted {strike[0]} times without "
                          f"one new print — giving up for today. This is "
                          f"not something a restart fixes; check OpenD and "
                          f"the feed")
            return
        self._log(f"[opt {code}] collector zombie (no new prints for "
                  f"{stale:.0f} min) — restarting")
        strikes[code] = [(strike[0] if strike else 0) + 1, newest,
                         et.date(), False]
        self._kill_opt([code])
        self._opt_progress.pop(code, None)
        ticks[code] = 0
        self._launch_opt(code)

    def _ob_db_stale_minutes(self) -> float | None:
        return self._db_stale_minutes(
            "order_book.db", self.cfg.get("targets", []))

    def _tick_db_stale_minutes(self) -> float | None:
        return self._db_stale_minutes(
            "ticks.db", self.cfg.get("targets", []))

    # ── Collector subprocess ──────────────────────────────────────────────────

    def _launch_tick(self):
        """Start tick_collector.py, unless one of ours is already running."""
        if self._proc is not None and self._proc.poll() is None:
            return
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        timeout = int(self.timeout_var.get())
        collector = pathlib.Path(__file__).parent / "tick_collector.py"
        cmd = [sys.executable, str(collector),
               "--config", str(CONFIG_PATH), "--timeout", str(timeout)]
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, env=env,
            )
        except Exception as exc:
            # Counted as a failure rather than left silent. self._proc stays
            # None here, and the watchdog's "is not None" guard would then
            # never look at it again: one failed start used to mean no
            # collector for the rest of the session.
            self._log(f"Failed to start tick collector: {exc}")
            self._collector_failed("tick", "Tick collector", "tick_collector",
                                   "died_young")
            return
        _kill_with_me(self._proc.pid)
        # NOT _collector_started here. Popen returning means the process
        # spawned, not that it lived: a collector refused by the lock takes
        # about eight seconds to find that out and exit. Clearing the
        # escalation on a spawn made every round "attempt 1" and the backoff
        # never grew -- a slower loop is still a loop.
        self._launched_at["tick"] = time_mod.monotonic()
        self._log(f"Collector PID {self._proc.pid} started  "
                  f"(no-data warn: {timeout} min)")
        threading.Thread(target=self._tail_proc, daemon=True).start()

    def _launch_ob(self):
        """Start order_book_collector.py, unless one of ours is running."""
        if not self.cfg.get("order_book_enabled", True):
            return
        if self._ob_proc is not None and self._ob_proc.poll() is None:
            return
        ob = pathlib.Path(__file__).parent / "order_book_collector.py"
        if not ob.exists():
            return
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        cmd_ob = [sys.executable, str(ob), "--config", str(CONFIG_PATH)]
        try:
            self._ob_proc = subprocess.Popen(
                cmd_ob, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, env=env,
            )
        except Exception as exc:
            self._log(f"Failed to start OB collector: {exc}")
            self._collector_failed("ob", "OB collector",
                                   "order_book_collector", "died_young")
            return
        _kill_with_me(self._ob_proc.pid)
        # NOT _collector_started here. Popen returning means the process
        # spawned, not that it lived: a collector refused by the lock takes
        # about eight seconds to find that out and exit. Clearing the
        # escalation on a spawn made every round "attempt 1" and the backoff
        # never grew -- a slower loop is still a loop.
        self._launched_at["ob"] = time_mod.monotonic()
        self._log(f"OB collector PID {self._ob_proc.pid} started")
        threading.Thread(target=self._tail_ob_proc, daemon=True).start()

    def _launch_opt(self, code: str):
        """Start option_tick_collector.py for ONE underlying."""
        cfg = self.cfg.get("option_window", self._DEFAULT_OPTION)
        if not cfg.get("enabled", False):
            return
        live = self._opt_procs.get(code)
        if live is not None and live.poll() is None:
            return
        script = pathlib.Path(__file__).parent / "option_tick_collector.py"
        if not script.exists():
            return
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        # Computed over the WHOLE code list, not for this one code. The
        # contract cap no longer needs that -- caps are per underlying and
        # independent -- but `quota` still accepts a NUMBER meaning "divide
        # this total", and the chain check is only meaningful against every
        # underlying configured, so both still need the full list.
        codes = self._option_codes(cfg)
        if code not in codes:
            codes = codes + [code]
        self._warn_chain_budget(codes)
        quota = self._option_quotas(cfg, codes)[code]
        pct = self._option_pct(cfg, codes)[code]
        cmd = [sys.executable, str(script),
               "--code", code,
               "--pct", str(pct),
               "--quota", str(quota)]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, env=env,
                # MANDATORY, not an optimisation. _kill_opt stops this child
                # with CTRL_BREAK_EVENT, and a console control event goes to
                # the whole process GROUP. Without its own group the child
                # shares ours, so the event comes straight back at this
                # process: measured, the sender dies with 0xC000013A
                # (STATUS_CONTROL_C_EXIT), its job object closes, and both
                # stock collectors go down with it -- while the option
                # collector, the intended target, keeps running.
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except Exception as exc:                                 # noqa: BLE001
            self._log(f"Failed to start option collector for {code}: {exc}")
            return
        self._opt_procs[code] = proc
        _kill_with_me(proc.pid)
        self._launched_at[f"opt:{code}"] = time_mod.monotonic()
        # NOT _collector_started: Popen returning means the process spawned,
        # not that it lived. A collector refused by the lock takes about
        # eight seconds to find that out, and clearing the escalation on a
        # spawn made every round "attempt 1" -- see the same note on "ob".
        self._log(f"Option collector PID {proc.pid} started ({code})")
        threading.Thread(target=self._tail_opt_proc,
                         args=(proc, code), daemon=True).start()

    def _tail_opt_proc(self, proc=None, code: str = ""):
        """Tail ONE collector process. See _tail_opt_reconcile on `proc`."""
        if proc is None:
            proc = next(iter(self._opt_procs.values()), None)
        if proc is None or proc.stdout is None:
            return
        tag = f"opt {code}" if code else "opt"
        try:
            for line in proc.stdout:
                # self.after(0, ...), never self._log() directly: _log writes
                # into a Tk text widget, and Tk is not thread-safe. The other
                # two tail threads marshal for this reason; this one did not,
                # and the `except` below would have swallowed the resulting
                # "main thread is not in main loop" -- so [opt] output would
                # simply stop part-way through a session, with nothing said.
                #
                # That output is the entire point of the first live session:
                # DATA RECEIVED, "telemetry: subscribed N of 200", the greeks
                # lag. Losing it silently means running the session and not
                # knowing whether it worked.
                self.after(0, self._log, f"[{tag}] {line.rstrip()}")
        except Exception:                                        # noqa: BLE001
            pass

    def _tail_opt_reconcile(self, proc=None, code: str = ""):
        """Tail ONE reconcile process.

        `proc` is a parameter because reading it off `self` is a race that
        is certain, not merely possible: start two reconciles in the same
        tick and both threads read the second one, so the first symbol's
        output disappears completely. It defaults to the attribute so the
        single-process call site keeps working.
        """
        proc = proc if proc is not None else self._opt_reconcile_proc
        if proc is None or proc.stdout is None:
            return
        tag = f"opt-reconcile {code}" if code else "opt-reconcile"
        try:
            for line in proc.stdout:
                self.after(0, self._log, f"[{tag}] {line.rstrip()}")
        except Exception:                                        # noqa: BLE001
            pass

    def _kill_opt(self, codes=None):
        """Stop the named collectors, or all of them, reaching their cleanup.

        terminate() is TerminateProcess on Windows: no handler, no `finally`,
        so the collector's unsubscribe, reconcile, prune and WAL checkpoint
        would all be skipped. CTRL_BREAK_EVENT does arrive -- verified under
        both a visible console and the hidden one launch_scheduler.vbs
        creates -- and the collector registers SIGBREAK for it.

        The fallback stays: a stop that hangs is worse than a stop that
        skips its cleanup, and the 16:50 reconcile runs as its own process
        either way.
        """
        want = list(codes) if codes is not None else list(self._opt_procs)
        procs = [(c, self._opt_procs.pop(c))
                 for c in want if c in self._opt_procs]
        procs = [(c, p) for c, p in procs if p.poll() is None]
        if not procs:
            return

        # Signals first, waits after, against ONE deadline. Waiting for each
        # child in turn cost up to 20 seconds EACH, all of it on the Tk
        # thread -- two symbols froze the window for forty seconds, and the
        # children were already shutting down in parallel the whole time.
        for code, proc in procs:
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            except Exception as exc:                             # noqa: BLE001
                self._log(f"Option collector ({code}): CTRL_BREAK failed "
                          f"({exc})")

        deadline = time_mod.monotonic() + _OPT_STOP_GRACE_S
        stubborn = []
        for code, proc in procs:
            try:
                proc.wait(timeout=max(0.1, deadline - time_mod.monotonic()))
                self._log(f"Option collector ({code}) stopped cleanly")
            except Exception:                                    # noqa: BLE001
                stubborn.append((code, proc))

        for code, proc in stubborn:
            self._log(f"Option collector ({code}) did not stop on CTRL_BREAK "
                      f"— terminating; its cleanup will be skipped")
            for step in (proc.terminate, proc.kill):
                try:
                    step()
                    proc.wait(timeout=5)
                    break
                except Exception:                                # noqa: BLE001
                    continue

    def _launch_collector(self):
        """Start both collectors. Kept for the callers that want both."""
        self._launch_tick()
        self._launch_ob()

    def _kill_collector(self):
        for attr, label in [("_proc", "Collector"), ("_ob_proc", "OB collector")]:
            proc = getattr(self, attr)
            if proc is None:
                continue
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                self._log(f"{label} PID {proc.pid} stopped")
            setattr(self, attr, None)

    def _tail_proc(self):
        """Read collector stdout in a background thread and forward to the log."""
        proc = self._proc
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                self.after(0, self._log, f"  [collector] {line}")
        self.after(0, self._log, "  [collector] process exited")

    def _tail_ob_proc(self):
        proc = self._ob_proc
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                self.after(0, self._log, f"  [ob_collector] {line}")
        self.after(0, self._log, "  [ob_collector] process exited")

    # ── Remote backup ─────────────────────────────────────────────────────────

    @staticmethod
    def _cron_field_match(field: str, value: int) -> bool:
        """Check if a cron field ('1-5', '20', '*', '*/6', '0,6,12') matches.

        Step syntax is here because leaving it out is a silent trap: a job
        configured '5 */6 * * *' never fired and logged a ValueError once a
        second for twenty hours, because int('*/6') raises and the dedup that
        would have quietened it sits after the match.
        """
        if field == "*":
            return True
        for part in field.split(","):
            step = 1
            if "/" in part:
                part, step_s = part.split("/", 1)
                step = int(step_s)
                if step <= 0:
                    continue
            if part == "*":
                if value % step == 0:
                    return True
                continue
            if "-" in part:
                lo_s, hi_s = part.split("-", 1)
                lo, hi = int(lo_s), int(hi_s)
                if lo <= value <= hi and (value - lo) % step == 0:
                    return True
            elif int(part) == value:
                return True
        return False

    def _check_backup_cron(self, et: datetime):
        """Fire a backup if the current ET time matches the configured cron."""
        if not self.backup_enabled_var.get():
            return
        cron = self.backup_cron_var.get().strip()
        if not cron:
            return
        parts = cron.split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            # isoweekday: Mon=1..Sun=7; cron dow: 0=Sun..6=Sat
            cron_dow = et.isoweekday() % 7  # Mon=1..Sat=6, Sun=0
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            if cur_min == self._last_backup_minute:
                return
            self._last_backup_minute = cur_min
            self._log(f"[backup] Cron matched ({cron}) — starting backup")
            threading.Thread(target=self._run_backup, daemon=True).start()
        except Exception as exc:
            self._log(f"[backup] Cron parse error: {exc}")

    def _check_option_reconcile_cron(self, et: datetime):
        """Reconcile the option tape after the close, as its own process.

        Deliberately independent of self._opt_procs. The failure this check
        exists to catch is a collector that died, was killed, or never
        started -- making it conditional on a live collector would switch it
        off in exactly those cases.

        --session is passed explicitly rather than defaulted to "today ET":
        a run delayed past midnight would otherwise ask about the wrong day
        and get back "NOT COMPARABLE", which reads like a finding.
        """
        cfg = self.cfg.get("option_window", self._DEFAULT_OPTION)
        if not cfg.get("enabled", False):
            return
        # A cron's dow field knows about weekends and nothing else, so this
        # fired at 16:50 on a full closure and asked the collector to
        # reconcile a day that never happened. The answer is not a wrong
        # number -- subscribed_on comes back empty and the run exits 5 with
        # "was the collector running that day?" -- but it is still a false
        # alarm, and it spends the credibility of the one check that can
        # catch real under-collection.
        if not is_trading_day(et.date()):
            return
        cron = str(cfg.get("reconcile_cron", "")).strip()
        parts = cron.split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            cron_dow = et.isoweekday() % 7
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            script = pathlib.Path(__file__).parent / "option_tick_collector.py"
            codes = self._option_codes(cfg)
            # Claimed per SYMBOL and per DAY, not per minute. The minute
            # claim ran before the loop, so a symbol whose Popen raised was
            # never retried -- the cron matches one minute a day, and the
            # minute was already spent. Now a launched symbol is recorded
            # and skipped while a failed one is attempted again on the next
            # tick, which is still inside the matching minute.
            day, done = self._opt_reconciled_on
            if day != et.date():
                day, done = et.date(), set()
                self._opt_reconciled_on = (day, done)
            pending = [c for c in codes if c not in done]
            if not pending:
                # Everything already launched this day. Without this the
                # "cron matched" line below would print once a second for
                # the rest of the matching minute.
                return
            self._last_opt_reconcile_minute = cur_min
            self._log(f"[opt] Reconcile cron matched ({cron}) for "
                      f"{', '.join(pending)}")
            for code in pending:
                cmd = [sys.executable, str(script),
                       "--code", code,
                       "--reconcile-only",
                       "--session", et.strftime("%Y-%m-%d")]
                # Each symbol gets its own try. The enclosing one catches
                # everything and this loop sits inside it, so one failing
                # Popen used to abandon every later symbol -- and because
                # the minute is claimed BEFORE the loop and the cron
                # matches one minute a day, those symbols went unreconciled
                # for the whole session rather than being retried.
                #
                # Each process is handed to its own tail thread. The
                # attribute keeps only the last, which is why the thread
                # must not read it: N reconciles in one tick left every
                # thread tailing the Nth, and the earlier symbols' coverage
                # ratio -- the whole output of this run -- disappeared.
                try:
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1,
                        env={**os.environ, "PYTHONUNBUFFERED": "1"})
                    self._opt_reconcile_proc = proc
                    # Recorded only once Popen RETURNED. Recording before
                    # the call is what the minute claim did.
                    done.add(code)
                    threading.Thread(target=self._tail_opt_reconcile,
                                     args=(proc, code), daemon=True).start()
                except Exception as exc:                     # noqa: BLE001
                    self._log(f"[opt-reconcile {code}] failed to start: "
                              f"{exc} — the other symbols still run")
                    continue
        except Exception as exc:                                 # noqa: BLE001
            self._log(f"[opt] Reconcile cron error: {exc}")

    def _check_classify_cron(self, et: datetime):
        """Fire the off-exchange classifier if ET matches its cron."""
        cfg = self.cfg.get("tick_classify", self._DEFAULT_CLASSIFY)
        parts = str(cfg.get("cron", "")).split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            cron_dow = et.isoweekday() % 7
            # Claim the minute BEFORE matching: a cron the parser chokes on
            # otherwise raises once per tick, i.e. once a second.
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            if cur_min == self._last_classify_minute:
                return
            self._last_classify_minute = cur_min        # claimed whether it matches or not
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            threading.Thread(target=self._run_classify, daemon=True).start()
        except Exception as exc:
            self._log(f"[classify] Cron parse error: {exc}")

    def _run_classify(self):
        """Run scripts/classify_ticks.py for each collected target.

        A subprocess rather than an import: it opens its own database handles
        and a long pass should not sit inside the UI process. One at a time --
        the previous run is left alone if it is still going, since a slow day
        is slow for every target.
        """
        if self._classify_proc is not None and self._classify_proc.poll() is None:
            self._log("[classify] previous run still going, skipping")
            return
        cfg = self.cfg.get("tick_classify", self._DEFAULT_CLASSIFY)
        days = int(cfg.get("days", 3) or 3)
        root = pathlib.Path(__file__).parent.parent
        script = root / "scripts" / "classify_ticks.py"
        for code in self.cfg.get("targets", []):
            cmd = [sys.executable, str(script), "--code", code,
                   "--days", str(days)]
            self._log(f"[classify] {code} ({days}d) …")
            try:
                self._classify_proc = subprocess.Popen(
                    cmd, cwd=str(root), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                out, _ = self._classify_proc.communicate(timeout=1800)
                rc = self._classify_proc.returncode
                lines = [ln for ln in (out or "").splitlines() if ln.strip()]
                # A crash used to read like a successful run: the last three
                # lines of a traceback went out at the same level as the last
                # three lines of a table. It died two nights running and the
                # only symptom was the viewer's OffEx line being flat.
                if rc != 0:
                    self._log(f"[classify] {code} FAILED (exit {rc}) -- "
                              f"db/tick_mid.db was not updated")
                    for ln in lines[-8:]:
                        self._log(f"[classify]   {ln}")
                else:
                    for ln in lines[-3:]:
                        self._log(f"[classify] {ln}")
            except Exception as exc:
                self._log(f"[classify] {code} failed: {exc}")
        self._classify_proc = None

    def _check_ladder_cron(self, et: datetime):
        """Fire the order book ladder archive if ET matches its cron."""
        cfg = self.cfg.get("book_ladder", self._DEFAULT_LADDER)
        parts = str(cfg.get("cron", "")).split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            cron_dow = et.isoweekday() % 7
            # Claim the minute BEFORE matching: a cron the parser chokes on
            # otherwise raises once per tick, i.e. once a second.
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            if cur_min == self._last_ladder_minute:
                return
            self._last_ladder_minute = cur_min        # claimed whether it matches or not
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            threading.Thread(target=self._run_ladder, daemon=True).start()
        except Exception as exc:
            self._log(f"[ladder] Cron parse error: {exc}")

    def _run_ladder(self):
        """Archive the per-second order book ladder for each collected target.

        A subprocess, for the same reasons as the classifier: its own database
        handles, and a multi-million-row pass has no business inside the UI
        thread. One at a time -- a run still going is left alone rather than
        doubled up, since both would read the same snapshots and write the
        same parquet.
        """
        if self._ladder_proc is not None and self._ladder_proc.poll() is None:
            self._log("[ladder] previous run still going, skipping")
            return
        cfg = self.cfg.get("book_ladder", self._DEFAULT_LADDER)
        days = int(cfg.get("days", 2) or 2)
        root = pathlib.Path(__file__).parent.parent
        codes = list(self.cfg.get("targets", []))
        if not codes:
            return
        cmd = [sys.executable, "-m", "feeds.book_ladder",
               "--codes", *codes, "--days", str(days)]
        self._log(f"[ladder] {len(codes)} target(s), {days}d …")
        try:
            self._ladder_proc = subprocess.Popen(
                cmd, cwd=str(root), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out, _ = self._ladder_proc.communicate(timeout=3600)
            rc = self._ladder_proc.returncode
            lines = [ln for ln in (out or "").splitlines() if ln.strip()]
            # Same failure mode the classifier hit: a traceback's last lines
            # read exactly like a successful summary. Say which it was.
            if rc != 0:
                self._log(f"[ladder] FAILED (exit {rc}) -- "
                          f"db/cache/book_ladder was not updated")
                for ln in lines[-8:]:
                    self._log(f"[ladder]   {ln}")
            else:
                for ln in lines[-3:]:
                    self._log(f"[ladder] {ln}")
        except Exception as exc:
            self._log(f"[ladder] failed: {exc}")
        self._ladder_proc = None

    def _check_holdout_cron(self, et: datetime):
        """Fire the bottom-study holdout append if ET matches its cron."""
        cfg = self.cfg.get("bottom_holdout", self._DEFAULT_HOLDOUT)
        parts = str(cfg.get("cron", "")).split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            cron_dow = et.isoweekday() % 7
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            if cur_min == self._last_holdout_minute:
                return
            self._last_holdout_minute = cur_min
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            threading.Thread(target=self._run_holdout, daemon=True).start()
        except Exception as exc:
            self._log(f"[holdout] Cron parse error: {exc}")

    def _run_holdout(self):
        """Append the session's bottom events to the study holdout.

        Append-only and never rebuilt, so this logs how many events went in
        and nothing about how they turned out: a holdout checked as it fills
        is not a holdout. Reading it is a deliberate act, months from now.
        """
        if self._holdout_proc is not None and self._holdout_proc.poll() is None:
            self._log("[holdout] previous run still going, skipping")
            return
        cfg = self.cfg.get("bottom_holdout", self._DEFAULT_HOLDOUT)
        days = int(cfg.get("days", 3) or 3)
        root = pathlib.Path(__file__).parent.parent
        codes = list(self.cfg.get("targets", []))
        if not codes:
            return
        cmd = [sys.executable, "-m", "strategy.bottom_holdout",
               "--codes", *codes, "--days", str(days)]
        self._log(f"[holdout] {len(codes)} target(s), {days}d …")
        try:
            self._holdout_proc = subprocess.Popen(
                cmd, cwd=str(root), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out, _ = self._holdout_proc.communicate(timeout=1800)
            rc = self._holdout_proc.returncode
            lines = [ln for ln in (out or "").splitlines() if ln.strip()]
            if rc != 0:
                self._log(f"[holdout] FAILED (exit {rc}) -- "
                          f"db/cache/bottom_holdout was not updated")
                for ln in lines[-8:]:
                    self._log(f"[holdout]   {ln}")
            else:
                for ln in lines[-3:]:
                    self._log(f"[holdout] {ln}")
        except Exception as exc:
            self._log(f"[holdout] failed: {exc}")
        self._holdout_proc = None

    def _check_drill_cron(self, et: datetime):
        """Fire the daily drill-question append if ET matches its cron."""
        cfg = self.cfg.get("drill", self._DEFAULT_DRILL)
        parts = str(cfg.get("cron", "")).split()
        if len(parts) != 5:
            return
        try:
            m_f, h_f, _, _, dow_f = parts
            cron_dow = et.isoweekday() % 7
            cur_min = (et.year, et.month, et.day, et.hour, et.minute)
            if cur_min == self._last_drill_minute:
                return
            self._last_drill_minute = cur_min
            if not (self._cron_field_match(m_f, et.minute) and
                    self._cron_field_match(h_f, et.hour) and
                    self._cron_field_match(dow_f, cron_dow)):
                return
            day = et.strftime("%Y-%m-%d")
            threading.Thread(target=self._run_drill, args=(day,),
                             daemon=True).start()
        except Exception as exc:
            self._log(f"[drill] Cron parse error: {exc}")

    def _run_drill(self, day: str):
        """Append the session dated `day` (ET) to the drill question sets.

        Both confirm settings are generated, one process after the other
        rather than at once: each opens the kline cache, and two writers on
        one DuckDB file block each other.

        `day` comes from ET, not the machine clock, so a box running on
        another timezone still asks for the session that just closed.
        """
        if self._drill_proc is not None and self._drill_proc.poll() is None:
            self._log("[drill] previous run still going, skipping")
            return
        cfg = self.cfg.get("drill", self._DEFAULT_DRILL)
        keep = int(cfg.get("keep", 600) or 600)
        root = pathlib.Path(__file__).parent.parent
        out_dir = root / "strategy" / "drill"
        for conf in (1, 0):
            out = out_dir / f"questions_c{conf}.js"
            # --append derives the real start from the newest day on file, so
            # --start only matters for a set that does not exist yet.
            cmd = [sys.executable, "-m", "strategy.drill_gen",
                   "--start", day, "--end", day,
                   "--confirm", str(conf), "--keep", str(keep),
                   "--append", "--out", str(out)]
            try:
                self._drill_proc = subprocess.Popen(
                    cmd, cwd=str(root), stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                out_txt, _ = self._drill_proc.communicate(timeout=1800)
                rc = self._drill_proc.returncode
                lines = [ln for ln in (out_txt or "").splitlines() if ln.strip()]
                if rc != 0:
                    self._log(f"[drill] c{conf} FAILED (exit {rc}) -- "
                              f"questions_c{conf}.js was not updated")
                    for ln in lines[-6:]:
                        self._log(f"[drill]   {ln}")
                else:
                    for ln in lines[-2:]:
                        self._log(f"[drill] c{conf}: {ln}")
            except Exception as exc:
                self._log(f"[drill] c{conf} failed: {exc}")
            self._drill_proc = None

    def _run_backup(self):
        """Upload tick and order-book DBs to S3 via aws s3 cp."""
        # Read directly from UI vars so Backup Now works without Save Config first
        s3_dest  = self.backup_s3_var.get().strip().rstrip("/")
        profile  = self.backup_profile_var.get().strip()
        endpoint = self.backup_endpoint_var.get().strip()
        if not s3_dest:
            self.after(0, self._log, "[backup] No S3 path configured — skip")
            return
        rb   = self.cfg.get("remote_backup", {})
        root = pathlib.Path(__file__).parent.parent

        files = [
            ("tick_db",       rb.get("tick_db",       "db/ticks.db")),
            ("order_book_db", rb.get("order_book_db", "db/order_book.db")),
        ]
        any_ok = False
        for _key, rel in files:
            src = (root / rel).resolve()
            if not src.exists():
                self.after(0, self._log, f"[backup] Skip {rel} — not found")
                continue
            dst = f"{s3_dest}/{src.name}"
            # sync: skip if S3 already has the same size+mtime
            cmd = ["aws", "s3", "sync", str(src.parent), f"{s3_dest}/",
                   "--exclude", "*", "--include", src.name]
            if profile and profile.lower() != "default":
                cmd += ["--profile", profile]
            if endpoint:
                cmd += ["--endpoint-url", endpoint]
            sz_mb = src.stat().st_size / 1_048_576
            self.after(0, self._log,
                       f"[backup] Syncing {src.name} ({sz_mb:.1f} MB) → {dst}")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                )
                # Kill after 600 s
                def _kill(p=proc, n=src.name):
                    if p.poll() is None:
                        p.kill()
                        self.after(0, self._log, f"[backup] ✗ {n}: timeout (>600 s)")
                timer = threading.Timer(600, _kill)
                timer.start()
                try:
                    for line in proc.stdout:
                        line = line.rstrip()
                        if line:
                            self.after(0, self._log, f"[backup]   {line}")
                    proc.wait()
                finally:
                    timer.cancel()
                if proc.returncode == 0:
                    self.after(0, self._log, f"[backup] ✓ {src.name}")
                    any_ok = True
                elif proc.returncode is not None:
                    self.after(0, self._log,
                               f"[backup] ✗ {src.name}: exit code {proc.returncode}")
            except FileNotFoundError:
                self.after(0, self._log,
                           "[backup] ✗ 'aws' CLI not found — install AWS CLI to enable backups")
                return
            except Exception as exc:
                self.after(0, self._log, f"[backup] ✗ {src.name}: {exc}")

        if any_ok:
            self.after(0, self._log, "[backup] Done.")

    # ── Scheduler control ─────────────────────────────────────────────────────

    def _start_scheduler(self):
        self._save_config()
        self._collector_running = True
        self.run_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL)
        # Say which build this is. "I restarted it but cannot tell whether it
        # picked up the fix" is otherwise answerable only by comparing the
        # process start time against the file's mtime from outside.
        try:
            root = pathlib.Path(__file__).parent.parent
            ver = (root / "VERSION").read_text(encoding="utf-8").strip()
            src = datetime.fromtimestamp(
                pathlib.Path(__file__).stat().st_mtime)
            self._log(f"Scheduler started.  v{ver}, "
                      f"scheduler.py {src:%Y-%m-%d %H:%M:%S}. "
                      f"Watching session boundaries...")
        except Exception:
            self._log("Scheduler started.  Watching session boundaries...")
        if self._tray:
            self._tray.icon = self._make_tray_image(active=True)
        for name in SESSION_ORDER:
            setattr(self, f"_prev_{name}", None)
        # immediately evaluate current sessions instead of waiting for next _tick
        self._check_session_transitions(et_now())

    def _stop_scheduler(self):
        self._collector_running = False
        self._kill_collector()
        self.run_btn.config(state=tk.NORMAL)
        self.stop_btn.config(state=tk.DISABLED)
        self._log("Scheduler stopped.")
        if self._tray:
            self._tray.icon = self._make_tray_image(active=False)

    # ── Windows startup registration ──────────────────────────────────────────

    _WIN_REG_KEY  = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _WIN_REG_NAME = "MoomooScheduler"

    def _win_startup_registered(self) -> bool:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._WIN_REG_KEY) as k:
                winreg.QueryValueEx(k, self._WIN_REG_NAME)
            return True
        except Exception:
            return False

    def _win_startup_label(self) -> str:
        return ("☑ Remove from Windows Startup"
                if self._win_startup_registered()
                else "☐ Add to Windows Startup")

    def _toggle_win_startup(self) -> None:
        try:
            import winreg
            if self._win_startup_registered():
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._WIN_REG_KEY,
                                    access=winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, self._WIN_REG_NAME)
                self._log("Removed from Windows startup.")
            else:
                # Use pythonw.exe (no console) from the current venv
                pythonw = pathlib.Path(sys.executable).parent / "pythonw.exe"
                if not pythonw.exists():
                    pythonw = pathlib.Path(sys.executable)
                script = pathlib.Path(__file__).resolve()
                cmd = f'"{pythonw}" "{script}"'
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._WIN_REG_KEY,
                                    access=winreg.KEY_SET_VALUE) as k:
                    winreg.SetValueEx(k, self._WIN_REG_NAME, 0, winreg.REG_SZ, cmd)
                self._log(f"Registered Windows startup: {cmd}")
        except Exception as exc:
            self._log(f"Windows startup toggle failed: {exc}")
        self._win_startup_btn.config(text=self._win_startup_label())

    def _open_stock_picker(self):
        StockPickerDialog(self)

    # ── System tray ───────────────────────────────────────────────────────────

    def _make_tray_image(self, active: bool = False) -> Image.Image:
        img  = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        fill = "#ef5350" if active else "#888888"
        draw.ellipse([6, 6, 58, 58], fill=fill, outline="#ffffff", width=2)
        return img

    def _setup_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Show", self._tray_show, default=True),
            pystray.MenuItem("Exit", self._tray_exit),
        )
        self._tray = pystray.Icon(
            "scheduler", self._make_tray_image(), "Market Scheduler", menu
        )
        threading.Thread(target=self._tray.run, daemon=True).start()

    def _tray_show(self, icon=None, item=None):
        self.after(0, self._do_show)

    def _do_show(self):
        self.deiconify()
        self.lift()
        self.focus_force()

    def _tray_exit(self, icon=None, item=None):
        self.after(0, self._quit_app)

    def _quit_app(self):
        if self._tray:
            self._tray.stop()
        if self._tick_job:
            self.after_cancel(self._tick_job)
        self._kill_collector()
        # The option collector was left to the job object, which hard-kills
        # it -- skipping CTRL_BREAK and therefore skipping unsubscribe, so
        # 200 contracts stay booked against the account quota until OpenD
        # notices the socket is gone. _kill_opt is the path that reaches
        # its cleanup.
        self._kill_opt()
        self.destroy()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _log(self, msg: str):
        ts   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{ts}  {msg}\n"
        # GUI panel
        self.log_text.config(state=tk.NORMAL)
        self.log_text.insert(tk.END, line)
        self.log_text.see(tk.END)
        self.log_text.config(state=tk.DISABLED)
        # File log
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

    def _on_close(self):
        """Minimize to tray instead of quitting."""
        self.withdraw()
        if self._tray:
            self._tray.icon = self._make_tray_image(active=self._collector_running)


def main(argv=None):  # argv accepted for uniform main.py dispatch, not used
    # The SDK installs a rotating handler on one hard-coded log path,
    # shared by every process of ours. Once that file is a day old the
    # rollover fails (another process holds it) and logging prints a
    # traceback from the SDK's single push-callback thread -- measured
    # at 6.6 s, long enough to drop K-line pushes and tear a hole in
    # the live chart. Detach it before any context is opened.
    quiet_sdk_file_log()
    patch_close_reason()
    app = SchedulerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
