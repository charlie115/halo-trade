"""The shadow books (docs/RUNBOOK.md 9g): research rules followed on Bitcoin and Ether, on live market
data, with no orders. Two books, side by side from their own start: the 20-day breakout (the first) and
the 30-day momentum (test 5, added 2026-11-12). (A first book on 15 coins was dropped before its first decision: on
Injective seven of them had no book at all and the rest cost 37 to 61 bps a spread.)

Every four hours, a quarter-hour after the decision (once its first 15-minute bar has closed), each
coin's book since the start is replayed by the backtest engine on Binance's bars and Injective's
hourly funding (what a position there pays; Binance's 8-hour rates before the 2026-11-12 release), and
what the replay says is added to `lab.shadow_ticks`: the result so far, the open position and what
the rule saw. The replay only reads bars that closed by then, so a later replay of the same decision
gives the same answer; rows are only added, never changed. Every quarter-hour each coin's Injective
mainnet book is read and what a market order would cost is added to `lab.shadow_costs`, against the
costs the book assumes.

Nothing here places or signs an order, or holds a key.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Optional, Protocol, Sequence

import httpx
import psycopg
from psycopg.types.json import Jsonb

from .. import backtest, tuning as tunings
from ..chain.base import Candle, MarketInfo
from ..chain.reference import parse_rows
from ..config import Settings
from . import trend

logger = logging.getLogger(__name__)

BOOK_NAME = "breakout20-long-btc-eth"
COINS = ("BTC", "ETH")
SLEEVE_USD = Decimal(200)  # each coin's own account, as in the study
# The hosting cap (400 USDC a wallet) refuses entries once an account grows past it; the book measures
# the rule, so it is lifted here (in the study it stopped Bitcoin trading after 2021).
EQUITY_CAP_USD = Decimal(10**9)
RISK_PER_TRADE = "0.01"
TAKER_FEE = Decimal("0.0005")  # the study's; Injective mainnet charges far less, and shadow_costs shows it
SPREAD_BPS = Decimal("12.4")  # the study's: twice Bitcoin's measured spread. shadow_costs measures the real one
DECISION_MS = 4 * 3_600_000
QUARTER_MS = backtest.QUARTER_MS
SETTLE_MS = QUARTER_MS + 60_000  # a decision runs once its first bar has closed, and a minute more
COST_EVERY_MS = QUARTER_MS
COST_SIZES = (100, 1_000, 10_000)
WARMUP_DAYS = 40  # the 20-day high before the first decision, the 14-day range, and the hourly features
RETRY_MS = 5 * 60_000
BINANCE = "https://fapi.binance.com"
INJECTIVE_MARKETS = "https://sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v1/markets"
INJECTIVE_BOOK = "https://sentry.lcd.injective.network/injective/exchange/v2/derivative/orderbook/{market_id}"
INJECTIVE_FUNDING = "https://sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v1/fundingRates"
BOOK_LEVELS = 100
TIMEOUT_S = 20
PAGE = 1500


def _common() -> dict[str, Any]:
    return {
        "interval_s": DECISION_MS // 1000, "coins": list(COINS), "sleeve_usd": str(SLEEVE_USD), "risk_per_trade": RISK_PER_TRADE, "taker_fee": str(TAKER_FEE), "spread_bps": str(SPREAD_BPS),
        "equity_cap": "lifted: the book measures the rule, not the 400 USDC hosting cap",
        "prices": "Binance USDT-M perpetual 15-minute bars", "venue": "Injective mainnet USDC perpetuals (costs read from its book)",
        "funding": "Injective mainnet hourly settlements, what a position there pays (from the 2026-11-12 release; the decisions before it, all flat, read Binance's)",
    }


def config() -> dict[str, Any]:
    """The breakout book's settings, as stored with it."""
    return {"rule": "breakout", "entry_days": 20, "exit_days": 10, "direction": "long", "stop_atr": trend.MENU_STOP_ATR, **_common()}


def momentum_config() -> dict[str, Any]:
    return {"rule": "momentum", "lookback_days": 30, "direction": "long", "stop_atr": trend.MENU_STOP_ATR, **_common(),
            "funding": "Injective mainnet hourly settlements, what a position there pays"}


@dataclass(frozen=True)
class Rule:
    """A book: its name, its rules on the coin's days, and its settings as stored."""

    name: str
    rules: Callable[[trend.Daily], Callable[..., Any]]
    config: Callable[[], dict[str, Any]]


BREAKOUT = Rule(BOOK_NAME, lambda daily: trend.breakout(daily), config)
MOMENTUM = Rule("momentum30-long-btc-eth", lambda daily: trend.momentum(daily, 30, trend.MENU_STOP_ATR), momentum_config)
BOOKS = (BREAKOUT, MOMENTUM)
BOOK_NAMES = tuple(rule.name for rule in BOOKS)


def book_rule(name: str) -> Rule:
    return next(rule for rule in BOOKS if rule.name == name)


def info_for(coin: str) -> MarketInfo:
    """Fine ticks, so a size is the risk's and not a market's rounding; the study's fee."""
    return MarketInfo(f"shadow:{coin}", f"{coin}/USDC PERP", "usdc", Decimal("0.00000001"), Decimal("0.00000001"), Decimal(1), TAKER_FEE, Decimal("0.0002"), Decimal("0.05"))


def decision_due(now_ms: int) -> int:
    """The newest decision whose first bar has closed by `now_ms`."""
    t = now_ms - SETTLE_MS
    return t - t % DECISION_MS


# ---------------------------------------------------------------------- where the data comes from
class Feed(Protocol):
    async def bars(self, coin: str, period_ms: int, start_ms: int, end_ms: int) -> list[Candle]: ...
    async def funding(self, coin: str, start_ms: int, end_ms: int) -> list[tuple[int, Decimal]]: ...
    async def book(self, coin: str) -> tuple[str, list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]: ...


INTERVALS = {QUARTER_MS: "15m", 3_600_000: "1h"}


class LiveFeed:
    """Binance's public futures data and Injective's public book, read-only."""

    def __init__(self, client: Optional[httpx.AsyncClient] = None) -> None:
        self.client = client or httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, headers={"User-Agent": "halo-trade-lab-shadow"})
        self.market_ids: dict[str, str] = {}

    async def _get(self, url: str, params: dict[str, Any]) -> bytes:
        for attempt in range(4):
            try:
                response = await self.client.get(url, params=params)
            except httpx.HTTPError:
                response = None
            if response is not None and response.status_code == 200:
                return response.content
            await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{url.split('?')[0]}: no answer")

    async def bars(self, coin: str, period_ms: int, start_ms: int, end_ms: int) -> list[Candle]:
        """Closed bars opening in [start_ms, end_ms), oldest first."""
        out: list[Candle] = []
        at = start_ms
        while at < end_ms:
            body = await self._get(f"{BINANCE}/fapi/v1/klines", {"symbol": f"{coin}USDT", "interval": INTERVALS[period_ms], "startTime": at, "endTime": end_ms - 1, "limit": PAGE})
            page = [c for c in parse_rows(body, period_ms, end_ms, closed_only=True) if at <= c.open_ms < end_ms]
            if not page:
                break
            out += page
            at = page[-1].open_ms + period_ms
            await asyncio.sleep(0.2)
        return out

    async def funding(self, coin: str, start_ms: int, end_ms: int) -> list[tuple[int, Decimal]]:
        """Injective's hourly settlements for the coin's USDC perpetual in [start_ms, end_ms), oldest
        first: what a position there pays. The indexer pages from the newest."""
        market_id = await self.market_id(coin)
        out: list[tuple[int, Decimal]] = []
        skip = 0
        while True:
            body = json.loads(await self._get(INJECTIVE_FUNDING, {"marketId": market_id, "limit": 100, "skip": skip}))
            rows = body.get("fundingRates") or []
            if not rows:
                break
            page = [(int(row["timestamp"]), Decimal(str(row["rate"]))) for row in rows]
            out += [item for item in page if start_ms <= item[0] < end_ms]
            skip += len(rows)
            if min(when for when, _ in page) < start_ms or skip >= int((body.get("paging") or {}).get("total") or 0):
                break
            await asyncio.sleep(0.2)
        return sorted(out)

    async def market_id(self, coin: str) -> str:
        if not self.market_ids:
            markets = json.loads(await self._get(INJECTIVE_MARKETS, {"marketStatus": "active"}))
            markets = markets.get("markets", markets) if isinstance(markets, dict) else markets
            self.market_ids = {m["ticker"].split("/")[0]: m["marketId"] for m in markets if isinstance(m, dict) and str(m.get("ticker", "")).endswith("/USDC PERP")}
        return self.market_ids[coin]

    async def book(self, coin: str) -> tuple[str, list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
        market_id = await self.market_id(coin)
        body = json.loads(await self._get(INJECTIVE_BOOK.format(market_id=market_id), {"limit": BOOK_LEVELS}))
        levels = lambda key: [(Decimal(level["p"]), Decimal(level["q"])) for level in body.get(key) or []]  # noqa: E731
        return market_id, levels("buys_price_level"), levels("sells_price_level")

    async def aclose(self) -> None:
        await self.client.aclose()


# ---------------------------------------------------------------------- one coin's replay
def replay(coin: str, hourly: Sequence[Candle], quarters: Sequence[Candle], funding: Sequence[tuple[int, Decimal]], start_ms: int, end_ms: int,
           settings: Optional[Settings] = None, rule: Rule = BREAKOUT) -> dict[str, Any]:
    """The book since `start_ms` for one coin, with every decision logged."""
    settings = settings or Settings()
    settings = dataclasses.replace(settings, risk=dataclasses.replace(settings.risk, max_equity_usd=EQUITY_CAP_USD))
    tuning = tunings.defaults("trend", settings)
    tuning["interval_s"] = DECISION_MS // 1000
    tuning["risk"]["per_trade"] = RISK_PER_TRADE
    history = backtest.History(list(hourly), [q for q in quarters if q.open_ms >= start_ms], list(funding), None, source="binance")
    result = backtest.run(
        "trend", tuning, history, start_ms=start_ms, end_ms=end_ms, equity=SLEEVE_USD, info=info_for(coin), risk=tunings.risk_of(tuning, settings.risk),
        costs=backtest.Costs(TAKER_FEE, spread_bps=SPREAD_BPS), rules=rule.rules(trend.Daily(hourly)), log=True, max_trades=None,
    )
    result["data_version"] = backtest.content_digest(history)[:16]
    return result


def state_of(result: dict[str, Any], end_ms: int) -> dict[str, Any]:
    """What a replay says at its end: the closed trades, and the open one (the engine closes it at the
    end, marked at the last bar, with reason `end`)."""
    closed = [t for t in result["trades"] if not (t["reason"] == "end" and t["closed_ms"] == end_ms)]
    still = [t for t in result["trades"] if t["reason"] == "end" and t["closed_ms"] == end_ms]
    last = result.get("decisions", [])[-1] if result.get("decisions") else None
    return {
        "closed": closed,
        "net_usd": sum((Decimal(t["pnl_usd"]) for t in closed), Decimal(0)),
        "open": still[0] if still else None,
        "signal": None if last is None else {"t": last["t"], "action": last["action"], "position": last["position"], "checks": last["checks"]},
    }


# ---------------------------------------------------------------------- what a market order costs on the book
def order_cost_bps(levels: Sequence[tuple[Decimal, Decimal]], mid: Decimal, notional: Decimal, buying: bool) -> Optional[float]:
    """The average fill of a market order of `notional` USD walking `levels` (best first), in bps from
    the mid against the trader. None when the levels read cannot fill it."""
    left, spent, filled = notional, Decimal(0), Decimal(0)
    for price, quantity in levels:
        if left <= 0:
            break
        take = min(quantity, left / price)
        spent += take * price
        filled += take
        left -= take * price
    if left > Decimal("0.000001") or filled <= 0:
        return None
    average = spent / filled
    return round(float((average / mid - 1) * 10_000 if buying else (1 - average / mid) * 10_000), 2)


def costs_of(bids: Sequence[tuple[Decimal, Decimal]], asks: Sequence[tuple[Decimal, Decimal]]) -> Optional[dict[str, Any]]:
    bids = sorted(bids, key=lambda level: -level[0])
    asks = sorted(asks, key=lambda level: level[0])
    if not bids or not asks or asks[0][0] <= bids[0][0]:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2
    return {
        "mid": mid,
        "spread_bps": round(float((asks[0][0] - bids[0][0]) / mid * 10_000), 2),
        "costs": {str(size): {"buy": order_cost_bps(asks, mid, Decimal(size), True), "sell": order_cost_bps(bids, mid, Decimal(size), False)} for size in COST_SIZES},
    }


# ---------------------------------------------------------------------- the record
class Book:
    def __init__(self, url: str) -> None:
        self.url = url
        self.conn: Optional[psycopg.Connection] = None

    @property
    def db(self) -> psycopg.Connection:
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.url, autocommit=True, application_name="halo-lab-shadow", connect_timeout=10)
        return self.conn

    def open(self, now_ms: int, rule: Rule = BREAKOUT) -> tuple[int, int]:
        """The book's id and first decision: the next one from now, the first time it is opened."""
        row = self.db.execute("SELECT id, start_ms FROM lab.shadow_books WHERE name = %s", (rule.name,)).fetchone()
        if row is None:
            first = now_ms - now_ms % DECISION_MS + DECISION_MS
            row = self.db.execute(
                "INSERT INTO lab.shadow_books (name, start_ms, config) VALUES (%s, %s, %s) ON CONFLICT (name) DO UPDATE SET config = excluded.config RETURNING id, start_ms",
                (rule.name, first, Jsonb(rule.config())),
            ).fetchone()
        return int(row[0]), int(row[1])

    def done(self, book_id: int, decided_ms: int) -> set[str]:
        rows = self.db.execute("SELECT coin FROM lab.shadow_ticks WHERE book_id = %s AND decided_at = to_timestamp(%s / 1000.0)", (book_id, decided_ms)).fetchall()
        return {row[0] for row in rows}

    def record(self, book_id: int, decided_ms: int, coin: str, state: dict[str, Any], data: dict[str, Any]) -> list[str]:
        """Adds this decision's row and the trades it closed for the first time. Returns the trades a
        replay saw differently from the row already kept (there should be none)."""
        differ = []
        with self.db.transaction():
            for t in state["closed"]:
                kept = self.db.execute(
                    "SELECT closed_ms, pnl_usd FROM lab.shadow_trades WHERE book_id = %s AND coin = %s AND opened_ms = %s", (book_id, coin, t["opened_ms"])
                ).fetchone()
                if kept is None:
                    self.db.execute(
                        "INSERT INTO lab.shadow_trades (book_id, coin, opened_ms, closed_ms, side, entry, exit, reason, pnl_usd, r) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (book_id, coin, t["opened_ms"], t["closed_ms"], t["side"], t["entry_price"], t["exit_price"], t["reason"], t["pnl_usd"], t["r"]),
                    )
                elif int(kept[0]) != t["closed_ms"] or Decimal(kept[1]) != Decimal(t["pnl_usd"]):
                    differ.append(str(t["opened_ms"]))
            if differ:
                data = {**data, "differs_from_kept": differ}
                logger.error("shadow %s: a replay disagrees with trades already kept: %s", coin, differ)
            still = state["open"]
            self.db.execute(
                "INSERT INTO lab.shadow_ticks (book_id, decided_at, coin, net_usd, open_usd, position, trades, signal, data) "
                "VALUES (%s, to_timestamp(%s / 1000.0), %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (book_id, decided_ms, coin, state["net_usd"], None if still is None else still["pnl_usd"],
                 None if still is None else Jsonb({k: still[k] for k in ("side", "opened_ms", "entry_price", "quantity", "stop_price")}),
                 len(state["closed"]), Jsonb(state["signal"] or {}), Jsonb(data)),
            )
        return differ

    def cost(self, seen_ms: int, coin: str, market_id: str, measured: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO lab.shadow_costs (seen_at, coin, market_id, mid, spread_bps, costs) VALUES (to_timestamp(%s / 1000.0), %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (seen_ms, coin, market_id, measured["mid"], measured["spread_bps"], Jsonb(measured["costs"])),
        )

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()


# ---------------------------------------------------------------------- one decision, one book read
async def decide(book: Book, feed: Feed, decided_ms: int, coins: Sequence[str] = COINS, now_ms: Optional[int] = None, rule: Rule = BREAKOUT) -> dict[str, str]:
    """Every coin not yet recorded for this decision in the rule's book. Returns each coin's outcome: done or why not."""
    book_id, start_ms = await asyncio.to_thread(book.open, now_ms if now_ms is not None else decided_ms, rule)
    if decided_ms < start_ms:
        return {}
    end_ms = decided_ms + QUARTER_MS  # the decision itself, and its first bar for an entry's fill
    recorded = await asyncio.to_thread(book.done, book_id, decided_ms)
    outcome: dict[str, str] = {}
    for coin in coins:
        if coin in recorded:
            outcome[coin] = "done"
            continue
        try:
            first_hour = start_ms - WARMUP_DAYS * backtest.DAY_MS
            hourly = await feed.bars(coin, 3_600_000, first_hour, end_ms - end_ms % 3_600_000)
            quarters = await feed.bars(coin, QUARTER_MS, start_ms, end_ms)
            funding = await feed.funding(coin, start_ms - backtest.DAY_MS, end_ms)
            if not quarters or quarters[-1].open_ms != decided_ms:
                outcome[coin] = "bars not in yet"
                continue
            result = await asyncio.to_thread(replay, coin, hourly, quarters, funding, start_ms, end_ms, None, rule)
            state = state_of(result, end_ms)
            data = {"version": result["data_version"], "hours": len(hourly), "quarters": len(quarters), "funding": len(funding), "last_bar_ms": quarters[-1].open_ms}
            differ = await asyncio.to_thread(book.record, book_id, decided_ms, coin, state, data)
            outcome[coin] = "done" if not differ else "done, differs from a kept trade"
        except Exception as exc:  # one coin's trouble leaves the others to run, and this one to the next try
            logger.warning("shadow %s %s at %d: %s", rule.name, coin, decided_ms, type(exc).__name__)
            outcome[coin] = f"failed: {type(exc).__name__}"
    return outcome


async def read_costs(book: Book, feed: Feed, seen_ms: int, coins: Sequence[str] = COINS) -> int:
    count = 0
    for coin in coins:
        try:
            market_id, bids, asks = await feed.book(coin)
            measured = costs_of(bids, asks)
            if measured is not None:
                await asyncio.to_thread(book.cost, seen_ms, coin, market_id, measured)
                count += 1
        except Exception as exc:
            logger.warning("shadow book %s: %s", coin, type(exc).__name__)
    return count


async def serve(url: str, feed: Optional[Feed] = None, *, stop: Optional[asyncio.Event] = None, clock=lambda: int(time.time() * 1000)) -> None:
    """The service: a decision every four hours in each book, Injective's books read every quarter-hour."""
    book, feed = Book(url), feed or LiveFeed()
    stop = stop or asyncio.Event()
    next_cost = 0
    pending: Optional[int] = None
    next_try = 0
    try:
        for rule in BOOKS:
            await asyncio.to_thread(book.open, clock(), rule)
        while not stop.is_set():
            now = clock()
            if now >= next_cost:
                seen = now - now % COST_EVERY_MS
                await read_costs(book, feed, seen)
                next_cost = seen + COST_EVERY_MS
            due = decision_due(now)
            if pending != due and now >= next_try:
                outcome = {}
                for rule in BOOKS:
                    said = await decide(book, feed, due, now_ms=now, rule=rule)
                    outcome.update({f"{rule.name}:{coin}": text for coin, text in said.items()})
                left = [coin for coin, said in outcome.items() if not said.startswith("done")]
                if left and now - due < DECISION_MS - RETRY_MS:
                    next_try = now + RETRY_MS
                    logger.info("shadow %d: %d coins to try again: %s", due, len(left), left)
                else:
                    pending, next_try = due, 0
                    logger.info("shadow %d: %d book coins recorded", due, sum(1 for said in outcome.values() if said.startswith("done")))
            try:
                await asyncio.wait_for(stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
    finally:
        book.close()
        if isinstance(feed, LiveFeed):
            await feed.aclose()


# ---------------------------------------------------------------------- the summary the lab reads
@dataclass
class Summary:
    book: dict[str, Any]
    coins: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    curve: list[list[Any]]
    costs: list[dict[str, Any]]


SUMMARY_SQL = {
    "book": "SELECT id, name, start_ms, config, created_at FROM lab.shadow_books WHERE name = %s",
    "latest": "SELECT DISTINCT ON (coin) coin, decided_at, computed_at, net_usd, open_usd, position, trades, signal, data FROM lab.shadow_ticks "
              "WHERE book_id = %s ORDER BY coin, decided_at DESC",
    "trades": "SELECT coin, opened_ms, closed_ms, side, entry, exit, reason, pnl_usd, r, first_seen_at FROM lab.shadow_trades WHERE book_id = %s ORDER BY closed_ms",
    "curve": "SELECT decided_at, sum(net_usd + coalesce(open_usd, 0)), count(*) FROM lab.shadow_ticks WHERE book_id = %s GROUP BY decided_at ORDER BY decided_at",
    "costs": "SELECT coin, count(*), percentile_cont(0.5) WITHIN GROUP (ORDER BY spread_bps), "
             "percentile_cont(0.5) WITHIN GROUP (ORDER BY ((costs->'1000'->>'buy')::float + (costs->'1000'->>'sell')::float) / 2), "
             "percentile_cont(0.5) WITHIN GROUP (ORDER BY ((costs->'10000'->>'buy')::float + (costs->'10000'->>'sell')::float) / 2), max(seen_at) "
             "FROM lab.shadow_costs WHERE seen_at > now() - interval '7 days' GROUP BY coin ORDER BY coin",
}
