"""USDC brought to Injective from another chain, inside this site: `/bridge/*`.

A wallet that holds USDC, USDT or a chain's own coin somewhere else gets a quote here, signs the
transfer in its own wallet on that chain, and the USDC arrives at the same address on Injective,
ready for the deposit step. The server holds no key and never the money. What it does:

- asks a route provider for the transfer: Circle's own burn-and-mint (CCTP) through Skip Go where
  the source has it, deBridge where it does not (BNB Chain), and LI.FI for what neither does: the
  same USDC in seconds instead of minutes, and USDT or ETH swapped into USDC on the way (Arbitrum
  and Base, for a fee of about 0.3%);
- hands the wallet a transaction only after checking it (`_checked_*`): sent to a contract on our
  list, with the wallet's own address in it as the receiver, for USDC on Injective, costing no more
  than a route may, and with an approval of exactly the amount;
- keeps one row per transfer (`inflows`), from the quote to the arrival, so what came in through
  this site can be counted and shown (`summary`, on /stats);
- counts a transfer only after reading it on Injective itself: the provider names the transaction
  there, the chain's own receipt decides whether the USDC reached the wallet.

A transaction the page reports is checked against what that row handed out (sender, contract,
calldata), so nobody can claim a transfer that was not made here.

Off unless HALO_BRIDGE=on, and only where the market's quote is the network's USDC. Each provider
is asked from the server, so the page's content security policy stays as it is.

No `from __future__ import annotations` here: `_denied` hands FastAPI the onboarding module's names
to read a route's types by, so the request models below must be classes, not strings.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator

from . import alerts
from .context import AppContext
from .contracts import ErrorCode
from .limits import rejected
from .onboarding import NO_STORE, SessionIn, _ctx, _denied, _Deny, _limiter, _network, _require_session, _sha256, _write_tx, eth_to_inj

logger = logging.getLogger(__name__)

router = APIRouter()

USDC_DECIMALS = 6
QUOTE_TTL_MS = 3 * 60_000  # a quote is the wallet's to sign for this long
# A signed transfer may be reported this long after its quote ran out: the page that lost its
# connection, or its sign-in, tells us when it is back. What it reports is checked like any other.
LATE_REPORT_MS = 24 * 3_600_000
SOURCES_PER_MIN = 12  # per session
QUOTE_PER_MIN = 6  # per session
STATUS_PER_MIN = 40  # per session
OPEN_PER_WALLET = 10  # transfers sent and not yet settled, each one watched until it lands
CHECK_EVERY_MS = 5_000  # one transfer is looked up at most this often, whoever asks
SWEEP_S = 15  # the background pass over transfers nobody is watching
SLOW_AFTER_MS = 30 * 60_000  # after this long, once a minute
SLOW_EVERY_MS = 60_000
CHECK_AGAIN_MS = 10 * 60_000  # one that needs a person is still looked up, in case it lands late
FORGET_MS = 48 * 3_600_000
# Past this it needs a person: the money is with the wallet or the provider, never with us.
GIVE_UP_MS = {"circle": 3 * 3_600_000, "debridge": 3_600_000, "lifi": 3_600_000}
SOURCE_UNSEEN_MS = 30 * 60_000  # a reported transaction the source chain has never heard of
# A wallet may replace a transaction it sent (sped up: the same call again, at another fee). Then the
# reported one is never mined; where the token moved from the wallet to the same contract since, the
# replacement is found by that move and followed instead. A little under each chain's block time, so
# the blocks looked through reach back far enough.
BLOCK_S = {1: 12.0, 11155111: 12.0, 42161: 0.25, 421614: 0.25, 8453: 2.0, 84532: 2.0, 56: 0.4}
REPLACED_MARGIN_MS = 5 * 60_000  # how long before the report the replacement is looked for
LOGS_SPAN = 2_000  # blocks per eth_getLogs
LOGS_SPANS_MAX = 12
# Where a chain's usual public node refuses eth_getLogs (BNB Chain's and Base's do, 12-04), one that
# answers it, for that search only. HALO_BRIDGE_LOGS_RPC_<chain> names another; a private node set with
# HALO_BRIDGE_RPC_<chain> is asked before these.
LOGS_RPC = {56: "https://bsc-rpc.publicnode.com", 8453: "https://base-rpc.publicnode.com", 84532: "https://base-sepolia-rpc.publicnode.com"}
# The most a route may take off the amount, flat fees apart. A quote over it is refused.
MAX_COST = {"circle": Decimal("0.01"), "debridge": Decimal("0.03"), "lifi": Decimal("0.015")}
# A chain's own coin is swapped on the way and valued by a price feed that lags the market a little,
# so it may come out further from its worth, either way, than a dollar token does.
COIN_MAX_COST = Decimal("0.03")
MAX_GAIN = {False: Decimal("0.01"), True: Decimal("0.03")}  # by whether the source is a coin
HTTP_TIMEOUT_S = 12.0
MAX_BODY_BYTES = 400_000
USER_AGENT = "halo-trade-bridge/1.0"
SKIP_API = "https://api.skip.build"
DEBRIDGE_API = "https://dln.debridge.finance"
DEBRIDGE_STATS_API = "https://stats-api.dln.trade"
LIFI_API = "https://li.quest"
# The one call LI.FI's diamond is sent for its fast route:
# swapAndStartBridgeTokensViaPolymerCCTP(BridgeData, SwapData[], PolymerCCTPData). Its own fee is
# taken as the first "swap", so USDC that needs no swap comes through this call too.
LIFI_SEND = "0x17917a4e"
LIFI_SLIPPAGE = "0.005"  # what a swap on the way may slip before the transaction reverts instead
LIFI_FINALITY = (1000, 2000)  # Circle's fast and standard attestation
# Without a key of our own LI.FI answers this whole site about 75 quotes in two hours. One wallet takes
# no more than its share; once LI.FI says it was asked too often, it is left alone for a while.
LIFI_KEYLESS_PER_WALLET = 15
LIFI_KEYLESS_WINDOW_MS = 2 * 3_600_000
LIFI_REST_MS = 10 * 60_000
LIFI_SWAPS_MAX = 8
NATIVE = "0x" + "00" * 20  # how LI.FI names a chain's own coin
COIN_GAS_RESERVE = 3 * 10**14  # wei of a coin left in the wallet, for the network fee of the transfer itself
LATEST_ROUND = "0xfeaf968c"  # Chainlink's latestRoundData()
FEED_DECIMALS = 8
FEED_STALE_MS = 3_600_000  # a price older than this is not one to value a coin by
PRICE_KEEP_MS = 30_000
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
BALANCE_OF = "0x70a08231"
ALLOWANCE = "0xdd62ed3e"
APPROVE = "0x095ea7b3"
SUMMARY_RECENT = 12
OPEN_STATES = ("sent", "arriving")
DEBRIDGE_DONE = frozenset({"Fulfilled", "SentUnlock", "ClaimedUnlock"})
DEBRIDGE_GONE = frozenset({"OrderCancelled", "SentOrderCancel", "ClaimedOrderCancel"})
SKIP_BROKEN = frozenset({"STATE_COMPLETED_ERROR", "STATE_ABANDONED", "STATE_PENDING_ERROR"})

_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_DATA_RE = re.compile(r"(?:0x)?(?:[0-9a-fA-F]{2})+")
_AMOUNT_RE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,18})?")
_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,40}")


class BridgeUnavailable(Exception):
    """A provider or a chain's node could not be read, or answered with something we do not accept."""


@dataclass(frozen=True)
class Dest:
    evm_chain_id: int
    usdc: str  # lowercase
    rpc: str
    explorer_tx: str
    debridge_chain: Optional[str]  # deBridge's own number for Injective; None where it has no route
    lifi: bool = False  # LI.FI reaches it (it serves no test network)


@dataclass(frozen=True)
class Source:
    chain_id: int
    chain: str
    symbol: str
    token: str  # lowercase; NATIVE for the chain's own coin
    decimals: int
    provider: str  # "circle", "debridge" or "lifi"
    rpc: str  # ours to read with: may be a private endpoint, never sent to the page
    public_rpc: str  # what a wallet is told when it does not know the chain
    explorer: str
    native: str  # the coin gas is paid in
    fast: Optional[str] = None  # a second route for the same token, quicker and not free: "lifi"
    feed: Optional[str] = None  # for the chain's own coin: Chainlink's USD price feed there, which says what an amount is worth

    @property
    def key(self) -> str:
        return f"{self.chain_id}:{self.token}"

    @property
    def coin(self) -> bool:
        return self.token == NATIVE


DESTS: dict[str, Dest] = {
    "mainnet": Dest(1776, "0xa00c59ff5a080d2b954d0c75e46e22a0c371235a", "https://sentry.evm-rpc.injective.network", "https://blockscout.injective.network/tx/", "100000029", lifi=True),
    "testnet": Dest(1439, "0x0c382e685bbeefe5d3d9c29e29e341fee8e84c5d", "https://k8s.testnet.json-rpc.injective.network", "https://testnet.blockscout.injective.network/tx/", None),
}


def _source(chain_id: int, chain: str, symbol: str, token: str, decimals: int, provider: str, rpc: str, explorer: str, native: str, *,
            fast: Optional[str] = None, feed: Optional[str] = None) -> Source:
    return Source(chain_id, chain, symbol, token.lower(), decimals, provider, rpc, rpc, explorer, native, fast, feed.lower() if feed else None)


SOURCES: dict[str, tuple[Source, ...]] = {
    "mainnet": (
        _source(42161, "Arbitrum", "USDC", "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6, "circle", "https://arb1.arbitrum.io/rpc", "https://arbiscan.io", "ETH", fast="lifi"),
        _source(8453, "Base", "USDC", "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6, "circle", "https://mainnet.base.org", "https://basescan.org", "ETH", fast="lifi"),
        _source(1, "Ethereum", "USDC", "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", 6, "circle", "https://ethereum-rpc.publicnode.com", "https://etherscan.io", "ETH"),
        _source(56, "BNB Chain", "USDT", "0x55d398326f99059fF775485246999027B3197955", 18, "debridge", "https://bsc-dataseed.bnbchain.org", "https://bscscan.com", "BNB"),
        _source(56, "BNB Chain", "USDC", "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", 18, "debridge", "https://bsc-dataseed.bnbchain.org", "https://bscscan.com", "BNB"),
        # LI.FI only: swapped into USDC on the source chain, then moved as USDC. The feeds are Chainlink's
        # ETH / USD on each chain, from its own directory (data.chain.link).
        _source(42161, "Arbitrum", "USDT", "0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9", 6, "lifi", "https://arb1.arbitrum.io/rpc", "https://arbiscan.io", "ETH"),
        _source(42161, "Arbitrum", "ETH", NATIVE, 18, "lifi", "https://arb1.arbitrum.io/rpc", "https://arbiscan.io", "ETH", feed="0x639Fe6ab55C921f74e7fac1ee960C0B6293ba612"),
        _source(8453, "Base", "ETH", NATIVE, 18, "lifi", "https://mainnet.base.org", "https://basescan.org", "ETH", feed="0x50015f8b17fb2C290Dde41fDc246ed0dcEE93a8b"),
    ),
    "testnet": (
        _source(421614, "Arbitrum Sepolia", "USDC", "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d", 6, "circle", "https://sepolia-rollup.arbitrum.io/rpc", "https://sepolia.arbiscan.io", "ETH"),
        _source(84532, "Base Sepolia", "USDC", "0x036CbD53842c5426634e7929541eC2318f3dCF7e", 6, "circle", "https://sepolia.base.org", "https://sepolia.basescan.org", "ETH"),
        _source(11155111, "Ethereum Sepolia", "USDC", "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238", 6, "circle", "https://ethereum-sepolia-rpc.publicnode.com", "https://sepolia.etherscan.io", "ETH"),
    ),
}

# The only contracts a wallet is ever sent to, by chain. A provider that moves its contract makes
# quotes fail here until someone has looked and added the new one.
SKIP_MAINNET = frozenset({"0x400bb58033a7763a834199190b68f66a2661ae73"})
SKIP_TESTNET = frozenset({"0xd704dc9a8de1a82c674452192717dee531751818"})
CONTRACTS: dict[str, dict[int, frozenset[str]]] = {
    "circle": {
        42161: SKIP_MAINNET, 8453: SKIP_MAINNET, 1: SKIP_MAINNET,
        421614: SKIP_TESTNET, 84532: SKIP_TESTNET, 11155111: frozenset({"0xbf98725973f8f9e12981724b2a2c9bba94bf73c0"}),
    },
    # deBridge's own list (docs.debridge.com, "Deployed Contracts"): its router, which swaps into the
    # order's asset first (USDT), and DlnSource, which takes an order placed in that asset as it is (USDC).
    "debridge": {56: frozenset({"0x663dc15d3c1ac63ff12e45ab68fea3f0a883c251", "0xef4fb24ad0916217251f553c0596f8edc630eb66"})},
    # LI.FI's diamond, the same address on both (its own deployments list, github.com/lifinance/contracts).
    "lifi": {42161: frozenset({"0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae"}), 8453: frozenset({"0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae"})},
}
# What LI.FI's route moves across, whatever it was given: the source chain's USDC.
LIFI_USDC = {42161: "0xaf88d065e77c8cc2239327c5edb3a432268e5831", 8453: "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"}
# deBridge's flat fee, paid in the chain's coin with the transfer: twice what it asks today is the most we pass on.
DEBRIDGE_FLAT_FEE_MAX = {56: 10**16}
# What the network fee of each step may come to, in gas, with room: for the check, before a route that
# takes a flat fee in the chain's coin is offered, that the wallet holds that fee and the network's.
FEE_GAS = {"approve": 60_000, "send": 400_000}


def _word(value: "str | int") -> str:
    """One 32-byte calldata word, as 64 hex characters: an address or a number."""
    if isinstance(value, int):
        return f"{value:064x}"
    return value[2:].lower().rjust(64, "0")


def units(text: str, decimals: int) -> int:
    """A typed amount as base units, exactly. Refuses more decimals than the token has."""
    if not _AMOUNT_RE.fullmatch(text):
        raise ValueError("amount format")
    whole, _, fraction = text.partition(".")
    if len(fraction) > decimals:
        raise ValueError("too many decimals")
    return int(whole) * 10**decimals + int(fraction.ljust(decimals, "0") or "0")


def human(amount: "int | str", decimals: int) -> str:
    """Base units as a plain decimal, to at most six places, never rounded up."""
    value = (Decimal(int(amount)) / (Decimal(10) ** decimals)).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _as_usdc(amount: int, decimals: int) -> int:
    """A dollar token's base units as USDC's: what the amount would be with nothing taken off."""
    return amount * 10**USDC_DECIMALS // 10**decimals


def _int(value: Any) -> int:
    """A provider's number, given as a decimal string or a 0x one. Raises on anything else."""
    if isinstance(value, bool):
        raise ValueError("number")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, str) and value.startswith("0x"):
        return int(value, 16)
    raise ValueError("number")


def _data(value: Any) -> str:
    """Calldata as lowercase hex with 0x."""
    if not isinstance(value, str) or not _DATA_RE.fullmatch(value):
        raise ValueError("calldata")
    return "0x" + value.lower().removeprefix("0x")


def _data_hash(data: str) -> str:
    return "0x" + hashlib.sha256(bytes.fromhex(data[2:])).hexdigest()


def approval_data(spender: str, amount: int) -> str:
    """`approve(spender, amount)` for exactly this amount: the page never asks for more."""
    return APPROVE + _word(spender) + _word(amount)


@dataclass(frozen=True)
class Quote:
    provider: str
    amount_in: int
    expected_out: int
    min_out: int
    eta_s: int
    send_to: str
    send_data: str
    send_value: int  # wei sent with the call: a provider's flat fee, the coin itself when that is what is brought, or nothing
    provider_ref: Optional[str] = None
    flat_fee: int = 0  # the part of send_value that is a provider's fee on top of the amount


def _refuse(why: str) -> BridgeUnavailable:
    """The provider answered, and the answer is not one we will hand to a wallet."""
    logger.warning("a bridge route was refused: %s", why)
    return BridgeUnavailable(why)


def _ours(sent: Any, row: Any) -> bool:
    """Whether a source-chain transaction is the one this row handed out: from the wallet, to the contract, with the calldata."""
    try:
        return (
            str(sent["from"]).lower() == row["eth_address"]
            and str(sent.get("to") or "").lower() == row["send_to"]
            and _data_hash(_data(sent["input"])) == row["send_data_hash"]
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise BridgeUnavailable("source transaction shape") from exc


def _checked_circle(body: Any, source: Source, dest: Dest, wallet: str, amount: int) -> Quote:
    """Skip Go's answer for a Circle transfer, or a refusal. Nothing reaches the wallet unless every line holds."""
    try:
        (tx,) = body["txs"]
        evm = tx["evm_tx"]
        route = body["route"]
        to = str(evm["to"]).lower()
        data = _data(evm["data"])
        (approval,) = evm["required_erc20_approvals"]
        (operation,) = route["operations"]
        out = _int(route["amount_out"])
        least = _int(body.get("min_amount_out", route["amount_out"]))
        eta = int(route.get("estimated_route_duration_seconds") or 0)
    except (KeyError, TypeError, ValueError) as exc:
        raise _refuse(f"circle shape {type(exc).__name__}") from exc
    if str(evm.get("chain_id")) != str(source.chain_id) or to not in CONTRACTS["circle"].get(source.chain_id, ()):
        raise _refuse("circle contract not on the list")
    if str(evm.get("value") or "0") != "0":
        raise _refuse("circle asked for the chain's coin")
    if wallet[2:] not in data:
        raise _refuse("circle calldata does not name the wallet")
    if (str(approval.get("token_contract")).lower(), str(approval.get("spender")).lower(), str(approval.get("amount"))) != (source.token, to, str(amount)):
        raise _refuse("circle approval is not the amount to the contract")
    if (str(route.get("dest_asset_denom")).lower(), str(route.get("dest_asset_chain_id"))) != (dest.usdc, str(dest.evm_chain_id)):
        raise _refuse("circle destination is not Injective USDC")
    if (str(route.get("source_asset_denom")).lower(), str(route.get("source_asset_chain_id")), str(route.get("amount_in"))) != (source.token, str(source.chain_id), str(amount)):
        raise _refuse("circle source is not what was asked")
    if route.get("does_swap") or route.get("txs_required") != 1 or not ({"cctp_transfer", "cctp_transfer_v2"} & set(operation)):
        raise _refuse("circle route is more than one transfer")
    floor = _as_usdc(amount, source.decimals) * (1 - MAX_COST["circle"])
    if not floor <= least <= out <= _as_usdc(amount, source.decimals):
        raise _refuse("circle amount out of range")
    return Quote("circle", amount, out, least, max(eta, 20), to, data, 0)


def _checked_debridge(body: Any, source: Source, dest: Dest, wallet: str, amount: int) -> Quote:
    """deBridge's order for a transfer, or a refusal."""
    try:
        tx = body["tx"]
        to = str(tx["to"]).lower()
        data = _data(tx["data"])
        value = _int(tx["value"])
        flat = _int(body["fixFee"])
        estimation = body["estimation"]
        given, taken = estimation["srcChainTokenIn"], estimation["dstChainTokenOut"]
        out = _int(taken["amount"])
        order_id = str(body["orderId"]).lower()
        eta = int((body.get("order") or {}).get("approximateFulfillmentDelay") or 0)
    except (KeyError, TypeError, ValueError) as exc:
        raise _refuse(f"debridge shape {type(exc).__name__}") from exc
    if to not in CONTRACTS["debridge"].get(source.chain_id, ()):
        raise _refuse("debridge contract not on the list")
    if value != flat or not 0 <= flat <= DEBRIDGE_FLAT_FEE_MAX.get(source.chain_id, 0):
        raise _refuse("debridge flat fee out of range")
    if wallet[2:] not in data:
        raise _refuse("debridge calldata does not name the wallet")
    if (str(given.get("address")).lower(), str(given.get("amount"))) != (source.token, str(amount)):
        raise _refuse("debridge source is not what was asked")
    if (str(taken.get("address")).lower(), taken.get("decimals")) != (dest.usdc, USDC_DECIMALS):
        raise _refuse("debridge destination is not Injective USDC")
    if not _HASH_RE.fullmatch(order_id):
        raise _refuse("debridge order id")
    whole = _as_usdc(amount, source.decimals)
    if not whole * (1 - MAX_COST["debridge"]) <= out <= whole:
        raise _refuse("debridge amount out of range")
    return Quote("debridge", amount, out, out, max(eta, 10), to, data, flat, order_id, flat)


def _calldata_words(data: str) -> list[str]:
    """A call's arguments as 32-byte words, in hex. Raises when they are not whole words."""
    body = data[10:]
    if len(body) % 64:
        raise ValueError("calldata length")
    return [body[index:index + 64] for index in range(0, len(body), 64)]


def _offset(words: list[str], index: int) -> int:
    """A byte offset held in one word, as a count of words."""
    value = int(words[index], 16)
    if value % 32:
        raise ValueError("offset")
    return value // 32


def _checked_lifi(body: Any, source: Source, dest: Dest, wallet: str, amount: int, worth: int) -> Quote:
    """LI.FI's fast route (Polymer over Circle's burn-and-mint), or a refusal. `worth` is the amount
    in USDC's units: itself for a dollar token, by the chain's price feed for its coin.

    The transaction is one call to LI.FI's diamond. What that call will do is read from its own
    calldata, not taken from what LI.FI says about it: who receives and on which chain, what is
    taken from the wallet, the least that crosses, the fees that come off it, and where a leftover
    goes back to."""
    try:
        tx, estimate, action = body["transactionRequest"], body["estimate"], body["action"]
        to = str(tx["to"]).lower()
        data = _data(tx["data"])
        value = _int(tx.get("value") or "0x0")
        out = _int(estimate["toAmount"])
        eta = int(estimate.get("executionDuration") or 0)
        words = _calldata_words(data)
        bridge_at, swaps_at, polymer_at = (_offset(words, index) for index in range(3))
        # BridgeData: transactionId, bridge, integrator, referrer, sendingAssetId, receiver, minAmount, destinationChainId, hasSourceSwaps, hasDestinationCall.
        crossing, receiver = "0x" + words[bridge_at + 4][24:], "0x" + words[bridge_at + 5][24:]
        least_crossing, to_chain, calls_after = (int(words[bridge_at + index], 16) for index in (6, 7, 9))
        # SwapData[]: callTo, approveTo, sendingAssetId, receivingAssetId, fromAmount, callData, requiresDeposit. What each takes from the wallet.
        swaps = int(words[swaps_at], 16)
        if swaps > LIFI_SWAPS_MAX:
            raise ValueError("swaps")
        taken = []
        for index in range(swaps):
            swap = swaps_at + 1 + _offset(words, swaps_at + 1 + index)
            if int(words[swap + 6], 16):
                taken.append(("0x" + words[swap + 2][24:], int(words[swap + 4], 16)))
        # PolymerCCTPData: polymerTokenFee, maxCCTPFee, nonEVMReceiver, solanaReceiverATA, minFinalityThreshold, refundRecipient, hookData.
        polymer_fee, circle_fee, other_receiver, solana_receiver, finality = (int(words[polymer_at + index], 16) for index in range(5))
        refund_to = "0x" + words[polymer_at + 5][24:]
        hook_length = int(words[polymer_at + _offset(words, polymer_at + 6)], 16)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise _refuse(f"lifi shape {type(exc).__name__}") from exc
    if str(tx.get("chainId")) != str(source.chain_id) or to not in CONTRACTS["lifi"].get(source.chain_id, ()) or data[:10] != LIFI_SEND:
        raise _refuse("lifi contract or call not on the list")
    if value != (amount if source.coin else 0):
        raise _refuse("lifi sends another amount of the chain's coin")
    if not source.coin and str(estimate.get("approvalAddress")).lower() != to:
        raise _refuse("lifi approval is not to the contract")
    if body.get("tool") != "polymer":
        raise _refuse("lifi route is not the fast one")
    asked = (str(action.get("fromChainId")), str((action.get("fromToken") or {}).get("address")).lower(), str(action.get("fromAmount")), str(action.get("fromAddress")).lower())
    if asked != (str(source.chain_id), source.token, str(amount), wallet):
        raise _refuse("lifi source is not what was asked")
    given = (str(action.get("toChainId")), str((action.get("toToken") or {}).get("address")).lower(), str(action.get("toAddress")).lower())
    if given != (str(dest.evm_chain_id), dest.usdc, wallet):
        raise _refuse("lifi destination is not Injective USDC")
    if (receiver, to_chain, calls_after, crossing) != (wallet, dest.evm_chain_id, 0, LIFI_USDC.get(source.chain_id)):
        raise _refuse("lifi calldata sends it elsewhere")
    if other_receiver or solana_receiver or hook_length or refund_to != wallet or finality not in LIFI_FINALITY:
        raise _refuse("lifi calldata names another receiver")
    if taken != [(source.token, amount)]:
        raise _refuse("lifi calldata takes something other than the amount")
    least = least_crossing - polymer_fee - circle_fee  # what reaches the wallet if every swap slips all it may and every fee is charged in full
    floor = worth * (1 - (COIN_MAX_COST if source.coin else MAX_COST["lifi"]))
    if not floor <= least <= out <= worth * (1 + MAX_GAIN[source.coin]):
        raise _refuse("lifi amount out of range")
    return Quote("lifi", amount, out, least, max(eta, 10), to, data, value)


def _lifi_receive(body: Any, dest_chain: int) -> tuple[str, Optional[str]]:
    """What LI.FI knows of a transfer: ("done", the Injective transaction), ("refunded", None), ("broken", None) or ("pending", None)."""
    if not isinstance(body, dict):
        return "pending", None
    status = body.get("status")
    if status == "DONE" and body.get("substatus") == "REFUNDED":
        return "refunded", None
    if status == "DONE":
        receiving = body.get("receiving") if isinstance(body.get("receiving"), dict) else {}
        tx_hash = str(receiving.get("txHash") or "")
        if str(receiving.get("chainId")) == str(dest_chain) and _HASH_RE.fullmatch(tx_hash):
            return "done", tx_hash.lower()
        return "broken", None  # finished, and not on Injective
    return ("broken", None) if status == "FAILED" else ("pending", None)


def _skip_receive(body: Any, dest_chain: int) -> tuple[str, Optional[str]]:
    """What Skip Go knows of a transfer: ("done", the Injective transaction), ("broken", None) or ("pending", None)."""
    transfers = body.get("transfers") if isinstance(body, dict) else None
    if not isinstance(transfers, list) or not transfers or not isinstance(transfers[0], dict):
        return "pending", None
    first = transfers[0]
    for hop in first.get("transfer_sequence") or ():
        # The hop is named for the route's version: "cctp_transfer_v2" today, "cctp_transfer" in Skip Go's own examples.
        info = next((value for name, value in hop.items() if name.startswith("cctp_transfer")), None) if isinstance(hop, dict) else None
        receive = ((info if isinstance(info, dict) else {}).get("txs") or {}).get("receive_tx") or {}
        tx_hash = str(receive.get("tx_hash") or "")
        if str(receive.get("chain_id")) == str(dest_chain) and _HASH_RE.fullmatch(tx_hash):
            return "done", tx_hash.lower()
    return ("broken", None) if first.get("state") in SKIP_BROKEN else ("pending", None)


def service(state: Any) -> "Bridge":
    """The one bridge of an app, made on first use."""
    bridge = getattr(state, "bridge", None)
    if bridge is None:
        bridge = state.bridge = Bridge(state.ctx)
    return bridge


class Bridge:
    """Route providers and chain nodes, read through one client. A test gives it a mock transport."""

    def __init__(self, ctx: AppContext, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.ctx = ctx
        self._http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False, transport=transport, headers={"User-Agent": USER_AGENT})
        self._locks: dict[str, asyncio.Lock] = {}
        self._prices: dict[int, tuple[int, Decimal]] = {}  # a coin's price by chain, kept for a moment
        self._lifi_asked: dict[str, list[int]] = {}  # when each wallet asked LI.FI, while we have no key
        self._lifi_rest_until = 0
        dest = DESTS.get(ctx.settings.network)
        if dest is not None:
            dest = replace(dest, rpc=os.environ.get("HALO_BRIDGE_INJ_EVM_RPC", dest.rpc))
        self.dest: Optional[Dest] = dest
        listed = SOURCES.get(ctx.settings.network, ())
        reaches = {"circle": True, "debridge": bool(dest and dest.debridge_chain), "lifi": bool(dest and dest.lifi)}
        self.sources: tuple[Source, ...] = tuple(
            replace(source, rpc=os.environ.get(f"HALO_BRIDGE_RPC_{source.chain_id}", source.rpc), fast=source.fast if source.fast and reaches[source.fast] else None)
            for source in listed
            if reaches[source.provider]
        )
        self._logs_rpc: dict[int, str] = {
            source.chain_id: os.environ.get(f"HALO_BRIDGE_LOGS_RPC_{source.chain_id}")
            or (source.rpc if f"HALO_BRIDGE_RPC_{source.chain_id}" in os.environ else LOGS_RPC.get(source.chain_id, source.rpc))
            for source in self.sources
        }

    async def aclose(self) -> None:
        await self._http.aclose()

    def source(self, chain_id: int, token: str) -> Optional[Source]:
        return next((source for source in self.sources if source.chain_id == chain_id and source.token == token.lower()), None)

    def source_of(self, row: Any) -> Optional[Source]:
        return self.source(row["source_chain"], row["source_token"])

    async def on(self) -> bool:
        """Whether USDC can be brought in here: switched on, on a network with routes, and for the asset this market is in."""
        if not self.ctx.settings.bridge_on or self.dest is None or not self.sources:
            return False
        if self.ctx.settings.chain_backend == "mock":
            return True  # no real market to compare with: the development chain
        market = await self.ctx.chain.market()
        return market.quote_denom.lower() == f"erc20:{self.dest.usdc}"

    # Reading.

    async def _fetch(self, method: str, url: str, *, params: Optional[dict[str, Any]] = None, body: Any = None, headers: Optional[dict[str, str]] = None) -> tuple[int, Any]:
        try:
            async with self._http.stream(method, url, params=params, json=body, headers=headers) as response:
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw += chunk
                    if len(raw) > MAX_BODY_BYTES:
                        raise BridgeUnavailable("response too large")
                status = response.status_code
        except httpx.HTTPError as exc:
            raise BridgeUnavailable(type(exc).__name__) from exc
        if not raw:
            return status, None
        try:
            return status, json.loads(raw)
        except ValueError as exc:
            raise BridgeUnavailable("not json") from exc

    async def _rpc(self, url: str, method: str, params: list[Any]) -> Any:
        status, body = await self._fetch("POST", url, body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if status != 200 or not isinstance(body, dict) or "error" in body or "result" not in body:
            raise BridgeUnavailable(f"rpc {method}")
        return body["result"]

    async def _call_number(self, source: Source, data: str) -> Optional[int]:
        try:
            return int(await self._rpc(source.rpc, "eth_call", [{"to": source.token, "data": data}, "latest"]), 16)
        except (BridgeUnavailable, TypeError, ValueError):
            return None

    def least(self, provider: str) -> Decimal:
        """The smallest transfer a route takes, in dollars."""
        settings = self.ctx.settings
        return {"debridge": settings.bridge_debridge_min_usd, "lifi": settings.bridge_lifi_min_usd}.get(provider, settings.bridge_min_usd)

    async def coin_price(self, source: Source) -> Decimal:
        """What one whole coin of the source's chain is worth in dollars, by Chainlink's feed on that
        chain. A feed that cannot be read, or whose price is old, is no price at all."""
        now = self.ctx.clock()
        kept = self._prices.get(source.chain_id)
        if kept is not None and now - kept[0] < PRICE_KEEP_MS:
            return kept[1]
        raw = await self._rpc(source.rpc, "eth_call", [{"to": source.feed, "data": LATEST_ROUND}, "latest"])
        try:
            if len(raw) != 2 + 5 * 64:
                raise ValueError("length")
            answer, updated = int(raw[66:130], 16), int(raw[194:258], 16)  # roundId, answer, startedAt, updatedAt, answeredInRound
        except (TypeError, ValueError) as exc:
            raise BridgeUnavailable("price feed shape") from exc
        if not 0 < answer < 2**127 or now - updated * 1000 > FEED_STALE_MS:
            raise BridgeUnavailable("price feed has no fresh price")
        price = Decimal(answer) / Decimal(10) ** FEED_DECIMALS
        self._prices[source.chain_id] = (now, price)
        return price

    async def worth(self, source: Source, amount: int) -> int:
        """An amount of the source in USDC's units: itself for a dollar token, by the chain's price for its coin."""
        if not source.coin:
            return _as_usdc(amount, source.decimals)
        return int(Decimal(amount) * await self.coin_price(source) * 10**USDC_DECIMALS / Decimal(10) ** source.decimals)

    async def balances(self, wallet: str) -> list[dict[str, Any]]:
        """What the wallet holds on each chain it could bring from. A chain that cannot be read says null, and can still be used.
        A coin whose price cannot be read is left out this time: there is nothing to value it by."""

        async def coin(source: Source) -> Optional[int]:
            try:
                return int(await self._rpc(source.rpc, "eth_getBalance", [wallet, "latest"]), 16)
            except (BridgeUnavailable, TypeError, ValueError):
                return None

        async def held_of(source: Source) -> Optional[int]:
            return None if source.coin else await self._call_number(source, BALANCE_OF + _word(wallet))

        async def price_of(source: Source) -> Optional[Decimal]:
            try:
                return await self.coin_price(source)
            except BridgeUnavailable:
                return None

        chains = {source.chain_id: source for source in self.sources}
        priced = [source for source in self.sources if source.coin]
        held, coins, prices = await asyncio.gather(
            asyncio.gather(*(held_of(source) for source in self.sources)),
            asyncio.gather(*(coin(source) for source in chains.values())),
            asyncio.gather(*(price_of(source) for source in priced)),
        )
        gas = dict(zip(chains, coins))
        price = {source.chain_id: found for source, found in zip(priced, prices)}
        settings = self.ctx.settings
        out = []
        for source, balance in zip(self.sources, held):
            if source.coin:
                if price[source.chain_id] is None:
                    continue
                balance = gas[source.chain_id]
            out.append({
                "chain_id": source.chain_id, "chain": source.chain, "symbol": source.symbol, "token": source.token, "decimals": source.decimals,
                "provider": source.provider,
                "balance": None if balance is None else human(balance, source.decimals),
                "has_gas": None if gas[source.chain_id] is None else gas[source.chain_id] > 0,
                "native": source.native, "min_usd": str(self.least(source.provider)), "max_usd": str(settings.bridge_max_usd),
                # The chain's own coin: what one is worth, for the page to turn dollars into an amount, and what to leave for the network fee.
                "coin": source.coin, "usd_price": str(price[source.chain_id]) if source.coin else None,
                "gas_reserve": human(COIN_GAS_RESERVE, source.decimals) if source.coin else None,
                # A quicker route for the same token, which is not free: its own minimum.
                "fast": {"min_usd": str(self.least(source.fast))} if source.fast else None,
                # What a wallet that has never seen this chain needs to add it.
                "wallet_chain": {"name": source.chain, "rpc": source.public_rpc, "explorer": source.explorer, "native": source.native},
            })
        return out

    async def allowance(self, source: Source, wallet: str, spender: str) -> Optional[int]:
        return await self._call_number(source, ALLOWANCE + _word(wallet) + _word(spender))

    async def coin_short(self, source: Source, wallet: str, value: int, approve: bool) -> Optional[tuple[int, int]]:
        """(need, has) in the chain's coin when the wallet holds less than `value` sent with the transfer
        plus the network fee of its steps; None when it holds enough or that cannot be read."""
        try:
            has, price = await asyncio.gather(
                self._rpc(source.rpc, "eth_getBalance", [wallet, "latest"]), self._rpc(source.rpc, "eth_gasPrice", []),
            )
            has, price = int(has, 16), int(price, 16)
        except (BridgeUnavailable, TypeError, ValueError):
            return None
        gas = FEE_GAS["send"] + (FEE_GAS["approve"] if approve else 0)
        need = value + price * gas * 12 // 10
        need = -(-need // 10**12) * 10**12  # to six places, up: what the page shows is enough
        return (need, has) if has < need else None

    # Asking for a route.

    async def quote(self, source: Source, wallet: str, amount: int, *, fast: bool = False, worth: Optional[int] = None) -> Quote:
        """A checked transfer over the source's own route, or over its quicker one when `fast` and it has one."""
        if self.dest is None:
            raise BridgeUnavailable("no destination")
        provider = source.fast if fast and source.fast else source.provider
        if provider == "circle":
            return await self._quote_circle(source, self.dest, wallet, amount)
        if provider == "lifi":
            return await self._quote_lifi(source, self.dest, wallet, amount, await self.worth(source, amount) if worth is None else worth)
        return await self._quote_debridge(source, self.dest, wallet, amount)

    def _skip_headers(self) -> Optional[dict[str, str]]:
        key = self.ctx.settings.bridge_skip_key
        return {"authorization": key} if key else None

    async def _quote_circle(self, source: Source, dest: Dest, wallet: str, amount: int) -> Quote:
        status, body = await self._fetch("POST", f"{SKIP_API}/v2/fungible/msgs_direct", headers=self._skip_headers(), body={
            "source_asset_denom": source.token, "source_asset_chain_id": str(source.chain_id),
            "dest_asset_denom": dest.usdc, "dest_asset_chain_id": str(dest.evm_chain_id), "amount_in": str(amount),
            "chain_ids_to_addresses": {str(source.chain_id): wallet, str(dest.evm_chain_id): wallet},
            "slippage_tolerance_percent": "1", "allow_multi_tx": False, "smart_relay": True, "bridges": ["CCTP"],
        })
        if status == 404:
            raise _Deny(409, "ROUTE_UNAVAILABLE")
        if status != 200:
            raise BridgeUnavailable(f"skip {status}")
        return _checked_circle(body, source, dest, wallet, amount)

    async def _quote_debridge(self, source: Source, dest: Dest, wallet: str, amount: int) -> Quote:
        params = {
            "srcChainId": str(source.chain_id), "srcChainTokenIn": source.token, "srcChainTokenInAmount": str(amount),
            "dstChainId": dest.debridge_chain, "dstChainTokenOut": dest.usdc, "dstChainTokenOutAmount": "auto",
            "dstChainTokenOutRecipient": wallet, "srcChainOrderAuthorityAddress": wallet, "dstChainOrderAuthorityAddress": wallet,
            "prependOperatingExpenses": "false",
        }
        if self.ctx.settings.bridge_debridge_referral:
            params["referralCode"] = self.ctx.settings.bridge_debridge_referral
        status, body = await self._fetch("GET", f"{DEBRIDGE_API}/v1.0/dln/order/create-tx", params=params)
        if status == 200:
            return _checked_debridge(body, source, dest, wallet, amount)
        if isinstance(body, dict) and body.get("errorId") == "COMPLIANCE_ADDRESS_BLOCKED":
            raise _Deny(403, "ROUTE_REFUSED")  # deBridge will not serve this address. Ours to pass on, not to argue.
        if 400 <= status < 500:
            raise _Deny(409, "ROUTE_UNAVAILABLE")
        raise BridgeUnavailable(f"debridge {status}")

    def _lifi_headers(self) -> Optional[dict[str, str]]:
        key = self.ctx.settings.bridge_lifi_key
        return {"x-lifi-api-key": key} if key else None

    async def _quote_lifi(self, source: Source, dest: Dest, wallet: str, amount: int, worth: int) -> Quote:
        now = self.ctx.clock()
        if now < self._lifi_rest_until:
            raise _Deny(503, "ROUTE_BUSY")
        if not self.ctx.settings.bridge_lifi_key:
            asked = [at for at in self._lifi_asked.get(wallet, ()) if now - at < LIFI_KEYLESS_WINDOW_MS]
            if len(asked) >= LIFI_KEYLESS_PER_WALLET:
                raise _Deny(429, "ROUTE_BUSY")
            if len(self._lifi_asked) > 5_000:
                self._lifi_asked = {who: times for who, times in self._lifi_asked.items() if times and now - times[-1] < LIFI_KEYLESS_WINDOW_MS}
            self._lifi_asked[wallet] = [*asked, now]
        status, body = await self._fetch("GET", f"{LIFI_API}/v1/quote", headers=self._lifi_headers(), params={
            "fromChain": str(source.chain_id), "toChain": str(dest.evm_chain_id), "fromToken": source.token, "toToken": dest.usdc, "fromAmount": str(amount),
            "fromAddress": wallet, "toAddress": wallet, "order": "FASTEST", "allowBridges": "polymer", "slippage": LIFI_SLIPPAGE,
            "integrator": self.ctx.settings.bridge_lifi_integrator,
        })
        if status == 200:
            return _checked_lifi(body, source, dest, wallet, amount, worth)
        if status == 429:  # asked too often: by this site as a whole, without a key of our own
            self._lifi_rest_until = now + LIFI_REST_MS
            await alerts.raise_alert(
                self.ctx, level="warning", kind="bridge_lifi_limited", user_id=None,
                detail=f"key={'yes' if self.ctx.settings.bridge_lifi_key else 'no'}", dedupe_key=f"bridge_lifi_limited:{now // 3_600_000}",
            )
            raise _Deny(503, "ROUTE_BUSY")
        if status >= 500:
            raise BridgeUnavailable(f"lifi {status}")
        raise _Deny(409, "ROUTE_UNAVAILABLE")

    # Following a transfer to its arrival.

    async def _set(self, inflow_id: str, **fields: Any) -> None:
        fields["updated_ms"] = self.ctx.clock()
        names = ", ".join(f"{name}=?" for name in fields)
        async with _write_tx(self.ctx) as db:
            db.execute(f"UPDATE inflows SET {names} WHERE id=?", (*fields.values(), inflow_id))

    async def advance(self, inflow_id: str) -> None:
        """Look once at where a transfer is, unless it was looked at a moment ago. Never raises: a
        node or provider that cannot be read leaves the row as it was, to be read again."""
        lock = self._locks.setdefault(inflow_id, asyncio.Lock())
        async with lock:
            row = self.ctx.db.execute("SELECT * FROM inflows WHERE id=?", (inflow_id,)).fetchone()
            now = self.ctx.clock()
            if row is None or row["state"] not in (*OPEN_STATES, "check") or now - (row["checked_ms"] or 0) < CHECK_EVERY_MS:
                return
            await self._set(inflow_id, checked_ms=now)
            try:
                await self._look(row, now)
            except BridgeUnavailable as exc:
                logger.info("inflow %s could not be read this time: %s", inflow_id, exc)
            except Exception:
                logger.exception("inflow %s: an unexpected answer", inflow_id)
        if not lock.locked():
            self._locks.pop(inflow_id, None)

    async def _look(self, row: Any, now: int) -> None:
        source = self.source_of(row)
        if source is None or self.dest is None:
            return
        state = row["state"]
        try:
            if state == "sent":
                state = await self._look_source(row, source, now)  # its arrival is the next look's: no provider knows it this soon
            elif row["source_tx"]:
                state = await self._look_arrival(row, source, self.dest, now) or state
        finally:  # a node or provider that cannot be read for hours is no reason to wait without telling anyone
            if state in OPEN_STATES and now - (row["sent_ms"] or now) > GIVE_UP_MS[row["provider"]]:
                await self._needs_person(row, "TIMED_OUT")

    async def _look_source(self, row: Any, source: Source, now: int) -> str:
        """The reported transaction on its own chain: is it the one this row handed out, and did it go through."""
        sent = await self._rpc(source.rpc, "eth_getTransactionByHash", [row["source_tx"]])
        if sent is None:
            if now - row["sent_ms"] <= SOURCE_UNSEEN_MS:
                return "sent"
            replaced = await self._replacement(row, source)
            if replaced is not None:
                try:
                    await self._set(row["id"], source_tx=replaced)
                    logger.info("inflow %s: its transaction was replaced by %s", row["id"], replaced)
                    return "sent"  # the next look reads the replacement
                except sqlite3.IntegrityError:
                    pass  # already another transfer's
            await self._set(row["id"], state="failed", detail="SOURCE_NOT_FOUND")
            await alerts.raise_alert(
                self.ctx, level="warning", kind="inflow_unseen", user_id=None,
                detail=f"id={row['id']} provider={row['provider']} chain={row['source_chain']}", dedupe_key=f"inflow_unseen:{row['id']}",
            )
            return "failed"
        if not _ours(sent, row):
            await self._set(row["id"], state="failed", detail="TX_MISMATCH")
            return "failed"
        receipt = await self._rpc(source.rpc, "eth_getTransactionReceipt", [row["source_tx"]])
        if receipt is None:
            return "sent"
        if receipt.get("status") != "0x1":
            await self._set(row["id"], state="failed", detail="SOURCE_REVERTED")
            return "failed"
        await self._set(row["id"], state="arriving")
        if row["provider"] == "circle":
            await self._skip_track(row, source)
        return "arriving"

    async def _replacement(self, row: Any, source: Source) -> Optional[str]:
        """The wallet's own replacement for a reported transaction the chain does not know: the same
        call to the same contract, found by the token's move from the wallet to that contract since
        the report. A coin sent with the call leaves no such trace: none is looked for."""
        if source.coin:
            return None
        rpc = self._logs_rpc.get(source.chain_id, source.rpc)  # one node for the whole search, so its blocks agree
        try:
            latest = int(await self._rpc(rpc, "eth_blockNumber", []), 16)
            stamp = int((await self._rpc(rpc, "eth_getBlockByNumber", [hex(latest), False]))["timestamp"], 16)
        except (KeyError, TypeError, ValueError) as exc:
            raise BridgeUnavailable("block shape") from exc
        back_s = max(0, stamp - (row["sent_ms"] - REPLACED_MARGIN_MS) // 1000)
        first = max(0, latest - int(back_s / BLOCK_S.get(source.chain_id, 1.0)) - 1)
        topics = [TRANSFER_TOPIC, "0x" + _word(row["eth_address"]), "0x" + _word(row["send_to"])]
        for start in range(first, min(latest + 1, first + LOGS_SPAN * LOGS_SPANS_MAX), LOGS_SPAN):
            logs = await self._rpc(rpc, "eth_getLogs", [{
                "address": source.token, "topics": topics, "fromBlock": hex(start), "toBlock": hex(min(latest, start + LOGS_SPAN - 1)),
            }])
            for log in logs if isinstance(logs, list) else ():
                found = str(log.get("transactionHash") or "").lower() if isinstance(log, dict) else ""
                if not _HASH_RE.fullmatch(found) or found == row["source_tx"]:
                    continue
                sent = await self._rpc(rpc, "eth_getTransactionByHash", [found])
                if sent is not None and _ours(sent, row):
                    return found
        return None

    async def _skip_track(self, row: Any, source: Source) -> None:
        """Skip Go follows a transfer it was told of. Asking twice is harmless."""
        try:
            await self._fetch("POST", f"{SKIP_API}/v2/tx/track", headers=self._skip_headers(), body={"tx_hash": row["source_tx"], "chain_id": str(source.chain_id)})
        except BridgeUnavailable:
            pass

    async def _look_arrival(self, row: Any, source: Source, dest: Dest, now: int) -> Optional[str]:
        if row["provider"] == "circle":
            status, body = await self._fetch("GET", f"{SKIP_API}/v2/tx/status", headers=self._skip_headers(), params={"tx_hash": row["source_tx"], "chain_id": str(source.chain_id)})
            if status == 404:
                await self._skip_track(row, source)
                return None
            if status != 200:
                raise BridgeUnavailable(f"skip status {status}")
            known, dest_tx = _skip_receive(body, dest.evm_chain_id)
            if known == "broken":
                return await self._needs_person(row, "PROVIDER_ERROR")
        elif row["provider"] == "lifi":
            status, body = await self._fetch("GET", f"{LIFI_API}/v1/status", headers=self._lifi_headers(), params={
                "txHash": row["source_tx"], "fromChain": str(source.chain_id), "toChain": str(dest.evm_chain_id), "bridge": "polymer",
            })
            if status in (400, 404):
                return None  # not indexed yet
            if status != 200:
                raise BridgeUnavailable(f"lifi status {status}")
            known, dest_tx = _lifi_receive(body, dest.evm_chain_id)
            if known == "refunded":
                await self._set(row["id"], state="failed", detail="CANCELLED")  # the funds went back to the wallet on the source chain
                return "failed"
            if known == "broken":
                return await self._needs_person(row, "PROVIDER_ERROR")
        else:
            status, body = await self._fetch("GET", f"{DEBRIDGE_API}/v1.0/dln/order/{row['provider_ref']}/status")
            if status == 404:
                return None  # not indexed yet
            if status != 200 or not isinstance(body, dict):
                raise BridgeUnavailable(f"debridge status {status}")
            if body.get("status") in DEBRIDGE_GONE:
                await self._set(row["id"], state="failed", detail="CANCELLED")  # deBridge returns the money on the source chain
                return "failed"
            dest_tx = None
            if body.get("status") in DEBRIDGE_DONE:
                status, order = await self._fetch("GET", f"{DEBRIDGE_STATS_API}/api/Orders/{row['provider_ref']}")
                found = str((((order or {}).get("fulfilledDstEventMetadata") or {}).get("transactionHash") or {}).get("stringValue") or "") if status == 200 and isinstance(order, dict) else ""
                dest_tx = found.lower() if _HASH_RE.fullmatch(found) else None
        if dest_tx is None:
            return None
        return await self._look_receipt(row, dest, dest_tx, now)

    async def _look_receipt(self, row: Any, dest: Dest, dest_tx: str, now: int) -> Optional[str]:
        """The provider named a transaction on Injective. Whether USDC reached the wallet in it is the chain's to say."""
        receipt = await self._rpc(dest.rpc, "eth_getTransactionReceipt", [dest_tx])
        if receipt is None:
            return None
        arrived = 0
        try:
            if receipt.get("status") == "0x1":
                for log in receipt.get("logs") or ():
                    topics = log.get("topics") or ()
                    if str(log.get("address")).lower() == dest.usdc and len(topics) == 3 and topics[0] == TRANSFER_TOPIC and topics[2][-40:].lower() == row["eth_address"][2:]:
                        arrived += int(log["data"], 16)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise BridgeUnavailable("receipt shape") from exc
        if arrived < int(row["min_out"]):
            return await self._needs_person(row, "ARRIVAL_MISMATCH")
        try:
            await self._set(row["id"], state="arrived", detail=None, dest_tx=dest_tx, amount_out=str(arrived), arrived_ms=now)
        except sqlite3.IntegrityError:  # another row already counted this transaction
            return await self._needs_person(row, "ARRIVAL_MISMATCH")
        return "arrived"

    async def _needs_person(self, row: Any, why: str) -> str:
        if row["state"] != "check" or row["detail"] != why:
            await self._set(row["id"], state="check", detail=why)
            await alerts.raise_alert(
                self.ctx, level="warning", kind="inflow_check", user_id=None,
                detail=f"id={row['id']} why={why} provider={row['provider']} chain={row['source_chain']}", dedupe_key=f"inflow_check:{row['id']}:{why}",
            )
        return "check"

    def _due(self, row: Any, now: int) -> bool:
        age = now - (row["sent_ms"] or now)
        if row["state"] == "check":
            every = CHECK_AGAIN_MS
            if age > FORGET_MS:
                return False
        else:
            every = CHECK_EVERY_MS if age < SLOW_AFTER_MS else SLOW_EVERY_MS
        return now - (row["checked_ms"] or 0) >= every

    async def sweep(self) -> int:
        """One pass over every transfer still on its way, watched or not. Returns how many were looked at."""
        now = self.ctx.clock()
        rows = self.ctx.db.execute("SELECT id, state, sent_ms, checked_ms FROM inflows WHERE state IN ('sent','arriving','check')").fetchall()
        due = [row["id"] for row in rows if self._due(row, now)]
        for inflow_id in due:
            await self.advance(inflow_id)
        return len(due)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.sweep()
            except Exception:
                logger.exception("the inflow sweep failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=SWEEP_S)
            except asyncio.TimeoutError:
                pass


# What the page sees.


def _view(bridge: Bridge, row: Any) -> dict[str, Any]:
    source = bridge.source_of(row)
    dest = bridge.dest
    decimals = source.decimals if source else USDC_DECIMALS
    return {
        "id": row["id"], "state": row["state"], "detail": row["detail"], "provider": row["provider"],
        "chain_id": row["source_chain"], "chain": source.chain if source else str(row["source_chain"]), "symbol": source.symbol if source else "",
        "amount_in": human(row["amount_in"], decimals), "expected_out": human(row["expected_out"], USDC_DECIMALS),
        "amount_out": None if row["amount_out"] is None else human(row["amount_out"], USDC_DECIMALS),
        "source_tx": row["source_tx"], "source_url": f"{source.explorer}/tx/{row['source_tx']}" if source and row["source_tx"] else None,
        "dest_tx": row["dest_tx"], "dest_url": f"{dest.explorer_tx}{row['dest_tx']}" if dest and row["dest_tx"] else None,
        "sent_ms": row["sent_ms"], "arrived_ms": row["arrived_ms"],
    }


def summary(ctx: AppContext) -> Optional[dict[str, Any]]:
    """What came in through this site, for /stats: totals, by source chain, and the newest transfers as
    transactions only. No wallet is named; each transaction is public on its chain. None when the
    feature is off and nothing ever came in."""
    db = ctx.db
    total = db.execute("SELECT COUNT(*) AS n, COUNT(DISTINCT eth_address) AS wallets FROM inflows WHERE state='arrived'").fetchone()
    if not ctx.settings.bridge_on and total["n"] == 0:
        return None
    names = {source.chain_id: source for source in SOURCES.get(ctx.settings.network, ())}
    dest = DESTS.get(ctx.settings.network)
    rows = db.execute("SELECT source_chain, source_tx, dest_tx, amount_out, arrived_ms FROM inflows WHERE state='arrived' ORDER BY arrived_ms DESC").fetchall()
    arrived = sum(int(row["amount_out"]) for row in rows)
    by_chain: dict[int, list[int]] = {}
    for row in rows:
        entry = by_chain.setdefault(row["source_chain"], [0, 0])
        entry[0] += int(row["amount_out"])
        entry[1] += 1
    # Of the wallets that brought USDC in, how many went on to open a trading account here.
    went_on = db.execute("SELECT COUNT(DISTINCT i.eth_address) FROM inflows i JOIN users u ON u.eth_address=i.eth_address WHERE i.state='arrived'").fetchone()[0]
    return {
        "usd": human(arrived, USDC_DECIMALS), "transfers": total["n"], "wallets": total["wallets"], "wallets_onboarded": went_on,
        "on_the_way": db.execute("SELECT COUNT(*) FROM inflows WHERE state IN ('sent','arriving')").fetchone()[0],
        "by_chain": [
            {"chain": names[chain].chain if chain in names else str(chain), "usd": human(amount, USDC_DECIMALS), "transfers": count}
            for chain, (amount, count) in sorted(by_chain.items(), key=lambda item: -item[1][0])
        ],
        "recent": [
            {
                "at_ms": row["arrived_ms"], "chain": names[row["source_chain"]].chain if row["source_chain"] in names else str(row["source_chain"]),
                "usd": human(row["amount_out"], USDC_DECIMALS),
                "source_url": f"{names[row['source_chain']].explorer}/tx/{row['source_tx']}" if row["source_chain"] in names else None,
                "dest_url": f"{dest.explorer_tx}{row['dest_tx']}" if dest else None,
            }
            for row in rows[:SUMMARY_RECENT]
        ],
    }


# Routes.


class QuoteIn(SessionIn):
    chain_id: int = Field(ge=1, le=2**31)
    token: str = Field(max_length=42)
    amount: str = Field(max_length=32)  # a decimal in the token's own units, as typed
    fast: bool = False  # the source's quicker route, where it has one

    @field_validator("token")
    @classmethod
    def _token(cls, value: str) -> str:
        if not _ADDR_RE.fullmatch(value):
            raise ValueError("token format")
        return value.lower()


class InflowIn(SessionIn):
    id: str = Field(max_length=40)

    @field_validator("id")
    @classmethod
    def _inflow_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("id format")
        return value


class SentIn(InflowIn):
    tx_hash: str = Field(max_length=66)

    @field_validator("tx_hash")
    @classmethod
    def _hash(cls, value: str) -> str:
        if not _HASH_RE.fullmatch(value):
            raise ValueError("hash format")
        return value.lower()


async def _signed_in(request: Request, body: SessionIn, limiter: str, per_min: int) -> tuple[AppContext, Bridge, str, int]:
    """The wallet behind a call, on a network and a market where USDC can be brought in."""
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    _require_session(ctx, eth_to_inj(body.eth_address), body.session, now)
    if not _limiter(request, limiter, per_min).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={per_min}")
    bridge = service(request.app.state)
    if not await bridge.on():
        raise _Deny(404, "BRIDGE_OFF")
    return ctx, bridge, body.eth_address, now


def _own(ctx: AppContext, wallet: str, inflow_id: str) -> Any:
    row = ctx.db.execute("SELECT * FROM inflows WHERE id=? AND eth_address=?", (inflow_id, wallet)).fetchone()
    if row is None:
        raise _Deny(404, "INFLOW_NOT_FOUND")
    return row


@router.post("/bridge/sources")
@_denied
async def bridge_sources(request: Request, body: SessionIn) -> JSONResponse:
    """Where this wallet could bring USDC from, what it holds there, and its transfers still on the way."""
    ctx, bridge, wallet, _now = await _signed_in(request, body, "bridge_sources_limiter", SOURCES_PER_MIN)
    rows = ctx.db.execute(
        "SELECT * FROM inflows WHERE eth_address=? AND state IN ('sent','arriving','check','arrived','failed') ORDER BY created_ms DESC LIMIT 5", (wallet,)
    ).fetchall()
    assert bridge.dest is not None
    return JSONResponse({
        "ok": True, "sources": await bridge.balances(wallet), "transfers": [_view(bridge, row) for row in rows],
        "dest": {"chain_id": bridge.dest.evm_chain_id, "usdc": bridge.dest.usdc}, "quote_ttl_ms": QUOTE_TTL_MS,
    }, headers=NO_STORE)


@router.post("/bridge/quote")
@_denied
async def bridge_quote(request: Request, body: QuoteIn) -> JSONResponse:
    """A checked transfer for the wallet to sign: at most an approval of exactly the amount, then the send."""
    ctx, bridge, wallet, now = await _signed_in(request, body, "bridge_quote_limiter", QUOTE_PER_MIN)
    source = bridge.source(body.chain_id, body.token)
    if source is None:
        raise _Deny(400, "SOURCE_UNKNOWN")
    try:
        amount = units(body.amount, source.decimals)
    except ValueError:
        raise _Deny(400, "AMOUNT_INVALID") from None
    if body.fast and not source.fast:
        raise _Deny(400, "SOURCE_UNKNOWN")
    settings = ctx.settings
    provider = source.fast if body.fast else source.provider
    least = bridge.least(provider)
    try:
        worth = await bridge.worth(source, amount)  # a coin is valued by its chain's price feed before any provider is asked
    except BridgeUnavailable:
        raise _Deny(503, "BRIDGE_UNAVAILABLE") from None
    dollars = Decimal(worth) / Decimal(10) ** USDC_DECIMALS
    if dollars < least:
        raise _Deny(400, "AMOUNT_BELOW_MIN", limit=f"min_usd={least}")
    if dollars > settings.bridge_max_usd:
        raise _Deny(400, "AMOUNT_OVER", limit=f"max_usd={settings.bridge_max_usd}")
    if settings.bridge_wallet_daily:  # 0, the default since 2026-12-04: as many transfers a day as the owner sends
        day_start = now - now % 86_400_000
        sent_today = ctx.db.execute("SELECT COUNT(*) FROM inflows WHERE eth_address=? AND sent_ms>=?", (wallet, day_start)).fetchone()[0]
        if sent_today >= settings.bridge_wallet_daily:
            raise _Deny(429, "DAILY_LIMIT", limit=f"per_day={settings.bridge_wallet_daily}")
    open_now = ctx.db.execute("SELECT COUNT(*) FROM inflows WHERE eth_address=? AND state IN ('sent','arriving')", (wallet,)).fetchone()[0]
    if open_now >= OPEN_PER_WALLET:
        raise _Deny(429, "TOO_MANY_OPEN", limit=f"open={OPEN_PER_WALLET}")
    try:
        quote = await bridge.quote(source, wallet, amount, fast=body.fast, worth=worth)
        allowed = amount if source.coin else await bridge.allowance(source, wallet, quote.send_to)  # a coin is sent with the call, never approved
    except BridgeUnavailable:
        raise _Deny(503, "BRIDGE_UNAVAILABLE") from None
    approve = allowed is None or allowed < amount
    if quote.send_value and not source.coin:
        # A flat fee in the chain's coin goes with the transfer (deBridge's). Said before the wallet is
        # asked anything: otherwise it approves, pays for that, and then cannot send.
        short = await bridge.coin_short(source, wallet, quote.send_value, approve)
        if short is not None:
            raise _Deny(400, "FEE_SHORT", limit=f"need={human(short[0], 18)}", has=human(short[1], 18), fee=human(quote.send_value, 18))
    inflow_id = secrets.token_urlsafe(18)
    expires = now + QUOTE_TTL_MS
    async with _write_tx(ctx) as db:
        db.execute("DELETE FROM inflows WHERE state='quoted' AND quote_expires_ms<?", (now - LATE_REPORT_MS,))
        db.execute(
            "INSERT INTO inflows (id, eth_address, provider, source_chain, source_token, amount_in, expected_out, min_out, send_to, send_data_hash, "
            "send_value, provider_ref, state, quote_expires_ms, created_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'quoted',?,?,?)",
            (inflow_id, wallet, quote.provider, source.chain_id, source.token, str(amount), str(quote.expected_out), str(quote.min_out), quote.send_to,
             _data_hash(quote.send_data), str(quote.send_value), quote.provider_ref, expires, now, now),
        )
    steps: list[dict[str, Any]] = []
    if approve:
        steps.append({"kind": "approve", "chain_id": source.chain_id, "to": source.token, "data": approval_data(quote.send_to, amount), "value": "0x0", "spender": quote.send_to})
    steps.append({"kind": "send", "chain_id": source.chain_id, "to": quote.send_to, "data": quote.send_data, "value": hex(quote.send_value)})
    return JSONResponse({
        "ok": True, "id": inflow_id, "provider": quote.provider, "chain_id": source.chain_id, "chain": source.chain, "symbol": source.symbol,
        "amount_in": human(amount, source.decimals), "expected_out": human(quote.expected_out, USDC_DECIMALS), "min_out": human(quote.min_out, USDC_DECIMALS),
        # What the amount is worth in dollars: itself for a dollar token, by the chain's price feed for its coin.
        "worth": human(worth, USDC_DECIMALS), "coin": source.coin, "fast": quote.provider != source.provider,
        # A provider's flat fee, in the source chain's coin and on top of the amount. None when there is none.
        "flat_fee": None if quote.flat_fee == 0 else {"amount": human(quote.flat_fee, 18), "symbol": source.native},
        "eta_s": quote.eta_s, "expires_ms": expires, "steps": steps,
    }, headers=NO_STORE)


@router.post("/bridge/sent")
@_denied
async def bridge_sent(request: Request, body: SentIn) -> JSONResponse:
    """The wallet signed and sent it: its transaction on the source chain, to be checked and followed."""
    ctx, bridge, wallet, now = await _signed_in(request, body, "bridge_status_limiter", STATUS_PER_MIN)
    row = _own(ctx, wallet, body.id)
    if row["state"] != "quoted":
        if row["source_tx"] == body.tx_hash:
            return JSONResponse({"ok": True, "transfer": _view(bridge, row)}, headers=NO_STORE)  # told twice
        raise _Deny(409, "ALREADY_SENT")
    if now > row["quote_expires_ms"] + LATE_REPORT_MS:
        raise _Deny(409, "QUOTE_EXPIRED")
    try:
        async with _write_tx(ctx) as db:
            db.execute("UPDATE inflows SET state='sent', source_tx=?, sent_ms=?, updated_ms=? WHERE id=? AND state='quoted'", (body.tx_hash, now, now, body.id))
    except sqlite3.IntegrityError:
        raise _Deny(409, "TX_USED") from None
    return JSONResponse({"ok": True, "transfer": _view(bridge, _own(ctx, wallet, body.id))}, headers=NO_STORE)


@router.post("/bridge/status")
@_denied
async def bridge_status(request: Request, body: InflowIn) -> JSONResponse:
    """Where one of the wallet's transfers is now. Looks it up, unless that was done a moment ago."""
    ctx, bridge, wallet, _now = await _signed_in(request, body, "bridge_status_limiter", STATUS_PER_MIN)
    _own(ctx, wallet, body.id)
    await bridge.advance(body.id)
    return JSONResponse({"ok": True, "transfer": _view(bridge, _own(ctx, wallet, body.id))}, headers=NO_STORE)
