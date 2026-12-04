"""The Trading Cup's tracker: every trade the registered wallets make on Injective's exchange.

It reads Injective's public indexer (no key, nothing signed), keeps a copy of each wallet's fills,
funding and account value in the market database (schema `cup`), and computes the cup's numbers
from that copy: trades, volume, CP per trade, and the result over each scored window
(docs/RUNBOOK.md 9p). Nothing is left out of a score for being a self-trade or a small order:
who was on the other side is recorded for information only.
"""
