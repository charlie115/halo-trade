"""The 20-day breakout: days from hourly candles, only closed ones, and the rule's entries and exits."""
from __future__ import annotations

import calendar
from decimal import Decimal as D

from halo_trade import backtest, tuning as tunings
from halo_trade.chain.base import Candle
from halo_trade.lab import trend
from tests import backtest_cases as bc

HOUR, DAY = 3_600_000, 86_400_000
T0 = calendar.timegm((2026, 1, 1, 0, 0, 0)) * 1000


def hourly(prices):
    """One candle an hour; each day's price list is its 24 closes."""
    out = []
    for d, day in enumerate(prices):
        for h in range(24):
            p = D(str(day if isinstance(day, (int, float)) else day[h]))
            out.append(Candle(T0 + d * DAY + h * HOUR, p, p * D("1.002"), p * D("0.998"), p))
    return out


class State:
    def __init__(self, side=None):
        self.position = None if side is None else type("P", (), {"side": side})()
        self.features = type("F", (), {"atr_1h": 50.0})()


def test_days_are_the_closed_ones_with_enough_hours():
    candles = hourly([100] * 5)
    daily = trend.Daily(candles[:-6])  # the last day has 18 hours on record: a gap
    assert len(daily.start) == 4 and daily.close[-1] == 100.0
    assert daily.last_closed(T0 + DAY) == 0 and daily.last_closed(T0 + DAY - 1) == -1
    assert daily.highest(2, 1) == 100.2 and daily.highest(3, 1) is None


def test_a_close_above_the_twenty_days_before_it_enters_long_and_a_close_below_ten_leaves():
    prices = [100.0] * 25 + [104.0] + [104.0] * 3 + [90.0]
    rules = trend.breakout(trend.Daily(hourly(prices)))
    view = lambda day: {"now_ms": T0 + day * DAY + 4 * HOUR}  # noqa: E731
    assert not rules("trend", State(), view(25), None, {}).ready  # day 24 closed flat at 100: nothing
    setup = rules("trend", State(), view(26), None, {})  # day 25 closed at 104, above 100.2
    assert setup.ready and setup.side == "long" and setup.stop_atr == 3.0 and setup.take_profit_atr is None
    assert rules("trend", State("long"), view(29), None, {}).exit_signal is False
    assert rules("trend", State("long"), view(30), None, {}).exit_signal is True  # day 29 closed at 90, under the 10-day low
    falling = trend.breakout(trend.Daily(hourly([100.0] * 25 + [90.0])))
    assert not falling("trend", State(), view(26), None, {}).ready  # long only
    assert trend.breakout(trend.Daily(hourly([100.0] * 25 + [90.0])), direction="both")("trend", State(), view(26), None, {}).side == "short"


def test_with_a_regime_mean_a_breakout_goes_only_the_way_the_market_is_going():
    view = lambda day: {"now_ms": T0 + day * DAY + 4 * HOUR}  # noqa: E731
    # Fifty days falling from 200 to 102, then a 20-day breakout to 110: still under the 30-day mean.
    down = [200.0 - 2 * k for k in range(50)] + [100.0] * 25 + [110.0]
    daily = trend.Daily(hourly(down))
    assert daily.average(3, 2) == (200.0 + 198.0 + 196.0) / 3 and daily.average(3, 1) is None
    assert trend.breakout(daily)("trend", State(), view(76), None, {}).ready  # no regime: it enters
    held = trend.breakout(daily, regime_days=60)("trend", State(), view(76), None, {})
    assert not held.ready and held.checks[-1]["id"] == "regime" and held.checks[-1]["ok"] is False
    # In the same falling market a breakout down is shorted with both directions, and not without the regime's leave to.
    under = [200.0 - 2 * k for k in range(50)] + [100.0] * 25 + [95.0]
    both = trend.breakout(trend.Daily(hourly(under)), direction="both", regime_days=60)("trend", State(), view(76), None, {})
    assert both.ready and both.side == "short"
    rising = [100.0 + k for k in range(50)] + [150.0] * 25 + [140.0]
    assert not trend.breakout(trend.Daily(hourly(rising)), direction="both", regime_days=60)("trend", State(), view(76), None, {}).ready
    # Too few days for the mean: nothing at all.
    assert not trend.breakout(trend.Daily(hourly([100.0] * 25 + [104.0])), regime_days=60)("trend", State(), view(26), None, {}).ready
    # Exits do not look at the regime.
    assert trend.breakout(daily, regime_days=60)("trend", State("long"), view(76), None, {}).exit_signal is False

def test_momentum_is_long_while_the_day_closes_above_thirty_days_before_and_leaves_when_it_does_not():
    view = lambda day: {"now_ms": T0 + day * DAY + 4 * HOUR}  # noqa: E731
    prices = [100.0] * 31 + [101.0, 99.0]  # day 31 closes above day 1's 100; day 32 below it
    rules = trend.momentum(trend.Daily(hourly(prices)))
    assert not rules("trend", State(), view(31), None, {}).ready  # day 30 closed at 100, not above 100
    entry = rules("trend", State(), view(32), None, {})
    assert entry.ready and entry.side == "long" and entry.stop_atr == 3.0 and entry.take_profit_atr is None and entry.checks[0]["value"] == 0.01
    assert rules("trend", State("long"), view(32), None, {}).exit_signal is False
    assert rules("trend", State("long"), view(33), None, {}).exit_signal is True
    assert not trend.momentum(trend.Daily(hourly([100.0] * 20 + [120.0])))("trend", State(), view(21), None, {}).ready  # under 31 days: nothing
    prices = [100.0] * 25 + [104.0] + [104.0] * 3 + [90.0]
    later = prices[:27] + [50.0, 200.0, 75.0]
    at = {"now_ms": T0 + 27 * DAY + 4 * HOUR}
    a = trend.breakout(trend.Daily(hourly(prices)))("trend", State(), at, None, {})
    b = trend.breakout(trend.Daily(hourly(later)))("trend", State(), at, None, {})
    assert (a.side, a.ready, a.checks) == (b.side, b.ready, b.checks)


def test_in_the_engine_it_trades_long_with_the_menu_stop():
    prices = [100.0] * 25 + [100.0 * 1.01 ** k for k in range(1, 11)] + [90.0] * 5  # flat, a rise, a fall
    candles = hourly(prices)
    quarters = [Candle(c.open_ms + q * 900_000, c.open, c.high, c.low, c.close) for c in candles for q in range(4)]
    history = backtest.History(candles, quarters, [], None)
    tuning = tunings.defaults("trend", bc.SETTINGS)
    tuning["interval_s"] = 14400
    result = backtest.run(
        "trend", tuning, history, start_ms=T0 + 22 * DAY, end_ms=T0 + 40 * DAY, equity=D(200), info=bc.INFO,
        risk=tunings.risk_of(tuning, bc.SETTINGS.risk), costs=backtest.Costs(bc.INFO.taker_fee), rules=trend.breakout(trend.Daily(history.hourly)), max_trades=None,
    )
    (trade,) = result["trades"]
    assert trade["side"] == "long" and trade["opened_ms"] == T0 + 26 * DAY  # the first decision after day 25 closed above
    # The fall to 90 opens below the stop: it fills at the gap, past the stop, as a real stop would.
    assert trade["reason"] == "stop" and D(trade["stop_price"]) < D(trade["entry_price"]) and D(trade["exit_price"]) < D("90.1")
    assert set(result["blocked"]) <= {"DAILY_LOSS_LIMIT", "COOLDOWN"}  # after that loss the day's limit holds it back; never off the menus
