"""Bringing USDC from another chain: quotes that are checked before a wallet sees them, a ledger row
per transfer, and an arrival that counts only once Injective's own receipt shows it. No network:
providers and chain nodes are an httpx mock transport answering in the shapes recorded from the real
ones (tests/fixtures/bridge)."""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from dataclasses import replace
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
import pytest
from eth_account import Account
from eth_utils import keccak

from halo_trade import bridge, startup
from halo_trade import db as database
from halo_trade.api import create_app
from halo_trade.chain.mock import MockChain, MockClock
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from tests.bridge_world import (
    ARB_SEPOLIA, ETH_USD, FIXTURE_WALLET, LIFI_DIAMOND, MINT, SEPOLIA_ETH, SEPOLIA_FAST, TEST_DEST, TX, World, fixture, stand_in_lifi, transfer_log,
)
from tests.conftest import rising_candles
from tests.test_onboarding_api import START, Bench

BNB_USDT = bridge.SOURCES["mainnet"][3]
MAIN_DEST = bridge.DESTS["mainnet"]
OTHER = "0x" + "c3" * 32
ROUTER = "0x663dc15d3c1ac63ff12e45ab68fea3f0a883c251"  # deBridge's, which the recorded USDT order goes through
DLN_SOURCE = "0xef4fb24ad0916217251f553c0596f8edc630eb66"  # and where an order in USDC goes directly


class Stage(Bench):
    """The onboarding bench with USDC bringing switched on and the outside world a `World`."""

    def __init__(self, world: World, **settings) -> None:
        self.clock = MockClock(START)
        self.chain = MockChain(clock=self.clock, auto_mine=True)
        self.chain.set_candles(rising_candles(START))
        self.llm = None
        self.world = world
        world.now_s = lambda: self.clock() // 1000  # the price feed's time is this stage's
        self.ctx = AppContext(settings=Settings(network="testnet", **{"bridge_on": True, **settings}), db=connect(":memory:"), chain=self.chain, clock=self.clock)
        self.app = create_app(self.ctx)
        self.bridge = self.app.state.bridge = bridge.Bridge(self.ctx, transport=httpx.MockTransport(world))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False), base_url="http://test")

    async def wallet(self):
        wallet = Account.create()
        return wallet, {"eth_address": wallet.address, "session": await self.session(wallet)}

    async def again(self, wallet) -> dict:
        """The same wallet signed in anew: a session lasts half an hour, less than some transfers."""
        return {"eth_address": wallet.address, "session": await self.session(wallet)}

    async def quote(self, who: dict, amount: str = "20", source: bridge.Source = ARB_SEPOLIA) -> httpx.Response:
        return await self.client.post("/bridge/quote", json={**who, "chain_id": source.chain_id, "token": source.token, "amount": amount})

    async def sent(self, who: dict, inflow_id: str, tx_hash: str = TX) -> httpx.Response:
        return await self.client.post("/bridge/sent", json={**who, "id": inflow_id, "tx_hash": tx_hash})

    async def status(self, who: dict, inflow_id: str) -> dict:
        self.clock.advance(bridge.CHECK_EVERY_MS)
        answer = await self.client.post("/bridge/status", json={**who, "id": inflow_id})
        assert answer.status_code == 200, answer.text
        return answer.json()["transfer"]

    def row(self, inflow_id: str):
        return self.ctx.db.execute("SELECT * FROM inflows WHERE id=?", (inflow_id,)).fetchone()

    def alerts(self) -> list[str]:
        return [row["detail"] for row in self.ctx.db.execute("SELECT detail FROM alerts WHERE kind='inflow_check' ORDER BY id")]

    async def on_the_way(self, amount: str = "20", tx_hash: str = TX):
        """A wallet that took a quote, sent it, and whose transaction went through on the source chain."""
        wallet, who = await self.wallet()
        quote = (await self.quote(who, amount)).json()
        self.world.source_tx(wallet.address.lower(), quote, tx_hash)
        assert (await self.sent(who, quote["id"], tx_hash)).status_code == 200
        assert (await self.status(who, quote["id"]))["state"] == "arriving"
        return wallet.address.lower(), who, quote


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def s(world) -> Stage:
    return Stage(world)


# Off, and what it takes to be on.


async def test_it_is_off_unless_switched_on(world):
    off = Stage(world, bridge_on=False)
    _wallet, who = await off.wallet()
    assert (await off.client.get("/onboard/config")).json()["bridge"] is False
    answer = await off.client.post("/bridge/sources", json=who)
    assert (answer.status_code, answer.json()["code"]) == (404, "BRIDGE_OFF")
    assert world.calls == []  # nothing outside was asked
    assert (await off.client.get("/stats.json")).json()["brought"] is None


async def test_it_needs_the_wallets_session(s):
    wallet = Account.create()
    answer = await s.client.post("/bridge/sources", json={"eth_address": wallet.address, "session": "x" * 32})
    assert (answer.status_code, answer.json()["code"]) == (401, "SESSION_REQUIRED")
    assert (await s.client.get("/onboard/config")).json()["bridge"] is True


async def test_only_where_the_markets_quote_is_the_networks_usdc(s):
    # A real chain backend: the market's own quote asset decides.
    object.__setattr__(s.ctx.settings, "chain_backend", "injective")
    assert await s.bridge.on() is False  # the mock market quotes "usdc", not Circle's token
    market = await s.chain.market()
    object.__setattr__(market, "quote_denom", "erc20:0x0C382e685bbeeFE5d3d9C29e29E341fEE8E84C5d")
    assert await s.bridge.on() is True


# What the wallet could bring.


async def test_sources_show_what_the_wallet_holds_on_each_chain(s, world):
    wallet, who = await s.wallet()
    world.balances[(ARB_SEPOLIA.chain_id, ARB_SEPOLIA.token)] = 37_250_000
    world.coins[84532] = 0
    world.down.add(urlsplit(bridge.SOURCES["testnet"][2].rpc).netloc)
    body = (await s.client.post("/bridge/sources", json=who)).json()
    arbitrum, base, ethereum = body["sources"]
    assert (arbitrum["chain"], arbitrum["symbol"], arbitrum["balance"], arbitrum["has_gas"], arbitrum["provider"]) == ("Arbitrum Sepolia", "USDC", "37.25", True, "circle")
    assert (base["balance"], base["has_gas"]) == ("0", False)
    assert (ethereum["balance"], ethereum["has_gas"]) == (None, None)  # a node that cannot be read hides nothing else
    assert (arbitrum["min_usd"], arbitrum["max_usd"]) == ("5", "10000")
    assert arbitrum["wallet_chain"] == {"name": "Arbitrum Sepolia", "rpc": ARB_SEPOLIA.public_rpc, "explorer": "https://sepolia.arbiscan.io", "native": "ETH"}
    assert body["dest"] == {"chain_id": 1439, "usdc": TEST_DEST.usdc} and body["transfers"] == []
    assert world.asked(urlsplit(ARB_SEPOLIA.rpc).netloc)[0]["params"][0]["data"] == bridge.BALANCE_OF + bridge._word(wallet.address)


async def test_a_private_node_address_never_reaches_the_page(world, monkeypatch):
    monkeypatch.setenv("HALO_BRIDGE_RPC_421614", "https://private.example/key-abc")
    world.rpc_hosts["private.example"] = 421614
    s = Stage(world)
    _wallet, who = await s.wallet()
    body = (await s.client.post("/bridge/sources", json=who)).json()
    assert "private.example" not in json.dumps(body) and world.asked("private.example")


# A quote.


async def test_a_quote_is_an_exact_approval_and_the_checked_send(s, world):
    wallet, who = await s.wallet()
    answer = await s.quote(who, "20")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["provider"], body["chain"], body["amount_in"], body["expected_out"], body["min_out"], body["flat_fee"]) == ("circle", "Arbitrum Sepolia", "20", "19.999668", "19.999668", None)
    approve, send = body["steps"]
    (contract,) = bridge.CONTRACTS["circle"][ARB_SEPOLIA.chain_id]
    assert approve == {"kind": "approve", "chain_id": 421614, "to": ARB_SEPOLIA.token, "data": bridge.APPROVE + bridge._word(contract) + bridge._word(20_000_000), "value": "0x0", "spender": contract}
    assert (send["kind"], send["to"], send["value"]) == ("send", contract, "0x0") and wallet.address[2:].lower() in send["data"]
    row = s.row(body["id"])
    assert (row["state"], row["eth_address"], row["amount_in"], row["expected_out"], row["send_to"]) == ("quoted", wallet.address.lower(), "20000000", "19999668", contract)
    assert row["send_data_hash"] == bridge._data_hash(send["data"]) and body["expires_ms"] == START + bridge.QUOTE_TTL_MS
    asked = world.asked("api.skip.build")[0]
    assert asked["chain_ids_to_addresses"] == {"421614": wallet.address.lower(), "1439": wallet.address.lower()} and asked["bridges"] == ["CCTP"]
    assert (asked["dest_asset_denom"], asked["amount_in"]) == (TEST_DEST.usdc, "20000000")


async def test_any_amount_from_any_listed_source_goes_through_the_same_checks(s, world):
    wallet, who = await s.wallet()
    base = bridge.SOURCES["testnet"][1]
    body = (await s.quote(who, "37.25", base)).json()
    assert (body["chain"], body["amount_in"], body["expected_out"]) == ("Base Sepolia", "37.25", "37.249668")
    assert [step["to"] for step in body["steps"]] == [base.token, *bridge.CONTRACTS["circle"][base.chain_id]]
    world.wallet_balances[(wallet.address.lower(), base.chain_id, base.token)] = 37_250_000
    held = {item["chain"]: item["balance"] for item in (await s.client.post("/bridge/sources", json=who)).json()["sources"]}
    assert held == {"Arbitrum Sepolia": "0", "Base Sepolia": "37.25", "Ethereum Sepolia": "0"}


async def test_no_approval_step_when_the_wallet_already_allowed_enough(s, world):
    _wallet, who = await s.wallet()
    world.allowances[ARB_SEPOLIA.chain_id] = 20_000_000
    assert [step["kind"] for step in (await s.quote(who)).json()["steps"]] == ["send"]


@pytest.mark.parametrize(("amount", "source", "status", "code"), [
    ("4.99", ARB_SEPOLIA, 400, "AMOUNT_BELOW_MIN"), ("10000.01", ARB_SEPOLIA, 400, "AMOUNT_OVER"), ("20.0000001", ARB_SEPOLIA, 400, "AMOUNT_INVALID"),
    ("-20", ARB_SEPOLIA, 400, "AMOUNT_INVALID"), ("1e3", ARB_SEPOLIA, 400, "AMOUNT_INVALID"), ("20", BNB_USDT, 400, "SOURCE_UNKNOWN"),
])
async def test_an_amount_or_source_outside_the_rules_asks_no_provider(s, world, amount, source, status, code):
    _wallet, who = await s.wallet()
    answer = await s.quote(who, amount, source)
    assert (answer.status_code, answer.json()["code"]) == (status, code)
    assert world.asked("api.skip.build") == [] and s.ctx.db.execute("SELECT COUNT(*) FROM inflows").fetchone()[0] == 0


async def test_no_route_and_a_provider_that_is_down_are_told_apart(s, world):
    _wallet, who = await s.wallet()
    world.skip_quote_status = 404
    assert ((await s.quote(who)).status_code, (await s.quote(who)).json()["code"]) == (409, "ROUTE_UNAVAILABLE")
    world.skip_quote_status = 200
    world.down.add("api.skip.build")
    answer = await s.quote(who)
    assert (answer.status_code, answer.json()["code"]) == (503, "BRIDGE_UNAVAILABLE")
    assert s.ctx.db.execute("SELECT COUNT(*) FROM inflows").fetchone()[0] == 0


def _other_contract(q):
    q["txs"][0]["evm_tx"]["to"] = "0x" + "9" * 40


def _other_receiver(q):
    q["txs"][0]["evm_tx"]["data"] = q["txs"][0]["evm_tx"]["data"].replace(FIXTURE_WALLET, "2" * 40)


def _bigger_approval(q):
    q["txs"][0]["evm_tx"]["required_erc20_approvals"][0]["amount"] = str(2**255)


def _approval_to_someone(q):
    q["txs"][0]["evm_tx"]["required_erc20_approvals"][0]["spender"] = "0x" + "9" * 40


def _second_approval(q):
    q["txs"][0]["evm_tx"]["required_erc20_approvals"].append(dict(q["txs"][0]["evm_tx"]["required_erc20_approvals"][0]))


def _other_asset(q):
    q["route"]["dest_asset_denom"] = "0x" + "7" * 40


def _other_chain(q):
    q["route"]["dest_asset_chain_id"] = "1"


def _asks_for_coin(q):
    q["txs"][0]["evm_tx"]["value"] = "1000000000000000"


def _takes_too_much(q):
    q["route"]["amount_out"] = q["min_amount_out"] = "19700000"


def _more_than_sent(q):
    q["route"]["amount_out"] = "20000001"


def _two_transactions(q):
    q["txs"].append(copy.deepcopy(q["txs"][0]))


def _a_swap(q):
    q["route"]["does_swap"] = True


def _another_amount(q):
    q["route"]["amount_in"] = "19000000"


def _not_hex(q):
    q["txs"][0]["evm_tx"]["data"] = "0xnot-hex"


def _missing(q):
    del q["route"]["operations"]


@pytest.mark.parametrize("spoil", [
    _other_contract, _other_receiver, _bigger_approval, _approval_to_someone, _second_approval, _other_asset, _other_chain, _asks_for_coin,
    _takes_too_much, _more_than_sent, _two_transactions, _a_swap, _another_amount, _not_hex, _missing,
])
async def test_a_route_that_fails_any_check_never_reaches_the_wallet(s, world, spoil):
    _wallet, who = await s.wallet()
    spoil(world.skip_quote)
    answer = await s.quote(who)
    assert (answer.status_code, answer.json()) == (503, {"ok": False, "code": "BRIDGE_UNAVAILABLE", "limit": None})
    assert s.ctx.db.execute("SELECT COUNT(*) FROM inflows").fetchone()[0] == 0


def test_the_recorded_mainnet_route_passes_the_same_checks():
    body = json.loads(json.dumps(fixture("skip_msgs_mainnet")).replace(FIXTURE_WALLET, "ab" * 20))
    quote = bridge._checked_circle(body, bridge.SOURCES["mainnet"][0], MAIN_DEST, "0x" + "ab" * 20, 20_000_000)
    assert (quote.send_to, quote.expected_out, quote.min_out, quote.send_value, quote.eta_s) == (*bridge.CONTRACTS["circle"][42161], 19_999_668, 19_999_668, 0, 1080)
    with pytest.raises(bridge.BridgeUnavailable):  # the same answer is no good for another wallet, chain or amount
        bridge._checked_circle(body, bridge.SOURCES["mainnet"][0], MAIN_DEST, "0x" + "cd" * 20, 20_000_000)
    with pytest.raises(bridge.BridgeUnavailable):
        bridge._checked_circle(body, bridge.SOURCES["mainnet"][1], MAIN_DEST, "0x" + "ab" * 20, 20_000_000)
    with pytest.raises(bridge.BridgeUnavailable):
        bridge._checked_circle(body, bridge.SOURCES["mainnet"][0], TEST_DEST, "0x" + "ab" * 20, 20_000_000)


# From the wallet's transaction to the arrival.


def test_a_finished_transfer_is_read_from_skip_gos_real_answer():
    # Recorded from a real transfer, Arbitrum to Injective, 2026-12-03: the hop is "cctp_transfer_v2", not the "cctp_transfer" of the examples.
    real = fixture("skip_status_arrived")
    assert "cctp_transfer_v2" in real["transfers"][0]["transfer_sequence"][0]
    assert bridge._skip_receive(real, 1776) == ("done", "0xb2fc622fe70a4a0613fdd8a0954b91e6c98bdcf0fb7630c4effcd0ee0e3dcacf")
    assert bridge._skip_receive(real, 1439) == ("pending", None)  # the same answer says nothing of another destination
    older = json.loads(json.dumps(real).replace("cctp_transfer_v2", "cctp_transfer"))
    assert bridge._skip_receive(older, 1776)[0] == "done"
    for odd in ({}, {"transfers": []}, {"transfers": [{"transfer_sequence": [{"cctp_transfer_v2": None}]}]}, {"transfers": [{"transfer_sequence": ["x"]}]}, None):
        assert bridge._skip_receive(odd, 1776) == ("pending", None)
    assert bridge._skip_receive({"transfers": [{"state": "STATE_ABANDONED", "transfer_sequence": [{"cctp_transfer_v2": {"txs": {}}}]}]}, 1776) == ("broken", None)


async def test_a_transfer_counts_once_injective_shows_the_usdc_at_the_wallet(s, world):
    wallet, who = await s.wallet()
    address = wallet.address.lower()
    quote = (await s.quote(who, "20")).json()
    world.source_tx(address, quote)
    sent = await s.sent(who, quote["id"])
    assert sent.status_code == 200 and sent.json()["transfer"]["state"] == "sent"
    assert sent.json()["transfer"]["source_url"] == f"https://sepolia.arbiscan.io/tx/{TX}"
    # The source chain confirms it is ours and went through; Skip Go is told to follow it.
    assert (await s.status(who, quote["id"]))["state"] == "arriving" and world.tracked == [TX]
    # Skip Go does not know it yet, then names the transaction on Injective before its receipt can be read.
    assert (await s.status(who, quote["id"]))["state"] == "arriving"
    world.skip_received(TX, MINT)
    assert (await s.status(who, quote["id"]))["state"] == "arriving"
    world.minted(address, 19_999_668)
    done = await s.status(who, quote["id"])
    assert (done["state"], done["amount_out"], done["dest_tx"], done["detail"]) == ("arrived", "19.999668", MINT, None)
    assert done["dest_url"] == f"https://testnet.blockscout.injective.network/tx/{MINT}" and done["arrived_ms"] == s.clock()
    # The receipt was read from Injective's own node, not taken from the provider.
    assert world.asked(urlsplit(TEST_DEST.rpc).netloc)[-1] == {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [MINT]}
    brought = (await s.client.get("/stats.json")).json()["brought"]
    assert (brought["usd"], brought["transfers"], brought["wallets"], brought["wallets_onboarded"], brought["on_the_way"]) == ("19.999668", 1, 1, 0, 0)
    assert brought["by_chain"] == [{"chain": "Arbitrum Sepolia", "usd": "19.999668", "transfers": 1}]
    assert brought["recent"] == [{"at_ms": done["arrived_ms"], "chain": "Arbitrum Sepolia", "usd": "19.999668", "source_url": done["source_url"], "dest_url": done["dest_url"]}]
    assert address not in json.dumps(brought)  # the figures name no wallet
    listed = (await s.client.post("/bridge/sources", json=who)).json()["transfers"]
    assert [(item["id"], item["state"]) for item in listed] == [(quote["id"], "arrived")]


@pytest.mark.parametrize(("change", "detail"), [
    ({"from": "0x" + "5" * 40}, "TX_MISMATCH"), ({"to": "0x" + "5" * 40}, "TX_MISMATCH"), ({"input": "0xd1cc447d00"}, "TX_MISMATCH"),
])
async def test_a_transaction_that_is_not_the_one_handed_out_is_not_counted(s, world, change, detail):
    wallet, who = await s.wallet()
    quote = (await s.quote(who)).json()
    world.source_tx(wallet.address.lower(), quote)
    world.txs[TX].update(change)
    await s.sent(who, quote["id"])
    assert ((await s.status(who, quote["id"]))["state"], s.row(quote["id"])["detail"]) == ("failed", detail)
    assert world.tracked == [] and (await s.client.get("/stats.json")).json()["brought"]["transfers"] == 0


async def test_a_reverted_or_unknown_source_transaction_fails(s, world):
    wallet, who = await s.wallet()
    quote = (await s.quote(who)).json()
    world.source_tx(wallet.address.lower(), quote, ok=False)
    await s.sent(who, quote["id"])
    assert ((await s.status(who, quote["id"]))["state"], s.row(quote["id"])["detail"]) == ("failed", "SOURCE_REVERTED")
    other = (await s.quote(who)).json()
    await s.sent(who, other["id"], OTHER)
    assert (await s.status(who, other["id"]))["state"] == "sent"  # the chain has not seen it yet
    s.clock.advance(bridge.SOURCE_UNSEEN_MS)
    assert ((await s.status(await s.again(wallet), other["id"]))["state"], s.row(other["id"])["detail"]) == ("failed", "SOURCE_NOT_FOUND")
    # Nobody saw it go and no replacement was found: a person is told, in case the wallet shows otherwise.
    assert [row["detail"] for row in s.ctx.db.execute("SELECT detail FROM alerts WHERE kind='inflow_unseen'")] == [
        f"id={other['id']} provider=circle chain={ARB_SEPOLIA.chain_id}"]


def test_the_search_for_a_replacement_asks_a_node_that_answers_it(world, monkeypatch):
    main, _ctx, _clock = mainnet(world)
    rpcs = {chain: main._logs_rpc[chain] for chain in (1, 42161, 8453, 56)}
    assert rpcs == {1: bridge.SOURCES["mainnet"][2].rpc, 42161: ARB_USDC.rpc, 8453: "https://base-rpc.publicnode.com", 56: "https://bsc-rpc.publicnode.com"}
    monkeypatch.setenv("HALO_BRIDGE_RPC_56", "https://private.example/bsc")  # our own node is asked first
    monkeypatch.setenv("HALO_BRIDGE_LOGS_RPC_8453", "https://logs.example/base")
    main, _ctx, _clock = mainnet(world)
    assert (main._logs_rpc[56], main._logs_rpc[8453]) == ("https://private.example/bsc", "https://logs.example/base")


async def test_a_transaction_the_wallet_replaced_is_followed_by_its_replacement(s, world):
    wallet, who = await s.wallet()
    address = wallet.address.lower()
    quote = (await s.quote(who)).json()
    assert (await s.sent(who, quote["id"])).status_code == 200  # never mined: the wallet sped it up, under another hash
    world.replaced(address, quote, OTHER)
    stranger = "0x" + "d4" * 32  # the same move by another call is not the replacement
    world.txs[stranger] = {"hash": stranger, "from": address, "to": quote["steps"][-1]["to"], "input": "0xd1cc447d00"}
    world.logs.insert(0, {**world.logs[0], "transactionHash": stranger})
    assert (await s.status(who, quote["id"]))["state"] == "sent"
    s.clock.advance(bridge.SOURCE_UNSEEN_MS)
    who = await s.again(wallet)
    found = await s.status(who, quote["id"])
    assert (found["state"], found["source_tx"], found["source_url"]) == ("sent", OTHER, f"https://sepolia.arbiscan.io/tx/{OTHER}")
    asked = [body["params"][0] for body in world.asked(urlsplit(ARB_SEPOLIA.rpc).netloc) if body["method"] == "eth_getLogs"]
    assert {(ask["address"], tuple(ask["topics"])) for ask in asked} == {(ARB_SEPOLIA.token, (bridge.TRANSFER_TOPIC, "0x" + bridge._word(address), "0x" + bridge._word(quote["steps"][-1]["to"])))}
    assert int(asked[0]["fromBlock"], 16) < world.block - (bridge.SOURCE_UNSEEN_MS // 1000) / bridge.BLOCK_S[ARB_SEPOLIA.chain_id] and int(asked[-1]["toBlock"], 16) == world.block
    assert (await s.status(who, quote["id"]))["state"] == "arriving" and world.tracked == [OTHER]  # Skip Go is told of the one that went through
    world.skip_received(OTHER, MINT)
    world.minted(address, 19_999_668)
    assert (await s.status(who, quote["id"]))["state"] == "arrived"
    assert s.ctx.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0


@pytest.mark.parametrize("logs", [
    lambda wallet: [],
    lambda wallet: [transfer_log(TEST_DEST.usdc, "0x" + "5" * 40, 19_999_668)],  # to somebody else
    lambda wallet: [transfer_log("0x" + "7" * 40, wallet, 19_999_668)],  # another token
    lambda wallet: [transfer_log(TEST_DEST.usdc, wallet, 19_999_667)],  # under what the quote promised
])
async def test_usdc_that_did_not_reach_the_wallet_needs_a_person(s, world, logs):
    address, who, quote = await s.on_the_way()
    world.skip_received(TX, MINT)
    world.receipts[MINT] = {"status": "0x1", "logs": logs(address)}
    assert ((await s.status(who, quote["id"]))["state"], s.row(quote["id"])["detail"]) == ("check", "ARRIVAL_MISMATCH")
    assert s.alerts() == [f"id={quote['id']} why=ARRIVAL_MISMATCH provider=circle chain=421614"]
    await s.status(who, quote["id"])
    assert len(s.alerts()) == 1  # said once
    assert (await s.client.get("/stats.json")).json()["brought"]["transfers"] == 0


async def test_a_failed_receipt_on_injective_is_not_an_arrival(s, world):
    address, who, quote = await s.on_the_way()
    world.skip_received(TX, MINT)
    world.receipts[MINT] = {"status": "0x0", "logs": [transfer_log(TEST_DEST.usdc, address, 19_999_668)]}
    assert (await s.status(who, quote["id"]))["state"] == "check"


async def test_one_arrival_cannot_be_counted_for_two_transfers(s, world):
    address, who, first = await s.on_the_way(tx_hash=TX)
    second = (await s.quote(who)).json()
    world.source_tx(address, second, OTHER)
    await s.sent(who, second["id"], OTHER)
    world.skip_received(TX, MINT)
    world.skip_received(OTHER, MINT)  # the provider names the same Injective transaction for both
    world.minted(address, 19_999_668)
    assert (await s.status(who, first["id"]))["state"] == "arrived"
    await s.status(who, second["id"])
    assert ((await s.status(who, second["id"]))["state"], s.row(second["id"])["detail"]) == ("check", "ARRIVAL_MISMATCH")
    assert (await s.client.get("/stats.json")).json()["brought"]["transfers"] == 1


async def test_a_transfer_that_takes_too_long_needs_a_person_and_still_counts_if_it_lands(s, world):
    address, _who, quote = await s.on_the_way()
    s.clock.advance(bridge.GIVE_UP_MS["circle"] + 1)
    assert await s.bridge.sweep() == 1  # the wallet's session is long over: the sweep is what still looks
    assert (s.row(quote["id"])["state"], s.row(quote["id"])["detail"]) == ("check", "TIMED_OUT")
    assert s.alerts() == [f"id={quote['id']} why=TIMED_OUT provider=circle chain=421614"]
    world.skip_received(TX, MINT)
    world.minted(address, 19_999_668)
    s.clock.advance(bridge.CHECK_AGAIN_MS)
    assert await s.bridge.sweep() == 1
    assert (s.row(quote["id"])["state"], s.row(quote["id"])["detail"], s.row(quote["id"])["amount_out"]) == ("arrived", None, "19999668")


async def test_a_provider_that_gave_up_needs_a_person(s, world):
    _address, who, quote = await s.on_the_way()
    world.skip_status[TX] = {"transfers": [{"state": "STATE_ABANDONED", "transfer_sequence": []}]}
    assert ((await s.status(who, quote["id"]))["state"], s.row(quote["id"])["detail"]) == ("check", "PROVIDER_ERROR")


async def test_a_node_or_provider_that_cannot_be_read_changes_nothing(s, world):
    address, who, quote = await s.on_the_way()
    world.skip_received(TX, MINT)
    world.minted(address, 19_999_668)
    world.down.add(urlsplit(TEST_DEST.rpc).netloc)
    assert (await s.status(who, quote["id"]))["state"] == "arriving"
    world.down.clear()
    world.down.add("api.skip.build")
    assert (await s.status(who, quote["id"]))["state"] == "arriving"
    world.down.clear()
    assert (await s.status(who, quote["id"]))["state"] == "arrived"


async def test_a_transfer_that_cannot_be_read_for_too_long_still_reaches_a_person(s, world):
    _address, _who, quote = await s.on_the_way()
    world.down.add("api.skip.build")
    s.clock.advance(bridge.GIVE_UP_MS["circle"])
    await s.bridge.advance(quote["id"])
    assert (s.row(quote["id"])["state"], s.row(quote["id"])["detail"]) == ("check", "TIMED_OUT")
    assert s.alerts() == [f"id={quote['id']} why=TIMED_OUT provider=circle chain={ARB_SEPOLIA.chain_id}"]


async def test_one_transfer_is_looked_up_at_most_every_few_seconds(s, world):
    _address, who, quote = await s.on_the_way()
    before = len(world.calls)
    for _ in range(3):  # the clock does not move
        assert (await s.client.post("/bridge/status", json={**who, "id": quote["id"]})).json()["transfer"]["state"] == "arriving"
    assert len(world.calls) == before


async def test_the_sweep_follows_transfers_nobody_is_watching(s, world):
    address, who, quote = await s.on_the_way()
    world.skip_received(TX, MINT)
    world.minted(address, 19_999_668)
    assert await s.bridge.sweep() == 0  # looked at a moment ago
    s.clock.advance(bridge.CHECK_EVERY_MS)
    assert await s.bridge.sweep() == 1 and s.row(quote["id"])["state"] == "arrived"
    s.clock.advance(bridge.SLOW_EVERY_MS)
    assert await s.bridge.sweep() == 0  # settled: nothing left to follow


async def test_the_sweep_slows_down_and_then_lets_go(s, world):
    _address, who, quote = await s.on_the_way()
    s.clock.advance(bridge.SLOW_AFTER_MS)
    assert await s.bridge.sweep() == 1
    s.clock.advance(bridge.CHECK_EVERY_MS)
    assert await s.bridge.sweep() == 0  # once a minute now
    s.clock.advance(bridge.SLOW_EVERY_MS)
    assert await s.bridge.sweep() == 1
    s.clock.advance(bridge.GIVE_UP_MS["circle"])
    assert await s.bridge.sweep() == 1 and s.row(quote["id"])["state"] == "check"
    s.clock.advance(bridge.CHECK_AGAIN_MS)
    assert await s.bridge.sweep() == 1
    s.clock.advance(bridge.FORGET_MS)
    assert await s.bridge.sweep() == 0


# One wallet's limits, and nobody else's rows.


async def test_reporting_rules(s, world):
    wallet, who = await s.wallet()
    _stranger, them = await s.wallet()
    quote = (await s.quote(who)).json()
    for call in (s.sent(them, quote["id"]), s.client.post("/bridge/status", json={**them, "id": quote["id"]})):
        answer = await call
        assert (answer.status_code, answer.json()["code"]) == (404, "INFLOW_NOT_FOUND")
    assert (await s.client.post("/bridge/sent", json={**who, "id": quote["id"], "tx_hash": "0x12"})).status_code == 422
    assert (await s.sent(who, quote["id"])).status_code == 200
    assert (await s.sent(who, quote["id"])).status_code == 200  # told twice
    answer = await s.sent(who, quote["id"], OTHER)
    assert (answer.status_code, answer.json()["code"]) == (409, "ALREADY_SENT")
    again = (await s.quote(who)).json()
    answer = await s.sent(who, again["id"])  # the same transaction for another quote
    assert (answer.status_code, answer.json()["code"]) == (409, "TX_USED") and s.row(again["id"])["state"] == "quoted"
    # A page that lost its connection, or its sign-in, says so when it is back: hours later is still followed.
    lost = (await s.quote(who)).json()
    s.clock.advance(bridge.QUOTE_TTL_MS + 3 * 3_600_000)
    who = await s.again(wallet)
    answer = await s.sent(who, lost["id"], "0x" + "e5" * 32)
    assert (answer.status_code, answer.json()["transfer"]["state"]) == (200, "sent")
    late = (await s.quote(who)).json()
    s.clock.advance(bridge.QUOTE_TTL_MS + bridge.LATE_REPORT_MS + 1)
    answer = await s.sent(await s.again(wallet), late["id"], OTHER)
    assert (answer.status_code, answer.json()["code"]) == (409, "QUOTE_EXPIRED")


async def test_a_wallet_has_a_few_open_transfers_and_a_few_a_day_where_a_day_is_set(world):
    daily = bridge.OPEN_PER_WALLET + 1
    s = Stage(world, bridge_wallet_daily=daily)
    wallet, who = await s.wallet()
    for index in range(bridge.OPEN_PER_WALLET):
        s.clock.advance(11_000)  # under the quotes a minute a session may ask
        quote = (await s.quote(who)).json()
        assert (await s.sent(who, quote["id"], "0x" + f"{index:02x}" * 32)).status_code == 200
    s.clock.advance(11_000)
    answer = await s.quote(who)
    assert (answer.status_code, answer.json()["code"], answer.json()["limit"]) == (429, "TOO_MANY_OPEN", f"open={bridge.OPEN_PER_WALLET}")
    s.ctx.db.execute("UPDATE inflows SET state='failed'")
    s.clock.advance(11_000)
    last = (await s.quote(who)).json()
    assert (await s.sent(who, last["id"], OTHER)).status_code == 200
    s.ctx.db.execute("UPDATE inflows SET state='failed'")
    s.clock.advance(11_000)
    answer = await s.quote(who)
    assert (answer.status_code, answer.json()["code"], answer.json()["limit"]) == (429, "DAILY_LIMIT", f"per_day={daily}")
    s.clock.advance(86_400_000)
    assert (await s.quote(await s.again(wallet))).status_code == 200


async def test_by_default_a_wallet_may_bring_funds_as_often_as_it_likes(world):
    s = Stage(world)
    assert s.ctx.settings.bridge_wallet_daily == 0
    wallet, who = await s.wallet()
    for index in range(bridge.OPEN_PER_WALLET * 2):
        s.clock.advance(11_000)  # under the quotes a minute a session may ask
        quote = (await s.quote(who)).json()
        assert (await s.sent(who, quote["id"], "0x" + f"{index:02x}" * 32)).status_code == 200, index
        s.ctx.db.execute("UPDATE inflows SET state='failed'")  # settled, so only the count a day could stop it


async def test_old_unsigned_quotes_are_dropped(s):
    wallet, who = await s.wallet()
    first = (await s.quote(who)).json()
    s.clock.advance(bridge.QUOTE_TTL_MS + bridge.LATE_REPORT_MS + 1)
    second = (await s.quote(await s.again(wallet))).json()
    assert s.row(first["id"]) is None and s.row(second["id"])["state"] == "quoted"


async def test_a_flat_fee_the_wallet_cannot_pay_is_said_before_anything_is_signed(s, world, monkeypatch):
    wallet, who = await s.wallet()
    real = s.bridge.quote

    async def with_a_fee(*args, **kwargs):  # deBridge's kind of route, on this stage's source
        return replace(await real(*args, **kwargs), send_value=5 * 10**15, flat_fee=5 * 10**15)

    monkeypatch.setattr(s.bridge, "quote", with_a_fee)
    coins = (wallet.address.lower(), ARB_SEPOLIA.chain_id)
    world.wallet_coins[coins] = 10**15
    answer = await s.quote(who)
    # The fee, and the network's for the approval and the send at 1 gwei with a fifth more: 0.005 + 460,000 gas.
    assert (answer.status_code, answer.json()) == (400, {"ok": False, "code": "FEE_SHORT", "limit": "need=0.005552", "has": "0.001", "fee": "0.005"})
    assert s.ctx.db.execute("SELECT COUNT(*) FROM inflows").fetchone()[0] == 0
    world.wallet_coins[coins] = 6 * 10**15
    ok = (await s.quote(who)).json()
    assert ok["flat_fee"] == {"amount": "0.005", "symbol": "ETH"} and [step["kind"] for step in ok["steps"]] == ["approve", "send"]
    world.allowances[ARB_SEPOLIA.chain_id] = 10**30
    world.wallet_coins[coins] = 5_480 * 10**12  # with no approval to pay for: 0.005 + 400,000 gas
    assert [step["kind"] for step in (await s.quote(who)).json()["steps"]] == ["send"]
    world.down.add(urlsplit(ARB_SEPOLIA.rpc).netloc)
    monkeypatch.setattr(s.bridge, "allowance", lambda *args: asyncio.sleep(0, 10**30))
    assert (await s.quote(who)).status_code == 200  # what cannot be read holds nobody up: the wallet itself still says


async def test_wallets_that_went_on_to_open_an_account_are_counted(s, world):
    wallet = Account.create()
    s.fund(wallet)
    who = {"eth_address": wallet.address, "session": await s.session(wallet)}
    quote = (await s.quote(who)).json()
    world.source_tx(wallet.address.lower(), quote)
    await s.sent(who, quote["id"])
    world.skip_received(TX, MINT)
    world.minted(wallet.address.lower(), 20_000_000)
    await s.status(who, quote["id"])
    assert (await s.status(who, quote["id"]))["state"] == "arrived"
    assert bridge.summary(s.ctx)["wallets_onboarded"] == 0
    assert (await s.client.post("/onboard/complete", json=who)).status_code == 200
    assert bridge.summary(s.ctx)["wallets_onboarded"] == 1


# deBridge, where Circle has no route. Mainnet only, so below the routes: the service itself.


def mainnet(world: World, **settings) -> tuple[bridge.Bridge, AppContext, MockClock]:
    clock = MockClock(START)
    world.now_s = lambda: clock() // 1000
    ctx = AppContext(settings=Settings(network="mainnet", bridge_on=True, **settings), db=connect(":memory:"), chain=MockChain(clock=clock, auto_mine=True), clock=clock)
    return bridge.Bridge(ctx, transport=httpx.MockTransport(world)), ctx, clock


def debridge_row(ctx: AppContext, quote: bridge.Quote, wallet: str, tx_hash: str = TX) -> str:
    ctx.db.execute(
        "INSERT INTO inflows (id, eth_address, provider, source_chain, source_token, amount_in, expected_out, min_out, send_to, send_data_hash, send_value, "
        "provider_ref, source_tx, state, quote_expires_ms, created_ms, sent_ms, updated_ms) VALUES ('row-1',?,?,?,?,?,?,?,?,?,?,?,?,'sent',?,?,?,?)",
        (wallet, quote.provider, BNB_USDT.chain_id, BNB_USDT.token, str(quote.amount_in), str(quote.expected_out), str(quote.min_out), quote.send_to,
         bridge._data_hash(quote.send_data), str(quote.send_value), quote.provider_ref, tx_hash, START, START, START, START),
    )
    return "row-1"


async def test_debridge_is_offered_only_where_it_reaches_injective(world):
    main, _ctx, _clock = mainnet(world)
    assert [(source.chain, source.symbol, source.provider) for source in main.sources][3:5] == [("BNB Chain", "USDT", "debridge"), ("BNB Chain", "USDC", "debridge")]
    test = bridge.Bridge(AppContext(settings=Settings(network="testnet", bridge_on=True), db=connect(":memory:"), chain=MockChain(clock=MockClock(START))), transport=httpx.MockTransport(world))
    assert {source.provider for source in test.sources} == {"circle"}


async def test_a_debridge_order_carries_its_flat_fee_and_our_referral_code(world):
    main, _ctx, _clock = mainnet(world, bridge_debridge_referral="31337")
    wallet = fixture("debridge_create_bsc")["address"]
    quote = await main.quote(BNB_USDT, wallet, 50 * 10**18)
    assert (quote.provider, quote.send_to, quote.send_value, quote.expected_out, quote.min_out) == ("debridge", ROUTER, 5 * 10**15, 49_783_596, 49_783_596)
    assert quote.provider_ref == fixture("debridge_create_bsc")["response"]["orderId"] and wallet[2:] in quote.send_data
    asked = world.asked("dln.debridge.finance")[0]
    assert (asked["referralCode"], asked["dstChainId"], asked["dstChainTokenOut"], asked["prependOperatingExpenses"]) == ("31337", "100000029", MAIN_DEST.usdc, "false")
    assert asked["dstChainTokenOutRecipient"] == asked["srcChainOrderAuthorityAddress"] == asked["dstChainOrderAuthorityAddress"] == wallet
    assert "referralCode" not in (await _asked_without_referral(world))


async def _asked_without_referral(world: World) -> dict:
    main, _ctx, _clock = mainnet(world)
    await main.quote(BNB_USDT, fixture("debridge_create_bsc")["address"], 50 * 10**18)
    return world.asked("dln.debridge.finance")[-1]


async def test_debridge_takes_usdc_at_its_source_contract_and_usdt_through_its_router(world):
    assert bridge.CONTRACTS["debridge"][56] == {ROUTER, DLN_SOURCE}
    main, _ctx, _clock = mainnet(world)
    wallet = fixture("debridge_create_bsc")["address"]
    usdc = bridge.SOURCES["mainnet"][4]
    direct = world.debridge_quote[1]
    direct["tx"]["to"] = "0xeF4fB24aD0916217251F553c0596F8Edc630EB66"
    direct["estimation"]["srcChainTokenIn"]["address"] = usdc.token
    assert (await main.quote(usdc, wallet, 50 * 10**18)).send_to == DLN_SOURCE


def _fee_too_big(q):
    q["fixFee"] = q["tx"]["value"] = str(10**17)


def _value_over_fee(q):
    q["tx"]["value"] = str(int(q["fixFee"]) + 10**18)


def _debridge_contract(q):
    q["tx"]["to"] = "0x" + "9" * 40


def _debridge_asset(q):
    q["estimation"]["dstChainTokenOut"]["address"] = "0x" + "7" * 40


def _debridge_takes_too_much(q):
    q["estimation"]["dstChainTokenOut"]["amount"] = "48000000"


def _debridge_other_amount(q):
    q["estimation"]["srcChainTokenIn"]["amount"] = str(60 * 10**18)


def _debridge_other_receiver(q):
    q["tx"]["data"] = q["tx"]["data"].replace(fixture("debridge_create_bsc")["address"][2:], "2" * 40)


def _debridge_no_order(q):
    q["orderId"] = "0x12"


@pytest.mark.parametrize("spoil", [
    _fee_too_big, _value_over_fee, _debridge_contract, _debridge_asset, _debridge_takes_too_much, _debridge_other_amount, _debridge_other_receiver, _debridge_no_order,
])
async def test_a_debridge_order_that_fails_any_check_is_refused(world, spoil):
    main, _ctx, _clock = mainnet(world)
    spoil(world.debridge_quote[1])
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(BNB_USDT, fixture("debridge_create_bsc")["address"], 50 * 10**18)


async def test_debridge_refusing_a_wallet_is_passed_on_as_such(world):
    main, _ctx, _clock = mainnet(world)
    world.debridge_quote = (400, {"errorCode": 123, "errorId": "COMPLIANCE_ADDRESS_BLOCKED", "errorMessage": "flagged"})
    with pytest.raises(Exception) as refused:
        await main.quote(BNB_USDT, "0x" + "1" * 40, 50 * 10**18)
    assert (refused.value.status, refused.value.code) == (403, "ROUTE_REFUSED")
    world.debridge_quote = (400, {"errorId": "INVALID_QUERY_PARAMETERS"})
    with pytest.raises(Exception) as none:
        await main.quote(BNB_USDT, "0x" + "1" * 40, 50 * 10**18)
    assert (none.value.status, none.value.code) == (409, "ROUTE_UNAVAILABLE")
    world.debridge_quote = (502, {})
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(BNB_USDT, "0x" + "1" * 40, 50 * 10**18)


async def test_a_debridge_order_is_followed_to_its_fill_on_injective(world):
    main, ctx, clock = mainnet(world)
    wallet = fixture("debridge_create_bsc")["address"]
    quote = await main.quote(BNB_USDT, wallet, 50 * 10**18)
    row_id = debridge_row(ctx, quote, wallet)
    world.txs[TX] = {"from": wallet, "to": quote.send_to, "input": quote.send_data}
    world.receipts[TX] = {"status": "0x1", "logs": []}

    async def look() -> tuple[str, str | None]:
        clock.advance(bridge.CHECK_EVERY_MS)
        await main.advance(row_id)
        row = ctx.db.execute("SELECT state, detail FROM inflows WHERE id=?", (row_id,)).fetchone()
        return row["state"], row["detail"]

    assert await look() == ("arriving", None) and world.tracked == []  # Skip Go is not told of another provider's transfer
    world.debridge_status[quote.provider_ref] = "Created"
    assert await look() == ("arriving", None)
    world.debridge_status[quote.provider_ref] = "Fulfilled"
    assert await look() == ("arriving", None)  # filled, and its Injective transaction not yet published
    world.debridge_orders[quote.provider_ref] = MINT
    world.receipts[MINT] = {"status": "0x1", "logs": [transfer_log(MAIN_DEST.usdc, wallet, 49_783_596, sender=ROUTER)]}
    assert await look() == ("arrived", None)
    told = bridge.summary(ctx)
    assert (told["usd"], told["by_chain"], told["recent"][0]["source_url"], told["recent"][0]["dest_url"]) == (
        "49.783596", [{"chain": "BNB Chain", "usd": "49.783596", "transfers": 1}], f"https://bscscan.com/tx/{TX}", f"https://blockscout.injective.network/tx/{MINT}")


async def test_a_cancelled_debridge_order_failed(world):
    main, ctx, clock = mainnet(world)
    wallet = fixture("debridge_create_bsc")["address"]
    quote = await main.quote(BNB_USDT, wallet, 50 * 10**18)
    row_id = debridge_row(ctx, quote, wallet)
    world.txs[TX] = {"from": wallet, "to": quote.send_to, "input": quote.send_data}
    world.receipts[TX] = {"status": "0x1", "logs": []}
    world.debridge_status[quote.provider_ref] = "ClaimedOrderCancel"
    for _ in range(2):  # the source chain first, then the order
        clock.advance(bridge.CHECK_EVERY_MS)
        await main.advance(row_id)
    row = ctx.db.execute("SELECT state, detail FROM inflows WHERE id=?", (row_id,)).fetchone()
    assert (row["state"], row["detail"]) == ("failed", "CANCELLED")


# LI.FI: the quick route for USDC, and USDT or ETH swapped into USDC on the way. Mainnet only as well,
# so its checks are tried on the service with LI.FI's recorded answers, and its routes on a test
# stage that has a stand-in for it (bridge_world.stand_in_lifi).

ARB_USDC, BASE_USDC = bridge.SOURCES["mainnet"][0], bridge.SOURCES["mainnet"][1]
ARB_USDT, ARB_ETH, BASE_ETH = bridge.SOURCES["mainnet"][5:8]
WALLET = "0x" + FIXTURE_WALLET
OTHER_WALLET = "0x" + "9" * 40


async def test_lifi_is_offered_only_where_it_reaches_injective(world):
    main, _ctx, _clock = mainnet(world)
    assert [(source.chain, source.symbol, source.provider, source.fast) for source in main.sources if source.provider == "lifi" or source.fast] == [
        ("Arbitrum", "USDC", "circle", "lifi"), ("Base", "USDC", "circle", "lifi"), ("Arbitrum", "USDT", "lifi", None), ("Arbitrum", "ETH", "lifi", None), ("Base", "ETH", "lifi", None)]
    assert (ARB_ETH.coin, BASE_ETH.coin, ARB_USDT.coin, bool(ARB_ETH.feed), bool(BASE_ETH.feed)) == (True, True, False, True, True)
    test = bridge.Bridge(AppContext(settings=Settings(network="testnet", bridge_on=True), db=connect(":memory:"), chain=MockChain(clock=MockClock(START))), transport=httpx.MockTransport(world))
    assert all(source.fast is None and not source.coin and source.provider == "circle" for source in test.sources)
    # The one call a wallet is ever sent to LI.FI's contract for, and the read of a price feed, by their names.
    call = ("swapAndStartBridgeTokensViaPolymerCCTP((bytes32,string,string,address,address,address,uint256,uint256,bool,bool),"
            "(address,address,address,address,uint256,bytes,bool)[],(uint256,uint256,bytes32,bytes32,uint32,address,bytes))")
    assert bridge.LIFI_SEND == "0x" + keccak(text=call)[:4].hex() and bridge.LATEST_ROUND == "0x" + keccak(text="latestRoundData()")[:4].hex()
    assert bridge.CONTRACTS["lifi"] == {42161: {LIFI_DIAMOND}, 8453: {LIFI_DIAMOND}} and set(bridge.LIFI_USDC.values()) == {ARB_USDC.token, BASE_USDC.token}


@pytest.mark.parametrize(("source", "fast", "amount", "out", "least", "value"), [
    (BASE_USDC, True, 20_000_000, 19_945_411, 19_945_385, 0),
    (ARB_USDT, False, 50_000_000, 49_770_535, 49_521_553, 0),
    (BASE_ETH, False, 2 * 10**16, 30_407_681, 30_255_568, 2 * 10**16),
])
async def test_lifis_recorded_routes_pass_the_checks(world, source, fast, amount, out, least, value):
    main, _ctx, _clock = mainnet(world, bridge_lifi_key="a-key")
    quote = await main.quote(source, WALLET, amount, fast=fast)
    # The least that counts as arriving is read from the calldata: what crosses at worst, less both fees in full.
    assert (quote.provider, quote.send_to, quote.expected_out, quote.min_out, quote.send_value, quote.flat_fee) == ("lifi", LIFI_DIAMOND, out, least, value, 0)
    assert quote.send_data.startswith(bridge.LIFI_SEND) and FIXTURE_WALLET in quote.send_data
    asked = world.asked("li.quest")[-1]
    assert (asked["fromChain"], asked["toChain"], asked["fromToken"], asked["toToken"], asked["fromAmount"]) == (str(source.chain_id), "1776", source.token, MAIN_DEST.usdc, str(amount))
    assert (asked["fromAddress"], asked["toAddress"], asked["order"], asked["allowBridges"], asked["slippage"], asked["integrator"]) == (WALLET, WALLET, "FASTEST", "polymer", "0.005", "halotrade")
    assert world.lifi_keys == ["a-key"]


def _lifi_word(answer: dict, where: str, value) -> None:
    """One word of the recorded calldata set to something else."""
    data = answer["transactionRequest"]["data"]
    words = [data[10:][index:index + 64] for index in range(0, len(data) - 10, 64)]
    at, swaps, polymer = (int(words[index], 16) // 32 for index in range(3))
    first = swaps + 1 + int(words[swaps + 1], 16) // 32
    last = swaps + 1 + int(words[swaps + int(words[swaps], 16)], 16) // 32
    index = {
        "crossing": at + 4, "receiver": at + 5, "least": at + 6, "chain": at + 7, "call_after": at + 9, "taken_token": first + 2, "taken": first + 4,
        "last_deposit": last + 6, "polymer_fee": polymer, "other_receiver": polymer + 2, "solana": polymer + 3, "finality": polymer + 4, "refund": polymer + 5,
        "hook": polymer + int(words[polymer + 6], 16) // 32,
    }[where]
    words[index] = bridge._word(value)
    answer["transactionRequest"]["data"] = data[:10] + "".join(words)


LIFI_SPOILS = {
    "another receiver": lambda q: _lifi_word(q, "receiver", OTHER_WALLET),
    "another chain": lambda q: _lifi_word(q, "chain", 1),
    "a call after arriving": lambda q: _lifi_word(q, "call_after", 1),
    "another token crossing": lambda q: _lifi_word(q, "crossing", ARB_USDT.token),
    "far less may cross": lambda q: _lifi_word(q, "least", 19_000_000),
    "a fee that eats it": lambda q: _lifi_word(q, "polymer_fee", 900_000),
    "more taken than the amount": lambda q: _lifi_word(q, "taken", 20_000_001),
    "another token taken": lambda q: _lifi_word(q, "taken_token", ARB_USDT.token),
    "a receiver that is not an address": lambda q: _lifi_word(q, "other_receiver", 1),
    "a Solana receiver": lambda q: _lifi_word(q, "solana", 1),
    "another finality": lambda q: _lifi_word(q, "finality", 5),
    "leftovers to someone else": lambda q: _lifi_word(q, "refund", OTHER_WALLET),
    "a hook": lambda q: _lifi_word(q, "hook", 32),
    "another contract": lambda q: q["transactionRequest"].update(to="0x" + "9" * 40),
    "another call of the contract": lambda q: q["transactionRequest"].update(data="0xf434d6ca" + q["transactionRequest"]["data"][10:]),
    "another chain's transaction": lambda q: q["transactionRequest"].update(chainId=1),
    "the chain's coin for a token": lambda q: q["transactionRequest"].update(value="0x1"),
    "calldata cut short": lambda q: q["transactionRequest"].update(data=q["transactionRequest"]["data"][:330]),
    "an approval to someone else": lambda q: q["estimate"].update(approvalAddress="0x" + "9" * 40),
    "the slow route": lambda q: q.update(tool="polymerStandard"),
    "said to go to someone else": lambda q: q["action"].update(toAddress=OTHER_WALLET),
    "said to be another token": lambda q: q["action"]["toToken"].update(address=ARB_USDT.token),
    "said to be another amount": lambda q: q["action"].update(fromAmount="1"),
    "more out than went in": lambda q: q["estimate"].update(toAmount="21000000"),
    "no transaction": lambda q: q.pop("transactionRequest"),
}


@pytest.mark.parametrize("spoil", LIFI_SPOILS)
async def test_a_lifi_route_that_fails_any_check_is_refused(world, spoil):
    main, _ctx, _clock = mainnet(world)
    world.lifi_spoil = LIFI_SPOILS[spoil]
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(BASE_USDC, WALLET, 20_000_000, fast=True)


async def test_a_lifi_swap_may_take_from_the_wallet_only_once(world):
    main, _ctx, _clock = mainnet(world)
    world.lifi_spoil = lambda q: _lifi_word(q, "last_deposit", 1)  # the second step of the ETH route asking the wallet too
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(BASE_ETH, WALLET, 2 * 10**16)
    world.lifi_spoil = lambda q: q["transactionRequest"].update(value=hex(3 * 10**16))  # more of the coin than the amount
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(BASE_ETH, WALLET, 2 * 10**16)


async def test_no_lifi_route_lifi_resting_and_lifi_down_are_told_apart(world):
    main, ctx, clock = mainnet(world)
    world.lifi_quote_status = 404
    with pytest.raises(Exception) as none:
        await main.quote(ARB_USDT, WALLET, 50_000_000)
    assert (none.value.status, none.value.code) == (409, "ROUTE_UNAVAILABLE")
    world.lifi_quote_status = 429  # asked too often, by the whole site without a key
    with pytest.raises(Exception) as busy:
        await main.quote(ARB_USDT, WALLET, 50_000_000)
    assert (busy.value.status, busy.value.code) == (503, "ROUTE_BUSY")
    assert [(row["kind"], row["detail"]) for row in ctx.db.execute("SELECT kind, detail FROM alerts")] == [("bridge_lifi_limited", "key=no")]
    world.lifi_quote_status = 200
    asked = len(world.asked("li.quest"))
    with pytest.raises(Exception) as resting:
        await main.quote(ARB_USDT, OTHER_WALLET, 50_000_000)
    assert (resting.value.code, len(world.asked("li.quest"))) == ("ROUTE_BUSY", asked)  # left alone for a while
    clock.advance(bridge.LIFI_REST_MS)
    assert (await main.quote(ARB_USDT, OTHER_WALLET, 50_000_000)).provider == "lifi"
    world.lifi_quote_status = 502  # its own trouble
    with pytest.raises(bridge.BridgeUnavailable):
        await main.quote(ARB_USDT, WALLET, 50_000_000)


async def test_without_a_key_one_wallet_takes_only_its_share_of_lifis_quotes(world):
    main, _ctx, clock = mainnet(world)
    for _ in range(bridge.LIFI_KEYLESS_PER_WALLET):
        await main.quote(ARB_USDT, WALLET, 50_000_000)
    asked = len(world.asked("li.quest"))
    with pytest.raises(Exception) as busy:
        await main.quote(ARB_USDT, WALLET, 50_000_000)
    assert (busy.value.status, busy.value.code, len(world.asked("li.quest"))) == (429, "ROUTE_BUSY", asked)
    await main.quote(ARB_USDT, OTHER_WALLET, 50_000_000)  # another wallet has its own share
    clock.advance(bridge.LIFI_KEYLESS_WINDOW_MS)
    await main.quote(ARB_USDT, WALLET, 50_000_000)
    keyed, _ctx, _clock = mainnet(world, bridge_lifi_key="ours")
    for _ in range(bridge.LIFI_KEYLESS_PER_WALLET + 1):
        await keyed.quote(ARB_USDT, WALLET, 50_000_000)


async def test_a_coin_is_valued_by_its_chains_price_feed_or_not_at_all(world):
    main, _ctx, clock = mainnet(world)
    assert await main.coin_price(BASE_ETH) == Decimal("1527.11") and await main.worth(BASE_ETH, 2 * 10**16) == 30_542_200
    assert await main.worth(ARB_USDT, 50_000_000) == 50_000_000 and await main.worth(BNB_USDT, 50 * 10**18) == 50_000_000  # a dollar token is its own worth
    reads = [body["params"][0] for body in world.asked(urlsplit(BASE_ETH.rpc).netloc) if body["method"] == "eth_call"]
    assert reads == [{"to": BASE_ETH.feed, "data": bridge.LATEST_ROUND}]  # read once, and kept for a moment
    world.eth_usd = 2000 * 10**8
    assert await main.coin_price(BASE_ETH) == Decimal("1527.11")
    clock.advance(bridge.PRICE_KEEP_MS)
    assert await main.coin_price(BASE_ETH) == Decimal("2000")
    held = {(source["chain"], source["symbol"]): source for source in await main.balances(WALLET)}
    eth = held[("Base", "ETH")]
    assert (eth["coin"], eth["usd_price"], eth["gas_reserve"], eth["balance"], eth["min_usd"], eth["fast"]) == (True, "2000", "0.0003", "0.01", "10", None)
    assert (held[("Base", "USDC")]["fast"], held[("Base", "USDC")]["coin"], held[("Base", "USDC")]["usd_price"]) == ({"min_usd": "10"}, False, None)
    for age, answer in ((bridge.FEED_STALE_MS // 1000 + 1, 2000 * 10**8), (60, 0), (60, 2**255)):  # old, nothing, and a negative number
        world.feed_age_s, world.eth_usd = age, answer
        clock.advance(bridge.PRICE_KEEP_MS)
        with pytest.raises(bridge.BridgeUnavailable):
            await main.coin_price(BASE_ETH)
        with pytest.raises(bridge.BridgeUnavailable):
            await main.quote(BASE_ETH, WALLET, 2 * 10**16)
        assert not any(source["coin"] for source in await main.balances(WALLET))  # left out of the list: nothing to value it by
    assert world.asked("li.quest") == []  # and LI.FI is never asked about a coin with no price


def test_a_finished_lifi_transfer_is_read_from_its_real_answer():
    done = fixture("lifi_status_done")["response"]
    assert bridge._lifi_receive(done, 1776) == ("done", done["receiving"]["txHash"].lower())
    assert bridge._lifi_receive(done, 1439) == ("broken", None)  # finished somewhere else
    assert bridge._lifi_receive({**done, "substatus": "REFUNDED"}, 1776) == ("refunded", None)
    assert bridge._lifi_receive({**done, "status": "FAILED"}, 1776) == ("broken", None)
    for waiting in ({**done, "status": "PENDING"}, {"status": "NOT_FOUND"}, {}, None, []):
        assert bridge._lifi_receive(waiting, 1776) == ("pending", None)


@pytest.fixture
def quick(world, monkeypatch) -> Stage:
    """The test stage with LI.FI's route standing in on Arbitrum Sepolia."""
    stage = Stage(world)
    stand_in_lifi(stage.bridge, monkeypatch.setitem)
    return stage


async def test_the_quick_route_is_a_choice_on_a_source_that_has_one(quick, world):
    wallet, who = await quick.wallet()
    held = {(source["chain"], source["symbol"]): source for source in (await quick.client.post("/bridge/sources", json=who)).json()["sources"]}
    assert held[("Arbitrum Sepolia", "USDC")]["fast"] == {"min_usd": "10"} and held[("Base Sepolia", "USDC")]["fast"] is None
    plain = (await quick.quote(who, "20", SEPOLIA_FAST)).json()
    assert (plain["provider"], plain["fast"], plain["worth"], world.asked("li.quest")) == ("circle", False, "20", [])  # unasked for, it is the free route as before
    ask = {**who, "chain_id": SEPOLIA_FAST.chain_id, "token": SEPOLIA_FAST.token, "fast": True}
    quote = (await quick.client.post("/bridge/quote", json={**ask, "amount": "20"})).json()
    assert (quote["provider"], quote["fast"], quote["coin"], quote["worth"], quote["expected_out"], quote["min_out"], quote["flat_fee"]) == ("lifi", True, False, "20", "19.94601", "19.94601", None)
    approve, send = quote["steps"]
    assert (approve["kind"], approve["to"], approve["data"]) == ("approve", SEPOLIA_FAST.token, bridge.approval_data(LIFI_DIAMOND, 20_000_000))
    assert (send["kind"], send["to"], send["value"]) == ("send", LIFI_DIAMOND, "0x0") and send["data"].startswith(bridge.LIFI_SEND)
    assert (quick.row(quote["id"])["provider"], quick.row(quote["id"])["min_out"]) == ("lifi", "19946010")
    small = await quick.client.post("/bridge/quote", json={**ask, "amount": "7"})  # the quick route has its own minimum
    assert (small.status_code, small.json()["code"], small.json()["limit"]) == (400, "AMOUNT_BELOW_MIN", "min_usd=10")
    assert (await quick.quote(who, "7", SEPOLIA_FAST)).status_code == 200
    base = bridge.SOURCES["testnet"][1]
    none = await quick.client.post("/bridge/quote", json={**who, "chain_id": base.chain_id, "token": base.token, "amount": "20", "fast": True})
    assert (none.status_code, none.json()["code"]) == (400, "SOURCE_UNKNOWN")  # a source with no quick route is not quietly given the slow one


async def test_a_coin_is_sent_with_the_call_and_limited_by_what_it_is_worth(quick, world):
    _wallet, who = await quick.wallet()
    quote = (await quick.quote(who, "0.02", SEPOLIA_ETH)).json()
    assert (quote["provider"], quote["coin"], quote["symbol"], quote["amount_in"], quote["worth"], quote["flat_fee"]) == ("lifi", True, "ETH", "0.02", "30.5422", None)
    (send,) = quote["steps"]  # no approval: the coin goes with the call itself
    assert (send["kind"], send["to"], send["value"]) == ("send", LIFI_DIAMOND, hex(2 * 10**16))
    assert Decimal(quote["min_out"]) < Decimal(quote["expected_out"]) < Decimal(quote["worth"])
    assert not any(body["method"] == "eth_call" and body["params"][0]["data"].startswith(bridge.ALLOWANCE) for body in world.asked(urlsplit(ARB_SEPOLIA.rpc).netloc))
    asked = len(world.asked("li.quest"))
    for amount, code, limit in (("0.005", "AMOUNT_BELOW_MIN", "min_usd=10"), ("7", "AMOUNT_OVER", "max_usd=10000")):  # 7.6 and 10,675 dollars' worth
        answer = await quick.quote(who, amount, SEPOLIA_ETH)
        assert (answer.status_code, answer.json()["code"], answer.json()["limit"]) == (400, code, limit)
    world.feed_age_s = bridge.FEED_STALE_MS // 1000 + 1
    quick.clock.advance(bridge.PRICE_KEEP_MS)
    stale = await quick.quote(who, "0.02", SEPOLIA_ETH)
    assert (stale.status_code, stale.json()["code"]) == (503, "BRIDGE_UNAVAILABLE")
    assert len(world.asked("li.quest")) == asked  # none of those reached LI.FI


async def test_a_lifi_transfer_is_followed_to_its_arrival(quick, world):
    wallet, who = await quick.wallet()
    quote = (await quick.client.post("/bridge/quote", json={**who, "chain_id": SEPOLIA_FAST.chain_id, "token": SEPOLIA_FAST.token, "amount": "20", "fast": True})).json()
    world.source_tx(wallet.address.lower(), quote, TX)
    assert (await quick.sent(who, quote["id"])).status_code == 200
    assert (await quick.status(who, quote["id"]))["state"] == "arriving" and world.tracked == []  # Skip Go is not told of another provider's transfer
    assert (await quick.status(who, quote["id"]))["state"] == "arriving"  # LI.FI has not seen it yet
    assert world.asked("li.quest")[-1] == {"txHash": TX, "fromChain": str(SEPOLIA_FAST.chain_id), "toChain": str(TEST_DEST.evm_chain_id), "bridge": "polymer"}
    world.lifi_received(TX, MINT, TEST_DEST, status="PENDING", substatus="WAIT_DESTINATION_TRANSACTION")
    assert (await quick.status(who, quote["id"]))["state"] == "arriving"
    world.lifi_received(TX, MINT, TEST_DEST)
    assert (await quick.status(who, quote["id"]))["state"] == "arriving"  # said to be done, and Injective has no receipt yet
    world.minted(wallet.address.lower(), 19_946_010)
    done = await quick.status(who, quote["id"])
    assert (done["state"], done["amount_out"], done["provider"], done["dest_tx"]) == ("arrived", "19.94601", "lifi", MINT)
    assert bridge.summary(quick.ctx)["usd"] == "19.94601"


@pytest.mark.parametrize(("status", "substatus", "chain", "state", "detail"), [
    ("DONE", "REFUNDED", TEST_DEST.evm_chain_id, "failed", "CANCELLED"),
    ("FAILED", "UNKNOWN_ERROR", TEST_DEST.evm_chain_id, "check", "PROVIDER_ERROR"),
    ("DONE", "COMPLETED", 1, "check", "PROVIDER_ERROR"),  # finished on some other chain
])
async def test_a_lifi_transfer_that_was_refunded_or_went_wrong(quick, world, status, substatus, chain, state, detail):
    wallet, who = await quick.wallet()
    quote = (await quick.client.post("/bridge/quote", json={**who, "chain_id": SEPOLIA_FAST.chain_id, "token": SEPOLIA_FAST.token, "amount": "20", "fast": True})).json()
    world.source_tx(wallet.address.lower(), quote, TX)
    await quick.sent(who, quote["id"])
    await quick.status(who, quote["id"])
    world.lifi_received(TX, MINT, TEST_DEST, status=status, substatus=substatus)
    world.lifi_status[TX]["receiving"]["chainId"] = chain
    seen = await quick.status(who, quote["id"])
    assert (seen["state"], seen["detail"]) == (state, detail)
    assert bool(quick.alerts()) == (state == "check")


def test_a_database_from_before_lifi_is_rebuilt_with_its_rows(tmp_path):
    path = str(tmp_path / "before.sqlite")
    row = ("INSERT INTO inflows (id, eth_address, provider, source_chain, source_token, amount_in, expected_out, min_out, send_to, send_data_hash, send_value, state, "
           "quote_expires_ms, created_ms, updated_ms) VALUES (?, '0x1', ?, 1, '0x2', '1', '1', '1', '0x3', '0x4', '0', 'quoted', 1, 1, 1)")
    old = sqlite3.connect(path)
    old.execute(database._INFLOWS.replace("'circle','debridge','lifi'", "'circle','debridge'"))
    old.execute(row, ("kept", "debridge"))
    with pytest.raises(sqlite3.IntegrityError):
        old.execute(row, ("refused", "lifi"))
    old.commit()
    old.close()
    conn = connect(path)
    conn.execute(row, ("new", "lifi"))
    assert [(found["id"], found["provider"]) for found in conn.execute("SELECT id, provider FROM inflows ORDER BY id")] == [("kept", "debridge"), ("new", "lifi")]
    indexes = {found["name"] for found in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='inflows'")}
    assert {"inflows_wallet", "inflows_open"} <= indexes
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='inflows_before_lifi'").fetchone()[0] == 0
    conn.close()
    connect(path).close()  # and a second start changes nothing


# Amounts and settings.


def test_amounts_are_exact():
    assert bridge.units("20", 6) == 20_000_000 and bridge.units("0.000001", 6) == 1 and bridge.units("50.5", 18) == 505 * 10**17
    for bad in ("", ".5", "1.", "1,5", "20.0000001", " 20", "0x14", "1" * 13):
        with pytest.raises(ValueError):
            bridge.units(bad, 6)
    assert (bridge.human(19_999_668, 6), bridge.human(20_000_000, 6), bridge.human(5 * 10**15, 18), bridge.human(1, 18), bridge.human("0", 6)) == ("19.999668", "20", "0.005", "0", "0")
    assert bridge.human(1_999_999_999_999_999_999, 18) == "1.999999"  # never rounded up
    assert bridge.approval_data("0x" + "ab" * 20, 255) == "0x095ea7b3" + "0" * 24 + "ab" * 20 + "0" * 62 + "ff"


@pytest.mark.parametrize(("settings", "names"), [
    ({"bridge_min_usd": Decimal("0")}, "HALO_BRIDGE_MIN_USD"), ({"bridge_min_usd": Decimal("300")}, "HALO_BRIDGE_MIN_USD"),
    ({"bridge_max_usd": Decimal("20000")}, "HALO_BRIDGE_MAX_USD"), ({"bridge_debridge_min_usd": Decimal("1")}, "HALO_BRIDGE_DEBRIDGE_MIN_USD"),
    ({"bridge_wallet_daily": -1}, "HALO_BRIDGE_WALLET_DAILY"), ({"bridge_debridge_referral": "abc"}, "HALO_BRIDGE_DEBRIDGE_REFERRAL"),
    ({"bridge_lifi_min_usd": Decimal("1")}, "HALO_BRIDGE_LIFI_MIN_USD"), ({"bridge_lifi_min_usd": Decimal("20000")}, "HALO_BRIDGE_LIFI_MIN_USD"),
    ({"bridge_lifi_integrator": "halo trade!"}, "HALO_BRIDGE_LIFI_INTEGRATOR"), ({"bridge_lifi_integrator": ""}, "HALO_BRIDGE_LIFI_INTEGRATOR"),
])
def test_settings_that_make_no_sense_stop_the_start(settings, names):
    with pytest.raises(startup.ConfigError, match=names):
        startup.validate_settings(Settings(network="testnet", bridge_on=True, **settings))
    startup.validate_settings(Settings(network="testnet", bridge_on=False, **settings))  # off: not looked at


def test_a_node_address_must_be_plain_https(monkeypatch):
    monkeypatch.setenv("HALO_BRIDGE_RPC_56", "http://node.example")
    with pytest.raises(startup.ConfigError, match="HALO_BRIDGE_RPC_56"):
        startup.validate_settings(Settings(network="testnet", bridge_on=True))
    monkeypatch.setenv("HALO_BRIDGE_RPC_56", "https://user:pw@node.example")
    with pytest.raises(startup.ConfigError, match="HALO_BRIDGE_RPC_56"):
        startup.validate_settings(Settings(network="testnet", bridge_on=True))
    monkeypatch.setenv("HALO_BRIDGE_RPC_56", "https://node.example/v1/key")
    startup.validate_settings(Settings(network="testnet", bridge_on=True))
