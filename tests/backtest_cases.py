"""Fixed replays for checking that the backtest engine's results do not change by accident.

Synthetic histories built from a seeded random walk of 1-minute bars (so the 15-minute and hourly
bars, the minutes, funding and the book all agree), run over every preset with two settings and two
ways of reading costs and exits. `tests/fixtures/backtest_golden.json` holds what the engine gave for
each case before the L1 changes; `test_backtest_golden.py` checks it still does. The R multiples
are left out of the comparison: L1 changed what R is measured against, on purpose.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from decimal import Decimal as D
from typing import Any, Iterator

from halo_trade import backtest, tuning as tunings
from halo_trade.chain.base import Candle, MarketInfo
from halo_trade.config import Settings

MIN = 60_000
QUARTER = 900_000
HOUR = 3_600_000
DAY = 86_400_000
T0 = 1_794_009_600_000  # 2026-11-07 00:00 UTC
DAYS = 12
INFO = MarketInfo("0xm", "BTC/USDC PERP", "usdc", D(1), D("0.0001"), D(1), D("0.0005"), D("0.0002"), D("0.05"))
SETTINGS = Settings(network="testnet")


def _aggregate(minutes: list[tuple[int, float, float, float, float]], period: int) -> list[Candle]:
    out: list[Candle] = []
    group: list[tuple] = []
    for row in minutes:
        if group and row[0] // period != group[0][0] // period:
            out.append(_candle(group, period))
            group = []
        group.append(row)
    if group and len(group) == period // MIN:
        out.append(_candle(group, period))
    return out


def _candle(group: list[tuple], period: int) -> Candle:
    start = group[0][0] - group[0][0] % period
    return Candle(start, D(repr(group[0][1])), D(repr(max(r[2] for r in group))), D(repr(min(r[3] for r in group))), D(repr(group[-1][4])))


def walk_history(seed: int, *, vol: float, swing: float, days: int = DAYS, start_ms: int = T0) -> backtest.History:
    """A random walk with trends that turn every day or two, over the warm-up and `days` days."""
    T0_ = start_ms
    rnd = random.Random(seed)
    start, end = backtest.warmup_start(T0_), T0_ + days * DAY
    price, drift, minutes = 60_000.0, 0.0, []
    for t in range(start, end, MIN):
        if t % (6 * HOUR) == 0 and rnd.random() < 0.3:
            drift = rnd.choice((-swing, 0.0, swing))
        path = [round(price, 1)]
        for _ in range(3):
            price *= math.exp(rnd.gauss(drift, vol))
            path.append(round(price, 1))
        minutes.append((t, path[0], max(path), min(path), path[-1]))
    funding = [(t, D(str(round(rnd.uniform(-0.0002, 0.0003), 6)))) for t in range(start - start % (8 * HOUR) + 8 * HOUR, end, 8 * HOUR)]
    book = []
    for i in range(90):
        mid = D(60_000 + i)
        half = D(str(round(rnd.uniform(1.5, 4.0), 1)))
        bids = [(mid - half - D(k * 3), D(str(round(rnd.uniform(0.05, 2), 4)))) for k in range(10)]
        asks = [(mid + half + D(k * 3), D(str(round(rnd.uniform(0.05, 2), 4)))) for k in range(10)]
        book.append((T0_ + i * MIN, mid - half, mid + half, bids, asks))
    return backtest.History(
        _aggregate(minutes, HOUR), [c for c in _aggregate(minutes, QUARTER) if c.open_ms >= T0_], funding, [T0_ + 5 * DAY + 18 * HOUR],
        minutes=backtest.MinuteBars.from_rows([m for m in minutes if m[0] >= T0_]), book=backtest.measure_book(book), source="market_database",
    )


HISTORIES = {
    "trending": lambda: walk_history(11, vol=0.00025, swing=0.00003),
    "choppy": lambda: walk_history(23, vol=0.00045, swing=0.00001),
    "whipsaw": lambda: walk_history(37, vol=0.0009, swing=0.00008),
}


def _tunings(preset: str) -> dict[str, dict[str, Any]]:
    base = tunings.defaults(preset, SETTINGS)
    wide = json.loads(json.dumps(base))
    wide.update(stop_atr=3.0, take_profit_atr=4.0, interval_s=3600)
    return {"default": base, "wide_hourly": wide}


def cases() -> Iterator[tuple[str, str, dict[str, Any], backtest.History, backtest.Costs]]:
    for name, build in HISTORIES.items():
        full = build()
        bare = backtest.History(full.hourly, full.quarters, full.funding, full.fomc)
        for preset in ("trend", "steady", "reversal"):
            for label, tuning in _tunings(preset).items():
                yield f"{name}/{preset}/{label}/minutes+book", preset, tuning, full, backtest.Costs.measured(INFO.taker_fee, full.book)
                yield f"{name}/{preset}/{label}/bars", preset, tuning, bare, backtest.Costs(INFO.taker_fee)


def replay(preset: str, tuning: dict[str, Any], history: backtest.History, costs: backtest.Costs, **options: Any) -> dict[str, Any]:
    return backtest.run(
        preset, tuning, history, start_ms=T0, end_ms=T0 + DAYS * DAY, equity=D(100), info=INFO,
        risk=tunings.risk_of(tuning, SETTINGS.risk), costs=costs, **options,
    )


TRADE_KEYS = ("side", "opened_ms", "closed_ms", "entry_price", "exit_price", "quantity", "reason", "pnl_usd", "fees_usd", "funding_usd")
SUMMARY_KEYS = ("trades", "wins", "win_rate", "net_usd", "net_pct", "max_drawdown_pct", "fees_usd", "funding_usd", "longest_losing_streak",
                "hold_btc_pct", "decisions", "rules_ready", "by_reason")


def comparable(result: dict[str, Any]) -> dict[str, Any]:
    """The parts of an answer the engine had before L1, R multiples aside (L1 measures R against the
    stop's real risk on purpose). Keys added since may sit beside them."""
    return {"from_ms": result["from_ms"], "to_ms": result["to_ms"], "start_equity": result["start_equity"], "end_equity": result["end_equity"],
            "summary": {key: result["summary"][key] for key in SUMMARY_KEYS}, "blocked": result["blocked"], "curve": result["curve"],
            "trades": [{key: trade[key] for key in TRADE_KEYS} for trade in result["trades"]]}

def digest(result: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(comparable(result), sort_keys=True, default=str).encode()).hexdigest()
