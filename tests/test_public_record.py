"""A wallet's record is private until its owner publishes it, and then anyone reads exactly what is
stored: the receipts, where Injective keeps its side, and nothing this server worked out."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from halo_trade import receipts, record, runs
from tests.test_onboarding_api import Bench

D = Decimal


@pytest.fixture
def b() -> Bench:
    return Bench()


def address(wallet) -> str:
    return wallet.address.lower()


async def publish(b: Bench, wallet, session: str, public: bool = True):
    return await b.client.post("/onboard/record/publish", json={"eth_address": wallet.address, "session": session, "public": public})


async def test_a_record_is_private_until_its_owner_publishes_it(b):
    wallet, session = await b.started()
    about = f"/record/{address(wallet)}/about.json"
    for path in (about, f"/record/{address(wallet)}/receipts.json"):
        refused = await b.client.get(path)
        assert refused.status_code == 404 and refused.json() == {"ok": False, "code": "NOT_PUBLIC", "limit": None}
    assert (await b.agent(wallet, session)).json()["record"] == {"public": False, "path": f"/record/{address(wallet)}"}

    done = await publish(b, wallet, session)
    assert done.status_code == 200 and done.json() == {"ok": True, "public": True, "path": f"/record/{address(wallet)}"}
    assert (await b.agent(wallet, session)).json()["record"]["public"] is True
    shown = (await b.client.get(about)).json()
    user = b.user(wallet)
    market = await b.chain.market()
    assert shown["subaccount"] == user["subaccount_id"] and shown["inj_address"] == user["inj_address"]
    assert (shown["network"], shown["market"], shown["market_id"], shown["quote_decimals"]) == ("testnet", market.ticker, market.market_id, 6)
    assert shown["prefix"] == receipts.MEMO_PREFIX and shown["page"] == receipts.CHAIN_MAX
    assert shown["head"] == dict(zip(("seq", "hash"), receipts.head(b.ctx.db, user["id"]))) and shown["seals"] == []
    # Where a reader finds Injective's side of it: all of them Injective's own hosts.
    for key in ("explorer_tx", "explorer_api", "trades_api", "lcd"):
        assert shown[key].startswith("https://") and "injective.network" in shown[key]
    assert shown["trades_api"].endswith("/api/exchange/derivative/v2/trades")
    # Publishing again keeps the day it was first opened.
    b.clock.advance(60_000)
    await publish(b, wallet, session)
    assert (await b.client.get(about)).json()["published_ms"] == shown["published_ms"]

    assert (await publish(b, wallet, session, public=False)).json()["public"] is False
    assert (await b.client.get(about)).status_code == 404


async def test_only_the_owners_session_can_publish(b):
    wallet, session = await b.started()
    assert (await publish(b, wallet, "x" * 40)).status_code in (401, 403)
    other, other_session = await b.started()
    assert (await b.client.post("/onboard/record/publish", json={"eth_address": wallet.address, "session": other_session, "public": True})).status_code in (401, 403)
    assert (await b.client.get(f"/record/{address(wallet)}/about.json")).status_code == 404
    assert (await b.client.post("/onboard/record/publish", json={"eth_address": wallet.address, "session": session})).status_code == 422  # says which


async def test_a_wallet_that_does_not_exist_reads_the_same_as_a_private_one(b):
    wallet, _ = await b.started()
    private = await b.client.get(f"/record/{address(wallet)}/about.json")
    for unknown in ("0x" + "ab" * 20, "not-an-address", "0x123"):
        answer = await b.client.get(f"/record/{unknown}/about.json")
        assert (answer.status_code, answer.json()) == (private.status_code, private.json())
    # The page itself is served for any address: it asks for the record and says there is none.
    page = await b.client.get(f"/record/{address(wallet)}")
    assert page.status_code in (200, 503)  # 503 where the page was not built into this image
    if page.status_code == 200:
        assert "connect-src" in page.headers["content-security-policy"]


async def test_the_receipts_are_served_exactly_as_stored_and_in_pages(b, monkeypatch):
    wallet, session = await b.started()
    for preset in ("steady", "trend", "reversal"):  # each ends a run and starts the next: two receipts
        resumed = await b.client.post("/onboard/resume", json={**await b.proof(wallet, "resume", preset=preset), "preset": preset})
        assert resumed.status_code == 200, resumed.text
    await publish(b, wallet, session)
    user = b.user(wallet)
    stored = receipts.chain(b.ctx.db, user["id"], 1, receipts.CHAIN_MAX)
    assert len(stored) == 7
    base = f"/record/{address(wallet)}/receipts.json"
    assert (await b.client.get(base)).json() == {"ok": True, "receipts": stored, "next_seq": None}

    monkeypatch.setattr(receipts, "CHAIN_MAX", 3)
    read, start = [], 1
    while start is not None:
        page = (await b.client.get(base, params={"from_seq": start})).json()
        assert len(page["receipts"]) <= 3
        read.extend(page["receipts"])
        start = page["next_seq"]
    assert read == stored
    assert (await b.client.get(base, params={"from_seq": 99})).json() == {"ok": True, "receipts": [], "next_seq": None}
    assert (await b.client.get(base, params={"from_seq": 0})).status_code == 400
    # What a stranger was handed is enough to check the record, with no other word from us.
    runs_read = record.read(read, [])["runs"]
    assert [(run["run"], run["stop_reason"], run["manifest"]["preset"]) for run in runs_read] == [
        (1, "superseded", "trend"), (2, "superseded", "steady"), (3, "superseded", "trend"), (4, None, "reversal"),
    ]


async def test_revoking_access_takes_the_record_private(b):
    wallet, session = await b.started()
    await publish(b, wallet, session)
    assert (await b.client.get(f"/record/{address(wallet)}/about.json")).status_code == 200
    assert (await b.client.post("/onboard/revoke", json=await b.proof(wallet, "revoke"))).status_code == 200
    assert (await b.client.get(f"/record/{address(wallet)}/about.json")).status_code == 404
    # The receipts themselves are kept: the stop is the last of them.
    last = json.loads(receipts.chain(b.ctx.db, b.user(wallet)["id"], 1, receipts.CHAIN_MAX)[-1]["body"])
    assert (last["kind"], last["reason"]) == (runs.STOP, "revoked")


async def test_reads_are_limited_for_each_client(b):
    from halo_trade import public_record

    wallet, session = await b.started()
    await publish(b, wallet, session)
    path = f"/record/{address(wallet)}/about.json"
    codes = [(await b.client.get(path)).status_code for _ in range(public_record.READS_PER_MIN + 1)]
    assert codes[:-1] == [200] * public_record.READS_PER_MIN and codes[-1] == 429


# ---------------------------------------------------------------------- the same check from a terminal
def the_script():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("check_record", Path(__file__).resolve().parent.parent / "scripts" / "check_record.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def served(b: Bench, wallet) -> dict[str, dict]:
    """What the script would fetch from the service, by address."""
    base = f"https://site.example/record/{address(wallet)}"
    return {
        f"{base}/about.json": (await b.client.get(f"/record/{address(wallet)}/about.json")).json(),
        f"{base}/receipts.json?from_seq=1": (await b.client.get(f"/record/{address(wallet)}/receipts.json")).json(),
    }


async def test_the_script_checks_a_published_record_and_refuses_a_changed_one(b, monkeypatch, capsys):
    wallet, session = await b.started()
    await publish(b, wallet, session)
    pages = await served(b, wallet)
    script = the_script()

    def get(url: str):
        if url in pages:
            return pages[url]
        if "/api/exchange/derivative/v2/trades?" in url:
            return {"paging": {"total": 0}}  # Injective's answer for an account with no fills
        raise script.Unread(url)

    monkeypatch.setattr(script, "get", get)
    arguments = ["check_record.py", "https://site.example/", wallet.address]
    assert script.main(arguments) == 0
    out = capsys.readouterr().out
    assert "1 records read: every fingerprint and every link holds." in out
    assert "Injective holds nothing yet" in out and "Run 1" in out and "0 decisions" in out

    receipts_url = next(url for url in pages if "receipts.json" in url)
    pages[receipts_url]["receipts"][0]["body"] = pages[receipts_url]["receipts"][0]["body"].replace('"run":1', '"run":7')
    assert script.main(arguments) == 1
    assert "NOT INTACT: receipt 1 does not match its hash" in capsys.readouterr().err
    # What cannot be read is neither: a private record, or a service that is down.
    monkeypatch.setattr(script, "get", lambda url: (_ for _ in ()).throw(script.Unread("HTTP 404")))
    assert script.main(arguments) == 2
    assert script.main(["check_record.py"]) == 2
