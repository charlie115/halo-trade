"""Invite only (HALO_ALLOWED_WALLETS): who may join and start an agent, and that a wallet taken off
the list keeps every way out."""
from __future__ import annotations

import dataclasses

import pytest
from eth_account import Account

from halo_trade.config import Settings
from halo_trade.startup import ConfigError, parse_allowed_wallets, validate_settings
from tests.test_onboarding_api import Bench


def _invite(b: Bench, *wallets) -> None:
    b.ctx.settings = dataclasses.replace(b.ctx.settings, allowed_wallets=",".join(w.address for w in wallets))


async def test_an_empty_list_lets_any_wallet_join():
    b = Bench()
    assert (await b.client.get("/onboard/config")).json()["invite_only"] is False
    await b.started()


async def test_a_wallet_off_the_list_gets_no_sign_in_message():
    b = Bench()
    _invite(b, Account.create())
    assert (await b.client.get("/onboard/config")).json()["invite_only"] is True
    stranger = Account.create()
    b.fund(stranger)
    refused = await b.client.post("/onboard/start", json={"eth_address": stranger.address, "action": "onboard"})
    assert refused.status_code == 403 and refused.json()["code"] == "NOT_INVITED"
    assert b.user(stranger) is None


async def test_an_invited_wallet_joins_and_starts_whatever_the_case_of_its_address():
    b = Bench()
    wallet = Account.create()
    b.ctx.settings = dataclasses.replace(b.ctx.settings, allowed_wallets=f" {wallet.address.lower()} , ")
    b.fund(wallet)
    session = await b.session(wallet)
    done = await b.client.post("/onboard/complete", json={"eth_address": wallet.address, "session": session})
    assert done.status_code == 200, done.text
    resumed = await b.client.post("/onboard/resume", json={**await b.proof(wallet, "resume", preset="trend"), "preset": "trend"})
    assert resumed.status_code == 200, resumed.text


async def test_a_wallet_taken_off_the_list_can_stop_and_close_but_not_start_again():
    b = Bench()
    wallet, session = await b.started()
    _invite(b, Account.create())  # the list changed: this wallet is no longer on it
    again = await b.session(wallet)  # signing in still works, so the owner can always get out
    paused = await b.client.post("/onboard/pause", json={**await b.proof(wallet, "pause")})
    assert paused.status_code == 200, paused.text
    assert (await b.close(wallet, again)).status_code in (200, 409)  # 409: nothing open to close
    refused = await b.client.post("/onboard/start", json={"eth_address": wallet.address, "action": "resume", "preset": "trend"})
    assert refused.status_code == 403 and refused.json()["code"] == "NOT_INVITED"


def test_the_list_must_be_wallet_addresses():
    assert parse_allowed_wallets("") == frozenset()
    assert parse_allowed_wallets("0xAbC0000000000000000000000000000000000001,") == {"0xabc0000000000000000000000000000000000001"}
    with pytest.raises(ConfigError):
        parse_allowed_wallets("inj1abc")


def test_mainnet_refuses_to_start_with_no_invited_wallets(tmp_path):
    key = tmp_path / "grantee.key"
    key.write_text("00")
    base = Settings(
        network="mainnet", chain_backend="injective", public_base_url="https://trade.example.com",
        grantee_key_path=str(key), allow_mainnet=True,
    )
    with pytest.raises(ConfigError, match="HALO_ALLOWED_WALLETS"):
        validate_settings(base)
    validate_settings(dataclasses.replace(base, allowed_wallets="0x" + "1" * 40))
