"""Where the market database's history comes from, read and checked. Every reader returns rows
oldest first and refuses a whole answer with one bad row in it, as `chain/reference.py` does.

URLs are fixed here. Responses are size-capped. Nothing here writes; `store.py` does.
"""
from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from .. import fomc
from ..chain.base import ChainUnavailable
from ..chain.reference import parse_rows

MINUTE_MS = 60_000
BINANCE_KLINES = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_FUNDING = "https://fapi.binance.com/fapi/v1/fundingRate"
BYBIT_FUNDING = "https://api.bybit.com/v5/market/funding/history"
OKX_FUNDING = "https://www.okx.com/api/v5/public/funding-rate-history"
INJECTIVE_MARKETS = "https://sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v1/markets"
INJECTIVE_CHART = "https://k8s.global.mainnet.chart.grpc-web.injective.network/api/chart/v1/derivative/history"
INJECTIVE_FUNDING = "https://sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v1/fundingRates"
INJECTIVE_FUNDING_PAGE = 100
BINANCE_PAGE = 1500
INJECTIVE_PAGE = 2000  # the chart API answers at most this many bars
MAX_BODY_BYTES = 4_000_000
TIMEOUT_S = 15.0
MAX_RATE = Decimal("0.05")
USER_AGENT = "halo-trade-marketdb/1.0"


class SourceError(ChainUnavailable):
    """A source could not be read, or answered with something we do not accept."""


@dataclass(frozen=True)
class Bar:
    open_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float]


@dataclass(frozen=True)
class Funding:
    venue: str
    symbol: str
    settle_ms: int
    rate: float


class Http:
    """One client for a run. Rate pacing is the caller's: each source has its own limits."""

    def __init__(self, client: Optional[httpx.AsyncClient] = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, headers={"User-Agent": USER_AGENT})

    async def get(self, url: str, params: dict[str, Any]) -> bytes:
        try:
            async with self._client.stream("GET", url, params=params) as response:
                if response.status_code != 200:
                    raise SourceError(f"{url}: status {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise SourceError(f"{url}: response too large")
                return bytes(body)
        except httpx.HTTPError as exc:
            raise SourceError(f"{url}: {type(exc).__name__}") from exc

    async def json(self, url: str, params: dict[str, Any]) -> Any:
        try:
            return json.loads(await self.get(url, params))
        except ValueError as exc:
            raise SourceError(f"{url}: not JSON") from exc

    async def aclose(self) -> None:
        await self._client.aclose()


def _rate(value: Any) -> float:
    try:
        rate = Decimal(str(value))
    except InvalidOperation as exc:
        raise SourceError("bad funding rate") from exc
    if not rate.is_finite() or abs(rate) > MAX_RATE:
        raise SourceError("bad funding rate")
    return float(rate)


def _ms(value: Any) -> int:
    if isinstance(value, bool):
        raise SourceError("bad time")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise SourceError("bad time") from exc
    if not 1_500_000_000_000 < number < 4_000_000_000_000:
        raise SourceError("bad time")
    return number


# ---------------------------------------------------------------------- Binance
async def binance_minutes(http: Http, symbol: str, start_ms: int, end_ms: int) -> list[Bar]:
    """One page of closed 1-minute candles opening in [start_ms, end_ms)."""
    params = {"symbol": symbol, "interval": "1m", "startTime": start_ms, "endTime": end_ms - 1, "limit": BINANCE_PAGE}
    try:
        candles = parse_rows(await http.get(BINANCE_KLINES, params), MINUTE_MS, end_ms, closed_only=True, with_volume=True)
    except ChainUnavailable as exc:
        raise SourceError(str(exc)) from exc
    return [Bar(c.open_ms, float(c.open), float(c.high), float(c.low), float(c.close), None if c.volume is None else float(c.volume)) for c in candles if start_ms <= c.open_ms < end_ms]


async def binance_funding(http: Http, symbol: str, start_ms: int, end_ms: int) -> list[Funding]:
    rows = await http.json(BINANCE_FUNDING, {"symbol": symbol, "startTime": start_ms, "endTime": end_ms, "limit": 1000})
    if not isinstance(rows, list):
        raise SourceError("binance funding was not a list")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise SourceError("bad binance funding row")
        out.append(Funding("binance", symbol, _ms(row.get("fundingTime")), _rate(row.get("fundingRate"))))
    return sorted(out, key=lambda item: item.settle_ms)


# ---------------------------------------------------------------------- Bybit and OKX
async def bybit_funding(http: Http, symbol: str, end_ms: int) -> list[Funding]:
    """Up to 200 settlements ending at `end_ms`, newest last. Page backwards by passing the oldest time."""
    body = await http.json(BYBIT_FUNDING, {"category": "linear", "symbol": symbol, "limit": 200, "endTime": end_ms})
    if not isinstance(body, dict) or body.get("retCode") != 0:
        raise SourceError("bybit funding refused")
    rows = (body.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise SourceError("bybit funding had no list")
    out = []
    for row in rows:
        if not isinstance(row, dict):
            raise SourceError("bad bybit funding row")
        out.append(Funding("bybit", symbol, _ms(row.get("fundingRateTimestamp")), _rate(row.get("fundingRate"))))
    return sorted(out, key=lambda item: item.settle_ms)


async def okx_funding(http: Http, inst_id: str, before_ms: Optional[int] = None) -> list[Funding]:
    """Up to 100 settlements, newest first from OKX, returned oldest first. OKX keeps about 3 months."""
    params: dict[str, Any] = {"instId": inst_id, "limit": 100}
    if before_ms is not None:
        params["after"] = before_ms  # OKX: records older than this time
    body = await http.json(OKX_FUNDING, params)
    if not isinstance(body, dict) or str(body.get("code")) != "0" or not isinstance(body.get("data"), list):
        raise SourceError("okx funding refused")
    out = []
    for row in body["data"]:
        if not isinstance(row, dict):
            raise SourceError("bad okx funding row")
        out.append(Funding("okx", inst_id, _ms(row.get("fundingTime")), _rate(row.get("realizedRate") or row.get("fundingRate"))))
    return sorted(out, key=lambda item: item.settle_ms)


# ---------------------------------------------------------------------- Injective mainnet
async def injective_market_id(http: Http, ticker: str) -> str:
    body = await http.json(INJECTIVE_MARKETS, {"marketStatus": "active"})
    markets = body.get("markets") if isinstance(body, dict) else body
    if not isinstance(markets, list):
        raise SourceError("injective markets had no list")
    found = [m.get("marketId") for m in markets if isinstance(m, dict) and m.get("ticker") == ticker]
    if len(found) != 1 or not isinstance(found[0], str) or not found[0].startswith("0x"):
        raise SourceError(f"injective market {ticker!r} not found once")
    return found[0]


async def injective_funding(http: Http, market_id: str, ticker: str, skip: int = 0) -> tuple[list[Funding], int]:
    """One page of the market's hourly settlements, `skip` from the newest, returned oldest first, with
    how many the indexer holds. The rate is per hour and includes the market's built-in interest."""
    body = await http.json(INJECTIVE_FUNDING, {"marketId": market_id, "limit": INJECTIVE_FUNDING_PAGE, "skip": skip})
    if not isinstance(body, dict) or not isinstance(body.get("fundingRates"), list):
        raise SourceError("injective funding had no list")
    out = []
    for row in body["fundingRates"]:
        if not isinstance(row, dict) or row.get("marketId") != market_id:
            raise SourceError("bad injective funding row")
        out.append(Funding("injective", ticker, _ms(row.get("timestamp")), _rate(row.get("rate"))))
    total = (body.get("paging") or {}).get("total")
    return sorted(out, key=lambda item: item.settle_ms), int(total) if isinstance(total, (int, float)) and not isinstance(total, bool) else len(out)


async def injective_minutes(http: Http, market_id: str, start_ms: int, end_ms: int) -> list[Bar]:
    """Closed 1-minute bars from the market's own trades in [start_ms, end_ms). A minute with no trade has none."""
    body = await http.json(INJECTIVE_CHART, {"marketId": market_id, "resolution": "1", "from": start_ms // 1000, "to": end_ms // 1000})
    if not isinstance(body, dict):
        raise SourceError("injective chart was not an object")
    if body.get("s") == "no_data":
        return []
    times = body.get("t") or []
    columns = [body.get(key) or [] for key in ("o", "h", "l", "c")]
    volumes = body.get("v") or []
    if any(len(column) != len(times) for column in columns):
        raise SourceError("injective chart columns differ in length")
    out = []
    for index, raw in enumerate(times):
        open_ms = _ms(int(raw) * 1000 if isinstance(raw, (int, float)) and not isinstance(raw, bool) else raw)
        try:
            o, h, l, c = (float(column[index]) for column in columns)
        except (TypeError, ValueError) as exc:
            raise SourceError("bad injective price") from exc
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)) or h < max(o, c) or l > min(o, c) or open_ms % MINUTE_MS:
            raise SourceError("bad injective bar")
        volume = None
        if index < len(volumes):
            try:
                volume = float(volumes[index])
            except (TypeError, ValueError):
                volume = None
            if volume is not None and (not math.isfinite(volume) or volume < 0):
                volume = None
        if start_ms <= open_ms < end_ms and open_ms + MINUTE_MS <= end_ms:
            out.append(Bar(open_ms, o, h, l, c, volume))
    return sorted(out, key=lambda bar: bar.open_ms)


# ---------------------------------------------------------------------- the Fed
async def fomc_meetings(http: Http) -> list[int]:
    try:
        return fomc.meetings(await http.get(fomc.CALENDAR_URL, {}))
    except fomc.NoCalendar as exc:
        raise SourceError("no fed calendar") from exc


async def paced(seconds: float) -> None:
    await asyncio.sleep(seconds)
