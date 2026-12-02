"""The market database: a TimescaleDB store of what the market did, kept beside the trading state.

`migrate` lays out the tables, `collector` keeps them current, `backfill` fills in history, and
`quality` says whether each dataset is complete and fresh. The trading path never reads or writes it.
"""
