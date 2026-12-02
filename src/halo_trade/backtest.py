"""Replays a preset's rules over past market data: what the server's own rules would have entered,
and how each trade would have ended. For a wallet choosing or reviewing its settings.

Rules only. The model is left out: every entry the preset's rules allow is taken, and a position
ends only on its stop, its take-profit, the preset's exit rule, or the end of the test. So this
says what the rules and the risk limits do, not what the agent would have done.

The same code as the live path: `features.compute` for the hourly features, `strategies.evaluate`
for the rules, `sizing.compute` for the size and exits, and `limits.ENTRY_CHECKS` for every entry
check the account could fail (the chain and wallet checks are passed as healthy). Only the clock
and the data are replaced.

No look-ahead. At each decision time T the rules see the same 80 closed hourly candles the live
path would (each opened before T's hour), the funding rate settled by T, and the Fed meetings
known on the calendar. Fills use only bars that open at or after T. With the 1-minute bars (from
the market database) a 15-minute bar that reaches a stop or a take-profit is walked minute by
minute, so the one reached first decides, at that minute's close. Without them, or inside one
minute that reaches both, the stop is taken to have filled first.

Prices are Binance BTCUSDT futures: the analysis candles of the live service, used as the price of
the Injective market. Costs are the market's taker fee on both legs, the spread and the cost of
the order's size (measured on Injective's recorded mainnet book when there is enough of it, else
half an assumed spread), a little slippage, and Binance's settled funding while a position is open.
"""
from __future__ import annotations

import bisect
import hashlib
import statistics
import sys
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Optional, Sequence

from . import features as feat
from . import limits, sizing, strategies
from .chain.base import Candle, MarketInfo, Side
from .contracts import ErrorCode
from .config import WINDOW_MS, Risk

HOUR_MS = feat.HOUR_MS
QUARTER_MS = feat.QUARTER_MS
MINUTE_MS = 60_000
DAY_MS = 86_400_000
FOUR_HOURS_MS = 4 * HOUR_MS
FRAME_4H_HOURS = 240  # the hourly candles the live 4h frame is built from
EVENT_HORIZON_MS = 7 * DAY_MS  # the desk's: a Fed meeting further out than this is not in view
DAYS = (7, 30, 90)
DEFAULT_SPREAD_BPS = Decimal(8)  # Injective mainnet BTC/USDC, read from the market archive on 2026-11-11
DEFAULT_SLIPPAGE_BPS = Decimal(2)  # on top of half the spread, on every fill
HUGE = Decimal(10) ** 12  # book depth: the replay does not model running out of book
_TEN_THOUSAND = Decimal(10_000)
MAX_TRADES_SHOWN = 400
COST_SIZES_USD = (Decimal(100), Decimal(1_000), Decimal(10_000), Decimal(100_000))  # order sizes the book is measured at
MIN_BOOK_SAMPLES = 60  # an hour of snapshots at one a minute, before measured costs replace the assumed ones


def _exact(value: float) -> Decimal:
    """A stored price as the decimal it was written as (`repr` gives the shortest exact form)."""
    return Decimal(repr(float(value)))


def _canon(value: Decimal) -> str:
    return format(value.normalize(), "f")


@dataclass(frozen=True)
class MinuteBars:
    """1-minute bars as plain arrays, oldest first: ninety days are 130,000 bars, a few MB this way."""

    open_ms: array
    open: array
    high: array
    low: array
    close: array

    @classmethod
    def empty(cls) -> "MinuteBars":
        return cls(array("q"), array("d"), array("d"), array("d"), array("d"))

    @classmethod
    def from_rows(cls, rows: Iterable[tuple[int, float, float, float, float]]) -> "MinuteBars":
        bars = cls.empty()
        for row in sorted(rows, key=lambda row: row[0]):
            bars.add(*row)
        return bars

    def add(self, open_ms: int, o: float, h: float, l: float, c: float) -> None:
        """One more bar, after the last (a reader streaming them oldest first)."""
        if self.open_ms and open_ms <= self.open_ms[-1]:
            raise ValueError("minute bars must come oldest first, once each")
        self.open_ms.append(int(open_ms))
        self.open.append(float(o))
        self.high.append(float(h))
        self.low.append(float(l))
        self.close.append(float(c))

    def extend(self, rows: Sequence[tuple[int, float, float, float, float]]) -> None:
        """Many bars after the last, oldest first: one batch from a reader, checked as `add` checks."""
        if not rows:
            return
        times, opens, highs, lows, closes = zip(*rows)
        if (self.open_ms and times[0] <= self.open_ms[-1]) or any(later <= earlier for earlier, later in zip(times, times[1:])):
            raise ValueError("minute bars must come oldest first, once each")
        self.open_ms.extend(times)
        self.open.extend(opens)
        self.high.extend(highs)
        self.low.extend(lows)
        self.close.extend(closes)

    def join(self, later: "MinuteBars") -> None:
        """The bars of a later stretch, read apart (already in order), after these."""
        if len(later) and self.open_ms and later.open_ms[0] <= self.open_ms[-1]:
            raise ValueError("minute bars must come oldest first, once each")
        for name in ("open_ms", "open", "high", "low", "close"):
            getattr(self, name).extend(getattr(later, name))

    def __len__(self) -> int:
        return len(self.open_ms)

    def inside(self, start_ms: int, end_ms: int) -> list[Candle]:
        low = bisect.bisect_left(self.open_ms, start_ms)
        high = bisect.bisect_left(self.open_ms, end_ms, lo=low)
        return [
            Candle(self.open_ms[i], _exact(self.open[i]), _exact(self.high[i]), _exact(self.low[i]), _exact(self.close[i]))
            for i in range(low, high)
        ]


@dataclass(frozen=True)
class BookCosts:
    """What a market order cost on the recorded book. `moves` holds (size in USD, buying, selling): the
    median distance in bps from the mid to the average fill of that size, half the spread included."""

    spread_bps: Decimal
    moves: tuple[tuple[Decimal, Decimal, Decimal], ...]
    samples: int
    from_ms: int
    to_ms: int

    def move_bps(self, notional: Decimal, buying: bool) -> Decimal:
        column = 1 if buying else 2
        if notional <= self.moves[0][0]:
            return self.moves[0][column]
        for low, high in zip(self.moves, self.moves[1:]):
            if notional <= high[0]:
                return low[column] + (high[column] - low[column]) * (notional - low[0]) / (high[0] - low[0])
        return self.moves[-1][column]  # past the largest size the recorded levels filled: that size's cost (the answer says which)


Level = tuple[Decimal, Decimal]  # (price, quantity)
BookSample = tuple[int, Decimal, Decimal, Sequence[Level], Sequence[Level]]  # (seen ms, best bid, best ask, bids, asks)


def _fill_move_bps(levels: Sequence[Level], mid: Decimal, size_usd: Decimal, buying: bool) -> Optional[Decimal]:
    """How far from the mid a market order of `size_usd` fills on average, or None past the levels given."""
    left, cost, quantity = size_usd, Decimal(0), Decimal(0)
    for price, available in levels:
        if price <= 0 or available <= 0:
            continue
        take = min(available, left / price)
        cost += take * price
        quantity += take
        left -= take * price
        if left <= 0:
            break
    if left > 0 or quantity <= 0:
        return None
    average = cost / quantity
    return ((average - mid) if buying else (mid - average)) / mid * _TEN_THOUSAND


def measure_book(samples: Iterable[BookSample]) -> Optional[BookCosts]:
    """Costs from snapshots of the top of the book, or None with fewer than MIN_BOOK_SAMPLES good ones.
    A size is measured only while the recorded levels fill it in most snapshots."""
    rows = [sample for sample in samples if 0 < sample[1] < sample[2]]
    if len(rows) < MIN_BOOK_SAMPLES:
        return None
    spreads, books = [], []
    for _, bid, ask, bids, asks in rows:
        mid = (bid + ask) / 2
        spreads.append((ask - bid) / mid * _TEN_THOUSAND)
        books.append((mid, sorted(asks, key=lambda level: level[0]), sorted(bids, key=lambda level: level[0], reverse=True)))
    moves = []
    for size in COST_SIZES_USD:
        buys = [move for mid, asks, _ in books if (move := _fill_move_bps(asks, mid, size, True)) is not None]
        sells = [move for mid, _, bids in books if (move := _fill_move_bps(bids, mid, size, False)) is not None]
        if 2 * len(buys) < len(books) or 2 * len(sells) < len(books):
            break
        moves.append((size, _round(statistics.median(buys)), _round(statistics.median(sells))))
    if not moves:
        return None
    return BookCosts(_round(statistics.median(spreads)), tuple(moves), len(rows), min(row[0] for row in rows), max(row[0] for row in rows))


def _round(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"))


@dataclass(frozen=True)
class History:
    """What a replay reads. Hourly candles reach far enough back for the warm-up before `start_ms`."""

    hourly: Sequence[Candle]
    quarters: Sequence[Candle]
    funding: Sequence[tuple[int, Decimal]]  # (settled at ms, rate per interval): what an open position pays
    fomc: Optional[Sequence[int]]  # decision times in ms, or None when the calendar is unknown
    minutes: Optional[MinuteBars] = None  # for exits inside a 15-minute bar; None: the 15-minute rule
    book: Optional[BookCosts] = None  # measured costs; None: the assumed ones
    source: str = "binance_api"  # or "market_database"
    digest: str = ""  # of everything above but the calendar, once read (`content_digest`)
    # The funding the decisions read, as the live desk does (Binance and other exchanges, per 8 h),
    # when the funding paid is another venue's (Injective's hourly): None, the same as `funding`.
    desk_funding: Optional[Sequence[tuple[int, Decimal]]] = None
    funding_source: str = "binance"  # or "injective": its hourly rates, and before them Binance's plus `funding_premium`
    funding_premium: Optional[Decimal] = None  # a year, added to Binance's rates before Injective's begin


def _little_endian(values: array) -> bytes:
    if sys.byteorder == "little":
        return values.tobytes()
    swapped = array(values.typecode, values)
    swapped.byteswap()
    return swapped.tobytes()


def content_digest(history: History) -> str:
    """A hash of the bars, funding and measured costs a replay reads: the same data, the same hash,
    wherever it was read from. The Fed calendar is added per answer (`data_version`)."""
    digest = hashlib.sha256()
    for name, candles in (("1h", history.hourly), ("15m", history.quarters)):
        digest.update(name.encode())
        for c in sorted(candles, key=lambda candle: candle.open_ms):
            digest.update(f"{c.open_ms},{_canon(c.open)},{_canon(c.high)},{_canon(c.low)},{_canon(c.close)};".encode())
    digest.update(b"funding")
    for when, rate in sorted(history.funding):
        digest.update(f"{when},{_canon(rate)};".encode())
    if history.desk_funding is not None:
        digest.update(b"desk funding")
        for when, rate in sorted(history.desk_funding):
            digest.update(f"{when},{_canon(rate)};".encode())
    if history.minutes is not None:
        digest.update(b"1m")
        for column in (history.minutes.open_ms, history.minutes.open, history.minutes.high, history.minutes.low, history.minutes.close):
            digest.update(_little_endian(column))
    if history.book is not None:
        book = history.book
        digest.update(f"book,{_canon(book.spread_bps)},{book.samples},{book.from_ms},{book.to_ms};".encode())
        for size, buy, sell in book.moves:
            digest.update(f"{_canon(size)},{_canon(buy)},{_canon(sell)};".encode())
    return digest.hexdigest()


@dataclass(frozen=True)
class Costs:
    taker_fee: Decimal
    spread_bps: Decimal = DEFAULT_SPREAD_BPS
    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS
    book: Optional[BookCosts] = None

    @classmethod
    def measured(cls, taker_fee: Decimal, book: BookCosts) -> "Costs":
        return cls(taker_fee, spread_bps=book.spread_bps, book=book)

    def fill(self, price: Decimal, buying: bool, notional: Optional[Decimal] = None) -> Decimal:
        """A market fill, always against the trader: the measured cost of this size on the book (or half
        the assumed spread), and the slippage on top for the book moving before the order lands."""
        if self.book is not None and notional is not None:
            bps = self.book.move_bps(notional, buying) + self.slippage_bps
        else:
            bps = self.spread_bps / 2 + self.slippage_bps
        move = price * bps / _TEN_THOUSAND
        return price + move if buying else price - move


def data_version(history: History, costs: Costs) -> str:
    """Names the data and cost inputs of one answer: two answers with the same version and the same
    settings are the same replay."""
    digest = hashlib.sha256(history.digest.encode())
    digest.update(f"fomc,{','.join(str(when) for when in (history.fomc or ()))};".encode())
    digest.update(f"costs,{_canon(costs.taker_fee)},{_canon(costs.spread_bps)},{_canon(costs.slippage_bps)}".encode())
    return digest.hexdigest()[:16]


@dataclass
class Trade:
    side: str
    opened_ms: int
    entry_price: Decimal
    quantity: Decimal
    stop_price: Decimal
    take_price: Optional[Decimal]
    risk_usd: Decimal  # the size budget: the worst case (entry at the collar, the stop at its worst fill)
    fees: Decimal
    funding: Decimal = Decimal(0)
    closed_ms: Optional[int] = None
    exit_price: Optional[Decimal] = None
    reason: Optional[str] = None
    pnl: Optional[Decimal] = None
    stop_risk: Decimal = Decimal(0)  # what a fill at the stop loses, both fees in: one R
    first_stop: Optional[Decimal] = None  # where the stop started, when a trail moves it
    trail: Optional[Decimal] = None  # research: the stop follows the best price by this distance
    best: Optional[Decimal] = None  # the best price since entry, for the trail

    def as_json(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "opened_ms": self.opened_ms,
            "closed_ms": self.closed_ms,
            "entry_price": _text(self.entry_price, 2),
            "exit_price": _text(self.exit_price, 2),
            "quantity": str(self.quantity),
            "reason": self.reason,
            "stop_price": _text(self.stop_price if self.first_stop is None else self.first_stop, 2),  # where it was placed
            "take_price": None if self.take_price is None else _text(self.take_price, 2),
            **({} if self.trail is None else {"last_stop": _text(self.stop_price, 2)}),  # a trailed stop: where it ended
            "pnl_usd": _text(self.pnl, 4),
            "fees_usd": _text(self.fees, 4),
            "funding_usd": _text(self.funding, 4),
            "risk_usd": _text(self.stop_risk, 4),
            "r": None if self.pnl is None or self.stop_risk <= 0 else round(float(self.pnl / self.stop_risk), 2),
        }


@dataclass
class _Account:
    equity: Decimal
    risk: limits.RiskState
    trade: Optional[Trade] = None
    closed: list[Trade] = field(default_factory=list)
    curve: list[tuple[int, Decimal]] = field(default_factory=list)  # equity plus what earlier periods carried
    blocked: dict[str, int] = field(default_factory=dict)
    ready: int = 0  # decision times the rules said yes
    decisions: int = 0
    stopped_ms: Optional[int] = None  # the first entry the drawdown limit refused: nothing after it is tested
    carried: Decimal = Decimal(0)  # with restarts: the profit and loss of the periods before this one
    segments: list[dict[str, Any]] = field(default_factory=list)
    segment_closed: int = 0
    segment_curve: int = 0
    segment_stopped_ms: Optional[int] = None
    decision_log: Optional[list[dict[str, Any]]] = None
    checks: tuple[Any, ...] = ()  # the live entry checks, or for research without the menu check
    trail_r: Optional[Decimal] = None  # research: a trailing stop this many times the first stop's distance
    tick: Decimal = Decimal(0)


def _text(value: Optional[Decimal], places: int) -> Optional[str]:
    return None if value is None else str(round(value, places))


def _float(value: Decimal) -> float:
    return float(value)


class Market:
    """Look-ups over one history, each answering only with what was known at the time asked.

    Built once (`prepare`) and reused by every replay on the same history: the hourly features and
    the 4-hour frame depend on the bars and the costs, never on a preset or its settings, so a sweep
    works them out once."""

    def __init__(self, history: History) -> None:
        self.source = history.hourly  # a replay checks it is handed the market of its own history
        self.hourly = sorted(history.hourly, key=lambda candle: candle.open_ms)
        self.quarters = sorted(history.quarters, key=lambda candle: candle.open_ms)
        self.quarter_at = {candle.open_ms: index for index, candle in enumerate(self.quarters)}
        self.funding = sorted(history.funding)
        self.funding_times = [when for when, _ in self.funding]
        self.desk_funding = sorted(history.desk_funding) if history.desk_funding is not None else self.funding
        self.desk_funding_times = [when for when, _ in self.desk_funding]
        self.minutes = history.minutes
        self._hour_opens = [candle.open_ms for candle in self.hourly]
        # The 4-hour bars the hourly candles fall in: where each ends, and the index of its last candle.
        starts: list[int] = []
        self._group_last: list[int] = []
        for index, candle in enumerate(self.hourly):
            start = candle.open_ms - candle.open_ms % FOUR_HOURS_MS
            if starts and starts[-1] == start:
                self._group_last[-1] = index
            else:
                starts.append(start)
                self._group_last.append(index)
        self._group_end = [start + FOUR_HOURS_MS for start in starts]
        self._features: dict[tuple[int, Decimal, Decimal], Optional[feat.Features]] = {}
        self._frames: dict[int, Optional[str]] = {}
        self._trends: dict[tuple[int, int], Optional[str]] = {}

    def _closed_before(self, hour_start: int, count: int) -> list[Candle]:
        """The `count` newest hourly candles that opened before `hour_start`, as the live read sees them."""
        end = self._first_at_or_after(hour_start)
        return self.hourly[max(0, end - count):end]

    def _first_at_or_after(self, ms: int) -> int:
        return bisect.bisect_left(self._hour_opens, ms)

    def features(self, now_ms: int, costs: Costs) -> Optional[feat.Features]:
        hour = now_ms - now_ms % HOUR_MS
        key = (hour, costs.taker_fee, costs.spread_bps)
        if key not in self._features:
            window = self._closed_before(hour, feat.CANDLES_TO_REQUEST)
            try:
                mark = window[-1].close if window else Decimal(0)
                half = mark * costs.spread_bps / 2 / _TEN_THOUSAND
                self._features[key] = feat.compute(window, hour, costs.taker_fee, mark - half, mark + half)
            except (feat.InsufficientData, ArithmeticError):
                self._features[key] = None
        return self._features[key]

    def frame_4h_trend(self, now_ms: int) -> Optional[str]:
        """The live 4h frame: the closed 4-hour bars among the last 240 closed hourly candles, each
        closing on its last candle, then the EMAs. The same bars come round for four hours running,
        so their trend is worked out once."""
        hour = now_ms - now_ms % HOUR_MS
        if hour not in self._frames:
            end = self._first_at_or_after(hour)
            first = bisect.bisect_left(self._group_last, max(0, end - FRAME_4H_HOURS))  # a candle in the window
            last = bisect.bisect_right(self._group_end, hour)  # closed by `hour`
            if (first, last) not in self._trends:
                closes = [self.hourly[self._group_last[group]].close for group in range(first, last)]
                try:
                    self._trends[(first, last)] = feat.trend_of(feat.ema(closes, feat.EMA_FAST), feat.ema(closes, feat.EMA_SLOW))
                except (feat.InsufficientData, ArithmeticError):
                    self._trends[(first, last)] = None
            self._frames[hour] = self._trends[(first, last)]
        return self._frames[hour]

    def warm(self, hours: Iterable[int], costs: Costs) -> None:
        """Works out the features and the 4-hour frame for these hours now, so replays only look them up."""
        for hour in hours:
            self.features(hour, costs)
            self.frame_4h_trend(hour)

    def known(self, hours: Iterable[int], costs: Costs) -> tuple[dict[tuple[int, Decimal, Decimal], Optional[feat.Features]], dict[int, Optional[str]]]:
        """What `warm` worked out for these hours, for another process's market of the same history."""
        hours = list(hours)
        return {key: self._features[key] for key in ((hour, costs.taker_fee, costs.spread_bps) for hour in hours)}, {hour: self._frames[hour] for hour in hours}

    def absorb(self, features: dict[tuple[int, Decimal, Decimal], Optional[feat.Features]], frames: dict[int, Optional[str]]) -> None:
        """Look-ups another process worked out (`known`) on a market of the same history."""
        self._features.update(features)
        self._frames.update(frames)

    def funding_bps(self, now_ms: int) -> Optional[float]:
        """The newest rate settled by now, in basis points per interval, as the desk reports funding."""
        settled = bisect.bisect_right(self.desk_funding_times, now_ms)
        return None if settled == 0 else round(float(self.desk_funding[settled - 1][1] * _TEN_THOUSAND), 3)

    def quarter(self, open_ms: int) -> Optional[Candle]:
        index = self.quarter_at.get(open_ms)
        return None if index is None else self.quarters[index]

    def bar_at(self, ms: int) -> Optional[Candle]:
        """The bar a decision at `ms` is priced from: its 15-minute bar on the grid, else its minute."""
        if ms % QUARTER_MS == 0:
            return self.quarter(ms)
        if self.minutes is None:
            return None
        found = self.minutes.inside(ms, ms + MINUTE_MS)
        return found[0] if found else None


def prepare(history: History) -> Market:
    """The look-ups for every replay on `history`: pass the result to `run(market=...)`."""
    return Market(history)


def _fomc_in_hours(fomc: Optional[list[int]], now_ms: int) -> Optional[float]:
    if not fomc:
        return None
    index = bisect.bisect_right(fomc, now_ms)
    if index == len(fomc) or fomc[index] - now_ms > EVENT_HORIZON_MS:
        return None
    return round((fomc[index] - now_ms) / HOUR_MS, 1)


def _state(features: feat.Features, position_side: Optional[str], floats: Optional[dict[int, SimpleNamespace]] = None) -> SimpleNamespace:
    """The two parts of the live state the rules read, as the floats the live state carries. An
    hour's features serve every decision in it: `floats` keeps their floats (by the features
    object, which the market holds for the whole replay), and the rules only read them."""
    numbers = None if floats is None else floats.get(id(features))
    if numbers is None:
        numbers = SimpleNamespace(
            atr_1h=_float(features.atr_1h),
            atr_1h_pct=_float(features.atr_1h_pct),
            trend=features.trend,
            ret_1h_pct=_float(features.ret_1h_pct),
            ret_4h_pct=_float(features.ret_4h_pct),
            ret_24h_pct=_float(features.ret_24h_pct),
            volatility_ratio=_float(features.volatility_ratio),
            round_trip_cost_bps=_float(features.round_trip_cost_bps),
        )
        if floats is not None:
            floats[id(features)] = numbers
    return SimpleNamespace(features=numbers, position=None if position_side is None else SimpleNamespace(side=position_side))


def _view(market: Market, fomc: Optional[list[int]], now_ms: int) -> dict[str, Any]:
    """The desk values the rules read. The news analyst's event risk has no past record: unknown."""
    return {"event_risk": None, "fomc_in_hours": _fomc_in_hours(fomc, now_ms), "funding_avg_bps": market.funding_bps(now_ms), "now_ms": now_ms}


def _close(account: _Account, at_ms: int, price: Decimal, reason: str, costs: Costs, risk: Risk) -> None:
    trade = account.trade
    assert trade is not None
    sign = Decimal(1) if trade.side == "long" else Decimal(-1)
    exit_fee = trade.quantity * price * costs.taker_fee
    trade.fees += exit_fee
    trade.closed_ms, trade.exit_price, trade.reason = at_ms, price, reason
    trade.pnl = sign * (price - trade.entry_price) * trade.quantity - trade.fees + trade.funding
    account.equity += trade.pnl
    account.closed.append(trade)
    account.trade = None
    account.curve.append((at_ms, account.carried + account.equity))
    # The live rule: a stop, or any loss that was not a take-profit, rests the account for a while.
    if reason == "stop" or (reason != "take_profit" and trade.pnl < 0):
        until = at_ms // WINDOW_MS + 1 + risk.cooldown_windows
        account.risk = limits.RiskState(account.risk.day_id, account.risk.day_start_equity, account.risk.peak_equity, max(account.risk.cooldown_until_window, until))


def _walk_bar(account: _Account, bar: Candle, costs: Costs, risk: Risk, minutes: Optional[MinuteBars] = None, length: int = QUARTER_MS) -> None:
    """A stop or take-profit inside one bar. A gap past the level fills at the bar's open.

    With minutes, a 15-minute bar that reaches either level is walked minute by minute and the first
    minute to reach one decides. If the minutes on record never reach it (one is missing), or one
    minute reaches both, the stop counts, as it does without minutes."""
    trade = account.trade
    if trade is None:
        return
    long = trade.side == "long"
    stop_hit = bar.low <= trade.stop_price if long else bar.high >= trade.stop_price
    take_hit = trade.take_price is not None and (bar.high >= trade.take_price if long else bar.low <= trade.take_price)
    if not (stop_hit or take_hit):
        return
    if minutes is not None and length > MINUTE_MS:
        for minute in minutes.inside(bar.open_ms, bar.open_ms + length):
            _walk_bar(account, minute, costs, risk, None, MINUTE_MS)
            if account.trade is None:
                return
    if stop_hit:  # first, also when the bar reached both
        level = min(trade.stop_price, bar.open) if long else max(trade.stop_price, bar.open)
        _close(account, bar.open_ms + length, costs.fill(level, buying=not long, notional=trade.quantity * level), "stop", costs, risk)
    elif take_hit:
        take = trade.take_price
        _close(account, bar.open_ms + length, costs.fill(take, buying=not long, notional=trade.quantity * take), "take_profit", costs, risk)


def _trail(account: _Account, high: Decimal, low: Decimal) -> None:
    """Research: moves an open trade's stop after a bar, the trail's distance from the best price
    since entry, and only ever towards the price. The bar itself was judged on the stop it started
    with, so nothing inside a bar sees where the bar went; the live service would move its stop
    order once a quarter-hour in the same way."""
    trade = account.trade
    if trade is None or trade.trail is None:
        return
    tick = account.tick
    if trade.side == "long":
        trade.best = max(trade.best, high)
        level = trade.best - trade.trail
        level = (level / tick).to_integral_value(rounding="ROUND_FLOOR") * tick if tick > 0 else level
        if level > trade.stop_price:
            trade.stop_price = level
    else:
        trade.best = min(trade.best, low)
        level = trade.best + trade.trail
        level = (level / tick).to_integral_value(rounding="ROUND_CEILING") * tick if tick > 0 else level
        if level < trade.stop_price:
            trade.stop_price = level


def _pay_funding(account: _Account, market: Market, start_ms: int, end_ms: int) -> None:
    """Funding settled in (start, end] on an open position, at the 15-minute bar's open."""
    trade = account.trade
    if trade is None:
        return
    sign = Decimal(1) if trade.side == "long" else Decimal(-1)
    first = bisect.bisect_right(market.funding_times, start_ms)
    for index in range(first, bisect.bisect_right(market.funding_times, end_ms)):
        when, rate = market.funding[index]
        bar = market.quarter(when - when % QUARTER_MS)
        price = bar.open if bar is not None else trade.entry_price
        trade.funding -= sign * rate * trade.quantity * price  # a long pays a positive rate


def _walk_span(account: _Account, market: Market, start_ms: int, end_ms: int, costs: Costs, risk: Risk) -> None:
    """An open position from `start_ms` to `end_ms`: its funding, stop and take-profit. Whole
    15-minute bars as one bar each (refined by their minutes when they reach a level); the part of a
    bar a decision off the grid cuts, by its minutes alone."""
    at = start_ms
    while at < end_ms and account.trade is not None:
        bar_start = at - at % QUARTER_MS
        if at == bar_start and bar_start + QUARTER_MS <= end_ms:
            bar = market.quarter(bar_start)
            if bar is not None:
                _pay_funding(account, market, bar_start, bar_start + QUARTER_MS)
                _walk_bar(account, bar, costs, risk, market.minutes)
                _trail(account, bar.high, bar.low)
            at = bar_start + QUARTER_MS
        else:
            until = min(end_ms, bar_start + QUARTER_MS)
            _pay_funding(account, market, at, until)
            high = low = None
            for minute in market.minutes.inside(at, until) if market.minutes is not None else ():
                _walk_bar(account, minute, costs, risk, None, MINUTE_MS)
                if account.trade is None:
                    break
                high = minute.high if high is None else max(high, minute.high)
                low = minute.low if low is None else min(low, minute.low)
            if high is not None and until % QUARTER_MS == 0:
                _trail(account, high, low)
            at = until


def _try_entry(
    account: _Account, preset_id: str, tuning: dict[str, Any], features: feat.Features, setup: strategies.Setup,
    bar: Candle, now_ms: int, costs: Costs, risk: Risk, info: MarketInfo,
) -> Optional[str]:
    """An entry through the live checks. Returns the refusal's code, or None when it was entered."""
    side = Side(setup.side)
    mark = bar.open
    take_atr = None if setup.take_profit_atr is None else Decimal(str(setup.take_profit_atr))
    day_budget = max(Decimal(0), account.equity - account.risk.day_start_equity * (1 - risk.daily_loss))
    sized = sizing.compute(side, account.equity, mark, features.atr_1h, Decimal(str(setup.stop_atr)), take_atr, info, risk, day_budget)
    window = now_ms // WINDOW_MS
    inputs = limits.EntryInputs(
        now_ms=now_ms, window_id=window, user_id=0, kill_switch=False, user_status="active", grant_ok=True, gas_ok=True,
        market_as_of_ms=now_ms, observation=limits.ObservationView(0, window, now_ms),
        side=side.value, stop_atr=Decimal(str(setup.stop_atr)), take_profit_atr=take_atr,
        has_position=False, window_used=False, cooldown_until_window=account.risk.cooldown_until_window,
        equity=account.equity, day_start_equity=account.risk.day_start_equity, peak_equity=account.risk.peak_equity,
        daily_loss_limit=risk.daily_loss, max_drawdown=risk.max_drawdown, max_equity_usd=risk.max_equity_usd,
        take_profit_bps=limits.take_profit_bps(mark, sized.take_profit_price), round_trip_cost_bps=features.round_trip_cost_bps,
        min_tp_cost_mult=risk.min_tp_cost_mult, quantity=sized.quantity, notional=sized.notional, min_notional=info.min_notional,
        margin_needed=sized.margin_needed, available=account.equity, book_depth_usd=HUGE, exit_depth_usd=HUGE,
        stop_price=sized.stop_price, stop_worst_notional=sized.quantity * sized.stop_worst_price, worst_loss=sized.worst_loss,
    )
    rejection = next((found for check in account.checks if (found := check(inputs)) is not None), None)
    if rejection is not None:
        code = rejection.code.value
        account.blocked[code] = account.blocked.get(code, 0) + 1
        if code == STOPPED_CODE:
            account.stopped_ms = now_ms if account.stopped_ms is None else account.stopped_ms
            account.segment_stopped_ms = now_ms if account.segment_stopped_ms is None else account.segment_stopped_ms
        return code
    price = costs.fill(mark, buying=side is Side.LONG, notional=sized.notional)
    stop_risk = sized.quantity * abs(price - sized.stop_price) + sized.quantity * (price + sized.stop_price) * costs.taker_fee
    account.trade = Trade(
        side=side.value, opened_ms=now_ms, entry_price=price, quantity=sized.quantity, stop_price=sized.stop_price,
        take_price=sized.take_profit_price, risk_usd=sized.risk_usd, fees=sized.quantity * price * costs.taker_fee, stop_risk=stop_risk,
    )
    if account.trail_r is not None:
        account.trade.first_stop = sized.stop_price
        account.trade.trail = abs(price - sized.stop_price) * account.trail_r
        account.trade.best = price
    return None


STOPPED_CODE = "DRAWDOWN_LIMIT"  # the live limit that ends trading for good: peak equity never comes back without trades
RESTARTS = ("month", "quarter")


def _off_menu_checks() -> tuple[Any, ...]:
    """The live entry checks with the menu check reduced to the side: research on stops the menus do not offer."""
    def side_only(x: limits.EntryInputs) -> Optional[limits.Rejection]:
        return None if x.side in ("long", "short") else limits.Rejection(ErrorCode.INVALID_INTENT, "side=long|short")

    return tuple(side_only if check is limits.check_intent_menu else check for check in limits.ENTRY_CHECKS)


def _by_month(trades: list[Trade], start_ms: int, end_ms: int, stopped_ms: Optional[int]) -> list[dict[str, Any]]:
    """Calendar months (UTC), each with the trades that closed in it: the periods of a replay with no restart."""
    out, at = [], start_ms
    while at < end_ms:
        until = min(end_ms, _next_restart(at, "month"))
        closed = [t for t in trades if t.closed_ms is not None and at < t.closed_ms <= until]
        net = sum((t.pnl for t in closed if t.pnl is not None), Decimal(0))
        out.append({
            "from_ms": at, "to_ms": until, "trades": len(closed), "wins": sum(1 for t in closed if t.pnl is not None and t.pnl > 0),
            "net_usd": _text(net, 2), "net_pct": None, "max_drawdown_pct": None,
            "stopped_ms": stopped_ms if stopped_ms is not None and at <= stopped_ms < until else None,
        })
        at = until
    return out


def _next_restart(ms: int, every: str) -> int:
    """The first day (UTC) of the month or quarter after the one `ms` is in."""
    day = datetime.fromtimestamp(ms / 1000, timezone.utc)
    months = 1 if every == "month" else 3
    index = (day.year * 12 + day.month - 1) // months * months + months
    year, month = divmod(index, 12)
    return int(datetime(year, month + 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _segment(account: _Account, start_ms: int, end_ms: int, equity: Decimal) -> dict[str, Any]:
    """One period of a replay with restarts: its own result, from the starting size."""
    trades = account.closed[account.segment_closed:]
    peak, worst = equity, Decimal(0)
    for _, value in account.curve[account.segment_curve:]:
        value -= account.carried
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak if peak > 0 else Decimal(0))
    net = account.equity - equity
    return {
        "from_ms": start_ms, "to_ms": end_ms, "trades": len(trades), "wins": sum(1 for trade in trades if trade.pnl is not None and trade.pnl > 0),
        "net_usd": _text(net, 2), "net_pct": None if equity <= 0 else round(float(net / equity * 100), 2),
        "max_drawdown_pct": round(float(worst * 100), 2), "stopped_ms": account.segment_stopped_ms,
    }


def _restart(account: _Account, at_ms: int, bar: Candle, costs: Costs, risk: Risk, equity: Decimal, segment_start: int) -> None:
    """Ends a period: closes what is open at this bar's open, notes the period, starts again from `equity`."""
    if account.trade is not None:
        long = account.trade.side == "long"
        _close(account, at_ms, costs.fill(bar.open, buying=not long, notional=account.trade.quantity * bar.open), "period_end", costs, risk)
    account.segments.append(_segment(account, segment_start, at_ms, equity))
    account.carried += account.equity - equity
    account.equity = equity
    account.risk = limits.RiskState(at_ms // DAY_MS, equity, equity)
    account.segment_closed, account.segment_curve, account.segment_stopped_ms = len(account.closed), len(account.curve), None


def _log_entry(decision: int, side: Optional[str], features: feat.Features, setup: strategies.Setup, frame: Optional[str], view: dict[str, Any], action: str) -> dict[str, Any]:
    return {
        "t": decision, "position": side, "ready": setup.ready, "side": setup.side, "exit": setup.exit_signal,
        "checks": [[check.get("id"), check.get("ok"), check.get("value")] for check in setup.checks],
        "features": {
            "atr_1h_pct": round(_float(features.atr_1h_pct), 4), "trend": features.trend, "ret_1h_pct": round(_float(features.ret_1h_pct), 3),
            "ret_4h_pct": round(_float(features.ret_4h_pct), 3), "ret_24h_pct": round(_float(features.ret_24h_pct), 3),
            "volatility_ratio": round(_float(features.volatility_ratio), 3), "round_trip_cost_bps": round(_float(features.round_trip_cost_bps), 2),
        },
        "frame_4h": frame, "funding_bps": view["funding_avg_bps"], "fomc_in_hours": view["fomc_in_hours"], "action": action,
    }


def run(
    preset_id: str,
    tuning: dict[str, Any],
    history: History,
    *,
    start_ms: int,
    end_ms: int,
    equity: Decimal,
    info: MarketInfo,
    risk: Risk,
    costs: Costs,
    market: Optional[Market] = None,
    offset_minutes: int = 0,
    restart: Optional[str] = None,
    log: bool = False,
    rules: Optional[Callable[..., strategies.Setup]] = None,
    max_trades: Optional[int] = MAX_TRADES_SHOWN,
    trail_r: Optional[float] = None,
    menus: bool = True,
) -> dict[str, Any]:
    """One replay. Decision times step by the wallet's interval on the 15-minute grid from `start_ms`.

    The options are for research and leave a plain replay as it was:
      market          the look-ups `prepare(history)` made, so a sweep works the features out once
      offset_minutes  every decision that many minutes (1 to 14) later, priced from its minute: how
                      much a result owes to the moment the clock happened to strike; needs the minutes
      restart         "month" or "quarter": at each one's start, close what is open, note the period
                      and start again from `equity`. The live drawdown limit stops an account for good,
                      and without restarts nothing after that day is tested ("stopped_ms" says when).
      log             every decision: what the rules saw and what was done (for the replay screen)
      rules           in place of the preset's rules, called as `strategies.evaluate` is: for a
                      baseline (random entries with the same exits, sizing and limits)
      max_trades      how many of the newest trades the answer lists; None for all of them
      trail_r         a trailing stop: after each 15-minute bar the stop follows the best price since
                      entry at this many times the first stop's distance, never back (the live service
                      does not trail yet)
      menus           False lets `rules` set a stop or take-profit off the live menus (research for a
                      wider menu; the live entry checks refuse them)

    The view the rules read carries the decision time (`now_ms`). With no restart the answer also
    holds `by_month`: each calendar month's result from the trades that closed in it, as periods.
    """
    if market is None:
        market = Market(history)
    elif market.source is not history.hourly:
        raise ValueError("the market was prepared from another history")
    if not 0 <= offset_minutes < QUARTER_MS // MINUTE_MS:
        raise ValueError("offset_minutes is 0 to 14")
    if offset_minutes and history.minutes is None:
        raise ValueError("decisions off the 15-minute grid need the 1-minute bars")
    if restart is not None and restart not in RESTARTS:
        raise ValueError(f"restart is one of {RESTARTS}")
    fomc = None if history.fomc is None else sorted(history.fomc)
    interval_ms = max(WINDOW_MS, int(tuning.get("interval_s", 900)) * 1000)
    start = start_ms - start_ms % WINDOW_MS
    account = _Account(
        equity=equity, risk=limits.RiskState(start // DAY_MS, equity, equity), decision_log=[] if log else None,
        checks=limits.ENTRY_CHECKS if menus else _off_menu_checks(), trail_r=None if trail_r is None else Decimal(str(trail_r)), tick=info.price_tick,
    )
    account.curve.append((start, equity))
    next_restart = None if restart is None else _next_restart(start, restart)
    merged = strategies.with_defaults(preset_id, tuning) if rules is None else None  # the same for every decision
    floats: dict[int, SimpleNamespace] = {}
    segment_start = start
    decision = start + offset_minutes * MINUTE_MS
    cursor = start  # where the open position was last walked to
    while decision < end_ms:
        # Before this decision: an open position's funding, stop and take-profit.
        _walk_span(account, market, cursor, decision, costs, risk)
        cursor = decision
        bar = market.bar_at(decision)
        if next_restart is not None and decision >= next_restart and bar is not None:
            _restart(account, decision, bar, costs, risk, equity, segment_start)
            segment_start, next_restart = decision, _next_restart(decision, restart)
        features = market.features(decision, costs) if bar is not None else None
        if features is not None:
            day = decision // DAY_MS
            if day != account.risk.day_id:  # the live day rolls on the flat balance it starts with
                account.risk = limits.RiskState(day, account.equity, max(account.risk.peak_equity, account.equity), account.risk.cooldown_until_window)
            account.risk = limits.RiskState(account.risk.day_id, account.risk.day_start_equity, max(account.risk.peak_equity, account.equity), account.risk.cooldown_until_window)
            account.decisions += 1
            side = None if account.trade is None else account.trade.side
            frame = market.frame_4h_trend(decision)
            view = _view(market, fomc, decision)
            state, pack = _state(features, side, floats), {"frames": {"4h": {"trend": frame}}}
            setup = strategies.evaluate_merged(preset_id, state, view, pack, merged) if rules is None else rules(preset_id, state, view, pack, tuning)
            action = "waited"
            if account.trade is not None:
                action = "held"
                # The live exit rule only reads a bar that closed after the entry.
                opened_this_hour = account.trade.opened_ms >= decision - decision % HOUR_MS
                if setup.exit_signal is True and not opened_this_hour:
                    long = account.trade.side == "long"
                    quantity = account.trade.quantity
                    _close(account, decision, costs.fill(bar.open, buying=not long, notional=quantity * bar.open), "exit_rule", costs, risk)
                    action = "exit_rule"
            elif setup.ready:
                account.ready += 1
                action = _try_entry(account, preset_id, tuning, features, setup, bar, decision, costs, risk, info) or "entered"
            if account.decision_log is not None:
                account.decision_log.append(_log_entry(decision, side, features, setup, frame, view, action))
        decision += interval_ms
    _walk_span(account, market, cursor, end_ms, costs, risk)
    if account.trade is not None:
        last = next((candle for candle in reversed(market.quarters) if candle.open_ms < end_ms), None)
        if last is not None:
            long = account.trade.side == "long"
            price = costs.fill(last.close, buying=not long, notional=account.trade.quantity * last.close)
            _close(account, min(end_ms, last.open_ms + QUARTER_MS), price, "end", costs, risk)
    if restart is not None:
        account.segments.append(_segment(account, segment_start, end_ms, equity))
    if account.curve[-1][0] < end_ms:
        account.curve.append((end_ms, account.carried + account.equity))
    return _report(account, market, start, end_ms, equity, restart, max_trades)


def _report(account: _Account, market: Market, start_ms: int, end_ms: int, equity: Decimal, restart: Optional[str] = None, max_trades: Optional[int] = MAX_TRADES_SHOWN) -> dict[str, Any]:
    trades = account.closed
    wins = [trade for trade in trades if trade.pnl is not None and trade.pnl > 0]
    final = account.carried + account.equity
    net = final - equity
    peak, worst = equity, Decimal(0)
    for _, value in account.curve:
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak if peak > 0 else Decimal(0))
    inside = [candle for candle in market.quarters if start_ms <= candle.open_ms < end_ms]
    hold_pct = None
    if inside:
        hold_pct = round(float((inside[-1].close - inside[0].open) / inside[0].open * 100), 2)
    streak = longest = 0
    for trade in trades:
        streak = streak + 1 if trade.pnl is not None and trade.pnl < 0 else 0
        longest = max(longest, streak)
    rs = [float(trade.pnl / trade.stop_risk) for trade in trades if trade.pnl is not None and trade.stop_risk > 0]
    reasons = ("take_profit", "stop", "exit_rule", "end") + (("period_end",) if restart is not None else ())
    report: dict[str, Any] = {
        "from_ms": start_ms,
        "to_ms": end_ms,
        "start_equity": _text(equity, 2),
        "end_equity": _text(final, 2),
        "summary": {
            "trades": len(trades),
            "wins": len(wins),
            "win_rate": None if not trades else round(len(wins) / len(trades), 3),
            "net_usd": _text(net, 2),
            "net_pct": None if equity <= 0 else round(float(net / equity * 100), 2),
            "max_drawdown_pct": round(float(worst * 100), 2),
            "avg_r": None if not rs else round(sum(rs) / len(rs), 2),
            "best_r": None if not rs else round(max(rs), 2),
            "worst_r": None if not rs else round(min(rs), 2),
            "fees_usd": _text(sum((trade.fees for trade in trades), Decimal(0)), 2),
            "funding_usd": _text(sum((trade.funding for trade in trades), Decimal(0)), 2),
            "longest_losing_streak": longest,
            "hold_btc_pct": hold_pct,
            "decisions": account.decisions,
            "rules_ready": account.ready,
            "by_reason": {reason: sum(1 for trade in trades if trade.reason == reason) for reason in reasons},
            "stopped_ms": account.stopped_ms,
        },
        "blocked": dict(sorted(account.blocked.items())),
        "curve": [[when, _text(value, 2)] for when, value in account.curve],
        "trades": [trade.as_json() for trade in (trades if max_trades is None else trades[-max_trades:] if max_trades > 0 else [])],
    }
    if restart is not None:
        # Each period starts again from `equity`: the result is the periods added up, and the drawdown
        # the worst one period saw (one summed curve can fall below zero and has no meaningful peak).
        report["restart"] = restart
        report["segments"] = account.segments
        report["summary"]["max_drawdown_pct"] = max((segment["max_drawdown_pct"] for segment in account.segments), default=0.0)
        report["summary"]["periods"] = len(account.segments)
        report["summary"]["periods_up"] = sum(1 for segment in account.segments if (segment["net_pct"] or 0) > 0)
    else:
        report["by_month"] = _by_month(trades, start_ms, end_ms, account.stopped_ms)
    if account.decision_log is not None:
        report["decisions"] = account.decision_log
    return report

def window_for(days: int, now_ms: int) -> tuple[int, int]:
    """The test period: whole hours, ending at the start of the current hour."""
    end = now_ms - now_ms % HOUR_MS
    return end - days * DAY_MS, end


def warmup_start(start_ms: int) -> int:
    """How far back the hourly candles must reach so the first decision sees a full live window."""
    return start_ms - (max(FRAME_4H_HOURS, feat.CANDLES_TO_REQUEST) + 24) * HOUR_MS

