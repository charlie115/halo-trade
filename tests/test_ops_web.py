"""The operations screen (ops_web.py): who may read it, what each panel says, and that nothing secret
leaves the server. Against a real database file, read the way the server reads it (a read-only
connection in a worker thread), and once against one in memory."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from halo_trade import ops_web
from halo_trade.api import create_app
from halo_trade.chain.base import Side
from halo_trade.chain.mock import MockChain, MockClock, _Position
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from halo_trade.onboarding import eth_to_inj
from halo_trade.service import Service, User

DAY = 86_400_000
HOUR = 3_600_000
NOW = 20_790 * DAY + 14 * HOUR + 25 * 60_000  # 14:25 UTC
OPERATOR = Account.create()
OTHER_OPERATOR = Account.create()
STRANGER = Account.create()
INVITED_AWAY = "0x" + "ab" * 20  # invited, never joined: its address must not leave the server
TEAM_VOICE = "0x" + "cd" * 20

# Every setting that is a secret or names one, each a value that cannot turn up by chance.
SECRETS = {
    "llm_api_key": "sk-or-v1-SECRET-LLM-0001",
    "elevenlabs_api_key": "SECRET-ELEVEN-0002",
    "telegram_bot_token": "123456:SECRET-TG-TOKEN-0003",
    "telegram_webhook_secret": "SECRET-TG-WEBHOOK-0004-abcdefghijklmnop",
    "alert_webhook": "https://hooks.example/SECRET-HOOK-0005",
    "alert_telegram_chat": "-1009990000005",
    "marketdb_read_url": "postgresql://halo_reader:SECRET-READER-0006@127.0.0.1:1/none",
    "marketdb_lab_submit_url": "postgresql://halo_lab_submit:SECRET-SUBMIT-0007@127.0.0.1:1/none",
    "bridge_skip_key": "SECRET-SKIP-0008",
    "bridge_lifi_key": "SECRET-LIFI-0009",
    "grantee_key_path": "/run/secrets/SECRET-GRANTEE-KEY-0010",
}


def wallet(i: int) -> str:
    return "0x" + f"{i:040x}"


class Bench:
    """The real app over the mock chain, signed in as an operator; `memory` keeps the database in memory."""

    def __init__(self, tmp: Path, memory: bool = False, **changes: Any) -> None:
        self.clock = MockClock(NOW)
        self.tmp = tmp
        db_path = ":memory:" if memory else str(tmp / "halo.sqlite")
        settings = Settings(
            db_path=db_path, network="testnet", lab_operators=f"{OPERATOR.address},{OTHER_OPERATOR.address}",
            allowed_wallets=f"{wallet(1)},{wallet(2)},{INVITED_AWAY}", voice_wallets=TEAM_VOICE, max_users=4, app_backup_dir=str(tmp / "backups"),
            pay_user_gas=True, pay_user_gas_daily=12, pay_user_gas_global_daily=14, llm_model="test-model", voice_on=True, rounds_on=True,
            rounds_seats=4, rounds_max_members=10, **{**SECRETS, "marketdb_read_url": ""},  # this screen needs no market database
        )
        settings = dataclasses.replace(settings, **changes)
        self.chain = MockChain(clock=self.clock, auto_mine=True)
        self.ctx = AppContext(settings=settings, db=connect(db_path), chain=self.chain, clock=self.clock)
        self.app = create_app(self.ctx)
        self.service: Service = self.app.state.service
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False), base_url="http://test")
        self.users: dict[int, User] = {}

    def set(self, **changes: Any) -> None:
        self.ctx.settings = dataclasses.replace(self.ctx.settings, **changes)
        self.app.state.ops_cache = {}

    async def sign_in(self, wallet_=OPERATOR, prefix: str = "/ops/api") -> httpx.Response:
        start = await self.client.post(f"{prefix}/start", json={"eth_address": wallet_.address})
        assert start.status_code == 200, start.text
        signature = "0x" + wallet_.sign_message(encode_defunct(text=start.json()["message"])).signature.hex().removeprefix("0x")
        return await self.client.post(f"{prefix}/login", json={"eth_address": wallet_.address, "signature": signature})

    async def session(self) -> dict[str, str]:
        login = await self.sign_in()
        assert login.status_code == 200, login.text
        return {"Authorization": f"Bearer {login.json()['session']}"}

    def add_user(self, i: int, status: str = "active", deposits: str = "100", preset: str | None = "trend", created_ms: int = NOW - DAY) -> User:
        eth = wallet(i)
        inj, sub = eth_to_inj(eth), f"0x{i:064x}"
        self.chain.register_account(inj, sub, Decimal(deposits))
        cur = self.ctx.db.execute(
            "INSERT INTO users (inj_address, eth_address, subaccount_id, status, token_hash, created_ms) VALUES (?,?,?,?,?,?)",
            (inj, eth, sub, status, hashlib.sha256(f"user-token-{i}".encode()).hexdigest(), created_ms),
        )
        user = User(int(cur.lastrowid), inj, sub, status)
        if preset:
            self.ctx.db.execute("INSERT INTO strategies (user_id, preset, next_run_ms, updated_ms) VALUES (?,?,?,?)", (user.id, preset, NOW + 60_000, NOW))
        self.users[user.id] = user
        return user

    def sql(self, query: str, *params: Any) -> None:
        self.ctx.db.execute(query, params)


def stock(bench: Bench) -> dict[str, User]:
    """A small day of the service: three wallets, decisions, orders, fees, model and voice use, a round, alerts, a backup."""
    a = bench.add_user(1)
    b = bench.add_user(2, status="paused", created_ms=NOW - 3 * HOUR)
    c = bench.add_user(3, status="revoked", preset=None, created_ms=NOW - 3 * DAY)
    sql = bench.sql
    sql("INSERT INTO wallet_apps (inj_address, app, first_ms, last_ms, sign_ins) VALUES (?,?,?,?,?)", a.inj_address, "Bitget Wallet", NOW - DAY, NOW - HOUR, 3)
    sql("INSERT INTO wallet_apps (inj_address, app, first_ms, last_ms, sign_ins) VALUES (?,?,?,?,?)", b.inj_address, "Bitget Wallet", NOW - HOUR, NOW - HOUR, 1)
    sql("INSERT INTO telegram_links (user_id, chat_id, linked_ms, display) VALUES (?,?,?,?)", a.id, "SECRET-CHAT-ID-77", NOW - DAY, "@a")
    # Money: a deposit of 50 three days ago and a withdrawal of 30 an hour ago, flat throughout.
    for ts, equity in ((NOW - 8 * DAY, "100"), (NOW - 3 * DAY, "150"), (NOW - 2 * HOUR, "150"), (NOW - HOUR, "120")):
        sql("INSERT INTO equity_snapshots (user_id, ts_ms, equity, flat, balance) VALUES (?,?,?,1,?)", a.id, ts, equity, equity)
    sql("INSERT INTO equity_snapshots (user_id, ts_ms, equity, flat, balance) VALUES (?,?,?,0,?)", b.id, NOW - 600_000, "390", "385")
    sql("INSERT INTO trades (user_id, side, quantity, entry_price, opened_ms) VALUES (?,?,?,?,?)", b.id, "short", "0.004", "60000", NOW - HOUR)
    sql(
        "INSERT INTO inflows (id, eth_address, provider, source_chain, source_token, amount_in, expected_out, min_out, send_to, send_data_hash, send_value, "
        "state, detail, quote_expires_ms, created_ms, sent_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        "inflow-1", wallet(1), "lifi", 42161, "0xusdc", "25000000", "24900000", "24000000", "0xto", "0x" + "00" * 32, "0", "check", "SHORT_ARRIVAL",
        NOW, NOW - 2 * HOUR, NOW - 2 * HOUR, NOW - HOUR,
    )
    sql(
        "INSERT INTO inflows (id, eth_address, provider, source_chain, source_token, amount_in, expected_out, min_out, send_to, send_data_hash, send_value, "
        "state, amount_out, quote_expires_ms, created_ms, sent_ms, arrived_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        "inflow-2", wallet(1), "circle", 1, "0xusdc", "50000000", "50000000", "49000000", "0xto", "0x" + "11" * 32, "0", "arrived", "49950000",
        NOW, NOW - 3 * DAY, NOW - 3 * DAY, NOW - 3 * DAY + 900_000, NOW - 3 * DAY,
    )
    # Decisions over the last hours, with a few that went wrong.
    rows = [
        (a.id, NOW - 20 * HOUR, "hold", None), (a.id, NOW - 5 * HOUR, "skipped", "NO_CHANGE"), (a.id, NOW - 4 * HOUR, "skipped", "NO_CHANGE"),
        (a.id, NOW - 3 * HOUR, "no_decision", "CYCLE_TIMEOUT"), (a.id, NOW - 30 * 60_000, "hold", None),
        (b.id, NOW - 2 * HOUR, "skipped", "GRANT_MISSING"), (b.id, NOW - HOUR, "entered", None),
        (a.id, NOW - 30 * HOUR, "rejected", "OLD"),  # outside the day: not in its counts
    ]
    for uid, ts, outcome, code in sorted(rows, key=lambda r: r[1]):
        sql(
            "INSERT INTO agent_decisions (user_id, window_id, preset, outcome, code, reason, latency_ms, created_ms) VALUES (?,?,?,?,?,?,?,?)",
            uid, ts // 900_000, "trend", outcome, code, "SECRET-MODEL-REASON", 1800 if outcome in ("hold", "entered") else None, ts,
        )
    # Orders: one landed entry with its stop, one refused for the busy signer, one tx still open.
    for n, (uid, code, ts) in enumerate(((a.id, "SIGNER_BUSY", NOW - 5 * HOUR), (b.id, None, NOW - HOUR), (a.id, "SIGNER_BUSY", NOW - 20 * 60_000))):
        sql(
            "INSERT INTO intents (user_id, window_id, ticket_id, side, quantity, stop_price, stage, error_code, created_ms, updated_ms) VALUES (?,?,?,?,?,?,?,?,?,?)",
            uid, ts // 900_000 + n, f"t{n}", "short", "0.004", "61000", "failed" if code else "protected", code, ts, ts + 1000,
        )
    for n, (purpose, status, ts, took) in enumerate((("entry", "ok", NOW - HOUR, 1700), ("stop", "ok", NOW - HOUR + 2000, 2300), ("close", "sent", NOW - 30_000, 0))):
        sql(
            "INSERT INTO txs (user_id, intent_id, purpose, signer, sequence, timeout_height, tx_hash, tx_bytes, status, raw_log, created_ms, updated_ms) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            b.id, 1, purpose, "inj1grantee", n, 100, f"0xHASH{n}", b"SECRET-TX-BYTES", status, "SECRET-RAW-LOG", ts, ts + took,
        )
    # Fees paid for owners today: 11 for one wallet (near its 12), 3 for another, past the day's 14 together.
    day_start = NOW - NOW % DAY
    for n in range(11):
        sql("INSERT INTO gas_paid (digest, inj_address, kind, created_ms) VALUES (?,?,?,?)", f"0xd{n}", a.inj_address, "deposit" if n < 6 else "grant", day_start + n)
    for n in range(3):
        sql("INSERT INTO gas_paid (digest, inj_address, kind, created_ms) VALUES (?,?,?,?)", f"0xe{n}", b.inj_address, "withdraw", day_start + 100 + n)
    sql("INSERT INTO gas_paid (digest, inj_address, kind, created_ms) VALUES (?,?,?,?)", "0xold", a.inj_address, "revoke", day_start - DAY)
    # The model: decisions near the day's cap, chat, and the service's own lanes.
    today = NOW // DAY
    sql("INSERT INTO llm_usage (day_id, user_id, lane, calls, input_tokens, output_tokens) VALUES (?,?,?,?,?,?)", today, a.id, "decision", 200, 400_000, 20_000)
    sql("INSERT INTO llm_usage (day_id, user_id, lane, calls, input_tokens, output_tokens) VALUES (?,?,?,?,?,?)", today, b.id, "decision", 2300, 4_600_000, 90_000)
    sql("INSERT INTO llm_usage (day_id, user_id, lane, calls, input_tokens, output_tokens) VALUES (?,?,?,?,?,?)", today, a.id, "chat", 12, 30_000, 3_000)
    sql("INSERT INTO llm_usage (day_id, user_id, lane, calls, input_tokens, output_tokens) VALUES (?,?,?,?,?,?)", today, 0, "rounds", 60, 50_000, 40_000)
    sql("INSERT INTO llm_usage (day_id, user_id, lane, calls, input_tokens, output_tokens) VALUES (?,?,?,?,?,?)", today - 1, a.id, "decision", 90, 180_000, 9_000)
    # Speech: the day's total near its cap, one wallet at its own.
    day_text = "2026-12-03"
    assert ops_web._day_text(NOW) == day_text
    for key, chars in (("", 16_500), ("hear:", 12), ("rounds:", 3_000), ("demo:", 50), (f"user:{a.id}:", 2_000), (f"user-hear:{a.id}:", 4),
                       (f"user:{b.id}:", 300)):
        sql("INSERT INTO voice_usage (day, chars) VALUES (?, ?)", key + day_text, chars)
    # The rounds: two members, the hour before with all four seats taken.
    for uid in (a.id, b.id):
        sql("INSERT INTO round_members (user_id, joined_ms, token_hash, token_expires_ms) VALUES (?,?,?,?)", uid, NOW - DAY, "SECRET-ROUND-TOKEN-HASH", NOW + HOUR)
    last_round = NOW // HOUR - 1
    sql("INSERT INTO rounds (id, opened_ms, mio_side, basis_pct, open_mark, pick_mark, close_mark, winner, call_source) VALUES (?,?,?,?,?,?,?,?,?)",
        last_round, last_round * HOUR, "long", "0.42", "60000", "60010", "60200", "mio", "ai")
    sql("INSERT INTO rounds (id, opened_ms, mio_side, basis_pct) VALUES (?,?,?,?)", last_round + 1, (last_round + 1) * HOUR, "short", "-0.10")
    for uid, side, status, code in ((a.id, "long", "closed", None), (b.id, "short", "missed", None)):
        sql("INSERT INTO round_picks (round_id, user_id, side, picked_ms, status, code) VALUES (?,?,?,?,?,?)", last_round, uid, side, last_round * HOUR + 60_000, status, code)
    extra = [bench.add_user(10 + n, preset=None) for n in range(2)]
    for uid, status, code in ((extra[0].id, "refused", "SIGNER_BUSY"), (extra[1].id, "not_filled", "MARKET_UNAVAILABLE")):
        sql("INSERT INTO round_picks (round_id, user_id, side, picked_ms, status, code) VALUES (?,?,?,?,?,?)", last_round, uid, "long", last_round * HOUR + 90_000, status, code)
    # Alerts, a watcher heartbeat, and a backup three and a half hours old.
    sql("INSERT INTO alerts (level, kind, detail, dedupe_key, created_ms, sent_ms) VALUES (?,?,?,?,?,?)", "warning", "chain_throttled", "total=3", "c1", NOW - 3 * DAY, NOW - 3 * DAY)
    sql("INSERT INTO alerts (level, kind, detail, dedupe_key, created_ms) VALUES (?,?,?,?,?)", "critical", "grantee_low_gas", "inj=0.01", "g1", NOW - 2 * HOUR)
    sql("INSERT INTO system_state (key, value) VALUES ('watcher_heartbeat_ms', ?)", str(NOW - 4000))
    folder = bench.tmp / "backups"
    folder.mkdir(exist_ok=True)
    (folder / "last.json").write_text(json.dumps({"file": "halo-20261204T1017Z.sqlite.gz", "bytes": 1234, "raw_bytes": 5678, "finished_ms": NOW - 3 * HOUR - 30 * 60_000,
                                                  "rows": {"users": 3, "intents": 3, "trades": 1, "decision_receipts": 0}}))
    bench.chain.set_grantee_balance(Decimal("0.07"))  # under twice the 0.05 floor: amber
    return {"a": a, "b": b, "c": c}


async def everything(bench: Bench, headers: dict[str, str]) -> dict[str, httpx.Response]:
    out = {"me": await bench.client.get("/ops/api/me", headers=headers)}
    for panel in ops_web.PANELS:
        out[panel] = await bench.client.get(f"/ops/api/{panel}", headers=headers)
    return out


# ---------------------------------------------------------------------- who may read it
async def test_without_a_session_every_panel_is_refused(tmp_path):
    bench = Bench(tmp_path)
    stock(bench)
    for headers in ({}, {"Authorization": "Bearer short"}, {"Authorization": "Bearer " + "x" * 40}, {"Authorization": "Basic " + "x" * 40}):
        for name, response in (await everything(bench, headers)).items():
            assert response.status_code == 401 and response.json() == {"ok": False, "code": "LAB_SIGN_IN", "limit": None}, name


async def test_a_wallet_not_on_the_list_gets_nothing(tmp_path):
    bench = Bench(tmp_path)
    refused = await bench.client.post("/ops/api/start", json={"eth_address": STRANGER.address})
    assert refused.status_code == 403 and refused.json()["code"] == "NOT_OPERATOR"
    assert bench.ctx.db.execute("SELECT count(*) FROM onboard_challenges").fetchone()[0] == 0
    # Even with a signature of the operator's message, a stranger's login is refused before it is checked.
    start = await bench.client.post("/ops/api/start", json={"eth_address": OPERATOR.address})
    signature = "0x" + STRANGER.sign_message(encode_defunct(text=start.json()["message"])).signature.hex().removeprefix("0x")
    login = await bench.client.post("/ops/api/login", json={"eth_address": STRANGER.address, "signature": signature})
    assert login.status_code == 403 and login.json()["code"] == "NOT_OPERATOR"
    assert bench.ctx.db.execute("SELECT count(*) FROM lab_sessions").fetchone()[0] == 0


async def test_an_operator_signs_in_without_a_market_database_and_the_lab_shares_the_session(tmp_path):
    bench = Bench(tmp_path)
    assert bench.ctx.settings.marketdb_read_url == ""
    start = await bench.client.post("/ops/api/start", json={"eth_address": OPERATOR.address})
    message = start.json()["message"]
    assert "operations screens" in message and "cannot trade or move funds" in message and message.endswith("Request ID: lab")
    headers = await bench.session()
    me = await bench.client.get("/ops/api/me", headers=headers)
    assert me.status_code == 200 and me.json()["eth_address"] == OPERATOR.address.lower()
    assert set(me.json()) == {"ok", "eth_address", "network", "as_of_ms"}
    # One sign-in, one kind of session: the lab's (with its market database) opens this screen too.
    bench.set(marketdb_read_url="postgresql://halo_reader:x@127.0.0.1:1/none")
    lab = await bench.sign_in(prefix="/lab/api")
    lab_headers = {"Authorization": f"Bearer {lab.json()['session']}"}
    assert (await bench.client.get("/ops/api/users", headers=lab_headers)).status_code == 200
    assert (await bench.client.get("/lab/api/me", headers=headers)).status_code == 200


async def test_a_session_ends_with_the_list_its_time_or_its_logout(tmp_path):
    bench = Bench(tmp_path)
    headers = await bench.session()
    assert (await bench.client.get("/ops/api/alerts", headers=headers)).status_code == 200
    bench.set(lab_operators=OTHER_OPERATOR.address)
    assert (await bench.client.get("/ops/api/alerts", headers=headers)).status_code == 401  # off the list: out at once
    bench.set(lab_operators=OPERATOR.address)
    assert (await bench.client.post("/ops/api/logout", headers=headers)).status_code == 200
    assert (await bench.client.get("/ops/api/alerts", headers=headers)).status_code == 401
    headers = await bench.session()
    bench.clock.advance(12 * HOUR)
    assert (await bench.client.get("/ops/api/alerts", headers=headers)).status_code == 401


async def test_a_dashboard_session_does_not_open_it_and_no_operators_turns_it_off(tmp_path):
    bench = Bench(tmp_path)
    user = bench.add_user(1)
    bench.sql("INSERT INTO onboard_sessions (inj_address, session_hash, expires_ms) VALUES (?,?,?)",
              user.inj_address, hashlib.sha256(b"dashboard-session-0123456789").hexdigest(), NOW + HOUR)
    owner = {"Authorization": "Bearer dashboard-session-0123456789"}
    assert (await bench.client.get("/ops/api/money", headers=owner)).status_code == 401
    headers = await bench.session()
    bench.set(lab_operators="")
    for path in ("/ops/api/users", "/ops/api/me"):
        response = await bench.client.get(path, headers=headers)
        assert response.status_code == 503 and response.json()["code"] == "OPS_OFF"
    off = await bench.client.post("/ops/api/start", json={"eth_address": OPERATOR.address})
    assert off.status_code == 503 and off.json()["code"] == "OPS_OFF"


async def test_the_page_is_served_under_the_site_security_policy(tmp_path):
    bench = Bench(tmp_path)
    page = await bench.client.get("/ops")
    assert page.status_code in (200, 503)  # 503 PAGE_NOT_BUILT where the bundle is not in the image
    if page.status_code == 200:
        csp = page.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
        assert "noindex" in page.text and "<script>" not in page.text


# ---------------------------------------------------------------------- what each panel says
@pytest.fixture
async def stocked(tmp_path):
    bench = Bench(tmp_path)
    users = stock(bench)
    await bench.service.read_account(users["a"])  # the watcher's read of one wallet
    return bench, users, await bench.session()


async def test_users_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/users", headers=headers)).json()
    assert body["ok"] and body["total"] == 5
    assert body["by_status"] == {"active": 3, "paused": 1, "revoked": 1} and body["running"] == 1
    assert body["slots"]["cap"] == 4 and body["slots"]["level"] in ("ok", "amber", "red")
    assert body["invite_only"] and body["invited"] == 3 and body["invited_joined"] == 2 and body["telegram_linked"] == 1
    assert len(body["signups_by_day"]) == 14 and sum(d["count"] for d in body["signups_by_day"]) == 5
    newest = body["newest"][-3:]
    assert [n["eth_address"] for n in newest] == [wallet(3), wallet(2), wallet(1)]
    first = body["newest"][-1]
    assert first["app"] == "Bitget Wallet" and first["preset"] == "trend" and first["in_rounds"] and first["telegram"]
    assert body["apps"] == [{"app": "Bitget Wallet", "wallets": 2, "sign_ins": 4, "last_ms": NOW - HOUR}]


async def test_money_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/money", headers=headers)).json()
    wallets = {w["id"]: w for w in body["wallets"]}
    a, b = wallets[users["a"].id], wallets[users["b"].id]
    assert users["c"].id not in wallets  # revoked and flat
    assert a["source"] == "watcher" and a["equity_usd"] == 100.0 and a["available_usd"] is not None and a["position"] is None
    assert a["deposits_7d_usd"] == 50.0 and a["withdrawals_7d_usd"] == -30.0
    assert b["source"] == "snapshot" and b["equity_usd"] == 390.0 and b["balance_usd"] == 385.0
    assert b["position"] == {"side": "short", "quantity": 0.004, "entry_price": 60000.0, "notional_usd": 240.0, "unrealized_usd": None}
    assert b["equity_cap"] == {"used": 390.0, "cap": 400.0, "level": "amber"}
    assert body["totals"]["positions"] == 1 and body["totals"]["short"] == 1 and body["totals"]["live"] == 1
    assert body["flows"]["deposits_7d_usd"] == 50.0 and body["flows"]["withdrawals_24h_usd"] == -30.0 and body["flows"]["deposits_24h_usd"] == 0
    assert [m["amount_usd"] for m in body["flows"]["recent"]] == [-30.0, 50.0]
    inflows = body["inflows"]
    assert inflows["arrived_7d"] == 1 and inflows["arrived_7d_usd"] == 49.95 and inflows["by_provider_7d"] == {"circle": 1}
    assert inflows["open"] == [{"provider": "lifi", "state": "check", "detail": "SHORT_ARRIVAL", "expected_usd": 24.9, "created_ms": NOW - 2 * HOUR,
                                "sent_ms": NOW - 2 * HOUR, "user_id": users["a"].id, "eth_address": wallet(1)}]


async def test_money_panel_shows_a_watched_position(stocked):
    bench, users, headers = stocked
    assert (await bench.service.read_account(users["a"])).position is None
    # A position on the mock, and the "watcher" reading it again.
    bench.chain.sub(users["a"].subaccount_id).position = _Position(Side.LONG, Decimal("0.002"), Decimal("60000"), Decimal("60"))
    bench.clock.advance(1000)
    assert (await bench.service.read_account(users["a"])).position is not None
    bench.app.state.ops_cache = {}
    body = (await bench.client.get("/ops/api/money", headers=headers)).json()
    a = next(w for w in body["wallets"] if w["id"] == users["a"].id)
    assert a["position"]["side"] == "long" and a["position"]["quantity"] == 0.002 and a["position"]["unrealized_usd"] is not None
    assert body["totals"]["long"] == 1 and body["totals"]["positions"] == 2


async def test_agents_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/agents", headers=headers)).json()
    assert body["engine"] is True and body["kill_switch"] is False and body["heartbeat_age_ms"] == 4000
    assert len(body["per_hour"]) == 24 and body["per_hour"][-1]["hour_ms"] == NOW - NOW % HOUR
    counted = sum(sum(v for k, v in h.items() if k != "hour_ms") for h in body["per_hour"])
    assert counted == 7  # the one from 30 hours ago is outside
    codes = {(c["outcome"], c["code"]): c["n"] for c in body["codes_24h"]}
    assert codes == {("skipped", "NO_CHANGE"): 2, ("no_decision", "CYCLE_TIMEOUT"): 1, ("skipped", "GRANT_MISSING"): 1}
    assert body["model_latency_ms"] == {"p50": 1800, "p90": 1800, "calls": 3}
    assert body["signer_busy"] == {"last_hour": 1, "last_24h": 2, "round_picks_24h": 1}
    assert body["signer"] == {"held": False, "waiting": 0, "entries_waiting": 0, "max_waiting_entries": 3}
    assert body["txs_24h"]["entry"]["ok"] == 1 and body["txs_24h"]["stop"]["p50_ms"] == 2300 and body["txs_24h"]["close"]["open"] == 1
    assert body["tx_latency_ms"] == {"p50": 2300, "p90": 2300, "max": 2300, "count": 2}
    assert body["open_txs"] == [{"id": 3, "user_id": users["b"].id, "purpose": "close", "status": "sent", "age_ms": 30_000}]
    rows = {w["id"]: w for w in body["wallets"]}
    assert users["c"].id not in rows
    assert rows[users["a"].id]["last"] == {"ms": NOW - 30 * 60_000, "outcome": "hold", "code": None, "trigger": None}
    assert rows[users["a"].id]["last_error"] == {"code": "SIGNER_BUSY", "outcome": "order", "ms": NOW - 20 * 60_000 + 1000, "where": "order"}
    assert rows[users["b"].id]["last_error"]["code"] == "GRANT_MISSING" and rows[users["b"].id]["status"] == "paused"


async def test_server_key_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/server-key", headers=headers)).json()
    grantee = body["grantee"]
    assert grantee["inj"] == 0.07 and grantee["min_inj"] == 0.05 and grantee["level"] == "amber" and grantee["address"]
    gas = body["gas"]
    assert body["pay_user_gas"] and gas["today"] == {"used": 14, "cap": 14, "level": "red"}
    assert gas["today_by_kind"] == {"deposit": 6, "grant": 5, "withdraw": 3} and gas["all_time_by_kind"]["revoke"] == 1
    top = gas["wallets_today"][0]
    assert top["eth_address"] == wallet(1) and top["used"] == 11 and top["cap"] == 12 and top["level"] == "amber"
    assert [d["count"] for d in gas["per_day"]][-2:] == [1, 14]
    # The balance is read at most once a minute; a failed read says so rather than showing zero.
    bench.chain.set_grantee_balance(Decimal("0.01"))
    bench.app.state.ops_cache = {}
    assert (await bench.client.get("/ops/api/server-key", headers=headers)).json()["grantee"]["inj"] == 0.07
    bench.clock.advance(61_000)
    bench.app.state.ops_cache = {}
    bench.chain.fail_calls("grantee_balance_inj")
    failed = (await bench.client.get("/ops/api/server-key", headers=headers)).json()["grantee"]
    assert failed["inj"] is None and failed["level"] == "unknown" and failed["error"] == "CHAIN_UNAVAILABLE"
    bench.clock.advance(61_000)
    bench.app.state.ops_cache = {}
    assert (await bench.client.get("/ops/api/server-key", headers=headers)).json()["grantee"]["level"] == "red"


async def test_spend_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/spend", headers=headers)).json()
    lanes = {lane["lane"]: lane for lane in body["lanes"]}
    assert list(lanes) == list(ops_web.LANES)
    decision = lanes["decision"]
    assert decision["used"] == 2500 and decision["cap"] == 3000 and decision["level"] == "amber"
    assert decision["top_wallet"] == {"used": 2300, "cap": 200, "level": "red"} and decision["wallets_at_cap"] == 2
    assert decision["input_tokens"] == 5_000_000 and decision["output_tokens"] == 110_000
    assert lanes["chat"]["used"] == 12 and lanes["chat"]["top_wallet"]["cap"] == 120 and lanes["rounds"]["used"] == 60 and lanes["rounds"]["top_wallet"] is None
    assert len(body["days"]) == 7 and body["days"][-2]["lanes"]["decision"] == {"calls": 90, "tokens": 189_000}
    v = body["voice"]
    assert v["chars"] == {"used": 16_500, "cap": 20_000, "level": "amber"} and v["hears"]["used"] == 12 and v["rounds"]["used"] == 3000 and v["demo"]["used"] == 50
    assert v["wallets"][0] == {"user_id": users["a"].id, "eth_address": wallet(1), "chars": {"used": 2000, "cap": 2000, "level": "red"},
                               "hears": {"used": 4, "cap": 20, "level": "ok"}}
    assert v["team_only"] and v["team_wallets"] == 1 and v["on"] and v["configured"] and v["days"][-1]["chars"] == 16_500


async def test_rounds_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/rounds", headers=headers)).json()
    assert body["on"] and body["seats"] == 4 and body["current_id"] == NOW // HOUR
    assert body["members"] == {"joined": 2, "ready": 2, "used": 2, "cap": 10, "level": "ok"}
    current, last = body["rounds"]
    assert current["id"] == NOW // HOUR and current["picks"]["used"] == 0 and current["winner"] is None
    assert last["picks"] == {"used": 4, "cap": 4, "level": "red"} and last["filled"] == 1 and last["missed"] == 1 and last["refused"] == 1 and last["not_filled"] == 1
    assert last["codes"] == {"SIGNER_BUSY": 1, "MARKET_UNAVAILABLE": 1} and last["winner"] == "mio" and last["call_source"] == "ai"
    assert body["totals_last_24"] == {"filled": 1, "missed": 1, "refused": 1, "not_filled": 1, "picks": 4} and body["wins_last_24"]["mio"] == 1


async def test_alerts_panel(stocked):
    bench, users, headers = stocked
    body = (await bench.client.get("/ops/api/alerts", headers=headers)).json()
    assert [a["kind"] for a in body["recent"]] == ["grantee_low_gas", "chain_throttled"]  # newest first
    low = body["recent"][0]
    assert low["level"] == "critical" and low["detail"] == "inj=0.01" and low["sent_ms"] is None and low["meaning"] and low["todo"]
    assert body["last_24h"] == [{"kind": "grantee_low_gas", "level": "critical", "n": 1, "last_ms": NOW - 2 * HOUR}]
    assert body["critical_24h"] == 1 and body["unsent"] == 1
    assert body["heartbeat"] == {"age_ms": 4000, "level": "ok"} and body["kill_switch"] is False
    assert body["receivers"] == {"webhook": True, "telegram": True}
    assert body["backup"]["configured"] and body["backup"]["last"]["level"] == "red" and body["backup"]["last"]["rows"]["users"] == 3
    assert body["db_bytes"] > 0 and body["chain"]["stream_on"] and body["chain"]["throttled_total"] == 0


async def test_panels_read_a_database_in_memory_too(tmp_path):
    bench = Bench(tmp_path, memory=True)
    stock(bench)
    headers = await bench.session()
    for name, response in (await everything(bench, headers)).items():
        assert response.status_code == 200 and response.json()["ok"], (name, response.text)
    assert (await bench.client.get("/ops/api/alerts", headers=headers)).json()["db_bytes"] is None


async def test_an_empty_service_answers_every_panel(tmp_path):
    bench = Bench(tmp_path, allowed_wallets="", voice_wallets="", app_backup_dir="", rounds_on=False)
    headers = await bench.session()
    for name, response in (await everything(bench, headers)).items():
        assert response.status_code == 200 and response.json()["ok"], (name, response.text)
    alerts = (await bench.client.get("/ops/api/alerts", headers=headers)).json()
    assert alerts["backup"] == {"configured": False, "last": None, "stale_ms": 3 * HOUR} and alerts["heartbeat"]["level"] == "unknown"


async def test_a_panel_is_computed_once_for_several_readers(stocked):
    bench, users, headers = stocked
    first = (await bench.client.get("/ops/api/users", headers=headers)).json()
    bench.add_user(40)
    assert (await bench.client.get("/ops/api/users", headers=headers)).json() == first
    bench.clock.advance(ops_web.CACHE_MS)
    assert (await bench.client.get("/ops/api/users", headers=headers)).json()["total"] == first["total"] + 1


# ---------------------------------------------------------------------- nothing secret leaves
FORBIDDEN_KEYS = {"token", "token_hash", "session", "session_hash", "api_key", "password", "secret", "subaccount_id", "chat_id", "tx_bytes", "raw_log",
                  "reason", "digest", "inj_address", "url", "path"}


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


async def test_no_secret_value_appears_in_any_response(stocked):
    bench, users, headers = stocked
    bench.set(marketdb_read_url=SECRETS["marketdb_read_url"])
    session = headers["Authorization"].split()[1]
    responses = await everything(bench, headers)
    responses["page"] = await bench.client.get("/ops")
    responses["logout"] = await bench.client.post("/ops/api/logout", headers={"Authorization": "Bearer " + "y" * 40})
    stored_hashes = [r[0] for r in bench.ctx.db.execute("SELECT session_hash FROM lab_sessions UNION ALL SELECT token_hash FROM users "
                                                         "UNION ALL SELECT token_hash FROM round_members")]
    secrets = [
        *SECRETS.values(), "SECRET", session, *stored_hashes, str(bench.tmp), "halo.sqlite", INVITED_AWAY, INVITED_AWAY.lower(), TEAM_VOICE,
        OTHER_OPERATOR.address, OTHER_OPERATOR.address.lower(), *(u.inj_address for u in bench.users.values()), *(u.subaccount_id for u in bench.users.values()),
        "SECRET-CHAT-ID-77", "SECRET-RAW-LOG", "SECRET-MODEL-REASON", "0xHASH0",
    ]
    assert len(responses) == len(ops_web.PANELS) + 3
    for name, response in responses.items():
        text = response.text
        for secret in secrets:
            assert secret not in text, (name, secret)
        if name not in ("page", "logout") and response.status_code == 200:
            assert not _keys(response.json()) & FORBIDDEN_KEYS, (name, _keys(response.json()) & FORBIDDEN_KEYS)
