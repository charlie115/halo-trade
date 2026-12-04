"""The only interface between trading logic and the chain.

`chain/injective.py` implements it for real, `chain/mock.py` for tests. The mock must
enforce the Injective behaviour documented here (read from public chain code
release/v1.20.x, 2026-09-02; mainnet code is private, so testnet cases confirm it):

- Market orders execute at end of block. They do not count as locked margin when placed.
- A reduce-only conditional order needs an open position or a resting vanilla order on the
  subaccount, otherwise the message fails with code 81 (ErrNoMarginLocked). So a market entry
  plus reduce-only stop in ONE tx fails as a whole. Separate txs are required.
- One conditional market order per (subaccount, market, direction).
- STOP_SELL/TAKE_BUY trigger price must be below mark; STOP_BUY/TAKE_SELL above mark.
- Conditional orders trigger on mark price at end of block and become market orders, which can
  fail on a thin book (position remains).
- A reduce-only conditional order is removed by the chain when the position is gone.
- A tx is atomic across its messages. A tx included with a failing message consumes the sequence.
- Duplicate cid is rejected only while the earlier order is live; market order cid lives one block.
- A tx not included by timeout_height will never be included.
- A market order must cross the book at its worst price, otherwise code 25. Empty side included.
- One market order per (subaccount, market, block), otherwise code 38.
- Quantity and prices must sit on the market ticks, and quantity * worst price must meet the
  market's minimum notional, for stops and closes too (code 100).
- A reduce-only order's price cannot pass the position's bankruptcy price (code 30).
- A triggered conditional order fills what the book holds; the rest of the position stays.
- A tx failing CheckTx (fee or gas) never enters the mempool and consumes no sequence.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Iterator, Optional, Protocol, Sequence


# The chain's own error code for a cid that is still live on an order, on either backend.
CODE_DUPLICATE_CID = 97


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def opposite(self) -> "Side":
        return Side.SHORT if self is Side.LONG else Side.LONG


class OrderKind(str, Enum):
    MARKET = "market"
    STOP = "stop"  # reduce-only, margin 0, conditional market
    TAKE = "take"  # reduce-only, margin 0, conditional market


class TxStatus(str, Enum):
    PENDING = "pending"  # not found yet, timeout_height not passed
    OK = "ok"  # included, code 0
    FAILED = "failed"  # included, code != 0, sequence consumed
    EXPIRED = "expired"  # latest height > timeout_height and not found: never executes


@dataclass(frozen=True)
class MarketInfo:
    market_id: str
    ticker: str
    quote_denom: str
    price_tick: Decimal
    quantity_tick: Decimal
    min_notional: Decimal
    taker_fee: Decimal
    maker_fee: Decimal
    initial_margin_ratio: Decimal
    quote_decimals: int = 6  # the indexer gives prices, fees and profit in the quote token's smallest unit


@dataclass(frozen=True)
class MarketSnapshot:
    mark_price: Decimal
    oracle_price: Decimal
    best_bid: Decimal
    best_ask: Decimal
    bid_depth_usd: Decimal  # within COLLAR of mark
    ask_depth_usd: Decimal
    funding_rate: Decimal  # per funding interval
    height: int
    as_of_ms: int


@dataclass(frozen=True)
class Candle:
    open_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class ChartCandle(Candle):
    """A candle for the page's chart. The agent reads plain `Candle`s, which carry no volume."""

    volume: Optional[Decimal] = None


def fill_quiet_bars(candles: Sequence[Candle], period_ms: int, now_ms: int, limit: int) -> list[ChartCandle]:
    """A chart built from trades has no bar for a stretch with no trade. For the page, each missing
    bar up to the one now open becomes a flat bar at the last close with no volume, so the time axis
    stays even and a quiet stretch reads as quiet rather than as a jump. Only drawn, never decided on.
    The bars keep the source's own alignment: nothing here assumes where a day or 4 hours start."""
    rows = sorted(candles, key=lambda candle: candle.open_ms)
    out: list[ChartCandle] = []

    def flat(open_ms: int, close: Decimal) -> ChartCandle:
        return ChartCandle(open_ms, close, close, close, close, Decimal(0))

    # Bars older than the newest `limit` are cut anyway, so a long quiet stretch is not filled from its start.
    horizon = now_ms - (limit + 1) * period_ms
    for row, after in zip(rows, [*rows[1:], None]):
        out.append(ChartCandle(row.open_ms, row.open, row.high, row.low, row.close, getattr(row, "volume", None)))
        until = after.open_ms if after is not None else now_ms + 1  # the last one runs to the bar now open
        open_ms = row.open_ms + period_ms
        if open_ms < horizon:
            open_ms += -(-(horizon - open_ms) // period_ms) * period_ms
        while open_ms < until:
            out.append(flat(open_ms, row.close))
            open_ms += period_ms
    return out[-limit:]


@dataclass(frozen=True)
class Position:
    side: Side
    quantity: Decimal
    entry_price: Decimal
    margin: Decimal
    unrealized_pnl: Decimal


@dataclass(frozen=True)
class RestingOrder:
    order_hash: str
    cid: str
    kind: OrderKind
    side: Side  # direction of the order itself (a stop for a long is SHORT)
    quantity: Decimal
    trigger_price: Optional[Decimal]
    worst_price: Decimal
    reduce_only: bool


@dataclass(frozen=True)
class Fill:
    """One execution as the chain's indexer reports it, amounts in the quote currency. `cid` is the
    client order id of the order that was filled, and `pnl` the chain's own figure for the fill."""

    subaccount_id: str
    cid: str
    pnl: Decimal
    fee: Decimal
    at_ms: int


@dataclass(frozen=True)
class Account:
    subaccount_id: str
    equity: Decimal  # deposits + unrealized pnl
    available: Decimal
    position: Optional[Position]
    orders: tuple[RestingOrder, ...] = ()
    height: int = 0  # oldest block height any part of this read was served at
    mark_price: Decimal = Decimal(0)  # the mark this read valued the position at


@dataclass(frozen=True)
class OrderRequest:
    kind: OrderKind
    side: Side
    quantity: Decimal
    worst_price: Decimal
    cid: str
    reduce_only: bool
    margin: Decimal = Decimal(0)
    trigger_price: Optional[Decimal] = None


@dataclass(frozen=True)
class SignedTx:
    tx_hash: str
    tx_bytes: bytes
    signer: str
    sequence: int
    timeout_height: int
    memo: str = ""  # signed with the tx: a decision receipt's hash (receipts.py), or empty


@dataclass(frozen=True)
class TxResult:
    status: TxStatus
    code: int = 0
    raw_log: str = ""
    height: Optional[int] = None


@dataclass(frozen=True)
class GrantStatus:
    ok: bool
    missing: tuple[str, ...] = field(default_factory=tuple)
    expires_ms: Optional[int] = None


class ChainBackend(Protocol):
    """All calls may raise `ChainUnavailable` on transport failure."""

    async def market(self) -> MarketInfo: ...
    async def snapshot(self) -> MarketSnapshot: ...
    async def candles_1h(self, limit: int) -> list[Candle]: ...
    async def candles_15m(self, limit: int) -> list[Candle]: ...
    async def live_candles_1h(self, limit: int) -> list[Candle]:
        """Hourly candles including the bar still open, oldest first. For the page's chart only."""
        ...
    async def live_candles(self, period_ms: int, limit: int) -> list[Candle]:
        """Candles of one length including the bar still open, oldest first, with volume where the
        source has it. For the page's chart only: nothing the agent decides on reads these."""
        ...
    async def native_candles(self, period_ms: int, limit: int) -> list[Candle]:
        """The market's own candles on Injective, for the page's chart only: from mainnet on a testnet
        server (the testnet market barely trades), with a stretch that had no trade drawn flat by
        `fill_quiet_bars`. `native_candle_network` names where they came from."""
        ...
    async def account(self, granter: str, subaccount_id: str) -> Account: ...
    async def check_grant(self, granter: str, subaccount_id: str) -> GrantStatus: ...
    async def grantee_balance_inj(self) -> Decimal: ...
    async def sign_fee_payer(self, digest: bytes) -> bytes:
        """The grantee's signature of an EIP-712 digest, as the chain checks a fee payer's: 65 bytes
        [R||S||V] with V 0 or 1. Used only for an owner's own transactions (gas.py)."""
        ...

    async def build_and_sign(
        self,
        granter: str,
        subaccount_id: str,
        orders: Sequence[OrderRequest],
        cancels: Sequence[RestingOrder] = (),
        memo: str = "",
    ) -> SignedTx:
        """Sign exactly once with an explicit timeout_height read fresh for this tx.

        Does not broadcast. Orders and cancels in one call go in one atomic tx as individual
        messages wrapped in authz MsgExec. Never uses MsgBatchUpdateOrders.
        """
        ...

    async def broadcast(self, tx: SignedTx) -> None:
        """Send the exact bytes. Idempotent for the same bytes. Raises ChainUnavailable if unsure."""
        ...

    async def lookup(self, tx: SignedTx) -> TxResult:
        """Resolve by hash against chain gRPC, never the indexer."""
        ...


class ChainUnavailable(Exception):
    """Transport-level failure: the state of the chain is unknown to us."""


class ChainThrottled(ChainUnavailable):
    """A node refused the request for rate. The value is unknown, which is never the same as empty or zero."""

    def __init__(self, retry_after_s: Optional[float] = None) -> None:
        super().__init__("chain request throttled")
        self.retry_after_s = retry_after_s


_urgent_requests: contextvars.ContextVar[bool] = contextvars.ContextVar("urgent_chain_requests", default=False)


@contextmanager
def urgent_requests() -> Iterator[None]:
    """Chain requests made inside this block go ahead of ordinary reads: the close and stop paths."""
    token = _urgent_requests.set(True)
    try:
        yield
    finally:
        _urgent_requests.reset(token)


def requests_are_urgent() -> bool:
    return _urgent_requests.get()


_shared_positions: contextvars.ContextVar[bool] = contextvars.ContextVar("shared_positions", default=False)


@contextmanager
def shared_positions() -> Iterator[None]:
    """Account reads inside this block may take the position from one read of the whole market, at
    most `SNAPSHOT_TTL_MS` old, instead of a read of their own. Only for a wallet with nothing open:
    the money path (stops, closes, anything urgent) always reads its own."""
    token = _shared_positions.set(True)
    try:
        yield
    finally:
        _shared_positions.reset(token)


def positions_may_be_shared() -> bool:
    return _shared_positions.get() and not _urgent_requests.get()


class OrderRefused(ChainUnavailable, ValueError):
    """The backend refused to build this order. Nothing was signed, and retrying cannot help."""
