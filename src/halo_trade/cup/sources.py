"""Injective's public indexer, read for the cup: a wallet's fills, its funding, what its account
holds, and the fills of one block. Nothing here writes; `store.py` does.

A page with one row that does not parse, or that belongs to another account than the one asked
for, is refused whole (`SourceError`), so a pass never stores half an answer.

Units, as the indexer reports them (measured on mainnet, docs/RUNBOOK.md 9p): a perpetual's price,
fee, pnl, margin and funding are in its quote asset's smallest unit (USDC, 6 decimals) and its
quantity in base units; a spot price is scaled by 10^(quote decimals - base decimals) and its
quantity is in the base asset's smallest unit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import bech32

from ..marketdb.sources import Http, SourceError

INDEXER = "https://sentry.exchange.grpc-web.injective.network/api/exchange"
TRADES = {"derivative": f"{INDEXER}/derivative/v2/trades", "spot": f"{INDEXER}/spot/v2/trades"}
MARKETS = {"derivative": f"{INDEXER}/derivative/v1/markets", "spot": f"{INDEXER}/spot/v1/markets"}
FUNDING_PAYMENTS = f"{INDEXER}/derivative/v1/fundingPayments"
POSITIONS = f"{INDEXER}/derivative/v2/positions"
PORTFOLIO = f"{INDEXER}/portfolio/v2/portfolio/"
TRADE_PAGE = 1000  # the most the trades call answers at once
SMALL_PAGE = 100  # funding payments and positions: more is refused
DOLLAR_COINS = frozenset({"USDC", "USDT"})
ZERO_HASH = "0x" + "0" * 64

_HEX40 = re.compile(r"^0x[0-9a-f]{40}$")
_SUBACCOUNT = re.compile(r"^0x[0-9a-f]{64}$")
_HASH = re.compile(r"^0x[0-9a-f]{64}$")
_TRADE_ID = re.compile(r"^(\d{1,15})_(\d{1,9})$")
_INJ = re.compile(r"^inj1[02-9ac-hj-np-z]{38}$")


# ---------------------------------------------------------------------- addresses
def evm_of(address: str) -> str:
    """'0x…' or 'inj1…' -> the account's 0x form, lowercase."""
    value = address.strip()
    if _HEX40.fullmatch(value.lower()):
        return value.lower()
    if not _INJ.fullmatch(value):
        raise ValueError("not an Injective or EVM address")
    hrp, words = bech32.bech32_decode(value)
    data = bech32.convertbits(words, 5, 8, False) if words is not None else None
    if hrp != "inj" or data is None or len(data) != 20:
        raise ValueError("not an Injective address")
    return "0x" + bytes(data).hex()


def inj_of(address: str) -> str:
    """'0x…' or 'inj1…' -> the account's inj1 form. Both name the same key."""
    data = bytes.fromhex(evm_of(address)[2:])
    return bech32.bech32_encode("inj", bech32.convertbits(data, 8, 5))


def owner_of(subaccount_id: str) -> str:
    """A subaccount belongs to the account whose 20 bytes start it."""
    return subaccount_id[:42]


# ---------------------------------------------------------------------- markets
@dataclass(frozen=True)
class Market:
    market_id: str
    kind: str
    ticker: str
    quote: str
    quote_denom: str
    quote_decimals: int
    base_decimals: int  # spot only; 0 for a perpetual, whose quantity is already in base units

    @property
    def dollar(self) -> bool:
        return self.quote in DOLLAR_COINS


async def markets(http: Http, kind: str) -> dict[str, Market]:
    data = await http.json(MARKETS[kind], {})
    rows = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceError(f"{kind} markets: no list")
    out: dict[str, Market] = {}
    for row in rows:
        try:
            quote = row["quoteTokenMeta"]
            base = row.get("baseTokenMeta") or {}
            market = Market(
                market_id=str(row["marketId"]).lower(),
                kind=kind,
                ticker=str(row["ticker"])[:64],
                quote=str(quote["symbol"])[:16],
                quote_denom=str(row["quoteDenom"]),
                quote_decimals=int(quote["decimals"]),
                base_decimals=int(base.get("decimals", 0)) if kind == "spot" else 0,
            )
        except (KeyError, TypeError, ValueError):
            continue  # a market listed without its token data cannot be priced; its fills are refused later
        if _HASH.fullmatch(market.market_id) and 0 <= market.quote_decimals <= 30 and 0 <= market.base_decimals <= 30:
            out[market.market_id] = market
    if not out:
        raise SourceError(f"{kind} markets: none readable")
    return out


# ---------------------------------------------------------------------- fills
@dataclass(frozen=True)
class Fill:
    kind: str
    trade_id: str
    subaccount_id: str
    market_id: str
    ticker: str
    order_hash: str
    cid: Optional[str]
    direction: str
    execution_side: str
    execution_type: str
    price: Decimal
    quantity: Decimal
    notional: Decimal
    quote: str
    notional_usd: Optional[Decimal]
    fee: Decimal
    pnl: Optional[Decimal]
    is_liquidation: bool
    height: int
    executed_ms: int

    @property
    def owner(self) -> str:
        return owner_of(self.subaccount_id)


def _dec(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise SourceError("bad number") from exc
    if not number.is_finite():
        raise SourceError("bad number")
    return number


def parse_fill(kind: str, row: dict[str, Any], known: dict[str, Market]) -> Fill:
    """One row of the trades call, in human units. Raises SourceError for anything unexpected."""
    try:
        trade_id = str(row["tradeId"])
        subaccount = str(row["subaccountId"]).lower()
        market_id = str(row["marketId"]).lower()
        order_hash = str(row.get("orderHash") or ZERO_HASH).lower()
        side = str(row["executionSide"])
        execution_type = str(row["tradeExecutionType"])[:40]
        executed_ms = int(row["executedAt"])
        cid = row.get("cid") or None
        if kind == "derivative":
            delta = row["positionDelta"]
            direction = str(delta["tradeDirection"])
            raw_price, raw_quantity = delta["executionPrice"], delta["executionQuantity"]
        else:
            direction = str(row["tradeDirection"])
            raw_price, raw_quantity = row["price"]["price"], row["price"]["quantity"]
    except (KeyError, TypeError, ValueError) as exc:
        raise SourceError(f"{kind} fill: missing field") from exc
    match = _TRADE_ID.fullmatch(trade_id)
    if not match or not _SUBACCOUNT.fullmatch(subaccount) or not _HASH.fullmatch(order_hash):
        raise SourceError(f"{kind} fill: bad id")
    if direction not in ("buy", "sell") or side not in ("maker", "taker") or executed_ms <= 0:
        raise SourceError(f"{kind} fill: bad side or time")
    market = known.get(market_id)
    if market is None or market.kind != kind:
        raise SourceError(f"{kind} fill: unknown market")
    quote_unit = Decimal(10) ** market.quote_decimals
    if kind == "derivative":
        price = _dec(raw_price) / quote_unit
        quantity = _dec(raw_quantity)
        pnl = _dec(row["pnl"]) / quote_unit if row.get("pnl") not in (None, "") else None
    else:
        price = _dec(raw_price) * Decimal(10) ** (market.base_decimals - market.quote_decimals)
        quantity = _dec(raw_quantity) / Decimal(10) ** market.base_decimals
        pnl = None
    fee = _dec(row.get("fee") or 0) / quote_unit
    if price <= 0 or quantity <= 0:
        raise SourceError(f"{kind} fill: price or quantity not positive")
    notional = price * quantity
    return Fill(
        kind=kind, trade_id=trade_id, subaccount_id=subaccount, market_id=market_id, ticker=market.ticker,
        order_hash=order_hash, cid=str(cid)[:64] if cid else None, direction=direction, execution_side=side,
        execution_type=execution_type, price=price, quantity=quantity, notional=notional, quote=market.quote,
        notional_usd=notional if market.dollar else None, fee=fee, pnl=pnl,
        is_liquidation=bool(row.get("isLiquidation", False)), height=int(match.group(1)), executed_ms=executed_ms,
    )


async def wallet_fills(http: Http, kind: str, evm: str, start_ms: int, end_ms: int, known: dict[str, Market], skip: int = 0) -> tuple[list[Fill], int]:
    """One page of a wallet's fills between two times, both included, across every subaccount and
    market. Returns the fills and how many rows the page had (a full page means there may be more)."""
    data = await http.json(TRADES[kind], {"accountAddress": inj_of(evm), "startTime": start_ms, "endTime": end_ms, "limit": TRADE_PAGE, "skip": skip})
    rows = _rows(data, "trades")
    fills = [parse_fill(kind, row, known) for row in rows]
    if any(fill.owner != evm for fill in fills):
        raise SourceError(f"{kind} fills: a row for another account")
    if any(not start_ms <= fill.executed_ms <= end_ms for fill in fills):
        raise SourceError(f"{kind} fills: a row outside the asked times")
    return fills, len(rows)


@dataclass(frozen=True)
class Side:
    owner: str
    direction: str
    execution_type: str


async def block_sides(http: Http, kind: str, market_id: str, executed_ms: int) -> list[Side]:
    """Everyone who traded in one market in the block with this time (a block's fills share it)."""
    data = await http.json(TRADES[kind], {"marketId": market_id, "startTime": executed_ms, "endTime": executed_ms, "limit": TRADE_PAGE})
    sides = []
    for row in _rows(data, "trades"):
        try:
            subaccount = str(row["subaccountId"]).lower()
            direction = str(row["positionDelta"]["tradeDirection"] if kind == "derivative" else row["tradeDirection"])
            execution_type = str(row.get("tradeExecutionType", ""))[:40]
        except (KeyError, TypeError) as exc:
            raise SourceError("block fills: missing field") from exc
        if not _SUBACCOUNT.fullmatch(subaccount) or direction not in ("buy", "sell"):
            raise SourceError("block fills: bad row")
        sides.append(Side(owner_of(subaccount), direction, execution_type))
    return sides


# ---------------------------------------------------------------------- funding
@dataclass(frozen=True)
class Payment:
    subaccount_id: str
    market_id: str
    paid_ms: int
    amount: Decimal  # USDC: received (+) or paid (-)


async def subaccount_funding(http: Http, subaccount_id: str, start_ms: int, end_ms: int, skip: int = 0) -> tuple[list[Payment], int, bool]:
    """One page of a subaccount's funding up to `end_ms`, newest first, keeping what is at or after
    `start_ms`. Returns the payments kept, how many rows the page had, and whether it reached back
    past `start_ms` (then there is nothing older to read).

    Measured on mainnet 2026-12-03: asked by account address, this call ignores the filter and
    answers with everyone's payments, so it is asked per subaccount, and a row for any other
    subaccount refuses the page; it honours `endTime` but not `startTime`, so older rows are dropped
    here."""
    data = await http.json(FUNDING_PAYMENTS, {"subaccountId": subaccount_id, "endTime": end_ms, "limit": SMALL_PAGE, "skip": skip})
    rows = _rows(data, "payments")
    out, older = [], False
    for row in rows:
        try:
            payment = Payment(str(row["subaccountId"]).lower(), str(row["marketId"]).lower(), int(row["timestamp"]), _dec(row["amount"]) / Decimal(10) ** 6)
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceError("funding: missing field") from exc
        if payment.subaccount_id != subaccount_id or not _HASH.fullmatch(payment.market_id) or payment.paid_ms > end_ms:
            raise SourceError("funding: a row for another subaccount or a later time")
        if payment.paid_ms < start_ms:
            older = True
            continue
        out.append(payment)
    return out, len(rows), older


# ---------------------------------------------------------------------- account value
async def account_value(http: Http, evm: str, dollar_denoms: dict[str, int]) -> tuple[Decimal, dict[str, Any]]:
    """What the account holds in dollar coins: the wallet, every subaccount's deposit, and each open
    perpetual's margin plus its result at the mark. Other assets are not valued."""
    address = inj_of(evm)
    data = await http.json(PORTFOLIO + address, {})
    portfolio = data.get("portfolio") if isinstance(data, dict) else None
    if not isinstance(portfolio, dict) or portfolio.get("accountAddress") != address:
        raise SourceError("portfolio: not this account")
    bank = Decimal(0)
    for row in portfolio.get("bankBalances") or []:
        decimals = dollar_denoms.get(str(row.get("denom")))
        if decimals is not None:
            bank += _dec(row.get("amount") or 0) / Decimal(10) ** decimals
    deposits = Decimal(0)
    subaccounts = set()
    for row in portfolio.get("subaccounts") or []:
        subaccount = str(row.get("subaccountId", "")).lower()
        if _SUBACCOUNT.fullmatch(subaccount) and owner_of(subaccount) == evm:
            subaccounts.add(subaccount)
        decimals = dollar_denoms.get(str(row.get("denom")))
        if decimals is not None:
            deposits += _dec((row.get("deposit") or {}).get("totalBalance") or 0) / Decimal(10) ** decimals
    positions, skip = [], 0
    while True:
        page = await http.json(POSITIONS, {"accountAddress": address, "limit": SMALL_PAGE, "skip": skip})
        rows = _rows(page, "positions")
        positions.extend(rows)
        if len(rows) < SMALL_PAGE or skip >= 10 * SMALL_PAGE:
            break
        skip += len(rows)
    held = Decimal(0)
    open_positions = []
    for row in positions:
        try:
            quantity = _dec(row["quantity"])
            entry, mark, margin = _dec(row["entryPrice"]) / Decimal(10) ** 6, _dec(row["markPrice"]) / Decimal(10) ** 6, _dec(row["margin"]) / Decimal(10) ** 6
            sign = 1 if row["direction"] == "long" else -1
        except (KeyError, TypeError) as exc:
            raise SourceError("positions: missing field") from exc
        if owner_of(str(row.get("subaccountId", "")).lower()) != evm:
            raise SourceError("positions: a row for another account")
        subaccounts.add(str(row["subaccountId"]).lower())
        unrealized = quantity * (mark - entry) * sign
        held += margin + unrealized
        open_positions.append({"ticker": str(row.get("ticker", ""))[:32], "direction": row["direction"], "quantity": str(quantity),
                               "margin": str(margin), "unrealized": str(unrealized)})
    value = bank + deposits + held
    return value, {"bank": str(bank), "deposits": str(deposits), "positions": open_positions, "subaccounts": sorted(subaccounts)}


def dollar_denoms(known: dict[str, Market]) -> dict[str, int]:
    """The denoms of the dollar coins the markets are quoted in, with their decimals."""
    return {market.quote_denom: market.quote_decimals for market in known.values() if market.dollar}


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise SourceError(f"{key}: not an object")
    rows = data.get(key)
    if rows is None:  # the indexer leaves the key out of an empty answer
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SourceError(f"{key}: not a list")
    return rows
