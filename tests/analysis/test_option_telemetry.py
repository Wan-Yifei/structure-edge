"""Telemetry must read keys query_subscription actually returns.

There was no test here at all, and that is how a read of a key the SDK does
not return survived: `conn_sub_list` is NOT in the result. The SDK builds a
fresh dict of eight keys and only ITERATES conn_sub_list to derive
`own_used` (open_quote_context.py:1199-1228), so

    conns = sub.get("conn_sub_list") or []

was always empty and the line printed `conns=0(ours 0, others 0)` on every
session regardless of the truth. A constant shaped like a measurement is
worse than no measurement: the figure that would have said "another process
took the quota" said "nobody did", every time.

The fixtures here are built from the SDK's own result shape, not from what
the caller wishes it returned.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from analysis.option_tick_collector import log_telemetry

#: Exactly what OpenQuoteContext.query_subscription puts in its result.
SDK_KEYS = {"total_used", "remain", "option_used_quota", "option_remain_quota",
            "own_used", "own_security_firm", "own_option_used_quota",
            "sub_list"}


def _sub(total_used=200, remain=300, own_used=200, option_used=4,
         option_remain=0, codes=("US.SOXL261127C43000",)):
    return {
        "total_used": total_used,
        "remain": remain,
        "option_used_quota": option_used,
        "option_remain_quota": option_remain,
        "own_used": own_used,
        "own_security_firm": 0,
        "own_option_used_quota": option_used,
        "sub_list": {"TICKER": list(codes)},
    }


class _Ctx:
    def __init__(self, sub):
        self._sub = sub

    def query_subscription(self):
        from moomoo import RET_OK
        return RET_OK, self._sub


def _levels(caplog) -> set[str]:
    """The LEVELS that were emitted, for "this must not warn" assertions.

    caplog's messages do not contain the level name, so asserting
    `"WARNING" not in message` is true of every possible implementation.
    """
    return {r.levelname for r in caplog.records}


def _run(sub, codes, caplog):
    with caplog.at_level("INFO"):
        log_telemetry(_Ctx(sub), list(codes), {}, {})
    return [r.getMessage() for r in caplog.records]


def _opt_line(msgs):
    """The option-budget line. Separate from the stock one on purpose: the
    single line these replaced put two unrelated budgets side by side with
    four fields called "used", which is how `remain=992` (stock) sat next
    to `option_remain=184` with nothing to tell them apart."""
    return next(m for m in msgs if "option budget (CHAINS)" in m)


def _stock_line(msgs):
    return next(m for m in msgs if "stock budget" in m)


class TestTheResultShapeIsWhatTheSdkReturns:
    """Read off the SDK, so a future version that adds or drops a key
    makes this fail rather than silently changing what gets logged."""

    def test_query_subscription_does_not_return_conn_sub_list(self):
        src = pathlib.Path(
            "./.venv/Lib/site-packages/moomoo/quote/open_quote_context.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "query_subscription")
        # Only assignments INTO ret_dict count. Walking every subscript in
        # the function finds conn_sub_list too -- it is read from
        # sub_table -- which is exactly the mistake that let this through.
        assigned = {
            t.slice.value
            for node in ast.walk(fn) if isinstance(node, ast.Assign)
            for t in node.targets
            if isinstance(t, ast.Subscript)
            and isinstance(t.value, ast.Name) and t.value.id == "ret_dict"
            and isinstance(t.slice, ast.Constant)
        }
        assert assigned == SDK_KEYS, assigned
        assert "conn_sub_list" not in assigned


class TestItReportsWhoHoldsTheQuota:

    def test_others_is_the_difference_not_a_dead_field(self, caplog):
        """450 of 500 used, 200 of them ours: 250 belong to someone else."""
        msgs = _run(_sub(total_used=450, remain=50, own_used=200),
                    ["US.SOXL261127C43000"], caplog)
        line = _stock_line(msgs)
        assert "ours 200" in line, line
        assert "others 250" in line, line
        assert "account 450" in line and "50 left" in line, line

    def test_a_positive_difference_does_NOT_warn(self, caplog):
        """Because it is the normal state, not a finding.

        The tick and order-book collectors connect to the same OpenD
        (127.0.0.1:11111) and their subscriptions count toward total_used
        but not toward this connection's own_used, so `theirs` is non-zero
        in every ordinary session -- and the two option collectors each
        count the other's 200 contracts. Warning on it fired roughly 28
        times a day saying nothing, in the one subsystem whose log the
        first live session tells the operator to read. Replacing a constant
        zero dressed as a measurement with a constant alarm is not a fix.
        """
        msgs = _run(_sub(total_used=450, own_used=200),
                    ["US.SOXL261127C43000"], caplog)
        # On the RECORDS, not on the text: getMessage() never contains the
        # level name, so `"WARNING" in m` would have held for any code at
        # all -- including the version this test exists to rule out.
        assert _levels(caplog) == {"INFO"}, _levels(caplog)
        assert "others 250" in _stock_line(msgs), (
            "the figure still has to be reported")

    def test_a_negative_difference_is_called_out_as_contradictory(self,
                                                                  caplog):
        """own_used > total_used cannot happen inside one response.

        It is not a quota reading at that point, it is a broken one -- and
        the first version printed it as "-150 subscription slots are held
        by other connections", a sentence that cannot be true.
        """
        msgs = _run(_sub(total_used=50, own_used=200),
                    ["US.SOXL261127C43000"], caplog)
        assert any("cannot happen in one response" in m for m in msgs), msgs

    def test_no_contradiction_warning_when_every_slot_is_ours(self, caplog):
        msgs = _run(_sub(total_used=200, own_used=200),
                    ["US.SOXL261127C43000"], caplog)
        assert not any("cannot happen" in m for m in msgs), msgs
        assert "others 0" in _stock_line(msgs), _stock_line(msgs)

    def test_a_missing_key_reads_as_unknown_not_as_zero(self, caplog):
        """An older OpenD, or a shape change. "?" is a different claim from
        "nobody else is holding anything"."""
        sub = _sub()
        del sub["own_used"]
        msgs = _run(sub, ["US.SOXL261127C43000"], caplog)
        assert "others ?" in _stock_line(msgs), _stock_line(msgs)
        assert not any("held by other connections" in m for m in msgs), msgs


class TestItStillReportsTheSubscriptionShortfall:
    """The part that already worked, kept honest while the quota half
    changed around it."""

    def test_it_counts_how_many_requested_codes_are_live(self, caplog):
        msgs = _run(_sub(codes=["A", "B"]), ["A", "B", "C"], caplog)
        line = next(m for m in msgs if m.startswith("telemetry: subscribed"))
        assert "subscribed 2 of 3 requested" in line, line

    def test_it_warns_about_the_missing_ones(self, caplog):
        msgs = _run(_sub(codes=["A"]), ["A", "B", "C"], caplog)
        assert any("2 of 3 requested contracts are NOT in the subscription "
                   "list" in m for m in msgs), msgs

    def test_no_shortfall_warning_when_all_are_live(self, caplog):
        msgs = _run(_sub(codes=["A", "B"]), ["A", "B"], caplog)
        assert not any("are NOT in the subscription list" in m for m in msgs)

    def test_an_EMPTY_subscription_list_is_the_loudest_case_not_a_question(
            self, caplog):
        """Every contract gone is what this line exists to catch.

        `live = len(...) if tick_subs else None` printed "subscribed ? of
        200" for exactly that, and because live was None the shortfall
        warning below it did not fire at all -- the 210->60 collapse the
        whole telemetry line was added for would have gone out as a
        question mark. A read that failed raises and is caught separately;
        an empty list is an answer.
        """
        msgs = _run(_sub(codes=[]), ["A", "B", "C"], caplog)
        line = next(m for m in msgs if m.startswith("telemetry: subscribed"))
        assert "subscribed 0 of 3 requested" in line, line
        assert any("3 of 3 requested contracts are NOT in the subscription "
                   "list" in m for m in msgs), msgs


class TestAFailedReadIsNotAZeroReading:

    def test_an_exception_is_reported_rather_than_swallowed(self, caplog):
        class _Broken:
            def query_subscription(self):
                raise RuntimeError("socket gone")

        with caplog.at_level("WARNING"):
            log_telemetry(_Broken(), ["A"], {}, {})
        assert any("subscription read failed" in r.getMessage()
                   for r in caplog.records), caplog.text


# Real codes, so a parser change that silently stops matching is caught
# here rather than by a quota guard that quietly never fires again.
_QQQ_8_CHAINS = [
    "US.QQQ261127C605000", "US.QQQ261127P600000",
    "US.QQQ261130C610000", "US.QQQ261130P605000",
    "US.QQQ261201C615000", "US.QQQ261202P610000",
    "US.QQQ261203C620000", "US.QQQ261204P615000",
    "US.QQQ261207C625000", "US.QQQ261208P620000",
]


class TestChainsAreCountedFromTheCodes:
    """A chain is underlying x expiry, so for one collector it is the
    number of distinct expiries among its contracts -- not the contract
    count, which is the confusion the whole v0.107.0 change was about."""

    def test_distinct_expiries_not_contracts(self):
        from analysis.option_tick_collector import _chains_in
        # Ten contracts, eight expiries.
        assert _chains_in(_QQQ_8_CHAINS) == 8

    def test_one_expiry_many_strikes_is_one_chain(self):
        from analysis.option_tick_collector import _chains_in
        codes = [f"US.QQQ261127C{s}000" for s in range(600, 640)]
        assert len(codes) == 40
        assert _chains_in(codes) == 1, (
            "forty strikes of one expiry is ONE chain and costs one quota; "
            "counting them as forty is the error this guards")

    def test_an_unparseable_code_gives_up_rather_than_undercounting(self):
        """None, not a partial count.

        A partial count is smaller than the truth, and the guard below
        compares the account figure against it -- so undercounting would
        make the warning HARDER to trigger, which is the direction that
        hides a unit change.
        """
        from analysis.option_tick_collector import _chains_in
        assert _chains_in(_QQQ_8_CHAINS + ["US.QQQ"]) is None
        assert _chains_in(["not-a-code"]) is None
        assert _chains_in([]) is None


class TestThisConnectionsChainsAreAttributed:
    """own_option_used_quota is the only field that says which CONNECTION
    holds the chains. Without it, "the account figure equals the
    collectors' own counts added up" is an inference from two sessions."""

    def test_the_line_reports_own_option_used_and_our_chain_count(self,
                                                                  caplog):
        sub = _sub(option_used=16, codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 8
        msgs = _run(sub, _QQQ_8_CHAINS, caplog)
        line = _opt_line(msgs)
        assert "own_option_used 8" in line, line
        assert "ours 8" in line, line
        assert "account 16" in line, line
        assert "ours 8 = own_option_used 8" in line, (
            "the two figures that must agree are printed as an equation so "
            "a reader needs no background to see them disagree: " + line)

    def test_a_missing_field_reads_as_unknown_not_as_zero(self, caplog):
        """0 and absent are different facts and the SDK conflates them --
        it initialises own_option_used_quota to 0 and overwrites it only
        for is_own_conn. This layer must not add a second conflation."""
        sub = _sub(codes=_QQQ_8_CHAINS)
        del sub["own_option_used_quota"]
        msgs = _run(sub, _QQQ_8_CHAINS, caplog)
        line = _opt_line(msgs)
        assert "own_option_used ?" in line, line
        assert "!=" in line, (
            "an unknown is not an agreement: " + line)

    def test_unparseable_codes_report_unknown_chains(self, caplog):
        msgs = _run(_sub(codes=["A"]), ["A"], caplog)
        assert "ours ?" in _opt_line(msgs), _opt_line(msgs)


class TestTheUnitGuardFiresOnlyWhenTheUnitLooksWrong:
    """Every contract cap in option_window rests on the quota being
    counted in chains. That is a server-side billing rule, so the day it
    changes should be loud rather than inferred months later."""

    def test_the_normal_reading_is_silent(self, caplog):
        """Two names at eight expiries read 16 against 100 contracts."""
        codes = [f"US.QQQ2611{d:02d}C{s}000"
                 for d in (27, 30) for s in range(600, 650)]
        assert len(codes) == 100
        msgs = _run(_sub(option_used=16, codes=codes), codes, caplog)
        assert not any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs

    def test_it_fires_on_this_connections_own_figure(self, caplog):
        """The precise check: own_option_used belongs to this connection
        alone, so no other collector can inflate it."""
        codes = [f"US.QQQ2611{d:02d}C{s}000"
                 for d in (27, 30) for s in range(600, 650)]
        sub = _sub(option_used=16, codes=codes)
        sub["own_option_used_quota"] = 100
        msgs = _run(sub, codes, caplog)
        hit = [m for m in msgs if "UNIT MAY HAVE CHANGED" in m]
        assert hit, msgs
        assert "own_option_used=100" in hit[0] and "2 chains" in hit[0], hit[0]

    def test_the_account_figure_is_the_weaker_fallback(self, caplog):
        """Only when own_option_used was not reported, and only when the
        contract count is several times the chain count -- the account
        figure includes every other collector, so it is legitimately
        larger than ours and proves nothing on its own."""
        codes = [f"US.QQQ2611{d:02d}C{s}000"
                 for d in (27, 30) for s in range(600, 650)]
        sub = _sub(option_used=100, codes=codes)
        sub["own_option_used_quota"] = 0          # the SDK's unfilled value
        msgs = _run(sub, codes, caplog)
        hit = [m for m in msgs if "UNIT MAY HAVE CHANGED" in m]
        assert hit, msgs
        assert "weaker reading" in hit[0], hit[0]

    def test_one_contract_in_one_chain_cannot_discriminate_so_is_silent(
            self, caplog):
        """Both hypotheses predict the same number here. An alarm with no
        power behind it is the shape that gets muted and then misses the
        real thing -- and the default fixture is exactly this case."""
        msgs = _run(_sub(option_used=4), ["US.SOXL261127C43000"], caplog)
        assert not any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs

    def test_it_stays_silent_when_the_chain_count_is_unknown(self, caplog):
        """An unparseable code means we do not know, and a guard that
        fires on "do not know" would cry wolf until someone muted it."""
        codes = ["mystery"] * 4
        msgs = _run(_sub(option_used=999, codes=codes), codes, caplog)
        assert not any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs

    def test_it_stays_silent_when_the_figure_is_missing(self, caplog):
        codes = _QQQ_8_CHAINS
        sub = _sub(codes=codes)
        del sub["option_used_quota"]
        msgs = _run(sub, codes, caplog)
        assert not any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs

    def test_the_warning_names_what_to_do(self, caplog):
        """A warning that says a number is wrong and not what rests on it
        gets read as noise. This one has to name the caps."""
        codes = [f"US.QQQ261127C{s}000" for s in range(600, 610)]
        sub = _sub(option_used=10, codes=codes)
        sub["own_option_used_quota"] = 10
        msgs = _run(sub, codes, caplog)
        hit = next(m for m in msgs if "UNIT MAY HAVE CHANGED" in m)
        assert "option_window" in hit, hit


def _run_state(sub, codes, state, caplog):
    """_run, but with a real state dict -- the collector always has one."""
    with caplog.at_level("INFO"):
        log_telemetry(_Ctx(sub), list(codes), {}, state)
    return [r.getMessage() for r in caplog.records]


class TestTheFallbackNeedsSeparationNotJustAnInequality:
    """The `len(codes) >= RATIO * chains` term had NO test guarding it.

    Removing it left all 24 tests green, because the one test that
    exercised the fallback used 100 contracts over 2 chains -- a ratio of
    50 against a threshold of 4, twelve times the margin -- and the only
    test that expected silence stopped at the shared precondition and
    never reached this term.
    """

    def test_a_small_collector_is_not_lit_up_by_the_accounts_figure(self,
                                                                    caplog):
        """Ten contracts over four chains, account reading 12.

        Every number here is ordinary: the account figure counts the other
        collectors' chains too, so it is legitimately larger than this
        collector's contract count. Without the ratio term the fallback
        fires on this every single sweep.
        """
        codes = ([f"US.QQQ2611{d:02d}C6{s}0000" for d in (27, 30)
                  for s in (0, 1)]
                 + [f"US.QQQ2612{d:02d}C6{s}0000" for d in (1, 2)
                    for s in (0, 1)])
        assert len(codes) == 8
        sub = _sub(option_used=12, codes=codes)
        sub["own_option_used_quota"] = 0      # unfilled -> account-wide check
        msgs = _run(sub, codes, caplog)
        assert not any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs

    def test_the_same_shape_with_real_separation_does_fire(self, caplog):
        """The control for the test above: identical in every way except
        that the contracts now spread thinly enough over the chains for
        the two units to predict different numbers."""
        codes = [f"US.QQQ2611{d:02d}C6{s:02d}000" for d in (27, 30)
                 for s in range(20)]
        assert len(codes) == 40          # 40 contracts, 2 chains
        sub = _sub(option_used=40, codes=codes)
        sub["own_option_used_quota"] = 0
        msgs = _run(sub, codes, caplog)
        assert any("UNIT MAY HAVE CHANGED" in m for m in msgs), msgs


class TestTheChainCountComesFromTheApiNotTheIdentifier:

    def test_state_is_preferred_over_parsing_the_codes(self, caplog):
        """Codes that cannot be parsed at all, but state knows.

        An OCC-adjusted root (SOXL1 after a split) is the real case: the
        parser returns None and the guard switches off silently for the
        session. The API reported the expiry at selection time, so the
        collector already knows and should not be re-deriving it.
        """
        codes = ["US.SOXL1261127C36000", "US.SOXL1261204P30000"]
        msgs = _run_state(_sub(codes=codes), codes, {"chains": 2}, caplog)
        assert "ours 2" in _opt_line(msgs), _opt_line(msgs)

    def test_the_adjusted_root_really_does_defeat_the_parser(self):
        """Pinning the failure the line above exists to route around. If a
        future parser handles adjusted roots this fails, which is the
        signal to simplify -- not a bug."""
        from analysis.option_tick_collector import _chains_in
        assert _chains_in(["US.SOXL1261127C36000"]) is None

    def test_without_state_it_still_falls_back_to_parsing(self, caplog):
        codes = ["US.QQQ261127C605000", "US.QQQ261130P600000"]
        msgs = _run_state(_sub(codes=codes), codes, {}, caplog)
        assert "ours 2" in _opt_line(msgs), _opt_line(msgs)


class TestItSaysWhichGuardIsRunning:
    """Whether the precise check runs at all depends on a field OpenD may
    never fill, and nothing else in the log would reveal that."""

    def test_a_filled_field_says_the_precise_check_is_running(self, caplog):
        sub = _sub(codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 8
        msgs = _run_state(sub, _QQQ_8_CHAINS, {}, caplog)
        assert any("own_option_used=8" in m and "OWN chain count" in m
                   for m in msgs), msgs

    def test_an_unfilled_field_says_only_the_weaker_check_runs(self, caplog):
        sub = _sub(codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 0
        msgs = _run_state(sub, _QQQ_8_CHAINS, {}, caplog)
        assert any("was not reported" in m and "weaker check" in m
                   for m in msgs), msgs

    def test_it_is_said_once_per_process_not_every_sweep(self, caplog):
        """Thirty minutes apart, all day, is a line nobody reads.

        Counted off caplog once at the end, NOT by adding the two return
        values: caplog.records accumulates, so each call returns every
        record so far and summing them double-counts the first sweep.
        """
        sub = _sub(codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 8
        state: dict = {}
        _run_state(sub, _QQQ_8_CHAINS, state, caplog)
        _run_state(sub, _QQQ_8_CHAINS, state, caplog)
        said = [r.getMessage() for r in caplog.records
                if "OWN chain count" in r.getMessage()]
        assert len(said) == 1, said


class TestTheResidualIsReported:
    """option_used - own_option_used is what the rest of the account is
    spending. _warn_chain_budget's docstring admits it assumes this is
    small; this makes the assumption readable every sweep."""

    def test_other_chains_is_the_difference(self, caplog):
        sub = _sub(option_used=16, codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 8
        msgs = _run_state(sub, _QQQ_8_CHAINS, {"chains": 8}, caplog)
        assert "others 8" in _opt_line(msgs), _opt_line(msgs)

    def test_a_missing_field_reads_unknown_not_zero(self, caplog):
        sub = _sub(codes=_QQQ_8_CHAINS)
        del sub["own_option_used_quota"]
        msgs = _run_state(sub, _QQQ_8_CHAINS, {"chains": 8}, caplog)
        assert "others ?" in _opt_line(msgs), _opt_line(msgs)

    def test_a_positive_residual_does_not_warn(self, caplog):
        """The other collector's chains are a normal fact, like `others`
        on the equity budget. Warning on it would fire every sweep."""
        sub = _sub(option_used=16, codes=_QQQ_8_CHAINS)
        sub["own_option_used_quota"] = 8
        _run_state(sub, _QQQ_8_CHAINS, {"chains": 8}, caplog)
        assert "WARNING" not in _levels(caplog), _levels(caplog)
