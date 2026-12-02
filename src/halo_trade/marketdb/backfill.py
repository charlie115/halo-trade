"""Fills the market database with history: one command, safe to run again, run as the owner.

    python -m halo_trade.marketdb backfill [--since 2019-09-08] [--only binance,funding,injective,archive,fomc]
                                           [--binance-csv FILE]

Rows written here are marked `backfill` and seen at their close (or settlement) plus a short delay.
A row already present, live or earlier backfilled, is left as it is. After the candles it refreshes the
longer bars over the whole range and compresses what the policy would have compressed by now.
"""
from __future__ import annotations

import csv
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import psycopg

from . import collector, sources, store

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
DAY_MS = 86_400_000
PARTS = ("binance", "funding", "injective", "archive", "fomc")


def since_ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def load_binance_csv(conn: psycopg.Connection, symbol: str, path: Path, start: int, end: int) -> int:
    """Rows `open_ms,open,high,low,close,volume` already downloaded from the same endpoint."""
    bars = []
    added = 0
    with open(path, newline="") as handle:
        for row in csv.reader(handle):
            open_ms = int(row[0])
            if start <= open_ms and open_ms + MINUTE_MS <= end:
                o, h, l, c = (float(value) for value in row[1:5])
                if l > 0 and h >= max(o, c) and l <= min(o, c) and open_ms % MINUTE_MS == 0:
                    bars.append(sources.Bar(open_ms, o, h, l, c, float(row[5])))
            if len(bars) >= 50_000:
                added += store.insert_candles(conn, collector.BINANCE, symbol, bars)
                bars = []
    return added + store.insert_candles(conn, collector.BINANCE, symbol, bars)


async def binance(conn: psycopg.Connection, http: sources.Http, symbol: str, start: int, end: int, report: Callable[[str], None]) -> int:
    last = store.latest(conn, "SELECT max(open_time) FROM market.candles_1m WHERE source = %s AND symbol = %s AND open_time >= %s", (collector.BINANCE, symbol, store.ts(start)))
    first = store.latest(conn, "SELECT min(open_time) FROM market.candles_1m WHERE source = %s AND symbol = %s", (collector.BINANCE, symbol))
    # Fill from the start when the history does not reach back that far yet, else from the newest row.
    cursor = start if first is None or first > start + DAY_MS else (last + MINUTE_MS if last else start)
    added, pages = 0, 0
    while cursor < end:
        bars = await sources.binance_minutes(http, symbol, cursor, end)
        if not bars:
            cursor += sources.BINANCE_PAGE * MINUTE_MS  # before the listing, or a hole the exchange has
            continue
        added += store.insert_candles(conn, collector.BINANCE, symbol, bars)
        cursor = bars[-1].open_ms + MINUTE_MS
        pages += 1
        if pages % 200 == 0:
            report(f"binance {pages} pages, at {store.ts(cursor):%Y-%m-%d}, {added} new")
        await sources.paced(0.25)
    return added


async def funding(conn: psycopg.Connection, http: sources.Http, names: dict[str, str], start: int, end: int) -> dict[str, int]:
    added = {"binance": 0, "bybit": 0, "okx": 0, "injective": 0}
    cursor = start
    while cursor < end:
        items = await sources.binance_funding(http, names["binance"], cursor, end)
        if not items:
            break
        added["binance"] += store.insert_funding(conn, items)
        cursor = items[-1].settle_ms + 1
        await sources.paced(0.3)
    edge = end
    while edge > start:
        items = await sources.bybit_funding(http, names["bybit"], edge)
        if not items:
            break
        added["bybit"] += store.insert_funding(conn, [item for item in items if item.settle_ms >= start])
        if items[0].settle_ms >= edge:
            break
        edge = items[0].settle_ms - 1
        await sources.paced(0.3)
    added["injective"] = await injective_funding(conn, http, names["ticker"], start)
    before: Optional[int] = None
    for _ in range(50):  # OKX keeps about three months
        items = await sources.okx_funding(http, names["okx"], before)
        if not items:
            break
        added["okx"] += store.insert_funding(conn, [item for item in items if item.settle_ms >= start])
        if before is not None and items[0].settle_ms >= before:
            break
        before = items[0].settle_ms
        await sources.paced(0.3)
    return added


async def injective_funding(conn: psycopg.Connection, http: sources.Http, ticker: str, start: int) -> int:
    """Every hourly settlement the indexer holds for the market (it starts with the market), newest first."""
    market_id = await sources.injective_market_id(http, ticker)
    added, skip = 0, 0
    while True:
        items, total = await sources.injective_funding(http, market_id, ticker, skip)
        if not items:
            break
        added += store.insert_funding(conn, [item for item in items if item.settle_ms >= start])
        skip += len(items)
        if skip >= total or items[0].settle_ms < start:
            break
        await sources.paced(0.2)
    return added


async def injective(conn: psycopg.Connection, http: sources.Http, ticker: str, start: int, end: int, report: Callable[[str], None]) -> int:
    market_id = await sources.injective_market_id(http, ticker)
    window = sources.INJECTIVE_PAGE * MINUTE_MS
    edge, added, empty = end - end % MINUTE_MS, 0, 0
    while edge > start and empty < 3:  # three empty windows in a row: before the market existed
        bars = await sources.injective_minutes(http, market_id, max(start, edge - window), edge)
        empty = 0 if bars else empty + 1
        added += store.insert_candles(conn, collector.INJECTIVE, market_id, bars)
        edge -= window
        await sources.paced(0.3)
    report(f"injective back to {store.ts(edge):%Y-%m-%d}")
    return added


def refresh_and_compress(conn: psycopg.Connection, start: int) -> None:
    """The longer bars over the whole range, then compression of chunks older than the policy's age."""
    conn.autocommit = True
    begin = store.ts(start - start % DAY_MS)
    for view in ("market.candles_15m", "market.candles_1h", "market.candles_4h", "market.candles_1d"):
        conn.execute(f"CALL refresh_continuous_aggregate('{view}', %s, now() - interval '1 minute')", (begin,))
    for table, age in (("market.candles_1m", "14 days"), ("market.book_snapshots", "3 days"), ("market.metrics", "30 days")):
        conn.execute(f"SELECT compress_chunk(c, if_not_compressed => true) FROM show_chunks('{table}', older_than => interval '{age}') c")


async def run(dsn: str, ticker: str, since: str, only: tuple[str, ...], archive: Optional[Path], binance_csv: Optional[Path], report: Callable[[str], None] = print) -> dict[str, object]:
    names = collector.symbols(ticker)
    start, now = since_ms(since), int(time.time() * 1000)
    end = now - now % MINUTE_MS
    http = sources.Http()
    done: dict[str, object] = {}
    try:
        with psycopg.connect(dsn, autocommit=True, application_name="halo-backfill") as conn:
            if "binance" in only:
                if binance_csv is not None:
                    done["binance_csv"] = load_binance_csv(conn, names["binance"], binance_csv, start, end)
                    report(f"binance csv: {done['binance_csv']} new")
                done["binance"] = await binance(conn, http, names["binance"], start, end, report)
                report(f"binance api: {done['binance']} new")
            if "funding" in only:
                done["funding"] = await funding(conn, http, names, start, end)
                report(f"funding: {done['funding']}")
            if "injective" in only:
                done["injective"] = await injective(conn, http, ticker, start, end, report)
                report(f"injective: {done['injective']} new")
            if "archive" in only and archive is not None and archive.is_dir():
                done["archive"] = store.import_archive(conn, archive)
                report(f"archive: {done['archive']}")
            if "fomc" in only:
                done["fomc"] = store.insert_events(conn, "fomc_decision", await sources.fomc_meetings(http), "fed-calendar")
                report(f"fomc: {done['fomc']}")
            if {"binance", "injective"} & set(only):
                refresh_and_compress(conn, start)
                report("longer bars refreshed, old chunks compressed")
    finally:
        await http.aclose()
    return done
