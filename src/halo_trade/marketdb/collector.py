"""The collector: one process beside the server that keeps the market database current.

It reads Binance 1-minute candles and funding, Bybit and OKX funding, Injective's own 1-minute bars,
and the Fed calendar from their sources; and it reads the server's recorder files (the mainnet book,
every desk value) from the archive volume, read-only. Each source catches up from the newest row it
already has, so a stop of any length is filled in on the next pass, and the recorder's files are the
spool for whatever this process or the database missed.

The candles and funding are read for the main ticker and for any extra ones (Ether, for the lab and
the shadow book); one market failing leaves the others to run. Funding includes Injective's own
hourly settlements (venue `injective`, symbol the ticker), which is what a position there pays. The recorder's book, the Fed calendar
and the quality checks are the main ticker's.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Sequence

import psycopg

from . import quality, sources, store

logger = logging.getLogger(__name__)

MINUTE_MS = 60_000
DAY_MS = 86_400_000
START_BACK_MS = 2 * DAY_MS  # with nothing stored yet, a live collector starts this far back; `backfill` goes further
MAX_PAGES_PER_PASS = 20
BINANCE = "binance-futures"
INJECTIVE = "injective-mainnet"


def symbols(ticker: str) -> dict[str, str]:
    """'BTC/USDC PERP' -> each venue's name for the same perpetual."""
    base = ticker.split("/")[0].strip().upper()
    if not base.isalnum():
        raise ValueError(f"cannot name the market for {ticker!r}")
    return {"binance": f"{base}USDT", "bybit": f"{base}USDT", "okx": f"{base}-USDT-SWAP", "ticker": ticker}


class Collector:
    def __init__(self, dsn: str, archive: Optional[Path], ticker: str, http: Optional[sources.Http] = None, clock: Callable[[], float] = time.time,
                 extra: Sequence[str] = ()) -> None:
        self.dsn = dsn
        self.archive = archive
        self.names = symbols(ticker)
        self.markets = [self.names] + [symbols(t) for t in extra if symbols(t)["binance"] != self.names["binance"]]
        self.http = http or sources.Http()
        self.clock = clock
        self.conn: Optional[psycopg.Connection] = None
        self.market_ids: dict[str, str] = {}
        self.counts: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self._next: dict[str, float] = {}

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def db(self) -> psycopg.Connection:
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.dsn, autocommit=True, application_name="halo-collector", connect_timeout=10)
        return self.conn

    # ------------------------------------------------------------------ the sources
    async def _each(self, name: str, read: Callable[[dict[str, str]], Awaitable[int]]) -> int:
        """One read per market. With one market a failure is the job's; with more, a market that fails
        is counted under its own name and the next one still runs. A database error stops the job, so
        the loop can reconnect."""
        if len(self.markets) == 1:
            return await read(self.markets[0])
        added = 0
        for names in self.markets:
            try:
                added += await read(names)
            except asyncio.CancelledError:
                raise
            except psycopg.Error:
                raise
            except Exception as exc:
                key = f"{name}:{names['binance']}"
                self.failures[key] = self.failures.get(key, 0) + 1
                logger.warning("collector %s for %s failed: %s", name, names["ticker"], type(exc).__name__)
        return added

    async def binance_candles(self) -> int:
        return await self._each("binance_candles", self._binance_candles)

    async def injective_candles(self) -> int:
        return await self._each("injective_candles", self._injective_candles)

    async def funding(self) -> int:
        return await self._each("funding", self._funding)

    async def injective_funding(self) -> int:
        return await self._each("injective_funding", self._injective_funding)

    async def _injective_funding(self, names: dict[str, str]) -> int:
        """New hourly settlements since the newest stored, paging back from the indexer's newest
        (the first pass reaches 30 days back; `backfill` fetches the rest)."""
        conn, now = self.db(), self.now_ms()
        ticker = names["ticker"]
        if ticker not in self.market_ids:
            self.market_ids[ticker] = await sources.injective_market_id(self.http, ticker)
        last = store.latest(conn, "SELECT max(settle_time) FROM market.funding WHERE venue = 'injective' AND symbol = %s", (ticker,))
        floor = last if last is not None else now - 30 * DAY_MS
        added, skip = 0, 0
        for _ in range(MAX_PAGES_PER_PASS):
            items, total = await sources.injective_funding(self.http, self.market_ids[ticker], ticker, skip)
            if not items:
                break
            added += store.insert_funding(conn, [item for item in items if item.settle_ms > floor], seen_ms=now)
            skip += len(items)
            if items[0].settle_ms <= floor or skip >= total:
                break
            await sources.paced(0.25)
        return added

    async def _binance_candles(self, names: dict[str, str]) -> int:
        conn, symbol = self.db(), names["binance"]
        now = self.now_ms()
        end = now - now % MINUTE_MS
        last = store.latest(conn, "SELECT max(open_time) FROM market.candles_1m WHERE source = %s AND symbol = %s", (BINANCE, symbol))
        cursor = last + MINUTE_MS if last is not None else end - START_BACK_MS
        added = 0
        for _ in range(MAX_PAGES_PER_PASS):
            if cursor >= end:
                break
            bars = await sources.binance_minutes(self.http, symbol, cursor, end)
            if not bars:
                break
            added += store.insert_candles(conn, BINANCE, symbol, bars, seen_ms=self.now_ms())
            cursor = bars[-1].open_ms + MINUTE_MS
            await sources.paced(0.25)
        return added

    async def _injective_candles(self, names: dict[str, str]) -> int:
        conn = self.db()
        if names["ticker"] not in self.market_ids:
            self.market_ids[names["ticker"]] = await sources.injective_market_id(self.http, names["ticker"])
        market_id = self.market_ids[names["ticker"]]
        now = self.now_ms()
        end = now - now % MINUTE_MS
        last = store.latest(conn, "SELECT max(open_time) FROM market.candles_1m WHERE source = %s AND symbol = %s", (INJECTIVE, market_id))
        cursor = last + MINUTE_MS if last is not None else end - START_BACK_MS
        added = 0
        for _ in range(MAX_PAGES_PER_PASS):
            if cursor >= end:
                break
            window_end = min(end, cursor + sources.INJECTIVE_PAGE * MINUTE_MS)
            bars = await sources.injective_minutes(self.http, market_id, cursor, window_end)
            added += store.insert_candles(conn, INJECTIVE, market_id, bars, seen_ms=self.now_ms())
            cursor = window_end
            await sources.paced(0.25)
        return added

    async def _funding(self, names: dict[str, str]) -> int:
        conn, now = self.db(), self.now_ms()
        added = 0
        symbol = names["binance"]
        last = store.latest(conn, "SELECT max(settle_time) FROM market.funding WHERE venue = 'binance' AND symbol = %s", (symbol,))
        items = await sources.binance_funding(self.http, symbol, (last + 1) if last else now - 30 * DAY_MS, now)
        added += store.insert_funding(conn, items, seen_ms=now)
        added += store.insert_funding(conn, await sources.bybit_funding(self.http, names["bybit"], now), seen_ms=now)
        added += store.insert_funding(conn, await sources.okx_funding(self.http, names["okx"]), seen_ms=now)
        return added

    async def archive_files(self) -> int:
        if self.archive is None or not self.archive.is_dir():
            return 0
        counts = store.import_archive(self.db(), self.archive)
        return counts["lines"]

    async def fomc(self) -> int:
        return store.insert_events(self.db(), "fomc_decision", await sources.fomc_meetings(self.http), "fed-calendar")

    async def quality_check(self) -> int:
        full = time.gmtime(self.clock()).tm_hour == 0
        results = quality.check(self.db(), self.names["binance"], full_history=full)
        return sum(1 for result in results.values() if result["status"] != "ok")

    async def beat(self) -> int:
        store.heartbeat(self.db(), "collector", {"rows": self.counts, "failures": self.failures})
        return 0

    # ------------------------------------------------------------------ the loop
    def jobs(self) -> list[tuple[str, float, Callable[[], Awaitable[int]]]]:
        return [
            ("archive", 15, self.archive_files),
            ("binance_candles", 60, self.binance_candles),
            ("injective_candles", 60, self.injective_candles),
            ("heartbeat", 60, self.beat),
            ("funding", 600, self.funding),
            ("injective_funding", 600, self.injective_funding),
            ("quality", 900, self.quality_check),
            ("fomc", 6 * 3600, self.fomc),
        ]

    async def tick(self) -> None:
        for name, every, job in self.jobs():
            now = self.clock()
            if now < self._next.get(name, 0):
                continue
            self._next[name] = now + every
            try:
                self.counts[name] = self.counts.get(name, 0) + await job()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one source failing never stops the others
                self.failures[name] = self.failures.get(name, 0) + 1
                logger.warning("collector %s failed: %s", name, type(exc).__name__)
                if isinstance(exc, psycopg.Error) and self.conn is not None:
                    self.conn.close()
                    self.conn = None

    async def run(self, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()
        logger.info("collector started for %s", ", ".join(names["ticker"] for names in self.markets))
        while not stop.is_set():
            await self.tick()
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except TimeoutError:
                pass
        await self.http.aclose()
