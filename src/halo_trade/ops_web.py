"""The operations screen (docs/RUNBOOK.md 9s): the page at `/ops` and its JSON under `/ops/api`.

Who: the backtest lab's operators (HALO_LAB_OPERATORS), with the lab's own sign-in and sessions
(lab/web.py): one signature opens both. Unlike the lab, it needs no market database.

What: read-only. Each panel is what the server's own database says, read on a read-only connection
of its own in a worker thread, so a slow query never holds the loop that protects positions; plus
what the running process holds (the signer's queue, the chain stream, the watcher's latest account
reads). The one chain read of its own is the grantee's INJ balance, at most once a minute.

What never leaves: keys, tokens, session or token hashes, URLs, and any setting but the numeric caps
and on/off switches the panels compare against. Wallets are their public 0x addresses.
"""
# No `from __future__ import annotations`: the routes are wrapped by `onboarding._denied`, and FastAPI
# would read their request types in that module's namespace (lab/web.py says the same).
import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import alerts, backup, onboarding, plugin, voice
from .context import AppContext
from .lab import web as lab_web
from .service import Service
from .startup import ConfigError, parse_allowed_wallets
from .txmachine import kill_switch_on
from .watcher import APP_BACKUP_STALE_MS

logger = logging.getLogger(__name__)
router = APIRouter()

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
OPS_PER_MIN = 240  # per session: seven panels a refresh, every 30 s, in a few tabs
CACHE_MS = 10_000  # a panel computed less than this long ago is served again
GRANTEE_CACHE_MS = 60_000
CHAIN_TIMEOUT_S = 3.0
LIVE_READ_MS = 120_000  # a watcher read this recent stands for the wallet's account
SQL_TIMEOUT_S = 5
LIST_LIMIT = 200  # wallets in a table: HALO_MAX_USERS is sized for 200
TEXT_MAX = 64  # anything a wallet app wrote about itself
LANES = ("decision", "research", "reflect", "chat", "studio", "rounds", "analyst")
FAILED = ("rejected", "no_decision", "unknown")
NO_CHANGE = "NO_CHANGE"  # a scheduled check with nothing new: no model call, not a fault (decider.NO_CHANGE)
FILLED = ("entered", "closing", "closed")


# ---------------------------------------------------------------------- who may come in
def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def _service(request: Request) -> Service:
    return request.app.state.service


def _available(ctx: AppContext) -> None:
    if not lab_web.operators(ctx.settings):
        raise onboarding._Deny(503, "OPS_OFF")


def _operator(request: Request) -> str:
    _available(_ctx(request))
    return lab_web.session_operator(request, "ops_rate_limiter", OPS_PER_MIN)


def _json(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=onboarding.NO_STORE)


@router.get("/ops", include_in_schema=False)
async def ops_page(request: Request) -> Response:
    return onboarding.page_response(_ctx(request), "ops.html")


@router.post("/ops/api/start")
@onboarding._denied
async def ops_start(request: Request, body: lab_web.StartIn) -> JSONResponse:
    _available(_ctx(request))
    return await lab_web.sign_in_start(request, body)


@router.post("/ops/api/login")
@onboarding._denied
async def ops_login(request: Request, body: onboarding.ProofIn) -> JSONResponse:
    _available(_ctx(request))
    return await lab_web.sign_in_login(request, body)


@router.post("/ops/api/logout")
@onboarding._denied
async def ops_logout(request: Request) -> JSONResponse:
    _operator(request)
    return await lab_web.sign_out(request)


@router.get("/ops/api/me")
@onboarding._denied
async def ops_me(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    eth = _operator(request)
    return _json({"ok": True, "eth_address": eth, "network": ctx.settings.network, "as_of_ms": ctx.clock()})


# ---------------------------------------------------------------------- reading
def _db_file(ctx: AppContext) -> Optional[str]:
    """The live database's file, or None for one in memory (tests)."""
    try:
        row = ctx.db.execute("PRAGMA database_list").fetchone()
    except sqlite3.Error:
        return None
    return row[2] or None if row is not None else None


async def _read(ctx: AppContext, fn: Callable[[sqlite3.Connection, int], dict[str, Any]]) -> dict[str, Any]:
    """`fn(conn, now)` on a read-only connection of its own, in a worker thread. A database in
    memory has no second connection: it is read on the loop, as everything else reads it."""
    now = ctx.clock()
    path = _db_file(ctx)
    if path is None:
        return fn(ctx.db, now)

    def run() -> dict[str, Any]:
        conn = sqlite3.connect(f"{Path(path).as_uri()}?mode=ro", uri=True, timeout=SQL_TIMEOUT_S, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            return fn(conn, now)
        finally:
            conn.close()

    return await asyncio.to_thread(run)


async def _cached(request: Request, name: str, compute: Callable[[], Any]) -> dict[str, Any]:
    """The panel as computed less than CACHE_MS ago, or freshly: several operators refreshing at once cost one read."""
    ctx = _ctx(request)
    store: dict[str, tuple[int, dict[str, Any]]] = getattr(request.app.state, "ops_cache", None) or {}
    request.app.state.ops_cache = store
    now = ctx.clock()
    hit = store.get(name)
    if hit is not None and now - hit[0] < CACHE_MS:
        return hit[1]
    body = await compute()
    store[name] = (now, body)
    return body


def _since_id(conn: sqlite3.Connection, table: str, column: str, since_ms: int) -> int:
    """The last id before `since_ms`. Ids grow with time, so `id > this` is the window without a scan
    of the whole table: the search walks back from the newest row only as far as the window."""
    row = conn.execute(f"SELECT id FROM {table} WHERE {column} < ? ORDER BY id DESC LIMIT 1", (since_ms,)).fetchone()
    return int(row[0]) if row is not None else 0


def _num(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return None


def _pct(values: list[int], q: float) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    return int(ordered[min(len(ordered) - 1, int(q * len(ordered)))])


def _cap(used: float, cap: Optional[float]) -> dict[str, Any]:
    """A count beside its cap, and how near: 'ok', 'amber' from 80 %, 'red' at the cap."""
    if not cap:
        return {"used": used, "cap": cap, "level": "ok"}
    share = used / cap
    return {"used": used, "cap": cap, "level": "red" if share >= 1 else "amber" if share >= 0.8 else "ok"}


def _day_text(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _clip(value: Any) -> Optional[str]:
    return None if value is None else str(value)[:TEXT_MAX]


# ---------------------------------------------------------------------- 1. users
def _users(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    settings = ctx.settings

    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        by_status = {row[0]: row[1] for row in conn.execute("SELECT status, count(*) FROM users GROUP BY status")}
        running = conn.execute("SELECT count(*) FROM users u JOIN strategies s ON s.user_id=u.id WHERE u.status='active'").fetchone()[0]
        slots = onboarding._slots_used(ctx, conn, now)
        try:
            invited = parse_allowed_wallets(settings.allowed_wallets)
        except ConfigError:
            invited = frozenset()
        joined = {row[0] for row in conn.execute("SELECT DISTINCT lower(eth_address) FROM users")}
        newest = conn.execute(
            "SELECT u.id, u.eth_address, u.status, u.created_ms, s.preset, "
            "(SELECT app FROM wallet_apps w WHERE w.inj_address=u.inj_address ORDER BY last_ms DESC LIMIT 1) AS app, "
            "EXISTS (SELECT 1 FROM round_members m WHERE m.user_id=u.id AND m.left_ms IS NULL) AS in_rounds, "
            "EXISTS (SELECT 1 FROM telegram_links t WHERE t.user_id=u.id) AS telegram "
            "FROM users u LEFT JOIN strategies s ON s.user_id=u.id ORDER BY u.id DESC LIMIT 20"
        ).fetchall()
        apps = conn.execute(
            "SELECT app, count(DISTINCT inj_address) AS wallets, sum(sign_ins) AS sign_ins, max(last_ms) AS last_ms "
            "FROM wallet_apps GROUP BY app ORDER BY wallets DESC LIMIT 20"
        ).fetchall()
        first_day = now - now % DAY_MS - 13 * DAY_MS
        per_day = {row[0]: row[1] for row in conn.execute(
            "SELECT created_ms / ? * ? AS day, count(*) FROM users WHERE created_ms >= ? GROUP BY day", (DAY_MS, DAY_MS, first_day)
        )}
        total = sum(by_status.values())
        return {
            "ok": True,
            "as_of_ms": now,
            "total": total,
            "by_status": {status: by_status.get(status, 0) for status in ("active", "paused", "revoked")},
            "running": running,
            "slots": _cap(slots, settings.max_users),
            "invite_only": bool(invited),
            "invited": len(invited),
            "invited_joined": len(invited & joined),
            "telegram_linked": conn.execute("SELECT count(*) FROM telegram_links").fetchone()[0],
            "signups_by_day": [{"day_ms": first_day + i * DAY_MS, "count": per_day.get(first_day + i * DAY_MS, 0)} for i in range(14)],
            "newest": [
                {"id": r["id"], "eth_address": r["eth_address"], "status": r["status"], "created_ms": r["created_ms"], "preset": r["preset"],
                 "app": _clip(r["app"]), "in_rounds": bool(r["in_rounds"]), "telegram": bool(r["telegram"])}
                for r in newest
            ],
            "apps": [{"app": _clip(r["app"]), "wallets": r["wallets"], "sign_ins": r["sign_ins"], "last_ms": r["last_ms"]} for r in apps],
        }

    return read


@router.get("/ops/api/users")
@onboarding._denied
async def ops_users(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    return _json(await _cached(request, "users", lambda: _read(ctx, _users(ctx))))


# ---------------------------------------------------------------------- 2. money
def _money_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        wallets = conn.execute(
            "SELECT u.id, u.eth_address, u.status, s.preset, e.ts_ms, e.equity, e.balance, e.flat "
            "FROM users u LEFT JOIN strategies s ON s.user_id=u.id "
            "LEFT JOIN (SELECT user_id, max(ts_ms) AS ts_ms FROM equity_snapshots GROUP BY user_id) last ON last.user_id=u.id "
            "LEFT JOIN equity_snapshots e ON e.user_id=u.id AND e.ts_ms=last.ts_ms "
            "WHERE u.status!='revoked' OR e.flat=0 ORDER BY u.id LIMIT ?",
            (LIST_LIMIT,),
        ).fetchall()
        open_trades = {r["user_id"]: r for r in conn.execute(
            "SELECT user_id, side, quantity, entry_price, opened_ms FROM trades WHERE closed_ms IS NULL ORDER BY id"
        )}
        # Deposits and withdrawals: the same reading of the equity record the dashboard's result uses.
        week = now - 7 * DAY_MS
        day = now - DAY_MS
        moves: list[dict[str, Any]] = []
        per_wallet: dict[int, dict[str, float]] = {}
        for wallet in wallets:
            uid = wallet["id"]
            before = conn.execute(
                "SELECT equity, balance FROM equity_snapshots WHERE user_id=? AND ts_ms<? ORDER BY ts_ms DESC LIMIT 1", (uid, week)
            ).fetchone() or conn.execute(
                "SELECT equity, balance FROM equity_snapshots WHERE user_id=? AND ts_ms>=? ORDER BY ts_ms LIMIT 1", (uid, week)
            ).fetchone()
            if before is None:
                continue
            start = Decimal(before["balance"] or before["equity"])
            _points, transfers = onboarding._read_transfers(conn, uid, start, week, now)
            sums = {"in_7d": 0.0, "out_7d": 0.0}
            for ts_ms, amount in transfers:
                value = float(amount)
                sums["in_7d" if value > 0 else "out_7d"] += value
                moves.append({"user_id": uid, "eth_address": wallet["eth_address"], "ts_ms": ts_ms, "amount_usd": round(value, 2), "last_24h": ts_ms >= day})
            per_wallet[uid] = sums
        inflow_states = {row[0]: row[1] for row in conn.execute("SELECT state, count(*) FROM inflows WHERE created_ms >= ? GROUP BY state", (week,))}
        arrived = conn.execute(
            "SELECT amount_out, provider FROM inflows WHERE state='arrived' AND arrived_ms >= ?", (week,)
        ).fetchall()
        open_inflows = conn.execute(
            "SELECT i.provider, i.state, i.detail, i.expected_out, i.created_ms, i.sent_ms, u.id AS user_id, i.eth_address FROM inflows i "
            "LEFT JOIN users u ON lower(u.eth_address)=i.eth_address WHERE i.state IN ('sent','arriving','check') ORDER BY i.created_ms DESC LIMIT 50"
        ).fetchall()
        return {
            "wallets": [dict(w) for w in wallets],
            "open_trades": {uid: dict(t) for uid, t in open_trades.items()},
            "transfers": per_wallet,
            "moves": sorted(moves, key=lambda m: m["ts_ms"], reverse=True)[:30],
            "inflows": {
                "states_7d": inflow_states,
                "arrived_7d_usd": round(sum(int(r["amount_out"] or 0) for r in arrived) / 10**6, 2),
                "arrived_7d": len(arrived),
                "by_provider_7d": {p: sum(1 for r in arrived if r["provider"] == p) for p in sorted({r["provider"] for r in arrived})},
                "open": [
                    {"provider": r["provider"], "state": r["state"], "detail": _clip(r["detail"]), "expected_usd": round(int(r["expected_out"] or 0) / 10**6, 2),
                     "created_ms": r["created_ms"], "sent_ms": r["sent_ms"], "user_id": r["user_id"], "eth_address": r["eth_address"]}
                    for r in open_inflows
                ],
            },
        }

    return read


async def _money(request: Request) -> dict[str, Any]:
    ctx, service = _ctx(request), _service(request)
    rows = await _read(ctx, _money_rows(ctx))
    now = ctx.clock()
    risk = ctx.settings.risk
    out, totals = [], {"equity_usd": 0.0, "available_usd": 0.0, "positions": 0, "long": 0, "short": 0, "notional_usd": 0.0, "unrealized_usd": 0.0, "live": 0}
    for wallet in rows["wallets"]:
        uid = wallet["id"]
        live = service.recent_account(uid, LIVE_READ_MS)
        moved = rows["transfers"].get(uid, {"in_7d": 0.0, "out_7d": 0.0})
        item: dict[str, Any] = {"id": uid, "eth_address": wallet["eth_address"], "status": wallet["status"], "preset": wallet["preset"],
                                "deposits_7d_usd": round(moved["in_7d"], 2), "withdrawals_7d_usd": round(moved["out_7d"], 2)}
        position = None
        if live is not None:
            read_ms, account = live
            item.update(source="watcher", read_ms=read_ms, equity_usd=float(account.equity), available_usd=float(account.available))
            if account.position is not None:
                p = account.position
                mark = account.mark_price or p.entry_price
                position = {"side": p.side.value, "quantity": float(p.quantity), "entry_price": float(p.entry_price),
                            "notional_usd": round(float(p.quantity * mark), 2), "unrealized_usd": round(float(p.unrealized_pnl), 2)}
            totals["live"] += 1
        else:
            equity = _num(wallet["equity"])
            item.update(source="snapshot" if equity is not None else "none", read_ms=wallet["ts_ms"], equity_usd=equity,
                        available_usd=None, balance_usd=_num(wallet["balance"]) if wallet["balance"] is not None else equity)
            trade = rows["open_trades"].get(uid)
            if trade is not None:
                position = {"side": trade["side"], "quantity": _num(trade["quantity"]), "entry_price": _num(trade["entry_price"]),
                            "notional_usd": round((_num(trade["quantity"]) or 0) * (_num(trade["entry_price"]) or 0), 2), "unrealized_usd": None}
        item["position"] = position
        item["equity_cap"] = _cap(item["equity_usd"] or 0.0, float(risk.max_equity_usd))
        totals["equity_usd"] += item["equity_usd"] or 0.0
        totals["available_usd"] += item.get("available_usd") or 0.0
        if position is not None:
            totals["positions"] += 1
            totals[position["side"]] = totals.get(position["side"], 0) + 1
            totals["notional_usd"] += position["notional_usd"] or 0.0
            totals["unrealized_usd"] += position["unrealized_usd"] or 0.0
        out.append(item)
    totals = {k: round(v, 2) if isinstance(v, float) else v for k, v in totals.items()}
    moves = rows["moves"]
    return {
        "ok": True,
        "as_of_ms": now,
        "totals": totals,
        "flows": {
            "deposits_24h_usd": round(sum(m["amount_usd"] for m in moves if m["last_24h"] and m["amount_usd"] > 0), 2),
            "withdrawals_24h_usd": round(sum(m["amount_usd"] for m in moves if m["last_24h"] and m["amount_usd"] < 0), 2),
            "deposits_7d_usd": round(sum(w["deposits_7d_usd"] for w in out), 2),
            "withdrawals_7d_usd": round(sum(w["withdrawals_7d_usd"] for w in out), 2),
            "recent": [{k: v for k, v in m.items() if k != "last_24h"} for m in moves[:15]],
        },
        "limits": {"max_equity_usd": float(risk.max_equity_usd), "max_deposit_usd": float(risk.max_deposit_usd), "min_deposit_usd": float(risk.min_deposit_usd)},
        "bridge_on": ctx.settings.bridge_on,
        "inflows": rows["inflows"],
        "wallets": out,
        "live_read_ms": LIVE_READ_MS,
    }


@router.get("/ops/api/money")
@onboarding._denied
async def ops_money(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "money", lambda: _money(request)))


# ---------------------------------------------------------------------- 3. agent health
def _agents_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        day, hour, week = now - DAY_MS, now - HOUR_MS, now - 7 * DAY_MS
        first_hour = (now // HOUR_MS - 23) * HOUR_MS
        decided_from = _since_id(conn, "agent_decisions", "created_ms", min(first_hour, day))
        buckets: dict[int, dict[str, int]] = {}
        for row in conn.execute(
            "SELECT created_ms / ? AS h, outcome, count(*) AS n FROM agent_decisions WHERE id > ? GROUP BY h, outcome", (HOUR_MS, decided_from)
        ):
            buckets.setdefault(row["h"] * HOUR_MS, {})[row["outcome"]] = row["n"]
        codes = conn.execute(
            "SELECT outcome, coalesce(code, '') AS code, count(*) AS n FROM agent_decisions WHERE id > ? AND created_ms >= ? "
            "AND outcome IN ('skipped','rejected','no_decision','unknown') GROUP BY outcome, code ORDER BY n DESC LIMIT 40",
            (decided_from, day),
        ).fetchall()
        latency = [r[0] for r in conn.execute(
            "SELECT latency_ms FROM agent_decisions WHERE id > ? AND created_ms >= ? AND latency_ms IS NOT NULL", (decided_from, day)
        )]
        intents_from = _since_id(conn, "intents", "created_ms", day)
        intent_codes = conn.execute(
            "SELECT error_code, count(*) AS n, max(updated_ms) AS last_ms FROM intents WHERE id > ? AND error_code IS NOT NULL GROUP BY error_code ORDER BY n DESC",
            (intents_from,),
        ).fetchall()
        busy_hour = conn.execute(
            "SELECT count(*) FROM intents WHERE id > ? AND error_code='SIGNER_BUSY' AND created_ms >= ?", (intents_from, hour)
        ).fetchone()[0]
        busy_rounds = conn.execute(
            "SELECT count(*) FROM round_picks WHERE code='SIGNER_BUSY' AND picked_ms >= ?", (day,)
        ).fetchone()[0]
        txs_from = _since_id(conn, "txs", "created_ms", day)
        tx_rows = conn.execute("SELECT purpose, status, created_ms, updated_ms FROM txs WHERE id > ?", (txs_from,)).fetchall()
        open_txs = conn.execute(
            "SELECT id, user_id, purpose, status, created_ms FROM txs WHERE status IN ('signed','sent') ORDER BY id"
        ).fetchall()
        per_purpose: dict[str, dict[str, Any]] = {}
        for tx in tx_rows:
            slot = per_purpose.setdefault(tx["purpose"], {"ok": 0, "failed": 0, "expired": 0, "open": 0, "_ms": []})
            if tx["status"] in ("signed", "sent"):
                slot["open"] += 1
            else:
                slot[tx["status"]] += 1
                if tx["status"] == "ok":
                    slot["_ms"].append(tx["updated_ms"] - tx["created_ms"])
        all_ms = [ms for slot in per_purpose.values() for ms in slot["_ms"]]
        tx_stats = {
            purpose: {"ok": s["ok"], "failed": s["failed"], "expired": s["expired"], "open": s["open"], "p50_ms": _pct(s["_ms"], 0.5),
                      "p90_ms": _pct(s["_ms"], 0.9), "max_ms": max(s["_ms"]) if s["_ms"] else None}
            for purpose, s in sorted(per_purpose.items())
        }
        week_from = _since_id(conn, "agent_decisions", "created_ms", week)
        last = {r["user_id"]: r for r in conn.execute(
            "SELECT a.user_id, a.created_ms, a.outcome, a.code, a.trigger FROM agent_decisions a "
            "JOIN (SELECT user_id, max(id) AS id FROM agent_decisions WHERE id > ? GROUP BY user_id) m ON m.id=a.id",
            (week_from,),
        )}
        problems = {r["user_id"]: r for r in conn.execute(
            "SELECT a.user_id, a.created_ms, a.outcome, a.code FROM agent_decisions a "
            "JOIN (SELECT user_id, max(id) AS id FROM agent_decisions WHERE id > ? AND (outcome IN ('rejected','no_decision','unknown') "
            "OR (outcome='skipped' AND code IS NOT NULL AND code != ?)) GROUP BY user_id) m ON m.id=a.id",
            (week_from, NO_CHANGE),
        )}
        intent_problems = {r["user_id"]: r for r in conn.execute(
            "SELECT i.user_id, i.updated_ms, i.error_code FROM intents i "
            "JOIN (SELECT user_id, max(id) AS id FROM intents WHERE id > ? AND error_code IS NOT NULL GROUP BY user_id) m ON m.id=i.id",
            (_since_id(conn, "intents", "created_ms", week),),
        )}
        wallets = conn.execute(
            "SELECT u.id, u.eth_address, u.status, s.preset, s.next_run_ms FROM users u LEFT JOIN strategies s ON s.user_id=u.id "
            "WHERE u.status IN ('active','paused') ORDER BY u.id LIMIT ?",
            (LIST_LIMIT,),
        ).fetchall()
        rows = []
        overdue = 0
        for w in wallets:
            uid = w["id"]
            late = w["status"] == "active" and w["next_run_ms"] is not None and now - w["next_run_ms"] > 5 * 60_000
            overdue += late
            error = None
            candidates = []
            if uid in problems:
                p = problems[uid]
                candidates.append({"code": p["code"] or p["outcome"], "outcome": p["outcome"], "ms": p["created_ms"], "where": "decision"})
            if uid in intent_problems:
                p = intent_problems[uid]
                candidates.append({"code": p["error_code"], "outcome": "order", "ms": p["updated_ms"], "where": "order"})
            if candidates:
                error = max(candidates, key=lambda c: c["ms"])
            d = last.get(uid)
            rows.append({
                "id": uid, "eth_address": w["eth_address"], "status": w["status"], "preset": w["preset"], "next_run_ms": w["next_run_ms"], "overdue": bool(late),
                "last": None if d is None else {"ms": d["created_ms"], "outcome": d["outcome"], "code": d["code"], "trigger": d["trigger"]},
                "last_error": error,
            })
        return {
            "per_hour": [{"hour_ms": first_hour + i * HOUR_MS, **buckets.get(first_hour + i * HOUR_MS, {})} for i in range(24)],
            "codes_24h": [dict(r) for r in codes],
            "model_latency_ms": {"p50": _pct(latency, 0.5), "p90": _pct(latency, 0.9), "calls": len(latency)},
            "order_codes_24h": [dict(r) for r in intent_codes],
            "signer_busy": {"last_hour": busy_hour, "last_24h": next((r["n"] for r in intent_codes if r["error_code"] == "SIGNER_BUSY"), 0),
                            "round_picks_24h": busy_rounds},
            "txs_24h": tx_stats,
            "tx_latency_ms": {"p50": _pct(all_ms, 0.5), "p90": _pct(all_ms, 0.9), "max": max(all_ms) if all_ms else None, "count": len(all_ms)},
            "open_txs": [{"id": r["id"], "user_id": r["user_id"], "purpose": r["purpose"], "status": r["status"], "age_ms": now - r["created_ms"]} for r in open_txs],
            "wallets": rows,
            "overdue": overdue,
        }

    return read


async def _agents(request: Request) -> dict[str, Any]:
    ctx, service = _ctx(request), _service(request)
    body = await _read(ctx, _agents_rows(ctx))
    settings = ctx.settings
    return {
        "ok": True,
        "as_of_ms": ctx.clock(),
        "engine": plugin.engine() is not None,
        "model_configured": settings.llm_configured,
        "kill_switch": kill_switch_on(ctx.db),
        "heartbeat_age_ms": alerts.heartbeat_age_ms(ctx),
        "decision_interval_s": settings.decision_interval_s,
        "decision_concurrency": settings.decision_concurrency,
        "signer": service.tx.queue(),
        **body,
    }


@router.get("/ops/api/agents")
@onboarding._denied
async def ops_agents(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "agents", lambda: _agents(request)))


# ---------------------------------------------------------------------- 4. server key
def _gas_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    settings = ctx.settings

    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        today = now - now % DAY_MS
        by_kind = {r[0]: r[1] for r in conn.execute("SELECT kind, count(*) FROM gas_paid WHERE created_ms >= ? GROUP BY kind", (today,))}
        all_time = {r[0]: r[1] for r in conn.execute("SELECT kind, count(*) FROM gas_paid GROUP BY kind")}
        wallets = conn.execute(
            "SELECT g.inj_address, count(*) AS n, max(g.created_ms) AS last_ms, u.id AS user_id, u.eth_address FROM gas_paid g "
            "LEFT JOIN users u ON u.inj_address=g.inj_address WHERE g.created_ms >= ? GROUP BY g.inj_address ORDER BY n DESC LIMIT 20",
            (today,),
        ).fetchall()
        first = today - 6 * DAY_MS
        per_day = {r[0]: r[1] for r in conn.execute(
            "SELECT created_ms / ? * ? AS day, count(*) FROM gas_paid WHERE created_ms >= ? GROUP BY day", (DAY_MS, DAY_MS, first)
        )}
        return {
            "today": _cap(sum(by_kind.values()), settings.pay_user_gas_global_daily),
            "today_by_kind": by_kind,
            "all_time_by_kind": all_time,
            "per_wallet_cap": settings.pay_user_gas_daily,
            "wallets_today": [
                {"user_id": w["user_id"], "eth_address": w["eth_address"], "last_ms": w["last_ms"], **_cap(w["n"], settings.pay_user_gas_daily)}
                for w in wallets
            ],
            "per_day": [{"day_ms": first + i * DAY_MS, "count": per_day.get(first + i * DAY_MS, 0)} for i in range(7)],
        }

    return read


async def _grantee_balance(request: Request) -> dict[str, Any]:
    """One read of the grantee's INJ a minute at most, whoever asks; a failed read says so and is kept as long."""
    ctx = _ctx(request)
    now = ctx.clock()
    held = getattr(request.app.state, "ops_grantee", None)
    if held is not None and now - held["read_ms"] < GRANTEE_CACHE_MS:
        return held
    try:
        balance = await asyncio.wait_for(ctx.chain.grantee_balance_inj(), timeout=CHAIN_TIMEOUT_S)
        held = {"read_ms": now, "inj": float(balance), "error": None}
    except Exception as error:  # noqa: BLE001 -- the panel says the read failed; the reason is in the log
        logger.warning("ops: grantee balance read failed: %s", type(error).__name__)
        held = {"read_ms": now, "inj": None, "error": "CHAIN_UNAVAILABLE"}
    request.app.state.ops_grantee = held
    return held


async def _server_key(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    settings = ctx.settings
    held = await _grantee_balance(request)
    minimum = float(settings.grantee_min_inj)
    inj = held["inj"]
    level = "unknown" if inj is None else "red" if inj < minimum else "amber" if inj < 2 * minimum else "ok"
    grantee = getattr(ctx.chain, "grantee_address", None) or getattr(ctx.chain, "signer", None)
    return {
        "ok": True,
        "as_of_ms": ctx.clock(),
        "grantee": {"address": grantee if isinstance(grantee, str) else None, "inj": inj, "min_inj": minimum, "level": level,
                    "read_ms": held["read_ms"], "error": held["error"]},
        "pay_user_gas": settings.pay_user_gas,
        "gas": await _read(ctx, _gas_rows(ctx)),
    }


@router.get("/ops/api/server-key")
@onboarding._denied
async def ops_server_key(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "server-key", lambda: _server_key(request)))


# ---------------------------------------------------------------------- 5. AI and voice spend
def _lane_caps(ctx: AppContext) -> dict[str, dict[str, Optional[int]]]:
    s = ctx.settings
    return {
        "decision": {"day": s.llm_daily_calls, "wallet": s.llm_user_daily_calls},
        "research": {"day": s.research_daily_calls, "wallet": s.research_user_daily_calls},
        "reflect": {"day": s.reflect_daily_calls, "wallet": s.reflect_user_daily_calls},
        "chat": {"day": s.chat_global_daily_calls, "wallet": s.chat_daily_limit * s.chat_max_steps, "wallet_tokens": s.chat_user_daily_tokens},
        "studio": {"day": s.studio_daily_calls, "wallet": None},
        "rounds": {"day": s.rounds_talk_daily_calls, "wallet": None},
        "analyst": {"day": s.analyst_daily_calls, "wallet": None},
    }


def _spend_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    settings = ctx.settings
    caps = _lane_caps(ctx)

    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        today = now // DAY_MS
        lanes = []
        for lane in LANES:
            row = conn.execute(
                "SELECT coalesce(sum(calls),0) AS calls, coalesce(sum(input_tokens),0) AS inp, coalesce(sum(output_tokens),0) AS outp, "
                "coalesce(max(calls),0) AS top, count(*) AS wallets FROM llm_usage WHERE day_id=? AND lane=?",
                (today, lane),
            ).fetchone()
            cap = caps[lane]
            at_cap = 0
            if cap["wallet"]:
                at_cap = conn.execute(
                    "SELECT count(*) FROM llm_usage WHERE day_id=? AND lane=? AND user_id!=0 AND calls >= ?", (today, lane, cap["wallet"])
                ).fetchone()[0]
            lanes.append({
                "lane": lane, **_cap(row["calls"], cap["day"]), "input_tokens": row["inp"], "output_tokens": row["outp"],
                "wallets": row["wallets"], "top_wallet": _cap(row["top"], cap["wallet"]) if cap["wallet"] else None, "wallets_at_cap": at_cap,
            })
        history = conn.execute(
            "SELECT day_id, lane, sum(calls) AS calls, sum(input_tokens + output_tokens) AS tokens FROM llm_usage WHERE day_id > ? GROUP BY day_id, lane",
            (today - 7,),
        ).fetchall()
        days = [{"day_ms": d * DAY_MS, "lanes": {}} for d in range(today - 6, today + 1)]
        for r in history:
            days[r["day_id"] - (today - 6)]["lanes"][r["lane"]] = {"calls": r["calls"], "tokens": r["tokens"]}
        # Speech: `voice_usage` rows by name (voice.py): the day, 'hear:', 'rounds:', 'demo:', 'demo-hear:', and each wallet's 'user:<id>:' and 'user-hear:<id>:'.
        day_text = _day_text(now)
        used = {r["day"][: -len(day_text)]: r["chars"] for r in conn.execute(
            "SELECT day, chars FROM voice_usage WHERE day = ? OR day LIKE ?", (day_text, f"%:{day_text}")
        )}
        per_wallet: dict[int, dict[str, int]] = {}
        for key, chars in used.items():
            for prefix, field in (("user:", "chars"), ("user-hear:", "hears")):
                if key.startswith(prefix) and key.endswith(":"):
                    try:
                        uid = int(key[len(prefix):-1])
                    except ValueError:
                        continue
                    per_wallet.setdefault(uid, {"chars": 0, "hears": 0})[field] = chars
        eth = {r[0]: r[1] for r in conn.execute(
            f"SELECT id, eth_address FROM users WHERE id IN ({','.join('?' * len(per_wallet))})", tuple(per_wallet)
        )} if per_wallet else {}
        voice_days = []
        for i in range(6, -1, -1):
            d = _day_text(now - i * DAY_MS)
            rows = {r["day"][: -len(d)]: r["chars"] for r in conn.execute("SELECT day, chars FROM voice_usage WHERE day = ? OR day IN (?, ?, ?, ?)",
                                                                           (d, f"hear:{d}", f"rounds:{d}", f"demo:{d}", f"demo-hear:{d}"))}
            voice_days.append({"day": d, "chars": rows.get("", 0), "hears": rows.get("hear:", 0), "rounds": rows.get("rounds:", 0),
                               "demo": rows.get("demo:", 0), "demo_hears": rows.get("demo-hear:", 0)})
        return {
            "lanes": lanes,
            "days": days,
            "voice": {
                "day": day_text,
                "chars": _cap(used.get("", 0), settings.voice_daily_chars),
                "hears": _cap(used.get("hear:", 0), settings.voice_daily_hears),
                "rounds": _cap(used.get(voice.ROUNDS_CHARS_PREFIX, 0), settings.rounds_voice_daily_chars),
                "demo": _cap(used.get(voice.DEMO_CHARS_PREFIX, 0), settings.demo_voice_daily_chars),
                "demo_hears": _cap(used.get(voice.DEMO_HEARS_PREFIX, 0), settings.demo_voice_daily_hears),
                "wallets": sorted(
                    ({"user_id": uid, "eth_address": eth.get(uid), "chars": _cap(v["chars"], settings.voice_user_daily_chars),
                      "hears": _cap(v["hears"], settings.voice_user_daily_hears)} for uid, v in per_wallet.items()),
                    key=lambda w: -w["chars"]["used"],
                )[:30],
                "days": voice_days,
            },
        }

    return read


async def _spend(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    settings = ctx.settings
    body = await _read(ctx, _spend_rows(ctx))
    team = parse_allowed_wallets(settings.voice_wallets) if settings.voice_wallets.strip() else frozenset()
    body["voice"].update(
        on=settings.voice_on, configured=settings.voice_on and bool(settings.elevenlabs_api_key), team_only=bool(team), team_wallets=len(team),
        demo_on=settings.demo_voice, per_wallet_caps={"chars": settings.voice_user_daily_chars, "hears": settings.voice_user_daily_hears},
    )
    return {"ok": True, "as_of_ms": ctx.clock(), "model_configured": settings.llm_configured, **body}


@router.get("/ops/api/spend")
@onboarding._denied
async def ops_spend(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "spend", lambda: _spend(request)))


# ---------------------------------------------------------------------- 6. hourly rounds
def _rounds_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    settings = ctx.settings

    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        members = conn.execute(
            "SELECT count(*) AS joined, coalesce(sum(left_ms IS NULL), 0) AS active, coalesce(sum(left_ms IS NULL AND token_expires_ms > ?), 0) AS ready "
            "FROM round_members",
            (now,),
        ).fetchone()
        rounds = conn.execute(
            "SELECT id, opened_ms, mio_side, basis_pct, call_source, confidence, pick_mark, close_mark, winner FROM rounds ORDER BY id DESC LIMIT 24"
        ).fetchall()
        ids = [r["id"] for r in rounds]
        statuses: dict[int, dict[str, int]] = {}
        codes: dict[int, dict[str, int]] = {}
        sides: dict[int, dict[str, int]] = {}
        if ids:
            marks = ",".join("?" * len(ids))
            for r in conn.execute(f"SELECT round_id, status, count(*) AS n FROM round_picks WHERE round_id IN ({marks}) GROUP BY round_id, status", ids):
                statuses.setdefault(r["round_id"], {})[r["status"]] = r["n"]
            for r in conn.execute(
                f"SELECT round_id, code, count(*) AS n FROM round_picks WHERE round_id IN ({marks}) AND code IS NOT NULL GROUP BY round_id, code", ids
            ):
                codes.setdefault(r["round_id"], {})[r["code"]] = r["n"]
            for r in conn.execute(f"SELECT round_id, side, count(*) AS n FROM round_picks WHERE round_id IN ({marks}) GROUP BY round_id, side", ids):
                sides.setdefault(r["round_id"], {})[r["side"]] = r["n"]
        out = []
        for r in rounds:
            s = statuses.get(r["id"], {})
            picks = sum(s.values())
            out.append({
                "id": r["id"], "hour_ms": r["id"] * HOUR_MS, "mio_side": r["mio_side"], "basis_pct": _num(r["basis_pct"]), "call_source": r["call_source"],
                "confidence": r["confidence"], "pick_mark": _num(r["pick_mark"]), "close_mark": _num(r["close_mark"]), "winner": r["winner"],
                "picks": _cap(picks, settings.rounds_seats), "statuses": s, "codes": codes.get(r["id"], {}), "sides": sides.get(r["id"], {}),
                "filled": sum(s.get(k, 0) for k in FILLED), "missed": s.get("missed", 0), "refused": s.get("refused", 0), "not_filled": s.get("not_filled", 0),
                "open": s.get("entered", 0) + s.get("closing", 0) + s.get("entering", 0) + s.get("queued", 0),
            })
        wins = {"mio": 0, "lobi": 0, "draw": 0}
        for r in rounds:
            if r["winner"] in wins:
                wins[r["winner"]] += 1
        return {
            "members": {"joined": members["joined"], "ready": members["ready"], **_cap(members["active"], settings.rounds_max_members)},
            "rounds": out,
            "wins_last_24": wins,
            "totals_last_24": {k: sum(r[k] for r in out) for k in ("filled", "missed", "refused", "not_filled")} | {"picks": sum(r["picks"]["used"] for r in out)},
        }

    return read


async def _rounds(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    s = ctx.settings
    body = await _read(ctx, _rounds_rows(ctx))
    now = ctx.clock()
    return {
        "ok": True, "as_of_ms": now, "on": s.rounds_on, "seats": s.rounds_seats, "max_members": s.rounds_max_members, "talk": s.rounds_talk,
        "size_mult": float(min(s.rounds_size_mult, s.risk.max_leverage)), "stop_pct": float(s.rounds_stop_pct), "current_id": now // HOUR_MS, **body,
    }


@router.get("/ops/api/rounds")
@onboarding._denied
async def ops_rounds(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "rounds", lambda: _rounds(request)))


# ---------------------------------------------------------------------- 7. alerts and backups
def _alerts_rows(ctx: AppContext) -> Callable[[sqlite3.Connection, int], dict[str, Any]]:
    def read(conn: sqlite3.Connection, now: int) -> dict[str, Any]:
        week_from = _since_id(conn, "alerts", "created_ms", now - 7 * DAY_MS)
        recent = conn.execute(
            "SELECT id, level, kind, user_id, detail, created_ms, sent_ms FROM alerts WHERE id > ? ORDER BY id DESC LIMIT 60", (week_from,)
        ).fetchall()
        kinds = conn.execute(
            "SELECT kind, level, count(*) AS n, max(created_ms) AS last_ms FROM alerts WHERE id > ? AND created_ms >= ? GROUP BY kind, level ORDER BY last_ms DESC",
            (week_from, now - DAY_MS),
        ).fetchall()
        unsent = conn.execute("SELECT count(*) FROM alerts WHERE sent_ms IS NULL").fetchone()[0]
        return {
            "recent": [
                {"id": r["id"], "level": r["level"], "kind": r["kind"], "user_id": r["user_id"], "detail": (r["detail"] or "")[:200],
                 "created_ms": r["created_ms"], "sent_ms": r["sent_ms"], "meaning": alerts.MEANINGS.get(r["kind"], (None, None))[0],
                 "todo": alerts.MEANINGS.get(r["kind"], (None, None))[1]}
                for r in recent
            ],
            "last_24h": [dict(r) for r in kinds],
            "critical_24h": sum(r["n"] for r in kinds if r["level"] == "critical"),
            "unsent": unsent,
        }

    return read


def _db_size(ctx: AppContext) -> Optional[int]:
    path = _db_file(ctx)
    if path is None:
        return None
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += os.stat(path + suffix).st_size
        except OSError:
            pass
    return total


async def _alerts(request: Request) -> dict[str, Any]:
    ctx, service = _ctx(request), _service(request)
    settings = ctx.settings
    body = await _read(ctx, _alerts_rows(ctx))
    now = ctx.clock()
    stream = None
    status_of = getattr(service.chain, "stream_status", None)
    if settings.chain_stream and callable(status_of):
        status = status_of()
        if isinstance(status, dict):
            stream = {k: status.get(k) for k in ("wanted", "watching", "height", "quiet_ms", "healthy", "reconnects")}
    copy = None
    if settings.app_backup_dir:
        last = await asyncio.to_thread(backup.read_last, settings.app_backup_dir)
        if last is not None:
            age = now - last["finished_ms"]
            rows = last.get("rows") if isinstance(last.get("rows"), dict) else {}
            copy = {"file": _clip(last.get("file")), "bytes": last.get("bytes"), "raw_bytes": last.get("raw_bytes"), "finished_ms": last["finished_ms"],
                    "age_ms": age, "rows": {k: v for k, v in rows.items() if isinstance(v, int)},
                    "level": "red" if age >= APP_BACKUP_STALE_MS else "amber" if age >= 2 * HOUR_MS else "ok"}
    heartbeat = alerts.heartbeat_age_ms(ctx)
    return {
        "ok": True,
        "as_of_ms": now,
        "receivers": {"webhook": bool(settings.alert_webhook), "telegram": bool(settings.alert_telegram_chat and settings.telegram_bot_token)},
        "kill_switch": kill_switch_on(ctx.db),
        "heartbeat": {"age_ms": heartbeat, "level": "unknown" if heartbeat is None else "red" if heartbeat > alerts.HEARTBEAT_STALE_MS else "ok"},
        "chain": {"stream_on": settings.chain_stream, "stream": stream, "throttled_total": int(getattr(service.chain, "throttled_total", 0) or 0),
                  "rps": settings.chain_rps},
        "backup": {"configured": bool(settings.app_backup_dir), "last": copy, "stale_ms": APP_BACKUP_STALE_MS},
        "db_bytes": await asyncio.to_thread(_db_size, ctx),
        **body,
    }


@router.get("/ops/api/alerts")
@onboarding._denied
async def ops_alerts(request: Request) -> JSONResponse:
    _operator(request)
    return _json(await _cached(request, "alerts", lambda: _alerts(request)))


# One list for the page and the tests: every panel's address.
PANELS = ("users", "money", "agents", "server-key", "spend", "rounds", "alerts")
