"""Candles from a deep market, for analysis only. Orders and every risk check still read the chain.

The on-chain BTC market can go hours without a trade, and an hour with no trade has no candle, so
the features would stop for no reason in a quiet stretch. Its price follows an oracle, so the wider
market's candles describe the same asset without the holes. The URL is fixed and every row is checked.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

import httpx

from .base import Candle, ChainUnavailable, ChartCandle

KLINE_URL = "https://fapi.binance.com/fapi/v1/klines"
FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"
MAX_PAGES = 40  # a backtest's history, paged: 40 x 1500 rows is more than a year of 15-minute bars
MAX_FUNDING_RATE = Decimal("0.05")  # a settled rate past 5% per interval is a bad row
SOURCE_NAME = "binance"
MAX_ROWS = 1500  # what the endpoint gives in one call
MAX_BODY_BYTES = 1_000_000
TIMEOUT_S = 8.0
_INTERVALS = {60_000: "1m", 300_000: "5m", 900_000: "15m", 3_600_000: "1h", 14_400_000: "4h", 86_400_000: "1d"}
_USER_AGENT = "halo-trade/1.0"


def symbol_for(ticker: str) -> str:
    """'BTC/USDC PERP' -> 'BTCUSDT'. The ticker comes from our own settings."""
    base = ticker.split("/")[0].strip().upper()
    if not base.isalnum():
        raise ValueError(f"cannot name a reference market for {ticker!r}")
    return f"{base}USDT"


def _price(value: Any) -> Decimal:
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise ChainUnavailable("bad candle price") from exc
    if not price.is_finite() or price <= 0:
        raise ChainUnavailable("bad candle price")
    return price


def _volume(row: list[Any]) -> Optional[Decimal]:
    """How much traded in the bar, in the asset. Only drawn, never decided on, so an odd one is left out."""
    if len(row) < 6:
        return None
    try:
        volume = Decimal(str(row[5]))
    except InvalidOperation:
        return None
    return volume if volume.is_finite() and volume >= 0 else None


def parse_rows(body: bytes, period_ms: int, now_ms: int, closed_only: bool, with_volume: bool = False) -> list[Candle]:
    """Oldest first. One bad row refuses the whole answer: half a history would still look fine.

    `with_volume` is for the page's chart; what the agent reads never carries it.
    """
    try:
        rows = json.loads(body)
    except ValueError as exc:
        raise ChainUnavailable("reference candles were not JSON") from exc
    if not isinstance(rows, list):
        raise ChainUnavailable("reference candles were not a list")
    candles: list[Candle] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 5 or isinstance(row[0], bool) or not isinstance(row[0], int):
            raise ChainUnavailable("bad candle row")
        open_ms = row[0]
        open_, high, low, close = (_price(value) for value in row[1:5])
        if high < max(open_, close) or low > min(open_, close) or open_ms % period_ms:
            raise ChainUnavailable("bad candle row")
        if not closed_only or open_ms + period_ms <= now_ms:
            if with_volume:
                candles.append(ChartCandle(open_ms, open_, high, low, close, _volume(row)))
            else:
                candles.append(Candle(open_ms, open_, high, low, close))
    candles.sort(key=lambda candle: candle.open_ms)
    return candles


class ReferenceCandles:
    def __init__(self, symbol: str, http: Optional[httpx.AsyncClient] = None, clock_ms: Optional[Callable[[], int]] = None) -> None:
        self.symbol = symbol
        self._http = http
        self._clock_ms = clock_ms

    async def _get(self, params: dict[str, Any], url: str = KLINE_URL) -> bytes:
        headers = {"User-Agent": _USER_AGENT}
        client = self._http or httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, headers=headers)
        try:
            async with client.stream("GET", url, params=params) as response:
                if response.status_code != 200:
                    raise ChainUnavailable(f"reference candles: status {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise ChainUnavailable("reference candles: response too large")
                return bytes(body)
        except httpx.HTTPError as exc:
            raise ChainUnavailable(f"reference candles: {type(exc).__name__}") from exc
        finally:
            if self._http is None:
                await client.aclose()

    async def read(self, period_ms: int, limit: int, *, closed_only: bool, now_ms: int, with_volume: bool = False) -> list[Candle]:
        if period_ms not in _INTERVALS:
            raise ChainUnavailable("reference candles: no such candle length")
        # One extra row, because the newest one the endpoint returns is the bar still open.
        wanted = max(1, min(MAX_ROWS, math.ceil(limit) + 1))
        body = await self._get({"symbol": self.symbol, "interval": _INTERVALS[period_ms], "limit": wanted})
        return parse_rows(body, period_ms, now_ms, closed_only, with_volume)[-limit:]

    async def history(self, period_ms: int, start_ms: int, end_ms: int) -> list[Candle]:
        """Closed candles opening in [start_ms, end_ms), oldest first, read page by page. For backtests:
        what the agent reads live still comes through `read`."""
        if period_ms not in _INTERVALS:
            raise ChainUnavailable("reference candles: no such candle length")
        found: dict[int, Candle] = {}
        cursor = start_ms - start_ms % period_ms
        for _ in range(MAX_PAGES):
            if cursor >= end_ms:
                break
            params = {"symbol": self.symbol, "interval": _INTERVALS[period_ms], "startTime": cursor, "endTime": end_ms - 1, "limit": MAX_ROWS}
            rows = parse_rows(await self._get(params), period_ms, end_ms, closed_only=True)
            if not rows:
                break
            for candle in rows:
                found[candle.open_ms] = candle
            cursor = rows[-1].open_ms + period_ms
        else:
            raise ChainUnavailable("reference candles: history longer than the page limit")
        return [found[key] for key in sorted(found) if start_ms <= key < end_ms]

    async def funding(self, start_ms: int, end_ms: int) -> list[tuple[int, Decimal]]:
        """Settled funding rates as (time, rate per interval), oldest first. One bad row refuses all."""
        try:
            rows = json.loads(await self._get({"symbol": self.symbol, "startTime": start_ms, "endTime": end_ms, "limit": 1000}, FUNDING_URL))
        except ValueError as exc:
            raise ChainUnavailable("funding history was not JSON") from exc
        if not isinstance(rows, list):
            raise ChainUnavailable("funding history was not a list")
        settled: list[tuple[int, Decimal]] = []
        for row in rows:
            when = row.get("fundingTime") if isinstance(row, dict) else None
            if isinstance(when, bool) or not isinstance(when, int):
                raise ChainUnavailable("bad funding row")
            try:
                rate = Decimal(str(row.get("fundingRate")))
            except InvalidOperation as exc:
                raise ChainUnavailable("bad funding row") from exc
            if not rate.is_finite() or abs(rate) > MAX_FUNDING_RATE:
                raise ChainUnavailable("bad funding row")
            settled.append((when, rate))
        return sorted(settled)
