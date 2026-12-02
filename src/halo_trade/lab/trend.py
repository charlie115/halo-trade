"""Daily-bar trend rules for the lab and its shadow book (docs/RUNBOOK.md 9g).

The 20-day breakout from the multi-market study (reports, 2026-11-12): fixed on Bitcoin alone, it
then held on 22 other coins it was never fitted to. Long only: a day closing above the highest high
of the 20 days before it opens a position; a day closing below the lowest low of the 10 days before
it closes it. The stop is the live menu's widest (3 hourly ATRs), with no take-profit.

Everything is read from UTC days that have closed by the decision time, built from the history's
hourly candles: nothing a decision sees comes from after it. Plugged into `backtest.run(rules=...)`,
so sizing, the live entry checks, costs, stops and funding are the engine's own.
"""
from __future__ import annotations

import bisect
import statistics
from typing import Any, Callable, Optional, Sequence

from .. import strategies
from ..chain.base import Candle

DAY_MS = 86_400_000
MIN_HOURS_IN_DAY = 20  # a day with fewer hourly candles on record is left out, as a gap
ATR_DAYS = 14
MENU_STOP_ATR = 3.0


class Daily:
    """UTC days from hourly candles, oldest first, with the look-ups the rules need."""

    def __init__(self, hourly: Sequence[Candle]) -> None:
        days: dict[int, list[float]] = {}
        for candle in sorted(hourly, key=lambda c: c.open_ms):
            day = candle.open_ms - candle.open_ms % DAY_MS
            row = days.setdefault(day, [float(candle.open), float(candle.high), float(candle.low), float(candle.close), 0])
            row[1] = max(row[1], float(candle.high))
            row[2] = min(row[2], float(candle.low))
            row[3] = float(candle.close)
            row[4] += 1
        self.start = sorted(day for day, row in days.items() if row[4] >= MIN_HOURS_IN_DAY)
        self.high = [days[d][1] for d in self.start]
        self.low = [days[d][2] for d in self.start]
        self.close = [days[d][3] for d in self.start]
        true_range = [self.high[0] - self.low[0]] if self.start else []
        for i in range(1, len(self.start)):
            true_range.append(max(self.high[i] - self.low[i], abs(self.high[i] - self.close[i - 1]), abs(self.low[i] - self.close[i - 1])))
        self.atr = [statistics.fmean(true_range[i - ATR_DAYS + 1:i + 1]) if i >= ATR_DAYS - 1 else None for i in range(len(true_range))]
        self._highest: dict[int, list[Optional[float]]] = {}
        self._lowest: dict[int, list[Optional[float]]] = {}
        self._sums = [0.0]
        for close in self.close:
            self._sums.append(self._sums[-1] + close)

    def last_closed(self, now_ms: int) -> int:
        """The index of the newest day that closed by `now_ms`, or -1."""
        return bisect.bisect_right(self.start, now_ms - DAY_MS) - 1

    def highest(self, days: int, i: int) -> Optional[float]:
        """The highest high of the `days` days ending with day `i`."""
        if days not in self._highest:
            self._highest[days] = [max(self.high[k - days + 1:k + 1]) if k >= days - 1 else None for k in range(len(self.high))]
        return self._highest[days][i] if 0 <= i < len(self.high) else None

    def average(self, days: int, i: int) -> Optional[float]:
        """The mean close of the `days` days ending with day `i`."""
        if not 0 <= i < len(self.close) or i < days - 1:
            return None
        return (self._sums[i + 1] - self._sums[i + 1 - days]) / days

    def lowest(self, days: int, i: int) -> Optional[float]:
        if days not in self._lowest:
            self._lowest[days] = [min(self.low[k - days + 1:k + 1]) if k >= days - 1 else None for k in range(len(self.low))]
        return self._lowest[days][i] if 0 <= i < len(self.low) else None


def _none() -> strategies.Setup:
    return strategies.Setup(None, False, None, None, (), None)


def breakout(daily: Daily, entry_days: int = 20, exit_days: int = 10, direction: str = "long", stop_atr: float = MENU_STOP_ATR,
             regime_days: Optional[int] = None) -> Callable[..., strategies.Setup]:
    """The breakout's rules, called as `strategies.evaluate` is. The view carries the decision time.
    `stop_atr` is on the live menu; the lab sweeps it, the shadow book keeps the widest.

    With `regime_days`, a long is entered only while the day closes above its `regime_days`-day mean
    close and a short only while it closes below: the breakout sits out (or, with both directions,
    turns short) in a falling market. Exits are unchanged."""
    if direction not in ("long", "both"):
        raise ValueError("direction is long or both")

    def rules(preset: str, state: Any, view: dict[str, Any], pack: Any, tuning: Any) -> strategies.Setup:
        i = daily.last_closed(view["now_ms"])
        high, low = daily.highest(entry_days, i - 1), daily.lowest(entry_days, i - 1)
        exit_high, exit_low = daily.highest(exit_days, i - 1), daily.lowest(exit_days, i - 1)
        atr = daily.atr[i] if 0 <= i < len(daily.atr) else None
        if None in (high, low, exit_high, exit_low, atr):
            return _none()
        close = daily.close[i]
        mean = daily.average(regime_days, i) if regime_days else None
        if regime_days and mean is None:
            return _none()
        checks = ({"id": "breakout", "ok": close > high or (direction == "both" and close < low), "value": round(close, 8)},)
        if regime_days:
            checks += ({"id": "regime", "ok": close > mean, "value": round(mean, 8)},)
        if state.position is not None:
            side = state.position.side
            leave = (side == "long" and close < exit_low) or (side == "short" and close > exit_high)
            return strategies.Setup(None, False, None, None, checks, leave)
        side = "long" if close > high else "short" if close < low else None
        if side is None or (direction == "long" and side == "short"):
            return strategies.Setup(None, False, None, None, checks, None)
        if regime_days and ((side == "long" and close <= mean) or (side == "short" and close >= mean)):
            return strategies.Setup(None, False, None, None, checks, None)
        return strategies.Setup(side, True, stop_atr, None, checks, None)

    return rules


def momentum(daily: Daily, lookback_days: int = 30, stop_atr: float = MENU_STOP_ATR) -> Callable[..., strategies.Setup]:
    """Thirty-day time-series momentum (test 5, reports 2026-11-12): long while the last closed day
    closes above the close `lookback_days` days before it, flat otherwise; the stop on the live menu,
    no take-profit. After a stop it is back in at the next decision if the rule still says long."""
    def rules(preset: str, state: Any, view: dict[str, Any], pack: Any, tuning: Any) -> strategies.Setup:
        i = daily.last_closed(view["now_ms"])
        if i < lookback_days:
            return _none()
        now, then = daily.close[i], daily.close[i - lookback_days]
        up = now > then
        checks = ({"id": "momentum", "ok": up, "value": round(now / then - 1, 6)},)
        if state.position is not None:
            return strategies.Setup(None, False, None, None, checks, not up)
        if up:
            return strategies.Setup("long", True, stop_atr, None, checks, None)
        return strategies.Setup(None, False, None, None, checks, None)

    return rules
