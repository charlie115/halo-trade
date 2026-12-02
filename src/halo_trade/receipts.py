"""Decision receipts: a record of each decision, fixed when it is made, that no one can change later.

Each agent decision gets a receipt the moment its row is first written, before any order goes out:
the exact JSON of what it decided and why (the numbers it saw, the rule checks, what it chose, its
reason, the planned order), and the SHA-256 of that JSON. A wallet's receipts form one chain: each
names the hash of the one before, so changing any record breaks every hash after it.

Every transaction the server signs for a wallet carries the newest receipt hash of that wallet in its
memo (`halo:r1:<hash>`). Once that transaction is on chain, the receipt it names and every receipt
before it are fixed in public, before the decision's outcome. The page recomputes the hashes in the
browser and reads the memo from an Injective node itself, so the check does not rest on our server.

A wallet's chain also holds the start and the stop of each strategy run (`runs.py`): a start names
the strategy's manifest and its fingerprint (`manifest.py`), and each decision names the run it
belongs to and the fingerprint it was made under. An order placed for a decision carries the start
of that decision's hash as its client order id (`order_cid`), and the chain keeps that id on every
fill, so a fill is tied to its decision, run and strategy by chain data and these records alone.

The table is append-only in the database itself: SQLite triggers refuse any UPDATE or DELETE.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from decimal import Decimal
from bisect import bisect_left
from typing import Any, Optional

VERSION = 2  # 2 added a decision's `run`, `strategy` and `closes`, and the receipts of a run's start and stop
KIND = "halotrade.decision"
NO_PREVIOUS = "0" * 64  # the `prev` of a wallet's first receipt
MEMO_PREFIX = "halo:r1:"  # with the 64 hex characters of a hash: 72, well inside a memo's 256
CHAIN_MAX = 500  # receipts one request may read

# `decision_id` is NULL for a run's start or stop. `kind` has a default so that the release before
# it, which does not name the column, can still add a decision's receipt after a rollback.
_TABLE = """
CREATE TABLE IF NOT EXISTS decision_receipts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  seq INTEGER NOT NULL,
  prev TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'halotrade.decision',
  decision_id INTEGER UNIQUE REFERENCES agent_decisions(id),
  body TEXT NOT NULL,
  hash TEXT NOT NULL,
  created_ms INTEGER NOT NULL,
  UNIQUE (user_id, seq)
);
"""
_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS decision_receipts_no_update BEFORE UPDATE ON decision_receipts "
    "BEGIN SELECT RAISE(ABORT, 'decision receipts are append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS decision_receipts_no_delete BEFORE DELETE ON decision_receipts "
    "BEGIN SELECT RAISE(ABORT, 'decision receipts are append-only'); END",
)
SCHEMA = _TABLE + "".join(trigger + ";\n" for trigger in _TRIGGERS)


def migrate(conn: sqlite3.Connection) -> None:
    """A table from before run receipts had the decision as its key, so it could hold nothing else.
    SQLite cannot change a key: the table is rebuilt with every row as it was, byte for byte."""
    if "kind" in {row["name"] for row in conn.execute("PRAGMA table_info(decision_receipts)")}:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DROP TRIGGER IF EXISTS decision_receipts_no_update")
        conn.execute("DROP TRIGGER IF EXISTS decision_receipts_no_delete")
        conn.execute("ALTER TABLE decision_receipts RENAME TO decision_receipts_before_runs")
        conn.execute(_TABLE)
        conn.execute(
            "INSERT INTO decision_receipts (user_id, seq, prev, decision_id, body, hash, created_ms) "
            "SELECT user_id, seq, prev, decision_id, body, hash, created_ms FROM decision_receipts_before_runs ORDER BY user_id, seq"
        )
        conn.execute("DROP TABLE decision_receipts_before_runs")
        for trigger in _TRIGGERS:
            conn.execute(trigger)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def digest(body: str) -> str:
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def _plain(value: Any) -> Any:
    """JSON's own types only: a number that is not finite becomes null, anything else unusual text."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def encode(content: dict[str, Any]) -> str:
    """The bytes that are hashed: sorted keys, no spaces, ASCII only, so any language gets the same."""
    return json.dumps(_plain(content), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def head(conn: sqlite3.Connection, user_id: int) -> Optional[tuple[int, str]]:
    """The wallet's newest receipt: (seq, hash), or None before its first."""
    row = conn.execute("SELECT seq, hash FROM decision_receipts WHERE user_id=? ORDER BY seq DESC LIMIT 1", (user_id,)).fetchone()
    return None if row is None else (int(row["seq"]), row["hash"])


def append(
    conn: sqlite3.Connection, *, user_id: int, created_ms: int, content: dict[str, Any], kind: str = KIND, decision_id: Optional[int] = None
) -> tuple[int, str]:
    """Adds one receipt to its wallet's chain, inside the caller's transaction: the one that writes
    the decision row, or the one that starts or stops the run. Returns (seq, hash)."""
    newest = head(conn, user_id)
    seq, prev = (1, NO_PREVIOUS) if newest is None else (newest[0] + 1, newest[1])
    body = encode({"v": VERSION, "kind": kind, "seq": seq, "prev": prev, **content})
    hashed = digest(body)
    conn.execute(
        "INSERT INTO decision_receipts (user_id, seq, prev, kind, decision_id, body, hash, created_ms) VALUES (?,?,?,?,?,?,?,?)",
        (user_id, seq, prev, kind, decision_id, body, hashed, created_ms),
    )
    return seq, hashed


# One digit after the receipt's hash says which order of the trade it is.
CID_LEGS = {"entry": "0", "stop": "1", "take": "2", "close": "3", "flatten": "4"}
CID_HASH_CHARS = 31


def order_cid(receipt_hash: str, leg: str) -> str:
    """The client order id of an order placed for the trade a decision opened: the first 31 hex
    characters of that decision's receipt hash, then the leg's digit. 32 hex characters, the shape
    the service's order ids have always had. Every order of the trade carries the entry's hash,
    whatever closes it, so the whole result of a trade belongs to the decision that opened it."""
    return receipt_hash[:CID_HASH_CHARS] + CID_LEGS[leg]


def cid_receipt(cid: str) -> Optional[tuple[str, str]]:
    """What `order_cid` put in a client order id: (the start of a receipt hash, the leg), or None
    when the id is not of that shape. A match still has to be looked up: an id made another way can
    have the shape by chance, and then names no receipt."""
    if len(cid) != CID_HASH_CHARS + 1 or any(c not in "0123456789abcdef" for c in cid):
        return None
    leg = next((name for name, digit in CID_LEGS.items() if digit == cid[-1]), None)
    return None if leg is None else (cid[:CID_HASH_CHARS], leg)


def memo_for(conn: sqlite3.Connection, user_id: int) -> tuple[str, Optional[int]]:
    """The memo of the next transaction signed for this wallet, and the receipt it seals."""
    newest = head(conn, user_id)
    return ("", None) if newest is None else (MEMO_PREFIX + newest[1], newest[0])


def parse_memo(memo: str) -> Optional[str]:
    """The receipt hash a memo names, or None."""
    if not memo.startswith(MEMO_PREFIX):
        return None
    value = memo[len(MEMO_PREFIX):]
    return value if len(value) == 64 and all(c in "0123456789abcdef" for c in value) else None


def sealing_txs(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    """The wallet's landed transactions that carried a receipt, in the order of what they sealed."""
    return conn.execute(
        "SELECT tx_hash, height, updated_ms, receipt_seq FROM txs WHERE user_id=? AND status='ok' AND receipt_seq IS NOT NULL ORDER BY receipt_seq, id",
        (user_id,),
    ).fetchall()


def views(conn: sqlite3.Connection, user_id: int, decision_ids: list[int]) -> dict[int, dict[str, Any]]:
    """For the page: each decision's receipt and the first landed transaction that sealed it."""
    if not decision_ids:
        return {}
    marks = ",".join("?" * len(decision_ids))
    rows = conn.execute(
        f"SELECT decision_id, seq, hash, created_ms FROM decision_receipts WHERE user_id=? AND decision_id IN ({marks})",
        (user_id, *decision_ids),
    ).fetchall()
    seals = sealing_txs(conn, user_id)
    sealed_seqs = [int(row["receipt_seq"]) for row in seals]
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        at = bisect_left(sealed_seqs, int(row["seq"]))
        seal = seals[at] if at < len(seals) else None
        out[int(row["decision_id"])] = {
            "seq": int(row["seq"]),
            "hash": row["hash"],
            "fixed_ms": int(row["created_ms"]),
            "sealed": None if seal is None else {
                "tx_hash": seal["tx_hash"],
                "height": seal["height"],
                "seq": int(seal["receipt_seq"]),
                "at_ms": int(seal["updated_ms"]),
            },
        }
    return out


def chain(conn: sqlite3.Connection, user_id: int, from_seq: int, to_seq: int) -> list[dict[str, Any]]:
    """The wallet's receipts from `from_seq` to `to_seq`, oldest first, with the exact bytes hashed."""
    return [
        {"seq": int(row["seq"]), "prev": row["prev"], "hash": row["hash"], "body": row["body"]}
        for row in conn.execute(
            "SELECT seq, prev, hash, body FROM decision_receipts WHERE user_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (user_id, from_seq, to_seq),
        ).fetchall()
    ]
