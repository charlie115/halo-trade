"""The tracker's passes: for each registered wallet, its new fills (perpetual and spot) and funding
since the last read, its account value once an hour, and then the other side of fills not yet
looked up. A pass picks up where the last one stopped, so a stop of any length is filled in.

The indexer adds a block's fills a few seconds after the block, so each read stops `LAG_MS` short of
now and starts `OVERLAP_MS` before where the last one stopped; the overlap's rows are already stored
and are ignored. A wallet's history is read from the cup's first window (or, with no window yet,
from when it registered), in slices small enough that one slice never needs more than
`MAX_PAGES` pages; a busier slice is split in two.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

import psycopg

from ..marketdb import store as marketdb_store
from ..marketdb.sources import Http, SourceError
from . import sources, store

logger = logging.getLogger(__name__)

PASS_S = 300
VALUE_EVERY_MS = 3_600_000
LAG_MS = 60_000
OVERLAP_MS = 300_000
SLICE_MS = 6 * 3_600_000
MIN_SLICE_MS = 60_000
MAX_PAGES = 10
MATCH_PER_PASS = 300  # other-side lookups per pass; the rest wait for the next pass
MARKETS_EVERY_MS = 3_600_000
PACE_S = 0.05  # between indexer calls: about 20 a second at most, under its per-IP limit
STREAMS = ("derivative", "spot")  # the market lists read; which fills are read is `Tracker.kinds`


class Tracker:
    def __init__(self, dsn: str, http: Optional[Http] = None, clock: Callable[[], float] = time.time, pace_s: float = PACE_S,
                 spot: bool = False) -> None:
        self.dsn = dsn
        # Perpetuals only unless asked (decision of 2026-12-03, "for now"). The spot market list is
        # still read: its dollar coins are what an account value counts.
        self.kinds = ("derivative", "spot") if spot else ("derivative",)
        self.http = http or Http()
        self.clock = clock
        self.pace_s = pace_s
        self.conn: Optional[psycopg.Connection] = None
        self.known: dict[str, sources.Market] = {}
        self._markets_ms = 0
        self.failures: dict[str, int] = {}

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def db(self) -> psycopg.Connection:
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.dsn, autocommit=True, application_name="halo-cup", connect_timeout=10)
        return self.conn

    async def _pace(self) -> None:
        if self.pace_s:
            await asyncio.sleep(self.pace_s)

    async def _markets(self, force: bool = False) -> None:
        if force or not self.known or self.now_ms() - self._markets_ms >= MARKETS_EVERY_MS:
            known = {}
            for kind in STREAMS:
                known.update(await sources.markets(self.http, kind))
                await self._pace()
            self.known, self._markets_ms = known, self.now_ms()

    # ------------------------------------------------------------------ one pass
    async def pass_once(self) -> dict[str, int]:
        await self._markets()
        conn = self.db()
        windows = store.windows(conn)
        cup_start = min((w.start_ms for w in windows), default=None)
        counts = {"fills": 0, "funding": 0, "values": 0, "matched": 0, "wallets": 0}
        for wallet in store.wallets(conn):
            counts["wallets"] += 1
            begin = cup_start if cup_start is not None else wallet.registered_ms
            for stream in self.kinds:
                counts["fills"] += await self._guard(f"{stream}:{wallet.address}", self._read_fills(wallet, stream, begin))
            counts["values"] += await self._guard(f"value:{wallet.address}", self._read_value(wallet))
            counts["funding"] += await self._guard(f"funding:{wallet.address}", self._read_funding(wallet, begin))
        counts["matched"] = await self._guard("match", self._match())
        return counts

    async def _guard(self, name: str, job) -> int:
        """One wallet's read failing is counted and the pass goes on; a database error stops it."""
        try:
            return await job
        except psycopg.Error:
            raise
        except (SourceError, ValueError) as exc:
            self.failures[name.split(":")[0]] = self.failures.get(name.split(":")[0], 0) + 1
            logger.warning("cup %s failed: %s", name, exc)
            if "unknown market" in str(exc):
                self._markets_ms = 0  # a market listed since the last read: read the list again next time
            return 0

    async def _read_fills(self, wallet: store.Wallet, stream: str, begin: int) -> int:
        conn, now = self.db(), self.now_ms()
        done = store.cursor(conn, wallet.address, stream)
        start = max(begin, (done - OVERLAP_MS) if done is not None else begin)
        until = now - LAG_MS
        added = 0
        while start < until:
            end = min(start + SLICE_MS, until)
            got, end = await self._slice(wallet, stream, start, end)
            added += store.insert_fills(conn, wallet.address, got, now)
            store.set_cursor(conn, wallet.address, stream, end)
            start = end + 1
        return added

    async def _slice(self, wallet: store.Wallet, stream: str, start: int, end: int) -> tuple[list[sources.Fill], int]:
        """Every fill between start and end, or, when that takes more than MAX_PAGES pages, every fill
        of a shorter stretch from start. Returns the fills and where the stretch read ends."""
        while True:
            fills: list[sources.Fill] = []
            for page in range(MAX_PAGES):
                got, rows = await sources.wallet_fills(self.http, stream, wallet.evm, start, end, self.known, skip=page * sources.TRADE_PAGE)
                await self._pace()
                fills.extend(got)
                if rows < sources.TRADE_PAGE:
                    return fills, end
            if end - start <= MIN_SLICE_MS:
                raise SourceError(f"{stream}: more than {MAX_PAGES * sources.TRADE_PAGE} fills in one minute")
            end = start + (end - start) // 2

    async def _read_funding(self, wallet: store.Wallet, begin: int) -> int:
        conn, now = self.db(), self.now_ms()
        done = store.cursor(conn, wallet.address, "funding")
        start = max(begin, (done - OVERLAP_MS) if done is not None else begin)
        until = now - LAG_MS
        if start >= until:
            return 0
        payments: list[sources.Payment] = []
        for subaccount in store.subaccounts(conn, wallet.address):
            skip = 0
            while True:
                got, rows, older = await sources.subaccount_funding(self.http, subaccount, start, until, skip=skip)
                await self._pace()
                payments.extend(got)
                if older or rows < sources.SMALL_PAGE:
                    break
                skip += rows
                if skip >= 50 * sources.SMALL_PAGE:
                    raise SourceError("funding: too many payments in one read")
        added = store.insert_funding(conn, wallet.address, payments, now)
        store.set_cursor(conn, wallet.address, "funding", until)
        return added

    async def _read_value(self, wallet: store.Wallet) -> int:
        conn, now = self.db(), self.now_ms()
        last = store.last_value_ms(conn, wallet.address)
        if last is not None and now - last < VALUE_EVERY_MS:
            return 0
        value, detail = await sources.account_value(self.http, wallet.evm, sources.dollar_denoms(self.known))
        await self._pace()
        store.insert_value(conn, wallet.address, now, value, detail)
        return 1

    async def _match(self) -> int:
        """Who was on the other side of each fill: the owners trading the other way in the same block
        of the same market. Recorded for information; no score leaves anything out for it."""
        conn = self.db()
        pending = store.unmatched(conn, MATCH_PER_PASS)
        blocks: dict[tuple[str, str, int], list[sources.Side]] = {}
        done = 0
        for fill in pending:
            key = (fill.kind, fill.market_id, fill.executed_ms)
            if key not in blocks:
                blocks[key] = await sources.block_sides(self.http, fill.kind, fill.market_id, fill.executed_ms)
                await self._pace()
            sides = blocks[key]
            if not sides and self.now_ms() - fill.executed_ms < 3_600_000:
                continue  # the indexer may not have the block yet; try again next pass
            others = sorted({s.owner for s in sides if s.direction != fill.direction})
            store.set_counterparties(conn, fill, others, sources.owner_of(fill.subaccount_id) in others)
            done += 1
        return done

    # ------------------------------------------------------------------ the loop
    async def run(self, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()
        backoff = 5.0
        while not stop.is_set():
            started = time.monotonic()
            try:
                counts = await self.pass_once()
                self._beat(counts)
                backoff = 5.0
                logger.info("cup pass: %s", counts)
                wait = max(1.0, PASS_S - (time.monotonic() - started))
            except psycopg.Error as exc:
                logger.warning("cup database error: %s", type(exc).__name__)
                if self.conn is not None:
                    self.conn.close()
                wait, backoff = backoff, min(backoff * 2, 300.0)
            except SourceError as exc:
                logger.warning("cup pass failed: %s", exc)
                wait, backoff = backoff, min(backoff * 2, 300.0)
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    def _beat(self, counts: dict[str, int]) -> None:
        marketdb_store.heartbeat(self.db(), "cup", {"last": counts, "failures": self.failures})
