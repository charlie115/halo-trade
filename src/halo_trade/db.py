"""SQLite schema. One process writes (API plus watcher). All timestamps are ms."""
from __future__ import annotations

import sqlite3

from . import receipts

# `user_id` is NOT NULL and has no foreign key: a service-level lane books under `llm.SERVICE_USER_ID`.
_LLM_USAGE = """CREATE TABLE IF NOT EXISTS llm_usage (
  day_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  lane TEXT NOT NULL CHECK (lane IN ('decision','chat','research','reflect','analyst','studio','rounds')),
  calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day_id, user_id, lane)
);"""

_INFLOWS = """CREATE TABLE IF NOT EXISTS inflows (
  id TEXT PRIMARY KEY,  -- random, the page's handle on it
  eth_address TEXT NOT NULL,  -- the wallet on both chains, lowercase
  provider TEXT NOT NULL CHECK (provider IN ('circle','debridge','lifi')),
  source_chain INTEGER NOT NULL,
  source_token TEXT NOT NULL,
  amount_in TEXT NOT NULL,  -- base units of the source token
  expected_out TEXT NOT NULL,  -- base units of USDC on Injective, as quoted
  min_out TEXT NOT NULL,  -- the least that counts as this transfer arriving
  send_to TEXT NOT NULL,
  send_data_hash TEXT NOT NULL,  -- sha256 of the calldata, lowercase hex with 0x
  send_value TEXT NOT NULL,  -- wei
  provider_ref TEXT,  -- deBridge's order id
  source_tx TEXT UNIQUE,
  dest_tx TEXT UNIQUE,
  amount_out TEXT,  -- what arrived, read from Injective
  state TEXT NOT NULL CHECK (state IN ('quoted','sent','arriving','arrived','failed','check')),
  detail TEXT,  -- a code: why it failed or needs a person
  quote_expires_ms INTEGER NOT NULL,
  created_ms INTEGER NOT NULL,
  sent_ms INTEGER,
  arrived_ms INTEGER,
  checked_ms INTEGER,
  updated_ms INTEGER NOT NULL
);"""
_INFLOW_INDEXES = (
    "CREATE INDEX IF NOT EXISTS inflows_wallet ON inflows(eth_address, created_ms DESC)",
    "CREATE INDEX IF NOT EXISTS inflows_open ON inflows(state) WHERE state IN ('sent','arriving','check')",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  inj_address TEXT NOT NULL UNIQUE,
  eth_address TEXT NOT NULL,
  subaccount_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','revoked')),
  token_hash TEXT NOT NULL UNIQUE,
  grant_checked_ms INTEGER,
  created_ms INTEGER NOT NULL
);
-- One live challenge per (address, action). Spent by the matching /onboard call. `nonce` is public.
CREATE TABLE IF NOT EXISTS onboard_challenges (
  inj_address TEXT NOT NULL,
  action TEXT NOT NULL,
  nonce TEXT NOT NULL,
  issued_ms INTEGER NOT NULL,
  expires_ms INTEGER NOT NULL,
  PRIMARY KEY (inj_address, action)
);
-- A verified wallet session, sha256 only. Kept apart from challenges so /onboard/start cannot touch it.
-- The fees this server paid for an owner's own transaction (gas.py): one row per signature, for the
-- daily limits and the record of what it cost.
CREATE TABLE IF NOT EXISTS gas_paid (
  digest TEXT PRIMARY KEY,  -- the EIP-712 hash signed, 0x hex
  inj_address TEXT NOT NULL,
  kind TEXT NOT NULL,  -- deposit, withdraw, grant or revoke
  created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS gas_paid_wallet ON gas_paid(inj_address, created_ms);
CREATE TABLE IF NOT EXISTS onboard_sessions (
  inj_address TEXT PRIMARY KEY,
  session_hash TEXT NOT NULL,
  expires_ms INTEGER NOT NULL
);
-- Which wallet app each wallet signed in with, as the app says of itself (an extension, a wallet
-- app's own browser, or the name a wallet app gave over WalletConnect). For the Trading Cup's "Bitget
-- Wallet only" count: a record, not a proof, since any app can say anything.
CREATE TABLE IF NOT EXISTS wallet_apps (
  inj_address TEXT NOT NULL,
  app TEXT NOT NULL,
  first_ms INTEGER NOT NULL,
  last_ms INTEGER NOT NULL,
  sign_ins INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (inj_address, app)
);
-- The backtest lab's operators, signed in with a wallet on HALO_LAB_OPERATORS. Apart from
-- onboard_sessions: a lab session can do nothing for a wallet's agent, and none of those can open the lab.
CREATE TABLE IF NOT EXISTS lab_sessions (
  session_hash TEXT PRIMARY KEY,
  eth_address TEXT NOT NULL,
  expires_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  window_id INTEGER NOT NULL,
  mark TEXT NOT NULL,
  as_of_ms INTEGER NOT NULL,
  created_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  window_id INTEGER NOT NULL,
  observation_id TEXT NOT NULL,
  side TEXT NOT NULL,
  quantity TEXT NOT NULL,
  mark TEXT NOT NULL,
  stop_price TEXT NOT NULL,
  take_profit_price TEXT,
  stop_atr TEXT NOT NULL,
  take_profit_atr TEXT,
  reason TEXT NOT NULL DEFAULT '',
  expires_ms INTEGER NOT NULL,
  used_ms INTEGER,
  created_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  window_id INTEGER NOT NULL,
  ticket_id TEXT NOT NULL,
  side TEXT NOT NULL,
  quantity TEXT NOT NULL,
  stop_price TEXT NOT NULL,
  take_profit_price TEXT,
  stage TEXT NOT NULL,
  outcome TEXT,
  error_code TEXT,
  entry_price TEXT,
  result_json TEXT,
  created_ms INTEGER NOT NULL,
  updated_ms INTEGER NOT NULL,
  equity_before TEXT,
  UNIQUE (user_id, window_id)
);
CREATE TABLE IF NOT EXISTS txs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  intent_id INTEGER REFERENCES intents(id),
  purpose TEXT NOT NULL,
  signer TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  timeout_height INTEGER NOT NULL,
  tx_hash TEXT NOT NULL UNIQUE,
  tx_bytes BLOB NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('signed','sent','ok','failed','expired')),
  code INTEGER,
  raw_log TEXT,
  created_ms INTEGER NOT NULL,
  updated_ms INTEGER NOT NULL,
  height INTEGER
);
CREATE INDEX IF NOT EXISTS txs_open ON txs(status) WHERE status IN ('signed','sent');
-- Hard rule 6: a second open tx for one signing key cannot be persisted.
CREATE UNIQUE INDEX IF NOT EXISTS txs_one_open_per_signer ON txs(signer) WHERE status IN ('signed','sent');
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  intent_id INTEGER REFERENCES intents(id),
  side TEXT NOT NULL,
  quantity TEXT NOT NULL,
  entry_price TEXT NOT NULL,
  exit_price TEXT,
  pnl_usd TEXT,
  close_reason TEXT,
  opened_ms INTEGER NOT NULL,
  closed_ms INTEGER
);
CREATE TABLE IF NOT EXISTS equity_snapshots (
  user_id INTEGER NOT NULL REFERENCES users(id),
  ts_ms INTEGER NOT NULL,
  equity TEXT NOT NULL,
  flat INTEGER NOT NULL,
  balance TEXT,  -- equity without unrealized pnl; NULL means same as equity (flat)
  PRIMARY KEY (user_id, ts_ms)
);
CREATE TABLE IF NOT EXISTS user_risk_state (
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  day_id INTEGER NOT NULL,
  day_start_equity TEXT NOT NULL,
  peak_equity TEXT NOT NULL,
  cooldown_until_window INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER,
  window_id INTEGER,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  level TEXT NOT NULL,
  kind TEXT NOT NULL,
  user_id INTEGER,
  detail TEXT NOT NULL,
  dedupe_key TEXT UNIQUE,
  created_ms INTEGER NOT NULL,
  sent_ms INTEGER
);
CREATE TABLE IF NOT EXISTS system_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- One strategy per wallet. Whether it runs is users.status: 'active' runs, 'paused' does not.
CREATE TABLE IF NOT EXISTS strategies (
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  preset TEXT NOT NULL,
  next_run_ms INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL,
  last_mark TEXT,  -- the mark when the model last decided
  wake_reason TEXT,  -- why the next run was brought forward: first or price_move or near_stop
  last_wake_ms INTEGER,
  tuning TEXT  -- the wallet's own settings for the preset, as signed (tuning.py). NULL is the preset as designed
);
CREATE TABLE IF NOT EXISTS strategy_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  preset TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('active','stopped')),
  start_equity TEXT,
  end_equity TEXT,
  stop_reason TEXT,
  started_ms INTEGER NOT NULL,
  stopped_ms INTEGER,
  tuning TEXT  -- the settings this run started with
);
CREATE UNIQUE INDEX IF NOT EXISTS strategy_runs_one_active ON strategy_runs(user_id) WHERE status='active';
-- Strategies anyone can read and apply (strategy_pages.py). The id is of the preset and its rule
-- settings, so the same settings are one strategy whoever sends them, and the first to publish is its author.
CREATE TABLE IF NOT EXISTS shared_strategies (
  id TEXT PRIMARY KEY,
  preset TEXT NOT NULL,
  rules TEXT NOT NULL,  -- the rule settings as published (tuning.py without the limits), canonical JSON
  name TEXT NOT NULL,  -- the author's words, shown as plain text and never to a model
  description TEXT NOT NULL DEFAULT '',
  author_eth TEXT NOT NULL,  -- 0x address, lowercase
  parent_id TEXT,  -- the strategy it was made from; NULL when made from a preset
  published_ms INTEGER NOT NULL,
  retired_ms INTEGER,  -- its author took it down: the page and its record stay, it is not offered to apply
  hidden_ms INTEGER  -- the operator took it down (scripts/ops.py): gone from every list and page
);
CREATE INDEX IF NOT EXISTS shared_strategies_author ON shared_strategies(author_eth);
CREATE INDEX IF NOT EXISTS shared_strategies_parent ON shared_strategies(parent_id);
-- Making a strategy by talking (studio.py): each wallet's messages a day, and what people asked for
-- that the menus cannot do, so the next parts to build are chosen from it. No wallet is kept with a request.
CREATE TABLE IF NOT EXISTS studio_usage (
  day_id INTEGER NOT NULL,
  eth_address TEXT NOT NULL,
  messages INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day_id, eth_address)
);
CREATE TABLE IF NOT EXISTS studio_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  request TEXT NOT NULL,
  preset TEXT NOT NULL,
  created_ms INTEGER NOT NULL
);
-- The hosted agent's journal. `reason` is LLM text: the owner and the chat lane see it, the decision lane never does.
CREATE TABLE IF NOT EXISTS agent_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  window_id INTEGER NOT NULL,
  preset TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('hold','entered','closed','rejected','skipped','no_decision','unknown')),
  side TEXT,
  stop_atr TEXT,
  take_profit_atr TEXT,
  reason TEXT NOT NULL DEFAULT '',
  code TEXT,
  model TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  latency_ms INTEGER,
  created_ms INTEGER NOT NULL,
  trigger TEXT,  -- why this cycle ran: schedule or price_move or near_stop or first
  snapshot TEXT  -- JSON for the owner: numbers the model saw, what it chose, what the server did. Prompts get only closed-list conditions from it, through trade_cases.
);
CREATE INDEX IF NOT EXISTS agent_decisions_user ON agent_decisions(user_id, id DESC);
{llm_usage}
CREATE TABLE IF NOT EXISTS telegram_links (
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  chat_id TEXT NOT NULL UNIQUE,
  linked_ms INTEGER NOT NULL,
  display TEXT  -- @username or first name, plain text, shown on the dashboard
);
CREATE TABLE IF NOT EXISTS telegram_link_codes (
  code_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  expires_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  dedupe_key TEXT UNIQUE,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_ms INTEGER NOT NULL DEFAULT 0,
  created_ms INTEGER NOT NULL,
  sent_ms INTEGER,
  chat_id TEXT,  -- set only for a message to a chat that is not (or no longer) this wallet's link
  reply_markup TEXT,  -- JSON inline keyboard
  dropped_ms INTEGER
);
CREATE INDEX IF NOT EXISTS telegram_outbox_unsent ON telegram_outbox(next_try_ms) WHERE sent_ms IS NULL;
CREATE TABLE IF NOT EXISTS telegram_seen_updates (
  update_id INTEGER PRIMARY KEY,
  created_ms INTEGER NOT NULL
);
-- The market desk's latest read of each public source. About the market, shared by every wallet.
CREATE TABLE IF NOT EXISTS market_intel (
  market TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload TEXT NOT NULL,  -- JSON, written by the market desk. Headlines and the analyst summary reach the page, never a prompt
  as_of_ms INTEGER NOT NULL,
  PRIMARY KEY (market, kind)
);
-- One per closed trade, per wallet: the conditions at entry and the result. Nothing here crosses wallets.
CREATE TABLE IF NOT EXISTS trade_cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  trade_id INTEGER NOT NULL UNIQUE REFERENCES trades(id),
  preset TEXT,
  side TEXT NOT NULL,
  trend TEXT,
  volatility TEXT CHECK (volatility IN ('low','normal','high')),
  funding TEXT CHECK (funding IN ('positive','negative','flat')),
  bias TEXT,
  stop_atr TEXT,
  take_profit_atr TEXT,
  result_r REAL,  -- profit in units of the planned loss; NULL when the result is not known
  close_reason TEXT,
  opened_ms INTEGER NOT NULL,
  closed_ms INTEGER NOT NULL,
  reason TEXT NOT NULL DEFAULT '',  -- the decision's own words: the reflection call reads it, nothing else does
  lesson TEXT,
  reflect_state TEXT NOT NULL DEFAULT 'waiting' CHECK (reflect_state IN ('waiting','done','gave_up')),
  reflect_attempts INTEGER NOT NULL DEFAULT 0,
  reflect_tried_ms INTEGER
);
CREATE INDEX IF NOT EXISTS trade_cases_user ON trade_cases(user_id, closed_ms DESC);
CREATE INDEX IF NOT EXISTS trade_cases_waiting ON trade_cases(user_id, id) WHERE reflect_state='waiting';
-- Chat lane only. The decision lane must never read these two tables.
CREATE TABLE IF NOT EXISTS chat_memory (
  user_id INTEGER NOT NULL REFERENCES users(id),
  bucket TEXT NOT NULL CHECK (bucket IN ('user','notes')),
  content TEXT NOT NULL,
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY (user_id, bucket)
);
CREATE TABLE IF NOT EXISTS chat_turns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  role TEXT NOT NULL CHECK (role IN ('user','assistant')),
  content TEXT NOT NULL,
  created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_turns_user ON chat_turns(user_id, id DESC);
-- What the agent did, in its own words, for the dashboard's chat when HALO_CHAT_ACTS is on. Written by
-- the server from the trade's numbers, never by a model.
CREATE TABLE IF NOT EXISTS chat_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  content TEXT NOT NULL,
  created_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_events_user ON chat_events(user_id, id DESC);
-- USDC brought to Injective from another chain through this site (bridge.py): one row per try, from
-- the quote on. `send_*` is what the wallet was handed to sign, so a transaction reported for a row
-- can be checked against it. A row counts as arrived only after its receipt on Injective was read.
{inflows}
{inflow_indexes}
-- The agent's speech: characters sent to the voice service per UTC day (and, as 'hear:<day>', spoken questions), so the daily caps hold across restarts.
CREATE TABLE IF NOT EXISTS voice_usage (
  day TEXT PRIMARY KEY,  -- YYYY-MM-DD, UTC
  chars INTEGER NOT NULL DEFAULT 0
);
-- Hourly rounds (rounds.py, docs/ROUNDS.md). One row per hour that had a round; `id` is the hour
-- (UTC ms / 3,600,000). Mio takes the side the last closed hour moved, Lobi the other. Marks are
-- the market's mark price when picks closed and when closing began; the winner follows from them.
CREATE TABLE IF NOT EXISTS rounds (
  id INTEGER PRIMARY KEY,
  opened_ms INTEGER NOT NULL,
  mio_side TEXT NOT NULL CHECK (mio_side IN ('long','short')),
  basis_pct TEXT NOT NULL,  -- the last closed hour's move, in percent, that set Mio's side
  open_mark TEXT,
  pick_mark TEXT,
  close_mark TEXT,
  winner TEXT CHECK (winner IN ('mio','lobi','draw'))
);
-- A wallet that signed to take part. Picks need its token (sha256 kept), good for a day.
CREATE TABLE IF NOT EXISTS round_members (
  user_id INTEGER PRIMARY KEY REFERENCES users(id),
  joined_ms INTEGER NOT NULL,
  token_hash TEXT NOT NULL,
  token_expires_ms INTEGER NOT NULL,
  left_ms INTEGER
);
-- One pick per wallet per round, entered in the order picked. `status`: queued -> entering ->
-- entered -> closing -> closed, or missed (not reached in time), refused (an entry check said no:
-- `code`), not_filled (the entry did not fill or failed: `code`).
CREATE TABLE IF NOT EXISTS round_picks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  round_id INTEGER NOT NULL REFERENCES rounds(id),
  user_id INTEGER NOT NULL REFERENCES users(id),
  side TEXT NOT NULL CHECK (side IN ('long','short')),
  picked_ms INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  intent_id INTEGER REFERENCES intents(id),
  code TEXT,
  entered_ms INTEGER,
  close_sent_ms INTEGER,
  closed_ms INTEGER,
  UNIQUE (round_id, user_id)
);
CREATE INDEX IF NOT EXISTS round_picks_open ON round_picks(round_id, status);
-- What the characters say in a round (rounds.py "the debate"): the call at :00, a word at :20, :30
-- and :40, and the result at :50. Written by the server: the model's words after the checks in
-- `rounds.accept_lines`, or fixed lines. `seq` orders a slot's lines; both languages are kept.
CREATE TABLE IF NOT EXISTS round_lines (
  round_id INTEGER NOT NULL REFERENCES rounds(id),
  slot TEXT NOT NULL CHECK (slot IN ('open','m20','m30','m40','close')),
  seq INTEGER NOT NULL,
  speaker TEXT NOT NULL CHECK (speaker IN ('mio','lobi')),
  text_en TEXT NOT NULL,
  text_ko TEXT NOT NULL,
  emotion TEXT NOT NULL DEFAULT 'neutral',
  source TEXT NOT NULL CHECK (source IN ('ai','fixed')),
  created_ms INTEGER NOT NULL,
  PRIMARY KEY (round_id, slot, seq)
);
""".replace("{llm_usage}", _LLM_USAGE).replace("{inflows}", _INFLOWS).replace("{inflow_indexes}", ";\n".join(_INFLOW_INDEXES) + ";")

# Columns added after a table first shipped, for databases created before them.
_ADDED_COLUMNS = (
    ("equity_snapshots", "balance", "TEXT"),
    ("telegram_links", "display", "TEXT"),
    ("telegram_outbox", "chat_id", "TEXT"),
    ("telegram_outbox", "reply_markup", "TEXT"),
    ("telegram_outbox", "dropped_ms", "INTEGER"),
    ("agent_decisions", "snapshot", "TEXT"),
    ("agent_decisions", "trigger", "TEXT"),
    ("strategies", "last_mark", "TEXT"),
    ("strategies", "wake_reason", "TEXT"),
    ("strategies", "last_wake_ms", "INTEGER"),
    ("strategies", "tuning", "TEXT"),
    ("strategy_runs", "tuning", "TEXT"),
    ("txs", "memo", "TEXT"),  # the receipt hash it carried (`receipts.MEMO_PREFIX`), if any
    ("txs", "receipt_seq", "INTEGER"),  # the receipt that memo named: it and all before it are sealed once the tx lands
    ("strategy_runs", "fingerprint", "TEXT"),  # of the manifest the run started under (manifest.py); NULL on a run from before it
    ("users", "record_public_ms", "INTEGER"),  # when the owner let anyone read this wallet's record (public_record.py); NULL is private
    ("intents", "receipt_hash", "TEXT"),  # the receipt of the decision that asked for this entry; its orders carry it (receipts.order_cid)
    ("rounds", "call_source", "TEXT"),  # 'ai' when the model made Mio's call, 'rule' when the last hour's move did
    ("rounds", "confidence", "INTEGER"),  # Mio's own 1-5 on an 'ai' call
)


def _widen_llm_lanes(conn: sqlite3.Connection) -> None:
    """SQLite cannot change a CHECK, so a table from before these lanes is rebuilt with its rows."""
    table = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='llm_usage'").fetchone()
    if "'rounds'" in table["sql"]:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE llm_usage RENAME TO llm_usage_before_lanes")
        conn.execute(_LLM_USAGE)
        conn.execute("INSERT INTO llm_usage SELECT day_id, user_id, lane, calls, input_tokens, output_tokens FROM llm_usage_before_lanes")
        conn.execute("DROP TABLE llm_usage_before_lanes")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _widen_inflow_providers(conn: sqlite3.Connection) -> None:
    """A table from before LI.FI's route refuses its name, so it is rebuilt with its rows. Its indexes
    go with the old table and are made again."""
    table = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='inflows'").fetchone()
    if "'lifi'" in table["sql"]:
        return
    columns = ", ".join(row["name"] for row in conn.execute("PRAGMA table_info(inflows)"))
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("ALTER TABLE inflows RENAME TO inflows_before_lifi")
        conn.execute(_INFLOWS)
        conn.execute(f"INSERT INTO inflows ({columns}) SELECT {columns} FROM inflows_before_lifi")
        conn.execute("DROP TABLE inflows_before_lifi")
        for index in _INFLOW_INDEXES:
            conn.execute(index)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    conn.executescript(receipts.SCHEMA)
    receipts.migrate(conn)
    _widen_llm_lanes(conn)
    _widen_inflow_providers(conn)
    for table, column, kind in _ADDED_COLUMNS:
        if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    return conn
