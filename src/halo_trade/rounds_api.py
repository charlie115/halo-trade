"""The hourly rounds' routes (docs/ROUNDS.md): the round now, join with a signature, pick, my picks, leave.

No `from __future__ import annotations` here: the routes are wrapped by `onboarding._denied`, and
FastAPI reads a wrapped route's string annotations against the wrapper's module, where these models do not live.

`/rounds/now` is public. Joining needs the wallet's signature of the `rounds` statement and gives a
token good for a day; picking, reading one's own picks and leaving need that token, which can do
nothing else: it opens the round's fixed position in the wallet's own account, never more.
"""

from decimal import Decimal
from typing import Any, Literal, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator

from . import rounds
from .contracts import ErrorCode
from .limits import rejected
from .onboarding import (
    NO_STORE,
    ProofIn,
    _balance_error,
    _check_eth,
    _check_signature,
    _client_key,
    _ctx,
    _Deny,
    _denied,
    _limiter,
    _network,
    _slots_used,
    _Strict,
    _wallet,
    _write_tx,
    eth_to_inj,
    invited,
    subaccount_id,
    voice_allowed,
)

router = APIRouter()

NOW_PER_MIN = 120  # per client: a page polls every few seconds
MEMBER_PER_MIN = 60  # per wallet, picks and reads together
RECENT = 12


class TokenIn(_Strict):
    eth_address: str = Field(max_length=42)
    token: str = Field(min_length=16, max_length=128)

    @field_validator("eth_address")
    @classmethod
    def _addr(cls, value: str) -> str:
        return _check_eth(value)


class PickIn(TokenIn):
    round_id: int
    side: Literal["long", "short"]


def _round_out(found: rounds.Round, db: Any, settings: Any, now: int) -> dict[str, Any]:
    start = found.starts_ms
    picks = rounds.pick_counts(db, found.id)
    return {
        "id": found.id,
        "starts_ms": start,
        "picks_close_ms": start + rounds.PICK_MS,
        "close_ms": start + rounds.CLOSE_AT_MS,
        "ends_ms": start + rounds.HOUR_MS,
        "phase": rounds.phase(now) if rounds.hour_of(now) == found.id else "done",
        "mio_side": found.mio_side,
        "lobi_side": found.lobi_side,
        "basis_pct": str(found.basis_pct),
        "open_mark": None if found.open_mark is None else str(found.open_mark),
        "pick_mark": None if found.pick_mark is None else str(found.pick_mark),
        "close_mark": None if found.close_mark is None else str(found.close_mark),
        "winner": found.winner,
        "picks": picks,
        "seats_left": max(0, settings.rounds_seats - sum(picks.values())),
        # How Mio's side was set: 'ai' (her own call, with her confidence 1-5) or 'rule' (the last hour's move).
        "call": {"source": found.call_source, "confidence": found.confidence},
        "lines": [line.out() for line in rounds.lines_of(db, found.id)],
    }


@router.get("/rounds/board")
@_denied
async def rounds_board(request: Request) -> JSONResponse:
    """Battle Mio's two tables: who beat her most, and who won most riding with her. Wallets shortened."""
    ctx = _ctx(request)
    if not _limiter(request, "rounds_board_limiter", NOW_PER_MIN).allow(_client_key(request, ctx), ctx.clock()):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={NOW_PER_MIN}")
    return JSONResponse({"ok": True, **rounds.leaderboard(ctx.db)}, headers=NO_STORE)


@router.get("/rounds/now")
@_denied
async def rounds_now(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    now = ctx.clock()
    if not _limiter(request, "rounds_now_limiter", NOW_PER_MIN).allow(_client_key(request, ctx), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={NOW_PER_MIN}")
    settings = ctx.settings
    if not settings.rounds_on:
        return JSONResponse({"ok": True, "on": False, "now_ms": now}, headers=NO_STORE)
    hour = rounds.hour_of(now)
    current = rounds.get_round(ctx.db, hour)
    following = rounds.next_round_hour(now, settings)
    recent = rounds.recent_rounds(ctx.db, hour, RECENT)
    body = {
        "ok": True,
        "on": True,
        "now_ms": now,
        "round": None if current is None else _round_out(current, ctx.db, settings, now),
        # A round is meant to open this hour and still can: the page says it is opening.
        "due_now": rounds.round_due(hour, settings) and rounds.phase(now) == "picking",
        "next_starts_ms": None if following is None else following * rounds.HOUR_MS,
        "recent": [
            {
                "id": r.id, "starts_ms": r.starts_ms, "mio_side": r.mio_side, "winner": r.winner, "call_source": r.call_source,
                "move_pct": None if r.pick_mark is None or r.close_mark is None or r.pick_mark == 0 else str(((r.close_mark - r.pick_mark) / r.pick_mark * 100).quantize(Decimal("0.01"))),
            }
            for r in recent
        ],
        "tally": rounds.tally(ctx.db),
        "record": rounds.mio_record(ctx.db),
        # Whether the page can offer to say the lines aloud (`POST /rounds/voice`), and whether to anyone:
        # with HALO_VOICE_WALLETS set, only to a wallet on it (its status says `voice`).
        "voice": bool(settings.voice_on and settings.elevenlabs_api_key and settings.rounds_voice_daily_chars > 0),
        "voice_open": voice_allowed(ctx, None),
    }
    return JSONResponse(body, headers=NO_STORE)


@router.post("/rounds/join")
@_denied
async def rounds_join(request: Request, body: ProofIn) -> JSONResponse:
    """Refusals that need no signature come first, so they cannot spend the single-use challenge."""
    ctx = _ctx(request)
    _network(ctx)
    settings = ctx.settings
    if not settings.rounds_on:
        raise _Deny(409, "ROUNDS_OFF")
    eth = body.eth_address
    inj = eth_to_inj(eth)
    if not invited(ctx, inj):
        raise _Deny(403, "NOT_INVITED")
    prior = _wallet(ctx.db, inj)
    if prior is None or prior["status"] == "revoked":
        raise _Deny(404, "USER_NOT_FOUND")
    _check_signature(ctx, "rounds", eth, inj, body.signature, ctx.clock())
    sub = subaccount_id(eth)
    grant = await ctx.chain.check_grant(inj, sub)
    if not grant.ok:
        raise _Deny(403, "GRANT_MISSING", missing=list(grant.missing))
    account = await ctx.chain.account(inj, sub)
    been = rounds.member(ctx.db, prior["id"]) is not None
    denial = _balance_error(ctx, account.equity, running=bool(prior["has_run"]) or been)
    if denial is not None:
        raise denial
    now = ctx.clock()
    async with _write_tx(ctx) as db:
        _check_signature(ctx, "rounds", eth, inj, body.signature, now)
        db.execute("DELETE FROM onboard_challenges WHERE inj_address=? AND action='rounds'", (inj,))
        wallet = _wallet(db, inj)
        if wallet is None or wallet["status"] == "revoked":
            raise _Deny(404, "USER_NOT_FOUND")
        current = rounds.member(db, wallet["id"])
        if current is None or not current.active:
            if rounds.active_members(db) >= settings.rounds_max_members:
                raise _Deny(409, "ROUNDS_FULL", limit=f"ROUNDS_MAX_MEMBERS={settings.rounds_max_members}")
            if _slots_used(ctx, db, now, exclude_user=wallet["id"]) >= settings.max_users:
                raise _Deny(409, "USERS_FULL", limit=f"MAX_USERS={settings.max_users}")
        token, expires = rounds.join(db, wallet["id"], now)
    return JSONResponse({"ok": True, "token": token, "expires_ms": expires}, headers=NO_STORE)


def _member(request: Request, body: TokenIn, *, active: bool) -> tuple[Any, int, rounds.Member]:
    ctx = _ctx(request)
    now = ctx.clock()
    inj = eth_to_inj(body.eth_address)
    wallet = _wallet(ctx.db, inj)
    found = None if wallet is None else rounds.member_by_token(ctx.db, wallet["id"], body.token, now)
    if wallet is None or found is None:
        raise _Deny(401, "ROUNDS_TOKEN_REQUIRED")
    if not _limiter(request, "rounds_member_limiter", MEMBER_PER_MIN).allow(f"u{wallet['id']}", now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={MEMBER_PER_MIN}")
    if active and not found.active:
        raise _Deny(409, "NOT_JOINED")
    return ctx, wallet["id"], found


@router.post("/rounds/pick")
@_denied
async def rounds_pick(request: Request, body: PickIn) -> JSONResponse:
    ctx, user_id, _ = _member(request, body, active=True)
    _network(ctx)
    async with _write_tx(ctx) as db:
        now = ctx.clock()
        try:
            rounds.add_pick(db, ctx.settings, user_id, body.side, body.round_id, now)
        except rounds.PickRefused as refused:
            raise _Deny(409, refused.code, limit=refused.limit) from None
    return JSONResponse({"ok": True, "round_id": body.round_id, "side": body.side, "status": "queued"}, headers=NO_STORE)


@router.post("/rounds/me")
@_denied
async def rounds_me(request: Request, body: TokenIn) -> JSONResponse:
    """The wallet's membership and its latest picks with what each trade did. The open position's
    unrealized result is the newest read the server already holds, never a read of its own."""
    ctx, user_id, found = _member(request, body, active=False)
    service = request.app.state.service
    picks = rounds.picks_of(ctx.db, user_id, RECENT)
    held = service.recent_account(user_id, 60_000)
    position: Optional[dict[str, Any]] = None
    if held is not None and held[1].position is not None:
        pos = held[1].position
        position = {"side": pos.side.value, "quantity": str(pos.quantity), "entry_price": str(pos.entry_price), "unrealized_pnl_usd": str(pos.unrealized_pnl), "as_of_ms": held[0]}
    finished = [p for p in picks if p.status == "closed" and p.pnl_usd is not None]
    return JSONResponse(
        {
            "ok": True,
            "member": {"joined_ms": found.joined_ms, "token_expires_ms": found.token_expires_ms, "active": found.active},
            "picks": [p.out() for p in picks],
            "position": position,
            "totals": {  # over the picks listed
                "rounds": len(finished),
                "wins": sum(1 for p in finished if Decimal(p.pnl_usd) > 0),
                "pnl_usd": str(sum((Decimal(p.pnl_usd) for p in finished), Decimal(0))),
            },
            # Battle Mio: the wallet's whole record against her, and each listed pick's outcome.
            "battle": rounds.battle_record(ctx.db, user_id),
            "battles": {str(p.round_id): p.battle() for p in picks},
        },
        headers=NO_STORE,
    )


@router.post("/rounds/leave")
@_denied
async def rounds_leave(request: Request, body: TokenIn) -> JSONResponse:
    ctx, user_id, _ = _member(request, body, active=False)
    async with _write_tx(ctx) as db:
        rounds.leave(db, user_id, ctx.clock())
    return JSONResponse({"ok": True, "active": False}, headers=NO_STORE)
