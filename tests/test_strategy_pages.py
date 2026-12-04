"""Strategies anyone can read and apply: one page per set of rule settings, whoever sends them, put up
by a signed-in wallet, with who uses it and its rules replayed only on prices after it went up."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from eth_account import Account

from halo_trade import strategy_pages, tuning as tunings
from halo_trade.config import Settings
from tests.test_backtest import DAY, HOUR, path_history
from tests.test_onboarding_api import Bench

REPO = Path(__file__).resolve().parents[1]
SETTINGS = Settings(network="testnet")  # what the bench runs with


@pytest.fixture
def b() -> Bench:
    bench = Bench()

    async def history(ctx, days, start, end):
        return path_history(lambda t: 60_000 * (1 + (t - start) / DAY * 0.02), start, end)

    bench.app.state.backtest_history = history
    return bench


def tighter(preset: str = "trend", **changes) -> dict:
    """The preset as designed with one or more rows changed, as the editor sends it."""
    pairs = list(changes.items()) or [("stop_atr", 1.5)]
    return tunings.apply(preset, tunings.defaults(preset, SETTINGS), [(field.replace("__", "."), value) for field, value in pairs], SETTINGS)


async def signed_in(b: Bench):
    """A wallet that signed in and nothing more: no deposit, no agent."""
    wallet = Account.create()
    return wallet, await b.session(wallet)


async def publish(b: Bench, wallet, session: str, tuning: dict, *, preset: str = "trend", name: str = "Tight trend", **extra):
    b.clock.advance(7_000)  # under the per-session limit however many a test sends
    body = {"eth_address": wallet.address, "session": session, "preset": preset, "tuning": tuning, "name": name, **extra}
    return await b.client.post("/strategies/publish", json=body)


async def about(b: Bench, sid: str):
    return await b.client.get(f"/strategies/{sid}/about.json")


async def test_a_signed_in_wallet_publishes_without_a_deposit_and_anyone_reads_it(b):
    wallet, session = await signed_in(b)
    tuning = tighter(stop_atr=1.5, direction="short")
    done = await publish(b, wallet, session, tuning, description="Short only, with a closer stop.")
    assert done.status_code == 200, done.text
    sid = done.json()["id"]
    assert sid == strategy_pages.strategy_id("trend", tuning) and done.json()["path"] == f"/strategies/{sid}"

    page = (await about(b, sid)).json()
    assert page["name"] == "Tight trend" and page["description"] == "Short only, with a closer stop."
    assert page["author"] == wallet.address.lower() and page["preset"] == "trend" and page["preset_name"] == "Trend"
    assert page["rules"] == strategy_pages.rules_of(tuning) and "risk" not in page["rules"]
    # Replayed with this server's limits, which are not part of it.
    assert page["tuning"]["risk"] == tunings.defaults("trend", b.ctx.settings)["risk"]
    words = {row["field"]: row["value"] for row in page["words"]}
    assert words["direction"] == "Short only" and words["stop_atr"] == "1.5x hourly move" and not any(field.startswith("risk.") for field in words)
    assert {(row["field"], row["from"], row["to"], row["from_value"], row["to_value"]) for row in page["changes"]} == {
        ("direction", "Long and short", "Short only", "both", "short"), ("stop_atr", "2x hourly move", "1.5x hourly move", "2", "1.5")
    }
    assert (page["running"], page["wallets"], page["children"], page["parent"], page["retired_ms"]) == (0, 0, 0, None, None)
    assert page["author_record"] is None


async def test_the_same_rules_are_one_strategy_whoever_sends_them(b):
    wallet, session = await signed_in(b)
    tuning = tighter(stop_atr=1.5)
    sid = (await publish(b, wallet, session, tuning)).json()["id"]
    # Another wallet, another name, other limits: the same rules, so the same page, and it stays the first author's.
    other, other_session = await signed_in(b)
    own_limits = {**tuning, "risk": {**tuning["risk"], "per_trade": "0.005"}}
    again = await publish(b, other, other_session, own_limits, name="Mine now")
    assert again.status_code == 409 and again.json()["code"] == "ALREADY_PUBLISHED"
    assert again.json()["id"] == sid and again.json()["path"] == f"/strategies/{sid}"
    assert (await about(b, sid)).json()["author"] == wallet.address.lower()
    # One setting apart is another strategy.
    assert (await publish(b, other, other_session, tighter(stop_atr=1.5, take_profit_atr=4.0), name="Wider target")).status_code == 200


async def test_what_cannot_be_published(b):
    wallet, session = await signed_in(b)
    designed = tunings.defaults("trend", b.ctx.settings)
    assert (await publish(b, wallet, session, designed)).json()["code"] == "SAME_AS_PRESET"
    assert (await publish(b, wallet, session, {**designed, "stop_atr": 1.7})).json()["code"] == "BAD_TUNING"
    assert (await publish(b, wallet, session, tighter(), preset="momentum")).json()["code"] == "BAD_PRESET"
    assert (await publish(b, wallet, session, tighter(), parent="0123456789abcdef")).json()["code"] == "BAD_PARENT"
    for name in ("x", "a" * 41, "visit www.example", "go to example.com", "ask @someone", "0x1234567890abcdef", "inj1qqqqqqqqqq", "zero​width", "ｈｔｔｐｓ://x"):
        refused = await publish(b, wallet, session, tighter(), name=name)
        assert refused.status_code == 400 and refused.json()["code"] == "BAD_NAME", name
    assert (await publish(b, wallet, session, tighter(), description="d" * 141)).json()["code"] == "BAD_DESCRIPTION"
    assert (await publish(b, wallet, session, tighter(), description="see https://x.io")).json()["code"] == "BAD_DESCRIPTION"
    # Spacing is the author's to give, in one line: newlines and runs of spaces become one space.
    done = await publish(b, wallet, session, tighter(), name="  Calm \n trend  ", description="Waits.\n\nThen waits more.")
    page = (await about(b, done.json()["id"])).json()
    assert (page["name"], page["description"]) == ("Calm trend", "Waits. Then waits more.")


async def test_publishing_needs_the_wallets_own_session(b):
    wallet, session = await signed_in(b)
    assert (await publish(b, wallet, "x" * 40, tighter())).status_code == 401
    _, other_session = await signed_in(b)
    assert (await publish(b, wallet, other_session, tighter())).status_code == 401
    assert (await b.client.get("/strategies/list.json")).json()["strategies"] == []


async def test_a_wallet_keeps_three_up_and_retiring_one_keeps_its_page(b):
    wallet, session = await signed_in(b)
    ids = []
    for stop in (1.5, 3.0):
        ids.append((await publish(b, wallet, session, tighter(stop_atr=stop), name=f"Stop {stop}")).json()["id"])
    ids.append((await publish(b, wallet, session, tighter(direction="long"), name="Long only")).json()["id"])
    fourth = await publish(b, wallet, session, tighter(direction="short"), name="Short only")
    assert fourth.status_code == 409 and fourth.json()["code"] == "PUBLISH_LIMIT"

    # Only its author can retire it, and another wallet gets the same answer as for no strategy at all.
    other, other_session = await signed_in(b)
    refused = await b.client.post("/strategies/retire", json={"eth_address": other.address, "session": other_session, "id": ids[0]})
    assert refused.status_code == 404 and refused.json()["code"] == "NOT_FOUND"
    b.clock.advance(60_000)
    retired = await b.client.post("/strategies/retire", json={"eth_address": wallet.address, "session": session, "id": ids[0]})
    assert retired.status_code == 200 and retired.json()["retired_ms"] == b.clock()
    page = (await about(b, ids[0])).json()
    assert page["retired_ms"] == b.clock() and page["name"] == "Stop 1.5"
    # A retired one stays listed under its author and no longer counts toward the three.
    assert (await publish(b, wallet, session, tighter(direction="short"), name="Short only")).status_code == 200
    mine = (await b.client.get(f"/strategies/list.json?author={wallet.address}")).json()
    assert len(mine["strategies"]) == 4 and {card["id"] for card in mine["strategies"] if card["retired_ms"]} == {ids[0]}


async def test_wallets_running_its_rules_after_it_went_up_count_as_its_users(b):
    author, session = await signed_in(b)
    tuning = tighter(stop_atr=1.5)
    # A wallet already running these rules before it was published is not the author's to count.
    early, _ = await b.onboarded()
    early_proof = await b.proof(early, "resume", preset="trend", tuning=tuning)
    assert (await b.client.post("/onboard/resume", json={**early_proof, "preset": "trend", "tuning": tuning})).status_code == 200
    b.clock.advance(60_000)
    sid = (await publish(b, author, session, tuning)).json()["id"]
    b.clock.advance(60_000)

    user, user_session = await b.onboarded()
    own_limits = {**tuning, "risk": {**tuning["risk"], "per_trade": "0.005"}}  # the user's own limits: the same strategy
    proof = await b.proof(user, "resume", preset="trend", tuning=own_limits)
    assert (await b.client.post("/onboard/resume", json={**proof, "preset": "trend", "tuning": own_limits})).status_code == 200
    page = (await about(b, sid)).json()
    assert (page["running"], page["wallets"]) == (1, 1)

    assert (await b.client.post("/onboard/pause", json=await b.proof(user, "pause"))).status_code == 200
    page = (await about(b, sid)).json()
    assert (page["running"], page["wallets"]) == (0, 1)


async def test_the_result_card_replays_it_on_prices_after_it_went_up_against_its_preset_and_btc(b):
    wallet, session = await signed_in(b)
    sid = (await publish(b, wallet, session, tighter(stop_atr=1.5))).json()["id"]
    page = (await about(b, sid)).json()
    result = page["result"]
    end = b.clock() - b.clock() % HOUR
    # Newer than its first whole hour: the last 30 days, so a page just published already says something.
    assert (result["window"], result["from_ms"], result["to_ms"], result["recent_because"]) == ("recent", end - 30 * DAY, end, "new")
    assert (result["base_kind"], result["base_name"], result["base_path"]) == ("preset", "Trend as designed", None)
    assert set(result["this"]) == set(result["base"]) == {"net_pct", "hold_btc_pct", "trades", "wins", "max_drawdown_pct"}
    assert result["this"]["hold_btc_pct"] == result["base"]["hold_btc_pct"]  # the same prices
    lines = result["lines"]
    assert lines["hold"][0] == [result["from_ms"], 100.0] and lines["this"][0][1] == lines["base"][0][1] == 100.0
    assert all(len(line) <= strategy_pages.LINE_POINTS for line in lines.values())

    b.clock.advance(3 * DAY)
    result = (await about(b, sid)).json()["result"]
    first = -(-page["published_ms"] // 900_000) * 900_000
    assert (result["window"], result["from_ms"], result["to_ms"]) == ("since", first, b.clock() - b.clock() % HOUR)
    assert result["lines"]["this"][0][0] == first and result["lines"]["this"][-1][0] == result["to_ms"]

    # Retired, it stops at the hour it was taken down. (Three days on, the author signs in again.)
    session = await b.session(wallet)
    assert (await b.client.post("/strategies/retire", json={"eth_address": wallet.address, "session": session, "id": sid})).status_code == 200
    retired_at = b.clock()
    b.clock.advance(2 * DAY)
    assert (await about(b, sid)).json()["result"]["to_ms"] == retired_at - retired_at % HOUR

async def test_with_no_trade_on_either_side_since_it_was_published_the_card_shows_the_last_30_days(b, monkeypatch):
    wallet, session = await signed_in(b)
    sid = (await publish(b, wallet, session, tighter(stop_atr=1.5))).json()["id"]
    page = (await about(b, sid)).json()
    b.clock.advance(3 * DAY)
    end = b.clock() - b.clock() % HOUR
    first = -(-page["published_ms"] // 900_000) * 900_000
    real = strategy_pages.replay

    async def quiet_since(request, ctx, preset, tuning, **kwargs):
        answer = await real(request, ctx, preset, tuning, **kwargs)
        if kwargs["start"] == first:  # nothing traded since it was published, on either side
            answer = {**answer, "summary": {**answer["summary"], "trades": 0}}
        return answer

    monkeypatch.setattr(strategy_pages, "replay", quiet_since)
    result = (await about(b, sid)).json()["result"]
    # Two strategies that have not traded say nothing about the change: the last 30 days instead, and why.
    assert (result["window"], result["recent_because"], result["since_from_ms"]) == ("recent", "quiet", first)
    assert (result["from_ms"], result["to_ms"]) == (end - 30 * DAY, end)
    assert result["this"]["trades"] > 0 and result["lines"]["hold"][0] == [end - 30 * DAY, 100.0]


async def test_a_strategy_names_the_one_it_was_made_from(b):
    wallet, session = await signed_in(b)
    parent = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Parent")).json()["id"]
    other, other_session = await signed_in(b)
    child = (await publish(b, other, other_session, tighter(stop_atr=1.5, direction="short"), name="Child", parent=parent)).json()["id"]
    page = (await about(b, child)).json()
    assert page["parent"] == parent and page["parent_card"]["name"] == "Parent"
    above = (await about(b, parent)).json()
    assert above["children"] == 1 and [card["id"] for card in above["children_cards"]] == [child]


async def test_the_list_is_newest_first_or_most_used_and_never_by_result(b):
    wallet, session = await signed_in(b)
    old = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Old")).json()["id"]
    b.clock.advance(60_000)
    new = (await publish(b, wallet, session, tighter(stop_atr=3.0), name="New")).json()["id"]
    assert [card["id"] for card in (await b.client.get("/strategies/list.json")).json()["strategies"]] == [new, old]
    user, _ = await b.onboarded()
    tuning = tighter(stop_atr=1.5)
    proof = await b.proof(user, "resume", preset="trend", tuning=tuning)
    assert (await b.client.post("/onboard/resume", json={**proof, "preset": "trend", "tuning": tuning})).status_code == 200
    used = (await b.client.get("/strategies/list.json?sort=used")).json()["strategies"]
    assert [card["id"] for card in used] == [old, new] and used[0]["running"] == 1
    assert (await b.client.get("/strategies/list.json?sort=best")).json()["code"] == "BAD_SORT"


async def test_a_page_the_operator_took_down_is_gone_and_cannot_come_back_as_a_copy(b):
    wallet, session = await signed_in(b)
    sid = (await publish(b, wallet, session, tighter(stop_atr=1.5))).json()["id"]
    b.ctx.db.execute("UPDATE shared_strategies SET hidden_ms=1 WHERE id=?", (sid,))
    assert (await about(b, sid)).status_code == 404
    assert (await b.client.get("/strategies/list.json")).json()["strategies"] == []
    other, other_session = await signed_in(b)
    assert (await publish(b, other, other_session, tighter(stop_atr=1.5))).json()["code"] == "TAKEN_DOWN"
    for sid in ("0123456789abcdef", "ZZ", "0123456789ABCDEF"):
        assert (await about(b, sid)).json()["code"] == "NOT_FOUND"


async def test_reads_are_limited_for_each_client(b):
    for _ in range(strategy_pages.READS_PER_MIN):
        assert (await b.client.get("/strategies/list.json")).status_code == 200
    assert (await b.client.get("/strategies/list.json")).status_code == 429


async def test_the_pages_are_served_for_any_id(b):
    for path in ("/strategies", "/strategies/0123456789abcdef", "/strategies/anything"):
        response = await b.client.get(path)
        assert response.status_code in (200, 503)  # 503 PAGE_NOT_BUILT where the web build is absent
        if response.status_code == 200:
            assert "Content-Security-Policy" in response.headers


def test_the_operator_hides_and_shows_a_strategy(tmp_path):
    from halo_trade.db import connect

    db_path = str(tmp_path / "halo.sqlite")
    conn = connect(db_path)
    conn.execute("INSERT INTO shared_strategies(id, preset, rules, name, author_eth, published_ms) VALUES ('0123456789abcdef','trend','{}','x','0xab',1)")
    conn.close()
    env = {**os.environ, "HALO_DB_PATH": db_path}

    def ops(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(REPO / "scripts" / "ops.py"), *args], capture_output=True, text=True, env=env, timeout=30)

    hidden = ops("hide-strategy", "0123456789abcdef")
    assert hidden.returncode == 0, hidden.stderr
    read = sqlite3.connect(db_path)
    assert read.execute("SELECT hidden_ms FROM shared_strategies").fetchone()[0] > 1_700_000_000_000
    assert ops("show-strategy", "0123456789abcdef").returncode == 0
    assert read.execute("SELECT hidden_ms FROM shared_strategies").fetchone()[0] is None
    assert ops("hide-strategy", "fedcba9876543210").returncode == 1
    assert ops("hide-strategy").returncode == 2


async def test_one_made_from_another_is_measured_against_it_on_the_same_prices(b):
    wallet, session = await signed_in(b)
    parent = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Parent")).json()["id"]
    b.clock.advance(DAY)
    other, other_session = await signed_in(b)
    child = (await publish(b, other, other_session, tighter(stop_atr=1.5, direction="short"), name="Child", parent=parent)).json()["id"]
    page = (await about(b, child)).json()
    # What it changed from its parent, not from the preset, with the editor's values for a short chip.
    assert [(row["field"], row["from"], row["to"], row["from_value"], row["to_value"]) for row in page["from_parent"]] == [
        ("direction", "Long and short", "Short only", "both", "short")
    ]
    assert {row["field"] for row in page["changes"]} == {"direction", "stop_atr"}
    assert (page["result"]["base_kind"], page["result"]["base_name"], page["result"]["base_path"]) == ("parent", "Parent", f"/strategies/{parent}")

    b.clock.advance(3 * DAY)
    result = (await about(b, child)).json()["result"]
    # The child's own stretch, both sides: the parent's longer life since it went up is not counted.
    first = -(-page["published_ms"] // 900_000) * 900_000
    assert (result["window"], result["from_ms"]) == ("since", first)
    assert result["this"]["hold_btc_pct"] == result["base"]["hold_btc_pct"]
    assert result["lines"]["base"][0][0] == result["lines"]["this"][0][0] == first
    assert (await about(b, parent)).json()["from_parent"] is None


async def test_a_wallets_dashboard_names_the_published_strategy_it_runs(b):
    author, session = await signed_in(b)
    tuning = tighter(stop_atr=1.5)
    sid = (await publish(b, author, session, tuning, name="Close stop")).json()["id"]
    user, user_session = await b.onboarded()
    own_limits = {**tuning, "risk": {**tuning["risk"], "per_trade": "0.005"}}
    proof = await b.proof(user, "resume", preset="trend", tuning=own_limits)
    assert (await b.client.post("/onboard/resume", json={**proof, "preset": "trend", "tuning": own_limits})).status_code == 200
    assert (await b.agent(user, user_session)).json()["shared"] == {"id": sid, "name": "Close stop", "path": f"/strategies/{sid}"}
    other, other_session = await b.started()  # the preset as designed is no one's strategy
    assert (await b.agent(other, other_session)).json()["shared"] is None


async def test_the_tree_roots_at_the_presets_and_hangs_each_strategy_under_its_parent(b):
    wallet, session = await signed_in(b)
    a = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Alpha")).json()["id"]
    c = (await publish(b, wallet, session, tighter("steady", direction="long"), preset="steady", name="Charlie")).json()["id"]
    other, other_session = await signed_in(b)
    child = (await publish(b, other, other_session, tighter(stop_atr=1.5, direction="short"), name="Bravo", parent=a)).json()["id"]

    tree = (await b.client.get("/strategies/tree.json")).json()
    assert [preset["id"] for preset in tree["presets"]] == ["steady", "trend", "reversal"]
    nodes = {node["id"]: node for node in tree["nodes"]}
    assert (nodes[a]["parent"], nodes[c]["parent"], nodes[child]["parent"]) == (None, None, a)
    assert [row["field"] for row in nodes[a]["changes"]] == ["stop_atr"]  # from the preset as designed
    assert [row["field"] for row in nodes[child]["changes"]] == ["direction"]  # from its parent
    assert nodes[c]["preset"] == "steady" and all(node["since"] is None for node in nodes.values())  # too new for a result

    b.clock.advance(2 * DAY)
    tree = (await b.client.get("/strategies/tree.json")).json()
    assert all(set(node["since"]) >= {"net_pct", "trades"} for node in tree["nodes"])

    # Its parent taken down, a strategy hangs from its preset and says what it changed from there.
    b.ctx.db.execute("UPDATE shared_strategies SET hidden_ms=1 WHERE id=?", (a,))
    nodes = {node["id"]: node for node in (await b.client.get("/strategies/tree.json")).json()["nodes"]}
    assert a not in nodes and nodes[child]["parent"] is None
    assert {row["field"] for row in nodes[child]["changes"]} == {"direction", "stop_atr"}


async def test_the_tree_replays_only_the_newest(b, monkeypatch):
    monkeypatch.setattr(strategy_pages, "TREE_RESULTS_MAX", 1)
    wallet, session = await signed_in(b)
    old = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Old")).json()["id"]
    new = (await publish(b, wallet, session, tighter(stop_atr=3.0), name="New")).json()["id"]
    b.clock.advance(2 * DAY)
    nodes = {node["id"]: node for node in (await b.client.get("/strategies/tree.json")).json()["nodes"]}
    assert nodes[new]["since"] is not None and nodes[old]["since"] is None


async def test_a_link_to_a_strategy_previews_its_name_what_it_changed_and_one_card(b):
    wallet, session = await signed_in(b)
    parent = (await publish(b, wallet, session, tighter(stop_atr=1.5), name="Parent & Co", description='Out "sooner".')).json()["id"]
    child = (await publish(b, wallet, session, tighter(stop_atr=1.5, direction="short"), name="Child", parent=parent)).json()["id"]
    page = await b.client.get(f"/strategies/{child}")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    body = page.text
    base = b.ctx.settings.public_base_url.rstrip("/")
    assert body.count("<title>") == 1 and "<title>Child, made from Parent &amp; Co</title>" in body
    assert '<meta property="og:title" content="Child, made from Parent &amp; Co">' in body
    assert '<meta property="og:description" content="Changed from Parent &amp; Co: Direction Long and short → Short only. Replay it against the original on the same prices.">' in body
    assert f'<meta property="og:url" content="{base}/strategies/{child}">' in body
    assert f'<meta property="og:image" content="{base}/share/card.png">' in body
    assert page.headers["content-security-policy"] == (await b.client.get("/")).headers["content-security-policy"]
    # Made from a preset, with its author's own line, quoted safely.
    first = (await b.client.get(f"/strategies/{parent}")).text
    assert "Changed from Trend: Stop-loss" in first and "Out &quot;sooner&quot;." in first
    # No strategy, or one taken down: the plain page, which names nothing.
    for missing in ("0123456789abcdef", "not-an-id"):
        plain = (await b.client.get(f"/strategies/{missing}")).text
        assert "<title>HaloTrade strategies</title>" in plain and "og:title" not in plain
    listing = (await b.client.get("/strategies")).text
    assert "<title>HaloTrade strategies</title>" in listing and 'og:url" content="' + base + '/strategies"' in listing
    card = await b.client.get("/share/card.png")
    assert card.status_code == 200 and card.headers["content-type"] == "image/png" and card.content[:8] == b"\x89PNG\r\n\x1a\n"

