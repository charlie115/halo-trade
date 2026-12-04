"""Connecting a wallet app through Reown's AppKit: offered only where a project is set, and the
page's security policy opened for exactly what AppKit needs and nothing wider."""
from __future__ import annotations

import httpx
import pytest

from halo_trade import onboarding, startup
from halo_trade.api import create_app
from halo_trade.chain.mock import MockChain, MockClock
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from tests.test_onboarding_api import START

PROJECT = "0123456789abcdef0123456789abcdef"


def stage(**settings):
    clock = MockClock(START)
    ctx = AppContext(settings=Settings(network="testnet", **settings), db=connect(":memory:"), chain=MockChain(clock=clock, auto_mine=True), clock=clock)
    app = create_app(ctx)
    return ctx, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test")


def directives(ctx: AppContext) -> dict[str, list[str]]:
    policy = onboarding._security_headers(ctx)["Content-Security-Policy"]
    return {part.split()[0]: part.split()[1:] for part in policy.split(";") if part.strip()}


async def test_without_a_project_nothing_of_reown_is_offered_or_allowed():
    ctx, client = stage()
    assert (await client.get("/onboard/config")).json()["reown_project_id"] is None
    policy = onboarding._security_headers(ctx)["Content-Security-Policy"]
    for word in ("walletconnect", "web3modal", "reown", "blob:", "unsafe-inline", "sha256-", "frame-src", "style-src-elem", "style-src-attr"):
        assert word not in policy, word
    assert directives(ctx)["style-src"] == ["'self'"] and directives(ctx)["img-src"] == ["'self'", "data:"] and directives(ctx)["font-src"] == ["'self'"]


async def test_with_a_project_the_policy_names_what_appkit_needs_and_no_more():
    plain, _client = stage()
    ctx, client = stage(reown_project_id=PROJECT)
    assert (await client.get("/onboard/config")).json()["reown_project_id"] == PROJECT
    before, after = directives(plain), directives(ctx)
    assert after["connect-src"] == [*before["connect-src"], *onboarding.REOWN_CONNECT]
    assert after["img-src"] == ["'self'", "data:", "blob:"] and after["font-src"] == ["'self'", "https://fonts.reown.com"]
    assert after["frame-src"] == ["https://verify.walletconnect.org"]
    # Scripts are as strict as before, and so is every style that is not one of AppKit's own.
    assert after["script-src"] == before["script-src"] == ["'self'"] and after["style-src"] == ["'self'"]
    assert after["style-src-elem"] == ["'self'", *onboarding.REOWN_STYLE_HASHES] and len(set(onboarding.REOWN_STYLE_HASHES)) == 5
    assert all(item.startswith("'sha256-") and item.endswith("='") for item in onboarding.REOWN_STYLE_HASHES)
    assert after["style-src-attr"] == ["'unsafe-inline'"]
    for name, sources in after.items():
        assert not {"*", "https:", "wss:", "http:", "'unsafe-eval'"} & set(sources), name
        if name != "style-src-attr":
            assert "'unsafe-inline'" not in sources, name
    for name in ("default-src", "object-src", "base-uri", "frame-ancestors", "form-action"):
        assert after[name] == before[name]


@pytest.mark.parametrize("bad", ["abc", "0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcdeg", "0123456789abcdef0123456789abcdef0"])
def test_a_project_id_that_is_not_one_stops_the_start(bad):
    with pytest.raises(startup.ConfigError, match="HALO_REOWN_PROJECT_ID"):
        startup.validate_settings(Settings(network="testnet", reown_project_id=bad))
    startup.validate_settings(Settings(network="testnet", reown_project_id=PROJECT))
    startup.validate_settings(Settings(network="testnet"))


async def test_the_page_is_told_whether_a_computer_may_use_the_browser_extension():
    _ctx, client = stage(reown_project_id=PROJECT)
    assert (await client.get("/onboard/config")).json()["wallet_extension"] is False  # the QR code only, by default
    _ctx, client = stage(reown_project_id=PROJECT, wallet_extension=True)
    assert (await client.get("/onboard/config")).json()["wallet_extension"] is True
