"""The cup tracker against a real TimescaleDB. Skipped unless HALO_TEST_MARKETDB_URL names a server
where its user may create databases and roles (a throwaway container), as tests/test_marketdb_db.py."""
from __future__ import annotations

import json
import os
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest

from halo_trade.cup import __main__ as cli
from halo_trade.cup import score, sources, store
from halo_trade.cup.tracker import Tracker
from halo_trade.marketdb import migrate
from halo_trade.marketdb.sources import Http

URL = os.environ.get("HALO_TEST_MARKETDB_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
PASSWORDS = {"HALO_MARKETDB_COLLECTOR_PASSWORD": "collectorpw", "HALO_MARKETDB_READER_PASSWORD": "readerpw"}
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cup_indexer.json").read_text())
DAY0 = 1_796_256_000_000  # 2026-12-03 00:00 UTC; the fixture's fills are from that afternoon


def url_for(dbname: str, user: str | None = None, password: str | None = None) -> str:
    info = psycopg.conninfo.conninfo_to_dict(URL)
    info["dbname"] = dbname
    if user:
        info["user"], info["password"] = user, password
    return psycopg.conninfo.make_conninfo(**info)


@pytest.fixture
def db():
    name = f"halo_cup_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    conn = psycopg.connect(url_for(name), autocommit=True)
    migrate.apply(conn)
    migrate.grant(conn, PASSWORDS)
    yield name, conn
    conn.close()
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def indexer(calls: list[str]):
    """Answers like the indexer from the fixture: a wallet's fills, a block's fills, the markets,
    one funding payment, a portfolio and no positions."""
    rows = {"derivative": FIXTURE["derivative_fills"], "spot": FIXTURE["spot_fills"]}

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        calls.append(path)
        if path.endswith("/markets"):
            kind = "spot" if "/spot/" in path else "derivative"
            return httpx.Response(200, json={"markets": [FIXTURE[f"{kind}_market"]]})
        if path.endswith("/trades"):
            kind = "spot" if "/spot/" in path else "derivative"
            start, end = int(params["startTime"]), int(params["endTime"])
            items = [r for r in rows[kind] if start <= r["executedAt"] <= end]
            if "accountAddress" in params:
                evm = sources.evm_of(params["accountAddress"])
                items = [r for r in items if r["subaccountId"].startswith(evm)]
            else:
                items = [r for r in items if r["marketId"] == params["marketId"]]
            return httpx.Response(200, json={"trades": items[int(params.get("skip", 0)):][: int(params["limit"])]})
        if path.endswith("/fundingPayments"):
            paid = DAY0 + 14 * 3_600_000
            payments = [{"marketId": FIXTURE["derivative_market"]["marketId"], "subaccountId": params["subaccountId"], "amount": "-250000", "timestamp": paid}]
            return httpx.Response(200, json={"payments": [p for p in payments if paid <= int(params["endTime"])]})  # like the indexer: no startTime
        if "/portfolio/" in path:
            address = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"portfolio": {"accountAddress": address,
                "bankBalances": [{"denom": FIXTURE["derivative_market"]["quoteDenom"], "amount": "100000000"}], "subaccounts": []}})
        if path.endswith("/positions"):
            return httpx.Response(200, json={"positions": []})
        return httpx.Response(404)

    return handler


async def test_a_pass_records_each_fill_once_and_the_scores_come_from_the_record(db):
    name, owner_conn = db
    collector_url = url_for(name, "halo_collector", "collectorpw")
    taker = FIXTURE["derivative_fills"][0]["subaccountId"][:42]
    with psycopg.connect(collector_url, autocommit=True) as conn:
        assert store.add_wallet(conn, cli.wallet_of(taker, "taker", "acct-1", "2026-12-02T00:00Z", "test"))
        assert not store.add_wallet(conn, cli.wallet_of(sources.inj_of(taker), None, None, None, "again"))  # same account, either form
        store.set_window(conn, store.Window("r1", DAY0, DAY0 + 86_400_000))
        assert [w.account for w in store.wallets(conn)] == ["acct-1"]

    calls: list[str] = []
    now = [DAY0 + 20 * 3_600_000]
    tracker = Tracker(collector_url, http=Http(httpx.AsyncClient(transport=httpx.MockTransport(indexer(calls)))), clock=lambda: now[0] / 1000, pace_s=0)
    first = await tracker.pass_once()
    assert first == {"fills": 1, "funding": 1, "values": 1, "matched": 1, "wallets": 1}
    assert not any(path.endswith("/spot/v2/trades") for path in calls)  # perpetuals only unless HALO_CUP_SPOT=on
    assert any(path.endswith("/spot/v1/markets") for path in calls)  # still read: its dollar coins value the account
    now[0] += 10 * 60_000
    again = await tracker.pass_once()
    assert again["fills"] == 0 and again["funding"] == 0 and again["values"] == 0  # the overlap is read again and ignored; a value waits an hour

    with psycopg.connect(collector_url, autocommit=True) as conn:
        # A window moved earlier sends every stream back to its new start; nothing stored twice.
        assert store.rewind_cursors(conn, DAY0 - 86_400_000) == 2  # perpetual fills and funding
        assert store.cursor(conn, sources.inj_of(taker), "funding") == DAY0 - 86_400_000
    now[0] += 60_000
    assert (await tracker.pass_once())["fills"] == 0
    with psycopg.connect(collector_url, autocommit=True) as conn:
        row = conn.execute("SELECT ticker, notional_usd, counterparties, self_trade FROM cup.fills").fetchone()
        assert row[0] == "BTC/USDC PERP" and row[1] > 0 and row[2] == [] and row[3] is False  # the fixture has no fill on the other side
        rows = cli.compute(conn, ["r1"], score.Rules())
    (only,) = rows
    assert only.trades == 1 and only.cp == 10 and only.rank_volume == 1
    assert only.funding_usd == Decimal("-0.25") and only.start_value_usd == Decimal(100)

    with psycopg.connect(url_for(name, "halo_reader", "readerpw"), autocommit=True) as reader:
        assert reader.execute("SELECT count(*) FROM cup.fills").fetchone()[0] == 1
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("INSERT INTO cup.windows VALUES ('x', now(), now() + interval '1 day')")
    with psycopg.connect(collector_url, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM cup.fills")


async def test_a_deactivated_wallet_is_not_read_and_not_scored(db):
    name, _ = db
    collector_url = url_for(name, "halo_collector", "collectorpw")
    taker = FIXTURE["derivative_fills"][0]["subaccountId"][:42]
    with psycopg.connect(collector_url, autocommit=True) as conn:
        store.add_wallet(conn, cli.wallet_of(taker, None, None, "2026-12-02T00:00Z", "test"))
        store.set_window(conn, store.Window("r1", DAY0, DAY0 + 86_400_000))
        assert store.set_active(conn, sources.inj_of(taker), False)
    calls: list[str] = []
    tracker = Tracker(collector_url, http=Http(httpx.AsyncClient(transport=httpx.MockTransport(indexer(calls)))),
                      clock=lambda: (DAY0 + 20 * 3_600_000) / 1000, pace_s=0)
    assert (await tracker.pass_once())["wallets"] == 0
    assert not any(path.endswith("/trades") for path in calls)
    with psycopg.connect(collector_url, autocommit=True) as conn:
        assert cli.compute(conn, ["all"], score.Rules()) == []
