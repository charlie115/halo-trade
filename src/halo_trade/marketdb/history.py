"""The backtest's market history from the market database, read with the read-only role.

The same history the Binance API gives a replay (hourly and 15-minute bars, settled funding), plus
what only the database has: every 1-minute bar, for exits inside a 15-minute bar; the Fed calendar
back to 2021; and costs measured on Injective's recorded mainnet book. Anything short of a
complete, current history raises `Unavailable`, and the caller reads the API instead: a replay on
half a history would still look fine.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import psycopg

from .. import backtest
from ..chain.base import Candle

BINANCE = "binance-futures"
HOUR_MS = backtest.HOUR_MS
QUARTER_MS = backtest.QUARTER_MS
MINUTE_MS = backtest.MINUTE_MS
BOOK_DAYS = 7  # the book snapshots costs are measured on: the newest week before the end of the test
CONNECT_TIMEOUT_S = 5
STATEMENT_TIMEOUT_MS = 20_000
MISSING_HOURS_ALLOWED = 3  # the exchange has a few holes of its own; more than this is a gap in the database
MISSING_QUARTERS_ALLOWED = 8
MINUTE_BATCH = 20_000
# A long history's minutes are read over several connections at once, one per year or so: most of
# a read's time is the database's, so seven years come in about 2.5 times faster over four.
MINUTE_PARTS = 4
MINUTE_PART_DAYS = 365


class Unavailable(Exception):
    """The database could not give a complete, current history. The message says why, with no address."""


def _ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


_BARS = (
    "SELECT (extract(epoch FROM open_time) * 1000)::bigint, open, high, low, close FROM market.{table} "
    "WHERE source = %s AND symbol = %s AND open_time >= %s AND open_time < %s ORDER BY open_time"
)


async def _bars(conn: psycopg.AsyncConnection, table: str, symbol: str, start_ms: int, end_ms: int) -> list[tuple]:
    cursor = await conn.execute(_BARS.format(table=table), (BINANCE, symbol, _ts(start_ms), _ts(end_ms)))
    return await cursor.fetchall()


# Prices as float8 from the database: PostgreSQL turns a numeric into the nearest double, as
# Python's float() of the same Decimal does, so the arrays hold the same bits either way (checked
# on seven years) without making 15 million Decimals on the way.
_MINUTES = (
    "SELECT (extract(epoch FROM open_time) * 1000)::bigint, open::float8, high::float8, low::float8, close::float8 FROM market.candles_1m "
    "WHERE source = %s AND symbol = %s AND open_time >= %s AND open_time < %s ORDER BY open_time"
)


async def _connect(url: str) -> psycopg.AsyncConnection:
    try:
        return await psycopg.AsyncConnection.connect(
            url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S, application_name="halo-backtest",
            options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c default_transaction_read_only=on",
        )
    except psycopg.Error as exc:
        raise Unavailable(f"cannot connect ({type(exc).__name__})") from None


async def _minutes_part(url: str, symbol: str, start_ms: int, end_ms: int) -> backtest.MinuteBars:
    """One stretch, straight into arrays a batch at a time from a cursor on the server: seven years
    are 3.7 million rows, which as Python tuples alone would take about a gigabyte."""
    bars = backtest.MinuteBars.empty()
    async with await _connect(url) as conn:
        async with conn.transaction():
            async with conn.cursor(name="halo_backtest_minutes", binary=True) as cursor:
                await cursor.execute(_MINUTES, (BINANCE, symbol, _ts(start_ms), _ts(end_ms)))
                while rows := await cursor.fetchmany(MINUTE_BATCH):
                    bars.extend(rows)
    return bars


def minute_parts(start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """The stretches a history's minutes are read in: whole, or up to MINUTE_PARTS that join end to end."""
    parts = max(1, min(MINUTE_PARTS, round((end_ms - start_ms) / (MINUTE_PART_DAYS * backtest.DAY_MS))))
    cuts = [start_ms] + [start_ms + (end_ms - start_ms) * i // parts for i in range(1, parts)] + [end_ms]
    return [(cuts[i], cuts[i + 1]) for i in range(parts)]


async def _minutes(url: str, symbol: str, start_ms: int, end_ms: int) -> backtest.MinuteBars:
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_minutes_part(url, symbol, a, b)) for a, b in minute_parts(start_ms, end_ms)]
    bars = tasks[0].result()
    for task in tasks[1:]:
        bars.join(task.result())
    return bars


def _candles(rows: list[tuple]) -> list[Candle]:
    return [Candle(int(row[0]), backtest._exact(row[1]), backtest._exact(row[2]), backtest._exact(row[3]), backtest._exact(row[4])) for row in rows]


def _levels(raw: Any) -> list[backtest.Level]:
    levels = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    out = []
    for price, quantity in levels or []:
        out.append((Decimal(str(price)), Decimal(str(quantity))))
    return out


def _book_samples(rows: list[tuple]) -> list[backtest.BookSample]:
    samples = []
    for seen_ms, bid, ask, bids, asks in rows:
        try:
            samples.append((int(seen_ms), backtest._exact(bid), backtest._exact(ask), _levels(bids), _levels(asks)))
        except (InvalidOperation, TypeError, ValueError):
            continue  # one odd snapshot is left out, the rest still measure
    return samples


FUNDING_SOURCES = ("binance", "injective")


async def load(url: str, symbol: str, start_ms: int, end_ms: int, warmup_ms: int, books: bool = True, funding: str = "binance") -> backtest.History:
    """Bars from `warmup_ms` (hourly) and `start_ms` (15-minute and 1-minute) up to `end_ms`. The
    minutes come over their own connections while the rest is read. The recorded book is the main
    market's only, so a run on another market passes `books=False` and is costed at the assumed
    spread rather than at Bitcoin's book.

    `funding="injective"`: a position pays Injective's own hourly settlements where they are recorded,
    and before them Binance's plus the premium Injective has paid over Binance where both are recorded
    (a cost assumption, read from all of the overlap). The decisions still read Binance's funding, as
    the live desk reads the exchanges'."""
    if funding not in FUNDING_SOURCES:
        raise ValueError(f"funding is one of {FUNDING_SOURCES}")
    try:
        async with asyncio.TaskGroup() as group:
            minutes_task = group.create_task(_minutes(url, symbol, start_ms, end_ms))
            rest_task = group.create_task(_rest(url, symbol, start_ms, end_ms, warmup_ms, books))
            paid_task = group.create_task(_injective_funding(url, symbol, start_ms, end_ms)) if funding == "injective" else None
    except BaseExceptionGroup as failed:  # the reads run side by side; the first that failed says why
        leaves = _leaves(failed)
        found = next((e for e in leaves if isinstance(e, Unavailable)), None)
        if found is not None:
            raise found from None
        error = next((e for e in leaves if isinstance(e, psycopg.Error)), None)
        if error is not None:
            raise Unavailable(f"read failed ({type(error).__name__})") from None
        raise
    minutes = minutes_task.result()
    hourly, quarters, desk, fomc, book = rest_task.result()
    _check(hourly, quarters, minutes, desk, start_ms, end_ms, warmup_ms)
    if paid_task is None:
        return backtest.History(hourly, quarters, desk, fomc or None, minutes=minutes, book=backtest.measure_book(book), source="market_database")
    hourly_rates, first_ms, premium_8h = paid_task.result()
    paid = [(when, rate + premium_8h) for when, rate in desk if when < first_ms] + hourly_rates
    return backtest.History(
        hourly, quarters, paid, fomc or None, minutes=minutes, book=backtest.measure_book(book), source="market_database",
        desk_funding=desk, funding_source="injective", funding_premium=premium_8h * EIGHT_HOURS_A_YEAR,
    )


EIGHT_HOURS_A_YEAR = 3 * 365


async def _injective_funding(url: str, symbol: str, start_ms: int, end_ms: int) -> tuple[list[tuple[int, Decimal]], int, Decimal]:
    """Injective's hourly settlements for the market in the period, where they begin, and the premium
    over Binance per 8 hours (the mean hourly rate times 8, less Binance's mean, both since Injective's begin)."""
    ticker = symbol.removesuffix("USDT") + "/USDC PERP"
    async with await _connect(url) as conn:
        cursor = await conn.execute(
            "SELECT (extract(epoch FROM min(settle_time)) * 1000)::bigint, avg(rate) FROM market.funding WHERE venue = 'injective' AND symbol = %s", (ticker,))
        first_ms, injective_mean = await cursor.fetchone()
        if first_ms is None:
            raise Unavailable(f"no Injective funding recorded for {ticker}")
        cursor = await conn.execute(
            "SELECT avg(rate) FROM market.funding WHERE venue = 'binance' AND symbol = %s AND settle_time >= %s", (symbol, _ts(int(first_ms))))
        (binance_mean,) = await cursor.fetchone()
        cursor = await conn.execute(
            "SELECT (extract(epoch FROM settle_time) * 1000)::bigint, rate FROM market.funding "
            "WHERE venue = 'injective' AND symbol = %s AND settle_time >= %s AND settle_time < %s ORDER BY settle_time",
            (ticker, _ts(start_ms - backtest.DAY_MS), _ts(end_ms)),
        )
        rates = [(int(when), backtest._exact(rate)) for when, rate in await cursor.fetchall()]
    premium = (backtest._exact(injective_mean) * 8 - backtest._exact(binance_mean or 0.0)).quantize(Decimal("1e-12"))
    return rates, int(first_ms), premium


def _leaves(group: BaseException) -> list[BaseException]:
    if isinstance(group, BaseExceptionGroup):
        return [leaf for inner in group.exceptions for leaf in _leaves(inner)]
    return [group]


async def _rest(url: str, symbol: str, start_ms: int, end_ms: int, warmup_ms: int, books: bool = True) -> tuple:
    """The hourly and 15-minute bars, funding, the Fed calendar and the book, on one connection."""
    async with await _connect(url) as conn:
        hourly = _candles(await _bars(conn, "candles_1h", symbol, warmup_ms, end_ms))
        quarters = _candles(await _bars(conn, "candles_15m", symbol, start_ms, end_ms))
        cursor = await conn.execute(
            "SELECT (extract(epoch FROM settle_time) * 1000)::bigint, rate FROM market.funding "
            "WHERE venue = 'binance' AND symbol = %s AND settle_time >= %s AND settle_time < %s ORDER BY settle_time",
            (symbol, _ts(start_ms - backtest.DAY_MS), _ts(end_ms)),
        )
        funding = [(int(when), backtest._exact(rate)) for when, rate in await cursor.fetchall()]
        cursor = await conn.execute("SELECT (extract(epoch FROM scheduled_at) * 1000)::bigint FROM market.events WHERE kind = 'fomc_decision' ORDER BY 1")
        fomc = [int(row[0]) for row in await cursor.fetchall()]
        if not books:
            return hourly, quarters, funding, fomc, []
        cursor = await conn.execute(
            "SELECT DISTINCT ON (date_trunc('minute', seen_at)) (extract(epoch FROM seen_at) * 1000)::bigint, best_bid, best_ask, bids, asks "
            "FROM market.book_snapshots WHERE network = 'mainnet' AND seen_at >= %s AND seen_at < %s AND best_bid > 0 AND best_ask > best_bid "
            "ORDER BY date_trunc('minute', seen_at), seen_at",
            (_ts(end_ms - BOOK_DAYS * backtest.DAY_MS), _ts(end_ms)),
        )
        book = _book_samples(await cursor.fetchall())
    return hourly, quarters, funding, fomc, book


def _check(hourly: list[Candle], quarters: list[Candle], minutes: backtest.MinuteBars, funding: list, start_ms: int, end_ms: int, warmup_ms: int) -> None:
    missing_hours = (end_ms - warmup_ms) // HOUR_MS - len(hourly)
    if missing_hours > MISSING_HOURS_ALLOWED:
        raise Unavailable(f"{missing_hours} hourly bars missing")
    missing_quarters = (end_ms - start_ms) // QUARTER_MS - len(quarters)
    if missing_quarters > MISSING_QUARTERS_ALLOWED:
        raise Unavailable(f"{missing_quarters} 15-minute bars missing")
    newest: Optional[int] = minutes.open_ms[-1] if len(minutes) else None
    if newest is None or newest < end_ms - MINUTE_MS:
        raise Unavailable("the last minute before the end is not in yet")
    if not funding:
        raise Unavailable("no funding in the period")
