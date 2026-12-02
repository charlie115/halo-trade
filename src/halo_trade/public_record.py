"""A wallet's record, readable by anyone once its owner says so.

`/record/<address>` is a page that reads a wallet's receipts from here and its fills from Injective,
holds one against the other, and works every figure out in the browser (`web/src/record.js`). This
module serves that page and the receipts exactly as they are stored (`receipts.py`). It computes no
result: nothing a visitor reads there about profit or loss is this server's word.

A record is private until its owner publishes it (`POST /onboard/record/publish`, with their
session) and private again when they turn it off. Publishing shows every receipt the wallet has,
from the first, with each decision's reason and the settings it ran under. There is no publishing a
part: a record cannot be trimmed to its better stretch. A private record and a wallet that does not
exist get the same answer.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import receipts
from .chain.base import ChainUnavailable
from .context import AppContext
from .contracts import ErrorCode
from .limits import rejected
from .onboarding import (
    NO_STORE,
    PublishIn,
    _check_eth,
    _client_key,
    _ctx,
    _denied,
    _Deny,
    _limiter,
    _network,
    _session_user,
    _write_tx,
    eth_to_inj,
    page_response,
)

router = APIRouter()

PUBLISH_PER_MIN = 10  # per session
READS_PER_MIN = 120  # per client: a long record is read 500 receipts at a time
SEALS_MAX = 2000  # the newest transactions that carried a receipt
CACHE = {"Cache-Control": "public, max-age=15"}


def path_of(eth_address: str) -> str:
    return f"/record/{eth_address.lower()}"


def is_public(ctx: AppContext, user_id: int) -> bool:
    row = ctx.db.execute("SELECT record_public_ms FROM users WHERE id=?", (user_id,)).fetchone()
    return row is not None and row["record_public_ms"] is not None


@router.post("/onboard/record/publish")
@_denied
async def publish(request: Request, body: PublishIn) -> JSONResponse:
    """The owner opens the wallet's record to anyone with its address, or closes it again."""
    ctx = _ctx(request)
    user = _session_user(request, body, "record_publish_rate_limiter", PUBLISH_PER_MIN)
    now = ctx.clock()
    async with _write_tx(ctx) as db:
        if body.public:
            db.execute("UPDATE users SET record_public_ms=COALESCE(record_public_ms, ?) WHERE id=?", (now, user.id))
        else:
            db.execute("UPDATE users SET record_public_ms=NULL WHERE id=?", (user.id,))
    return JSONResponse({"ok": True, "public": body.public, "path": path_of(body.eth_address)}, headers=NO_STORE)


def _published(request: Request, address: str) -> Any:
    """The wallet's row when its record is public. Everything else is one and the same refusal."""
    ctx = _ctx(request)
    _network(ctx)
    if not _limiter(request, "record_read_rate_limiter", READS_PER_MIN).allow(_client_key(request, ctx), ctx.clock()):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={READS_PER_MIN}")
    try:
        inj = eth_to_inj(_check_eth(address))
    except ValueError:
        raise _Deny(404, "NOT_PUBLIC") from None
    row = ctx.db.execute("SELECT * FROM users WHERE inj_address=? AND record_public_ms IS NOT NULL", (inj,)).fetchone()
    if row is None:
        raise _Deny(404, "NOT_PUBLIC")
    return row


@router.get("/record/{address}/about.json")
@_denied
async def about(request: Request, address: str) -> JSONResponse:
    """Whose record this is and where a reader finds the chain's side of it: the subaccount, the
    market, Injective's own endpoints, and the transactions whose memo carried a receipt."""
    ctx = _ctx(request)
    user = _published(request, address)
    info = _network(ctx)
    try:
        market = await ctx.chain.market()
    except ChainUnavailable:
        raise _Deny(503, "CHAIN_UNAVAILABLE") from None
    newest = receipts.head(ctx.db, user["id"])
    seals = ctx.db.execute(
        "SELECT tx_hash, height, updated_ms, receipt_seq FROM txs WHERE user_id=? AND status='ok' AND receipt_seq IS NOT NULL ORDER BY id DESC LIMIT ?",
        (user["id"], SEALS_MAX),
    ).fetchall()
    body = {
        "ok": True,
        "eth_address": user["eth_address"],
        "inj_address": user["inj_address"],
        "subaccount": user["subaccount_id"],
        "network": ctx.settings.network,
        "market": market.ticker,
        "market_id": market.market_id,
        "quote_decimals": market.quote_decimals,
        "published_ms": user["record_public_ms"],
        "prefix": receipts.MEMO_PREFIX,
        "head": None if newest is None else {"seq": newest[0], "hash": newest[1]},
        "page": receipts.CHAIN_MAX,
        "seals": [{"seq": int(row["receipt_seq"]), "tx_hash": row["tx_hash"], "height": row["height"], "at_ms": int(row["updated_ms"])} for row in reversed(seals)],
        "explorer_tx": info["explorer_tx"],
        "explorer_api": info["explorer_api"],
        "trades_api": info["trades_api"],
        "lcd": info["lcd"],
    }
    return JSONResponse(body, headers=CACHE)


@router.get("/record/{address}/receipts.json")
@_denied
async def chain(request: Request, address: str, from_seq: int = 1) -> JSONResponse:
    """The wallet's receipts from `from_seq`, oldest first, at most `receipts.CHAIN_MAX`, each with the
    exact text its hash is of. `next_seq` is where the next read starts, or null at the end."""
    ctx = _ctx(request)
    user = _published(request, address)
    if from_seq < 1:
        raise _Deny(400, "BAD_RANGE")
    rows = receipts.chain(ctx.db, user["id"], from_seq, from_seq + receipts.CHAIN_MAX - 1)
    newest = receipts.head(ctx.db, user["id"])
    last = rows[-1]["seq"] if rows else None
    more = newest is not None and last is not None and last < newest[0]
    return JSONResponse({"ok": True, "receipts": rows, "next_seq": last + 1 if more else None}, headers=CACHE)


@router.get("/record/{address}", include_in_schema=False)
async def record_page(request: Request, address: str) -> Response:
    """The page itself, whatever the address: it asks for the record and says so when there is none to show."""
    return page_response(_ctx(request), "record.html")
