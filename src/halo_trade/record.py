"""Reading a wallet's record back: which strategy run each fill on chain belongs to.

Nothing here trusts a number the service wrote. It takes the wallet's receipts (`receipts.py`), as
the service hands them out with the exact text each hash is of, and the fills the chain's indexer
lists for the subaccount. It checks that the receipts are whole, then gives each fill to the run of
the decision whose receipt its client order id names (`receipts.order_cid`). A fill that names no
decision made in one of this wallet's runs was not the strategy's doing (the owner's own order, or
an order from before these records) and is counted apart, never dropped.

One thing it does not catch yet: the subaccount's owner can place an order of their own under a
client order id copied from a receipt. A reader that publishes results has to hold each trade's
fills to the quantity its receipt planned.

The sums are the chain's own figures, added up by the kind of order they came from. What a run
made is theirs to say, not the balance's: anyone may deposit into a subaccount.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Iterable, Optional, Sequence

from . import receipts, runs
from .chain.base import Fill

OUTSIDE = "outside"  # the leg name of a fill that belongs to no decision


class Broken(ValueError):
    """The receipts do not hold together: one was changed, one is missing, or a manifest is not the
    one its fingerprint names."""


def fill_from_indexer(row: dict[str, Any], quote_decimals: int = 6) -> Fill:
    """One row of the indexer's derivative trades, whose amounts are in the quote token's smallest unit."""
    unit = Decimal(10) ** quote_decimals
    return Fill(row["subaccountId"], row.get("cid") or "", Decimal(row["pnl"]) / unit, Decimal(row["fee"]) / unit, int(row["executedAt"]))


def _checked(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each receipt's content, after checking it against its own hash and the one before it."""
    bodies: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if receipts.digest(row["body"]) != row["hash"]:
            raise Broken(f"receipt {row['seq']} does not match its hash")
        body = json.loads(row["body"])
        if body.get("seq") != row["seq"] or body.get("prev") != row["prev"]:
            raise Broken(f"receipt {row['seq']} is out of order")
        if index and (row["seq"] != rows[index - 1]["seq"] + 1 or row["prev"] != rows[index - 1]["hash"]):
            raise Broken(f"receipt {row['seq']} does not follow the one before it")
        bodies.append({**body, "hash": row["hash"]})
    return bodies


def _new_run(number: int) -> dict[str, Any]:
    return {"run": number, "strategy": None, "manifest": None, "started_ms": None, "stopped_ms": None, "stop_reason": None, "decisions": 0, "drifted": 0, "legs": {}}


def _add(legs: dict[str, dict[str, Any]], leg: str, fill: Fill) -> None:
    sums = legs.setdefault(leg, {"fills": 0, "pnl": Decimal(0), "fee": Decimal(0)})
    sums["fills"] += 1
    sums["pnl"] += fill.pnl
    sums["fee"] += fill.fee


def read(rows: Sequence[dict[str, Any]], fills: Iterable[Fill]) -> dict[str, Any]:
    """`rows` are a wallet's receipts from its first, oldest first: `{seq, prev, hash, body}`.
    Returns `{"runs": [...], "outside": {...}}`. Each run has its number, the strategy fingerprint
    and manifest it started under, when it started and stopped and why, how many decisions it made,
    how many of those were made under a different fingerprint (`drifted`: the operator changed the
    model or a limit mid-run), and `legs`: fills, pnl and fee summed by the kind of order. `outside`
    is the same sums for fills that name no decision of a run. Raises `Broken` when the receipts do
    not hold, and ValueError for a fill from a subaccount that is not the receipts' own."""
    found: dict[int, dict[str, Any]] = {}
    owner: dict[str, int] = {}  # the start of a decision's receipt hash -> its run
    subaccount: Optional[str] = None
    for body in _checked(rows):
        subaccount = subaccount or body.get("subaccount")
        number: Optional[int] = body.get("run")
        if number is None:
            continue
        run = found.setdefault(number, _new_run(number))
        if body["kind"] == runs.START:
            if receipts.digest(body["manifest"]) != body["strategy"]:
                raise Broken(f"run {number} names a strategy that is not its manifest")
            run.update(strategy=body["strategy"], manifest=json.loads(body["manifest"]), started_ms=body["started_ms"])
        elif body["kind"] == runs.STOP:
            run.update(stopped_ms=body["stopped_ms"], stop_reason=body["reason"])
        elif body["kind"] == receipts.KIND:
            run["decisions"] += 1
            run["drifted"] += run["strategy"] is not None and body.get("strategy") != run["strategy"]
            owner[body["hash"][: receipts.CID_HASH_CHARS]] = number
    outside: dict[str, dict[str, Any]] = {}
    for fill in fills:
        if subaccount is not None and fill.subaccount_id.lower() != subaccount.lower():
            raise ValueError("a fill from another subaccount")
        named = receipts.cid_receipt(fill.cid)
        number = None if named is None else owner.get(named[0])
        if number is None:
            _add(outside, OUTSIDE, fill)
        else:
            _add(found[number]["legs"], named[1], fill)
    return {"runs": [found[number] for number in sorted(found)], "outside": outside.get(OUTSIDE, {"fills": 0, "pnl": Decimal(0), "fee": Decimal(0)})}
