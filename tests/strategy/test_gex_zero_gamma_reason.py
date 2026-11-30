"""Having no Zero Gamma level is three different states, not one.

zero_gamma() answered None three ways and said nothing about which, so every
surface drew all three the same: no line on the chart, "none in range" on the
CLI. That is also what a chain which has not arrived yet looks like, which is
why a real case went undiagnosed twice.

The case that matters is the asymmetry in TestAnExpiryThatHasClosed: the walls
and net_gex come from the broker's own gamma and never touch time-to-expiry,
so after an expiry's close they keep returning numbers while zero_gamma stops.
The fetch reports success, the walls draw, and one line vanishes on its own.
"""
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from strategy.option.gex import (
    build_gex_stats, compute_gex, zero_gamma, zero_gamma_detail,
)


def _chain(expiry: str, strikes=(90.0, 95.0, 100.0, 105.0, 110.0), iv=40.0):
    """Puts stacked low, calls stacked high, so signed GEX really crosses zero.

    A symmetric chain cancels exactly and there is no crossing at all, which
    would make every test here pass for the wrong reason.
    """
    rows = []
    for i, k in enumerate(strikes):
        for t in ("CALL", "PUT"):
            rows.append({
                "code": f"T{i}{t}", "option_type": t,
                "option_strike_price": k, "option_gamma": 0.04,
                "option_open_interest": (900 if (t == "CALL") == (k >= 100.0)
                                         else 150),
                "option_delta": 0.5, "option_implied_volatility": iv,
                "strike_time": expiry, "volume": 10.0,
                "update_time": "2026-11-20 16:00:00",
            })
    return pd.DataFrame(rows)


def _open_expiry() -> str:
    """An expiry whose close is still ahead, whatever day the suite runs."""
    return (date.today() + timedelta(days=7)).isoformat()


def _stats(df: pd.DataFrame, expiry: str) -> dict:
    gdf, by_strike = compute_gex(df, 100.0)
    return build_gex_stats(gdf, by_strike, 100.0, 1e6, [expiry])


class TestAChainWithALevel:
    def test_the_note_is_empty_when_a_level_was_found(self):
        level, note = zero_gamma_detail(_chain(_open_expiry()))
        assert level is not None, "fixture no longer crosses zero"
        assert note == "", f"a found level must carry no excuse, got {note!r}"

    def test_the_wrapper_returns_the_same_level(self):
        """zero_gamma() is a thin wrapper, so callers that never want the
        note keep working. The clock moves between the two calls, so this
        compares to the cent rather than exactly -- five consecutive calls
        drift about 5e-6 dollars, measured."""
        df = _chain(_open_expiry())
        assert zero_gamma(df) == pytest.approx(
            zero_gamma_detail(df)[0], abs=0.01)


class TestAnExpiryThatHasClosed:
    """The case that was mistaken for a bug, twice."""

    @pytest.fixture
    def closed(self) -> pd.DataFrame:
        return _chain((date.today() - timedelta(days=3)).isoformat())

    def test_it_says_the_expiry_closed(self, closed):
        level, note = zero_gamma_detail(closed)
        assert level is None
        assert note == "expiry already closed", (
            "an expired chain must not be reported as 'no crossing' -- they "
            "call for completely different next steps")

    def test_the_walls_still_come_back(self, closed):
        """The asymmetry. If this ever fails the silent-line problem is gone
        for a different reason, and the status note is no longer load-bearing."""
        expiry = (date.today() - timedelta(days=3)).isoformat()
        stats = _stats(closed, expiry)
        assert stats["zero_gamma"] is None
        assert stats["zero_gamma_note"] == "expiry already closed"
        assert stats["call_wall"] is not None, (
            "walls use the broker's gamma and never touch T; if they stopped "
            "too, the fetch would fail loudly instead of half-succeeding")
        assert stats["net_gex"] == stats["net_gex"], "net_gex went NaN"


class TestTheOtherTwoWaysToHaveNoLevel:
    def test_a_chain_with_no_iv_says_so(self):
        df = _chain(_open_expiry(), iv=0.0)
        assert zero_gamma_detail(df) == (None, "no contract carries an IV")

    def test_a_one_sided_chain_names_the_range_it_searched(self):
        """Calls only: dealer GEX never changes sign, so there is no root to
        find. The range is in the message because the search only ever looks
        between the lowest and highest strike."""
        df = _chain(_open_expiry())
        calls = df[df["option_type"] == "CALL"].copy()
        level, note = zero_gamma_detail(calls)
        assert level is None
        assert note.startswith("no crossing in $"), note
        assert "90" in note and "110" in note, (
            f"the note should name the strike range searched, got {note!r}")


class TestTheThreeReasonsAreDistinguishable:
    def test_no_two_states_produce_the_same_message(self):
        """The whole point. A shared message would put the reader back where
        they started."""
        open_exp = _open_expiry()
        notes = [
            zero_gamma_detail(_chain(open_exp, iv=0.0))[1],
            zero_gamma_detail(
                _chain((date.today() - timedelta(days=3)).isoformat()))[1],
            zero_gamma_detail(
                _chain(open_exp)[lambda d: d["option_type"] == "CALL"])[1],
        ]
        assert all(notes), f"every None must carry a reason, got {notes}"
        assert len(set(notes)) == 3, f"reasons collapsed together: {notes}"
