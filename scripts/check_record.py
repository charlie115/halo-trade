"""Checks an account's public record from a terminal, the way its page does in a browser.

    python scripts/check_record.py https://trade.example.org 0x<the account's address>

It reads the account's saved records from the service and its fills from Injective, and trusts
neither: every record is held to its own SHA-256 and to the one before it, each run's strategy to
its manifest, the newest record Injective holds to the memo of its transaction, and each fill is
given to the run of the decision its order id names. Then it prints Injective's own figures, summed.
It needs only Python and this repository (`src/halo_trade/record.py` does the working).

Exit status: 0 when everything holds, 1 when a record was changed or Injective holds another one,
2 when something could not be read.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from halo_trade import record  # noqa: E402

FILLS_A_PAGE = 100
FILLS_MOST = 5000


class Unread(Exception):
    """Something could not be fetched. Nothing is known either way."""


def get(url: str) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "halotrade-check-record"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - the caller names the hosts
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise Unread(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise Unread(f"{url}: {type(error).__name__}") from None


def read_receipts(base: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    start: Any = 1
    while start is not None:
        page = get(f"{base}/receipts.json?from_seq={start}")
        rows.extend(page["receipts"])
        start = page["next_seq"]
    return rows


def read_fills(about: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for skip in range(0, FILLS_MOST, FILLS_A_PAGE):
        query = urllib.parse.urlencode({"subaccountId": about["subaccount"], "limit": FILLS_A_PAGE, "skip": skip})
        page = get(f"{about['trades_api']}?{query}")
        found = page.get("trades") or []
        rows.extend(found)
        if len(found) < FILLS_A_PAGE or len(rows) >= int((page.get("paging") or {}).get("total") or 0):
            break
    return rows


def held_on_chain(about: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """One line on what Injective holds. Raises `record.Broken` when it is not this record."""
    if not about["seals"]:
        return "Injective holds nothing yet: the record locks with the agent's first order."
    seal = max(about["seals"], key=lambda item: item["seq"])
    tx = (get(f"{about['explorer_api']}/txs/{seal['tx_hash']}").get("data")) or {}
    if not tx.get("hash"):
        raise Unread("the sealing transaction is not on the explorer yet")
    if int(tx.get("code") or 0) != 0:
        raise record.Broken("the transaction that should hold the record failed on Injective")
    if tx.get("memo") != about["prefix"] + rows[seal["seq"] - 1]["hash"]:
        raise record.Broken(f"Injective holds a different fingerprint for record {seal['seq']}")
    if about["subaccount"].lower() not in json.dumps(tx.get("messages") or []).lower():
        raise record.Broken("the sealing transaction belongs to another account")
    return f"Injective holds record {seal['seq']} of {len(rows)} (block {tx.get('block_number')}, transaction {seal['tx_hash']})."


def money(value: Decimal) -> str:
    return f"{value:+.6f}".rstrip("0").rstrip(".") if value else "0"


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().split("\n\n")[1], file=sys.stderr)
        return 2
    base = f"{argv[1].rstrip('/')}/record/{argv[2].lower()}"
    try:
        about = get(f"{base}/about.json")
        rows = read_receipts(base)
        market = about["market_id"].lower()
        fills = [record.fill_from_indexer(row, about["quote_decimals"]) for row in read_fills(about) if (row.get("marketId") or "").lower() == market]
        read = record.read(rows, fills)
        held = held_on_chain(about, rows)
    except Unread as error:
        print(f"Could not be read: {error}", file=sys.stderr)
        return 2
    except record.Broken as error:
        print(f"NOT INTACT: {error}", file=sys.stderr)
        return 1
    print(f"{about['market']} on Injective {about['network']}, subaccount {about['subaccount']}")
    print(f"{len(rows)} records read: every fingerprint and every link holds.")
    print(held)
    for run in read["runs"]:
        legs = run["legs"]
        pnl = sum((leg["pnl"] for leg in legs.values()), Decimal(0))
        entry_fee = legs.get("entry", {}).get("fee", Decimal(0))
        span = f"{run['started_ms']} to {run['stopped_ms'] or 'now'}" + (f" ({run['stop_reason']})" if run["stop_reason"] else "")
        print(f"\nRun {run['run']}  strategy {run['strategy'] or 'not recorded'}  {span}")
        print(f"  {run['decisions']} decisions" + (f", {run['drifted']} under another fingerprint" if run["drifted"] else ""))
        for name, leg in legs.items():
            print(f"  {name:8} {leg['fills']:4} fills   pnl {money(leg['pnl']):>12}   fee {money(leg['fee'])}")
        # Injective's figure for a closing fill already has that fill's fee off; the opening fills' fees come off here.
        print(f"  result {money(pnl - entry_fee)} (Injective's pnl figures, less the opening fills' fees; funding not included)")
    outside = read["outside"]
    if outside["fills"]:
        print(f"\n{outside['fills']} fills name no decision and are in no run: pnl {money(outside['pnl'])}, fee {money(outside['fee'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
