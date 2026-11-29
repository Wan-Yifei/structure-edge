"""Contract caps are LOCAL. The account rations chains, and only chains.

This module used to open "two underlyings are two claims on ONE
account-wide subscription quota", and divided a 200-CONTRACT budget
between collectors. That premise was false, and these tests held it in
place for a month by asserting the arithmetic of a quota that does not
exist.

What the account actually rations, in the vendor's own words: 每条期权链
（同一到期日多只期权，包含组合期权）订阅一个类型即占用 1 个期权订阅额度，
取消订阅会释放占用的额度。One underlying plus one expiry, every strike and
both sides, costs 1. The account's own figure is 200 of those, and
52 telemetry reads over THREE sessions confirm it on this account
(2026-11-24 subscribed 200 contracts over 6 chains but recorded no
telemetry at all, so it is not one of them):
contracts sat at 200 while the reading moved 6 -> 11 -> 12 with the chain
count. A contract-denominated quota would have read 200 every time.

So three underlyings at _MAX_CHAINS=8 spend 24 of 200, and there is no pot
to divide. A per-underlying contract cap still exists, because tape rate,
the greeks sweep and disk all scale with contracts held and a full QQQ
0DTE chain alone is 303 -- but it is OURS, and the caps do not have to add
up to anything.

What each case is about:

  * a MAP is taken at face value. No proportional clamp: scaling QQQ down
    to fit a budget that was never real is the bug this half now guards.
  * a code with no share of its own gets the DEFAULT, not the leftover of
    a budget. "Leftover" is only meaningful when something is shared.
  * a NUMBER still means a total to divide, never "this many each" -- that
    spelling is for someone bounding the whole process group on purpose,
    so it is still clamped, and said out loud.
  * the chain budget is the real one, and the warning fires on chains.
  * one underlying alone is unchanged.
  * the launcher must actually pass them. A helper that computes a correct
    cap while the launcher passes none is the classic shape of this bug.

Caps only make the CONFIG add up. What was actually taken is read back by
the collector's verify_subscription immediately after it subscribes -- see
tests/analysis/test_option_telemetry.py.
"""
from __future__ import annotations

import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

import analysis.scheduler as sched                               # noqa: E402
from analysis.scheduler import SchedulerApp                      # noqa: E402

_quotas = SchedulerApp._option_quotas
_pct = SchedulerApp._option_pct
_chains = SchedulerApp._warn_chain_budget
PER_CODE = sched._OPT_CONTRACTS_PER_CODE
CHAIN_QUOTA = sched._OPT_CHAIN_QUOTA
MAX_CHAINS = sched._OPT_MAX_CHAINS
PAIR = ["US.SOXL", "US.QQQ"]
TRIO = ["US.SOXL", "US.QQQ", "US.SPY"]


class TestAMapIsTakenAtFaceValue:
    """The half that was backwards. Nothing is divided, nothing is scaled."""

    def test_a_third_underlying_does_not_shrink_the_other_two(self):
        """The regression this whole change exists for.

        Under the old model {SOXL 60, QQQ 140, SPY 140} summed to 340
        against a fictional 200 and every code was scaled down -- adding a
        name the user asked for silently cut the name they trade.
        """
        got = _quotas({"quota": {"US.SOXL": 60, "US.QQQ": 140,
                                 "US.SPY": 140}}, TRIO)
        assert got == {"US.SOXL": 60, "US.QQQ": 140, "US.SPY": 140}

    def test_no_warning_is_logged_for_a_map_that_sums_past_the_old_budget(
            self, caplog):
        with caplog.at_level("WARNING"):
            _quotas({"quota": {"US.SOXL": 200, "US.QQQ": 200}}, PAIR)
        assert not [r for r in caplog.records if "scaling" in str(r.msg)], (
            "a map was clamped against a budget that does not exist")

    @pytest.mark.parametrize("n", [1, 2, 3, 5])
    def test_every_code_gets_the_default_when_nothing_is_configured(self, n):
        codes = [f"US.SYM{i}" for i in range(n)]
        got = _quotas({}, codes)
        assert got == {c: PER_CODE for c in codes}

    def test_the_configured_pair_is_unchanged(self):
        """The shares actually in config/schedule.json."""
        got = _quotas({"quota": {"US.SOXL": 60, "US.QQQ": 140}}, PAIR)
        assert got == {"US.SOXL": 60, "US.QQQ": 140}


class TestANumberIsTheBudgetNotTheShare:

    def test_a_scalar_divides_rather_than_repeating(self):
        got = _quotas({"quota": 180}, PAIR)
        assert sum(got.values()) <= 180, (
            f"{got}: a scalar quota was read as 'this many EACH', which is "
            "the misreading the two spellings exist to prevent")
        assert got == {"US.SOXL": 90, "US.QQQ": 90}

    def test_a_scalar_replaces_the_collectors_own_figure(self):
        assert _quotas({"quota": 50}, ["US.SOXL"]) == {"US.SOXL": 50}

    def test_junk_falls_back_to_the_default_per_code(self):
        assert _quotas({"quota": "lots"}, PAIR) == {c: PER_CODE for c in PAIR}


class TestAMissingShareTakesTheDefault:

    def test_the_named_code_keeps_its_number(self):
        got = _quotas({"quota": {"US.QQQ": 140}}, PAIR)
        assert got["US.QQQ"] == 140
        assert got["US.SOXL"] == PER_CODE, (
            "an unnamed code was given the LEFTOVER of a budget; there is "
            "no budget, so it must get the same default it would get alone")

    def test_two_unnamed_codes_each_get_the_default(self):
        got = _quotas({"quota": {"US.SOXL": 100}}, TRIO)
        assert got["US.SOXL"] == 100
        assert got["US.QQQ"] == got["US.SPY"] == PER_CODE

    def test_a_code_not_in_the_list_does_not_take_a_share(self):
        """A leftover entry from a symbol that was dropped from `codes`."""
        got = _quotas({"quota": {"US.TSLA": 150}}, ["US.SOXL"])
        assert got == {"US.SOXL": PER_CODE}


class TestANumberIsDividedAndNeverExceeded:
    """There is no clamp, and these say why none is needed.

    The clamp that used to sit here was dead: dividing a total evenly can
    never exceed it. The one input that overran -- a budget smaller than
    the number of codes -- is the case the clamp could not fix either, so
    the WARNING is the product there, not the arithmetic.
    """

    @pytest.mark.parametrize("budget", [1, 2, 59, 100, 150, 199, 200, 401])
    @pytest.mark.parametrize("n", [1, 2, 3, 5])
    def test_the_sum_never_exceeds_the_number_asked_for(self, budget, n):
        codes = [f"US.SYM{i}" for i in range(n)]
        got = _quotas({"quota": budget}, codes)
        assert all(v > 0 for v in got.values()), (
            "a collector with no contracts runs all day and stores nothing")
        if budget >= n:
            assert sum(got.values()) <= budget, got

    def test_a_budget_smaller_than_the_code_count_is_said_out_loud(self,
                                                                   caplog):
        """The only input the old clamp fired on, and it changed nothing.
        One contract each is not something to fix silently."""
        with caplog.at_level("WARNING"):
            got = _quotas({"quota": 2}, TRIO)
        assert got == {c: 1 for c in TRIO}
        text = " ".join(str(r.msg) % r.args if r.args else str(r.msg)
                        for r in caplog.records)
        assert "giving each 1" in text, text


class TestTheChainBudgetIsTheRealOne:
    """What the account actually rations. Nothing here is near binding."""

    def test_three_underlyings_are_nowhere_near_the_chain_quota(self, caplog):
        with caplog.at_level("WARNING"):
            worst = _chains(TRIO)
        assert worst == 3 * MAX_CHAINS
        assert worst < CHAIN_QUOTA, (
            f"{worst} chains against {CHAIN_QUOTA} -- if this ever fails, "
            "the config outgrew the account's real limit")
        assert not caplog.records, (
            "three underlyings warned about a quota they use 12% of")

    def test_it_warns_when_the_chain_quota_really_would_be_passed(self,
                                                                  caplog):
        many = [f"US.SYM{i}" for i in range(CHAIN_QUOTA // MAX_CHAINS + 1)]
        with caplog.at_level("WARNING"):
            _chains(many)
        text = " ".join(str(r.msg) % r.args if r.args else str(r.msg)
                        for r in caplog.records)
        assert "CHAIN" in text, text

    def test_the_warning_counts_chains_not_contracts(self, caplog):
        """The whole point. 25 codes x 8 expiries is 200 chains, which is
        at the limit, while their contract caps sum to 5,000 -- a number
        that would have screamed under the old model and means nothing."""
        codes = [f"US.SYM{i}" for i in range(25)]
        assert _chains(codes) == 200
        assert sum(_quotas({}, codes).values()) == 25 * PER_CODE


class TestOneUnderlyingIsUnchanged:

    def test_it_still_gets_the_default(self):
        assert _quotas({}, ["US.SOXL"]) == {"US.SOXL": PER_CODE}

    def test_even_with_an_empty_map(self):
        assert _quotas({"quota": {}}, ["US.SOXL"]) == {"US.SOXL": PER_CODE}


class TestThePreFilterIsPerCode:

    def test_a_map_is_applied_per_code(self):
        got = _pct({"pct": {"US.SOXL": 80.0, "US.QQQ": 15.0}}, PAIR)
        assert got == {"US.SOXL": 80.0, "US.QQQ": 15.0}

    def test_a_number_still_applies_to_every_code(self):
        assert _pct({"pct": 30.0}, PAIR) == {"US.SOXL": 30.0, "US.QQQ": 30.0}

    def test_a_code_missing_from_the_map_gets_the_wide_default(self):
        """Wide, not narrow. Selection is centred on last_price -- the
        previous REGULAR close -- and SOXL has opened 24% away from it, so
        an unconfigured code guessing narrow would collect the wrong
        strikes all session."""
        assert _pct({"pct": {"US.QQQ": 15.0}}, PAIR)["US.SOXL"] == 80.0

    def test_no_pct_at_all_is_the_old_behaviour(self):
        assert _pct({}, PAIR) == {"US.SOXL": 80.0, "US.QQQ": 80.0}


class TestTheLauncherActuallyPassesThem:
    """Arithmetic nobody puts on the command line changes nothing.

    _launch_opt is driven directly with a stub, because the thing under test
    is the argv it builds -- not Popen, not the thread, not the panel.
    """

    def _argv(self, monkeypatch, cfg, code):
        seen: dict = {}

        class _Proc:
            pid = 4321

            def poll(self):
                return None

        def _popen(cmd, **kw):
            seen["cmd"] = cmd
            return _Proc()

        monkeypatch.setattr(sched.subprocess, "Popen", _popen)
        monkeypatch.setattr(sched, "_kill_with_me", lambda pid: None)
        monkeypatch.setattr(sched.threading, "Thread",
                            lambda *a, **kw: types.SimpleNamespace(
                                start=lambda: None))
        stub = types.SimpleNamespace(
            cfg={"option_window": cfg},
            _DEFAULT_OPTION=SchedulerApp._DEFAULT_OPTION,
            _opt_procs={},
            _launched_at={},
            _option_codes=SchedulerApp._option_codes,
            _option_quotas=SchedulerApp._option_quotas,
            _option_pct=SchedulerApp._option_pct,
            # RECORDED, not just present. An unread attribute on a
            # SimpleNamespace raises nothing, so merely listing the real
            # method here proves only that the name exists WHEN it is
            # called -- deleting the call from _launch_opt kept all 30
            # tests green. The calls are captured so a test can assert
            # both that it happened and what it was given.
            _warn_chain_budget=lambda codes: seen.setdefault(
                "chains", []).append(list(codes)),
            _log=lambda msg: None,
            _tail_opt_proc=lambda *a, **kw: None,
        )
        SchedulerApp._launch_opt(stub, code)
        self.seen = seen
        return seen.get("cmd")

    CFG = {"enabled": True, "codes": PAIR,
           "pct": {"US.SOXL": 80.0, "US.QQQ": 15.0},
           "quota": {"US.SOXL": 140, "US.QQQ": 60}}

    def test_the_quota_reaches_the_command_line(self, monkeypatch):
        argv = self._argv(monkeypatch, self.CFG, "US.QQQ")
        assert argv is not None, "the collector was never launched"
        assert "--quota" in argv, (
            f"no --quota in {argv}: each collector would default to the "
            f"whole account budget, which is the bug")
        assert argv[argv.index("--quota") + 1] == "60"

    def test_each_code_gets_its_own_share(self, monkeypatch):
        soxl = self._argv(monkeypatch, self.CFG, "US.SOXL")
        assert soxl[soxl.index("--quota") + 1] == "140"

    def test_the_pre_filter_is_this_codes_own(self, monkeypatch):
        qqq = self._argv(monkeypatch, self.CFG, "US.QQQ")
        soxl = self._argv(monkeypatch, self.CFG, "US.SOXL")
        assert qqq[qqq.index("--pct") + 1] == "15.0"
        assert soxl[soxl.index("--pct") + 1] == "80.0"

    def test_the_chain_check_runs_on_every_launch(self, monkeypatch):
        """Deleting the call from _launch_opt used to leave all 30 tests
        green -- the chain budget is the only real limit and nothing was
        watching that it was ever consulted."""
        self._argv(monkeypatch, self.CFG, "US.QQQ")
        assert self.seen.get("chains"), (
            "_launch_opt never called _warn_chain_budget")

    def test_the_chain_check_is_given_every_configured_code(self,
                                                            monkeypatch):
        """Not [code]. The chain budget is spent by all the underlyings
        together, so a check that sees only the one being launched would
        read 8 of 200 forever and never fire."""
        self._argv(monkeypatch, self.CFG, "US.QQQ")
        assert self.seen["chains"] == [list(PAIR)], self.seen["chains"]

    def test_an_unconfigured_code_gets_the_default_not_a_half_share(
            self, monkeypatch):
        """This used to assert BUDGET // 2, because two collectors were two
        claims on one pot. They are not: the account rations chains, and
        two underlyings at 8 expiries each spend 16 of 200. Halving a
        contract cap bought nothing and cost half the strikes."""
        cfg = {"enabled": True, "codes": PAIR}      # no explicit shares
        argv = self._argv(monkeypatch, cfg, "US.SOXL")
        assert argv[argv.index("--quota") + 1] == str(PER_CODE)

    def test_a_code_outside_the_config_is_treated_like_any_other(
            self, monkeypatch):
        """_launch_opt is reachable for a code mid-removal from the config.
        Nothing special is owed to it now that caps are independent -- it
        gets the default, and the others keep theirs."""
        cfg = {"enabled": True, "codes": ["US.SOXL"]}
        argv = self._argv(monkeypatch, cfg, "US.QQQ")
        assert int(argv[argv.index("--quota") + 1]) == PER_CODE


class TestThePanelDoesNotClobberTheMaps:
    """The panel writes four fields and merges the rest. A per-code map it
    knew nothing about used to be exactly the kind of thing a save flattened
    back to a default."""

    def test_saving_from_the_panel_keeps_quota_and_pct(self):
        cfg = {"option_window": {
            "enabled": True, "codes": PAIR,
            "pct": {"US.SOXL": 80.0, "US.QQQ": 15.0},
            "quota": {"US.SOXL": 140, "US.QQQ": 60},
            "reconcile_cron": "50 16 * * 1-5"}}
        stub = types.SimpleNamespace(
            cfg=cfg,
            _DEFAULT_OPTION=SchedulerApp._DEFAULT_OPTION,
            opt_enabled_var=types.SimpleNamespace(get=lambda: True),
            opt_code_var=types.SimpleNamespace(
                get=lambda: "US.SOXL, US.QQQ", set=lambda v: None),
            opt_start_var=types.SimpleNamespace(get=lambda: "09:15"),
            opt_end_var=types.SimpleNamespace(get=lambda: "16:25"),
            _option_codes=SchedulerApp._option_codes,
            _log=lambda msg: None,
        )
        out = SchedulerApp._option_config_from_panel(stub)
        assert out["quota"] == {"US.SOXL": 140, "US.QQQ": 60}
        assert out["pct"] == {"US.SOXL": 80.0, "US.QQQ": 15.0}
