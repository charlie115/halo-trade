"""The real chain backend: injective-py v2, every order inside an authz MsgExec.

What this module deliberately does not take from the SDK's broadcaster:

- `AsyncClient.get_sequence()` returns and then increments a local counter, before simulation
  and before anyone knows the tx will land. We read the sequence from the chain for each tx.
- `AsyncClient.timeout_height` is refreshed by a background task every 20 s, so it can already
  be in the past when a tx is signed. We read the height for each tx and cancel that task.
- `GasHeuristicsGasLimitEstimator` allows 105k for a derivative market order. The testnet node
  meters 450k to 500k for one order on the BTC/USDC market, so our limits below come from what
  the node simulated, not from the SDK or from the chain's table of fixed gas.
- On a sequence mismatch nothing here re-signs or re-sends. `broadcast` reports nothing about
  CheckTx because a re-broadcast of an already included tx also fails CheckTx with a mismatch;
  only `lookup` decides, by hash and timeout_height.

Prices, quantities and margins on the v2 API are human values times 1e18. A subaccount deposit is
the token's smallest unit times 1e18, see `deposit_from_chain` (measured on testnet 2026-11-09
and 2026-11-10, chain v1.20.4-bl.2).
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Awaitable, Callable, Optional, Sequence

import grpc
import httpx
from google.protobuf import json_format
from pyinjective.async_client_v2 import AsyncClient
from pyinjective.client.model.pagination import PaginationOption
from pyinjective.composer_v2 import Composer
from pyinjective.constant import GAS_PRICE
from pyinjective.core.network import Network
from pyinjective.proto.injective.exchange.v2 import order_pb2, tx_pb2 as exchange_tx_pb2
from pyinjective.proto.injective.oracle.v1beta1 import (
    oracle_pb2,
    query_pb2 as oracle_query_pb2,
    query_pb2_grpc as oracle_query_grpc,
)
from pyinjective.transaction import Transaction
from pyinjective.wallet import Address, PrivateKey

from . import grants as grants_module
from .base import (
    Account,
    Candle,
    ChainThrottled,
    ChainUnavailable,
    ChartCandle,
    GrantStatus,
    fill_quiet_bars,
    MarketInfo,
    MarketSnapshot,
    OrderKind,
    OrderRefused,
    OrderRequest,
    Position,
    RestingOrder,
    Side,
    SignedTx,
    TxResult,
    TxStatus,
    positions_may_be_shared,
    requests_are_urgent,
    urgent_requests,
)
from .limiter import RequestLimiter
from .shared import SNAPSHOT_TTL_MS, SharedValue
from .stream import AccountStream

logger = logging.getLogger(__name__)

E18 = Decimal(10) ** 18

MAINNET_CHAIN_ID = "injective-1"
TESTNET_CHAIN_ID = "injective-888"

# CheckTx: the node already holds this exact tx. Same bytes sent twice, which is what we want.
CODE_TX_IN_MEMPOOL_CACHE = 19

# The chain never includes a tx after timeout_height, but the node answering GetTx can trail the
# node that told us the height. Calling a tx expired too early would allow a second execution,
# so it needs this many extra blocks of "not found". About 2 s at 0.6 s blocks.
EXPIRY_MARGIN_BLOCKS = 3

# Gas limits. What the testnet node simulated on 2026-11-10 for BTC/USDC PERP, whose quote is an
# erc20 token (`fixed_gas_enabled` is true there, and the node still meters this much):
#   one market order signed by the wallet itself      534,527
#   one limit order signed by the wallet itself       544,427
#   one market order inside MsgExec                   552,587
#   one limit order inside MsgExec                    561,011
#   a limit entry and its stop inside one MsgExec   1,054,260 at most
# So an order costs 450k to 500k and the rest of a transaction under 110k. Two real deposits used
# up to 6% more than their simulation. The first limits here (250k and 270k for an order) were
# under all of this: every order would have run out of gas. A close and a cancel cannot be
# simulated without a position or a resting order, so they get the same budget as an order until
# a real run measures them. Unused gas is not refunded, but at 1.6e8 inj per gas a 2-order tx
# costs under 0.0003 INJ. The receipt memo (receipts.py, 72 characters) adds about 740 gas at the
# chain's 10 gas a byte of transaction, well inside these margins.
MAX_MEMO_CHARS = 256  # the chain's limit on a tx memo
GAS_ANTE = 150_000
GAS_MSG_EXEC = 50_000
GAS_MARKET_ORDER = 650_000
GAS_LIMIT_ORDER = 650_000
GAS_CANCEL_ORDER = 650_000

# CONDITIONAL | TYPE_MARKET and no direction bit. For conditional orders the direction bits mean
# trigger higher/lower than mark, not buy/sell, so a TAKE_SELL needs HIGHER. With neither bit set
# the chain looks in both directions (keeper/derivative/orders.go processOrderMaskFlags).
CANCEL_CONDITIONAL_MARKET_MASK = int(order_pb2.OrderMask.CONDITIONAL) + int(order_pb2.OrderMask.TYPE_MARKET)

MAX_CID_LENGTH = 36
ORDERBOOK_LEVELS = 200
BOOK_TOP_LEVELS = 10  # levels per side the market archive keeps
BOOK_DEPTH_BPS = (10, 50, 100)  # depth the archive sums within these distances of the mark
MARKET_CACHE_S = 60
ONE_HOUR_MS = 3_600_000
FIFTEEN_MIN_MS = 900_000
# The candle lengths the page's chart can ask for, as the chart API names them.
CHART_RESOLUTIONS = {60_000: "1", 300_000: "5", FIFTEEN_MIN_MS: "15", ONE_HOUR_MS: "60", 14_400_000: "240", 86_400_000: "D"}
MIN_CALL_S = 0.05  # a call that waited for its slot still gets this long
# A read the chain stream vouches for is used again for at most this long, then read afresh: the
# stream misses a conditional order cancelled from outside this service (stream.py).
STREAM_REUSE_MS = 60_000
# After we sign for a subaccount its reads are not kept for this long. Our own cancel of a stop is
# one of the changes the stream does not carry, and a tx is final well inside this (20 blocks).
SIGNED_SETTLE_MS = 60_000

CHART_BASE_URLS = {
    "testnet": "https://k8s.testnet.chart.grpc-web.injective.network",
    "mainnet": "https://k8s.global.mainnet.chart.grpc-web.injective.network",
}

_TRANSPORT_ERRORS = (grpc.RpcError, asyncio.TimeoutError, ConnectionError, OSError, httpx.HTTPError)

# Every state query is answered with the height its node served it at (checked on testnet).
HEIGHT_HEADER = "x-cosmos-block-height"
_response_heights: contextvars.ContextVar[Optional[list[int]]] = contextvars.ContextVar("response_heights", default=None)


def record_response_height(height: int) -> None:
    heights = _response_heights.get()
    if heights is not None:
        heights.append(height)


def _retry_after_seconds(value: Any) -> Optional[float]:
    """Retry-After as a number of seconds. The HTTP-date form falls back to our own backoff."""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def _grpc_metadata(exc: Any, key: str) -> Optional[str]:
    for read in ("trailing_metadata", "initial_metadata"):
        method = getattr(exc, read, None)
        for name, value in (method() if callable(method) else None) or ():
            if name == key:
                return value
    return None


def rate_refusal(exc: BaseException) -> Optional[ChainThrottled]:
    """A rate refusal from either transport, also when something already wrapped it."""
    source = exc.__cause__ if isinstance(exc, ChainUnavailable) and exc.__cause__ is not None else exc
    if isinstance(source, httpx.HTTPStatusError) and source.response.status_code == 429:
        return ChainThrottled(_retry_after_seconds(source.response.headers.get("retry-after")))
    if isinstance(source, grpc.RpcError):
        code = getattr(source, "code", None)
        details = getattr(source, "details", None)
        if (callable(code) and code() is grpc.StatusCode.RESOURCE_EXHAUSTED) or "429" in str(details() if callable(details) else ""):
            return ChainThrottled(_retry_after_seconds(_grpc_metadata(source, "retry-after")))
    return None


class _HeightCookies:
    """Wraps the SDK's cookie assistant, the only hook it offers on a response's gRPC metadata."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def process_response_metadata(self, grpc_call: Any) -> None:
        await self._inner.process_response_metadata(grpc_call)
        metadata = await grpc_call.initial_metadata()
        value = metadata.get(HEIGHT_HEADER)
        if value is not None:
            record_response_height(int(value))


class MainnetRefused(RuntimeError):
    """Signing or broadcasting on mainnet without settings.allow_mainnet."""


class GranteeAccountNotFound(ChainUnavailable):
    """The signing key has no account on chain yet, so it has never been funded."""


class InFlightTx(ChainUnavailable):
    """The previous tx from this key may still land. Wait until it is final before signing."""


def from_chain(value: Any) -> Decimal:
    """v2 API value (human value times 1e18) to a human Decimal."""
    return Decimal(str(value)) / E18 if value not in (None, "") else Decimal(0)


def deposit_from_chain(value: Any, decimals: int) -> Decimal:
    """A subaccount deposit to whole tokens.

    Prices, quantities and margins arrive as the human value times 1e18. A deposit arrives as the
    token's smallest unit times 1e18 (18 USDC is 18_000_000 times 1e18), so it also loses the
    token's decimals.
    """
    return from_chain(value) / Decimal(10) ** decimals


def quantize(value: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (value / tick).to_integral_value(rounding=rounding) * tick


def is_buy(side: Side) -> bool:
    return side is Side.LONG


def conditional_order_type(kind: OrderKind, side: Side) -> str:
    """STOP_SELL closes a long. `side` is the direction of the order itself."""
    prefix = "STOP" if kind is OrderKind.STOP else "TAKE"
    return f"{prefix}_{'BUY' if is_buy(side) else 'SELL'}"


def trigger_is_above_mark(kind: OrderKind, side: Side) -> bool:
    """STOP_BUY and TAKE_SELL sit above mark, STOP_SELL and TAKE_BUY below.

    This follows CheckValidConditionalPrice in the chain code. Injective's trading docs have TAKE
    the other way round.
    """
    return (kind is OrderKind.STOP) == is_buy(side)


def round_worst_price(price: Decimal, tick: Decimal, buying: bool) -> Decimal:
    """A buy never pays more than asked, a sell never receives less."""
    return quantize(price, tick, ROUND_FLOOR if buying else ROUND_CEILING)


def round_trigger(price: Decimal, tick: Decimal, kind: OrderKind, side: Side) -> Decimal:
    """Rounds toward mark, so the distance to the trigger does not grow."""
    return quantize(price, tick, ROUND_FLOOR if trigger_is_above_mark(kind, side) else ROUND_CEILING)


def classify_conditional(buying: bool, trigger: Decimal, mark: Decimal) -> OrderKind:
    """Chain queries omit the order type, so infer it from direction and side of mark."""
    return OrderKind.STOP if buying == (trigger > mark) else OrderKind.TAKE


def predicted_funding_rate(market_info: dict, funding_info: dict) -> Decimal:
    """Rate for the current interval, the same arithmetic as the chain's hourly funding."""
    cumulative_price = from_chain(funding_info.get("cumulativePrice"))
    interval = int(market_info.get("fundingInterval") or 0)
    elapsed = int(funding_info.get("lastTimestamp") or 0) + interval - int(market_info.get("nextFundingTimestamp") or 0)
    twap = cumulative_price / (Decimal(elapsed) * 24) if elapsed > 0 else Decimal(0)
    rate = twap + from_chain(market_info.get("hourlyInterestRate"))
    cap = from_chain(market_info.get("hourlyFundingRateCap"))
    return max(-cap, min(cap, rate))


def _chart_volumes(data: dict) -> dict[int, Decimal]:
    """Volume by bar open time from a chart API answer. Only drawn, so an odd value is left out."""
    volumes: dict[int, Decimal] = {}
    times = data.get("t") or []
    for index, raw in enumerate((data.get("v") or [])[: len(times)]):
        try:
            volume = Decimal(str(raw))
        except ArithmeticError:
            continue
        if volume.is_finite() and volume >= 0:
            volumes[int(times[index]) * 1000] = volume
    return volumes


def depth_within_collar(levels: Sequence[dict], limit_price: Decimal, is_bid: bool) -> Decimal:
    total = Decimal(0)
    for level in levels:
        price = from_chain(level["p"])
        if (price >= limit_price) if is_bid else (price <= limit_price):
            total += price * from_chain(level["q"])
    return total


def gas_limit_for(messages: Sequence[Any]) -> int:
    gas = GAS_ANTE + GAS_MSG_EXEC
    for message in messages:
        if isinstance(message, exchange_tx_pb2.MsgCreateDerivativeMarketOrder):
            gas += GAS_MARKET_ORDER
        elif isinstance(message, exchange_tx_pb2.MsgCreateDerivativeLimitOrder):
            gas += GAS_LIMIT_ORDER
        elif isinstance(message, exchange_tx_pb2.MsgCancelDerivativeOrder):
            gas += GAS_CANCEL_ORDER
        else:
            raise ValueError(f"no gas budget for {type(message).__name__}")
    return gas


def sign_transaction(
    private_key: PrivateKey,
    messages: Sequence[Any],
    account_number: int,
    sequence: int,
    chain_id: str,
    gas_limit: int,
    fee_coin: Any,
    timeout_height: int,
    memo: str = "",
) -> tuple[bytes, str]:
    """One signature over one sign doc. Returns the raw tx and its hash. The memo is signed with it."""
    if len(memo) > MAX_MEMO_CHARS:
        raise ValueError("memo too long")
    public_key = private_key.to_public_key()
    transaction = (
        Transaction()
        .with_messages(*messages)
        .with_sequence(sequence)
        .with_account_num(account_number)
        .with_chain_id(chain_id)
        .with_gas(gas_limit)
        .with_fee([fee_coin])
        .with_memo(memo)
        .with_timeout_height(timeout_height)
    )
    signature = private_key.sign(transaction.get_sign_doc(public_key).SerializeToString())
    tx_bytes = transaction.get_tx_data(signature, public_key)
    return tx_bytes, hashlib.sha256(tx_bytes).hexdigest().upper()


def load_grantee_key(path: str) -> str:
    """Read a hex private key from a file only its owner can read."""
    if not path:
        raise ValueError("HALO_GRANTEE_KEY_PATH is not set")
    mode = os.stat(path).st_mode
    if stat.S_IMODE(mode) & 0o077:
        raise PermissionError(f"{path} must not be readable by group or others (chmod 600)")
    with open(path, encoding="ascii") as handle:
        key = handle.read().strip()
    return key[2:] if key.startswith("0x") else key


# The endpoints an operator may point elsewhere (Settings.chain_endpoints), by the SDK's own names.
ENDPOINT_NAMES = frozenset({"grpc_endpoint", "grpc_exchange_endpoint", "grpc_explorer_endpoint", "chain_stream_endpoint", "lcd_endpoint", "tm_websocket_endpoint"})


@dataclass(frozen=True)
class _KeptRead:
    """One account read as the chain answered it, before valuing: the stream can vouch for it later."""

    deposit: dict
    position: dict
    conditional: dict
    height: int
    read_from_ms: int


class InjectiveChain:
    """Implements `ChainBackend` for one perpetual market and one grantee key."""

    def __init__(
        self,
        network: str,
        grantee_private_key: str,
        market_ticker: str,
        tx_timeout_blocks: int,
        collar: Decimal,
        allow_mainnet: bool = False,
        market_id: Optional[str] = None,
        client: Optional[Any] = None,
        clock_ms: Optional[Callable[[], int]] = None,
        chart_base_url: Optional[str] = None,
        native_chart_base_url: Optional[str] = None,
        rpc_timeout_s: float = 10.0,
        candle_network: Optional[str] = None,
        candle_client: Optional[Any] = None,
        reference_candles: Optional[Any] = None,
        chain_rps: float = 15,
        indexer_rps: float = 30,
        endpoints: Optional[dict[str, str]] = None,
        stream_reuse_ms: int = STREAM_REUSE_MS,
    ) -> None:
        if network == "testnet":
            self._network = Network.testnet()
        elif network == "mainnet":
            self._network = Network.mainnet()
        else:
            raise ValueError(f"unsupported network {network!r}")
        # A paid RPC or our own node in place of the public endpoints, one by one. The chain id and the
        # fee denom stay the network's, so an endpoint of another network fails at its first read.
        for name, value in (endpoints or {}).items():
            if name not in ENDPOINT_NAMES:
                raise ValueError(f"unknown endpoint {name!r}")
            setattr(self._network, name, value)
        self._allow_mainnet = allow_mainnet
        self._key = PrivateKey.from_hex(grantee_private_key)
        self.grantee_address = self._key.to_public_key().to_address().to_acc_bech32()
        self._market_ticker = market_ticker
        self._market_id = market_id
        self._tx_timeout_blocks = tx_timeout_blocks
        self._collar = collar
        self._clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self._candle_network = candle_network or self._network.env
        if self._candle_network != self._network.env and (self._network.env, self._candle_network) != ("testnet", "mainnet"):
            raise ValueError("candles may come from another network only on testnet, and only from mainnet")
        self._chart_base_url = chart_base_url or CHART_BASE_URLS[self._candle_network]
        self._native_chart_base_url = native_chart_base_url or CHART_BASE_URLS["mainnet"]
        self._candle_client = candle_client
        self._candle_market_id: Optional[str] = None
        self._reference_candles = reference_candles
        self.candle_source = "injective"  # where the newest candle read came from, for the page's credit line
        self._rpc_timeout_s = rpc_timeout_s
        self._composer = Composer(network=self._network.string())
        self._client = client
        self._oracle_stub: Any = None
        self._market_info: Optional[MarketInfo] = None
        self._market_info_at_ms = 0
        self._quote_decimals = 6
        self._sign_lock = asyncio.Lock()
        self._market_lock = asyncio.Lock()
        self._last_signed: Optional[SignedTx] = None
        self._chain_limiter = RequestLimiter(chain_rps)
        self._indexer_limiter = RequestLimiter(indexer_rps)
        self._raw_market: SharedValue[dict] = SharedValue(SNAPSHOT_TTL_MS, self._clock_ms)
        # Every position in this market, by subaccount, with its height: one read for all quiet wallets.
        self._market_positions: SharedValue[tuple[dict[str, dict], Optional[int]]] = SharedValue(SNAPSHOT_TTL_MS, self._clock_ms)
        # The chain stream, while `run_stream` runs. Without it every account read is a fresh one.
        self._stream: Optional[AccountStream] = None
        self._stream_reuse_ms = stream_reuse_ms
        self._kept_reads: dict[str, _KeptRead] = {}  # by subaccount: the last read the stream can vouch for
        self._signed_ms: dict[str, int] = {}  # by subaccount: when we last signed for it

    @property
    def throttled_total(self) -> int:
        return self._chain_limiter.throttled + self._indexer_limiter.throttled

    # Guards -----------------------------------------------------------------------------------

    @property
    def is_mainnet(self) -> bool:
        return self._network.env == "mainnet" or self._network.chain_id == MAINNET_CHAIN_ID

    def _assert_signing_allowed(self) -> None:
        if self.is_mainnet and not self._allow_mainnet:
            raise MainnetRefused("mainnet signing and broadcasting need settings.allow_mainnet")

    @staticmethod
    def _assert_subaccount_of(granter: str, subaccount_id: str) -> None:
        owner = Address.from_acc_bech32(granter).get_ethereum_address().lower()
        if not subaccount_id.lower().startswith(owner) or len(subaccount_id) != 66:
            raise ValueError("subaccount does not belong to granter")

    def _ensure_client(self) -> Any:
        if self._client is None:
            self._network.chain_cookie_assistant = _HeightCookies(self._network.chain_cookie_assistant)
            client = AsyncClient(self._network)
            # Nothing here uses the cached timeout height, so stop the task that refreshes it.
            client._cancel_timeout_height_sync_task()
            self._client = client
        return self._client

    async def _limited(self, awaitable: Awaitable[Any], limiter: RequestLimiter) -> Any:
        """A request slot, then the call, both inside one `rpc_timeout_s`. Raw errors pass through,
        except a rate refusal, which pauses the bucket and becomes `ChainThrottled`."""
        started = time.monotonic()
        try:
            await limiter.acquire(urgent=requests_are_urgent(), timeout_s=self._rpc_timeout_s)
        except BaseException:
            getattr(awaitable, "close", lambda: None)()
            raise
        try:
            result = await asyncio.wait_for(awaitable, max(MIN_CALL_S, self._rpc_timeout_s - (time.monotonic() - started)))
        except Exception as exc:
            throttled = rate_refusal(exc)
            if throttled is None:
                raise
            limiter.refused(throttled.retry_after_s)
            raise throttled from exc
        limiter.succeeded()
        return result

    async def _rpc(self, awaitable: Awaitable[Any], limiter: Optional[RequestLimiter] = None) -> Any:
        try:
            return await self._limited(awaitable, limiter or self._chain_limiter)
        except _TRANSPORT_ERRORS as exc:
            raise ChainUnavailable("chain request failed") from exc
        except (json_format.Error, TypeError, KeyError, ValueError) as exc:
            # A response we cannot read says nothing about what happened on chain.
            raise ChainUnavailable("chain response could not be parsed") from exc

    async def _state_read(self, awaitable: Awaitable[Any]) -> tuple[Any, Optional[int]]:
        """One state query, and the height its node served it at when the response says."""
        seen: list[int] = []
        token = _response_heights.set(seen)
        try:
            return await self._rpc(awaitable), (seen[-1] if seen else None)
        finally:
            _response_heights.reset(token)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close_chain_channel()
        if self._candle_client is not None and hasattr(self._candle_client, "close_chain_channel"):
            await self._candle_client.close_chain_channel()

    # The chain stream ----------------------------------------------------------------------

    async def run_stream(self, stop: asyncio.Event) -> None:
        """Keeps the chain stream for the life of the server. While it runs, an account read it can
        vouch for is not repeated (stream.py). If it fails, reads simply go on as fresh reads."""
        stream = AccountStream(self._stream_subscribe, self._clock_ms)
        self._stream = stream
        try:
            await stream.run(stop)
        finally:
            self._stream = None
            self._kept_reads.clear()

    def stream_status(self) -> Optional[dict[str, object]]:
        return None if self._stream is None else self._stream.status()

    async def _stream_subscribe(self, subaccounts: list[str], on_message: Callable[[dict], None]) -> None:
        if not subaccounts:
            raise ValueError("an empty filter would stream every subaccount on the chain")
        info = await self.market()
        composer = self._composer
        markets = [info.market_id]
        failures: list[BaseException] = []
        await self._ensure_client().listen_chain_stream_updates(
            callback=on_message,
            on_status_callback=failures.append,
            subaccount_deposits_filter=composer.chain_stream_subaccount_deposits_filter(subaccount_ids=subaccounts),
            derivative_trades_filter=composer.chain_stream_trades_filter(subaccount_ids=subaccounts, market_ids=markets),
            derivative_orders_filter=composer.chain_stream_orders_filter(subaccount_ids=subaccounts, market_ids=markets),
            positions_filter=composer.chain_stream_positions_filter(subaccount_ids=subaccounts, market_ids=markets),
            conditional_order_trigger_failures_filter=composer.chain_stream_conditional_order_trigger_failures_filter(
                subaccount_ids=subaccounts, market_ids=markets
            ),
        )
        if failures:
            raise ChainUnavailable("the chain stream stopped") from failures[-1]

    # Reads ------------------------------------------------------------------------------------

    async def _latest_height(self) -> int:
        return (await self._latest_block())[0]

    async def _latest_block(self) -> tuple[int, int]:
        """(height, header time in ms). The chain's own clock, which stops when the chain does."""
        block = await self._rpc(self._ensure_client().fetch_latest_block())
        header = block["block"]["header"]
        return int(header["height"]), int(datetime.fromisoformat(header["time"]).timestamp() * 1000)

    async def _shared_raw_market(self) -> dict:
        return await self._raw_market.get(self._fetch_raw_market)

    async def _read_market_positions(self) -> tuple[dict[str, dict], Optional[int]]:
        info = await self.market()
        raw, height = await self._state_read(self._ensure_client().fetch_chain_positions_in_market(market_id=info.market_id))
        return {str(entry.get("subaccountId", "")).lower(): entry.get("position") for entry in raw.get("state") or []}, height

    async def _position_from_market(self, subaccount_id: str) -> tuple[dict, Optional[int]]:
        """A subaccount's position from the shared read of the whole market, in the shape its own
        query returns, with that read's height."""
        by_subaccount, height = await self._market_positions.get(self._read_market_positions)
        state = by_subaccount.get(subaccount_id.lower())
        return ({"state": state} if state else {}), height

    async def _fetch_raw_market(self) -> dict:
        """Urgent always: the close and stop paths share this one read with everyone else."""
        with urgent_requests():
            return await self._read_raw_market()

    async def _read_raw_market(self) -> dict:
        client = self._ensure_client()
        if self._market_id:
            response = await self._rpc(client.fetch_chain_derivative_market(market_id=self._market_id))
            return response["market"]
        response = await self._rpc(client.fetch_chain_derivative_markets(status="Active"))
        for entry in response.get("markets", []):
            if entry["market"]["ticker"] == self._market_ticker:
                return entry
        raise ChainUnavailable(f"market {self._market_ticker!r} not found among active markets")

    async def market(self) -> MarketInfo:
        now_ms = self._clock_ms()
        if self._market_info is not None and now_ms - self._market_info_at_ms < MARKET_CACHE_S * 1000:
            return self._market_info
        async with self._market_lock:
            if self._market_info is not None and self._clock_ms() - self._market_info_at_ms < MARKET_CACHE_S * 1000:
                return self._market_info
            raw = await self._fetch_raw_market()
            market = raw["market"]
            if market.get("status") != "Active":
                raise ChainUnavailable(f"market status is {market.get('status')}")
            self._market_id = market["marketId"]
            self._quote_decimals = int(market.get("quoteDecimals") or 6)
            self._market_info = MarketInfo(
                market_id=market["marketId"],
                ticker=market["ticker"],
                quote_denom=market["quoteDenom"],
                price_tick=from_chain(market["minPriceTickSize"]),
                quantity_tick=from_chain(market["minQuantityTickSize"]),
                min_notional=from_chain(market.get("minNotional")),
                taker_fee=from_chain(market["takerFeeRate"]),
                maker_fee=from_chain(market["makerFeeRate"]),
                quote_decimals=self._quote_decimals,
                initial_margin_ratio=from_chain(market["initialMarginRatio"]),
            )
            self._market_info_at_ms = self._clock_ms()
            return self._market_info

    async def _oracle_state(self, market: dict, mark: Decimal) -> tuple[Decimal, Optional[int]]:
        """(oracle pair price, ms of the older of its two sources), for the market's oracle type.

        The price is display-only, so a failed read falls back to the mark. Its time reads as 0,
        which entries see as stale. The chain's OraclePrice query refuses the Provider type (oracle
        code 32); a perpetual's mark comes from its oracle, so there the mark is the oracle price
        and no oracle time is known.
        """
        if market["oracleType"] == "Provider":
            return mark, None
        client = self._ensure_client()
        if self._oracle_stub is None:
            self._oracle_stub = oracle_query_grpc.QueryStub(client.chain_channel)
        request = oracle_query_pb2.QueryOraclePriceRequest(
            oracle_type=oracle_pb2.OracleType.Value(market["oracleType"]),
            base=market["oracleBase"],
            quote=market["oracleQuote"],
        )
        try:
            response = await self._rpc(self._oracle_stub.OraclePrice(request))
        except ChainUnavailable:
            return mark, 0
        state = response.price_pair_state
        if not state.pair_price:
            return mark, 0
        return from_chain(state.pair_price), min(state.base_timestamp, state.quote_timestamp) * 1000

    async def snapshot(self) -> MarketSnapshot:
        info = await self.market()
        client = self._ensure_client()
        raw, book, (height, block_ms) = await asyncio.gather(
            self._shared_raw_market(),
            self._rpc(
                client.fetch_chain_derivative_orderbook(
                    market_id=info.market_id,
                    pagination=PaginationOption(limit=ORDERBOOK_LEVELS),
                )
            ),
            self._latest_block(),
        )
        mark = from_chain(raw["markPrice"])
        oracle_price, oracle_ms = await self._oracle_state(raw["market"], mark)
        bids = book.get("buysPriceLevel") or []
        asks = book.get("sellsPriceLevel") or []
        perpetual = raw.get("perpetualInfo") or {}
        return MarketSnapshot(
            mark_price=mark,
            oracle_price=oracle_price,
            best_bid=max((from_chain(level["p"]) for level in bids), default=Decimal(0)),
            best_ask=min((from_chain(level["p"]) for level in asks), default=Decimal(0)),
            bid_depth_usd=depth_within_collar(bids, mark * (1 - self._collar), is_bid=True),
            ask_depth_usd=depth_within_collar(asks, mark * (1 + self._collar), is_bid=False),
            funding_rate=predicted_funding_rate(
                perpetual.get("marketInfo") or {},
                perpetual.get("fundingInfo") or {},
            ),
            height=height,
            as_of_ms=block_ms if oracle_ms is None else min(block_ms, oracle_ms),
        )

    async def candles_1h(self, limit: int) -> list[Candle]:
        """Closed hourly candles, oldest first.

        Hours with no trades have no candle. Testnet markets can return almost none.
        """
        return await self._closed_candles("60", ONE_HOUR_MS, limit)

    async def candles_15m(self, limit: int) -> list[Candle]:
        """Closed 15-minute candles, oldest first."""
        return await self._closed_candles("15", FIFTEEN_MIN_MS, limit)

    async def live_candles_1h(self, limit: int) -> list[Candle]:
        """Hourly candles including the bar still open. Hours with no trades have no candle, the open one too."""
        return await self._closed_candles("60", ONE_HOUR_MS, limit, closed_only=False)

    async def live_candles(self, period_ms: int, limit: int) -> list[Candle]:
        """Candles of one length for the page's chart: the open bar too, and volume where the source has it."""
        resolution = CHART_RESOLUTIONS.get(period_ms)
        if resolution is None:
            raise ChainUnavailable("no such candle length")
        return await self._closed_candles(resolution, period_ms, limit, closed_only=False, with_volume=True)

    async def _closed_candles(
        self, resolution: str, period_ms: int, limit: int, *, closed_only: bool = True, with_volume: bool = False
    ) -> list[Candle]:
        now_ms = self._clock_ms()
        if self._reference_candles is not None:
            try:
                # The agent's reads ask exactly as they always have; only the chart asks for volume.
                chart_only = {"with_volume": True} if with_volume else {}
                candles = await self._reference_candles.read(period_ms, limit, closed_only=closed_only, now_ms=now_ms, **chart_only)
                self.candle_source = "binance"
                return candles
            except ChainUnavailable as exc:
                logger.warning("reference candles failed, using the chart API: %s", exc)
        self.candle_source = "injective"
        info = await self.market()
        market_id = await self._chart_market_id(info.market_id)
        return await self._chart_history(
            self._chart_base_url, market_id, resolution, period_ms, limit, now_ms, closed_only=closed_only, with_volume=with_volume
        )

    async def _chart_history(
        self, base_url: str, market_id: str, resolution: str, period_ms: int, limit: int, now_ms: int, *, closed_only: bool, with_volume: bool
    ) -> list[Candle]:
        """One read of Injective's chart API: bars built from trades, oldest first."""
        to_s = now_ms // 1000
        params = {
            "marketId": market_id,
            "resolution": resolution,
            "from": to_s - (limit + 2) * (period_ms // 1000),
            "to": to_s,
        }
        url = f"{base_url}/api/chart/v1/derivative/history"

        async def fetch() -> Any:
            async with httpx.AsyncClient(timeout=self._rpc_timeout_s, follow_redirects=False) as http:
                response = await http.get(url, params=params)
                response.raise_for_status()
                return response.json()

        data = await self._rpc(fetch(), self._indexer_limiter)

        candles = [
            Candle(
                open_ms=int(data["t"][i]) * 1000,
                open=Decimal(str(data["o"][i])),
                high=Decimal(str(data["h"][i])),
                low=Decimal(str(data["l"][i])),
                close=Decimal(str(data["c"][i])),
            )
            for i in range(len(data.get("t") or []))
            if not closed_only or int(data["t"][i]) * 1000 + period_ms <= now_ms
        ]
        if with_volume:
            volumes = _chart_volumes(data)
            candles = [
                ChartCandle(candle.open_ms, candle.open, candle.high, candle.low, candle.close, volumes.get(candle.open_ms))
                for candle in candles
            ]
        candles.sort(key=lambda candle: candle.open_ms)
        return candles[-limit:]

    @property
    def uses_reference_candles(self) -> bool:
        """Whether the chart's usual candles are read from the reference market (Binance) first. The
        page's live stream (live.py) then streams that market too."""
        return self._reference_candles is not None

    @property
    def native_candle_network(self) -> str:
        """Where `native_candles` reads: mainnet always, the market's own on a mainnet server."""
        return "mainnet"

    async def native_candles(self, period_ms: int, limit: int) -> list[Candle]:
        """Injective's own chart for this market, for the page only. A testnet server reads the same
        ticker on mainnet, since the testnet market can go days without a trade. Read-only: nothing
        here signs, and the agent never reads these."""
        resolution = CHART_RESOLUTIONS.get(period_ms)
        if resolution is None:
            raise ChainUnavailable("no such candle length")
        now_ms = self._clock_ms()
        if self._network.env == "mainnet":
            market_id = (await self.market()).market_id
        else:
            market_id = await self._mainnet_market_id()
        rows = await self._chart_history(
            self._native_chart_base_url, market_id, resolution, period_ms, limit, now_ms, closed_only=False, with_volume=True
        )
        return fill_quiet_bars(rows, period_ms, now_ms, limit)

    async def _chart_market_id(self, own_market_id: str) -> str:
        """The id the chart API knows the market by. Only differs when candles come from mainnet."""
        if self._candle_network == self._network.env:
            return own_market_id
        return await self._mainnet_market_id()

    def _mainnet_client(self) -> Any:
        """Read-only: this client is never handed to anything that signs or broadcasts."""
        if self._candle_client is None:
            self._candle_client = AsyncClient(Network.mainnet())
            self._candle_client._cancel_timeout_height_sync_task()
        return self._candle_client

    async def native_book(self) -> dict[str, Any]:
        """One read-only look at this ticker's market on mainnet, for the market archive: the mark, the
        best prices, the top levels, depth near the mark and the funding rate. A testnet server reads
        mainnet's market (its own book is only what testers place); a mainnet server reads its own."""
        if self._network.env == "mainnet":
            client, market_id = self._ensure_client(), (await self.market()).market_id
        else:
            client, market_id = self._mainnet_client(), await self._mainnet_market_id()
        response, book, block = await asyncio.gather(
            self._rpc(client.fetch_chain_derivative_market(market_id=market_id)),
            self._rpc(client.fetch_chain_derivative_orderbook(market_id=market_id, pagination=PaginationOption(limit=ORDERBOOK_LEVELS))),
            self._rpc(client.fetch_latest_block()),
        )
        raw = response["market"]
        header = block["block"]["header"]
        mark = from_chain(raw["markPrice"])
        bids = book.get("buysPriceLevel") or []
        asks = book.get("sellsPriceLevel") or []
        perpetual = raw.get("perpetualInfo") or {}
        top = lambda levels, best: [  # noqa: E731
            [str(from_chain(level["p"])), str(from_chain(level["q"]))]
            for level in sorted(levels, key=lambda level: from_chain(level["p"]), reverse=best)[:BOOK_TOP_LEVELS]
        ]
        return {
            "network": "mainnet",
            "event_ms": int(datetime.fromisoformat(header["time"]).timestamp() * 1000),
            "height": int(header["height"]),
            "market_id": market_id,
            "mark": str(mark),
            "best_bid": str(max((from_chain(level["p"]) for level in bids), default=Decimal(0))),
            "best_ask": str(min((from_chain(level["p"]) for level in asks), default=Decimal(0))),
            "funding_rate": str(predicted_funding_rate(perpetual.get("marketInfo") or {}, perpetual.get("fundingInfo") or {})),
            "depth_usd": {
                f"{bps}bps": {
                    "bid": str(depth_within_collar(bids, mark * (1 - Decimal(bps) / 10_000), is_bid=True)),
                    "ask": str(depth_within_collar(asks, mark * (1 + Decimal(bps) / 10_000), is_bid=False)),
                }
                for bps in BOOK_DEPTH_BPS
            },
            "bids": top(bids, True),
            "asks": top(asks, False),
        }

    async def _mainnet_market_id(self) -> str:
        """This ticker's market id on mainnet, looked up once."""
        if self._candle_market_id is None:
            response = await self._rpc(self._mainnet_client().fetch_chain_derivative_markets(status="Active"))
            matches = [entry["market"]["marketId"] for entry in response.get("markets", []) if entry["market"]["ticker"] == self._market_ticker]
            if not matches:
                raise ChainUnavailable(f"market {self._market_ticker!r} not found on mainnet")
            self._candle_market_id = matches[0]
        return self._candle_market_id

    async def account(self, granter: str, subaccount_id: str) -> Account:
        stream = self._stream
        if stream is not None:
            stream.watch(subaccount_id)
            reused = await self._reused_account(stream, subaccount_id)
            if reused is not None:
                return reused
        info = await self.market()
        client = self._ensure_client()
        read_from_ms = self._clock_ms()
        raw, *reads = await asyncio.gather(
            self._shared_raw_market(),
            self._state_read(client.fetch_subaccount_deposit(subaccount_id=subaccount_id, denom=info.quote_denom)),
            (
                self._position_from_market(subaccount_id)
                if positions_may_be_shared()
                else self._state_read(client.fetch_chain_subaccount_position_in_market(subaccount_id=subaccount_id, market_id=info.market_id))
            ),
            self._state_read(
                client.fetch_trader_derivative_conditional_orders(
                    subaccount_id=subaccount_id, market_id=info.market_id
                )
            ),
        )
        (deposit, _), (position_raw, _), (conditional, _) = reads
        heights = [height for _, height in reads]
        # Each query can be answered by a different node: this read is only as new as its oldest.
        if None in heights:
            height = await self._latest_height()
        else:
            height = min(heights)
            self._keep(subaccount_id, _KeptRead(deposit, position_raw, conditional, height, read_from_ms))
        return self._assemble(subaccount_id, raw, deposit, position_raw, conditional, height)

    def _keep(self, subaccount_id: str, read: _KeptRead) -> None:
        """Keeps a read for the stream to vouch for, unless we signed for the subaccount lately or
        while it was being read: then what it shows may be about to change unannounced."""
        sub = subaccount_id.lower()
        signed = self._signed_ms.get(sub)
        if signed is not None and read.read_from_ms - signed < SIGNED_SETTLE_MS:
            self._kept_reads.pop(sub, None)
            return
        self._kept_reads[sub] = read

    async def _reused_account(self, stream: AccountStream, subaccount_id: str) -> Optional[Account]:
        """The last read again, valued at the market now, when the stream saw every block since it
        and none touched this subaccount. Never on the money path, which always reads its own."""
        if requests_are_urgent():
            return None
        kept = self._kept_reads.get(subaccount_id.lower())
        if kept is None or self._clock_ms() - kept.read_from_ms >= self._stream_reuse_ms:
            return None
        through = stream.verified_through(subaccount_id, kept.height)
        if through is None:
            return None
        raw = await self._shared_raw_market()
        return self._assemble(subaccount_id, raw, kept.deposit, kept.position, kept.conditional, through)

    def _assemble(self, subaccount_id: str, raw: dict, deposit: dict, position_raw: dict, conditional: dict, height: int) -> Account:
        mark = from_chain(raw["markPrice"])
        funding_info = (raw.get("perpetualInfo") or {}).get("fundingInfo") or {}
        position = self._parse_position(position_raw.get("state"), mark, funding_info)
        deposits = deposit.get("deposits") or {}
        total = deposit_from_chain(deposits.get("totalBalance"), self._quote_decimals)

        # Opening a position moves its margin out of the deposit, so an account value has to add
        # it back. Otherwise equity would fall by the margin the moment a position opens.
        equity = total
        if position is not None:
            equity += position.margin + position.unrealized_pnl

        return Account(
            subaccount_id=subaccount_id,
            equity=equity,
            available=deposit_from_chain(deposits.get("availableBalance"), self._quote_decimals),
            position=position,
            orders=tuple(self._parse_conditional(order, mark) for order in conditional.get("orders", []) if not order.get("isLimit")),
            height=height,
            mark_price=mark,
        )

    @staticmethod
    def _parse_position(state: Optional[dict], mark: Decimal, funding_info: dict) -> Optional[Position]:
        if not state or from_chain(state.get("quantity")) <= 0:
            return None
        long = bool(state.get("isLong"))
        quantity = from_chain(state["quantity"])
        entry = from_chain(state["entryPrice"])
        price_pnl = (mark - entry) * quantity if long else (entry - mark) * quantity
        funding_due = (from_chain(funding_info.get("cumulativeFunding")) - from_chain(state.get("cumulativeFundingEntry"))) * quantity
        return Position(
            side=Side.LONG if long else Side.SHORT,
            quantity=quantity,
            entry_price=entry,
            margin=from_chain(state["margin"]),
            unrealized_pnl=price_pnl - funding_due if long else price_pnl + funding_due,
        )

    @staticmethod
    def _parse_conditional(order: dict, mark: Decimal) -> RestingOrder:
        buying = bool(order.get("isBuy"))
        trigger = from_chain(order["triggerPrice"])
        return RestingOrder(
            order_hash=order.get("orderHash", ""),
            cid=order.get("cid", ""),
            kind=classify_conditional(buying, trigger, mark),
            side=Side.LONG if buying else Side.SHORT,
            quantity=from_chain(order["quantity"]),
            trigger_price=trigger,
            worst_price=from_chain(order["price"]),
            reduce_only=from_chain(order.get("margin")) == 0,
        )

    async def check_grant(self, granter: str, subaccount_id: str) -> GrantStatus:
        info = await self.market()
        client = self._ensure_client()
        return await self._rpc(
            grants_module.verify_grant_on_chain(
                client.stubAuthz,
                granter=granter,
                grantee=self.grantee_address,
                subaccount_id=subaccount_id,
                market_id=info.market_id,
                now_ms=self._clock_ms(),
            )
        )

    async def sign_fee_payer(self, digest: bytes) -> bytes:
        """The grantee pays an owner's fee (gas.py): its signature of the transaction's typed data.
        The chain recovers the payer with a recovery id of 0 or 1, not Ethereum's 27 or 28."""
        from eth_account import Account

        signed = Account.unsafe_sign_hash(digest, private_key=bytes.fromhex(self._key.to_hex()))
        return signed.r.to_bytes(32, "big") + signed.s.to_bytes(32, "big") + bytes([signed.v - 27 if signed.v >= 27 else signed.v])

    async def grantee_balance_inj(self) -> Decimal:
        """The signer's gas balance. A tx it cannot pay for fails CheckTx and consumes no sequence."""
        response = await self._rpc(
            self._ensure_client().fetch_bank_balance(address=self.grantee_address, denom=self._network.fee_denom)
        )
        return from_chain((response.get("balance") or {}).get("amount"))

    # Building orders --------------------------------------------------------------------------

    def _build_order_message(self, info: MarketInfo, granter: str, subaccount_id: str, request: OrderRequest) -> Any:
        if len(request.cid) > MAX_CID_LENGTH:
            raise ValueError("cid is longer than the chain allows")

        quantity = quantize(request.quantity, info.quantity_tick, ROUND_FLOOR)
        if quantity <= 0:
            raise ValueError("quantity rounds to zero")
        buying = is_buy(request.side)
        worst_price = round_worst_price(request.worst_price, info.price_tick, buying)

        if request.kind is OrderKind.MARKET:
            if request.trigger_price is not None:
                raise ValueError("a market order has no trigger price")
            if request.reduce_only != (request.margin == 0):
                # The chain has no reduce-only flag: margin 0 is what makes an order reduce-only.
                raise ValueError("market order: reduce_only must match margin == 0")
            order_type = "BUY" if buying else "SELL"
            trigger_price = None
            margin = self._round_margin(request.margin)
        else:
            # A conditional order carrying margin would open a new position if the entry had
            # never filled. A stop or take here is always reduce-only.
            if not request.reduce_only or request.margin != 0:
                raise ValueError("stop and take orders must be reduce-only with margin 0")
            if request.trigger_price is None or request.trigger_price <= 0:
                raise ValueError("stop and take orders need a positive trigger price")
            order_type = conditional_order_type(request.kind, request.side)
            trigger_price = round_trigger(request.trigger_price, info.price_tick, request.kind, request.side)
            margin = Decimal(0)

        return self._composer.msg_create_derivative_market_order(
            market_id=info.market_id,
            sender=granter,
            subaccount_id=subaccount_id,
            fee_recipient=granter,
            price=worst_price,
            quantity=quantity,
            margin=margin,
            order_type=order_type,
            cid=request.cid or None,
            trigger_price=trigger_price,
        )

    def _round_margin(self, margin: Decimal) -> Decimal:
        """Up to the quote token's precision, so margin is never below what the order needs."""
        return margin.quantize(Decimal(1).scaleb(-self._quote_decimals), rounding=ROUND_CEILING)

    @staticmethod
    def _build_cancel_message(info: MarketInfo, granter: str, subaccount_id: str, order: RestingOrder) -> Any:
        if order.kind is OrderKind.MARKET:
            raise ValueError("only conditional orders can be cancelled here")
        if not order.order_hash and not order.cid:
            raise ValueError("cancel needs an order hash or a cid")
        return exchange_tx_pb2.MsgCancelDerivativeOrder(
            sender=granter,
            market_id=info.market_id,
            subaccount_id=subaccount_id,
            order_hash=order.order_hash or None,
            cid=None if order.order_hash else order.cid,
            order_mask=CANCEL_CONDITIONAL_MARKET_MASK,
        )

    # Signing ----------------------------------------------------------------------------------

    async def _read_account(self, address: str) -> tuple[int, int]:
        """Account number and sequence from the chain, with no local counter."""
        try:
            response = await self._limited(self._ensure_client().auth_api.fetch_account(address=address), self._chain_limiter)
        except grpc.aio.AioRpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                raise GranteeAccountNotFound(f"no account on chain for {address}") from exc
            raise ChainUnavailable("account request failed") from exc
        except _TRANSPORT_ERRORS as exc:
            raise ChainUnavailable("account request failed") from exc
        account = response["account"]
        base = account.get("baseAccount") or account
        return int(base.get("accountNumber") or 0), int(base.get("sequence") or 0)

    async def _gas_fee(self, gas_limit: int) -> Any:
        client = self._ensure_client()
        gas_price = max(await self._rpc(client.current_chain_gas_price()), GAS_PRICE)
        return self._composer.coin(amount=gas_limit * gas_price * 11 // 10, denom=self._network.fee_denom)

    def _assert_no_in_flight(self, sequence: int, height: int) -> None:
        """Refuse a new signature while the previous tx from this key could still land."""
        last = self._last_signed
        if last is not None and sequence <= last.sequence and height <= last.timeout_height + EXPIRY_MARGIN_BLOCKS:
            raise InFlightTx(f"tx {last.tx_hash} is not final yet")

    async def _sign_with_grantee(self, inner_messages: Sequence[Any], memo: str = "") -> SignedTx:
        """Wrap in one MsgExec and sign once, with a fresh sequence and timeout height."""
        gas_limit = gas_limit_for(inner_messages)
        exec_message = self._composer.msg_exec(grantee=self.grantee_address, msgs=list(inner_messages))
        async with self._sign_lock:
            account_number, sequence = await self._read_account(self.grantee_address)
            height = await self._latest_height()
            self._assert_no_in_flight(sequence, height)
            timeout_height = height + self._tx_timeout_blocks
            tx_bytes, tx_hash = sign_transaction(
                self._key,
                [exec_message],
                account_number=account_number,
                sequence=sequence,
                chain_id=self._network.chain_id,
                gas_limit=gas_limit,
                fee_coin=await self._gas_fee(gas_limit),
                timeout_height=timeout_height,
                memo=memo,
            )
            signed = SignedTx(
                tx_hash=tx_hash,
                tx_bytes=tx_bytes,
                signer=self.grantee_address,
                sequence=sequence,
                timeout_height=timeout_height,
                memo=memo,
            )
            self._last_signed = signed
            return signed

    async def build_and_sign(
        self,
        granter: str,
        subaccount_id: str,
        orders: Sequence[OrderRequest],
        cancels: Sequence[RestingOrder] = (),
        memo: str = "",
    ) -> SignedTx:
        with urgent_requests():
            return await self._build_and_sign(granter, subaccount_id, orders, cancels, memo)

    async def _build_and_sign(
        self,
        granter: str,
        subaccount_id: str,
        orders: Sequence[OrderRequest],
        cancels: Sequence[RestingOrder],
        memo: str = "",
    ) -> SignedTx:
        self._signed_ms[subaccount_id.lower()] = self._clock_ms()
        self._kept_reads.pop(subaccount_id.lower(), None)
        self._assert_signing_allowed()
        info = await self.market()
        try:
            if not orders and not cancels:
                raise ValueError("nothing to sign")
            self._assert_subaccount_of(granter, subaccount_id)
            # Cancels go first so a replacement stop fits the one-per-direction rule in the same tx.
            inner = [self._build_cancel_message(info, granter, subaccount_id, order) for order in cancels]
            inner += [self._build_order_message(info, granter, subaccount_id, order) for order in orders]
        except ValueError as exc:
            raise OrderRefused(str(exc)) from exc
        return await self._sign_with_grantee(inner, memo)

    async def broadcast(self, tx: SignedTx) -> None:
        """Send the exact bytes in sync mode. A CheckTx rejection is logged, never acted on.

        A re-broadcast of a tx that was already included is rejected by CheckTx with a sequence
        mismatch, so a CheckTx code cannot tell us the tx failed. `lookup` decides that.
        """
        self._assert_signing_allowed()
        with urgent_requests():
            response = await self._rpc(self._ensure_client().broadcast_tx_sync_mode(tx.tx_bytes))
        code = int((response.get("txResponse") or {}).get("code") or 0)
        if code not in (0, CODE_TX_IN_MEMPOOL_CACHE):
            logger.warning("CheckTx rejected tx %s with code %s", tx.tx_hash, code)

    async def lookup(self, tx: SignedTx) -> TxResult:
        """By hash through chain gRPC. The height is read first so a late tx is not missed."""
        with urgent_requests():
            return await self._lookup(tx)

    async def _lookup(self, tx: SignedTx) -> TxResult:
        client = self._ensure_client()
        height = await self._latest_height()
        try:
            response = await self._limited(client.tx_api.fetch_tx(hash=tx.tx_hash), self._chain_limiter)
        except grpc.aio.AioRpcError as exc:
            if exc.code() != grpc.StatusCode.NOT_FOUND:
                raise ChainUnavailable("tx lookup failed") from exc
            if height > tx.timeout_height + EXPIRY_MARGIN_BLOCKS:
                return TxResult(status=TxStatus.EXPIRED)
            return TxResult(status=TxStatus.PENDING)
        except _TRANSPORT_ERRORS as exc:
            raise ChainUnavailable("tx lookup failed") from exc
        except (json_format.Error, TypeError, ValueError) as exc:
            raise ChainUnavailable("tx response could not be parsed") from exc

        result = response.get("txResponse") or {}
        if not result.get("height"):
            raise ChainUnavailable("tx response has no inclusion height")
        code = int(result.get("code") or 0)
        return TxResult(
            status=TxStatus.OK if code == 0 else TxStatus.FAILED,
            code=code,
            raw_log=result.get("rawLog", ""),
            height=int(result["height"]),
        )

    # Used only by scripts/testnet_cases.py and scripts/testnet_setup.py -----------------------

    def limit_order_message(
        self,
        info: MarketInfo,
        granter: str,
        subaccount_id: str,
        side: Side,
        price: Decimal,
        quantity: Decimal,
        margin: Decimal,
        cid: str,
        expiration_block: Optional[int] = None,
    ) -> Any:
        """A vanilla limit order. Not part of `ChainBackend`, which has market entries only."""
        return self._composer.msg_create_derivative_limit_order(
            market_id=info.market_id,
            sender=granter,
            subaccount_id=subaccount_id,
            fee_recipient=granter,
            price=quantize(price, info.price_tick, ROUND_FLOOR if is_buy(side) else ROUND_CEILING),
            quantity=quantize(quantity, info.quantity_tick, ROUND_FLOOR),
            margin=self._round_margin(margin),
            order_type="BUY" if is_buy(side) else "SELL",
            cid=cid or None,
            expiration_block=expiration_block,
        )

    def order_request_message(self, info: MarketInfo, granter: str, subaccount_id: str, request: OrderRequest) -> Any:
        return self._build_order_message(info, granter, subaccount_id, request)

    async def sign_exec_messages(self, inner_messages: Sequence[Any]) -> SignedTx:
        """Sign arbitrary order messages under the grant, for the testnet cases."""
        self._assert_signing_allowed()
        return await self._sign_with_grantee(inner_messages)

    async def sign_wallet_tx(self, private_key: PrivateKey, messages: Sequence[Any], gas_limit: int) -> SignedTx:
        """Sign directly with a wallet key (grant issue, deposits, house liquidity)."""
        self._assert_signing_allowed()
        address = private_key.to_public_key().to_address().to_acc_bech32()
        account_number, sequence = await self._read_account(address)
        timeout_height = await self._latest_height() + self._tx_timeout_blocks
        tx_bytes, tx_hash = sign_transaction(
            private_key,
            list(messages),
            account_number=account_number,
            sequence=sequence,
            chain_id=self._network.chain_id,
            gas_limit=gas_limit,
            fee_coin=await self._gas_fee(gas_limit),
            timeout_height=timeout_height,
        )
        return SignedTx(
            tx_hash=tx_hash,
            tx_bytes=tx_bytes,
            signer=address,
            sequence=sequence,
            timeout_height=timeout_height,
        )

    async def simulate(self, tx: SignedTx) -> dict:
        """Dry-run signed bytes. Raises grpc.aio.AioRpcError with the chain's reason."""
        return await self._limited(self._ensure_client().simulate(tx.tx_bytes), self._chain_limiter)
