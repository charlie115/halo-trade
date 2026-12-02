"""Strategy runs: one stretch of one wallet's agent under one strategy manifest.

A run starts when the wallet starts its agent (or signs different settings) and stops when the
agent stops, for whatever reason. Both ends go into the wallet's receipt chain (`receipts.py`) in
the same database transaction as the change itself: the start with the manifest in full, the stop
with its reason. Each decision's receipt then names its run, so a wallet's record splits into runs
that nobody can move the edges of afterwards.

A run's result is not written here. It is worked out from the fills the chain recorded for the
orders its decisions placed (`receipts.order_cid`), never from the balance: anyone may deposit
into a subaccount, so a balance can be made to look like profit.
"""
from __future__ import annotations

import logging
import sqlite3
from decimal import Decimal
from typing import Any, Optional

from . import manifest as manifests
from . import receipts

logger = logging.getLogger(__name__)

START = "halotrade.run.start"
STOP = "halotrade.run.stop"


def number(conn: sqlite3.Connection, user_id: int, run_id: int) -> int:
    """Which of the wallet's runs this is, counted from 1. Runs are never deleted, so it does not change."""
    return int(conn.execute("SELECT COUNT(*) FROM strategy_runs WHERE user_id=? AND id<=?", (user_id, run_id)).fetchone()[0])


def _subaccount(conn: sqlite3.Connection, user_id: int) -> str:
    return conn.execute("SELECT subaccount_id FROM users WHERE id=?", (user_id,)).fetchone()["subaccount_id"]


def _fix(conn: sqlite3.Connection, user_id: int, now: int, kind: str, content: dict[str, Any]) -> None:
    """A receipt that cannot be made is logged, never a reason to refuse the start or the stop."""
    try:
        receipts.append(conn, user_id=user_id, created_ms=now, kind=kind, content={"subaccount": _subaccount(conn, user_id), **content})
    except (ValueError, TypeError, sqlite3.Error) as exc:
        logger.error("no %s receipt for user %s: %s", kind, user_id, type(exc).__name__)


def start(conn: sqlite3.Connection, *, user_id: int, preset: str, tuning: str, manifest: dict[str, Any], equity: Decimal, now: int) -> int:
    """Begins a run inside the caller's transaction and fixes its manifest: the receipt holds the
    exact text the fingerprint is of. `tuning` is the stored form of the settings the manifest holds.
    The caller has ended any run before it. Returns its id."""
    fingerprint = manifests.fingerprint(manifest)
    cursor = conn.execute(
        "INSERT INTO strategy_runs(user_id,preset,tuning,status,start_equity,started_ms,fingerprint) VALUES(?,?,?,'active',?,?,?)",
        (user_id, preset, tuning, str(equity), now, fingerprint),
    )
    run_id = int(cursor.lastrowid)
    _fix(conn, user_id, now, START, {
        "run": number(conn, user_id, run_id), "started_ms": now, "strategy": fingerprint, "manifest": manifests.text(manifest), "equity": str(equity),
    })
    return run_id


def stop(conn: sqlite3.Connection, user_id: int, reason: str, now: int, equity: Optional[Decimal] = None) -> Optional[int]:
    """Ends the wallet's active run inside the caller's transaction, and fixes that it ended and why.
    `equity` is the account's value when the caller has just read it from the chain. Without it the
    receipt names the last recorded value and when that was, so a stop never waits for the chain.
    Returns the run's id, or None when no run was active."""
    row = conn.execute("SELECT id FROM strategy_runs WHERE user_id=? AND status='active'", (user_id,)).fetchone()
    if row is None:
        return None
    run_id = int(row["id"])
    conn.execute(
        "UPDATE strategy_runs SET status='stopped', stop_reason=?, stopped_ms=?, end_equity=COALESCE(?, end_equity) WHERE id=?",
        (reason, now, None if equity is None else str(equity), run_id),
    )
    known: Optional[dict[str, Any]] = None
    if equity is not None:
        known = {"value": str(equity), "as_of_ms": now}
    else:
        last = conn.execute("SELECT equity, ts_ms FROM equity_snapshots WHERE user_id=? ORDER BY ts_ms DESC LIMIT 1", (user_id,)).fetchone()
        if last is not None:
            known = {"value": last["equity"], "as_of_ms": int(last["ts_ms"])}
    _fix(conn, user_id, now, STOP, {"run": number(conn, user_id, run_id), "stopped_ms": now, "reason": reason, "equity": known})
    return run_id

