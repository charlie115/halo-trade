"""The fee of an owner's own transactions, paid by the server through Injective's fee delegation:
the server signs only the page's own four transactions, for the signed-in wallet, and a few a day.
The typed data's hash is checked against what a MetaMask-style signer computes (fixtures/gas, made
with @metamask/eth-sig-util from the page's own tx.js)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from eth_account import Account

from halo_trade import gas, onboarding
from halo_trade.chain.mock import MockChain
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from tests.test_onboarding_api import Bench

SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "gas" / "typed_samples.json").read_text())
USDC = "erc20:0x0C382e685bbeeFE5d3d9C29e29E341fEE8E84C5d"  # what the mock market quotes in, as the TEST market does (see facts)
OTHER = "0x" + "ab" * 20


def test_the_hash_is_the_one_a_wallet_signs_for_each_of_the_four():
    for kind, sample in SAMPLES.items():
        assert "0x" + gas.digest(sample["typed"]).hex() == sample["digest"], kind


def compact(value) -> str:
    return json.dumps(value, separators=(",", ":"))


def typed(kind: str, wallet_eth: str, payer: str, market_id: str, *, chain_id: str = "injective-888", evm_chain_id: int = 11155111, fee: dict | None = None,
          memo: str = "", msgs: list | None = None) -> dict:
    """The page's typed data for one of its transactions, as tx.js builds it (the samples' shape)."""
    inj = onboarding.eth_to_inj(wallet_eth)
    sub = wallet_eth.lower() + "0" * 23 + "1"
    if msgs is None:
        if kind in ("deposit", "withdraw"):
            name = "MsgDeposit" if kind == "deposit" else "MsgWithdraw"
            msgs = [{"@type": f"/injective.exchange.v2.{name}", "sender": inj, "subaccount_id": sub, "amount": {"denom": USDC, "amount": "50000000"}}]
        elif kind == "grant":
            msgs = [{"@type": "/cosmos.authz.v1beta1.MsgGrant", "granter": inj, "grantee": payer, "grant": {"authorization": {
                "@type": authz, "subaccount_id": sub, "market_ids": [market_id]}, "expiration": "2027-01-15T08:00:00Z"}}
                for authz in ("/injective.exchange.v2.CreateDerivativeMarketOrderAuthz", "/injective.exchange.v2.CancelDerivativeOrderAuthz")]
        else:
            msgs = [{"@type": "/cosmos.authz.v1beta1.MsgRevoke", "granter": inj, "grantee": payer, "msg_type_url": url}
                    for url in ("/injective.exchange.v2.MsgCreateDerivativeMarketOrder", "/injective.exchange.v2.MsgCancelDerivativeOrder")]
    context = {"account_number": 12, "chain_id": chain_id, "fee": fee or {"amount": [{"denom": "inj", "amount": "80000000000000"}], "gas": 500000, "payer": payer},
               "memo": memo, "sequence": 3, "timeout_height": 1040}
    base = SAMPLES["deposit"]["typed"]
    return {"types": base["types"], "primaryType": "Tx", "domain": {**base["domain"], "chainId": hex(evm_chain_id)}, "message": {"context": compact(context), "msgs": compact(msgs)}}


class Paying(Bench):
    def __init__(self, **settings) -> None:
        super().__init__()
        self.ctx.settings = Settings(network="testnet", **settings)

    async def ask(self, wallet, session: str, typed_data: dict):
        return await self.client.post("/onboard/gas", json={"eth_address": wallet.address, "session": session, "typed_data": typed_data})


@pytest.fixture
def b() -> Paying:
    return Paying(pay_user_gas=True)


async def facts(b: Paying) -> tuple[str, str]:
    config = (await b.client.get("/onboard/config")).json()
    global USDC
    USDC = config["market"]["quote_denom"]
    return config["fee_payer"], config["market"]["market_id"]


async def test_off_unless_switched_on_and_the_page_is_told_who_pays():
    off = Paying()
    wallet = Account.create()
    session = await off.session(wallet)
    assert (await off.client.get("/onboard/config")).json()["fee_payer"] is None
    answer = await off.ask(wallet, session, typed("deposit", wallet.address, "inj1x", "0x"))
    assert (answer.status_code, answer.json()["code"]) == (404, "GAS_OFF")


@pytest.mark.parametrize("kind", ["deposit", "withdraw", "grant", "revoke"])
async def test_the_page_s_own_transactions_are_paid_for_with_the_grantee_s_signature(b, kind):
    payer, market_id = await facts(b)
    assert payer == b.chain.signer
    wallet = Account.create()
    session = await b.session(wallet)
    data = typed(kind, wallet.address, payer, market_id)
    answer = await b.ask(wallet, session, data)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    signature = bytes.fromhex(body["signature"][2:])
    assert (body["kind"], body["payer"], len(signature), signature[64] in (0, 1)) == (kind, payer, 65, True)
    signer = Account.from_key(MockChain.FEE_PAYER_KEY).address.lower()
    assert gas.recover(gas.digest(data), signature) == onboarding.eth_to_inj(signer)
    row = b.ctx.db.execute("SELECT kind, inj_address FROM gas_paid").fetchone()
    assert (row["kind"], row["inj_address"]) == (kind, onboarding.eth_to_inj(wallet.address.lower()))


def _spoil(name: str, wallet_eth: str, payer: str, market_id: str) -> dict:
    other_inj = onboarding.eth_to_inj(OTHER)
    other_sub = OTHER + "0" * 23 + "1"
    usdc_to = lambda **over: [{"@type": "/injective.exchange.v2.MsgDeposit", "sender": onboarding.eth_to_inj(wallet_eth),  # noqa: E731
                               "subaccount_id": wallet_eth.lower() + "0" * 23 + "1", "amount": {"denom": USDC, "amount": "1"}, **over}]
    return {
        "someone else's subaccount": typed("deposit", wallet_eth, payer, market_id, msgs=usdc_to(subaccount_id=other_sub)),
        "someone else's deposit": typed("deposit", wallet_eth, payer, market_id, msgs=usdc_to(sender=other_inj)),
        "another token": typed("deposit", wallet_eth, payer, market_id, msgs=usdc_to(amount={"denom": "inj", "amount": "1"})),
        "a transfer": typed("deposit", wallet_eth, payer, market_id, msgs=[{"@type": "/cosmos.bank.v1beta1.MsgSend", "from_address": onboarding.eth_to_inj(wallet_eth),
                                                                            "to_address": other_inj, "amount": [{"denom": "inj", "amount": "1"}]}]),
        "a grant to someone else": typed("grant", wallet_eth, payer, market_id, msgs=[{"@type": "/cosmos.authz.v1beta1.MsgGrant", "granter": onboarding.eth_to_inj(wallet_eth),
                                         "grantee": other_inj, "grant": {"authorization": {"@type": "/injective.exchange.v2.CreateDerivativeMarketOrderAuthz",
                                         "subaccount_id": wallet_eth.lower() + "0" * 23 + "1", "market_ids": [market_id]}}}]),
        "a grant of a withdrawal": typed("grant", wallet_eth, payer, market_id, msgs=[{"@type": "/cosmos.authz.v1beta1.MsgGrant", "granter": onboarding.eth_to_inj(wallet_eth),
                                         "grantee": payer, "grant": {"authorization": {"@type": "/cosmos.authz.v1beta1.GenericAuthorization", "msg": "/injective.exchange.v2.MsgWithdraw"}}}]),
        "another market": typed("grant", wallet_eth, payer, market_id, msgs=[{"@type": "/cosmos.authz.v1beta1.MsgGrant", "granter": onboarding.eth_to_inj(wallet_eth),
                                "grantee": payer, "grant": {"authorization": {"@type": "/injective.exchange.v2.CreateDerivativeMarketOrderAuthz",
                                "subaccount_id": wallet_eth.lower() + "0" * 23 + "1", "market_ids": ["0x" + "cd" * 32]}}}]),
        "a mixed transaction": typed("deposit", wallet_eth, payer, market_id, msgs=usdc_to() + [{"@type": "/cosmos.authz.v1beta1.MsgRevoke", "granter": onboarding.eth_to_inj(wallet_eth),
                                     "grantee": payer, "msg_type_url": "/injective.exchange.v2.MsgCancelDerivativeOrder"}]),
        "another payer": typed("deposit", wallet_eth, other_inj, market_id),
        "a fee with a granter": typed("deposit", wallet_eth, payer, market_id, fee={"amount": [{"denom": "inj", "amount": "1"}], "gas": 500000, "payer": payer, "granter": other_inj}),
        "a fee too high": typed("deposit", wallet_eth, payer, market_id, fee={"amount": [{"denom": "inj", "amount": str(10**16)}], "gas": 500000, "payer": payer}),
        "too much gas": typed("deposit", wallet_eth, payer, market_id, fee={"amount": [{"denom": "inj", "amount": "1"}], "gas": 5000000, "payer": payer}),
        "another chain": typed("deposit", wallet_eth, payer, market_id, chain_id="injective-1"),
        "another wallet chain id": typed("deposit", wallet_eth, payer, market_id, evm_chain_id=1),
        "a memo": typed("deposit", wallet_eth, payer, market_id, memo="hello"),
    }


async def test_anything_but_the_page_s_own_transaction_for_this_wallet_is_refused(b):
    payer, market_id = await facts(b)
    wallet = Account.create()
    session = await b.session(wallet)
    for name, data in _spoil("", wallet.address, payer, market_id).items():
        b.clock.advance(61_000)  # past the per-minute limit
        answer = await b.ask(wallet, session, data)
        assert answer.status_code == 400, (name, answer.text)
    broken = typed("deposit", wallet.address, payer, market_id)
    broken["types"] = {**broken["types"], "Tx": [{"name": "context", "type": "string"}]}
    assert (await b.ask(wallet, session, broken)).json()["code"] == "TYPED_DATA_SHAPE"
    assert b.ctx.db.execute("SELECT COUNT(*) FROM gas_paid").fetchone()[0] == 0  # nothing was signed


async def test_it_needs_the_wallet_s_session_and_has_a_daily_limit():
    b = Paying(pay_user_gas=True, pay_user_gas_daily=2)
    payer, market_id = await facts(b)
    wallet = Account.create()
    session = await b.session(wallet)
    answer = await b.client.post("/onboard/gas", json={"eth_address": wallet.address, "session": "x" * 32, "typed_data": typed("deposit", wallet.address, payer, market_id)})
    assert (answer.status_code, answer.json()["code"]) == (401, "SESSION_REQUIRED")
    for amount in ("1", "2"):
        data = typed("deposit", wallet.address, payer, market_id, fee={"amount": [{"denom": "inj", "amount": amount}], "gas": 500000, "payer": payer})
        assert (await b.ask(wallet, session, data)).status_code == 200
    third = await b.ask(wallet, session, typed("deposit", wallet.address, payer, market_id))
    assert (third.status_code, third.json()["code"]) == (429, "GAS_DAILY_LIMIT")
    b.clock.advance(gas.DAY_MS)  # a new UTC day
    session = await b.session(wallet)
    assert (await b.ask(wallet, session, typed("deposit", wallet.address, payer, market_id))).status_code == 200


def test_the_settings_and_the_table_exist():
    ctx = AppContext(settings=Settings(network="testnet"), db=connect(":memory:"), chain=MockChain())
    assert ctx.settings.pay_user_gas is False and ctx.settings.pay_user_gas_daily == 100 and ctx.settings.pay_user_gas_global_daily == 20000
    assert ctx.db.execute("SELECT COUNT(*) FROM gas_paid").fetchone()[0] == 0
