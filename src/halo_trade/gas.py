"""The network fee of an owner's own transactions, paid by this server: `POST /onboard/gas`.

A new owner often holds USDC on Injective and no INJ, and the deposit, the grant, the revoke and a
withdrawal each need a little INJ for the fee. Injective's own fee delegation lets another account
pay: the wallet signs typed data (EIP-712 V2) whose fee names that account as its `payer`, the
payer signs the very same typed data, and the transaction carries both in its web3 extension. The
chain rebuilds the typed data from the transaction and checks both signatures against it, then takes
the fee from the payer. (A cosmos fee grant does not work here: the chain's route for typed-data
transactions takes fees without looking at grants. Measured on testnet, 2026-12-04.)

The payer is the grantee, whose key already pays for every order. Before it signs, the typed data
must be one of the page's own four transactions, for the signed-in wallet only: its deposit to or
withdrawal from its own trading account, its grant of exactly this site's trade-only access to this
grantee, or the revoke of it. The fee is capped, and each wallet has a few a day. A signature is good
for that one transaction only: the chain rebuilds the typed data from the transaction, so the
signature fits no other. The worst a dishonest page can do is have us pay the fee of one of those
four transactions for its own wallet.

Off unless HALO_PAY_USER_GAS=on.

No `from __future__ import annotations` here: `_denied` hands FastAPI the onboarding module's names to
read a route's types by, so the request model below must be a class, not a string.
"""
import json
import logging
import re
from typing import Any, Optional

from eth_utils import keccak, to_bytes
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from .chain.grants import REQUIRED_GRANTS
from .contracts import ErrorCode
from .limits import rejected
from .onboarding import NO_STORE, SessionIn, _ctx, _denied, _Deny, _grant_details, _limiter, _network, _require_session, _sha256, _write_tx, eth_to_inj

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_GAS = 700_000  # the page's largest limit is 600,000 (a grant)
MAX_FEE_INJ_BASE = 10**15  # 0.001 INJ: the page's fees are well under 0.0002
MAX_MSGS = 4
GAS_PER_MIN = 10  # per session
DAY_MS = 86_400_000
DOMAIN = {"name": "Injective Web3", "version": "1.0.0", "verifyingContract": "0xcccccccccccccccccccccccccccccccccccccccc", "salt": "0"}
TYPES = {
    "EIP712Domain": [
        {"name": "name", "type": "string"}, {"name": "version", "type": "string"}, {"name": "chainId", "type": "uint256"},
        {"name": "verifyingContract", "type": "address"}, {"name": "salt", "type": "string"},
    ],
    "Tx": [{"name": "context", "type": "string"}, {"name": "msgs", "type": "string"}],
}
DEPOSIT = "/injective.exchange.v2.MsgDeposit"
WITHDRAW = "/injective.exchange.v2.MsgWithdraw"
GRANT = "/cosmos.authz.v1beta1.MsgGrant"
REVOKE = "/cosmos.authz.v1beta1.MsgRevoke"
AUTHZ_TYPES = frozenset(spec.authz_type_url for spec in REQUIRED_GRANTS)
MSG_TYPES = frozenset(spec.msg_type_url for spec in REQUIRED_GRANTS)
_SUBACCOUNT_RE = re.compile(r"0x[0-9a-f]{64}")


class GasRefused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------- the typed data


def _encode(kind: str, value: Any) -> bytes:
    """One field of an EIP-712 struct, as eth_signTypedData_v4 encodes it, for the types this typed data uses."""
    if kind == "string":
        if not isinstance(value, str):
            raise GasRefused("TYPED_DATA_SHAPE")
        return keccak(text=value)
    if kind == "uint256":
        number = int(value, 16) if isinstance(value, str) and value.startswith("0x") else int(value)
        if not 0 <= number < 2**256:
            raise GasRefused("TYPED_DATA_SHAPE")
        return number.to_bytes(32, "big")
    if kind == "address":
        if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
            raise GasRefused("TYPED_DATA_SHAPE")
        return to_bytes(hexstr=value).rjust(32, b"\0")
    raise GasRefused("TYPED_DATA_SHAPE")


def _struct_hash(name: str, fields: list[dict[str, str]], value: dict[str, Any]) -> bytes:
    members = ",".join(field["type"] + " " + field["name"] for field in fields)
    signature = f"{name}({members})"
    return keccak(keccak(text=signature) + b"".join(_encode(field["type"], value.get(field["name"])) for field in fields))


def digest(typed: dict[str, Any]) -> bytes:
    """The EIP-712 hash both the wallet and the payer sign: the page's typed data, in its fixed shape only."""
    if typed.get("primaryType") != "Tx" or typed.get("types") != TYPES:
        raise GasRefused("TYPED_DATA_SHAPE")
    domain, message = typed.get("domain"), typed.get("message")
    if not isinstance(domain, dict) or not isinstance(message, dict):
        raise GasRefused("TYPED_DATA_SHAPE")
    return keccak(b"\x19\x01" + _struct_hash("EIP712Domain", TYPES["EIP712Domain"], domain) + _struct_hash("Tx", TYPES["Tx"], message))


def _owns(wallet_eth: str, subaccount: Any) -> bool:
    return isinstance(subaccount, str) and bool(_SUBACCOUNT_RE.fullmatch(subaccount.lower())) and subaccount.lower().startswith(wallet_eth.lower())


def check(typed: dict[str, Any], *, wallet_eth: str, payer: str, chain_id: str, evm_chain_id: int, market_id: str, quote_denom: str) -> str:
    """What the transaction is ("deposit", "withdraw", "grant", "revoke"), or GasRefused with why not.
    Only the page's own four transactions, for this wallet, with this server as the payer."""
    wallet_inj = eth_to_inj(wallet_eth)
    domain = typed.get("domain") or {}
    expected = {**DOMAIN, "chainId": evm_chain_id}
    chain_number = domain.get("chainId")
    try:
        chain_number = int(chain_number, 16) if isinstance(chain_number, str) and chain_number.startswith("0x") else int(chain_number)
    except (TypeError, ValueError):
        raise GasRefused("WRONG_CHAIN") from None
    if chain_number != expected["chainId"] or {key: str(domain.get(key, "")).lower() for key in DOMAIN} != {key: str(value).lower() for key, value in DOMAIN.items()}:
        raise GasRefused("WRONG_CHAIN")
    try:
        context = json.loads(typed["message"]["context"])
        msgs = json.loads(typed["message"]["msgs"])
    except (KeyError, TypeError, ValueError):
        raise GasRefused("TYPED_DATA_SHAPE") from None
    if not isinstance(context, dict) or set(context) != {"account_number", "chain_id", "fee", "memo", "sequence", "timeout_height"}:
        raise GasRefused("TYPED_DATA_SHAPE")
    if context["chain_id"] != chain_id:
        raise GasRefused("WRONG_CHAIN")
    if context["memo"] != "":
        raise GasRefused("NOT_THIS_SITES")
    fee = context["fee"]
    try:
        (coin,) = fee["amount"]
        gas, amount = int(fee["gas"]), int(coin["amount"])
    except (KeyError, TypeError, ValueError):
        raise GasRefused("TYPED_DATA_SHAPE") from None
    if set(fee) != {"amount", "gas", "payer"} or fee["payer"] != payer:
        raise GasRefused("NOT_OUR_FEE")
    if coin.get("denom") != "inj" or not 0 < gas <= MAX_GAS or not 0 < amount <= MAX_FEE_INJ_BASE:
        raise GasRefused("FEE_TOO_HIGH")
    if not isinstance(msgs, list) or not 1 <= len(msgs) <= MAX_MSGS or not all(isinstance(msg, dict) for msg in msgs):
        raise GasRefused("NOT_THIS_SITES")
    kinds = {msg.get("@type") for msg in msgs}
    if kinds == {DEPOSIT} or kinds == {WITHDRAW}:
        for msg in msgs:
            amount_in = msg.get("amount") or {}
            if msg.get("sender") != wallet_inj or not _owns(wallet_eth, msg.get("subaccount_id")) or amount_in.get("denom") != quote_denom:
                raise GasRefused("NOT_THIS_SITES")
        return "deposit" if kinds == {DEPOSIT} else "withdraw"
    if kinds == {GRANT}:
        for msg in msgs:
            authorization = (msg.get("grant") or {}).get("authorization") or {}
            if (
                msg.get("granter") != wallet_inj or msg.get("grantee") != payer or authorization.get("@type") not in AUTHZ_TYPES
                or not _owns(wallet_eth, authorization.get("subaccount_id")) or authorization.get("market_ids") != [market_id]
            ):
                raise GasRefused("NOT_THIS_SITES")
        return "grant"
    if kinds == {REVOKE}:
        for msg in msgs:
            if msg.get("granter") != wallet_inj or msg.get("grantee") != payer or msg.get("msg_type_url") not in MSG_TYPES:
                raise GasRefused("NOT_THIS_SITES")
        return "revoke"
    raise GasRefused("NOT_THIS_SITES")


# ---------------------------------------------------------------------- the route


class GasIn(SessionIn):
    typed_data: dict[str, Any] = Field(...)


@router.post("/onboard/gas")
@_denied
async def onboard_gas(request: Request, body: GasIn) -> JSONResponse:
    """The payer's signature for one of the signed-in wallet's own transactions, so its fee is ours."""
    ctx = _ctx(request)
    info = _network(ctx)
    settings = ctx.settings
    if not settings.pay_user_gas:
        raise _Deny(404, "GAS_OFF")
    now = ctx.clock()
    inj = eth_to_inj(body.eth_address)
    _require_session(ctx, inj, body.session, now)
    if not _limiter(request, "gas_limiter", GAS_PER_MIN).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={GAS_PER_MIN}")
    if len(json.dumps(body.typed_data)) > 64_000:
        raise _Deny(400, "TYPED_DATA_SHAPE")
    payer, _grants, _ttl = _grant_details(ctx)
    market = await ctx.chain.market()
    try:
        kind = check(body.typed_data, wallet_eth=body.eth_address, payer=payer, chain_id=info["chain_id"], evm_chain_id=int(info["evm_chain_id"]),
                     market_id=market.market_id, quote_denom=market.quote_denom)
        hashed = digest(body.typed_data)
    except GasRefused as refused:
        logger.info("a fee was not paid: %s", refused.code)
        raise _Deny(400, refused.code) from None
    day_start = now - now % DAY_MS
    async with _write_tx(ctx) as db:
        mine = db.execute("SELECT COUNT(*) FROM gas_paid WHERE inj_address=? AND created_ms>=?", (inj, day_start)).fetchone()[0]
        if mine >= settings.pay_user_gas_daily:
            raise _Deny(429, "GAS_DAILY_LIMIT", limit=f"per_day={settings.pay_user_gas_daily}")
        everyone = db.execute("SELECT COUNT(*) FROM gas_paid WHERE created_ms>=?", (day_start,)).fetchone()[0]
        if everyone >= settings.pay_user_gas_global_daily:
            raise _Deny(429, "GAS_BUSY")
        db.execute("INSERT OR IGNORE INTO gas_paid(digest, inj_address, kind, created_ms) VALUES (?,?,?,?)", ("0x" + hashed.hex(), inj, kind, now))
    signature = await ctx.chain.sign_fee_payer(hashed)
    return JSONResponse({"ok": True, "payer": payer, "signature": "0x" + signature.hex(), "kind": kind}, headers=NO_STORE)


def recover(hashed: bytes, signature: bytes) -> Optional[str]:
    """Who signed a digest, as an inj address: for tests and checks."""
    from eth_account import Account

    try:
        v = signature[64] + (27 if signature[64] < 27 else 0)
        return eth_to_inj(Account._recover_hash(hashed, vrs=(v, int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:64], "big"))).lower())
    except Exception:  # noqa: BLE001 - a signature that recovers to nobody
        return None

