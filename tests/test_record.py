"""The record a wallet's trading leaves: each strategy run starts and stops in the wallet's receipt
chain, an order carries the receipt of the decision behind it, and the fills the chain lists can be
given back to their runs from the receipts alone."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from decimal import Decimal

import pytest

from halo_trade import manifest as manifests
from halo_trade import receipts, record, runs
from halo_trade.chain.base import Fill
from halo_trade.config import Settings
from halo_trade.db import connect
from halo_trade.txmachine import make_cid
from halo_trade import tuning as tunings
from tests.test_onboarding_api import Bench

D = Decimal
OLD_TABLE = """
CREATE TABLE decision_receipts (
  decision_id INTEGER PRIMARY KEY REFERENCES agent_decisions(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  seq INTEGER NOT NULL,
  prev TEXT NOT NULL,
  body TEXT NOT NULL,
  hash TEXT NOT NULL,
  created_ms INTEGER NOT NULL,
  UNIQUE (user_id, seq)
);
CREATE TRIGGER decision_receipts_no_update BEFORE UPDATE ON decision_receipts
BEGIN SELECT RAISE(ABORT, 'decision receipts are append-only'); END;
CREATE TRIGGER decision_receipts_no_delete BEFORE DELETE ON decision_receipts
BEGIN SELECT RAISE(ABORT, 'decision receipts are append-only'); END;
"""
OLD_INSERT = "INSERT INTO decision_receipts (decision_id, user_id, seq, prev, body, hash, created_ms) VALUES (?,?,?,?,?,?,?)"


def a_wallet(conn: sqlite3.Connection, name: str = "1") -> int:
    cursor = conn.execute(
        "INSERT INTO users (inj_address, eth_address, subaccount_id, token_hash, created_ms) VALUES (?,?,?,?,1)",
        (f"inj{name}", f"0xeth{name}", f"0xsub{name}", f"token{name}"),
    )
    return int(cursor.lastrowid)


def a_decision(conn: sqlite3.Connection, user_id: int) -> int:
    cursor = conn.execute("INSERT INTO agent_decisions (user_id, window_id, preset, outcome, created_ms) VALUES (?,1,'trend','hold',1)", (user_id,))
    return int(cursor.lastrowid)


def chain_rows(conn: sqlite3.Connection, user_id: int) -> list[dict]:
    return receipts.chain(conn, user_id, 1, receipts.CHAIN_MAX)


def a_manifest(model: str = "m") -> dict:
    settings = Settings()
    return manifests.build(settings, "trend", tunings.defaults("trend", settings), {"mode": "ai", "model": model})


# ---------------------------------------------------------------------- the table
def test_an_older_receipt_table_is_rebuilt_with_every_row_as_it_was(tmp_path):
    path = str(tmp_path / "halo.sqlite")
    conn = connect(path)
    user_id = a_wallet(conn)
    first, second = a_decision(conn, user_id), a_decision(conn, user_id)
    conn.executescript("DROP TABLE decision_receipts;" + OLD_TABLE)
    body_1 = receipts.encode({"v": 1, "kind": receipts.KIND, "seq": 1, "prev": receipts.NO_PREVIOUS, "decision": {"outcome": "hold"}})
    body_2 = receipts.encode({"v": 1, "kind": receipts.KIND, "seq": 2, "prev": receipts.digest(body_1), "decision": {"outcome": "hold"}})
    conn.execute(OLD_INSERT, (first, user_id, 1, receipts.NO_PREVIOUS, body_1, receipts.digest(body_1), 10))
    conn.execute(OLD_INSERT, (second, user_id, 2, receipts.digest(body_1), body_2, receipts.digest(body_2), 20))
    before = [tuple(row) for row in conn.execute("SELECT user_id, seq, prev, decision_id, body, hash, created_ms FROM decision_receipts ORDER BY seq")]
    conn.close()

    conn = connect(path)
    after = conn.execute("SELECT * FROM decision_receipts ORDER BY seq").fetchall()
    assert [(row["user_id"], row["seq"], row["prev"], row["decision_id"], row["body"], row["hash"], row["created_ms"]) for row in after] == before
    assert {row["kind"] for row in after} == {receipts.KIND}
    record.read(chain_rows(conn, user_id), [])  # the chain still holds
    # It now takes a receipt that is not a decision's, next in the same chain, and still refuses changes.
    seq, _ = receipts.append(conn, user_id=user_id, created_ms=30, kind=runs.STOP, content={"run": 1})
    assert seq == 3 and receipts.views(conn, user_id, [second])[second]["seq"] == 2
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE decision_receipts SET body='{}'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM decision_receipts")
    conn.close()
    assert connect(path).execute("SELECT COUNT(*) FROM decision_receipts").fetchone()[0] == 3  # opening it again changes nothing


def test_the_release_before_can_still_add_a_decisions_receipt():
    """A rollback runs the old statement against the new table: it must land as a decision's receipt."""
    conn = connect(":memory:")
    user_id = a_wallet(conn)
    conn.execute(OLD_INSERT, (a_decision(conn, user_id), user_id, 1, receipts.NO_PREVIOUS, "{}", receipts.digest("{}"), 1))
    assert conn.execute("SELECT kind FROM decision_receipts").fetchone()["kind"] == receipts.KIND
    assert receipts.head(conn, user_id) == (1, receipts.digest("{}"))


# ---------------------------------------------------------------------- order ids
def test_an_order_id_names_the_receipt_and_the_leg():
    hashed = hashlib.sha256(b"a decision").hexdigest()
    ids = {leg: receipts.order_cid(hashed, leg) for leg in receipts.CID_LEGS}
    assert len(set(ids.values())) == len(ids)
    for leg, cid in ids.items():
        assert len(cid) == 32 and cid[:31] == hashed[:31]
        assert receipts.cid_receipt(cid) == (hashed[:31], leg)
    assert receipts.cid_receipt("v1-close") is None and receipts.cid_receipt("") is None
    assert receipts.cid_receipt(hashed[:31] + "9") is None  # no such leg


# ---------------------------------------------------------------------- the manifest
def test_a_manifest_names_everything_that_decides_and_any_change_is_another_strategy():
    settings = Settings()
    tuning = tunings.defaults("trend", settings)
    base = manifests.build(settings, "trend", tuning, {"mode": "ai", "model": "m"})
    assert base["kind"] == "halotrade.strategy" and base["network"] == settings.network and base["market"] == settings.market_ticker
    assert base["preset"] == "trend" and base["settings"] == tuning and base["judge"] == {"mode": "ai", "model": "m"}
    same = manifests.build(settings, "trend", json.loads(tunings.dumps(tuning)), {"model": "m", "mode": "ai"})
    assert manifests.fingerprint(same) == manifests.fingerprint(base)  # stored and read back, keys in any order
    assert manifests.fingerprint(base) == hashlib.sha256(manifests.text(base).encode()).hexdigest()
    others = [
        manifests.build(settings, "steady", tunings.defaults("steady", settings), {"mode": "ai", "model": "m"}),
        manifests.build(settings, "trend", tunings.normalize("trend", {"direction": "long"}, settings), {"mode": "ai", "model": "m"}),
        manifests.build(settings, "trend", tunings.normalize("trend", {"risk": {"per_trade": "0.01"}}, settings), {"mode": "ai", "model": "m"}),
        manifests.build(settings, "trend", tuning, {"mode": "ai", "model": "another"}),
        manifests.build(Settings(market_ticker="ETH/USDC PERP"), "trend", tuning, {"mode": "ai", "model": "m"}),
    ]
    prints = {manifests.fingerprint(other) for other in others} | {manifests.fingerprint(base)}
    assert len(prints) == len(others) + 1


# ---------------------------------------------------------------------- a run's two ends
async def test_starting_and_stopping_are_receipts_in_the_wallets_chain():
    bench = Bench()
    wallet, _ = await bench.started()
    user = bench.user(wallet)
    (start,) = chain_rows(bench.ctx.db, user["id"])
    body = json.loads(start["body"])
    run = bench.ctx.db.execute("SELECT * FROM strategy_runs WHERE user_id=?", (user["id"],)).fetchone()
    assert body["kind"] == runs.START and body["run"] == 1 and body["subaccount"] == user["subaccount_id"]
    assert body["started_ms"] == run["started_ms"] and body["equity"] == run["start_equity"]
    # The manifest is there as the exact text its fingerprint is of.
    assert hashlib.sha256(body["manifest"].encode()).hexdigest() == body["strategy"] == run["fingerprint"]
    manifest = json.loads(body["manifest"])
    assert manifest["preset"] == "trend" and manifest["settings"] == tunings.resolve("trend", run["tuning"], bench.ctx.settings)

    bench.clock.advance(60_000)
    assert (await bench.client.post("/onboard/pause", json=await bench.proof(wallet, "pause"))).status_code == 200
    stop = json.loads(chain_rows(bench.ctx.db, user["id"])[-1]["body"])
    assert stop["kind"] == runs.STOP and stop["run"] == 1 and stop["reason"] == "user" and stop["seq"] == 2
    assert stop["stopped_ms"] == body["started_ms"] + 60_000 and stop["equity"]["value"] == run["start_equity"]

    # Starting again is run 2, and signing other settings while it runs ends it and begins run 3.
    for preset in ("trend", "steady"):
        resumed = await bench.client.post("/onboard/resume", json={**await bench.proof(wallet, "resume", preset=preset), "preset": preset})
        assert resumed.status_code == 200, resumed.text
    kinds = [(json.loads(row["body"])["kind"], json.loads(row["body"])["run"]) for row in chain_rows(bench.ctx.db, user["id"])]
    assert kinds == [(runs.START, 1), (runs.STOP, 1), (runs.START, 2), (runs.STOP, 2), (runs.START, 3)]
    superseded = json.loads(chain_rows(bench.ctx.db, user["id"])[3]["body"])
    assert superseded["reason"] == "superseded" and superseded["equity"]["as_of_ms"] == superseded["stopped_ms"]
    read = record.read(chain_rows(bench.ctx.db, user["id"]), [])
    assert [(run["run"], run["stop_reason"], run["manifest"]["preset"]) for run in read["runs"]] == [(1, "user", "trend"), (2, "superseded", "trend"), (3, None, "steady")]


async def test_a_stop_the_owner_did_not_choose_is_a_receipt_too():
    bench = Bench()
    wallet, _ = await bench.started()
    user = bench.user(wallet)
    assert await bench.app.state.service.auto_pause(user["id"], "balance_low", D("12.5"), "paused")
    stop = json.loads(chain_rows(bench.ctx.db, user["id"])[-1]["body"])
    assert (stop["kind"], stop["reason"], stop["equity"]["value"]) == (runs.STOP, "balance_low", "12.5")
    assert bench.ctx.db.execute("SELECT end_equity FROM strategy_runs WHERE user_id=?", (user["id"],)).fetchone()["end_equity"] == "12.5"


# ---------------------------------------------------------------------- reading it back
def a_record(conn: sqlite3.Connection) -> tuple[int, str, str]:
    """One wallet: run 1 with two decisions, stopped; run 2 with one. Returns the wallet and the
    hashes of run 1's first decision and run 2's."""
    user_id = a_wallet(conn)
    conn.execute("INSERT INTO equity_snapshots (user_id, ts_ms, equity, flat) VALUES (?,5,'100',1)", (user_id,))
    hashes = []
    for model, decisions in (("m", 2), ("another", 1)):
        manifest = a_manifest(model)
        run_id = runs.start(conn, user_id=user_id, preset="trend", tuning="{}", manifest=manifest, equity=D("100"), now=10)
        for _ in range(decisions):
            content = {"run": runs.number(conn, user_id, run_id), "strategy": manifests.fingerprint(manifest), "decision": {"outcome": "unknown"}}
            hashes.append(receipts.append(conn, user_id=user_id, created_ms=20, decision_id=a_decision(conn, user_id), content=content)[1])
        if model == "m":
            runs.stop(conn, user_id, "user", 30)
    return user_id, hashes[0], hashes[2]


def test_each_fill_goes_to_the_run_of_the_decision_its_order_id_names():
    conn = connect(":memory:")
    user_id, first, third = a_record(conn)
    fills = [
        Fill("0xsub1", receipts.order_cid(first, "entry"), D("0"), D("0.03"), 21),
        Fill("0xsub1", receipts.order_cid(first, "stop"), D("-1.5"), D("0.03"), 40),  # filled after run 1 stopped: still run 1's trade
        Fill("0xsub1", receipts.order_cid(third, "entry"), D("0"), D("0.02"), 50),
        Fill("0xsub1", receipts.order_cid(third, "close"), D("2"), D("0.02"), 60),
        Fill("0xsub1", make_cid(user_id, 7, "entry"), D("9"), D("0.01"), 70),  # an order no decision asked for
        Fill("0xsub1", "v1-close", D("1"), D("0.01"), 80),
    ]
    read = record.read(chain_rows(conn, user_id), fills)
    one, two = read["runs"]
    assert (one["run"], one["decisions"], one["drifted"], one["stop_reason"], one["stopped_ms"]) == (1, 2, 0, "user", 30)
    assert one["legs"] == {"entry": {"fills": 1, "pnl": D("0"), "fee": D("0.03")}, "stop": {"fills": 1, "pnl": D("-1.5"), "fee": D("0.03")}}
    assert (two["run"], two["decisions"], two["stopped_ms"], two["manifest"]["judge"]["model"]) == (2, 1, None, "another")
    assert two["legs"]["close"] == {"fills": 1, "pnl": D("2"), "fee": D("0.02")} and two["strategy"] != one["strategy"]
    assert read["outside"] == {"fills": 2, "pnl": D("10"), "fee": D("0.02")}
    with pytest.raises(ValueError, match="another subaccount"):
        record.read(chain_rows(conn, user_id), [Fill("0xsub2", receipts.order_cid(first, "entry"), D("5"), D("0"), 90)])


def test_a_record_that_was_touched_is_refused():
    conn = connect(":memory:")
    user_id, _, _ = a_record(conn)
    rows = chain_rows(conn, user_id)
    record.read(rows, [])
    changed = [dict(row) for row in rows]
    changed[1]["body"] = changed[1]["body"].replace('"unknown"', '"hold"')
    with pytest.raises(record.Broken, match="receipt 2 does not match"):
        record.read(changed, [])
    with pytest.raises(record.Broken, match="does not follow"):
        record.read(rows[:1] + rows[2:], [])  # one taken out
    # A start whose manifest was swapped for another, with the receipt's own hash made to fit.
    start = json.loads(rows[0]["body"])
    start["manifest"] = manifests.text(a_manifest("swapped"))
    body = receipts.encode(start)
    with pytest.raises(record.Broken, match="not its manifest"):
        record.read([{**rows[0], "body": body, "hash": receipts.digest(body)}], [])


def test_an_indexer_row_reads_as_a_fill_in_the_quote_currency():
    row = {"subaccountId": "0xsub", "cid": "abc", "pnl": "-18490.55", "fee": "2214.33", "executedAt": 1794367323413}
    assert record.fill_from_indexer(row) == Fill("0xsub", "abc", D("-0.01849055"), D("0.00221433"), 1794367323413)
    assert record.fill_from_indexer({**row, "cid": None}).cid == ""
