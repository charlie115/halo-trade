"""The cup's numbers, computed from the stored record and nothing else (pure functions).

- A **trade** is one order: the fills of one order share its hash and count once, however many
  pieces it filled in. A fill with no order hash (a synthetic trade) is a trade of its own.
- **Volume** is the dollar value of every fill (maker and taker alike).
- **CP**: `cp_per_trade` for each trade, in the order the trades happened across all wallets, until
  `cp_pool` is used up. Only trades inside a scored window earn it.
- **Result**: the price-difference results Injective reports on the wallet's perpetual fills, less
  fees, plus funding received (minus funding paid), over the window; **return** is that result over
  what the account held at the window's first reading.

Only perpetual fills count unless `Rules.kinds` adds spot (decision of 2026-12-03: futures only, for
now). By the decision of 2026-12-03 nothing is left out for being a self-trade, a two-way position or a
small order. The knobs below exist so a later decision is a flag, not a code change; their defaults
leave everything in.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Optional, Sequence

from .sources import ZERO_HASH
from .store import Wallet

DAY_MS = 86_400_000


@dataclass(frozen=True)
class Rules:
    cp_per_trade: int = 10
    cp_pool: int = 100_000
    min_trade_usd: Decimal = Decimal(0)  # a trade below this earns no CP; 0 = every filled order
    daily_cap: Optional[int] = None  # trades per wallet per UTC day that earn CP; None = no cap
    since_registration: bool = False  # True: a wallet's trades count only after it registered
    kinds: tuple[str, ...] = ("derivative",)  # perpetuals only (2026-12-03); add "spot" to count spot fills too


@dataclass(frozen=True)
class Trade:
    key: tuple[str, str]
    address: str
    first_ms: int
    notional_usd: Optional[Decimal]  # None when a fill of it was quoted in something other than dollars


def counted(fills: Iterable[dict[str, Any]], rules: Rules) -> list[dict[str, Any]]:
    """The fills of the kinds the rules count."""
    return [fill for fill in fills if fill["kind"] in rules.kinds]


def trades(fills: Iterable[dict[str, Any]]) -> list[Trade]:
    """Groups fills into orders. Rows need kind, trade_id, subaccount_id, address, order_hash,
    notional_usd and executed_at (ms)."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for fill in fills:
        order = fill["order_hash"]
        key = (fill["kind"], order) if order and order != ZERO_HASH else (fill["kind"], f"{fill['trade_id']}/{fill['subaccount_id']}")
        groups[key].append(fill)
    out = []
    for key, items in groups.items():
        values = [item["notional_usd"] for item in items]
        out.append(Trade(
            key=key,
            address=items[0]["address"],
            first_ms=min(item["executed_at"] for item in items),
            notional_usd=None if any(v is None for v in values) else sum((Decimal(v) for v in values), Decimal(0)),
        ))
    return sorted(out, key=lambda t: (t.first_ms, t.key))


def in_spans(when: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(start <= when < end for start, end in spans)


def award_cp(all_trades: Sequence[Trade], spans: Sequence[tuple[int, int]], registered: dict[str, int], rules: Rules) -> dict[tuple[str, str], int]:
    """CP per trade key, handed out in time order across every wallet until the pool is used."""
    left = rules.cp_pool
    per_day: dict[tuple[str, int], int] = defaultdict(int)
    awarded: dict[tuple[str, str], int] = {}
    for trade in sorted(all_trades, key=lambda t: (t.first_ms, t.key)):
        if left < rules.cp_per_trade:
            break
        if not in_spans(trade.first_ms, spans) or trade.address not in registered:
            continue
        if rules.since_registration and trade.first_ms < registered[trade.address]:
            continue
        if rules.min_trade_usd > 0 and (trade.notional_usd is None or trade.notional_usd < rules.min_trade_usd):
            continue
        day = (trade.address, trade.first_ms // DAY_MS)
        if rules.daily_cap is not None and per_day[day] >= rules.daily_cap:
            continue
        per_day[day] += 1
        awarded[trade.key] = rules.cp_per_trade
        left -= rules.cp_per_trade
    return awarded


@dataclass
class Row:
    address: str
    evm: str
    label: Optional[str]
    account: Optional[str]
    trades: int = 0
    fills: int = 0
    cp: int = 0
    volume_usd: Decimal = Decimal(0)
    maker_usd: Decimal = Decimal(0)
    taker_usd: Decimal = Decimal(0)
    self_trade_usd: Decimal = Decimal(0)  # for information: fills with this wallet also on the other side
    unpriced_fills: int = 0  # quoted in something other than dollars: counted as trades, not in volume
    liquidations: int = 0
    realized_usd: Decimal = Decimal(0)
    fees_usd: Decimal = Decimal(0)
    funding_usd: Decimal = Decimal(0)
    result_usd: Decimal = Decimal(0)
    start_value_usd: Optional[Decimal] = None
    end_value_usd: Optional[Decimal] = None
    return_pct: Optional[Decimal] = None
    first_ms: Optional[int] = None
    last_ms: Optional[int] = None
    rank_volume: Optional[int] = None
    rank_return: Optional[int] = None
    cp_trades: list = field(default_factory=list, repr=False)


def score(
    wallets: Sequence[Wallet],
    spans: Sequence[tuple[int, int]],
    fills: Sequence[dict[str, Any]],
    funding: Sequence[dict[str, Any]],
    values: Sequence[dict[str, Any]],
    cp: dict[tuple[str, str], int],
    rules: Rules,
) -> list[Row]:
    """One row per wallet for the spans given (a window, or several taken together). `fills`,
    `funding` and `values` may cover more time than the spans; only what falls inside counts.
    `cp` comes from `award_cp` over the whole cup, so a window shows the CP its trades earned."""
    registered = {w.address: w.registered_ms for w in wallets}
    rows = {w.address: Row(w.address, w.evm, w.label, w.account) for w in wallets}

    def counts(address: str, when: int) -> bool:
        if address not in rows or not in_spans(when, spans):
            return False
        return not (rules.since_registration and when < registered[address])

    kept = [f for f in counted(fills, rules) if counts(f["address"], f["executed_at"])]
    for fill in kept:
        row = rows[fill["address"]]
        row.fills += 1
        row.first_ms = fill["executed_at"] if row.first_ms is None else min(row.first_ms, fill["executed_at"])
        row.last_ms = fill["executed_at"] if row.last_ms is None else max(row.last_ms, fill["executed_at"])
        if fill.get("is_liquidation"):
            row.liquidations += 1
        usd = fill["notional_usd"]
        if usd is None:
            row.unpriced_fills += 1
        else:
            usd = Decimal(usd)
            row.volume_usd += usd
            if fill["execution_side"] == "maker":
                row.maker_usd += usd
            else:
                row.taker_usd += usd
            if fill.get("self_trade"):
                row.self_trade_usd += usd
            row.fees_usd += Decimal(fill["fee"])
        if fill.get("pnl") is not None:
            row.realized_usd += Decimal(fill["pnl"])
    for trade in trades(kept):
        row = rows[trade.address]
        row.trades += 1
        row.cp += cp.get(trade.key, 0)
    for payment in funding:
        if counts(payment["address"], payment["paid_at"]):
            rows[payment["address"]].funding_usd += Decimal(payment["amount"])

    start = min(s for s, _ in spans)
    end = max(e for _, e in spans)
    by_wallet: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for reading in values:
        by_wallet[reading["address"]].append(reading)
    for address, row in rows.items():
        row.result_usd = row.realized_usd - row.fees_usd + row.funding_usd
        readings = sorted(by_wallet.get(address, []), key=lambda r: r["seen_at"])
        begin = max(start, registered[address]) if rules.since_registration else start
        first = next((r for r in readings if r["seen_at"] >= begin and r["seen_at"] < end), None)
        last = next((r for r in reversed(readings) if r["seen_at"] <= end), None)
        row.start_value_usd = Decimal(first["value_usd"]) if first else None
        row.end_value_usd = Decimal(last["value_usd"]) if last else None
        if row.start_value_usd is not None and row.start_value_usd > 0 and row.fills:
            row.return_pct = (row.result_usd / row.start_value_usd * 100).quantize(Decimal("0.0001"))

    out = list(rows.values())
    _rank(out, "volume_usd", "rank_volume", lambda r: r.volume_usd > 0)
    _rank(out, "return_pct", "rank_return", lambda r: r.return_pct is not None)
    return sorted(out, key=lambda r: (r.rank_volume is None, r.rank_volume or 0, r.address))


def _rank(rows: list[Row], attr: str, into: str, eligible) -> None:
    """Competition ranking (1, 1, 3): ties share a place."""
    ranked = sorted((r for r in rows if eligible(r)), key=lambda r: getattr(r, attr), reverse=True)
    previous, place = None, 0
    for index, row in enumerate(ranked, start=1):
        value = getattr(row, attr)
        if value != previous:
            place, previous = index, value
        setattr(row, into, place)


def spans_of(names: Sequence[str], windows: Sequence[Any]) -> list[tuple[int, int]]:
    """'all' or window names -> their (start, end) spans."""
    chosen = list(windows) if list(names) == ["all"] else [w for w in windows if w.name in names]
    if not chosen:
        raise ValueError("no such window")
    return [(w.start_ms, w.end_ms) for w in chosen]
