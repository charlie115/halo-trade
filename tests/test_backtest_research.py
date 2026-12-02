"""The replay's research options: a trailing stop, stops off the live menus, the decision time in the
view, and months made of the trades that closed in them when nothing restarts. None of them is on the
live path: the live entry checks keep the menus, and the live service does not trail."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from halo_trade import backtest, limits, strategies, tuning as tunings
from halo_trade.chain.base import Candle
from tests import backtest_cases as bc

HISTORY = bc.HISTORIES["trending"]()
COSTS = backtest.Costs.measured(bc.INFO.taker_fee, HISTORY.book)
TUNING = tunings.defaults("trend", bc.SETTINGS)
FREE = backtest.Costs(D(0), spread_bps=D(0), slippage_bps=D(0))


def enter_once(side: str, stop_atr: float, seen: dict):
    """Asks for one entry at the first decision, then holds: the stop (or the trail) ends the trade."""
    def rules(preset, state, view, pack, tuning):
        seen.setdefault("times", []).append(view["now_ms"])
        if state.position is not None or seen.get("asked"):
            return strategies.Setup(None, False, None, None, (), False)
        seen["asked"] = True
        return strategies.Setup(side, True, stop_atr, None, (), None)
    return rules


def test_the_rules_are_told_the_decision_time():
    seen: dict = {}
    bc.replay("trend", TUNING, HISTORY, COSTS, rules=enter_once("long", 3.0, seen))
    assert seen["times"][0] == bc.T0 and {b - a for a, b in zip(seen["times"], seen["times"][1:])} == {15 * bc.MIN}


def test_a_stop_off_the_menus_is_refused_unless_research_asks_for_it():
    on_menu = bc.replay("trend", TUNING, HISTORY, COSTS, rules=enter_once("long", 7.5, {}))
    assert on_menu["summary"]["trades"] == 0 and on_menu["blocked"] == {"INVALID_INTENT": 1}
    off_menu = bc.replay("trend", TUNING, HISTORY, COSTS, rules=enter_once("long", 7.5, {}), menus=False)
    assert off_menu["summary"]["trades"] == 1 and off_menu["blocked"] == {}


def account_with(side: str, entry: str, stop: str, trail: str) -> backtest._Account:
    account = backtest._Account(equity=D(100), risk=limits.RiskState(0, D(100), D(100)), checks=limits.ENTRY_CHECKS, trail_r=D(1), tick=D("0.1"))
    account.trade = backtest.Trade(side=side, opened_ms=0, entry_price=D(entry), quantity=D(1), stop_price=D(stop), take_price=None, risk_usd=D(3), fees=D(0),
                                   first_stop=D(stop), trail=D(trail), best=D(entry))
    return account


def test_a_trailing_stop_follows_the_best_price_and_a_bar_is_judged_on_the_stop_it_started_with():
    risk = bc.SETTINGS.risk
    account = account_with("long", "100", "97", "3")
    backtest._walk_bar(account, Candle(0, D(100), D(110), D(105), D(108)), FREE, risk)
    backtest._trail(account, D(110), D(105))
    assert account.trade.stop_price == D(107)
    backtest._trail(account, D(108), D(104))  # a lower high never moves it back
    assert account.trade.stop_price == D(107)
    # The next bar reaches 112 before falling to 100: it is stopped at 107, not at the 109 its own high would make.
    backtest._walk_bar(account, Candle(900_000, D(108), D(112), D(100), D(101)), FREE, risk)
    (trade,) = account.closed
    assert trade.reason == "stop" and trade.exit_price == D(107) and trade.pnl == D(7)
    json = trade.as_json()
    assert json["stop_price"] == "97.00" and json["last_stop"] == "107.00"

    short = account_with("short", "100", "103", "3")
    backtest._trail(short, D(96), D(90))
    assert short.trade.stop_price == D(93)
    backtest._walk_bar(short, Candle(0, D(91), D(95), D(88), D(94)), FREE, risk)
    assert short.closed[0].exit_price == D(93) and short.closed[0].reason == "stop"


def test_a_trail_ends_a_trade_the_fixed_stop_lets_run():
    fixed = bc.replay("trend", TUNING, HISTORY, COSTS, rules=enter_once("long", 3.0, {}), max_trades=None)
    trailed = bc.replay("trend", TUNING, HISTORY, COSTS, rules=enter_once("long", 3.0, {}), max_trades=None, trail_r=1.0)
    (a,), (b,) = fixed["trades"], trailed["trades"]
    assert a["opened_ms"] == b["opened_ms"] and a["stop_price"] == b["stop_price"] and "last_stop" not in a
    assert b["reason"] == "stop" and D(b["last_stop"]) > D(b["stop_price"]) and b["closed_ms"] < a["closed_ms"]
    assert b["r"] == pytest.approx(float(D(b["pnl_usd"]) / D(b["risk_usd"])), abs=0.5)  # R stays against the first stop


def test_with_no_restart_the_months_are_the_trades_that_closed_in_them():
    plain = bc.replay("trend", TUNING, HISTORY, COSTS, max_trades=None)
    months = plain["by_month"]
    assert months[0]["from_ms"] == bc.T0 and months[-1]["to_ms"] == bc.T0 + bc.DAYS * bc.DAY
    assert all(a["to_ms"] == b["from_ms"] for a, b in zip(months, months[1:]))
    assert sum(m["trades"] for m in months) == plain["summary"]["trades"]
    assert sum(D(m["net_usd"]) for m in months) == pytest.approx(D(plain["summary"]["net_usd"]), abs=D("0.02"))
    assert "by_month" not in bc.replay("trend", TUNING, HISTORY, COSTS, restart="month")
