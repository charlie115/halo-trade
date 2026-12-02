"""Decision receipts: every decision is fixed in a hash chain when its row is first written, the table
refuses any change, and every transaction signed for a wallet carries that wallet's newest hash in its
memo, so the decision is sealed on chain before its outcome. The decisions themselves come from the
engine: those cases are in tests/test_receipts_engine.py."""
from __future__ import annotations

from halo_trade import receipts


def chain_of(env, user):
    return env.ctx.db.execute("SELECT * FROM decision_receipts WHERE user_id=? ORDER BY seq", (user.id,)).fetchall()


def test_odd_values_are_written_plainly_and_hash_the_same_everywhere():
    from decimal import Decimal

    body = receipts.encode({"b": 1.5, "a": float("nan"), "c": Decimal("2.50"), "d": "é"})
    assert body == '{"a":null,"b":1.5,"c":"2.50","d":"\\u00e9"}'
    assert receipts.parse_memo("halo:r1:" + "a" * 64) == "a" * 64
    assert receipts.parse_memo("halo:r1:" + "A" * 64) is None and receipts.parse_memo("other") is None
