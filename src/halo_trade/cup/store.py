"""Reads and writes of the cup's tables (schema `cup`, migration 0005). Every insert ignores a row
already there, so reading the same stretch twice leaves one copy of each fill. Nothing is deleted:
a wallet is taken out of the cup by marking it inactive."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional, Sequence

import psycopg

from .sources import Fill, Payment


def ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


@dataclass(frozen=True)
class Wallet:
    address: str
    evm: str
    label: Optional[str]
    account: Optional[str]
    registered_ms: int
    source: str
    active: bool = True


@dataclass(frozen=True)
class Window:
    name: str
    start_ms: int
    end_ms: int


# ---------------------------------------------------------------------- wallets and windows
def add_wallet(conn: psycopg.Connection, wallet: Wallet) -> bool:
    """Adds a wallet, or updates its label, account and active flag. The time it registered and where
    it came from stay as first recorded. Returns True when the wallet is new."""
    row = conn.execute(
        "INSERT INTO cup.wallets (address, evm, label, account, registered_at, source, active) VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (address) DO UPDATE SET label = coalesce(EXCLUDED.label, cup.wallets.label), "
        "account = coalesce(EXCLUDED.account, cup.wallets.account), active = EXCLUDED.active RETURNING (xmax = 0)",
        (wallet.address, wallet.evm, wallet.label, wallet.account, ts(wallet.registered_ms), wallet.source, wallet.active),
    ).fetchone()
    return bool(row and row[0])


def set_active(conn: psycopg.Connection, address: str, active: bool) -> bool:
    return conn.execute("UPDATE cup.wallets SET active = %s WHERE address = %s", (active, address)).rowcount == 1


def wallets(conn: psycopg.Connection, *, active_only: bool = True) -> list[Wallet]:
    rows = conn.execute(
        "SELECT address, evm, label, account, registered_at, source, active FROM cup.wallets"
        + (" WHERE active" if active_only else "") + " ORDER BY registered_at, address"
    ).fetchall()
    return [Wallet(r[0], r[1], r[2], r[3], ms(r[4]), r[5], r[6]) for r in rows]


def set_window(conn: psycopg.Connection, window: Window) -> None:
    conn.execute(
        "INSERT INTO cup.windows (name, starts_at, ends_at) VALUES (%s, %s, %s) "
        "ON CONFLICT (name) DO UPDATE SET starts_at = EXCLUDED.starts_at, ends_at = EXCLUDED.ends_at",
        (window.name, ts(window.start_ms), ts(window.end_ms)),
    )


def windows(conn: psycopg.Connection) -> list[Window]:
    return [Window(r[0], ms(r[1]), ms(r[2])) for r in conn.execute("SELECT name, starts_at, ends_at FROM cup.windows ORDER BY starts_at").fetchall()]


# ---------------------------------------------------------------------- cursors
def cursor(conn: psycopg.Connection, address: str, stream: str) -> Optional[int]:
    row = conn.execute("SELECT done_until FROM cup.cursors WHERE address = %s AND stream = %s", (address, stream)).fetchone()
    return ms(row[0]) if row else None


def rewind_cursors(conn: psycopg.Connection, start_ms: int) -> int:
    """Every stream read past `start_ms` reads again from there on its next pass: a window that now
    starts earlier than what was read gets its stretch, and the rows already stored are ignored."""
    return conn.execute("UPDATE cup.cursors SET done_until = %s WHERE done_until > %s", (ts(start_ms), ts(start_ms))).rowcount


def set_cursor(conn: psycopg.Connection, address: str, stream: str, done_ms: int) -> None:
    conn.execute(
        "INSERT INTO cup.cursors (address, stream, done_until) VALUES (%s, %s, %s) "
        "ON CONFLICT (address, stream) DO UPDATE SET done_until = greatest(cup.cursors.done_until, EXCLUDED.done_until)",
        (address, stream, ts(done_ms)),
    )


# ---------------------------------------------------------------------- what was read
def insert_fills(conn: psycopg.Connection, address: str, fills: Sequence[Fill], seen_ms: int) -> int:
    if not fills:
        return 0
    added = 0
    with conn.transaction():
        for f in fills:
            added += conn.execute(
                "INSERT INTO cup.fills (kind, trade_id, subaccount_id, address, market_id, ticker, order_hash, cid, direction, execution_side, "
                "execution_type, price, quantity, notional, quote, notional_usd, fee, pnl, is_liquidation, height, executed_at, seen_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (f.kind, f.trade_id, f.subaccount_id, address, f.market_id, f.ticker, f.order_hash, f.cid, f.direction, f.execution_side,
                 f.execution_type, f.price, f.quantity, f.notional, f.quote, f.notional_usd, f.fee, f.pnl, f.is_liquidation, f.height,
                 ts(f.executed_ms), ts(seen_ms)),
            ).rowcount
    return added


def insert_funding(conn: psycopg.Connection, address: str, payments: Sequence[Payment], seen_ms: int) -> int:
    if not payments:
        return 0
    added = 0
    with conn.transaction():
        for p in payments:
            added += conn.execute(
                "INSERT INTO cup.funding (subaccount_id, market_id, paid_at, address, amount, seen_at) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (p.subaccount_id, p.market_id, ts(p.paid_ms), address, p.amount, ts(seen_ms)),
            ).rowcount
    return added


def insert_value(conn: psycopg.Connection, address: str, seen_ms: int, value: Decimal, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO cup.account_values (address, seen_at, value_usd, detail) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (address, ts(seen_ms), value, json.dumps(detail)),
    )


def subaccounts(conn: psycopg.Connection, address: str) -> list[str]:
    """The wallet's subaccounts seen so far: in its fills, and in its newest account reading."""
    rows = conn.execute(
        "SELECT DISTINCT subaccount_id FROM cup.fills WHERE address = %s UNION "
        "SELECT jsonb_array_elements_text(detail -> 'subaccounts') FROM (SELECT detail FROM cup.account_values "
        "WHERE address = %s ORDER BY seen_at DESC LIMIT 1) newest",
        (address, address),
    ).fetchall()
    return sorted(row[0] for row in rows)


def last_value_ms(conn: psycopg.Connection, address: str) -> Optional[int]:
    row = conn.execute("SELECT max(seen_at) FROM cup.account_values WHERE address = %s", (address,)).fetchone()
    return ms(row[0]) if row and row[0] else None


# ---------------------------------------------------------------------- the other side
@dataclass(frozen=True)
class Unmatched:
    kind: str
    trade_id: str
    subaccount_id: str
    market_id: str
    direction: str
    executed_ms: int


def unmatched(conn: psycopg.Connection, limit: int) -> list[Unmatched]:
    rows = conn.execute(
        "SELECT kind, trade_id, subaccount_id, market_id, direction, executed_at FROM cup.fills WHERE counterparties IS NULL "
        "ORDER BY executed_at LIMIT %s", (limit,)
    ).fetchall()
    return [Unmatched(r[0], r[1], r[2], r[3], r[4], ms(r[5])) for r in rows]


def set_counterparties(conn: psycopg.Connection, fill: Unmatched, owners: Sequence[str], self_trade: bool) -> None:
    conn.execute(
        "UPDATE cup.fills SET counterparties = %s, self_trade = %s WHERE kind = %s AND trade_id = %s AND subaccount_id = %s",
        (list(owners), self_trade, fill.kind, fill.trade_id, fill.subaccount_id),
    )


# ---------------------------------------------------------------------- for the scores
def fills_between(conn: psycopg.Connection, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    return _dicts(conn.execute(
        "SELECT kind, trade_id, subaccount_id, address, order_hash, execution_side, notional_usd, fee, quote, notional, pnl, "
        "is_liquidation, self_trade, executed_at FROM cup.fills WHERE executed_at >= %s AND executed_at < %s ORDER BY executed_at, kind, trade_id",
        (ts(start_ms), ts(end_ms)),
    ))


def funding_between(conn: psycopg.Connection, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    return _dicts(conn.execute(
        "SELECT address, amount, paid_at FROM cup.funding WHERE paid_at >= %s AND paid_at < %s", (ts(start_ms), ts(end_ms)),
    ))


def values_between(conn: psycopg.Connection, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    return _dicts(conn.execute(
        "SELECT address, value_usd, seen_at FROM cup.account_values WHERE seen_at >= %s AND seen_at <= %s ORDER BY seen_at",
        (ts(start_ms), ts(end_ms)),
    ))


def _dicts(cur: Iterable[Any]) -> list[dict[str, Any]]:
    rows = list(cur)
    names = [column.name for column in cur.description] if getattr(cur, "description", None) else []
    out = []
    for row in rows:
        item = dict(zip(names, row))
        for key, value in item.items():
            if isinstance(value, datetime):
                item[key] = ms(value)
        out.append(item)
    return out
