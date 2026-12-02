"""A strategy manifest: everything that decides how a wallet's agent trades, as one JSON object.
Its SHA-256 is the strategy's fingerprint.

A manifest holds only values off the menus (`tuning.py`) and names of fixed parts, so two wallets
with the same fingerprint trade by the same rules, and anyone holding a manifest can replay it. It
names the network and market, the preset with the wallet's settings (which carry how often it
decides and its risk limits), the version of the rules, the fingerprint of the rule text the model
reads, and who has the last word over a rule's entry (`judge`: the engine's description of itself).

A run's first receipt holds its manifest in full, and each decision's receipt names the fingerprint
it was made under (`runs.py`, `receipts.py`). A decision whose fingerprint differs from its run's
was made after the operator changed the model or a limit mid-run.
"""
from __future__ import annotations

import hashlib
from typing import Any

from . import receipts
from .config import Settings
from .strategies import instructions

VERSION = 1
KIND = "halotrade.strategy"
# Raise this when a change to the rules, the features they read, sizing or exits would make the same
# market lead to a different order. Settings and the rule text are in the manifest already.
RULES = 1


def build(settings: Settings, preset_id: str, tuning: dict[str, Any], judge: dict[str, Any]) -> dict[str, Any]:
    """The manifest of `preset_id` with these settings, on this server. `tuning` is complete, as
    `tuning.normalize` and `tuning.resolve` return it."""
    return {
        "v": VERSION,
        "kind": KIND,
        "network": settings.network,
        "market": settings.market_ticker,
        "preset": preset_id,
        "settings": tuning,
        "rules": {"version": RULES, "text": hashlib.sha256(instructions(preset_id, tuning).encode()).hexdigest()},
        "judge": judge,
    }


def text(manifest: dict[str, Any]) -> str:
    """The exact characters the fingerprint is of. A run's first receipt holds these as one string,
    so a checker in any language hashes them as they are and never has to write the JSON again."""
    return receipts.encode(manifest)


def fingerprint(manifest: dict[str, Any]) -> str:
    return receipts.digest(text(manifest))
