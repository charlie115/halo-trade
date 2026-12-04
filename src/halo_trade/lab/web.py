"""The backtest lab's screens (docs/RUNBOOK.md 9f): the page at `/lab` and its JSON under `/lab/api`.

Who: only wallets on HALO_LAB_OPERATORS. They sign the same kind of EIP-4361 message the dashboard
uses (its own statement and request id, so no other signature opens the lab) and get a lab session,
which opens nothing else on this site; no dashboard session opens the lab.

What: results are read with the market database's read-only role. A study is queued, or asked to
stop, with `halo_lab_submit`, which can write nothing but a new study's kind, name and spec and a
study's status. Nothing here replays anything: the lab worker does the work, apart from the server.

The page never recomputes a result. It plays back what the worker saved: a run's trades, its
decisions and the price bars around them, a window at a time.
"""
# No `from __future__ import annotations`: the routes are wrapped by `onboarding._denied`, and FastAPI
# would read their request types in that module's namespace, where these models do not exist.
import logging
import secrets
import statistics
from datetime import datetime, timezone
from typing import Any, Optional

import psycopg
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import backtest, onboarding, strategies, tuning as tunings
from ..auth import RateLimiter
from ..chain.reference import symbol_for
from ..config import Settings
from ..context import AppContext
from . import runner

logger = logging.getLogger(__name__)
router = APIRouter()

SESSION_TTL_MS = 12 * 3_600_000
SESSIONS_PER_OPERATOR = 5  # tabs and devices; the oldest goes when a sixth signs in
START_PER_MIN = 10  # per client, before the operator check, so the list cannot be probed quickly
LAB_PER_MIN = 300  # per session: the replay screen pages bars and decisions as it plays
MAX_LIVE_STUDIES = 20  # queued or running at once
MAX_WINDOW_MS = {"15m": 35 * backtest.DAY_MS, "1h": 400 * backtest.DAY_MS, "1d": 4_000 * backtest.DAY_MS}
DECISION_WINDOW_MS = 35 * backtest.DAY_MS
MAX_TRADES = 50_000
DB_TIMEOUT_S = 5
BAR_VIEWS = {"15m": "market.candles_15m", "1h": "market.candles_1h", "1d": "market.candles_1d"}
PRICE_SOURCE = "binance-futures"  # what every backtest replays (backtest.History.source)

# The time a study takes, for the form's estimate. Measured on 2026-11-11 (L1, L2): seven years of
# history read in about 7 s, one seven-year replay on the shared features about 8.5 s, and a logged
# replay about twice that with its decisions written. The lab's own record replaces the run figure
# once it has one.
LOAD_S_PER_DAY = 0.004
RUN_S_PER_DAY = 0.0033
LOGGED_FACTOR = 2.0
WORKERS_ASSUMED = 10


# ---------------------------------------------------------------------- who may come in
def operators(settings: Settings) -> frozenset[str]:
    """The wallets on HALO_LAB_OPERATORS, lower-case. An entry that is not an 0x address is skipped."""
    found = set()
    for part in settings.lab_operators.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if onboarding._ETH_RE.fullmatch(part):
            found.add(part)
        else:
            logger.warning("HALO_LAB_OPERATORS has an entry that is not an 0x address; it is skipped")
    return frozenset(found)


def submit_configured(settings: Settings) -> bool:
    """A submit URL with a password in it. Compose always sets the URL, with an empty password
    until HALO_MARKETDB_LAB_SUBMIT_PASSWORD is in .env.marketdb."""
    url = settings.marketdb_lab_submit_url
    if not url:
        return False
    try:
        return bool(psycopg.conninfo.conninfo_to_dict(url).get("password"))
    except psycopg.ProgrammingError:
        return False


def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def _available(ctx: AppContext) -> None:
    if not operators(ctx.settings) or not ctx.settings.marketdb_read_url:
        raise onboarding._Deny(503, "LAB_OFF")


def _limiter(request: Request, name: str, limit: int) -> RateLimiter:
    limiter = getattr(request.app.state, name, None)
    if limiter is None:
        limiter = RateLimiter(limit=limit)
        setattr(request.app.state, name, limiter)
    return limiter


def session_operator(request: Request, limiter: str = "lab_rate_limiter", per_min: int = LAB_PER_MIN) -> str:
    """The address behind the request's operator session, or a 401. Checks the list again: a wallet
    taken off it is out at its next request, whatever its session says. The operations screens
    (ops_web.py) take the same session, with their own rate."""
    ctx = _ctx(request)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not 16 <= len(token) <= 128:
        raise onboarding._Deny(401, "LAB_SIGN_IN")
    now = ctx.clock()
    digest = onboarding._sha256(token)
    row = ctx.db.execute("SELECT eth_address, expires_ms FROM lab_sessions WHERE session_hash=?", (digest,)).fetchone()
    if row is None or row["expires_ms"] <= now or row["eth_address"] not in operators(ctx.settings):
        raise onboarding._Deny(401, "LAB_SIGN_IN")
    if not _limiter(request, limiter, per_min).allow(digest, now):
        raise onboarding._Deny(429, "RATE_LIMITED", limit=f"per_min={per_min}")
    return row["eth_address"]


def _operator(request: Request) -> str:
    _available(_ctx(request))
    return session_operator(request)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartIn(_Strict):
    eth_address: str = Field(max_length=42)

    @field_validator("eth_address")
    @classmethod
    def _addr(cls, value: str) -> str:
        return onboarding._check_eth(value)


class SpecIn(_Strict):
    spec: dict[str, Any]


NO_STORE = onboarding.NO_STORE


def _json(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=NO_STORE)


@router.get("/lab", include_in_schema=False)
async def lab_page(request: Request) -> Response:
    return onboarding.page_response(_ctx(request), "lab.html")


@router.post("/lab/api/start")
@onboarding._denied
async def lab_start(request: Request, body: StartIn) -> JSONResponse:
    _available(_ctx(request))
    return await sign_in_start(request, body)


async def sign_in_start(request: Request, body: StartIn) -> JSONResponse:
    """The message an operator signs. Refused for any other wallet before a challenge is stored.
    Shared with the operations screens: one sign-in, one kind of session."""
    ctx = _ctx(request)
    onboarding._network(ctx)
    now = ctx.clock()
    if not _limiter(request, "lab_start_rate_limiter", START_PER_MIN).allow(onboarding._client_key(request, ctx), now):
        raise onboarding._Deny(429, "RATE_LIMITED", limit=f"per_min={START_PER_MIN}")
    eth = body.eth_address
    if eth not in operators(ctx.settings):
        raise onboarding._Deny(403, "NOT_OPERATOR")
    inj = onboarding.eth_to_inj(eth)
    async with onboarding._write_tx(ctx) as db:
        db.execute("DELETE FROM onboard_challenges WHERE expires_ms<=?", (now,))
        row = db.execute("SELECT nonce, issued_ms, expires_ms FROM onboard_challenges WHERE inj_address=? AND action='lab'", (inj,)).fetchone()
        if row is not None:
            nonce, issued_ms, expires_ms = row["nonce"], row["issued_ms"], row["expires_ms"]
        else:
            nonce, issued_ms, expires_ms = secrets.token_hex(16), now, now + onboarding.NONCE_TTL_MS
            db.execute(
                "INSERT INTO onboard_challenges(inj_address,action,nonce,issued_ms,expires_ms) VALUES(?,?,?,?,?)", (inj, "lab", nonce, issued_ms, expires_ms)
            )
    message = onboarding.proof_message(ctx, "lab", eth, nonce, issued_ms, expires_ms)
    return _json({"ok": True, "message": message, "expires_ms": expires_ms})


@router.post("/lab/api/login")
@onboarding._denied
async def lab_login(request: Request, body: onboarding.ProofIn) -> JSONResponse:
    _available(_ctx(request))
    return await sign_in_login(request, body)


async def sign_in_login(request: Request, body: onboarding.ProofIn) -> JSONResponse:
    ctx = _ctx(request)
    onboarding._network(ctx)
    now = ctx.clock()
    eth = body.eth_address
    if eth not in operators(ctx.settings):
        raise onboarding._Deny(403, "NOT_OPERATOR")
    inj = onboarding.eth_to_inj(eth)
    session = secrets.token_urlsafe(32)
    expires_ms = now + SESSION_TTL_MS
    async with onboarding._write_tx(ctx) as db:
        onboarding._check_signature(ctx, "lab", eth, inj, body.signature, now)
        db.execute("DELETE FROM onboard_challenges WHERE inj_address=? AND action='lab'", (inj,))
        db.execute("DELETE FROM lab_sessions WHERE expires_ms<=?", (now,))
        db.execute(
            "DELETE FROM lab_sessions WHERE eth_address=? AND session_hash NOT IN "
            "(SELECT session_hash FROM lab_sessions WHERE eth_address=? ORDER BY expires_ms DESC LIMIT ?)",
            (eth, eth, SESSIONS_PER_OPERATOR - 1),
        )
        db.execute("INSERT INTO lab_sessions(session_hash,eth_address,expires_ms) VALUES(?,?,?)", (onboarding._sha256(session), eth, expires_ms))
    logger.info("lab: operator %s…%s signed in", eth[:6], eth[-4:])
    return _json({"ok": True, "session": session, "expires_ms": expires_ms, "eth_address": eth})


@router.post("/lab/api/logout")
@onboarding._denied
async def lab_logout(request: Request) -> JSONResponse:
    _operator(request)
    return await sign_out(request)


async def sign_out(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    token = request.headers.get("authorization", "").partition(" ")[2].strip()
    async with onboarding._write_tx(ctx) as db:
        db.execute("DELETE FROM lab_sessions WHERE session_hash=?", (onboarding._sha256(token),))
    return _json({"ok": True})


@router.get("/lab/api/me")
@onboarding._denied
async def lab_me(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    eth = _operator(request)
    return _json({"ok": True, "eth_address": eth, "submit": submit_configured(ctx.settings), "network": ctx.settings.network})


# ---------------------------------------------------------------------- the database
async def _connect(url: str) -> psycopg.AsyncConnection:
    try:
        return await psycopg.AsyncConnection.connect(url, autocommit=True, connect_timeout=DB_TIMEOUT_S, application_name="halo-lab-web")
    except psycopg.Error:
        raise onboarding._Deny(503, "LAB_DB_UNAVAILABLE") from None


async def _read(ctx: AppContext, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    conn = await _connect(ctx.settings.marketdb_read_url)
    try:
        async with conn:
            cursor = await conn.execute(query, params)
            return await cursor.fetchall()
    except psycopg.Error:
        logger.exception("lab: a read failed")
        raise onboarding._Deny(503, "LAB_DB_UNAVAILABLE") from None


async def _write(ctx: AppContext, query: str, params: tuple[Any, ...]) -> Optional[tuple[Any, ...]]:
    if not submit_configured(ctx.settings):
        raise onboarding._Deny(503, "LAB_SUBMIT_OFF")
    conn = await _connect(ctx.settings.marketdb_lab_submit_url)
    try:
        async with conn:
            cursor = await conn.execute(query, params)
            return await cursor.fetchone()
    except psycopg.Error:
        logger.exception("lab: a write failed")
        raise onboarding._Deny(503, "LAB_DB_UNAVAILABLE") from None


def _ms(value: Optional[datetime]) -> Optional[int]:
    return None if value is None else int(value.timestamp() * 1000)


def _window(request: Request, longest_ms: int) -> tuple[int, int]:
    try:
        start, end = int(request.query_params["from_ms"]), int(request.query_params["to_ms"])
    except (KeyError, ValueError):
        raise onboarding._Deny(400, "BAD_WINDOW", limit="from_ms and to_ms") from None
    if not 0 <= start < end or end - start > longest_ms:
        raise onboarding._Deny(400, "BAD_WINDOW", limit=f"at most {longest_ms // backtest.DAY_MS} days")
    return start, end


def _ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


# ---------------------------------------------------------------------- making a study
def _menus(settings: Settings) -> dict[str, Any]:
    presets = {}
    for preset_id, preset in strategies.PRESETS.items():
        options = tunings.options(preset_id, settings)
        presets[preset_id] = {
            "name": preset.name,
            "defaults": tunings.defaults(preset_id, settings),
            "options": options,
            # The grid a study gets when it names none (runner._grid).
            "grid": {key: options[key] for key in ("stop_atr", "take_profit_atr", "interval_s") if isinstance(options.get(key), list)},
        }
    return presets


async def _run_seconds_per_day(ctx: AppContext) -> float:
    """The lab's own figure: the middle of its recent replays' time per day of history."""
    rows = await _read(
        ctx,
        "SELECT seconds / GREATEST(1, EXTRACT(EPOCH FROM to_time - from_time) / 86400) FROM lab.runs "
        "WHERE seconds > 0 AND role <> 'replay' ORDER BY id DESC LIMIT 400",
    )
    values = [float(row[0]) for row in rows if row[0] is not None]
    return statistics.median(values) if len(values) >= 10 else RUN_S_PER_DAY


def estimate_seconds(spec: runner.Spec, runs: dict[str, int], run_s_per_day: float = RUN_S_PER_DAY, workers: int = WORKERS_ASSUMED) -> float:
    """Reading the history, then the replays in rounds of `workers`. Reused runs make it shorter."""
    days = (spec.end_ms - spec.start_ms) / backtest.DAY_MS
    load = days * LOAD_S_PER_DAY + 2
    if spec.kind == "replay":
        return round(load + days * run_s_per_day * LOGGED_FACTOR, 1)
    first = runs.get("candidate", 0) + runs.get("base", 0) + runs.get("offset", 0) + runs.get("costs", 0)
    rounds = -(-first // workers) + -(-runs.get("random", 0) // workers)
    return round(load + rounds * days * run_s_per_day, 1)


def _parse(ctx: AppContext, raw: dict[str, Any]) -> runner.Spec:
    try:
        return runner.parse_spec(raw, ctx.settings, ctx.clock())
    except runner.SpecError as error:
        raise onboarding._Deny(400, "BAD_SPEC", limit=str(error)[:300]) from None


@router.get("/lab/api/menus")
@onboarding._denied
async def lab_menus(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    now = ctx.clock()
    return _json({
        "ok": True,
        "presets": _menus(ctx.settings),
        "kinds": list(runner.KINDS),
        "markets": list(runner.MARKETS),
        "restarts": [None, *backtest.RESTARTS],
        "trails": list(runner.TRAILS),
        "symbols": list(runner.SYMBOLS),
        "fundings": list(runner.FUNDINGS),
        "rules": {name: {"defaults": defaults, "menus": runner.RULE_MENUS, "grid": runner.RULE_GRID, "interval_s": runner.RULE_INTERVAL_S}
                  for name, defaults in runner.RULES.items()},
        "first_day_ms": runner.FIRST_DAY_MS,
        "first_days_ms": {symbol: {"preset": runner.first_day_ms(symbol), **{name: runner.first_day_ms(symbol, {"name": name, **d}) for name, d in runner.RULES.items()}}
                          for symbol in runner.SYMBOLS},
        "last_hour_ms": now - now % backtest.HOUR_MS,
        "limits": {"candidates": runner.MAX_CANDIDATES, "grid_values": runner.MAX_GRID_VALUES, "seeds": [0, 200], "paths": [100, 100_000],
                   "train_months": [1, 36], "equity": ["10", "100000"], "live_studies": MAX_LIVE_STUDIES},
        "submit": submit_configured(ctx.settings),
    })


@router.post("/lab/api/plan")
@onboarding._denied
async def lab_plan(request: Request, body: SpecIn) -> JSONResponse:
    """What a spec would run and roughly how long it would take. Queues nothing."""
    ctx = _ctx(request)
    _operator(request)
    spec = _parse(ctx, body.spec)
    runs = runner.planned_runs(spec, ctx.settings)
    per_day = await _run_seconds_per_day(ctx)
    ahead = (await _read(ctx, "SELECT count(*) FROM lab.studies WHERE status IN ('queued', 'running', 'cancel')"))[0][0]
    return _json({"ok": True, "spec": spec.as_json(), "runs": runs, "total_runs": sum(runs.values()), "estimate_s": estimate_seconds(spec, runs, per_day),
                  "ahead": int(ahead)})


@router.post("/lab/api/studies")
@onboarding._denied
async def lab_submit(request: Request, body: SpecIn) -> JSONResponse:
    ctx = _ctx(request)
    eth = _operator(request)
    spec = _parse(ctx, body.spec)
    live = (await _read(ctx, "SELECT count(*) FROM lab.studies WHERE status IN ('queued', 'running', 'cancel')"))[0][0]
    if live >= MAX_LIVE_STUDIES:
        raise onboarding._Deny(429, "LAB_QUEUE_FULL", limit=f"live_studies={MAX_LIVE_STUDIES}")
    row = await _write(ctx, "INSERT INTO lab.studies (kind, name, spec) VALUES (%s, %s, %s) RETURNING id", (spec.kind, spec.name, Jsonb(spec.as_json())))
    study_id = int(row[0]) if row else 0
    logger.info("lab: study %d (%s %s) queued by %s…%s", study_id, spec.preset, spec.kind, eth[:6], eth[-4:])
    return _json({"ok": True, "id": study_id})


@router.post("/lab/api/studies/{study_id}/cancel")
@onboarding._denied
async def lab_cancel(request: Request, study_id: int) -> JSONResponse:
    """A queued study is cancelled at once; a running one when its worker next reports progress."""
    ctx = _ctx(request)
    _operator(request)
    row = await _write(
        ctx,
        "UPDATE lab.studies SET status = CASE status WHEN 'queued' THEN 'cancelled' ELSE 'cancel' END, "
        "finished_at = CASE status WHEN 'queued' THEN now() ELSE finished_at END "
        "WHERE id = %s AND status IN ('queued', 'running') RETURNING status",
        (study_id,),
    )
    return _json({"ok": True, "status": "not running" if row is None else row[0]})


# ---------------------------------------------------------------------- reading results
_STUDY_COLUMNS = ("id", "kind", "name", "status", "progress", "error", "engine", "data_version", "worker", "created_ms", "started_ms", "finished_ms")


def _study_row(row: tuple[Any, ...]) -> dict[str, Any]:
    out = dict(zip(_STUDY_COLUMNS, row[:12]))
    for key in ("created_ms", "started_ms", "finished_ms"):
        out[key] = _ms(out[key])
    return out


@router.get("/lab/api/studies")
@onboarding._denied
async def lab_studies(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    try:
        limit = max(1, min(200, int(request.query_params.get("limit", "50"))))
        before = int(request.query_params.get("before", str(2**62)))
    except ValueError:
        raise onboarding._Deny(400, "BAD_QUERY") from None
    rows = await _read(
        ctx,
        "SELECT id, kind, name, status, progress, left(error, 300), engine, data_version, worker, created_at, started_at, finished_at, "
        "spec->>'preset', (spec->>'start_ms')::bigint, (spec->>'end_ms')::bigint, spec->>'restart', spec->>'market', result->'verdict', "
        "(result->>'seconds')::float, result->'summary'->>'net_usd', "
        "(SELECT max((c->>'total')::float) FROM jsonb_array_elements(CASE WHEN jsonb_typeof(result->'candidates') = 'array' THEN result->'candidates' ELSE '[]' END) c), "
        "coalesce(spec->>'symbol', 'BTC'), spec->'rule' "
        "FROM lab.studies WHERE id < %s ORDER BY id DESC LIMIT %s",
        (before, limit),
    )
    studies = []
    for row in rows:
        item = _study_row(row)
        item.update(preset=row[12], start_ms=row[13], end_ms=row[14], restart=row[15], market=row[16], verdict=row[17], seconds=row[18],
                    net_usd=row[19], best_total=row[20], symbol=row[21], rule=row[22])
        studies.append(item)
    workers = await _read(ctx, "SELECT name, beat_at, study_id, detail FROM lab.workers ORDER BY name")
    now = ctx.clock()
    return _json({
        "ok": True,
        "studies": studies,
        "workers": [{"name": w[0], "beat_ms": _ms(w[1]), "study_id": w[2], "detail": w[3], "age_s": round((now - (_ms(w[1]) or 0)) / 1000)} for w in workers],
        "as_of_ms": now,
    })


@router.get("/lab/api/studies/{study_id}")
@onboarding._denied
async def lab_study(request: Request, study_id: int) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    rows = await _read(
        ctx,
        "SELECT id, kind, name, status, progress, error, engine, data_version, worker, created_at, started_at, finished_at, spec, result "
        "FROM lab.studies WHERE id = %s",
        (study_id,),
    )
    if not rows:
        raise onboarding._Deny(404, "NOT_FOUND")
    study = _study_row(rows[0])
    study.update(spec=rows[0][12], result=rows[0][13])
    runs = await _read(
        ctx,
        "SELECT r.id, r.role, r.label, r.tuning, r.options, r.summary, r.seconds, "
        "(SELECT count(*) FROM lab.trades t WHERE t.run_id = r.id), EXISTS (SELECT 1 FROM lab.decisions d WHERE d.run_id = r.id) "
        "FROM lab.runs r WHERE r.study_id = %s ORDER BY r.id",
        (study_id,),
    )
    study["runs"] = [
        {"id": r[0], "role": r[1], "label": r[2], "tuning": r[3], "options": r[4], "summary": r[5], "seconds": r[6], "trades_kept": r[7], "logged": r[8]}
        for r in runs
    ]
    return _json({"ok": True, "study": study})


@router.get("/lab/api/runs/{run_id}")
@onboarding._denied
async def lab_run(request: Request, run_id: int) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    rows = await _read(
        ctx,
        "SELECT r.id, r.study_id, r.role, r.label, r.preset, r.tuning, r.options, r.from_time, r.to_time, r.summary, r.segments, r.curve, r.seconds, "
        "s.kind, s.name, s.spec->>'market', s.spec->>'equity', s.spec->>'restart', s.data_version, "
        "(SELECT count(*) FROM lab.trades t WHERE t.run_id = r.id), "
        "(SELECT min(t) FROM lab.decisions d WHERE d.run_id = r.id), (SELECT max(t) FROM lab.decisions d WHERE d.run_id = r.id), "
        "coalesce(s.spec->>'symbol', 'BTC'), s.spec->'rule' "
        "FROM lab.runs r JOIN lab.studies s ON s.id = r.study_id WHERE r.id = %s",
        (run_id,),
    )
    if not rows:
        raise onboarding._Deny(404, "NOT_FOUND")
    r = rows[0]
    return _json({"ok": True, "run": {
        "id": r[0], "study_id": r[1], "role": r[2], "label": r[3], "preset": r[4], "tuning": r[5], "options": r[6], "from_ms": _ms(r[7]), "to_ms": _ms(r[8]),
        "summary": r[9], "segments": r[10], "curve": r[11], "seconds": r[12], "study_kind": r[13], "study_name": r[14], "market": r[15], "equity": r[16],
        "restart": r[17], "data_version": r[18], "trades_kept": r[19], "first_decision_ms": _ms(r[20]), "last_decision_ms": _ms(r[21]),
        "symbol": r[22], "rule": r[23],
    }})


@router.get("/lab/api/runs/{run_id}/trades")
@onboarding._denied
async def lab_trades(request: Request, run_id: int) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    rows = await _read(ctx, "SELECT trade FROM lab.trades WHERE run_id = %s ORDER BY n LIMIT %s", (run_id, MAX_TRADES))
    return _json({"ok": True, "trades": [row[0] for row in rows]})


@router.get("/lab/api/runs/{run_id}/decisions")
@onboarding._denied
async def lab_decisions(request: Request, run_id: int) -> JSONResponse:
    ctx = _ctx(request)
    _operator(request)
    start, end = _window(request, DECISION_WINDOW_MS)
    rows = await _read(ctx, "SELECT decision FROM lab.decisions WHERE run_id = %s AND t >= %s AND t < %s ORDER BY t", (run_id, _ts(start), _ts(end)))
    return _json({"ok": True, "from_ms": start, "to_ms": end, "decisions": [row[0] for row in rows]})


@router.get("/lab/api/bars")
@onboarding._denied
async def lab_bars(request: Request) -> JSONResponse:
    """The prices the replays read (Binance futures), in the length asked, inside one window, for the
    main market or the one named (`symbol`, e.g. ETH)."""
    ctx = _ctx(request)
    _operator(request)
    length = request.query_params.get("length", "15m")
    if length not in BAR_VIEWS:
        raise onboarding._Deny(400, "BAD_QUERY", limit=f"length is one of {sorted(BAR_VIEWS)}")
    coin = request.query_params.get("symbol")
    if coin is not None and coin not in runner.SYMBOLS:
        raise onboarding._Deny(400, "BAD_QUERY", limit=f"symbol is one of {list(runner.SYMBOLS)}")
    start, end = _window(request, MAX_WINDOW_MS[length])
    symbol = symbol_for(f"{coin}/USDC PERP" if coin else ctx.settings.market_ticker)
    rows = await _read(
        ctx,
        f"SELECT open_time, open, high, low, close FROM {BAR_VIEWS[length]} WHERE source = %s AND symbol = %s AND open_time >= %s AND open_time < %s ORDER BY open_time",
        (PRICE_SOURCE, symbol, _ts(start), _ts(end)),
    )
    bars = [[_ms(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4])] for row in rows]
    return _json({"ok": True, "length": length, "from_ms": start, "to_ms": end, "bars": bars})


@router.get("/lab/api/shadow")
@onboarding._denied
async def lab_shadow(request: Request) -> JSONResponse:
    """The shadow book (lab/shadow.py): each coin as its newest decision left it, the closed trades,
    the basket decision by decision, and what Injective's books cost against what the book assumes."""
    from . import shadow

    ctx = _ctx(request)
    _operator(request)
    name = request.query_params.get("book", shadow.BOOK_NAME)
    if name not in shadow.BOOK_NAMES:
        raise onboarding._Deny(400, "BAD_QUERY", limit=f"book is one of {list(shadow.BOOK_NAMES)}")
    listed = [{"name": rule.name, "rule": rule.config()["rule"]} for rule in shadow.BOOKS]
    books = await _read(ctx, shadow.SUMMARY_SQL["book"], (name,))
    if not books:
        return _json({"ok": True, "book": None, "books": listed, "name": name})
    book_id, name, start_ms, config, created = books[0]
    latest = await _read(ctx, shadow.SUMMARY_SQL["latest"], (book_id,))
    trades = await _read(ctx, shadow.SUMMARY_SQL["trades"], (book_id,))
    curve = await _read(ctx, shadow.SUMMARY_SQL["curve"], (book_id,))
    costs = await _read(ctx, shadow.SUMMARY_SQL["costs"])
    num = lambda value: None if value is None else float(value)  # noqa: E731
    return _json({
        "ok": True,
        "books": listed,
        "name": name,
        "book": {"name": name, "start_ms": int(start_ms), "config": config, "created_ms": _ms(created)},
        "coins": [
            {"coin": r[0], "decided_ms": _ms(r[1]), "computed_ms": _ms(r[2]), "net_usd": num(r[3]), "open_usd": num(r[4]), "position": r[5], "trades": r[6],
             "signal": r[7], "data": r[8]}
            for r in latest
        ],
        "trades": [
            {"coin": r[0], "opened_ms": int(r[1]), "closed_ms": int(r[2]), "side": r[3], "entry": num(r[4]), "exit": num(r[5]), "reason": r[6], "pnl_usd": num(r[7]),
             "r": r[8], "first_seen_ms": _ms(r[9])}
            for r in trades
        ],
        "curve": [[_ms(r[0]), num(r[1]), int(r[2])] for r in curve],
        "costs": [{"coin": r[0], "reads": int(r[1]), "spread_bps": num(r[2]), "cost_1k_bps": num(r[3]), "cost_10k_bps": num(r[4]), "last_ms": _ms(r[5])} for r in costs],
    })


@router.get("/lab/api/events")
@onboarding._denied
async def lab_events(request: Request) -> JSONResponse:
    """Fed decisions inside a window: the replay marks them."""
    ctx = _ctx(request)
    _operator(request)
    start, end = _window(request, MAX_WINDOW_MS["1d"])
    rows = await _read(
        ctx, "SELECT scheduled_at FROM market.events WHERE kind = 'fomc_decision' AND scheduled_at >= %s AND scheduled_at < %s ORDER BY scheduled_at",
        (_ts(start), _ts(end)),
    )
    return _json({"ok": True, "fomc": [_ms(row[0]) for row in rows]})
