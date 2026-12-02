"""The lab's screens on the server: who may sign in, what a lab session opens, and (against a real
TimescaleDB, when HALO_TEST_MARKETDB_URL is set) what the page reads and the one write it may make."""
from __future__ import annotations

import dataclasses

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from halo_trade.api import create_app
from halo_trade.chain.mock import MockChain, MockClock
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from halo_trade.lab import web
from tests import test_lab_db as labdb
from tests.test_marketdb_db import URL, url_for

NOW = labdb.NOW + 3_600_000
OPERATOR = Account.create()
STRANGER = Account.create()


class Bench:
    def __init__(self, read_url: str = "postgresql://halo_reader:x@127.0.0.1:1/none", submit_url: str = "", operators: str | None = None) -> None:
        self.clock = MockClock(NOW)
        settings = Settings(
            network="testnet", lab_operators=OPERATOR.address if operators is None else operators, marketdb_read_url=read_url, marketdb_lab_submit_url=submit_url,
        )
        self.ctx = AppContext(settings=settings, db=connect(":memory:"), chain=MockChain(clock=self.clock, auto_mine=True), clock=self.clock)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(self.ctx), raise_app_exceptions=False), base_url="http://test")

    def set(self, **changes) -> None:
        self.ctx.settings = dataclasses.replace(self.ctx.settings, **changes)

    async def sign_in(self, wallet=OPERATOR) -> httpx.Response:
        start = await self.client.post("/lab/api/start", json={"eth_address": wallet.address})
        assert start.status_code == 200, start.text
        signature = "0x" + wallet.sign_message(encode_defunct(text=start.json()["message"])).signature.hex().removeprefix("0x")
        return await self.client.post("/lab/api/login", json={"eth_address": wallet.address, "signature": signature})

    async def session(self) -> dict[str, str]:
        login = await self.sign_in()
        assert login.status_code == 200, login.text
        return {"Authorization": f"Bearer {login.json()['session']}"}


async def test_only_a_listed_wallet_signs_in_and_its_message_says_what_the_lab_can_do():
    bench = Bench()
    refused = await bench.client.post("/lab/api/start", json={"eth_address": STRANGER.address})
    assert refused.status_code == 403 and refused.json()["code"] == "NOT_OPERATOR"
    assert bench.ctx.db.execute("SELECT count(*) FROM onboard_challenges").fetchone()[0] == 0  # nothing stored for it
    start = await bench.client.post("/lab/api/start", json={"eth_address": OPERATOR.address})
    message = start.json()["message"]
    assert "backtest lab" in message and "cannot trade or move funds" in message and message.endswith("Request ID: lab")
    login = await bench.sign_in()
    assert login.status_code == 200 and login.json()["eth_address"] == OPERATOR.address.lower(), login.text
    headers = {"Authorization": f"Bearer {login.json()['session']}"}
    me = await bench.client.get("/lab/api/me", headers=headers)
    assert me.json()["eth_address"] == OPERATOR.address.lower() and me.json()["submit"] is False


async def test_a_signature_for_anything_else_does_not_open_the_lab():
    bench = Bench()
    await bench.client.post("/lab/api/start", json={"eth_address": OPERATOR.address})
    onboard = await bench.client.post("/onboard/start", json={"eth_address": OPERATOR.address, "action": "onboard"})
    signature = "0x" + OPERATOR.sign_message(encode_defunct(text=onboard.json()["message"])).signature.hex().removeprefix("0x")
    wrong = await bench.client.post("/lab/api/login", json={"eth_address": OPERATOR.address, "signature": signature})
    assert wrong.status_code == 401 and wrong.json()["code"] == "BAD_SIGNATURE"
    # ...and the other way round: a lab session is not a dashboard session.
    headers = await bench.session()
    session = headers["Authorization"].split()[1]
    agent = await bench.client.post("/onboard/agent", json={"eth_address": OPERATOR.address, "session": session})
    assert agent.status_code == 401


async def test_a_session_ends_with_its_time_its_logout_or_its_wallet_leaving_the_list():
    bench = Bench()
    headers = await bench.session()
    assert (await bench.client.get("/lab/api/menus", headers=headers)).status_code == 200
    for bad in ({}, {"Authorization": "Bearer short"}, {"Authorization": "Bearer " + "x" * 40}):
        assert (await bench.client.get("/lab/api/menus", headers=bad)).json()["code"] == "LAB_SIGN_IN"
    bench.set(lab_operators=STRANGER.address)
    assert (await bench.client.get("/lab/api/menus", headers=headers)).status_code == 401  # off the list: out at once
    bench.set(lab_operators=OPERATOR.address)
    assert (await bench.client.post("/lab/api/logout", headers=headers)).status_code == 200
    assert (await bench.client.get("/lab/api/menus", headers=headers)).status_code == 401
    headers = await bench.session()
    bench.clock.advance(web.SESSION_TTL_MS)
    assert (await bench.client.get("/lab/api/menus", headers=headers)).status_code == 401


async def test_an_operator_keeps_a_few_sessions_and_the_oldest_goes():
    bench = Bench()
    sessions = []
    for _ in range(web.SESSIONS_PER_OPERATOR + 1):
        sessions.append(await bench.session())
        bench.clock.advance(1000)
    codes = [(await bench.client.get("/lab/api/me", headers=h)).status_code for h in sessions]
    assert codes == [401] + [200] * web.SESSIONS_PER_OPERATOR


async def test_with_no_operators_or_no_database_the_lab_is_off():
    for bench in (Bench(operators=""), Bench(read_url="")):
        start = await bench.client.post("/lab/api/start", json={"eth_address": OPERATOR.address})
        assert start.status_code == 503 and start.json()["code"] == "LAB_OFF"


async def test_the_menus_offer_what_a_study_may_ask():
    bench = Bench()
    menus = (await bench.client.get("/lab/api/menus", headers=await bench.session())).json()
    assert set(menus["presets"]) == {"trend", "steady", "reversal"} and menus["kinds"] == ["replay", "sweep", "robustness"]
    trend = menus["presets"]["trend"]
    assert set(trend["grid"]) == {"stop_atr", "take_profit_atr", "interval_s"} and trend["defaults"]["stop_atr"] in trend["options"]["stop_atr"]
    assert menus["submit"] is False and menus["first_day_ms"] < menus["last_hour_ms"] <= NOW
    assert menus["symbols"] == ["BTC", "ETH"] and menus["rules"]["breakout"]["defaults"]["entry_days"] == 20
    firsts = menus["first_days_ms"]
    assert firsts["BTC"]["preset"] == menus["first_day_ms"] < firsts["ETH"]["preset"] < firsts["ETH"]["breakout"]


def test_a_submit_url_counts_only_with_a_password():
    def settings(url: str) -> Settings:
        return Settings(network="testnet", marketdb_lab_submit_url=url)

    assert not web.submit_configured(settings(""))
    assert not web.submit_configured(settings("postgresql://halo_lab_submit:@db:5432/halo_market"))
    assert web.submit_configured(settings("postgresql://halo_lab_submit:pw@db:5432/halo_market"))
    assert web.submit_configured(settings("host=db user=halo_lab_submit password=pw dbname=halo_market"))


def test_the_estimate_grows_with_the_period_and_the_runs():
    spec = labdb.study_spec()
    runs = {"candidate": 3, "base": 1, "offset": 14, "costs": 2, "random": 2}
    short = web.estimate_seconds(spec, runs)
    assert web.estimate_seconds(spec, {**runs, "candidate": 40}) > short
    assert web.estimate_seconds(labdb.study_spec(kind="replay", grid=None), {"replay": 1}) < short


# ---------------------------------------------------------------------- against the database
db = labdb.db  # the fixture: a fresh database, migrated, with the lab's roles
PASSWORDS = {**labdb.PASSWORDS, "HALO_MARKETDB_LAB_SUBMIT_PASSWORD": "submitpw"}


@pytest.fixture
def stocked(db):
    """The fresh database with history, and a replay and a robustness study already run by the worker."""
    from halo_trade.lab.store import Store
    from halo_trade.marketdb import migrate

    name, conn = db
    migrate.grant(conn, PASSWORDS)
    labdb.fill(conn)
    store = Store(labdb.lab_url(name))
    replay = store.submit(labdb.study_spec(kind="replay", grid=None))
    robust = store.submit(labdb.study_spec())
    labdb.serve_once(name)
    labdb.serve_once(name)
    bench = Bench(read_url=url_for(name, "halo_reader", "readerpw"), submit_url=url_for(name, "halo_lab_submit", "submitpw"))
    return bench, conn, replay, robust


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
async def test_the_page_reads_studies_runs_trades_decisions_and_bars(stocked):
    bench, conn, replay, robust = stocked
    headers = await bench.session()
    listed = (await bench.client.get("/lab/api/studies", headers=headers)).json()
    assert [s["id"] for s in listed["studies"]] == [robust, replay] and all(s["status"] == "done" for s in listed["studies"])
    assert listed["studies"][0]["verdict"]["passed"] + listed["studies"][0]["verdict"]["failed"] + listed["studies"][0]["verdict"]["not_judged"] == 9
    assert listed["workers"][0]["name"] == "test-worker"

    study = (await bench.client.get(f"/lab/api/studies/{replay}", headers=headers)).json()["study"]
    (run,) = study["runs"]
    assert run["role"] == "replay" and run["logged"] and run["trades_kept"] == study["result"]["summary"]["trades"]
    detail = (await bench.client.get(f"/lab/api/runs/{run['id']}", headers=headers)).json()["run"]
    assert detail["from_ms"] == labdb.START and detail["curve"] and detail["first_decision_ms"] >= labdb.START
    trades = (await bench.client.get(f"/lab/api/runs/{run['id']}/trades", headers=headers)).json()["trades"]
    assert len(trades) == run["trades_kept"] and all(t["stop_price"] for t in trades)
    week = {"from_ms": labdb.START, "to_ms": labdb.START + 7 * labdb.DAY}
    decisions = (await bench.client.get(f"/lab/api/runs/{run['id']}/decisions", params=week, headers=headers)).json()["decisions"]
    assert decisions and all(week["from_ms"] <= d["t"] < week["to_ms"] for d in decisions)
    bars = (await bench.client.get("/lab/api/bars", params={**week, "length": "15m"}, headers=headers)).json()["bars"]
    assert len(bars) == 7 * 96 and bars[0][0] == labdb.START and bars[1][0] - bars[0][0] == 15 * labdb.MIN
    days = (await bench.client.get("/lab/api/bars", params={"from_ms": labdb.START, "to_ms": labdb.END, "length": "1d"}, headers=headers)).json()["bars"]
    assert len(days) == 40
    ether = (await bench.client.get("/lab/api/bars", params={**week, "length": "15m", "symbol": "ETH"}, headers=headers)).json()
    assert ether["ok"] and ether["bars"] == []  # Ether's bars are read from its own symbol: none stored here
    refused = await bench.client.get("/lab/api/bars", params={**week, "length": "15m", "symbol": "DOGE"}, headers=headers)
    assert refused.status_code == 400 and refused.json()["code"] == "BAD_QUERY"
    events = (await bench.client.get("/lab/api/events", params={"from_ms": labdb.START, "to_ms": labdb.END}, headers=headers)).json()
    assert events["fomc"] == [labdb.START + 20 * labdb.DAY]

    too_long = await bench.client.get(f"/lab/api/runs/{run['id']}/decisions", params={"from_ms": labdb.START, "to_ms": labdb.END}, headers=headers)
    assert too_long.status_code == 400 and too_long.json()["code"] == "BAD_WINDOW"
    assert (await bench.client.get("/lab/api/runs/999999", headers=headers)).status_code == 404
    assert (await bench.client.get("/lab/api/studies")).status_code == 401  # nothing without a session


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
async def test_planning_queuing_and_cancelling_a_study(stocked):
    bench, conn, _, _ = stocked
    headers = await bench.session()
    raw = {"kind": "robustness", "preset": "trend", "start_ms": labdb.START, "end_ms": labdb.END, "grid": labdb.GRID, "seeds": 2, "train_months": 1}
    plan = (await bench.client.post("/lab/api/plan", json={"spec": raw}, headers=headers)).json()
    assert plan["runs"] == {"candidate": 3, "base": 1, "offset": 14, "costs": 2, "random": 2} and plan["total_runs"] == 22
    assert plan["estimate_s"] > 0 and plan["ahead"] == 0
    bad = await bench.client.post("/lab/api/plan", json={"spec": {**raw, "grid": {"stop_atr": [2.5]}}}, headers=headers)
    assert bad.status_code == 400 and bad.json()["code"] == "BAD_SPEC" and "grid point" in bad.json()["limit"]

    queued = (await bench.client.post("/lab/api/studies", json={"spec": raw}, headers=headers)).json()
    row = conn.execute("SELECT status, kind, spec->>'preset' FROM lab.studies WHERE id = %s", (queued["id"],)).fetchone()
    assert row == ("queued", "robustness", "trend")
    cancelled = (await bench.client.post(f"/lab/api/studies/{queued['id']}/cancel", headers=headers)).json()
    assert cancelled["status"] == "cancelled"
    again = (await bench.client.post(f"/lab/api/studies/{queued['id']}/cancel", headers=headers)).json()
    assert again["status"] == "not running"

    bench.set(marketdb_lab_submit_url="")
    off = await bench.client.post("/lab/api/studies", json={"spec": raw}, headers=headers)
    assert off.status_code == 503 and off.json()["code"] == "LAB_SUBMIT_OFF"


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
async def test_the_queue_has_a_limit(stocked, monkeypatch):
    bench, conn, _, _ = stocked
    headers = await bench.session()
    monkeypatch.setattr(web, "MAX_LIVE_STUDIES", 2)
    raw = {"kind": "replay", "preset": "steady", "start_ms": labdb.START, "end_ms": labdb.END}
    codes = [(await bench.client.post("/lab/api/studies", json={"spec": raw}, headers=headers)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
def test_the_submit_role_queues_and_cancels_and_touches_nothing_else(stocked):
    import psycopg

    bench, conn, replay, _ = stocked
    name = conn.info.dbname
    with psycopg.connect(url_for(name, "halo_lab_submit", "submitpw"), autocommit=True) as submit:
        submit.execute("INSERT INTO lab.studies (kind, name, spec) VALUES ('sweep', 'x', '{}')")
        for statement in (
            "INSERT INTO lab.studies (kind, spec, status) VALUES ('sweep', '{}', 'done')",
            f"UPDATE lab.studies SET result = '{{}}' WHERE id = {replay}",
            f"DELETE FROM lab.studies WHERE id = {replay}",
            "SELECT count(*) FROM lab.runs",
            "SELECT count(*) FROM market.candles_1m",
            "INSERT INTO lab.runs (study_id, run_key, role, preset, tuning, options, from_time, to_time, summary, seconds) "
            f"VALUES ({replay}, 'k', 'x', 'trend', '{{}}', '{{}}', now(), now(), '{{}}', 0)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                submit.execute(statement)


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
async def test_the_shadow_book_reads_back_through_the_lab(stocked):
    import asyncio as _asyncio

    from halo_trade.lab import shadow
    from tests import test_lab_shadow as ts

    bench, conn, _, _ = stocked
    headers = await bench.session()
    empty = (await bench.client.get("/lab/api/shadow", headers=headers)).json()
    assert empty["book"] is None and empty["name"] == shadow.BOOK_NAME and [b["rule"] for b in empty["books"]] == ["breakout", "momentum"]
    assert (await bench.client.get("/lab/api/shadow", params={"book": "nope"}, headers=headers)).status_code == 400
    book = ts.started(conn.info.dbname)
    await _asyncio.to_thread(lambda: _asyncio.run(shadow.decide(book, ts.FakeFeed(), ts.START + 3 * ts.DAY, ("ETH", "BCH"))))
    await _asyncio.to_thread(lambda: _asyncio.run(shadow.read_costs(book, ts.FakeFeed(), ts.START, ("ETH",))))
    book.close()
    body = (await bench.client.get("/lab/api/shadow", headers=headers)).json()
    assert body["book"]["name"] == shadow.BOOK_NAME and body["book"]["config"]["coins"] == list(shadow.COINS)
    assert {c["coin"] for c in body["coins"]} == {"ETH", "BCH"} and all(c["position"]["side"] == "long" for c in body["coins"])
    assert body["curve"] == [[ts.START + 3 * ts.DAY, pytest.approx(sum(c["open_usd"] for c in body["coins"])), 2]]
    assert body["costs"] == [] or body["costs"][0]["coin"] == "ETH"  # the book reads of the last seven days
    other = (await bench.client.get("/lab/api/shadow", params={"book": shadow.MOMENTUM.name}, headers=headers)).json()
    assert other["name"] == shadow.MOMENTUM.name and other["book"] is None  # its own record, not started here
