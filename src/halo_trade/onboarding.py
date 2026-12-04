"""Wallet onboarding: `/onboard/*`, the onboarding page and its assets.

The flow, enforced here and never trusted from the page:

1. `POST /onboard/start` issues a server nonce and the exact EIP-4361 (Sign-In with Ethereum)
   text the wallet must sign. The domain line lets the wallet check it against the site it is on.
2. `POST /onboard/verify` checks the signature over that text and returns a short-lived session
   secret. Only the caller who produced the signature ever holds it.
3. The page deposits USDC and signs the AuthZ grant on chain (the server never sees a key).
4. `POST /onboard/complete` needs the session, re-checks grant and balance on chain, and records
   the wallet as `paused`: created off. The session stays valid for the rest of the page.
5. `POST /onboard/resume` starts the hosted agent, on a fresh signature, with a preset. `pause` and
   `revoke` stop it. Stopping never closes a position; `POST /onboard/agent/close` does that.

Challenges live in `onboard_challenges`, one per (address, action), so starting one action never
disturbs another. Verified sessions live apart in `onboard_sessions`, so `start` cannot touch one,
whoever calls it. Every proof is single-use. `POST /onboard/start` is per-client rate limited, but
wallets already in `users` skip both that limit and the challenge cap, so they can always revoke.
"""
from __future__ import annotations

import asyncio
import dataclasses
import functools
import gzip
import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional
from urllib.parse import urlsplit

import bech32
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import to_checksum_address
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.requests import HTTPConnection

from . import backtest, guidance, manifest as manifests, plugin, receipts, runs, tuning as tunings
from .account_view import result_r, unrealized_r
from .auth import RateLimiter
from .chain.base import Account as ChainAccount, ChainUnavailable, OrderKind, Position, Side
from .chain.shared import SharedValue
from .context import AppContext
from .contracts import CloseIn, ErrorCode
from .limits import MARKET_MAX_AGE_MS, ApiError, is_transfer, rejected
from .live import LiveClosed, LiveHub, Viewer, candle_row, default_upstreams
from .service import TERMINAL_STAGES, Service, User, _live_order, window_of
from .startup import parse_allowed_wallets, parse_trusted_proxies, site_host
from .strategies import PRESET_EXITS, PRESETS

logger = logging.getLogger(__name__)

router = APIRouter()

SUBACCOUNT_NONCE = 1
NONCE_TTL_MS = 5 * 60 * 1000
SESSION_TTL_MS = 30 * 60 * 1000
MAX_PENDING_NONCES = 5000  # cap on live challenges, and on live sessions. Wallets in `users` are exempt.
START_PER_MIN = 30  # per client, only for addresses not yet in `users`
STATUS_PER_MIN = 60  # per session
STATUS_CACHE_MS = 10_000  # per address
AGENT_PER_MIN = 30  # per session
AGENT_CLOSE_PER_MIN = 30  # per session, its own bucket so polling can never use up a close
CHAT_PER_MIN = 12  # per session; the day's messages and the model budget are counted by the engine
CHAT_MAX_CHARS = 2000  # one chat message; the engine cuts its own input at the same length
CHAT_HISTORY_PER_MIN = 30  # per session
AGENT_DECISIONS = 100  # of the 96 a day at the default interval, enough to reach the last trade
RECEIPTS_PER_MIN = 30  # per session: each Verify reads one stretch of the chain
AGENT_TRADES = 20
CLOSE_LOG_GRACE_MS = 60_000  # a close request is logged just after the close it asked for lands
HISTORY_MIN_MS = 3_600_000  # a line drawn from less than this says nothing
HISTORY_MIN_POINTS = 12
HISTORY_BUCKETS = 60  # keeps a low and a high from each, so thinning cannot hide a drop
CANDLES_PER_MIN = 60  # per client
BACKTEST_PER_MIN = 6  # per client; a replay costs a second of CPU and the history reads below
BACKTEST_RESULT_MS = 10 * 60_000  # one answer per settings, period and size for this long
BACKTEST_HISTORY_MS = 10 * 60_000  # the market history is read again at most this often
BACKTEST_EQUITY = (Decimal(50), Decimal(400))  # the start size a replay may use, in USDC
BACKTEST_RESULTS_KEPT = 64
BACKTEST_REPLAY_LEAD_MS = 48 * 3_600_000  # hourly bars sent before the period, so its replay starts with context
CANDLES_CACHE_MS = 30_000  # one chain read per this and candle length, however many pages are polling
# The candle lengths the chart offers: how long one is, and how many are sent.
CANDLE_LENGTHS: dict[str, tuple[int, int]] = {
    "1m": (60_000, 720),  # twelve hours
    "5m": (300_000, 576),  # two days
    "15m": (900_000, 480),  # five days
    "1h": (3_600_000, 500),  # three weeks
    "4h": (14_400_000, 500),  # twelve weeks
    "1d": (86_400_000, 365),  # a year
}
CANDLE_LENGTH_DEFAULT = "1h"
# The page's chart can also show Injective's own candles. Empty is the server's usual source.
CANDLE_SOURCE_INJECTIVE = "injective"
CANDLE_SOURCES = ("", CANDLE_SOURCE_INJECTIVE)
# `/onboard/live`: the chart's newest bar, pushed. Limits on open sockets live with the hub (live.py).
LIVE_MESSAGE_BYTES = 256  # one watch message from the page is under 80
CLOSE_POLICY = 1008  # a foreign origin, a bad message, no watch in time, or the network turned off
CLOSE_TRY_LATER = 1013  # over the per-client or the total limit of open sockets
CLOSE_GOING_AWAY = 1001  # the server is shutting down
AGENT_LESSONS = 5
UNCLAIMED_SLOT_MS = 24 * 3600 * 1000  # a wallet that never started its agent holds a slot this long
ACTIONS = ("onboard", "pause", "resume", "revoke", "telegram", "rounds")
# Fills users.token_hash: the agent API stays in the code but no route issues a token. Lookups
# compare against 64-hex sha256 digests, which can never equal a value with this prefix.
PENDING_TOKEN_PREFIX = "pending:"

NO_STORE = {"Cache-Control": "no-store"}

STATIC_DIR = Path(__file__).resolve().parent / "static"

_ETH_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_SIG_RE = re.compile(r"0x[0-9a-fA-F]{130}")

Action = Literal["onboard", "pause", "resume", "revoke", "telegram", "rounds"]

_GRANT_PERMITS = {
    "/injective.exchange.v2.MsgCreateDerivativeMarketOrder": "Place market, stop and take-profit orders",
    "/injective.exchange.v2.MsgCancelDerivativeOrder": "Cancel orders",
}

# One line each, printable ASCII only: this becomes the EIP-4361 statement, which a wallet parses.
_ACTION_TEXT = {
    "onboard": "Sign in to halo-trade on Injective {network}. Signing proves this wallet is yours. It costs no gas. Only sign this on this site.",
    "pause": (
        "Stop the halo-trade AI agent for this wallet on Injective {network}. Any open position stays open with its stop. "
        "It costs no gas. Only sign this on this site."
    ),
    "resume": (
        "Start the halo-trade AI agent for this wallet on Injective {network}, using the {preset} strategy on {market}. "
        "Settings: {settings}. It can open and close positions in your trading subaccount and cannot withdraw. "
        "You can lose your whole deposit. "
        "It costs no gas. Only sign this on this site."
    ),
    "revoke": (
        "Revoke halo-trade access for this wallet on Injective {network}. The AI agent stops. The on-chain grant remains until "
        "you remove it, and any open position stays open. It costs no gas. Only sign this on this site."
    ),
    "telegram": (
        "Connect a Telegram chat to the halo-trade AI agent for this wallet on Injective {network}. That chat can see this "
        "wallet's agent, stop it and close its position. It costs no gas. Only sign this on this site."
    ),
    # Hourly rounds (rounds.py): the size and stop are the server's, stated here so the owner signs them.
    "rounds": (
        "Join the halo-trade hourly rounds for this wallet on Injective {network}. Each time you pick long or short, "
        "the server opens a {market} position of {size} times your balance with a stop {stop} away and closes it at "
        "minute 50 of the hour. It cannot withdraw. You can lose your whole deposit. It costs no gas. Only sign this on this site."
    ),
}

# Signed only by the lab's operators (lab/web.py, ops_web.py), never through /onboard/start: not an `Action`.
_ACTION_TEXT["lab"] = (
    "Sign in to the halo-trade backtest lab and operations screens on Injective {network}. They read past prices and "
    "the service's state, and can queue research; they cannot trade or move funds. It costs no gas. Only sign this on this site."
)

TELEGRAM_DISCONNECTED = "This chat is now disconnected from its wallet. You will get no more messages about it here."

# chain_id / evm_chain_id match the SDK defaults for MetaMask signing on each network.
NETWORKS: dict[str, dict[str, Any]] = {
    "testnet": {
        "chain_id": "injective-888",
        "evm_chain_id": 11155111,
        "explorer_tx": "https://testnet.explorer.injective.network/transaction/",
        # The explorer's API keeps every transaction; a public node keeps about the last day.
        "explorer_api": "https://testnet.sentry.exchange.grpc-web.injective.network/api/explorer/v1",
        # Every fill of a subaccount, with the client order id of its order: a record page reads it itself.
        "trades_api": "https://testnet.sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v2/trades",
        "lcd": "https://testnet.sentry.lcd.injective.network",  # a node's own copy of a transaction, seconds before the explorer has it
        "connect_hosts": (
            "https://testnet.sentry.lcd.injective.network",
            "https://testnet.sentry.tm.injective.network",
            "https://testnet.sentry.chain.grpc-web.injective.network",
            "https://testnet.sentry.exchange.grpc-web.injective.network",
        ),
    },
    "mainnet": {
        "chain_id": "injective-1",
        "evm_chain_id": 1,
        "explorer_tx": "https://explorer.injective.network/transaction/",
        "explorer_api": "https://sentry.exchange.grpc-web.injective.network/api/explorer/v1",
        "trades_api": "https://sentry.exchange.grpc-web.injective.network/api/exchange/derivative/v2/trades",
        "lcd": "https://sentry.lcd.injective.network",
        "connect_hosts": (
            "https://sentry.lcd.injective.network",
            "https://sentry.tm.injective.network",
            "https://sentry.chain.grpc-web.injective.network",
            "https://sentry.exchange.grpc-web.injective.network",
        ),
    },
}


class _Deny(Exception):
    def __init__(self, status: int, code: str, limit: Optional[str] = None, **extra: Any) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.limit = limit
        self.extra = extra


def _denied(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Turns denials and chain transport errors into a code-only JSON body."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except _Deny as deny:
            body = {"ok": False, "code": deny.code, "limit": deny.limit, **deny.extra}
            return JSONResponse(body, status_code=deny.status)
        except ApiError as error:
            return JSONResponse(error.out.model_dump(mode="json"), status_code=error.status)
        except ChainUnavailable:
            return JSONResponse({"ok": False, "code": "CHAIN_UNAVAILABLE", "limit": None}, status_code=503)

    return wrapper


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StartIn(_Strict):
    eth_address: str = Field(max_length=42)
    action: Action = "onboard"
    preset: Optional[str] = Field(default=None, max_length=32)  # `resume` only, and required there
    tuning: Optional[dict[str, Any]] = None  # `resume` only: the wallet's settings for the preset, checked in tuning.py

    @field_validator("eth_address")
    @classmethod
    def _addr(cls, value: str) -> str:
        return _check_eth(value)


class ProofIn(_Strict):
    eth_address: str = Field(max_length=42)
    signature: str = Field(max_length=132)

    @field_validator("eth_address")
    @classmethod
    def _addr(cls, value: str) -> str:
        return _check_eth(value)

    @field_validator("signature")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _SIG_RE.fullmatch(value):
            raise ValueError("signature format")
        return value


class SessionIn(_Strict):
    eth_address: str = Field(max_length=42)
    session: str = Field(min_length=16, max_length=128)

    @field_validator("eth_address")
    @classmethod
    def _addr(cls, value: str) -> str:
        return _check_eth(value)


class ChatIn(SessionIn):
    text: str = Field(min_length=1, max_length=CHAT_MAX_CHARS)


class ResumeIn(ProofIn):
    preset: str = Field(max_length=32)
    tuning: Optional[dict[str, Any]] = None  # must be what `start` was given: the signed text states it


def _check_eth(value: str) -> str:
    if not _ETH_RE.fullmatch(value):
        raise ValueError("eth_address format")
    return value.lower()


def eth_to_inj(eth_address: str) -> str:
    """Injective accounts share the EVM address bytes; only the encoding differs."""
    data = bytes.fromhex(eth_address[2:])
    words = bech32.convertbits(data, 8, 5)
    return bech32.bech32_encode("inj", words)


@functools.lru_cache(maxsize=4)
def _invited_set(allowed_wallets: str) -> frozenset[str]:
    return frozenset(eth_to_inj(wallet) for wallet in parse_allowed_wallets(allowed_wallets))


def invited(ctx: AppContext, inj: str) -> bool:
    """Whether this wallet may join and start an agent (HALO_ALLOWED_WALLETS). Stopping, closing and
    revoking never ask: a wallet taken off the list keeps every way out."""
    allowed = _invited_set(ctx.settings.allowed_wallets)
    return not allowed or inj in allowed


def voice_allowed(ctx: AppContext, inj: Optional[str]) -> bool:
    """Whether this wallet may hear and speak with the agents (HALO_VOICE_WALLETS). With no list every
    owner may; with one, only the wallets on it, and never someone who is not signed in."""
    listed = _invited_set(ctx.settings.voice_wallets)
    return not listed or (inj is not None and inj in listed)


def subaccount_id(eth_address: str) -> str:
    """The dedicated trading subaccount, always nonce 1, never the default subaccount."""
    return f"0x{eth_address[2:].lower()}{SUBACCOUNT_NONCE:024x}"


def _agent_available(ctx: AppContext) -> bool:
    """An agent needs a model to ask and the engine that asks it. Without either, a wallet can still
    connect, read its account and revoke, and nothing is decided for it."""
    return ctx.llm is not None and plugin.engine() is not None


def _ctx(request: HTTPConnection) -> AppContext:
    return request.app.state.ctx


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@functools.lru_cache(maxsize=8)
def _trusted_proxies(value: str) -> tuple[Any, ...]:
    return parse_trusted_proxies(value)


def _client_ip(request: HTTPConnection, ctx: AppContext) -> str:
    """The client's address. `X-Forwarded-For` counts only when the peer is a configured proxy."""
    peer = request.client.host if request.client else "unknown"
    proxies = _trusted_proxies(ctx.settings.trusted_proxy)
    if not proxies or not _in_networks(peer, proxies):
        return peer
    hops = [hop.strip() for header in request.headers.getlist("x-forwarded-for") for hop in header.split(",")]
    for hop in reversed([hop for hop in hops if hop]):
        if not _in_networks(hop, proxies):
            return hop
    return peer


def _in_networks(address: str, networks: tuple[Any, ...]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip in network for network in networks)


def _client_key(request: HTTPConnection, ctx: AppContext) -> str:
    """Rate-limit bucket for a client (a request or a WebSocket). An IPv6 client gets one /64, the unit one subscriber holds."""
    address = _client_ip(request, ctx)
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)


def _network(ctx: AppContext) -> dict[str, Any]:
    info = NETWORKS.get(ctx.settings.network)
    if info is None or (ctx.settings.network == "mainnet" and not ctx.settings.allow_mainnet):
        raise _Deny(503, "NETWORK_DISABLED", limit=f"network={ctx.settings.network}")
    return info


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _chosen_tuning(ctx: AppContext, action: str, preset: Optional[str], raw: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The complete settings a `resume` asks for, or None for every other action. Only `resume` may carry any."""
    if action != "resume":
        if raw is not None:
            raise _Deny(400, "BAD_TUNING")
        return None
    if preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    try:
        return tunings.normalize(preset, raw, ctx.settings)
    except tunings.TuningError as error:
        raise _Deny(400, "BAD_TUNING", limit=str(error)) from None


def proof_message(
    ctx: AppContext, action: str, eth: str, nonce: str, issued_ms: int, expires_ms: int,
    preset: Optional[str] = None, tuning: Optional[dict[str, Any]] = None,
) -> str:
    """The exact EIP-4361 text signed with personal_sign, so the wallet can check the domain itself.

    The address must be EIP-55 and every field below in this order, or wallets reject the format.
    The preset and every setting are in the text, so a signature only ever starts the strategy its
    owner read. `tuning` is a complete object from `tunings.normalize`; None reads as the preset as designed.
    """
    network = NETWORKS[ctx.settings.network]
    base_url = ctx.settings.public_base_url
    chosen = ""
    if preset:
        chosen = tunings.summary(preset, tuning or tunings.defaults(preset, ctx.settings))
    statement = _ACTION_TEXT[action].format(
        network=ctx.settings.network, preset=PRESETS[preset].name if preset else "", market=ctx.settings.market_ticker, settings=chosen,
        size=rounds_size_text(ctx.settings), stop=rounds_stop_text(ctx.settings),
    )
    return (
        f"{site_host(base_url)} wants you to sign in with your Ethereum account:\n"
        f"{to_checksum_address(eth)}\n\n"
        f"{statement}\n\n"
        f"URI: {base_url}\n"
        "Version: 1\n"
        f"Chain ID: {network['evm_chain_id']}\n"
        f"Nonce: {nonce}\n"
        f"Issued At: {_iso(issued_ms)}\n"
        f"Expiration Time: {_iso(expires_ms)}\n"
        f"Request ID: {action}"
    )


def rounds_size_text(settings: Any) -> str:
    """The round's multiple of the balance as signed: never above the leverage cap."""
    return format(min(settings.rounds_size_mult, settings.risk.max_leverage).normalize(), "f")


def rounds_stop_text(settings: Any) -> str:
    return format((settings.rounds_stop_pct * 100).normalize(), "f") + "%"


def _recovered(message: str, signature: str) -> Optional[str]:
    try:
        return Account.recover_message(encode_defunct(text=message), signature=signature).lower()
    except Exception:
        return None


@asynccontextmanager
async def _write_tx(ctx: AppContext):
    async with ctx.db_lock:
        ctx.db.execute("BEGIN IMMEDIATE")
        try:
            yield ctx.db
        except BaseException:
            ctx.db.execute("ROLLBACK")
            raise
        ctx.db.execute("COMMIT")


def _slots_used(ctx: AppContext, db: Any, now: int, exclude_user: Optional[int] = None) -> int:
    """Slots actually held: a wallet that started its agent or joined the hourly rounds and still shows
    the minimum deposit, or one that finished `/onboard/complete` less than 24 h ago. Dust cannot sit on a slot for long."""
    floor = ctx.settings.risk.min_deposit_usd
    cutoff = now - UNCLAIMED_SLOT_MS
    used = 0
    for row in db.execute(
        "SELECT u.created_ms, (s.user_id IS NOT NULL OR EXISTS (SELECT 1 FROM round_members m WHERE m.user_id=u.id AND m.left_ms IS NULL)) AS started, "
        "(SELECT equity FROM equity_snapshots e WHERE e.user_id=u.id ORDER BY ts_ms DESC LIMIT 1) AS equity "
        "FROM users u LEFT JOIN strategies s ON s.user_id=u.id WHERE u.status IN ('active','paused') AND u.id IS NOT ?",
        (exclude_user,),
    ):
        funded = row["equity"] is not None and Decimal(row["equity"]) >= floor
        if (row["started"] and funded) or row["created_ms"] > cutoff:
            used += 1
    return used


PER_WALLET_MEMORY_TABLES = ("trade_cases",)


def release_telegram_link(db: Any, user_id: int, now: int) -> None:
    """Forget what the chat lane holds for this wallet, inside the caller's transaction, and tell the
    chat that held the link. Nothing a chat typed or saved may reach whoever connects next."""
    link = db.execute("SELECT chat_id FROM telegram_links WHERE user_id=?", (user_id,)).fetchone()
    for table in ("telegram_links", "telegram_link_codes", "chat_memory", "chat_turns", "chat_events"):
        db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
    db.execute("DELETE FROM telegram_outbox WHERE user_id=? AND sent_ms IS NULL AND kind<>'disconnected'", (user_id,))
    if link is not None:
        db.execute(
            "INSERT INTO telegram_outbox(user_id,kind,text,chat_id,created_ms) VALUES(?,'disconnected',?,?,?)",
            (user_id, TELEGRAM_DISCONNECTED, link["chat_id"], now),
        )


def _user_status(db: Any, inj: str) -> Optional[str]:
    row = db.execute("SELECT status FROM users WHERE inj_address=?", (inj,)).fetchone()
    return row["status"] if row else None


def _grant_details(ctx: AppContext) -> tuple[str, list[dict[str, Any]], int]:
    """Grantee address, the grant list for the page, and the grant lifetime in seconds.

    The list itself lives in `chain/grants.py`, the source of truth `check_grant` enforces.
    """
    from .chain import grants  # Lazy: this pulls in the Injective SDK, unused in mock mode.

    # InjectiveChain exposes grantee_address; MockChain calls the same address its signer.
    grantee = getattr(ctx.chain, "grantee_address", None) or getattr(ctx.chain, "signer", None)
    if not grantee:
        raise _Deny(503, "GRANTEE_UNAVAILABLE")
    grant_list = [
        {
            "authz_type_url": spec.authz_type_url,
            "msg_type_url": spec.msg_type_url,
            "permits": _GRANT_PERMITS.get(spec.msg_type_url, spec.msg_type_url),
        }
        for spec in grants.REQUIRED_GRANTS
    ]
    return grantee, grant_list, grants.DEFAULT_GRANT_TTL_S


def _pending_token_hash() -> str:
    return PENDING_TOKEN_PREFIX + secrets.token_hex(32)


@router.get("/onboard/market-readiness")
@_denied
async def market_readiness(request: Request) -> dict[str, Any]:
    """Public order-book context only. An individual order still passes every entry check."""
    ctx = _ctx(request)
    _network(ctx)
    state = request.app.state
    if not hasattr(state, "readiness_cache"):
        state.readiness_cache = SharedValue(10_000, ctx.clock)

    async def read() -> tuple[str, int]:
        try:
            async with asyncio.timeout(5):
                market, book = await asyncio.gather(ctx.chain.market(), ctx.chain.snapshot())
        except (TimeoutError, ChainUnavailable):
            return "unknown", 0
        if book.mark_price <= 0:
            return "unknown", 0
        depth = min(book.bid_depth_usd, book.ask_depth_usd)
        thin = depth <= 0 or depth < market.min_notional
        return ("thin" if thin else "two_sided"), book.as_of_ms

    status, at = await state.readiness_cache.get(read)
    remaining = MARKET_MAX_AGE_MS - (ctx.clock() - at)
    if not at or not 0 < remaining <= MARKET_MAX_AGE_MS:
        status, remaining = "unknown", 0
    return {"ok": True, "book": status, "valid_for_ms": remaining}


@router.get("/onboard/config")
@_denied
async def onboard_config(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    info = _network(ctx)
    market = await ctx.chain.market()
    grantee, grant_list, grant_ttl_s = _grant_details(ctx)
    used = _slots_used(ctx, ctx.db, ctx.clock())
    return {
        "ok": True,
        "network": ctx.settings.network,
        "chain_id": info["chain_id"],
        "evm_chain_id": info["evm_chain_id"],
        "market": {
            "ticker": market.ticker,
            "market_id": market.market_id,
            "quote_denom": market.quote_denom,
            "quote_decimals": 6,
        },
        "grantee": grantee,
        "grants": grant_list,
        "grant_ttl_seconds": grant_ttl_s,
        "subaccount_nonce": SUBACCOUNT_NONCE,
        "public_host": site_host(ctx.settings.public_base_url),
        "min_deposit_usd": str(ctx.settings.risk.min_deposit_usd),
        "max_deposit_usd": str(ctx.settings.risk.max_deposit_usd),
        "invite_only": bool(ctx.settings.allowed_wallets.strip()),
        # Who pays the fee of the owner's own transactions (gas.py): the grantee, or None when the owner's INJ does.
        "fee_payer": grantee if ctx.settings.pay_user_gas else None,
        "max_users": ctx.settings.max_users,
        "slots_left": max(0, ctx.settings.max_users - used),
        "presets": [
            {
                "id": preset.id, "name": preset.name, "summary": preset.summary, **PRESET_EXITS.get(preset.id, {}),
                # What a wallet may change before it signs, and what it gets when it changes nothing.
                "tuning": {"defaults": tunings.defaults(preset.id, ctx.settings), "options": tunings.options(preset.id, ctx.settings)},
            }
            for preset in PRESETS.values()
        ],
        "plan": {
            "decision_interval_s": ctx.settings.decision_interval_s,
            "risk_per_trade": str(ctx.settings.risk.risk_per_trade),
            "daily_loss": str(ctx.settings.risk.daily_loss),
            # How far the account may fall from its high before the agent stops: shown, not chosen.
            "max_drawdown": str(ctx.settings.risk.max_drawdown),
            "max_leverage": str(ctx.settings.risk.max_leverage),
            # Checks sat out after a losing exit: 0 is none, and the page then says nothing of a rest.
            "cooldown_windows": ctx.settings.risk.cooldown_windows,
        },
        "agent_available": _agent_available(ctx),
        "telegram_bot": ctx.settings.telegram_bot_username if ctx.settings.telegram_configured else None,
        # The chat acts at once and unsigned (HALO_CHAT_ACTS): the page says so and refreshes after it.
        "chat_acts": ctx.settings.chat_acts,
        # USDC can be brought from another chain in the deposit step (bridge.py).
        "bridge": ctx.settings.bridge_on,
        # A wallet app can be connected through Reown's AppKit: the project's public id, or None.
        "reown_project_id": ctx.settings.reown_project_id or None,
        # Whether a computer may sign with Bitget Wallet's browser extension (config.wallet_extension).
        "wallet_extension": ctx.settings.wallet_extension,
        # Hourly rounds (rounds.py): whether they run, and the size and stop the join signature states.
        "rounds": {
            "on": ctx.settings.rounds_on,
            "size_mult": rounds_size_text(ctx.settings),
            "stop_pct": str(ctx.settings.rounds_stop_pct),
            "daily_loss": str(ctx.settings.rounds_daily_loss),
        },
    }


def _limiter(request: Request, name: str, limit: int) -> RateLimiter:
    """A rate limiter living on the app, created on first use."""
    state = request.app.state
    limiter = getattr(state, name, None)
    if limiter is None:
        limiter = RateLimiter(limit=limit)
        setattr(state, name, limiter)
    return limiter


def _intent_open(db: Any, inj: str) -> bool:
    """From our own rows, because `/onboard/start` is public and must not cost a chain read."""
    marks = ",".join("?" for _ in TERMINAL_STAGES)
    row = db.execute(
        f"SELECT 1 FROM intents i JOIN users u ON u.id=i.user_id WHERE u.inj_address=? AND i.stage NOT IN ({marks}) LIMIT 1",
        (inj, *TERMINAL_STAGES),
    ).fetchone()
    return row is not None


@router.post("/onboard/start")
@_denied
async def onboard_start(request: Request, body: StartIn) -> dict[str, Any]:
    ctx = _ctx(request)
    _network(ctx)
    bad_preset = body.preset not in PRESETS if body.action == "resume" else body.preset is not None
    if bad_preset:
        raise _Deny(400, "BAD_PRESET")
    chosen = _chosen_tuning(ctx, body.action, body.preset, body.tuning)
    now = ctx.clock()
    eth = body.eth_address
    inj = eth_to_inj(eth)
    known = _user_status(ctx.db, inj) is not None
    if not invited(ctx, inj) and (body.action in ("resume", "rounds") or (body.action == "onboard" and not known)):
        raise _Deny(403, "NOT_INVITED")
    if not known and not _limiter(request, "start_rate_limiter", START_PER_MIN).allow(_client_key(request, ctx), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={START_PER_MIN}")
    async with _write_tx(ctx) as db:
        db.execute("DELETE FROM onboard_challenges WHERE expires_ms<=?", (now,))
        row = db.execute(
            "SELECT nonce, issued_ms, expires_ms FROM onboard_challenges WHERE inj_address=? AND action=?",
            (inj, body.action),
        ).fetchone()
        if row is not None:
            # Replaying the same pending challenge lets a page reload or a stranger's start() not
            # invalidate the signature request the real wallet owner is about to approve.
            nonce, issued_ms, expires_ms = row["nonce"], row["issued_ms"], row["expires_ms"]
        else:
            if not known:
                pending = db.execute("SELECT COUNT(*) FROM onboard_challenges").fetchone()[0]
                if pending >= MAX_PENDING_NONCES:
                    raise _Deny(429, "TOO_MANY_PENDING", limit=f"MAX_PENDING={MAX_PENDING_NONCES}")
            nonce = secrets.token_hex(16)
            issued_ms, expires_ms = now, now + NONCE_TTL_MS
            db.execute(
                "INSERT INTO onboard_challenges(inj_address,action,nonce,issued_ms,expires_ms) VALUES(?,?,?,?,?)",
                (inj, body.action, nonce, issued_ms, expires_ms),
            )
    return {
        "ok": True,
        "action": body.action,
        "eth_address": eth,
        "inj_address": inj,
        "subaccount_id": subaccount_id(eth),
        "nonce": nonce,
        "expires_ms": expires_ms,
        "message": proof_message(ctx, body.action, eth, nonce, issued_ms, expires_ms, body.preset, chosen),
        **({"tuning": chosen} if chosen is not None else {}),  # complete and canonical: what `resume` must send back
        **({"position_open": _intent_open(ctx.db, inj)} if body.action == "revoke" else {}),
    }


def _load_challenge(ctx: AppContext, inj: str, action: str, now: int) -> tuple[str, int, int]:
    row = ctx.db.execute(
        "SELECT nonce, issued_ms, expires_ms FROM onboard_challenges WHERE inj_address=? AND action=?",
        (inj, action),
    ).fetchone()
    if row is None or row["expires_ms"] <= now:
        raise _Deny(401, "NONCE_INVALID")
    return row["nonce"], row["issued_ms"], row["expires_ms"]


def _check_signature(
    ctx: AppContext, action: str, eth: str, inj: str, signature: str, now: int, *,
    preset: Optional[str] = None, tuning: Optional[dict[str, Any]] = None,
) -> None:
    nonce, issued_ms, expires_ms = _load_challenge(ctx, inj, action, now)
    message = proof_message(ctx, action, eth, nonce, issued_ms, expires_ms, preset, tuning)
    recovered = _recovered(message, signature)
    if recovered is None or not hmac.compare_digest(recovered, eth):
        raise _Deny(401, "BAD_SIGNATURE")


class VerifyIn(ProofIn):
    # The wallet app the page signed in with, as it says of itself: "bitget-extension", "bitget-app",
    # or a wallet app's own name over WalletConnect. Kept as a record only (`wallet_apps`).
    wallet_app: Optional[str] = Field(default=None, max_length=40)

    @field_validator("wallet_app")
    @classmethod
    def _app(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = re.sub(r"[^a-z0-9 ._-]", "", value.strip().lower())[:40]
        return cleaned or None


@router.post("/onboard/verify")
@_denied
async def onboard_verify(request: Request, body: VerifyIn) -> JSONResponse:
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    eth = body.eth_address
    inj = eth_to_inj(eth)
    async with _write_tx(ctx) as db:
        _check_signature(ctx, "onboard", eth, inj, body.signature, now)
        status = _user_status(db, inj)
        if status is None and not invited(ctx, inj):
            raise _Deny(403, "NOT_INVITED")
        db.execute("DELETE FROM onboard_sessions WHERE expires_ms<=?", (now,))
        if status is None:
            live = db.execute("SELECT COUNT(*) FROM onboard_sessions").fetchone()[0]
            if live >= MAX_PENDING_NONCES:
                raise _Deny(429, "TOO_MANY_PENDING", limit=f"MAX_PENDING={MAX_PENDING_NONCES}")
        session = secrets.token_urlsafe(32)
        expires_ms = now + SESSION_TTL_MS
        db.execute("DELETE FROM onboard_challenges WHERE inj_address=? AND action='onboard'", (inj,))
        db.execute(
            "INSERT INTO onboard_sessions(inj_address,session_hash,expires_ms) VALUES(?,?,?) "
            "ON CONFLICT(inj_address) DO UPDATE SET session_hash=excluded.session_hash, expires_ms=excluded.expires_ms",
            (inj, _sha256(session), expires_ms),
        )
        if body.wallet_app:
            db.execute(
                "INSERT INTO wallet_apps(inj_address,app,first_ms,last_ms) VALUES(?,?,?,?) "
                "ON CONFLICT(inj_address,app) DO UPDATE SET last_ms=excluded.last_ms, sign_ins=sign_ins+1",
                (inj, body.wallet_app, now, now),
            )
    return JSONResponse(
        {
            "ok": True,
            "session": session,
            "expires_ms": expires_ms,
            "inj_address": inj,
            "subaccount_id": subaccount_id(eth),
            "user_status": status,
        },
        headers=NO_STORE,
    )


def _require_session(ctx: AppContext, inj: str, session: str, now: int) -> None:
    row = ctx.db.execute("SELECT session_hash, expires_ms FROM onboard_sessions WHERE inj_address=?", (inj,)).fetchone()
    if row is None or row["expires_ms"] <= now or not hmac.compare_digest(row["session_hash"], _sha256(session)):
        raise _Deny(401, "SESSION_REQUIRED")


@dataclass
class _ChainStatus:
    expires_ms: int
    grant: Any
    account: Any


async def _chain_status(request: Request, ctx: AppContext, inj: str, sub: str, now: int) -> _ChainStatus:
    """Grant and balance for one address, from chain at most once per `STATUS_CACHE_MS`."""
    state = request.app.state
    cache: Optional[dict[str, _ChainStatus]] = getattr(state, "status_cache", None)
    if cache is None:
        cache = state.status_cache = {}
    cached = cache.get(inj)
    if cached is not None and cached.expires_ms > now:
        return cached
    entry = _ChainStatus(now + STATUS_CACHE_MS, await ctx.chain.check_grant(inj, sub), await ctx.chain.account(inj, sub))
    for key in [key for key, value in cache.items() if value.expires_ms <= now]:
        del cache[key]  # Expired entries go, so only recently verified addresses are ever held.
    cache[inj] = entry
    return entry


@router.post("/onboard/status")
@_denied
async def onboard_status(request: Request, body: SessionIn) -> dict[str, Any]:
    ctx = _ctx(request)
    _network(ctx)
    eth = body.eth_address
    inj = eth_to_inj(eth)
    sub = subaccount_id(eth)
    now = ctx.clock()
    _require_session(ctx, inj, body.session, now)
    if not _limiter(request, "status_rate_limiter", STATUS_PER_MIN).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={STATUS_PER_MIN}")
    status = await _chain_status(request, ctx, inj, sub, now)
    grant = status.grant
    account = status.account
    return {
        "ok": True,
        "inj_address": inj,
        "subaccount_id": sub,
        "user_status": _user_status(ctx.db, inj),
        "grant_ok": grant.ok,
        "grant_missing": list(grant.missing),
        "grant_expires_ms": grant.expires_ms,
        "balance_usd": str(account.equity),
        "available_usd": str(account.available),
        # Whether this wallet gets the agents' voice (HALO_VOICE_WALLETS): the page hides it otherwise.
        "voice": voice_allowed(ctx, inj),
        "min_deposit_usd": str(ctx.settings.risk.min_deposit_usd),
        "max_deposit_usd": str(ctx.settings.risk.max_deposit_usd),
    }


def _balance_error(ctx: AppContext, equity: Decimal, *, running: bool = False) -> Optional[_Deny]:
    """`running`: the deposit ceiling holds until a wallet has run once. After that, profit can
    carry it past the ceiling, and the limit on running equity is the cap every entry is checked against."""
    risk = ctx.settings.risk
    if equity <= 0:
        return _Deny(409, "BALANCE_EMPTY")
    if equity < risk.min_deposit_usd:
        return _Deny(409, "BELOW_MIN_DEPOSIT", limit=f"MIN_DEPOSIT_USD={risk.min_deposit_usd}", balance_usd=str(equity))
    if running:
        if equity > risk.max_equity_usd:
            return _Deny(409, "OVER_CAP", limit=f"MAX_EQUITY_USD={risk.max_equity_usd}", balance_usd=str(equity))
    elif equity > risk.max_deposit_usd:
        return _Deny(409, "OVER_MAX_DEPOSIT", limit=f"MAX_DEPOSIT_USD={risk.max_deposit_usd}", balance_usd=str(equity))
    return None


def _wallet(db: Any, inj: str) -> Optional[Any]:
    return db.execute(
        "SELECT u.id, u.status, u.created_ms, s.user_id IS NOT NULL AS started, "
        "EXISTS (SELECT 1 FROM strategy_runs r WHERE r.user_id=u.id) AS has_run "
        "FROM users u LEFT JOIN strategies s ON s.user_id=u.id WHERE u.inj_address=?",
        (inj,),
    ).fetchone()


@router.post("/onboard/complete")
@_denied
async def onboard_complete(request: Request, body: SessionIn) -> JSONResponse:
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    eth = body.eth_address
    inj = eth_to_inj(eth)
    sub = subaccount_id(eth)
    _require_session(ctx, inj, body.session, now)

    prior = _wallet(ctx.db, inj)
    existing = prior["status"] if prior is not None else None
    lapsed = prior is not None and existing != "revoked" and not prior["started"] and prior["created_ms"] <= now - UNCLAIMED_SLOT_MS
    account = None
    if existing in (None, "revoked") and not invited(ctx, inj):
        raise _Deny(403, "NOT_INVITED")
    if existing in (None, "revoked") or lapsed:
        # A new wallet, a returning wallet that revoked, or one that never started within 24 h:
        # all must prove grant and deposit again.
        grant = await ctx.chain.check_grant(inj, sub)
        if not grant.ok:
            raise _Deny(403, "GRANT_MISSING", missing=list(grant.missing))
        account = await ctx.chain.account(inj, sub)
        denial = _balance_error(ctx, account.equity)
        if denial is not None:
            raise denial

    now = ctx.clock()
    async with _write_tx(ctx) as db:
        # Re-check inside the transaction so concurrent completes cannot both proceed.
        _require_session(ctx, inj, body.session, now)
        status = _user_status(db, inj)
        if status != existing:
            # The grant/balance decision above no longer describes this wallet.
            raise _Deny(409, "BAD_STATE", limit=f"status={status}")
        if account is not None and _slots_used(ctx, db, now) >= ctx.settings.max_users:
            raise _Deny(409, "USERS_FULL", limit=f"MAX_USERS={ctx.settings.max_users}")
        if status is None:
            status = "paused"
            user_id = db.execute(
                "INSERT INTO users(inj_address,eth_address,subaccount_id,status,token_hash,"
                "grant_checked_ms,created_ms) VALUES(?,?,?,'paused',?,?,?)",
                (inj, eth, sub, _pending_token_hash(), now, now),
            ).lastrowid
        else:
            user_id = prior["id"]
            if status == "revoked":
                status = "paused"
                db.execute(
                    "UPDATE users SET status='paused', token_hash=?, grant_checked_ms=?, created_ms=? WHERE id=?",
                    (_pending_token_hash(), now, now, user_id),
                )
            elif lapsed:
                db.execute("UPDATE users SET created_ms=? WHERE id=?", (now, user_id))  # a fresh 24 h on the slot
        if account is not None:
            # First snapshot of this onboarding: this is what total deposits are counted from.
            db.execute(
                "INSERT OR IGNORE INTO equity_snapshots(user_id,ts_ms,equity,flat) VALUES(?,?,?,1)",
                (user_id, now, str(account.equity)),
            )
    return JSONResponse({"ok": True, "status": status, "inj_address": inj, "subaccount_id": sub}, headers=NO_STORE)


async def _read_end_equity(ctx: AppContext, inj: str, sub: str, run_id: Optional[int]) -> Optional[ChainAccount]:
    """Done after the status change, so a stop takes effect even while the chain cannot be read."""
    try:
        account = await ctx.chain.account(inj, sub)
    except ChainUnavailable:
        return None
    if run_id is not None:
        async with _write_tx(ctx) as db:
            db.execute("UPDATE strategy_runs SET end_equity=? WHERE id=?", (str(account.equity), run_id))
    return account


Verify = Callable[[Any, int], None]


def _signed(ctx: AppContext, body: ProofIn, action: str) -> tuple[str, Verify]:
    """The wallet's address, and the check of its signature for `action` that runs inside the write
    and spends the challenge it signed."""
    eth = body.eth_address
    inj = eth_to_inj(eth)

    def verify(db: Any, now: int) -> None:
        _check_signature(ctx, action, eth, inj, body.signature, now)
        db.execute("DELETE FROM onboard_challenges WHERE inj_address=? AND action=?", (inj, action))

    return inj, verify


async def _status_change(
    ctx: AppContext, inj: str, verify: Optional[Verify], allowed_from: tuple[str, ...], new_status: str, stop_reason: str
) -> tuple[dict[str, Any], Optional[int]]:
    """Returns the response body and the strategy run this closed, if any. `verify` is the signature
    check; only the chat's own stop (HALO_CHAT_ACTS) passes None."""
    _network(ctx)
    now = ctx.clock()
    async with _write_tx(ctx) as db:
        if verify is not None:
            verify(db, now)
        wallet = _wallet(db, inj)
        if wallet is None:
            raise _Deny(404, "USER_NOT_FOUND")
        status = wallet["status"]
        user_id = wallet["id"]
        if status == new_status:
            return {"ok": True, "status": status, "changed": False}, None
        if status not in allowed_from:
            raise _Deny(409, "BAD_STATE", limit=f"status={status}")
        if new_status == "revoked":
            # The token stops matching regardless of what checks the agent API performs.
            # The record goes private with the access: a wallet that has left can no longer turn it off itself.
            db.execute("UPDATE users SET status='revoked', token_hash=?, record_public_ms=NULL WHERE id=?", ("revoked:" + secrets.token_hex(32), user_id))
            db.execute("UPDATE round_members SET left_ms=? WHERE user_id=? AND left_ms IS NULL", (now, user_id))
            db.execute("UPDATE round_picks SET status='missed', code='LEFT' WHERE user_id=? AND status='queued'", (user_id,))
            db.execute("DELETE FROM strategies WHERE user_id=?", (user_id,))
            release_telegram_link(db, user_id, now)
            # The agent's memory goes with the wallet's access. Disconnecting Telegram alone keeps it.
            for table in PER_WALLET_MEMORY_TABLES:
                db.execute(f"DELETE FROM {table} WHERE user_id=?", (user_id,))
            db.execute("DELETE FROM system_state WHERE key=?", (guidance.key(user_id),))
            # Coming back needs a fresh proof.
            db.execute("DELETE FROM onboard_sessions WHERE inj_address=?", (inj,))
            db.execute("DELETE FROM onboard_challenges WHERE inj_address=?", (inj,))
        else:
            db.execute("UPDATE users SET status=? WHERE id=?", (new_status, user_id))
        run_id = runs.stop(db, user_id, stop_reason, now)
    return {"ok": True, "status": new_status, "changed": True}, run_id


@router.post("/onboard/pause")
@_denied
async def onboard_pause(request: Request, body: ProofIn) -> dict[str, Any]:
    ctx = _ctx(request)
    inj, verify = _signed(ctx, body, "pause")
    result, run_id = await _status_change(ctx, inj, verify, ("active",), "paused", "user")
    if run_id is not None:
        await _read_end_equity(ctx, inj, subaccount_id(body.eth_address), run_id)
    return result


async def pause_from_chat(ctx: AppContext, user: User) -> dict[str, Any]:
    """The owner's chat stops the agent, as the Stop button does, with no signature (HALO_CHAT_ACTS)."""
    result, run_id = await _status_change(ctx, user.inj_address, None, ("active",), "paused", "chat")
    if run_id is not None:
        await _read_end_equity(ctx, user.inj_address, user.subaccount_id, run_id)
    return result


@router.post("/onboard/resume")
@_denied
async def onboard_resume(request: Request, body: ResumeIn) -> dict[str, Any]:
    """Refusals that need no signature come first, so they cannot spend the single-use challenge."""
    ctx = _ctx(request)
    _network(ctx)
    if body.preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    chosen = _chosen_tuning(ctx, "resume", body.preset, body.tuning)
    if not _agent_available(ctx):
        raise _Deny(409, "AGENT_UNAVAILABLE")
    eth = body.eth_address
    inj = eth_to_inj(eth)
    _check_signature(ctx, "resume", eth, inj, body.signature, ctx.clock(), preset=body.preset, tuning=chosen)

    def verify(db: Any, now: int) -> None:
        _check_signature(ctx, "resume", eth, inj, body.signature, now, preset=body.preset, tuning=chosen)
        db.execute("DELETE FROM onboard_challenges WHERE inj_address=? AND action='resume'", (inj,))

    return await _start_run(ctx, inj, subaccount_id(eth), body.preset, chosen, verify)


async def start_from_chat(ctx: AppContext, user: User, preset: str, tuning: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The owner's chat starts the agent, or restarts it under new settings, with no signature
    (HALO_CHAT_ACTS). The same checks as `/onboard/resume` otherwise: grant, balance, free slots."""
    _network(ctx)
    if preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    chosen = _chosen_tuning(ctx, "resume", preset, tuning)
    if not _agent_available(ctx):
        raise _Deny(409, "AGENT_UNAVAILABLE")
    return await _start_run(ctx, user.inj_address, user.subaccount_id, preset, chosen, None)


async def _start_run(ctx: AppContext, inj: str, sub: str, preset: str, chosen: Optional[dict[str, Any]], verify: Optional[Verify]) -> dict[str, Any]:
    prior = _wallet(ctx.db, inj)
    if prior is None:
        raise _Deny(404, "USER_NOT_FOUND")
    if not invited(ctx, inj):
        raise _Deny(403, "NOT_INVITED")
    grant = await ctx.chain.check_grant(inj, sub)
    if not grant.ok:
        raise _Deny(403, "GRANT_MISSING", missing=list(grant.missing))
    account = await ctx.chain.account(inj, sub)
    denial = _balance_error(ctx, account.equity, running=bool(prior["has_run"]))
    if denial is not None:
        raise denial

    now = ctx.clock()
    stored = tunings.dumps(chosen)
    # What the run is fixed under: these settings, and the engine's own account of how it judges.
    manifest = manifests.build(ctx.settings, preset, chosen, plugin.engine().judge(ctx.settings))
    async with _write_tx(ctx) as db:
        if verify is not None:
            verify(db, now)
        wallet = _wallet(db, inj)
        if wallet is None:
            raise _Deny(404, "USER_NOT_FOUND")
        if wallet["status"] == "active" and wallet["started"]:
            # Running already. The same settings signed again change nothing. Different ones take over
            # below: the run under the old settings ends and one under the signed settings begins.
            current = db.execute("SELECT preset, tuning FROM strategies WHERE user_id=?", (wallet["id"],)).fetchone()
            if current["preset"] == preset and tunings.resolve(current["preset"], current["tuning"], ctx.settings) == chosen:
                return {"ok": True, "status": "active", "changed": False}
        if wallet["status"] not in ("active", "paused"):
            raise _Deny(409, "BAD_STATE", limit=f"status={wallet['status']}")
        if _slots_used(ctx, db, now, exclude_user=wallet["id"]) >= ctx.settings.max_users:
            raise _Deny(409, "USERS_FULL", limit=f"MAX_USERS={ctx.settings.max_users}")
        db.execute(
            "INSERT INTO strategies(user_id,preset,tuning,next_run_ms,updated_ms,wake_reason) VALUES(?,?,?,?,?,'first') "
            "ON CONFLICT(user_id) DO UPDATE SET preset=excluded.preset, tuning=excluded.tuning, next_run_ms=excluded.next_run_ms, "
            "updated_ms=excluded.updated_ms, wake_reason='first', last_mark=NULL, last_wake_ms=NULL",
            (wallet["id"], preset, stored, now, now),
        )
        db.execute("UPDATE users SET status='active' WHERE id=?", (wallet["id"],))
        runs.stop(db, wallet["id"], "superseded", now, account.equity)  # only one may be active
        runs.start(db, user_id=wallet["id"], preset=preset, tuning=stored, manifest=manifest, equity=account.equity, now=now)
    return {"ok": True, "status": "active", "changed": True}


@router.post("/onboard/revoke")
@_denied
async def onboard_revoke(request: Request, body: ProofIn) -> dict[str, Any]:
    ctx = _ctx(request)
    inj, verify = _signed(ctx, body, "revoke")
    result, run_id = await _status_change(ctx, inj, verify, ("active", "paused"), "revoked", "revoked")
    sub = subaccount_id(body.eth_address)
    grantee, grant_list, _ = _grant_details(ctx)
    # None when unknown: the DB change already happened and the page warns about it.
    account = await _read_end_equity(ctx, inj, sub, run_id)
    position_open = None if account is None else account.position is not None
    return {**result, "grantee": grantee, "grants": grant_list, "position_open": position_open}


def _service(request: Request) -> Service:
    return request.app.state.service


def _session_user(request: Request, body: SessionIn, limiter_name: str, per_min: int) -> User:
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    inj = eth_to_inj(body.eth_address)
    _require_session(ctx, inj, body.session, now)
    if not _limiter(request, limiter_name, per_min).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={per_min}")
    row = ctx.db.execute("SELECT * FROM users WHERE inj_address=?", (inj,)).fetchone()
    if row is None:
        raise _Deny(404, "USER_NOT_FOUND")
    return User.from_row(row)


def _loss_if_stopped(position: Position, stop_price: Decimal) -> Decimal:
    """An estimate: a stop fills at or worse than its trigger. Negative if the stop is past entry."""
    move = position.entry_price - stop_price if position.side is Side.LONG else stop_price - position.entry_price
    return move * position.quantity


def _stop_tx_hash(db: Any, user_id: int, intent_id: int) -> Optional[str]:
    row = db.execute(
        "SELECT tx_hash FROM txs WHERE user_id=? AND intent_id=? AND purpose='stop' AND status='ok' ORDER BY id DESC LIMIT 1",
        (user_id, intent_id),
    ).fetchone()
    return row["tx_hash"] if row else None


def _position_fields(service: Service, user: User, account: ChainAccount) -> Optional[dict[str, Any]]:
    out = service._position_out(user, account, window_of(service.ctx.clock()))
    if out is None or account.position is None:
        return None
    intent = service.open_intent(user.id)
    stop = _live_order(account, OrderKind.STOP, account.position.side, intent)
    trigger = None if stop is None else stop.trigger_price
    return {
        **out.model_dump(exclude={"windows_held"}),
        "opened_ms": _opened_ms(service.ctx.db, user.id, intent),
        "unrealized_r": unrealized_r(account.position, None if intent is None else intent.stop_price),
        "loss_if_stopped_usd": None if trigger is None else str(_loss_if_stopped(account.position, trigger)),
        "stop_tx_hash": None if trigger is None or intent is None else _stop_tx_hash(service.ctx.db, user.id, intent.id),
    }


def _opened_ms(db: Any, user_id: int, intent: Any) -> Optional[int]:
    if intent is None:
        return None
    row = db.execute("SELECT opened_ms FROM trades WHERE user_id=? AND intent_id=? AND closed_ms IS NULL ORDER BY id DESC LIMIT 1", (user_id, intent.id)).fetchone()
    return None if row is None else row["opened_ms"]


def _daily_loss(service: Service, user: User, account: ChainAccount) -> dict[str, str]:
    """Used of today's limit, on the same equity and day start as the check every entry goes through."""
    view = service._risk_view(user.id, account.equity, service.ctx.clock())
    limit = view.day_start_equity * service.risk_for(user.id).daily_loss
    return {"used_usd": str(max(view.day_start_equity - account.equity, Decimal(0))), "limit_usd": str(limit)}


async def _account_view(service: Service, user: User) -> tuple[dict[str, Any], Optional[ChainAccount]]:
    """`position` is null only for a read that succeeded on a flat account."""
    try:
        account = await service.read_account(user)
    except ChainUnavailable:
        return {"position": None, "position_unavailable": True, "daily_loss": None, "equity_usd": None}, None
    # The account's value from this same read, so every figure the page shows agrees with the others.
    return {
        "position": _position_fields(service, user, account), "daily_loss": _daily_loss(service, user, account),
        "equity_usd": str(account.equity.quantize(Decimal("0.01"))),
    }, account


def _read_transfers(db: Any, user_id: int, start_equity: Decimal, since_ms: int, until_ms: int) -> tuple[list[tuple[int, Decimal]], list[tuple[int, Decimal]]]:
    """Equity over the run, and the deposits and withdrawals inside it. While flat with no trade
    closing, nothing but a transfer can move the balance, so even a small one is caught there.
    In a position funding moves it too, so the rule the risk limits use decides."""
    closes = [row["closed_ms"] for row in db.execute(
        "SELECT closed_ms FROM trades WHERE user_id=? AND closed_ms IS NOT NULL AND closed_ms>=? AND closed_ms<=? ORDER BY closed_ms", (user_id, since_ms, until_ms)
    )]
    points: list[tuple[int, Decimal]] = []
    transfers: list[tuple[int, Decimal]] = []
    previous, previous_flat, previous_ms = start_equity, None, since_ms
    for row in db.execute(
        "SELECT ts_ms, equity, flat, balance FROM equity_snapshots WHERE user_id=? AND ts_ms>=? AND ts_ms<=? ORDER BY ts_ms", (user_id, since_ms, until_ms)
    ):
        balance, flat = Decimal(row["balance"] or row["equity"]), bool(row["flat"])
        points.append((row["ts_ms"], Decimal(row["equity"])))
        if previous_flat is None:
            previous_flat = flat  # the start was read with the account in this same state
        closed_between = any(previous_ms <= ms <= row["ts_ms"] for ms in closes)
        moved = balance - previous
        if moved and ((flat and previous_flat and not closed_between) or is_transfer(previous, previous_flat, balance, flat, closed_between)):
            transfers.append((row["ts_ms"], moved))
        previous, previous_flat, previous_ms = balance, flat, row["ts_ms"]
    return points, transfers


def _thin(points: list[tuple[int, Decimal]]) -> list[tuple[int, Decimal]]:
    if len(points) <= HISTORY_BUCKETS * 2:
        return points
    size = len(points) / HISTORY_BUCKETS
    kept: list[tuple[int, Decimal]] = []
    for index in range(HISTORY_BUCKETS):
        chunk = points[int(index * size):int((index + 1) * size)]
        low, high = min(chunk, key=lambda point: point[1]), max(chunk, key=lambda point: point[1])
        kept.extend(sorted({low, high}))
    return kept if kept[-1] == points[-1] else [*kept, points[-1]]


def _hold_result(db: Any, user_id: int, start_equity: Decimal, since_ms: int, until_ms: int) -> Optional[str]:
    """Start equity left in the market, unlevered, from the first mark the agent read to the last."""
    marks = db.execute(
        "SELECT json_extract(snapshot,'$.seen.mark') AS mark FROM agent_decisions "
        "WHERE user_id=? AND created_ms>=? AND created_ms<=? AND json_extract(snapshot,'$.seen.mark') IS NOT NULL ORDER BY id",
        (user_id, since_ms, until_ms),
    ).fetchall()
    if len(marks) < 2 or not marks[0]["mark"]:
        return None
    return str(start_equity * (Decimal(str(marks[-1]["mark"])) / Decimal(str(marks[0]["mark"])) - 1))


STOP_REASONS = ("user", "telegram", "chat", "revoked", "grant_lost", "balance_low")


def _last_stop(ctx: AppContext, user_id: int) -> Optional[dict[str, Any]]:
    run = ctx.db.execute("SELECT status, stop_reason, stopped_ms FROM strategy_runs WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if run is None or run["status"] != "stopped":
        return None
    reason = run["stop_reason"] if run["stop_reason"] in STOP_REASONS else "other"
    return {"reason": reason, "at_ms": run["stopped_ms"]}


def _run_end(ctx: AppContext, user_id: int, run: Any) -> tuple[int, bool]:
    """Where a run's record ends, and whether it was settled after the stop. Active: now. Stopped: when
    it stopped, unless a trade it left open has closed since (by its stop-loss, its target or the
    owner): that trade is the run's, so the run ends when the last such trade closed."""
    if run["status"] == "active":
        return ctx.clock(), False
    stopped = run["stopped_ms"]
    later = ctx.db.execute(
        "SELECT MAX(closed_ms) AS ms FROM trades WHERE user_id=? AND opened_ms<=? AND closed_ms>?", (user_id, stopped, stopped)
    ).fetchone()["ms"]
    return (later, True) if later is not None else (stopped, False)


def _performance(ctx: AppContext, user_id: int, live_equity: Optional[Decimal]) -> Optional[dict[str, Any]]:
    """The newest run's result, net of transfers. Only what is on record: nothing is projected."""
    run = ctx.db.execute("SELECT * FROM strategy_runs WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if run is None:
        return None
    active = run["status"] == "active"
    until_ms, settled = _run_end(ctx, user_id, run)
    start = None if run["start_equity"] is None else Decimal(run["start_equity"])
    # Settled after the stop, the account has been flat since that close: its value now, net of any
    # transfer since (the watcher keeps reading a stopped account), is what the run ended with.
    live = active or settled
    end = live_equity if live else (None if run["end_equity"] is None else Decimal(run["end_equity"]))
    read_until = ctx.clock() if live else until_ms
    points, transfers = _read_transfers(ctx.db, user_id, start, run["started_ms"], read_until) if start is not None else ([], [])
    moved = sum((amount for _, amount in transfers), Decimal(0))
    if live and end is not None:
        points = [*points, (read_until, end)]
    short = len(points) < HISTORY_MIN_POINTS or points[-1][0] - points[0][0] < HISTORY_MIN_MS
    trades = ctx.db.execute(
        "SELECT COUNT(*) AS n FROM trades WHERE user_id=? AND closed_ms IS NOT NULL AND closed_ms>=? AND closed_ms<=?", (user_id, run["started_ms"], until_ms)
    ).fetchone()["n"]
    return {
        "active": active,
        "settled": settled,
        "since_ms": run["started_ms"],
        "until_ms": None if active else until_ms,
        "start_equity": None if start is None else str(start),
        "equity": None if end is None else str(end),
        "net_usd": None if start is None or end is None else str(end - start - moved),
        "transfers_usd": str(moved),
        "transfers": [{"ts_ms": ts_ms, "amount_usd": str(amount)} for ts_ms, amount in transfers],
        "trades": trades,
        "history_too_short": short,
        "points": [] if short else [[ts_ms, float(value)] for ts_ms, value in _thin(points)],
        # With money moved mid-run, the same start amount held is no longer a fair comparison.
        "hold_usd": None if short or transfers or start is None else _hold_result(ctx.db, user_id, start, run["started_ms"], until_ms),
    }


STAT_KEYS = ("trades", "wins", "losses", "win_rate", "avg_r", "best_r", "worst_r", "avg_hold_ms", "max_drawdown_pct")


def _run_trades(ctx: AppContext, user_id: int, since_ms: int, until_ms: int) -> list[Any]:
    return ctx.db.execute(
        "SELECT t.pnl_usd, t.entry_price, t.quantity, t.opened_ms, t.closed_ms, i.stop_price FROM trades t LEFT JOIN intents i ON i.id=t.intent_id "
        "WHERE t.user_id=? AND t.closed_ms IS NOT NULL AND t.closed_ms>=? AND t.closed_ms<=?",
        (user_id, since_ms, until_ms),
    ).fetchall()


def _max_drawdown_pct(ctx: AppContext, user_id: int, run: Any, until_ms: int, live_equity: Optional[Decimal]) -> Optional[float]:
    """Worst fall from a high in percent, net of deposits and withdrawals. Too little history says nothing."""
    if run["start_equity"] is None:
        return None
    start = Decimal(run["start_equity"])
    points, transfers = _read_transfers(ctx.db, user_id, start, run["started_ms"], until_ms)
    if run["status"] == "active" and live_equity is not None:
        points = [*points, (until_ms, live_equity)]
    if len(points) < HISTORY_MIN_POINTS or points[-1][0] - points[0][0] < HISTORY_MIN_MS:
        return None
    moved_at = {ts_ms: amount for ts_ms, amount in transfers}
    # A growth index, not a running balance, so a deposit that doubles the account cannot read as a loss.
    growth = peak = Decimal(1)
    worst = Decimal(0)
    previous = start
    for ts_ms, equity in points:
        base = previous + moved_at.get(ts_ms, Decimal(0))
        if base > 0:
            growth *= equity / base
            peak = max(peak, growth)
            worst = max(worst, (peak - growth) / peak)
        previous = equity
    return round(float(worst * 100), 2)


def _decimal_or_none(text: Any) -> Optional[Decimal]:
    """A stored figure, or None. One unreadable row must not take the whole dashboard down with it."""
    try:
        value = Decimal(str(text)) if text is not None else None
    except InvalidOperation:
        return None
    return value if value is not None and value.is_finite() else None


def _run_stats(ctx: AppContext, user_id: int, live_equity: Optional[Decimal]) -> dict[str, Any]:
    """The newest run only. Null means unknown: a count of zero is real, a zero rate would not be."""
    run = ctx.db.execute("SELECT * FROM strategy_runs WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)).fetchone()
    if run is None:
        return dict.fromkeys(STAT_KEYS)
    until_ms, _ = _run_end(ctx, user_id, run)
    rows = _run_trades(ctx, user_id, run["started_ms"], until_ms)
    pnls = [pnl for pnl in (_decimal_or_none(row["pnl_usd"]) for row in rows) if pnl is not None]
    results = [r for r in (result_r(row) for row in rows) if r is not None]
    wins = sum(pnl > 0 for pnl in pnls)
    return {
        "trades": len(rows),
        "wins": wins,
        "losses": sum(pnl < 0 for pnl in pnls),
        "win_rate": None if not pnls else round(wins / len(pnls), 3),
        "avg_r": None if not results else round(sum(results) / len(results), 2),
        "best_r": None if not results else round(max(results), 2),
        "worst_r": None if not results else round(min(results), 2),
        "avg_hold_ms": None if not rows else round(sum(row["closed_ms"] - row["opened_ms"] for row in rows) / len(rows)),
        "max_drawdown_pct": _max_drawdown_pct(ctx, user_id, run, until_ms, live_equity),
    }


def _agent_memory(ctx: AppContext, user_id: int) -> dict[str, Any]:
    cases = ctx.db.execute("SELECT COUNT(*) AS n FROM trade_cases WHERE user_id=?", (user_id,)).fetchone()["n"]
    engine = plugin.engine()
    view = {"lessons": [], "playbook": []} if engine is None else engine.memory_view(ctx, user_id, AGENT_LESSONS)
    return {"cases": cases, **view}


def _market_view(ctx: AppContext) -> Optional[dict[str, Any]]:
    """The page's only source of the market desk's words: never a prompt. None when there is nothing to show."""
    engine = plugin.engine()
    return None if engine is None else engine.market_view(ctx)


def _parse_snapshot(text: Optional[str]) -> Optional[dict[str, Any]]:
    try:
        return None if text is None else json.loads(text)
    except ValueError:
        return None


def _closed_by(db: Any, user_id: int, opened_ms: int, closed_ms: int) -> Optional[str]:
    """`close_reason` is "close" whoever asked for it, so only the decision log can say who did."""
    row = db.execute(
        "SELECT payload_json FROM decisions WHERE user_id=? AND kind='close' AND created_ms BETWEEN ? AND ? "
        "ORDER BY ABS(created_ms-?), id DESC LIMIT 1",
        (user_id, opened_ms, closed_ms + CLOSE_LOG_GRACE_MS, closed_ms),
    ).fetchone()
    reason = json.loads(row["payload_json"]).get("agent_reason") if row else None
    if not reason:
        return None
    return "owner" if reason in ("owner", "telegram", "chat") else "agent"


def _recent_trades(db: Any, user_id: int) -> list[dict[str, Any]]:
    """Closed round trips only. `pnl_usd` and `exit_price` come from the change in equity, so a
    transfer during a trade moves them: the page marks both as approximate."""
    trades = []
    for row in db.execute(
        "SELECT side, quantity, entry_price, exit_price, pnl_usd, close_reason, opened_ms, closed_ms, intent_id FROM trades "
        "WHERE user_id=? AND closed_ms IS NOT NULL ORDER BY closed_ms DESC, id DESC LIMIT ?",
        (user_id, AGENT_TRADES),
    ).fetchall():
        tx = db.execute(
            "SELECT tx_hash FROM txs WHERE user_id=? AND intent_id=? AND status='ok' AND purpose IN ('close','flatten','entry') "
            "ORDER BY purpose='entry', id DESC LIMIT 1",
            (user_id, row["intent_id"]),
        ).fetchone()
        trade = {key: row[key] for key in ("side", "quantity", "entry_price", "exit_price", "pnl_usd", "close_reason", "opened_ms", "closed_ms")}
        closed_by = _closed_by(db, user_id, row["opened_ms"], row["closed_ms"]) if row["close_reason"] == "close" else None
        trades.append({**trade, "closed_by": closed_by, "tx_hash": tx["tx_hash"] if tx else None})
    return trades


def _shared_strategy(ctx: AppContext, chosen: Optional[tuple[str, dict[str, Any]]]) -> Optional[dict[str, Any]]:
    if not chosen:
        return None
    from .strategy_pages import shared_for  # Lazy: that module builds on this one.

    return shared_for(ctx, chosen[0], chosen[1])


@router.post("/onboard/agent")
@_denied
async def onboard_agent(request: Request, body: SessionIn) -> dict[str, Any]:
    ctx = _ctx(request)
    user = _session_user(request, body, "agent_rate_limiter", AGENT_PER_MIN)
    strategy = ctx.db.execute("SELECT preset, next_run_ms FROM strategies WHERE user_id=?", (user.id,)).fetchone()
    chosen = _service(request).tuning_for(user.id)
    run = ctx.db.execute("SELECT preset, started_ms, start_equity FROM strategy_runs WHERE user_id=? AND status='active'", (user.id,)).fetchone()
    decisions = ctx.db.execute(
        "SELECT id, created_ms, outcome, side, stop_atr, take_profit_atr, reason, code, trigger, snapshot FROM agent_decisions WHERE user_id=? ORDER BY id DESC LIMIT ?",
        (user.id, AGENT_DECISIONS),
    ).fetchall()
    sealed = receipts.views(ctx.db, user.id, [row["id"] for row in decisions])
    link = ctx.db.execute("SELECT display FROM telegram_links WHERE user_id=?", (user.id,)).fetchone()
    published = ctx.db.execute("SELECT record_public_ms FROM users WHERE id=?", (user.id,)).fetchone()["record_public_ms"]
    view, account = await _account_view(_service(request), user)
    return {
        "ok": True,
        "status": user.status,
        "halted_by_operator": _service(request).kill_switch(),
        "preset": strategy["preset"] if strategy else None,
        # The settings in force, whether the wallet changed any, and the same line it signed.
        "tuning": chosen[1] if chosen else None,
        "custom": bool(chosen) and not tunings.is_default(chosen[0], chosen[1], ctx.settings),
        # The published strategy these settings are, by name, when one is up (strategy_pages.py).
        "shared": _shared_strategy(ctx, chosen),
        "settings": tunings.summary(*chosen) if chosen else None,
        "next_run_ms": strategy["next_run_ms"] if strategy else None,
        "now_ms": ctx.clock(),  # the page judges a late decision on this clock, not the viewer's
        "last_checked_ms": decisions[0]["created_ms"] if decisions else None,
        "explorer_tx": _network(ctx)["explorer_tx"],
        "explorer_api": _network(ctx)["explorer_api"],
        "run": dict(run) if run else None,
        # Why the newest run stopped, when it has: the owner, Telegram, or the server (balance, access).
        "stopped": _last_stop(ctx, user.id),
        **view,
        "performance": _performance(ctx, user.id, None if account is None else account.equity),
        "stats": _run_stats(ctx, user.id, None if account is None else account.equity),
        "memory": _agent_memory(ctx, user.id),
        "decisions": [
            {**{key: row[key] for key in row.keys() if key != "id"}, "snapshot": _parse_snapshot(row["snapshot"]), "receipt": sealed.get(row["id"])}
            for row in decisions
        ],
        "trades": _recent_trades(ctx.db, user.id),
        "market": _market_view(ctx),
        "telegram": {"available": ctx.settings.telegram_configured, "linked": link is not None, "display": link["display"] if link else None},
        # Whether anyone may read this wallet's record, and where (public_record.py).
        "record": {"public": published is not None, "path": f"/record/{body.eth_address}"},
        # The rule the owner gave the agent in chat, while it lasts: only with HALO_CHAT_ACTS.
        **({"guidance": guidance.read(ctx, user.id)} if ctx.settings.chat_acts else {}),
    }


class ReceiptsIn(SessionIn):
    from_seq: int = Field(ge=1)
    to_seq: int = Field(ge=1)


class PublishIn(SessionIn):
    """`public_record.py`'s request, kept here: `_denied` hands FastAPI this module's names to read a route's types by."""

    public: bool


@router.post("/onboard/receipts")
@_denied
async def onboard_receipts(request: Request, body: ReceiptsIn) -> JSONResponse:
    """The owner's decision receipts from `from_seq` to `to_seq`, with the exact bytes each hash is of,
    so the page can check them itself against the memo read from the chain (receipts.py)."""
    ctx = _ctx(request)
    user = _session_user(request, body, "receipts_rate_limiter", RECEIPTS_PER_MIN)
    if body.to_seq < body.from_seq or body.to_seq - body.from_seq >= receipts.CHAIN_MAX:
        raise _Deny(400, "BAD_RANGE", limit=f"at most {receipts.CHAIN_MAX}")
    return JSONResponse({"ok": True, "prefix": receipts.MEMO_PREFIX, "receipts": receipts.chain(ctx.db, user.id, body.from_seq, body.to_seq)}, headers=NO_STORE)


@router.post("/onboard/agent/close")
@_denied
async def onboard_agent_close(request: Request, body: SessionIn) -> dict[str, Any]:
    user = _session_user(request, body, "agent_close_rate_limiter", AGENT_CLOSE_PER_MIN)
    out = await _service(request).close(user, CloseIn(reason="owner"))
    return out.model_dump(mode="json")


@router.post("/onboard/chat")
@_denied
async def onboard_chat(request: Request, body: ChatIn) -> JSONResponse:
    """One message to the wallet's assistant, from the dashboard's chat panel. The session proves the
    owner, as for the dashboard itself. A reply may carry a change to the settings: it is only a
    proposal, checked against the menus, and takes effect when the wallet signs it at `/onboard/resume`."""
    user = _session_user(request, body, "chat_rate_limiter", CHAT_PER_MIN)
    engine = plugin.engine()
    if engine is None:
        raise _Deny(409, "AGENT_UNAVAILABLE")
    # Where funds can be brought in from another chain, the chat may hand the page a transfer for the wallet to sign.
    return JSONResponse({"ok": True, **await engine.chat(_service(request), user, body.text, bring=getattr(request.app.state, "bridge", None))}, headers=NO_STORE)


@router.post("/onboard/chat/history")
@_denied
async def onboard_chat_history(request: Request, body: SessionIn) -> JSONResponse:
    """The end of the conversation so far, so the panel is not empty after a reload. Words only: a
    change proposed earlier is not offered again."""
    ctx = _ctx(request)
    user = _session_user(request, body, "chat_history_rate_limiter", CHAT_HISTORY_PER_MIN)
    engine = plugin.engine()
    if engine is None:
        raise _Deny(409, "AGENT_UNAVAILABLE")
    return JSONResponse({"ok": True, **engine.chat_history(ctx, user.id)}, headers=NO_STORE)


async def _read_candles(ctx: AppContext, length: str, source: str = "") -> dict[str, Any]:
    """Never raises: when the chain cannot be read the page draws nothing, and a failure is kept
    for the same 30 s as a result, so a chain that is down is not asked once per poll either.
    `source="injective"` asks for Injective's own chart instead of the server's usual candles."""
    period_ms, shown = CANDLE_LENGTHS[length]
    candles: list[list[Any]] = []
    mark: Optional[str] = None
    native = source == CANDLE_SOURCE_INJECTIVE
    try:
        rows = await (ctx.chain.native_candles(period_ms, shown) if native else ctx.chain.live_candles(period_ms, shown))
        candles = [candle_row(row) for row in rows[-shown:]]
    except Exception as exc:
        logger.warning("candles for the page could not be read: %s", type(exc).__name__)
    try:
        mark = str((await ctx.chain.snapshot()).mark_price)
    except Exception as exc:
        logger.warning("the mark for the page could not be read: %s", type(exc).__name__)
    return {
        "ok": True,
        "interval": length,
        "period_ms": period_ms,
        "candles": candles,
        "mark": mark,
        "as_of_ms": ctx.clock(),
        **(
            {"source": CANDLE_SOURCE_INJECTIVE, "source_network": getattr(ctx.chain, "native_candle_network", None)}
            if native
            else {"source": getattr(ctx.chain, "candle_source", None)}
        ),
    }


def _candles_cache(request: Request, ctx: AppContext, length: str, source: str = "") -> SharedValue[dict[str, Any]]:
    """One cache per candle length and source: four lengths, two sources, so this cannot grow."""
    state = request.app.state
    caches = getattr(state, "candles_caches", None)
    if caches is None:
        caches = state.candles_caches = {}
    key = f"{length}:{source}" if source else length
    if key not in caches:
        caches[key] = SharedValue(CANDLES_CACHE_MS, ctx.clock)
    return caches[key]


@router.get("/onboard/candles")
@_denied
async def onboard_candles(request: Request) -> dict[str, Any]:
    """Public market data, the same for everyone. Read once per 30 s and candle length, however many pages poll."""
    ctx = _ctx(request)
    _network(ctx)
    if not _limiter(request, "candles_rate_limiter", CANDLES_PER_MIN).allow(_client_key(request, ctx), ctx.clock()):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={CANDLES_PER_MIN}")
    length = request.query_params.get("interval", CANDLE_LENGTH_DEFAULT)
    if length not in CANDLE_LENGTHS:
        raise _Deny(400, "BAD_INTERVAL")
    source = request.query_params.get("source", "")
    if source not in CANDLE_SOURCES:
        raise _Deny(400, "BAD_SOURCE")
    return await _candles_cache(request, ctx, length, source).get(lambda: _read_candles(ctx, length, source))


def _live_hub(connection: HTTPConnection, ctx: AppContext) -> LiveHub:
    """One hub per app, made on first use, so an app without a lifespan (the browser test's) works.
    The app's shutdown closes it (api.py)."""
    state = connection.app.state
    hub = getattr(state, "live_hub", None)
    if hub is None:
        periods = {name: period_ms for name, (period_ms, _shown) in CANDLE_LENGTHS.items()}
        hub = state.live_hub = LiveHub(default_upstreams(ctx, periods, CANDLE_SOURCE_INJECTIVE), periods, clock_ms=ctx.clock)
    return hub


def _origin(url: str, *, websocket: bool = False) -> Optional[str]:
    """`scheme://host[:port]` as a browser writes it in `Origin`: lower case, no default port. With
    `websocket`, the same origin's ws:// or wss:// form, for the CSP. None when it is not an origin."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), parts.hostname
    if scheme not in ("http", "https") or not host or parts.path not in ("", "/") or parts.query or parts.username is not None:
        return None
    if ":" in host:
        host = f"[{host}]"
    default = 443 if scheme == "https" else 80
    if websocket:
        scheme = "wss" if scheme == "https" else "ws"
    return f"{scheme}://{host}" + (f":{port}" if port is not None and port != default else "")


def _live_watch(message: dict[str, Any]) -> Optional[tuple[str, str]]:
    """(source, interval) from `{"watch": {"source": ..., "interval": ...}}`, or None for anything else."""
    text = message.get("text")
    if not isinstance(text, str) or len(text) > LIVE_MESSAGE_BYTES or len(text.encode()) > LIVE_MESSAGE_BYTES:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != {"watch"}:
        return None
    watch = data["watch"]
    if not isinstance(watch, dict) or set(watch) != {"source", "interval"}:
        return None
    source, interval = watch["source"], watch["interval"]
    if not isinstance(source, str) or source not in CANDLE_SOURCES or not isinstance(interval, str) or interval not in CANDLE_LENGTHS:
        return None
    return source, interval


async def _serve_live(websocket: WebSocket, hub: LiveHub, viewer: Viewer) -> Optional[int]:
    """Reads watches and writes the hub's messages until one side ends. The close code to send, if any."""
    watched = asyncio.Event()

    async def read() -> Optional[int]:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return None
            watch = _live_watch(message)
            if watch is None:
                return CLOSE_POLICY
            viewer.watch(*watch)
            watched.set()

    async def write() -> None:
        while True:
            await websocket.send_text(json.dumps(await viewer.next(), separators=(",", ":")))

    tasks = {asyncio.create_task(read()), asyncio.create_task(write())}
    try:
        done, _ = await asyncio.wait(tasks, timeout=hub.watch_deadline_s, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            if not watched.is_set():
                return CLOSE_POLICY
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if isinstance(error, LiveClosed):
                return CLOSE_GOING_AWAY
            if error is None and task.result() is not None:
                return task.result()
        return None  # the client left, or a send failed because it had
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.websocket("/onboard/live")
async def onboard_live(websocket: WebSocket) -> None:
    """The chart's newest bar, pushed: public market data, the same for everyone. The page sends
    `{"watch": {"source": "" | "injective", "interval": "15m" | "1h" | "4h" | "1d"}}` and gets
    `{"type": "state", ...}` and `{"type": "bar", ...}` messages (live.py). A page from another
    site is refused before the handshake completes; every other refusal is a close code after it."""
    ctx = _ctx(websocket)
    origin = websocket.headers.get("origin")
    if origin is not None and (_origin(origin) is None or _origin(origin) != _origin(ctx.settings.public_base_url)):
        await websocket.close(code=CLOSE_POLICY)
        return
    try:
        _network(ctx)
    except _Deny:
        await websocket.accept()
        await websocket.close(code=CLOSE_POLICY)
        return
    hub = _live_hub(websocket, ctx)
    client = _client_key(websocket, ctx)
    if not hub.admit(client):
        await websocket.accept()
        await websocket.close(code=CLOSE_TRY_LATER)
        return
    code: Optional[int] = None
    try:
        viewer = hub.viewer()
        try:
            await websocket.accept()
            code = await _serve_live(websocket, hub, viewer)
        finally:
            viewer.close()
    except LiveClosed:
        code = CLOSE_GOING_AWAY
    finally:
        hub.leave(client)
    if code is not None:
        try:
            await websocket.close(code=code)
        except Exception:  # the client is already gone
            pass


class BacktestIn(_Strict):
    preset: str = Field(max_length=32)
    tuning: Optional[dict[str, Any]] = None  # checked against the menus like a signed one; empty is the preset as designed
    days: int = 30
    equity: Optional[str] = Field(default=None, max_length=16)


async def _backtest_history(ctx: AppContext, days: int, start_ms: int, end_ms: int) -> backtest.History:
    """Binance BTCUSDT futures candles and settled funding: from the market database when it is set and
    complete (with 1-minute bars, the Fed calendar and measured costs), else from Binance's API."""
    from .chain.reference import ReferenceCandles, symbol_for  # Lazy: only a replay needs the history reads.

    symbol = symbol_for(ctx.settings.market_ticker)
    if ctx.settings.marketdb_read_url:
        from .marketdb import history as stored

        try:
            return await stored.load(ctx.settings.marketdb_read_url, symbol, start_ms, end_ms, backtest.warmup_start(start_ms))
        except stored.Unavailable as exc:
            logger.warning("backtest reads Binance's API: the market database %s", exc)
    reader = ReferenceCandles(symbol)
    hourly = await reader.history(backtest.HOUR_MS, backtest.warmup_start(start_ms), end_ms)
    quarters = await reader.history(backtest.QUARTER_MS, start_ms, end_ms)
    funding = await reader.funding(start_ms - backtest.DAY_MS, end_ms)
    return backtest.History(hourly, quarters, funding, None)


def _fomc_known(ctx: AppContext) -> Optional[list[int]]:
    """Every meeting time the desk's calendar listed, past and coming, or None before it has read one."""
    row = ctx.db.execute("SELECT payload FROM market_intel WHERE market=? AND kind='fomc'", (ctx.settings.market_ticker,)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except ValueError:
        return None
    times = [when for when in (*payload.get("recent", []), *payload.get("events", [])) if isinstance(when, int) and not isinstance(when, bool)]
    return sorted(set(times)) or None


def _backtest_cache(request: Request) -> dict[Any, tuple[int, Any]]:
    state = request.app.state
    cache = getattr(state, "backtest_cache", None)
    if cache is None:
        cache = state.backtest_cache = {}
    return cache


def _remember(cache: dict[Any, tuple[int, Any]], key: Any, value: Any, now: int) -> None:
    cache[key] = (now, value)
    while len(cache) > BACKTEST_RESULTS_KEPT:  # the oldest go first; the history entries are few
        cache.pop(min(cache, key=lambda name: cache[name][0]))


async def _market_history(request: Request, ctx: AppContext, days: int, end: int, now: int) -> tuple[backtest.History, Any]:
    """The `days` before `end` with the look-ups made from them, read again at most every
    BACKTEST_HISTORY_MS. Called with the replay lock held."""
    cache = _backtest_cache(request)
    history_key = ("history", days, end)
    stored = cache.get(history_key)
    if stored is not None and now - stored[0] < BACKTEST_HISTORY_MS:
        return stored[1]
    loader = getattr(request.app.state, "backtest_history", None) or _backtest_history
    try:
        history = await loader(ctx, days, end - days * backtest.DAY_MS, end)
    except ChainUnavailable:
        raise _Deny(503, "BACKTEST_UNAVAILABLE") from None
    history = dataclasses.replace(history, digest=backtest.content_digest(history))
    for name in [name for name in cache if name[0] == "history" and name[2] != end]:
        cache.pop(name)  # an hour that has passed: with its minutes, the largest thing kept here
    market = backtest.prepare(history)  # its features serve every preset and setting on this history
    _remember(cache, history_key, (history, market), now)
    return history, market


async def replay(request: Request, ctx: AppContext, preset: str, chosen: dict[str, Any], *, days: int, start: int, end: int, equity: Decimal) -> dict[str, Any]:
    """A rules-only replay from `start` to `end` on the history of the `days` before `end`, which
    holds `start`. One answer per question is kept for BACKTEST_RESULT_MS, and one replay runs at a time."""
    now = ctx.clock()
    cache = _backtest_cache(request)
    key = ("result", preset, tunings.digest(preset, chosen), days, start, str(equity), end)
    held = cache.get(key)
    if held is not None and now - held[0] < BACKTEST_RESULT_MS:
        return held[1]
    lock = getattr(request.app.state, "backtest_lock", None)
    if lock is None:
        lock = request.app.state.backtest_lock = asyncio.Lock()
    async with lock:  # one replay at a time: the rest wait, then usually find their answer cached
        held = cache.get(key)
        if held is not None and now - held[0] < BACKTEST_RESULT_MS:
            return held[1]
        history, market = await _market_history(request, ctx, days, end, now)
        if history.fomc is None:  # the API has no calendar: the desk's, as it stands now
            history = dataclasses.replace(history, fomc=_fomc_known(ctx))
        try:
            info = await ctx.chain.market()
        except ChainUnavailable:
            raise _Deny(503, "BACKTEST_UNAVAILABLE") from None
        costs = backtest.Costs.measured(info.taker_fee, history.book) if history.book is not None else backtest.Costs(info.taker_fee)
        risk = tunings.risk_of(chosen, ctx.settings.risk)
        result = await asyncio.to_thread(
            backtest.run, preset, chosen, history, start_ms=start, end_ms=end, equity=equity, info=info, risk=risk, costs=costs, market=market
        )
        answer = {
            "ok": True,
            "preset": preset,
            "tuning": chosen,
            "days": days,
            **result,
            "assumptions": {
                "rules_only": True,
                "prices": "Binance BTCUSDT futures",
                "exits": "1-minute bars" if history.minutes is not None else "15-minute bars",
                "taker_fee_bps": float(info.taker_fee * 10_000),
                "spread_bps": float(costs.spread_bps),
                "slippage_bps": float(costs.slippage_bps),
                "costs": "measured" if costs.book is not None else "assumed",
                "book": None if costs.book is None else {
                    "venue": "Injective mainnet",
                    "from_ms": costs.book.from_ms,
                    "to_ms": costs.book.to_ms,
                    "samples": costs.book.samples,
                    "largest_size_usd": float(costs.book.moves[-1][0]),
                },
                "funding": "Binance settled funding",
                "fomc_calendar": history.fomc is not None,
                "event_risk": False,  # the news analyst keeps no past record
            },
            # Where the data came from and a version naming it: the same version and settings, the same replay.
            "data": {"source": history.source, "version": backtest.data_version(history, costs)},
            # The hourly bars it was tested on, from two days before the period to its end, for the
            # page's replay: the rows `/onboard/candles` sends. About 2,200 for 90 days.
            "bar_ms": backtest.HOUR_MS,
            "bars": [candle_row(candle) for candle in history.hourly if start - BACKTEST_REPLAY_LEAD_MS <= candle.open_ms < end],
            "as_of_ms": now,
        }
        _remember(cache, key, answer, now)
    return answer


def replay_equity(text: Optional[str]) -> Decimal:
    """The start size a replay may use: 100 USDC unless asked, and inside BACKTEST_EQUITY."""
    try:
        equity = Decimal(text) if text is not None else Decimal(100)
    except InvalidOperation:
        raise _Deny(400, "BAD_EQUITY") from None
    if not equity.is_finite() or not BACKTEST_EQUITY[0] <= equity <= BACKTEST_EQUITY[1]:
        raise _Deny(400, "BAD_EQUITY", limit=f"{BACKTEST_EQUITY[0]}..{BACKTEST_EQUITY[1]}")
    return equity


@router.post("/onboard/backtest")
@_denied
async def onboard_backtest(request: Request, body: BacktestIn) -> JSONResponse:
    """A replay of a preset's rules with these settings over the last 7, 30 or 90 days. Public: it
    reads market data and the published rules only, and nothing about any wallet."""
    ctx = _ctx(request)
    _network(ctx)
    if not _limiter(request, "backtest_rate_limiter", BACKTEST_PER_MIN).allow(_client_key(request, ctx), ctx.clock()):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={BACKTEST_PER_MIN}")
    if body.preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    if body.days not in backtest.DAYS:
        raise _Deny(400, "BAD_DAYS", limit="7|30|90")
    equity = replay_equity(body.equity)
    try:
        chosen = tunings.normalize(body.preset, body.tuning, ctx.settings) if body.tuning is not None else tunings.defaults(body.preset, ctx.settings)
    except tunings.TuningError as error:
        raise _Deny(400, "BAD_TUNING", limit=str(error)) from None
    start, end = backtest.window_for(body.days, ctx.clock())
    answer = await replay(request, ctx, body.preset, chosen, days=body.days, start=start, end=end, equity=equity)
    return JSONResponse(answer, headers=NO_STORE)


# Live2D's Cubism Core is WebAssembly: compiling it needs this, and only when the server offers the player.
LIVE2D_SCRIPT = " 'wasm-unsafe-eval'"


# What Reown's AppKit reaches when a wallet app is connected through it (reown.js), and nothing wider:
# the relay the wallet and the page talk through, Reown's node for reads on the chains named there,
# its list of wallets with their icons (fetched, then shown from memory), where AppKit posts that it
# started and that a wallet connected, its typeface, and the frame its Verify service uses to tell
# the wallet which site is asking. Named only when a project is set.
REOWN_CONNECT = ("wss://relay.walletconnect.org", "https://rpc.walletconnect.org", "https://api.web3modal.org", "https://pulse.walletconnect.org")
REOWN_IMG = ("blob:",)
REOWN_FONT = ("https://fonts.reown.com",)
REOWN_FRAME = ("https://verify.walletconnect.org",)
# AppKit writes five <style> elements into the page, always with the same text for the version pinned
# in web/package.json and the theme set in reown.js: its typeface, two empty placeholders, its colour
# and size tokens (one text in the dark theme, another in the light), and the scroll lock while its
# window is open. Those exact texts are allowed by their hashes, and no other inline <style> is. Its
# components also set style attributes with computed values, which no hash can name, so attributes
# are allowed inline: an attribute styles its own element and can select nothing else. The browser
# test opens the window in both themes and fails if a style is refused, which is how a new AppKit
# version or theme shows up here before it shows up broken.
REOWN_STYLE_HASHES = (
    "'sha256-bQfdwsK3zdAEZbCTz35ifiyJeFnpY5Gup4Y2zFPCnsI='",  # @font-face
    "'sha256-Fwu92nzJ+hitaqpvz0u5eQrTZYgEXT1SukSiwTuN2ZY='",  # :root {} placeholders
    "'sha256-Q1ReVKQ9ne0kLmznNdaXDK2qv7TT5Ke6TjTR4qUvhj8='",  # tokens, dark
    "'sha256-mjM0Hs1h8iFW+RAwl9wHlFIX/1blMrzHBZ4GoEEwYUU='",  # tokens, light
    "'sha256-EcLjTgdRPMY6iQ2BT27eCABOJbDaRUhv0XzXtcsDtdI='",  # body scroll lock
)


def _security_headers(ctx: AppContext) -> dict[str, str]:
    info = NETWORKS.get(ctx.settings.network, NETWORKS["testnet"])
    # The live stream's own origin too: older browsers do not count ws:// or wss:// as 'self'.
    live_origin = _origin(ctx.settings.public_base_url, websocket=True)
    reown = bool(ctx.settings.reown_project_id)
    connect = " ".join(("'self'", *((live_origin,) if live_origin else ()), *info["connect_hosts"], *(REOWN_CONNECT if reown else ())))
    img = " ".join(("'self'", "data:", *(REOWN_IMG if reown else ())))
    font = " ".join(("'self'", *(REOWN_FONT if reown else ())))
    frame = f"frame-src {' '.join(REOWN_FRAME)}; " if reown else ""
    styles = f"style-src-elem 'self' {' '.join(REOWN_STYLE_HASHES)}; style-src-attr 'unsafe-inline'; " if reown else ""
    headers = {
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'self'{LIVE2D_SCRIPT if ctx.settings.live2d_vendor_dir else ''}; style-src 'self'; {styles}img-src {img}; "
            f"font-src {font}; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; {frame}"
            f"form-action 'self'; connect-src {connect}"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    if ctx.settings.public_base_url.startswith("https://"):
        headers["Strict-Transport-Security"] = "max-age=31536000"  # no includeSubDomains: the operator's other hosts are not ours
    return headers


def page_response(ctx: AppContext, name: str) -> Response:
    path = STATIC_DIR / name
    if not path.is_file():
        return JSONResponse({"ok": False, "code": "PAGE_NOT_BUILT", "limit": None}, status_code=503)
    return FileResponse(path, media_type="text/html", headers=_security_headers(ctx))


@router.get("/", include_in_schema=False)
async def onboarding_page(request: Request) -> Response:
    return page_response(_ctx(request), "index.html")


@router.get("/demo", include_in_schema=False)
async def demo_page(request: Request) -> Response:
    return page_response(_ctx(request), "index.html")


# Text assets go out gzipped to a browser that takes it: the page's script is over a megabyte raw.
# Each name carries its content's hash, so a file is compressed once and kept, keyed by its size and
# time as well in case a build is copied over the same name.
GZIP_SUFFIXES = {".js", ".css", ".svg", ".json", ".txt"}
GZIP_MIN_BYTES = 1024
_gzipped: dict[tuple[str, int, int], bytes] = {}


def _gzipped_bytes(target: Path) -> bytes:
    stat = target.stat()
    key = (str(target), stat.st_size, stat.st_mtime_ns)
    data = _gzipped.get(key)
    if data is None:
        data = gzip.compress(target.read_bytes(), compresslevel=9, mtime=0)
        _gzipped[key] = data
    return data


@router.get("/assets/{asset_path:path}", include_in_schema=False)
async def asset(request: Request, asset_path: str) -> Response:
    root = (STATIC_DIR / "assets").resolve()
    target = (root / asset_path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return JSONResponse({"ok": False, "code": "NOT_FOUND", "limit": None}, status_code=404)
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    if target.suffix in GZIP_SUFFIXES:
        headers["Vary"] = "Accept-Encoding"
        takes = "gzip" in request.headers.get("accept-encoding", "").lower()
        if takes and target.stat().st_size >= GZIP_MIN_BYTES:
            return Response(_gzipped_bytes(target), media_type=media_type, headers={**headers, "Content-Encoding": "gzip"})
    return FileResponse(target, media_type=media_type, headers=headers)
