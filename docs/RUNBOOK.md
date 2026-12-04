# halo-trade runbook

Operating procedure for a testnet or mainnet deployment. `docs/SPEC.md` is the specification.

**Everything real-money is a human action.** No script, agent or automation in this repository
may fund the mainnet grantee, set `HALO_ALLOW_MAINNET`, sign a mainnet grant or deposit, or deploy
to mainnet. Code and agents stop at testnet. Testnet transactions are the human operator's choice
too: the scripts below only run when someone runs them.

All commands use the explicit project and file: `docker compose -p halo-trade -f compose.yaml ...`.
Below, `DC` stands for that prefix. Never use plain `docker compose up`, and never prune. With the
market database (section 9d), `DC` is
`docker compose -p halo-trade --env-file .env --env-file .env.marketdb -f compose.yaml -f compose.deploy.yaml -f compose.db.yaml`
for every command, the server's too: without `compose.db.yaml` the server leaves the database's
network and its backtests read Binance's API.

## 1. Settings that must be set

Set these in `.env`, next to `compose.yaml` (see `.env.example` for every variable and default).

| Variable | Value for a real deployment |
|---|---|
| `HALO_CHAIN_BACKEND` | `injective` (the default `mock` is not a chain) |
| `HALO_NETWORK` | `testnet` or `mainnet` |
| `HALO_PUBLIC_BASE_URL` | `https://your.domain`: scheme, host and optional port only, no path. It goes into the wallet sign-in message |
| `HALO_GRANTEE_KEY_PATH` | Path to the key file inside the container, for example `/data/grantee.key` (section 4) |
| `HALO_TRUSTED_PROXY` | Your reverse proxy's address as the app sees it (section 2) |
| `HALO_ALERT_WEBHOOK` | URL that receives alerts as JSON. Empty is allowed |
| `HALO_ALERT_TELEGRAM_CHAT` | The Telegram chat that receives alerts in plain words, through the service's bot (needs `HALO_TELEGRAM_BOT_TOKEN`). Its number is what the bot answers to `/chatid` in that chat. With this and the webhook both empty, only the database and the log have the alerts |
| `HALO_MARKET_TICKER` | Default `BTC/USDC PERP` |
| `HALO_LLM_API_KEY`, `HALO_LLM_MODEL` | The model for every lane. Empty means the agent cannot start. Do not set OpenRouter `order` or `require_parameters` |
| `HALO_DESK_ENABLED` | `1` runs the market desk, `0` turns it off (default on). See section 9 |
| `HALO_ARCHIVE_DIR` | Where market history is kept for backtests. Compose sets `/archive` on its own volume; empty records nothing. See section 9b |
| `HALO_TELEGRAM_BOT_TOKEN`, `HALO_TELEGRAM_BOT_USERNAME`, `HALO_TELEGRAM_WEBHOOK_SECRET` | One bot for the whole service. Users connect from the page. Register the webhook with `scripts/telegram_setup.py` |
| `HALO_ALLOW_MAINNET` | Mainnet only, exactly `yes-real-money`. Set by a human |

The lane budgets (`HALO_RESEARCH_*`, `HALO_REFLECT_*`, `HALO_ANALYST_DAILY_CALLS`) have safe defaults. Setting a research or reflection budget to 0 turns that lane off without stopping the agent.

Also check the risk limits in `config.py` / `.env.example` (`HALO_RISK_PER_TRADE`,
`HALO_MIN_DEPOSIT_USD`, `HALO_MAX_DEPOSIT_USD`, `HALO_MAX_USERS`, and the rest). `HALO_DB_PATH` is
fixed to `/data/halo.sqlite` by compose. On testnet the chart API has almost no candles, so set
`HALO_CANDLE_NETWORK=mainnet` there (read-only).

Set `HALO_CANDLE_SOURCE=binance` on any deployment that should keep deciding through quiet hours.
The on-chain BTC market can go more than two hours without a trade, and then the features stop with
`MARKET_UNAVAILABLE`. With this set, analysis candles come from Binance BTCUSDT and the chart API is
the fallback. Orders and risk checks still read the chain.

The server refuses to start (`src/halo_trade/startup.py`) when:

- `HALO_PUBLIC_BASE_URL` is not `scheme://host[:port]`, or not https on a host other than localhost
- `HALO_TRUSTED_PROXY` is invalid, contains `*`, or is a /0
- `FORWARDED_ALLOW_IPS` contains `*`
- `HALO_DESK_ENABLED` is not `0` or `1`, or an LLM lane budget is negative or absurdly large
- on `HALO_NETWORK=mainnet`: the backend is not `injective`, the URL is not https, `HALO_GRANTEE_KEY_PATH` is empty, or `HALO_ALLOW_MAINNET` is not `yes-real-money`

The `injective` backend also refuses an empty `HALO_GRANTEE_KEY_PATH` on any network, and a key file that group or others can read. An empty
`HALO_ALERT_WEBHOOK` and `HALO_ALERT_TELEGRAM_CHAT` both empty is only a warning.

## 2. HTTPS and `HALO_TRUSTED_PROXY`

Compose publishes the service on `127.0.0.1:18080` only. Terminate TLS in a reverse proxy on the
same host and forward `https://your.domain` to that port. The app enforces https through
`HALO_PUBLIC_BASE_URL` and sends HSTS when it is https.

Per-client limits (`/onboard/start`, setup-code failures) use the socket peer unless
`HALO_TRUSTED_PROXY` names the proxy. Set it to the address the app sees as the peer, which behind
the published port is usually the Docker bridge gateway of the `halo-trade_default` network (check
with `docker network inspect halo-trade_default`), and make the proxy append to `X-Forwarded-For`. Without
it every client shares one limit bucket. `X-Forwarded-For` is honoured only from addresses listed
here, and the app runs uvicorn with `--no-proxy-headers` so nothing else can trust it.

## 3. Pin the grantee and market in the web bundle

The page refuses a server response whose grantee or market differs from what was compiled in, and
on mainnet it refuses to run with nothing compiled in. The values are Docker build args, read from
`.env` when compose builds:

```
HALO_EXPECTED_GRANTEE_TESTNET=inj1...        HALO_EXPECTED_MARKET_ID_TESTNET=0x...
HALO_EXPECTED_GRANTEE_MAINNET=inj1...        HALO_EXPECTED_MARKET_ID_MAINNET=0x...
```

Set the grantee address from section 4 and the market id your network's market has (`/onboard/config`
reports it; check it against an independent source such as the Injective explorer before pinning).
A changed pin takes effect only after `DC up -d --build server`.

## 4. The grantee key

Generate it inside the container, so it is never on the host, in a shell history or in an image:

```bash
DC build server
DC run --rm --no-deps -T server python - <<'PY'
import os
from pyinjective.wallet import PrivateKey
key = PrivateKey.generate()[1]
fd = os.open("/data/grantee.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as handle:
    handle.write(key.to_hex())
print(key.to_public_key().to_address().to_acc_bech32())
PY
```

It prints the grantee address. Set `HALO_GRANTEE_KEY_PATH=/data/grantee.key`. The key stays on the
`halo-data` volume, mode 600, owned by the `app` user. Keep one encrypted copy offline, by hand.
Never put it in the repo, an image, a chat or a log.

This key can place and cancel orders in every subaccount that granted it, until those grants
expire (at most 30 days) or are revoked. It cannot withdraw. If it is lost or exposed: pause
(section 7), generate a new key, change the pinned build arg, rebuild, and have every user sign a
new grant. The old key must also be removed from each user's grants by the user, or expire.

**Gas.** The grantee pays for every order and cancel. Send INJ to its address: from the testnet
faucet on testnet, from a wallet a human controls on mainnet. One transaction costs under 0.0003
INJ. New entries stop below `HALO_GRANTEE_MIN_INJ` (default 0.05), and `grantee_low_gas` fires, but
closes keep running as long as the balance can pay. Keep at least 10 times that floor.

Deploy with `DC up -d --build server`, then check `https://your.domain/v1/health` shows `ok` and a
small `heartbeat_age_ms`.

## 5. Testnet scripts

Testnet only. Both scripts refuse anything else, and check the node's chain id as well. They use
their own wallets (`data/testnet_wallets.json`, mode 600, gitignored, never printed, never baked
into an image), not the server's grantee key. Build the test image first:
`DC --profile test build test`.

```bash
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/app" halo-trade-test:latest \
    python scripts/testnet_setup.py [--market-ticker "BTC/USDC PERP"] [--small] [--check | --share-inj]
```

Creates the wallets on the first run, prints what each still needs (exit 2 until funded from the
testnet faucet: at least 0.5 INJ each, 50 USDC on the trader, 300 on the maker), then issues the
grants and deposits (exit 0 when ready). Re-running is safe.

Without `--check` or `--share-inj` this command transacts as soon as the wallets are funded.

- `--check` only reads: balances, what is still missing, whether the grants are there, what setup
  would deposit. It sends nothing, so run it first.
- `--small` lowers the floor to what the faucets hand out in one request: 0.01 INJ on each wallet
  and 18 USDC on the trader and on the maker. That pays for `testnet_cases.py --small`, one v1
  round trip at the smallest order size (0.0001 BTC). It holds up to a BTC price of about 119,000.
- `--share-inj` is for when the INJ faucet serves one wallet and refuses the rest. The wallet
  holding the most INJ sends an equal share to each wallet short of it, in one transaction, and
  the script stops there, before any grant or deposit.

Where the funds come from: INJ from <https://testnet.faucet.injective.network/> to the `inj1…`
addresses the script prints; test USDC from <https://faucet.circle.com/> (Injective Testnet), 20 a
request for each address every two hours, sent to the same wallet's `0x…` address. It arrives as
the wallet's balance of the market's quote denom, which `--check` shows.

The trader wallet gets the production grant list plus one named extra,
`TESTNET_ONLY_LIMIT_ORDER_GRANT`, because cases b, c and d rest limit orders through the grant. The
service's own check calls that wallet `unexpected_grant`, so **the trader test wallet cannot be
onboarded through the service**. Use a separate, fresh wallet for the flow in section 6. The
scripts use `grant_problems`, which accepts only that extra and fails on anything else.

```bash
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/app" halo-trade-test:latest \
    python scripts/testnet_cases.py [--cases a,b,c,d,e,v1] [--small] [--dry-run]
```

`--small` runs v1 alone, one lot against one lot of house orders, and refuses any other case.
Before the cases the script prints the book and what v1 would place.

The maker's house orders aim 0.1% either side of mark. When a stranger's order sits in the way
(on 2026-11-10 a bid rested about 1% above mark) they move one tick inside the book, so the trader
only ever fills against the maker. With no price left between the strangers, or only beyond the 3%
the trader's market orders accept, the case reports BLOCKED and places nothing.

`--dry-run` signs every case with placeholder account numbers and asks the node to simulate it;
nothing is broadcast. Without it, funded wallets send real testnet transactions. Exit 0 all PASS,
1 any case not PASS, 2 stopped before running (no funds or no grant). Case e needs an oracle that
moves and may report BLOCKED, which counts as not PASS: record it. Case v1 is the on-chain proof
that the market grant covers the conditional stop.

## 6. The gate before inviting users

All of these on the exact commit being deployed, recorded by a human:

1. `docker compose -p halo-trade -f compose.yaml --profile test run --rm --build test` passes.
2. Web `npm test` and the Playwright run pass at 1280 and 390 px.
3. A real LLM drives the decision and chat lanes on the mock chain without malformed replies.
4. On funded testnet wallets, `scripts/testnet_cases.py` reports PASS for a, b, c, d and v1 (e PASS or BLOCKED and recorded).
5. A testnet deployment with `HALO_CHAIN_BACKEND=injective`, the pinned grantee and market, and
   HTTPS: one operator with a fresh wallet (not the test trader wallet) walks the whole page, deposits at least
   the minimum, signs the grant, starts the agent, and a cycle opens a position with a live stop visible on
   the explorer. Then Close position closes it. Stop, start, Telegram connect and disconnect, revoke
   and the on-chain "remove the grant" step also work.
6. Force one alert on the testnet deployment (for example set `HALO_GRANTEE_MIN_INJ` above the
   grantee's balance so `grantee_low_gas` fires, then restore it) and confirm it reaches the webhook.
7. For mainnet: a human sets the mainnet pins and `HALO_ALLOW_MAINNET=yes-real-money`, funds the
   grantee, and does the first deposit, grant and trade from their own wallet with the minimum
   deposit. Only then invite anyone.

## 7. Operating: `scripts/ops.py`

The image does not ship scripts, so feed it over stdin (standard library only):

```bash
DC exec -T server python - status < scripts/ops.py            # kill_switch=on|off
DC exec -T server python - pause < scripts/ops.py             # no new entries for anyone
DC exec -T server python - resume < scripts/ops.py
DC exec -T server python - reset-risk USER_ID < scripts/ops.py
DC exec -T server python - hide-strategy STRATEGY_ID < scripts/ops.py   # off every list, its page gone
DC exec -T server python - show-strategy STRATEGY_ID < scripts/ops.py
```

`pause` blocks new entries for every user and needs no restart. Closes, stops, the watcher and
flattens keep working. `reset-risk` sets a user's day-start and peak equity to their last equity
snapshot, for a user stuck at a daily-loss or drawdown limit after a transfer the watcher could not
classify. A user can pause or revoke themselves from the page.
`hide-strategy` takes down a published strategy whose name or description breaks the rules; a copy of
its rules cannot be published again while it is hidden.

Alerts: every alert is stored in the `alerts` table, logged as `alert level=... kind=...`
(`DC logs server`), and sent on the watcher's next tick to each receiver that is set:
`HALO_ALERT_WEBHOOK` gets the row as JSON, and `HALO_ALERT_TELEGRAM_CHAT` gets it in plain Korean
through the service's bot (what happened, the codes, the time in KST and UTC, what to do). Only a
critical alert makes the phone ring. A row is marked sent (`sent_ms`) once every receiver took it;
a refusal ends that round and the next tick tries again, so a receiver that took it already may get
it twice. Rows that waited more than a day go as one summary with their count by kind. The watchdog
sends its own `watcher_stale` alert, since a stuck watcher sends nothing.

To set up the Telegram chat: send `/chatid` to the bot in a private chat (any chat may ask; it
answers "This chat's number is N." and changes nothing), put `HALO_ALERT_TELEGRAM_CHAT=N` in `.env`,
and recreate the server. The first tick then sends whatever was stored and never sent.

## 8. What each alert means

| Kind | Meaning | What to do |
|---|---|---|
| `stop_missing` (critical) | A position had no live stop covering its whole size for more than `HALO_STOP_GRACE_BLOCKS`, a position has no intent (`orphan_position`, it gets flattened), or a position is past its stop's trigger (`trigger_breached`, it gets closed), or the stop step threw an error. The watcher is already replacing the stop or closing | Check the user's position on the explorer. If it repeats, `pause`, then check chain access and gas. If the position remains open and unprotected, the user's own wallet can close it |
| `flatten` (critical) | The stop could not be placed, so the position was closed with a reduce-only market order. The submit returned `STOP_FAILED_FLATTENED` | Read `txs.raw_log` for the stop's failure and the `intents` row. Repeats mean something structural: `pause` |
| `tx_unknown` (critical) | A signed tx is unresolved after 2 minutes. No new tx can be signed for any user while it is open | Check the node and chain status. Never re-send by hand: the same bytes are retried and it resolves at `timeout_height`. Fix node access, or wait |
| `watcher_stale` (critical) | The watcher heartbeat is older than 60 s. Nothing is reconciling or protecting positions | `DC logs server`, then `DC restart server`. Then check open intents |
| `grant_lost` (critical) | A user's on-chain grant no longer passes the check: expired, revoked on chain, or an extra grant exists. New entries get `GRANT_MISSING` and the service's retries back off | Ask the user to renew on the page. A stop already on chain stays there. Repeats daily until fixed |
| `grantee_low_gas` (critical) | The grantee's INJ balance is under `HALO_GRANTEE_MIN_INJ`. New entries get `GRANTEE_LOW_GAS` | Fund the grantee (a human on mainnet). Closes are not blocked but need gas to land |
| `close_failed` (critical) | A user's close used its 3 attempts in the minute without landing. The stop stays on chain | Check the book depth and `txs.raw_log`. The next `/v1/close` after the minute retries |
| `take_failed` (warning) | The take-profit order was not placed. The position still has its stop | Nothing urgent. The position runs on its stop and the agent can close it |
| `archive_disk_low` (warning) | The market archive's disk has less free space than `HALO_ARCHIVE_MIN_FREE_MB`. Recording is paused; trading is not affected | Free space or move the archive volume. Recording resumes on its own with 25% room over the floor. The gap shows in the heartbeat rows |
| `chain_stream_down` (warning) | The chain stream (9m) has not delivered a block for 10 minutes while there are wallets to watch. Nothing is missed: every account read is a fresh one again, as before the stream | Check `DC logs --tail 50 server` for `chain stream`, and the stream endpoint (`HALO_CHAIN_STREAM_GRPC`, or the network's public one). Reads are higher meanwhile and can meet `HALO_CHAIN_RPS`. `HALO_CHAIN_STREAM=0` turns it off |
| `inflow_check` (warning) | A transfer of USDC from another chain (9n) took too long, the route reported an error, or the route says it arrived and Injective does not show the full amount at the wallet. We never held the money: it is with the wallet or the route | Follow 9n "A transfer that needs a look". The row is still looked up for 48 hours and counts by itself if it lands |
| `inflow_unseen` (warning) | A transfer the page reported (9n) was not on its source chain after 30 minutes, and no replacement (the same call sped up in the wallet) was found. Recorded as `failed` / `SOURCE_NOT_FOUND` | Usually the wallet dropped it and nothing moved. Open the wallet's address on the source chain's explorer around that time: a transaction to the route's contract means the money moved, so follow 9n "A transfer that needs a look" with that hash |
| `bridge_lifi_limited` (warning) | LI.FI refused a quote for being asked too often (9n). Its routes (the quick way, Arbitrum USDT, ETH) answer "try again in a few minutes" for 10 minutes; Circle and deBridge go on | `key=no`: get a free key at portal.li.fi and set `HALO_BRIDGE_LIFI_KEY`. `key=yes`: look at LI.FI's status page; it passes by itself |
| `app_backup_stale` (warning) | The newest copy of the app database is over 3 hours old, or none exists 3 hours after the server started. Trading is not affected | `DC logs --tail 20 app-backup`. If it is not running, `DC up -d --no-build --no-deps app-backup`. Check the host's free disk space (9l) |

## 9. Market desk

The market desk is part of the decision engine. With the engine present, the server reads public
market data and news feeds on one loop, as plain outbound GETs to hosts that are fixed in the
engine's code. Allow them if the host filters outbound traffic; the list is kept with the engine.

A source that fails logs `market feed ... failed` and its value expires to null on its own. The
agent keeps deciding without it. Any of these hosts blocking the server is therefore a quiet
degradation, not an outage: watch the log and the Market panel. To turn the whole thing off, set
`HALO_DESK_ENABLED=0` and restart the server; the panel disappears and every desk value reads as
null. The analyst and reflection calls stop on the kill switch; the feeds themselves keep reading.

## 9b. Market archive

With `HALO_ARCHIVE_DIR` set, the server keeps market history that cannot be fetched again later,
for backtests. It is read-only and sends nothing anywhere. It writes one JSON line per value to one
file per kind and UTC day, on the `halo-archive` volume, apart from the live database:

| Folder | What | How often |
|---|---|---|
| `book-mainnet` | Injective's book for the market's ticker on mainnet: mark, best prices, top 10 levels a side, depth within 0.1%, 0.5% and 1% of the mark, funding rate, block height | `HALO_ARCHIVE_BOOK_S`, default 5 s (never under 2 s) |
| `intel-<kind>` | Each change of a market desk value: funding and open interest by venue, long/short, volatility, fear and greed, the overall market, headlines, the analyst's brief, the Fed calendar | When the value changes |
| `heartbeat` | Books written, book reads that failed, rows written | Every minute |

Every row has `event_ms` (the time the value is about) and `seen_ms` (when this server knew it). A
backtest deciding at time T reads only rows with `seen_ms <= T`. Candles are not recorded: they can
be fetched again for years.

After a UTC day ends, its files are gzipped once and listed in `manifest.jsonl` with the row count
and sha256; they are never rewritten. Query them in place, for example with DuckDB:
`SELECT * FROM read_json_auto('/archive/book-mainnet/*.jsonl.gz')`. Expect up to about 15 MB a day
unpacked and 4 MB packed at the default rate (estimated from real rows), about 0.1 GB a month. Back the volume up off the host with the database.

## 9c. Backtest

`POST /onboard/backtest` replays a preset's rules with given settings over the last 7, 30 or 90
days, for the strategy step and the dashboard. Rules only: every entry the rules allow is taken and
the model is left out. It reuses the live features, rules, sizing and entry checks
(`src/halo_trade/backtest.py`). It is public, names no wallet, and is limited to 6 a minute per
client and one replay at a time; answers are cached for 10 minutes per settings, period and size.

It reads Binance BTCUSDT futures candles and settled funding (`fapi.binance.com`, `klines` and
`fundingRate`), so allow that host if outbound traffic is filtered; without it the endpoint answers
`503 BACKTEST_UNAVAILABLE` and nothing else is affected. Past Fed meetings come from the desk's
calendar record. The news-based event risk check has no past record and is skipped, which the
answer says.

With the market database (9d) and `HALO_MARKETDB_READ_URL` set, a replay reads it instead: the same
Binance bars, plus every 1-minute bar (a 15-minute bar that reaches a stop or a take-profit is
walked minute by minute, so the one reached first counts), the Fed calendar since 2021, and costs
measured on the recorded Injective mainnet book over the week before the end of the test (median
spread, and the cost of each order's size from the top 10 levels; at least 60 snapshots, else the
assumed costs). A database that is unreachable, has a gap, or lacks the last minute before the end
is not used: the replay reads Binance's API as above and the log says why. Every answer has
`data.source` and `data.version`, a hash of the bars, funding, calendar and costs it read: the
same version and settings give the same replay.

R in an answer is measured against what a fill at the stop would lose, both fees in (a stop is about
-1R). The size itself is budgeted on the worst case (entry at the collar, the stop at its worst fill),
so a position usually risks about 40% of `risk.per_trade` in practice. When the live drawdown limit
stops the account, `summary.stopped_ms` says when, and the page says nothing after it was tested.

For research, `backtest.run` also takes `market=` (from `backtest.prepare(history)`: the hourly
features and 4-hour frames are worked out once for every setting replayed on that history),
`restart="month"|"quarter"` (each period starts again from the same size; `segments` has each one),
`offset_minutes=1..14` (every decision that much later, priced from its minute; needs the minutes)
and `log=True` (every decision: what the rules saw and what was done). The public endpoint uses
none of them but `market`.

## 9d. Market database

A TimescaleDB (Postgres 17) database for market history, apart from the trading state, which stays
in SQLite. It is defined in `compose.db.yaml` and always used together with the usual files:

```bash
F="-p halo-trade --env-file .env --env-file .env.marketdb -f compose.yaml -f compose.deploy.yaml -f compose.db.yaml"
docker compose $F up -d db db-backup collector          # never --remove-orphans
docker compose $F --profile admin run --rm marketdb-admin migrate
docker compose $F --profile admin run --rm marketdb-admin backfill    # since 2019-09-08; add --binance-csv FILE to skip most downloads (8 min then)
docker compose $F --profile admin run --rm marketdb-admin backfill --ticker "ETH/USDC PERP" --since 2019-11-27 --only binance,funding,injective
docker compose $F --profile admin run --rm marketdb-admin backfill --since 2026-05-01 --only funding    # Injective's hourly funding from its start (also with --ticker "ETH/USDC PERP")
docker compose $F --profile admin run --rm marketdb-admin status
docker compose $F --profile admin run --rm marketdb-admin quality
```

Set the three `HALO_MARKETDB_*_PASSWORD` values in `.env.marketdb` first (mode 600; see
`.env.example`), not in `.env`: the server reads all of `.env` into its environment. The database
and its backup are on the internal network `marketdb` only, with no port on the host and no way
out; the collector and `marketdb-admin` are on it and on the default network (for the sources).
The server is on it with `HALO_MARKETDB_READ_URL` (the read-only role) and nothing else.
The collector runs the server's image (`halo-trade-server:latest`): after a server build, also
`up -d collector`, or it keeps the older code. A new migration file needs `migrate` before that.

| Service | What it does |
|---|---|
| `db` | The database, volume `halo-db`. 4 CPUs and 6 GB at most. |
| `collector` | Every minute, the Binance and Injective 1-minute candles since its newest row; every 10 minutes, Binance, Bybit and OKX funding; every 15 s, new lines of the recorder's files (read-only); every 6 h, the Fed calendar; every 15 min, the quality checks. A stop of any length is filled in on the next pass. Every 10 minutes too, Injective's own hourly funding for each market (venue `injective`, symbol the ticker, e.g. `BTC/USDC PERP`; a first pass reaches 30 days back, `backfill --only funding --since DATE` the rest, with Binance's, Bybit's and OKX's from the same date). Candles and funding are read for `HALO_MARKET_TICKER` and for `HALO_MARKETDB_EXTRA_TICKERS` (comma-separated; default `ETH/USDC PERP`), each market apart: one failing is counted as `<job>:<symbol>` in the heartbeat and the others still run. The recorder's book, the Fed calendar and the quality checks are the main market's only. |
| `db-backup` | Daily at 02:30 UTC, `pg_dump` to volume `halo-db-backup`, checked with `pg_restore --list` before it counts; keeps 7 daily and 4 Sunday dumps. `last.json` there says when the last one finished. |
| `marketdb-admin` | One-off commands: `migrate`, `backfill`, `quality`, `status`. Not started by `up`. |

Tables (schema `market`): `candles_1m` (Binance BTCUSDT futures since 2019-09 and ETHUSDT since
2019-11, Injective mainnet's own bars), `funding` (by venue), `book_snapshots` (the recorder's book), `metrics` (desk numbers by
time), `intel` (each desk value as recorded), `events` (Fed decisions). `candles_15m`, `_1h`, `_4h`
and `_1d` are built from the minutes and kept current by the database. Every row that the service
saw live has `seen_at` = when it knew; a backfilled row is marked `backfill` and seen at its close
(or settlement) plus 2 s. A backtest deciding at T reads `seen_at <= T`.

Roles: `halo_owner` (migrations, backfill), `halo_collector` (inserts and updates, cannot delete or
drop anything), `halo_reader` (reads only; for backtests and analysis). Migrations are the files in
`src/halo_trade/marketdb/migrations`, applied once each; an applied file is never edited.

Schema `ops` has the bookkeeping: `quality` (each check, per dataset: `ok`, `warn` or `bad`),
`alerts` (a bad check, once per dataset per hour), `heartbeat` (the collector's last pass and its
failure counts), `archive_offsets` (how far each recorder file has been read).

**Restore** (into an empty database; TimescaleDB needs its two calls around the restore):

```bash
docker compose $F stop collector
docker compose $F exec db psql -U halo_owner -d postgres -c 'CREATE DATABASE halo_restore'
docker compose $F exec db psql -U halo_owner -d halo_restore -c 'CREATE EXTENSION IF NOT EXISTS timescaledb' -c 'SELECT timescaledb_pre_restore()'
docker compose $F run --rm --no-deps --entrypoint pg_restore db-backup -h db -d halo_restore /home/postgres/pgdata/backup/<file>.dump
docker compose $F exec db psql -U halo_owner -d halo_restore -c 'SELECT timescaledb_post_restore()'
```

Check `status` against it, then swap names (`ALTER DATABASE ... RENAME`) with the collector stopped.
The dumps are on the same host as the database: copy `halo-db-backup` off the host as well.

## 9e. Backtest lab

Studies of a preset's rules over the market database, run by the `lab` service apart from the
trading server (`src/halo_trade/lab/`). It is on the database's network only, connects as
`halo_lab` (reads market data, writes only the `lab` schema), and uses at most 12 CPUs and 8 GB with
`HALO_LAB_WORKERS` processes (default 10).

Set up once: add `HALO_MARKETDB_LAB_PASSWORD` to `.env.marketdb`, run `migrate` (it adds the `lab`
schema and the role), then `docker compose $F up -d lab`. After a server image build, `up -d lab`
too: it runs the same image.

```bash
docker compose $F exec lab python -m halo_trade.lab submit '{"kind": "robustness", "preset": "trend", "days": 2600}'
docker compose $F exec lab python -m halo_trade.lab list
docker compose $F exec lab python -m halo_trade.lab show 1          # the checks; --full for everything
docker compose $F exec lab python -m halo_trade.lab cancel 1
docker compose $F exec lab python -m halo_trade.lab run '{"kind": "sweep", "preset": "steady", "days": 365}'   # here, nothing saved
```

A study tests a live preset, or with `"rule"` a research rule the live service does not trade: today
`{"name": "breakout", "entry_days": 20, "exit_days": 10, "direction": "long", "stop_atr": 3.0}`
(`lab/trend.py`, the daily breakout of the shadow book). A rule study runs with the trend preset's
interval (four hours by default), risk and limits; its grid takes `rule.entry_days`,
`rule.exit_days`, `rule.direction` and `rule.stop_atr` (default: 4 × 3 × 2 points), it does not
restart by default, and its random entries take the rule's stop and are held as long as one of the
rule's own trades, drawn at random. `"symbol": "ETH"` studies Ether (default `BTC`); only Bitcoin's
book is recorded, so Ether runs at the assumed spread whatever `costs` says.

`"funding": "injective"` charges an open position Injective's own hourly funding where it is recorded
(from 2026-05), and before that Binance's 8-hour rates plus the premium Injective has paid over Binance
where both are recorded (the result's `funding.premium_per_year`). The decisions still read Binance's
funding, as the live desk reads the exchanges'. Default `binance`; the lab's form defaults to Injective.
On Injective a long has paid about three times Binance's funding (2026-05 to 2026-11), so long-heavy
rules look better under Binance's.

```bash
docker compose $F exec lab python -m halo_trade.lab submit '{"kind": "robustness", "rule": {"name": "breakout"}, "symbol": "ETH", "from": "2019-01-01", "equity": 200}'
```

A study is `replay` (one run, every decision logged for the replay screen), `sweep` (every point
of a settings grid) or `robustness` (the grid, then the settings under test shifted 1 to 14
minutes, at 1.5 and 2 times the measured costs, and against `seeds` runs that enter at random with
the same exits, sizes and limits). The spec keys are in `lab/runner.py` (`parse_spec`); every setting
must be on the live menus. The period is `days` back from the hour, or `from`/`to` dates, from
2019-09-20 at the earliest (Ether from 2019-12-09, a rule later by its look-back). Runs restart every month by default: each month starts from the same
size, so the drawdown limit cannot end a seven-year test in its first year, and each month is an
independent test.

The checks (`lab/compute.py`, `GATE_RULES`): out of sample (settings chosen on the `train_months`
before, tested on the next month only), neighbour stability, timing shift, higher costs, market
regimes, luck of the order (5,000 reshuffles), enough trades, too many tries (probability of
backtest overfitting, from 12 months up), and better than random. A study is robust only if all
nine pass; one not judged is not a pass.

Strategies that hold for weeks need `"restart": null`: a monthly restart closes every position at
the month's end, which acts as a monthly profit-take the live service never makes. With no restart
each month's result is the trades that closed in it, and the checks read those months the same way.
`"trail_r"` (1, 1.5, 2 or 3) trails the stop behind the best price at that many times its first
distance, moved after each 15-minute bar; research only, as the live service does not move its stop.

Every run is saved with a key over the engine's code, the data, the settings, the period and the
options: a later study with the same key copies the run instead of replaying it. A worker that stops
mid-study puts it back in the queue when it starts again; `cancel` stops a running study at its next
progress report.

## 9f. Backtest lab screens

`/lab` on the site (`web/src/lab.js`, `src/halo_trade/lab/web.py`): the studies, a new study with
its plan (replays and rough time, checked against the live menus before anything is queued), and
each study's views: the replay (a run played back decision by decision, with what the rules saw at
each one), the sweep maps, the robustness report, its runs, and a comparison of any two runs. The
page replays nothing; it reads what the lab worker saved.

Who: only wallets on `HALO_LAB_OPERATORS` in `.env` (comma-separated 0x addresses). An operator
signs an EIP-4361 message (request id `lab`) and gets a lab session for 12 hours, at most five per
wallet. The same session opens the operations screen (9s), and nothing else on the site; no
dashboard session opens either; a wallet taken off the list is out at its next request. Empty:
`/lab` answers that the lab is off.

What: the server reads results with the read-only role it already has, and queues or cancels a
study as `halo_lab_submit`, which can insert a study's kind, name and spec and change a study's
status, and nothing else (no result, no run, no market data). At most 20 studies queued or running.

Set up once, then restart the server:

1. Add `HALO_MARKETDB_LAB_SUBMIT_PASSWORD` to `.env.marketdb` (letters and digits).
2. `docker compose $F --profile admin run --rm marketdb-admin migrate` (makes the role).
3. Add `HALO_LAB_OPERATORS=0x...` to `.env`.
4. `docker compose $F up -d server`.

Without the submit password the screens show results but cannot queue. The plan's time is an
estimate: the lab's recent runs per day of history, ten processes.

A new study picks a strategy (a live preset, or the daily breakout as research) and a market
(Bitcoin or Ether). Under the breakout the settings are the rule's (look-backs, direction, stop),
the decision interval and the risk; the replay draws the run's own market.

The worker reads its own settings, not the server's `.env`: a risk limit or decision interval set
only on the server is not what the lab replays. If the server's differ from the defaults, give the
`lab` service the same values (the `Risk` variables in `config.py`, and `HALO_DECISION_INTERVAL_S`).
`compose.db.yaml` passes `HALO_MAX_EQUITY_USD` and `HALO_MAX_DEPOSIT_USD` from `.env` to the lab.

## 9g. Shadow book

Research rules followed live on Bitcoin and Ether, with no orders: the `shadow` service in
compose.db.yaml (`python -m halo_trade.lab shadow`). Two books, each from its own first decision:
`breakout20-long-btc-eth` (the 20-day breakout, `lab/trend.py`; from 2026-11-12 08:00 UTC) and
`momentum30-long-btc-eth` (long while the day closes above its close 30 days before, else flat; test 5,
reports 2026-11-12; from its first decision after the release that added it). Both at 1% risk, 200
USDC a coin. The lab's Shadow book screen switches between them (`/lab/api/shadow?book=NAME`). A first
book on 15 coins (`breakout20-long-15`) was dropped before its first decision: on Injective seven of
them had an empty book and the others cost 37 to 61 bps a spread. Its row stays, with no ticks.
It holds no key and signs nothing; it reads Binance's and Injective's public data and writes only
the lab's tables, as `halo_lab`.

- Every four hours, a quarter-hour after the decision, each coin's book since the start is replayed
  by the backtest engine on Binance's bars and Injective's hourly funding (what a position there pays;
  the first decisions, before the 2026-11-12 release and all flat, read Binance's), and what it says is added to
  `lab.shadow_ticks` (result, open position, what the rule saw, data version). A closed trade goes
  into `lab.shadow_trades` the first time a replay closes it and is never changed; a later replay
  that disagrees is noted on its tick (`differs_from_kept`). The replay reads only bars that closed
  by then, so the record is what the rule said at the time.
- Every quarter-hour each coin's Injective mainnet book is read and what a market order of 100,
  1,000 and 10,000 USD costs is added to `lab.shadow_costs`, beside the costs the book assumes
  (taker 5 bps, spread 12.4 bps).
- The book starts at the first four-hour decision after the service first runs (`lab.shadow_books`).
  Each coin has its own 200 USDC at 1% risk a trade, as in the study; the 400 USDC hosting cap
  is lifted, since the book measures the rule.

Set up once: `migrate` (adds 0004), then `docker compose $F up -d shadow`. Look at it with
`docker compose $F exec shadow python -m halo_trade.lab shadow-status`, or in the lab at
`/lab#/shadow`. `shadow-once` runs the newest due decision and one read of the books at once.
A coin that cannot be read is tried again every five minutes until the next decision.

## 9h. Live price stream

The page's chart gets its newest bar over the WebSocket `/onboard/live` (`src/halo_trade/live.py`,
route in `onboarding.py`). It is public market data and the same for everyone; it signs nothing and
the agent never reads it. One upstream per chart source, shared by every socket, runs only while
somebody watches it and stops about 60 s after the last viewer leaves:

| Chart source | Upstream |
|---|---|
| The usual candles, with `HALO_CANDLE_SOURCE=binance` on the `injective` backend | One outbound WebSocket to Binance USD-M futures, `wss://fstream.binance.com/market/stream?streams=btcusdt@kline_1m/...@kline_1d` (fixed host; the symbol comes from `HALO_MARKET_TICKER`). Every message is checked like a REST row and anything else is dropped. Reconnects after 1 s doubling to 30 s; Binance closes each connection after 24 hours, and a stream silent for 30 s is treated as dead |
| The usual candles otherwise (Injective's chart API, or the mock) | The chain's chart read every 3 s, only for the candle lengths somebody watches |
| Injective's own chart (`source=injective`) | The same 3 s read of Injective's mainnet chart API |

**Binance must be reachable from the host** (outbound TCP 443 to `fstream.binance.com`) on a
deployment with `HALO_CANDLE_SOURCE=binance`, as `fapi.binance.com` already must be. Note the
`/market/` path: the older `wss://fstream.binance.com/stream?...` still accepts a connection but
sends nothing (seen 2026-11-16). Without Binance, the page's "live" state reads `down` and the chart
keeps redrawing from `/onboard/candles` every 60 s; nothing else is affected.

Limits: at most 4 open sockets per client (the same client key as the rate limits, so
`HALO_TRUSTED_PROXY` matters here too) and 400 in all; over either the socket is accepted and
closed with 1013. A page from another origin than `HALO_PUBLIC_BASE_URL` is refused before the
handshake (HTTP 403). A message that is not exactly a watch (`{"watch": {"source": "" | "injective",
"interval": "1m" | "5m" | "15m" | "1h" | "4h" | "1d"}}`, at most 256 bytes), no watch within 10 s, or a disabled
network closes with 1008; a restart closes with 1012 (uvicorn's) or 1001 (the hub's). At most 4 bars a second go to one
socket, always the newest. The image runs uvicorn with `--ws-max-size 4096`. The CSP's `connect-src`
names the site's own `wss://` origin. A proxy in front must pass WebSocket upgrades (Traefik does
by default).

To see that it works, from the host:

```sh
DC exec server python -c "
import asyncio, json
from websockets.asyncio.client import connect
async def main():
    async with connect('ws://127.0.0.1:8080/onboard/live') as ws:
        await ws.send(json.dumps({'watch': {'source': '', 'interval': '1h'}}))
        for _ in range(4): print(await asyncio.wait_for(ws.recv(), 15))
asyncio.run(main())"
```

It prints a `state` message (`"upstream": "down"` at first, then `"live"`) and `bar` messages; with
Binance they arrive several times a second, from the chart API only when the bar changed. A Binance
stream that drops logs `the live price stream from Binance stopped: <error type>`; a chart read that
fails logs `live bars could not be read: <error type>` (once, then quietly until it recovers).

## 9i. Decision receipts

Every agent decision is fixed in a record no one can change later, and the chain carries its
fingerprint before the outcome is known (`src/halo_trade/receipts.py`).

- When a decision row is first written, before any order goes out, the same database transaction
  writes its receipt to `decision_receipts`: the exact JSON of what it saw, the rule checks, what it
  chose and why, and the planned order (sorted keys, no spaces, ASCII), with the SHA-256 of that
  JSON. Each wallet's receipts form one chain: each names the hash of the one before (the first
  names 64 zeros). Later changes to the decision row (the fill, the outcome) never touch the
  receipt.
- SQLite triggers refuse any `UPDATE` or `DELETE` on `decision_receipts`. Do not drop them; a
  receipt that has to go is a sign something else is wrong.
- Every transaction the server signs for a wallet carries that wallet's newest receipt hash in its
  memo, `halo:r1:<64 hex>` (72 characters; a memo may hold 256). The `txs` row keeps `memo` and
  `receipt_seq`. A receipt counts as on chain once a landed (`status='ok'`) transaction names it or
  a later receipt of the same wallet. A hold is therefore sealed by the next order; a decision after
  the last order waits, and the page says so.
- The page shows each decision's receipt in one plain line ("Locked on Injective at 14:30", or
  "Saved at 14:30. It locks on Injective with the next order" / "...when the agent trades again"
  while the agent is stopped), a "Check" button, a one-line "What is this?", and "Details" with the
  fingerprint, the transaction link and, after a check, the saved record.
- "Check" works it out in the browser: it reads the records from the receipt to the one on chain
  (`POST /onboard/receipts`, the owner's session only, 30 a minute, at most 500 in one read; the page
  reads 400 at a time), checks every SHA-256 and link itself, then reads the transaction from
  Injective, not from our server, and compares the memo. **It reads Injective's explorer API first**
  (`explorer_api` in `NETWORKS`, sent in the agent view; testnet
  `https://testnet.sentry.exchange.grpc-web.injective.network/api/explorer/v1/txs/<hash>`), because a
  public node keeps only the last 100,000 blocks, about 18 hours (older ones answer `height N is not
  available`, seen 2026-11-17). Only when the explorer has not indexed it yet (seconds after it lands)
  does it read the node (`/cosmos/tx/v1beta1/txs/<hash>`). Both hosts are in the CSP's `connect-src`
  and both allow the site's origin. It says the record "was changed" for a record that does not match
  or a gap, "Injective does not match" for a missing or failed transaction, another fingerprint or
  another account, and "try again" when the server, the explorer or the node cannot be read.
- A decision whose receipt could not be written still trades; the error is logged as
  `no receipt for decision <id>: <error type>`, and that decision shows no receipt.

Not covered: a receipt proves what was decided and when the chain saw it, not that the decision was
good, and not anything the server did before the decision row existed. Decisions from before receipts
were added have none.

### Runs, strategies and order ids

The same chain of receipts also says which strategy each decision belonged to, and ties the chain's
own record of every fill to the decision behind it (`src/halo_trade/runs.py`, `manifest.py`,
`record.py`).

- **A strategy is a manifest**: one JSON object holding the network, the market, the preset, the
  wallet's settings (with how often it decides and its risk limits), the version of the rules and
  the SHA-256 of the rule text the model reads, and the engine's account of how it judges (a model
  that can refuse a rule's entry or close early, its name, the SHA-256 of its fixed text, and
  whether a rule typed in the chat reaches it). The SHA-256 of that JSON is the strategy's
  fingerprint. Raise `manifest.RULES` when a code change would make the same market lead to a
  different order.
- **A run** is one stretch of one wallet's agent under one manifest. Starting the agent, or signing
  other settings while it runs, writes a `halotrade.run.start` receipt with the run's number (per
  wallet, from 1), the fingerprint, the manifest as the exact text the fingerprint is of, and the
  starting equity. Every stop, whoever caused it (the owner, Telegram, the chat, a lost grant, a low
  balance, new settings), writes a `halotrade.run.stop` receipt with the reason and the last known
  equity with its time. Both are written in the same database transaction as the change itself, and
  are sealed on chain by the wallet's next transaction like any other receipt. `strategy_runs.fingerprint`
  keeps the fingerprint; it is NULL on a run that started before this release, which has no start
  receipt.
- **A decision's receipt** now also holds `run`, `strategy` (the fingerprint in force when it was
  made) and, for a close, `closes` (the hash of the receipt of the decision that opened the
  position). `strategy` is worked out at each decision, so if the operator changes the model or a
  limit while a run is going, the decisions after it carry a different fingerprint from the run's
  start. Nothing stops that today: restart the agents if a run must stay under one manifest.
- **Order ids.** Every order of a trade that a decision opened (the entry, its stop and
  take-profit, a close, a flatten) has as its client order id the first 31 hex characters of that
  decision's receipt hash and one digit for the kind of order (`0` entry, `1` stop, `2`
  take-profit, `3` close, `4` flatten). `intents.receipt_hash` keeps the hash. Injective's indexer
  returns the client order id with each fill, so a fill names its decision, and through it the run
  and the strategy, with no help from this server. A close always carries the entry's hash, whoever
  asked for it, so a trade's whole result belongs to the run that opened it, even when it ends
  after that run stopped. An order with no decision behind it (an entry sent through the agent API
  or the chat, a flatten of a position the service did not open, any trade opened before this
  release) keeps the old id, the hash of wallet, window and kind, and counts as outside every run.
- **Reading it back.** `record.read(receipts, fills)` checks the receipts (every hash, every link,
  every manifest against its fingerprint), then sums the chain's `pnl` and `fee` per run and per
  kind of order, with the fills that name no decision counted apart. `scripts/check_record.py` runs
  it against a public record (below). A run's result comes from these fills, not from the balance:
  anyone may deposit into a subaccount, so a balance can be made to look like profit.
- **The table.** `decision_receipts` used to have the decision as its key. The first start of this
  release rebuilds it inside one transaction with every row as it was (`receipts.migrate`), adding
  `kind` and letting `decision_id` be NULL for a run's two ends; the append-only triggers are put
  back. The release before can still write to the rebuilt table, so a rollback needs no database
  step. Roll back only while no position opened under this release is open: the release before
  does not know these order ids, and would tell such a position's stop from its take-profit by
  where the mark is.

Not covered: nothing puts a quiet wallet's receipts on chain. A run that stops and never trades
again has a stop receipt that is fixed in the database but not sealed. Funding payments are not in a
fill's figures. Whether a triggered stop's fill carries the stop's client order id on Injective has
not been checked against a real fill. A wallet's owner can place an order of their own under a client
order id copied from a receipt, and `record.read` would count its fills with that trade. The record
page holds each trade's fills to the quantity its receipt planned and marks one that does not fit;
`record.read` and the script do not yet.

### The public record (`/record/<address>`)

A page anyone can open that shows one account's runs, trades and decisions, with every figure worked
out in the reader's browser (`src/halo_trade/public_record.py`, `web/src/record.js`,
`web/src/record-model.js`).

- **Off until the owner turns it on.** Account, "Public record", "Make it public" (their session;
  `POST /onboard/record/publish`). `users.record_public_ms` holds when; NULL is private. "Make it
  private" clears it, and so does revoking access, since a wallet that has left could not turn it off
  itself. A private record and an address that is no account's get the same `404 NOT_PUBLIC`.
  Publishing shows every receipt from the first, with each decision's reason and, under
  HALO_CHAT_ACTS, any rule the owner typed in chat. There is no publishing a part.
- **What the server serves** is only what it stored: `GET /record/<address>/about.json` (the
  subaccount, the market and its id, the quote token's decimals, Injective's own addresses for the
  explorer, a node and the trade history, the newest receipt, and the transactions whose memo
  carried a receipt) and `GET /record/<address>/receipts.json?from_seq=N` (500 receipts a read, each
  with the exact text its hash is of, and `next_seq`). 120 reads a minute for each client, cached 15
  seconds. It serves no result: no profit, no count of trades.
- **What the page does.** Three checks, each said in a line at the top: it recomputes every
  receipt's SHA-256 and link and each run's strategy fingerprint from its manifest; it reads the
  newest sealing transaction from Injective's explorer API and compares the memo; and it reads every
  fill of the subaccount from Injective's trade history
  (`<exchange host>/api/exchange/derivative/v2/trades?subaccountId=`, 100 a read, which answers any
  origin) and gives each to the decision its client order id names. The large seal is the newest
  locked record's fingerprint: grey and open until Injective's memo matches, then closed in orange.
  Opening a trade's row reads that trade's own sealing transaction from Injective before it says
  "Locked on Injective".
- **The result of a trade** is Injective's `pnl` figure of its fills minus the `fee` of its opening
  fills. On the two round trips made on testnet on 2026-11-11 the closing fill's `pnl` was the price
  difference less the whole taker fee (0.05% of the fill), while every fill's `fee` field was 0.03%.
  Orders name the wallet itself as fee recipient, so this fits Injective paying 40% of a fee back to
  the recipient, outside the subaccount; it was not checked against the wallet's balance. Either way
  the page's result is not better than what the wallet kept. An open trade shows no result, and its
  opening fee is already in the run's.
- **Marked, not hidden.** A trade whose opening fills add up to more than its receipt planned, or
  that closed more than it opened, or has a fill dated before its decision, is shown with the reason
  and counted in the run's "fills that do not fit". Fills that name no decision of a run are listed
  under "Not the agent's" and are in no result; fills in another market are only counted.
- **On a test network** the page says that the prices come from a thin test market and the results
  say nothing about trading with real money. It shows no return in percent, no win rate and no rank.
- **The same check from a terminal:** `python scripts/check_record.py <site> <address>` reads the
  two JSON addresses and Injective, and exits 1 when a record was changed or Injective holds another.
- Trouble: the page says "This record was changed after it was saved" for a receipt that does not
  match its hash or a gap (the figures are then not shown at all), "Injective does not match this
  record" for a missing or failed transaction or another memo, and "Couldn't read the fills from
  Injective" when the trade history does not answer (the runs are shown without figures).

## 9j. The agent's face and voice

The dashboard's chat panel shows the agent as a character, which is the panel's header: its face, its
name, what it is doing ("Speaking", "Listening", a passing note such as "this character has no voice
yet", or else the agent's state in the side column's words, "Holding long", "Watching the market"), a
speaker button for the voice and a "Character and voice" button that opens the characters (as pictures
to pick), the spoken language (English or Korean), "Announce" and any lasting note. Its colour tints the
header and rings the face while it speaks. Its picture sits beside its messages (once for each run of
them), on the overview's ask row ("Ask Clawbie anything") and on the chat button ("Ask Clawbie"; on a
phone the round picture alone, ringed while it speaks), with a one-time "Hi, I'm …" card until the panel
is first opened. The suggested questions are one row that scrolls sideways. A tap on the face shows it bigger,
under the name; the newest message stays in view when the face or the settings open above it, unless the
reader had scrolled up. As it speaks a line shown in the chat, the words light up as they are said (a CSS
highlight dims the part still to come; the text itself never changes). "What can you do?" among the
suggested questions is answered by the page, never sent: what the agent reads, the two things it may do on
Injective for the one market, and that it cannot move funds or change its own settings. Keep that answer
(`abilitiesText` in `web/src/main.js`) in step with `docs/GRANTS.md` and the chat engine's tools. It speaks its chat replies, hears the owner (the microphone beside Send records until a
pause, at most 15 seconds), greets them aloud the first time the button opens the panel on a page (voice
on only), and, with "Announce" on, says each new decision and reads each new breaking-news title. The
choices are kept in the browser.

What is spoken is one of two things, and nobody can send words straight to the voice:

- **A chat reply.** `POST /onboard/voice/chat` is `/onboard/chat` with a voice: the same session, the
  same limits and the same assistant, which reads the owner's account, open position (with its stop and
  take-profit), decisions, trades and strategy through read-only tools and can only propose a change
  that the wallet signs. A reply is cut to 500 characters for speech; the full text still shows.
- **A line built on the server** (`POST /onboard/voice/line`, `src/halo_trade/voice.py`): a greeting,
  the market read, the time to the next Fed decision, the latest decision or a news title, from
  templates, numbers, closed-list values, the agent's own reason sentence and titles word for word.

Asked for the news ("What's the news?", "뉴스 읽어줘"), the server answers itself, word for word: the
two newest breaking-news titles and the newest crypto headline (more of one when the other is short),
from what the page shows. Data releases such as "LME nickel inventory change (Nov.25)" are left out.
The question never reaches the assistant or any model. A question about news risk still goes to the assistant. Spoken questions become text through
`POST /onboard/voice/hear` (session required, 20 a minute per session, `HALO_VOICE_DAILY_HEARS` a day for
everyone) and are then sent as an ordinary chat message.

**The example account (`/demo`)** has the character too, and still makes no `/onboard` call: it
reads files under `/img/` (and asks `/demo/voice/config` whether it may speak, below) (the list `/img/characters.json`, the art and
the recordings). Its chat button opens the panel on a short **recorded tour** of what the example shows:
a hello, the side of the open position, how the last trade ended (target, stop-loss or closed by the
agent) and where to ask. The voice is on by default there. The tour stops when the visitor asks
something or closes the panel, and "Play the tour", first among the suggested questions, plays it again. Opened with a question, the panel answers and
the tour waits. Its scripted answers move the face without sound. The tour's words are each pack's
`lines.json` "tour" block; `scripts/record_tour.py` speaks them once per character into
`art/tour/<lang>.json` and one MP3 per line (about 2,700 characters for all three characters and both
languages; a second run with nothing changed costs nothing). Change a line, then record again:
the voice tests fail while a recording no longer matches its text.

**The example aloud (`HALO_DEMO_VOICE=on`, for demonstrations).** With it on, and the voice itself on,
the example also hears and speaks, with no sign-in: "Talk" appears beside Send, a spoken question goes
to `POST /demo/voice/hear` and is answered by the page as if typed, and each scripted answer is said
through `POST /demo/voice/speak` in the character's voice, in the language it was written in (the
tour's last line then says so, spoken live instead of its recording). `GET /demo/voice/config` tells
the page whether it is on. Because anyone can call these, each address gets 6 questions and 12
answers a minute, an answer is at most 600 characters, and the example has its own daily caps
(`HALO_DEMO_VOICE_DAILY_HEARS`, 200; `HALO_DEMO_VOICE_DAILY_CHARS`, 10,000), apart from the owners'.
A repeated answer comes from the 128-line memory and costs nothing. Off by default: turn it on for a
demonstration and off after, then recreate the server.

```sh
docker run --rm --user "$(id -u):$(id -g)" --env-file .env -v "$PWD:/w" -w /w -e PYTHONPATH=/w/src \
  halo-trade-test:latest python scripts/record_tour.py
```

Characters are packs under `characters/<id>/` (see `characters/README.md`): swap one by replacing its
folder. Their art is served at `/img/<id>/`. The packs and the face code in `web/src/face/` came from
pokki-lounge and stay out of the open copy, which builds `web/src/face-none.js` instead and shows the
chat without a face. Confirm the right to use them before a public deployment.

| Setting | Effect |
|---|---|
| `HALO_VOICE` | `on` speaks and hears through ElevenLabs when the key and the character's voice are set. Anything else: replies and lines show as text, the face still moves its mouth with even timing, and "Talk" is hidden |
| `HALO_ELEVENLABS_API_KEY` | The voice service key. Secret |
| `HALO_VOICE_ID_<ID>` | A character's voice id, named in its `character.json` (`voice_env`). A character with `voice_from` borrows another's |
| `HALO_VOICE_MODEL` | Default `eleven_flash_v2_5` |
| `HALO_VOICE_DAILY_CHARS` | Characters sent to the voice service per UTC day, replies and lines together (table `voice_usage`). Past it, replies show as text |
| `HALO_VOICE_DAILY_HEARS` | Spoken questions turned to text per UTC day, all owners together (default 400) |
| `HALO_VOICE_PER_MIN` | Server lines per client per minute (default 12). Chat replies use the chat's own limits |
| `HALO_DEMO_VOICE` | `on` lets the example account (`/demo`) hear and speak, with no sign-in (above). Off by default |
| `HALO_DEMO_VOICE_DAILY_HEARS` / `HALO_DEMO_VOICE_DAILY_CHARS` | The example's own daily caps: 200 questions, 10,000 characters |
| `HALO_CHARACTERS_DIR` | Where the packs are. Empty: the repository's `characters/` (in the image, `/app/characters`) |

The voice service is `api.elevenlabs.io` (`/v1/text-to-speech/<voice>/with-timestamps` to speak,
`/v1/speech-to-text` to hear); allow it if outbound traffic is filtered. A finished line is kept in
memory (128 lines), so a repeated line, such as a greeting during a rehearsal, costs nothing. Recorded
questions are sent to the voice service and not stored by HaloTrade.

## 9k. The chat that acts (`HALO_CHAT_ACTS`, demonstrations)

With `HALO_CHAT_ACTS=on` the dashboard's chat does what the owner tells it, at once, with no wallet
signature and no confirmation. It is for demonstrations on the test network: the server refuses to
start with it on mainnet. Off (the default), the chat reads and proposes as in 9j.

| Said in the chat | What happens |
|---|---|
| "Go long", "숏 잡아" | `open_position`: a market entry through the same service path as the agent's own (`preview`, `submit`): sized inside the owner's limits, a stop-loss on chain, one entry per 15-minute window, the daily loss limit. The strategy's setup is not needed. Logged in the agent's decisions with trigger `owner` ("You asked for this in the chat") |
| "Close it", "청산해" | `close_position`: closes at market, as the Close position button does. The trade shows "Closed by you" |
| "Stop", "멈춰" / "Start again" | `stop_agent` / `start_agent`: what the Stop and Start buttons do, unsigned. The stop's reason is `chat` |
| "Make it safer", "longs only" | `change_settings`: applies the rows at once and starts a new run, as a signed change would. No card |
| "Sit out until the CPI", "CPI 전엔 쉬어" | `set_guidance`: one line (200 characters, no links or addresses) for 1 to 168 hours, 24 by default, kept in `system_state` as `guidance:<user>`. The next decision is brought forward and reads it as `owner_guidance`: it can make the agent hold, close or keep to a side, never enter where `setup.ready` is false. The overview shows "Your rule" until it ends |

The reply says what was done with the numbers the tool returned; a refusal says why (an open position,
a used window, the daily loss limit, the agent stopped). The page reads the account again after any
action. Nothing here can move funds: the grant has no such permission.

When the agent opens or closes on its own (its decision, a stop-loss or a target), it says so in the
chat in its own words ("I opened a long at ..., with my stop at ...", "My long hit its stop-loss.
Result: ..."), written by the server into `chat_events` and shown as the agent's news, with a thin bar
in its colour. What the chat itself asked for is not said twice. These lines are part of what the
model reads of the conversation, are deleted after 7 days by the watcher, and go with a revoke.

The example account (`/demo`) behaves the same way from the page alone: it opens and closes at the
price on screen, stops, starts, applies settings and keeps a rule, and still calls no `/onboard`
endpoint.

## 9l. App database backups

The server's own database (`/data/halo.sqlite`: wallets, orders, decisions and their receipts) is
copied every hour, at `HALO_APP_BACKUP_MINUTE` past (17 by default), by the `app-backup` service into
the `halo-app-backup` volume. The market database has its own nightly dump (9d).

- **How.** SQLite's online backup, from a read-only connection: one consistent moment, without
  blocking the server's writes or changing its file. The service has no network.
- **Kept only if whole.** A copy must pass `PRAGMA integrity_check`, or it is deleted and the error
  logged. `last.json` names the newest copy, its size, and the row counts of `users`, `intents`,
  `trades` and `decision_receipts`.
- **How long.** Every copy of the last 24 hours, then the newest of each UTC day for 14 days, then
  the newest of each ISO week for 8 weeks. The newest copy is never removed. Copies are gzipped
  (`halo-<time>.sqlite.gz`); plain `.sqlite` copies from before 12-02 are pruned and restored the same way.
- **Alert.** The server reads `last.json` (mounted read-only) every 10 minutes and raises
  `app_backup_stale` (section 8) at most once a day when the newest copy is 3 hours old, or when
  none has appeared 3 hours after the server started.
- **Not copied:** the grantee key (section 4). The copies hold what the database holds (wallet
  addresses, hashed tokens, chat) and stay on this host. A lost disk loses both.

```bash
DC up -d --no-build --no-deps app-backup              # with each deploy of the server image
DC logs --tail 20 app-backup                          # "backup kept: halo-20261130T1517Z.sqlite ..."
DC exec app-backup python -m halo_trade.backup once   # one copy now (halo-<time>.sqlite.gz)
DC exec app-backup sh -c 'ls -l /app-backup; cat /app-backup/last.json'
```

**Restore** only when the live file is lost or damaged, from the newest copy. Stop the server first:
the command cannot tell whether it is running.

```bash
DC stop server app-backup
DC run --rm --no-deps app-backup python -m halo_trade.backup restore halo-20261202T1517Z.sqlite.gz
DC up -d --no-build --no-deps server app-backup
```

The file it replaces, with its `-wal` and `-shm`, is moved aside on the same volume as
`halo-before-restore-<time>.sqlite`, never deleted. What a restore loses is everything after the
copy, and two things follow from it:

- A position opened after the copy has no intent in the restored file. The watcher closes it at
  market (`orphan_position`, section 8). Look at open positions on the explorer before restoring.
- Receipts made after the copy are gone, and so are the transactions that locked them, so the
  public record still checks, but without them: its buys and sells from after the copy show under
  "Not the agent's trades". Those transactions stay on Injective with fingerprints the record no
  longer has. Say so to the wallet's owner. The next order locks the restored chain.

## 9m. Sizing: 100 wallets at once

Every wallet's agent runs inside the one server process: a wallet is a row and a time for its next
decision, not a container. What limits how many can run at once, in the order it is reached:

| Limit | 20 wallets (default) | 100 wallets | 200 wallets |
|---|---|---|---|
| `HALO_MAX_USERS` | 20 | 100 | 200 |
| `HALO_LLM_DAILY_CALLS` (decisions, all wallets) | 3000 | 10000 | 20000 |
| `HALO_RESEARCH_DAILY_CALLS` | 6000 | 15000 | 30000 |
| `HALO_REFLECT_DAILY_CALLS` | 480 | 1000 | 2000 |
| `HALO_CHAT_GLOBAL_DAILY_CALLS` | 600 | 3000 | 6000 |
| `HALO_DECISION_CONCURRENCY` | 10 | 20 | 30 |
| `HALO_GRANTEE_MIN_INJ` | 0.05 | 2, and someone who tops the grantee up | 3 |

Speech has a day's total for all owners (`HALO_VOICE_DAILY_CHARS`, `HALO_VOICE_DAILY_HEARS`) and each
wallet's own share of it (`HALO_VOICE_USER_DAILY_CHARS`, 2000; `HALO_VOICE_USER_DAILY_HEARS`, 20), so a
few owners cannot spend everyone's day. A line said before costs nothing. A wallet past its share gets
`VOICE_USER_BUDGET` and the agent writes until 00:00 UTC. `HALO_VOICE_WALLETS` (0x addresses) keeps the voice to
those wallets, the team's for demonstrations: everyone else, the example account's visitors and the
rounds' listeners included, gets the agents in writing, with no voice controls shown. Hourly rounds (`HALO_ROUNDS_SEATS`, 150) stay
at what one signer can enter between :00 and :10 and close from :50, whatever the number of wallets.

The per-wallet daily pools stay as they are, so the model's cost is bounded per wallet whatever the
totals: about 0.5 USD a month for a wallet in normal use, 2.5 at most (12-02 prices). Give the service
its own OpenRouter key with its own monthly limit: a key shared with another service stops both when
the balance runs out (402).

**The one signer.** Every user's orders are signed by the one grantee key, one transaction at a time
(hard rule 6), about 1.7 s each on testnet; an entry is three (entry, stop, take-profit). When several
wait at once, a stop, a flatten or a user's close signs first, a take-profit or a cancel next, and a
new entry last (`txmachine.PRIORITY`), so a burst of entries cannot keep another wallet's stop
waiting. At most `MAX_WAITING_ENTRIES` (3) new entries wait at a time; one more is refused unsigned and
recorded as `SIGNER_BUSY`. Past a few hundred wallets, split users across several grantee keys.

**Chain reads.** A wallet is read three times a check (deposit, position, resting stop orders): every
`HALO_WATCH_INTERVAL_S` (5 s) with something open, every minute otherwise, and a page polls its own
every 20 s. The server also keeps one subscription to the chain's own stream (`chain/stream.py`), which
names in every block each of our subaccounts that a deposit, trade, position, new order, cancelled
resting order or failed stop trigger touched. A read that no block has touched since is used again,
valued at the current mark, instead of being repeated: for at most `HALO_STREAM_REUSE_S` (60 s), and
never on the money path (stops, closes, anything urgent), never within a minute of us signing for that
wallet, and never across a gap in the stream. The chain does not stream a stop cancelled from outside
this service, so that one change is seen within 60 s rather than 5. A wallet with nothing open takes
its position from one read of the whole market (`chain.base.shared_positions`), and its grant is
checked every 5 minutes instead of every minute. All of it is held to `HALO_CHAIN_RPS` (15, under the
public nodes' 20).

At 100 wallets, 30 of them holding a position, that is about 5 to 6 reads a second. If the stream is
down, reads go back to fresh ones (12 to 25 a second; `chain_stream_down` says so after 10 minutes) and
over 15 they queue: the 5-second check of an open position runs late (its stop is on chain either way)
and pages refresh slowly. For that case, or for more wallets, point `HALO_CHAIN_GRPC`,
`HALO_CHAIN_STREAM_GRPC` and the other `HALO_CHAIN_*` endpoints at a paid RPC or our own node and raise
`HALO_CHAIN_RPS` to what it allows.

**Database.** Every check writes a decision row and its receipt (receipts are never changed: they are
the public record). A skipped check's numbers are dropped from its row after 30 days (its receipt
keeps them). A wallet's equity is written when it moves, or every 15 minutes. About 1 GB a month for
100 wallets. Copies (9l) are gzipped and the hourly ones kept 24 hours. They are still on this host:
an off-host copy is the next step.

## 9n. Bringing USDC from another chain (`HALO_BRIDGE`)

Off by default. `HALO_BRIDGE=on` adds "Bring USDC from another chain" to the deposit step and a
"Brought to Injective" group on `/stats`. The wallet signs on the source chain; this server holds no
key for it and never the money. It only asks the route for the transfer, checks it, keeps the row
and reads the arrival on Injective.

| Network | From | Route | Cost to the user | Time |
|---|---|---|---|---|
| mainnet | Arbitrum, Base, Ethereum (USDC) | Circle CCTP through Skip Go | about 0.0003 USDC | about 18 minutes |
| mainnet | BNB Chain (USDT, USDC) | deBridge | about 0.4%, plus a flat 0.005 BNB | seconds |
| mainnet | Arbitrum, Base (USDC, when "the quick way" is ticked) | LI.FI (Polymer over Circle's fast transfer) | about 0.27% | about 10 seconds |
| mainnet | Arbitrum (USDT), Arbitrum and Base (ETH) | LI.FI: swapped to USDC on the source chain, then the same | about 0.3 to 0.4% as quoted, up to 0.5% more if the swap slips | about 10 seconds |
| testnet | Arbitrum, Base, Ethereum Sepolia (USDC) | Circle CCTP through Skip Go | about 0.0003 USDC | 20 to 60 seconds |

It shows only where the market's quote asset is the network's Circle USDC (`erc20:0xa00c…235a` on
mainnet, `erc20:0x0c38…4c5d` on testnet): on any other market every call answers `BRIDGE_OFF`.

**Settings.**

| Variable | Meaning |
|---|---|
| `HALO_BRIDGE` | `on` to offer it. Anything else: no route is asked and nothing is shown |
| `HALO_BRIDGE_MIN_USD` / `HALO_BRIDGE_MAX_USD` | One transfer, 5 to 10,000 by default: what is brought beyond the trading account's room stays in the owner's wallet on Injective |
| `HALO_BRIDGE_DEBRIDGE_MIN_USD` | deBridge's own minimum, 50: its flat fee is 14% of a 20 USD transfer and 3% of 100 |
| `HALO_BRIDGE_WALLET_DAILY` | Transfers a wallet may send per UTC day; 0, the default since 2026-12-04, is no limit (the hackathon counts what comes into Injective). At most 10 may be on their way at once |
| `HALO_BRIDGE_DEBRIDGE_REFERRAL` | Our referral code at deBridge. Written into each order on chain: the proof that an order came through here |
| `HALO_BRIDGE_SKIP_KEY` | Skip Go API key, optional. Secret |
| `HALO_BRIDGE_LIFI_MIN_USD` | LI.FI's own minimum, 10: it keeps more than its usual share of a very small transfer |
| `HALO_BRIDGE_LIFI_KEY` | LI.FI API key. Secret. Needed to run it: see below |
| `HALO_BRIDGE_LIFI_INTEGRATOR` | The name each LI.FI transfer carries on chain, `halotrade`: the proof that it came through here |
| `HALO_BRIDGE_RPC_<chain id>`, `HALO_BRIDGE_INJ_EVM_RPC` | Our own node instead of the public one. https, never sent to the page |
| `HALO_BRIDGE_LOGS_RPC_<chain id>` | The node asked for `eth_getLogs` when a reported transaction went missing (below). Defaults: our own node if set, else publicnode for BNB Chain and Base, whose usual public nodes refuse it, else the chain's usual one |

**What we rely on, and what happens when it changes.** The contracts a wallet may be sent to are
listed in the code (`bridge.CONTRACTS`). If Skip Go, deBridge or LI.FI moves to a new contract, every
quote for that chain fails with `BRIDGE_UNAVAILABLE` and the log says "a bridge route was refused: …
contract not on the list". That is the intended stop: look at the provider's own announcement, then
add the address and release. Never add an address because a response contained it.

**LI.FI (mainnet only; it serves no test network).** Three things to know.

- *It needs a key to be run.* Without `HALO_BRIDGE_LIFI_KEY`, LI.FI answers one address about 75
  quotes in two hours (its `ratelimit-*` response headers say how many are left), and that is every
  visitor of this site together. Meanwhile one wallet takes at most 15 of them in two hours. When
  LI.FI says it was asked too often, it is not asked for 10 minutes, its quotes answer `ROUTE_BUSY`
  ("try again in a few minutes"; the quick way says to untick it), the other routes go on working,
  and a `bridge_lifi_limited` alert says so. The key is free and immediate at portal.li.fi.
- *Its call is pinned.* A wallet is only ever sent the one call
  `swapAndStartBridgeTokensViaPolymerCCTP` (`bridge.LIFI_SEND`) on LI.FI's diamond, and the server
  reads the calldata's words before handing it over (SPEC, "LI.FI's transaction is read word by
  word"). If LI.FI changes the call or its layout, quotes are refused with "lifi contract or call
  not on the list" or "lifi shape …": read LI.FI's contract source for the new layout before
  changing `_checked_lifi`, and record a new real answer under `tests/fixtures/bridge/`.
- *ETH is valued by Chainlink.* `bridge.SOURCES` names the ETH / USD feed on each chain, taken from
  Chainlink's own directory. A feed that is retired stops updating: within the hour ETH disappears
  from the list on that chain ("price feed has no fresh price" in the log) and nothing else
  changes. Replace the address from the directory and release.

A LI.FI transfer that needs a look: open `source_tx` at `https://scan.li.fi/tx/<hash>`, which shows
both sides. Its status `REFUNDED` is recorded here as `failed` / `CANCELLED`.

**Reading the rows.**

```
DC exec server python - <<'PY'
import sqlite3; db = sqlite3.connect("/data/halo.sqlite"); db.row_factory = sqlite3.Row
for r in db.execute("SELECT id, state, detail, provider, source_chain, amount_in, amount_out, source_tx, dest_tx, sent_ms FROM inflows WHERE state!='quoted' ORDER BY created_ms DESC LIMIT 20"):
    print(dict(r))
PY
```

| State | Meaning |
|---|---|
| `quoted` | A quote was given and nothing reported for it. Dropped after a day: a page that lost its connection or its sign-in reports the transaction when it is back |
| `sent` | The wallet reported its transaction; the source chain has not confirmed it yet. Not on the source chain after 30 minutes: the transaction a wallet sped up is looked for (the token moving from the wallet to the same contract, with the same calldata) and followed instead; failing that `failed` / `SOURCE_NOT_FOUND` with an `inflow_unseen` alert |
| `arriving` | Confirmed on the source chain as the transaction we handed out. Waiting for the route |
| `arrived` | Read on Injective: `amount_out` USDC reached the wallet in `dest_tx`. Only these are counted |
| `failed` | `TX_MISMATCH` (not the transaction we prepared), `SOURCE_REVERTED`, `SOURCE_NOT_FOUND`, or `CANCELLED` (deBridge or LI.FI returns the funds on the source chain) |
| `check` | Needs a person: `TIMED_OUT`, `PROVIDER_ERROR` or `ARRIVAL_MISMATCH` |

**A transfer that needs a look (`inflow_check`).** The alert's detail gives the row id, why, the route
and the source chain. Open `source_tx` on that chain's explorer. Circle: the burn is final once it is
in a block, and the mint can be redone by anyone with Circle's attestation, so a stuck one is finished
by Skip Go's support or from Circle's own page; nothing is lost. deBridge: an order that is not filled
is cancelled and paid back on the source chain; look the order up at deBridge by `provider_ref`.
`ARRIVAL_MISMATCH` means the route named an Injective transaction in which the wallet did not receive
the quoted minimum of USDC: open `dest_tx` and compare. Do not edit a row to `arrived` by hand: the
sweep does it by itself when the chain shows it, for 48 hours.

**What the numbers on `/stats` are.** "USDC brought in" is the sum of what arrived, each read from
Injective. It is not what is still there: the same money can leave and come in again, and that is
counted again. A reward based on these rows should use what stayed, per wallet and once.

**From the agent's chat.** "Bring me some USDC", "swap my ETH in": the chat's `propose_bring`
reads the wallet's balances on the source chains and puts a card in the chat with the source and
the amount; the page then asks for the cost exactly as the block does, so the card counts against the
same limits (a quote a session may ask for, LI.FI's keyless allowance). Nothing is quoted or kept
until the card is shown, and nothing moves until the wallet signs. After the arrival the card's
"Deposit" button signs a deposit as the step's button does. The example account has no such card.

**What the page guards against.** Once the wallet has signed the send, the page never offers Send
for it again: if the server cannot be told (no connection, the sign-in ran out), it says the transfer
was sent and offers "Tell the server again", keeps the hash in the browser across a reload, and tells
the server by itself when it can. A sign-in that runs out while a transfer is on its way is asked for
again at once (the transfer goes on, and is shown again after). deBridge's flat fee: a wallet with
less BNB than the fee and the network's is told how much it needs (`FEE_SHORT`) before it is asked to
approve anything. An amount that would land under the smallest deposit is said before Send, and after
an arrival the deposit offered counts what was in the wallet already, says what is missing, or what
stays in the wallet above the account's limit.

**Not there yet.** A new wallet arrives with USDC and no INJ, and the deposit and the grant need a
little INJ for gas: the page does not provide it (where `HALO_PAY_USER_GAS` is on, the site pays it).

## 9o. Wallet apps through Reown's AppKit (`HALO_REOWN_PROJECT_ID`)

Off while the setting is empty. With a project id, a computer connects only by scanning Bitget
Wallet's QR code with the Bitget Wallet app: "Connect wallet" opens AppKit straight at that code, and
Bitget Wallet's browser extension is not used (it does not work with the Bitget Wallet app; team
decision of 2026-12-04). `HALO_WALLET_EXTENSION=on` brings the extension back on computers. On a
phone the chooser offers the page inside the Bitget Wallet app's own browser, or "Bitget Wallet app",
which stays in the phone's browser and hands over to the app for each signature. Any wallet app can
scan the code, so one that connects under another name is let go and the chooser says only Bitget
Wallet works. Without a project id the extension is the computer's only way in, so it stays. It is set up as HaloArena's site has it: the same package versions pinned, one copy of
AppKit forced by `overrides` in `web/package.json` (two copies and its window never opens), the same
features off. Two differences: AppKit offers only WalletConnect here, since the page reaches
extensions itself, and its usage analytics are off. Off is not silent: AppKit posts two events to
`pulse.walletconnect.org` whatever the switch says, that it started and that a wallet connected,
which is how Reown counts a project's monthly users.

**The project's own settings can override the page's.** AppKit reads the project's feature settings
from Reown (`api.web3modal.org/appkit/v1/config`). Where the dashboard has a feature configured
(email or social sign-in, swaps, on-ramp), that wins over the `features` switches in
`web/src/reown.js`; where it is left unconfigured, the page's switch stands. HaloArena's project has
none configured (read 2026-12-03), so the window shows wallets only. Look at the window after any
change to the project in the dashboard.

**The project.** The id comes from Reown's dashboard (dashboard.reown.com). It is public. The same
project as HaloArena's can be used: add this site's address to that project's domains there, or the
wallet may show the site as unverified. The plan's monthly-user limit then counts both sites together.

**What the page's security policy opens, and only with a project set** (`onboarding.REOWN_*`):

| Directive | Added | For |
|---|---|---|
| `connect-src` | `wss://relay.walletconnect.org`, `https://rpc.walletconnect.org`, `https://api.web3modal.org`, `https://pulse.walletconnect.org` | The relay the wallet and the page talk through, reads on the source chains, the wallet list, AppKit's own events |
| `img-src` | `blob:` | Wallet icons, fetched and shown from memory |
| `font-src` | `https://fonts.reown.com` | AppKit's typeface |
| `frame-src` | `https://verify.walletconnect.org` | The frame that tells the wallet which site is asking |
| `style-src-elem` | `'self'` and five hashes | AppKit's own `<style>` texts, and no other inline `<style>` |
| `style-src-attr` | `'unsafe-inline'` | Style attributes its components compute. An attribute styles its own element only |

Scripts stay `'self'`, and no directive has a wildcard.

**When AppKit or its theme changes, the hashes change.** The five texts are fixed for the pinned
version and for the theme in `web/src/reown.js` (one colour-token text per theme). After a version
bump or a theme edit, the browser test "the chooser opens AppKit and the page's security policy
refuses none of it" fails, in the theme whose text changed. To get the new values: run the page with
a project id, open the window in each theme, and read the browser console: each refusal names the
`sha256-…` it wanted. Put those in `onboarding.REOWN_STYLE_HASHES`. Until then the window opens
unstyled (a plain list), which is the sign of it.

**What a wallet app is asked for.** The same as an extension: the sign-in message, the typed data of
each Injective transaction (signed for Ethereum's chain id, or Sepolia's on the test network), a
switch of chain, and, when USDC is brought in (9n), transactions on the source chain. A wallet app
that does not offer the test networks cannot be used on the test deployment.

**Not checked with a real phone.** Under test are the chooser, AppKit opening under the policy in both
themes, and, by hand against Reown's own servers, the wallet list (Bitget Wallet and MetaMask first)
and the QR code appearing with nothing refused by the policy. Signing through a wallet app, coming
back to the browser after approving, and the session after a reload need a real device.

To repeat the check by hand, run the server the browser test uses with `HALO_REOWN_PROJECT_ID` set
to a real project. Without it that server uses a made-up id, which Reown answers with 403: the
window then opens with an empty wallet list and no QR code.

## 9p. Trading Cup tracker (`python -m halo_trade.cup`)

Every perpetual-futures trade the cup's registered wallets make on Injective's exchange (every
subaccount, through any app: Helix, HaloTrade or another; spot only with `HALO_CUP_SPOT=on`, and
counted only with `scores --with-spot`: decision of 2026-12-03, futures only for now), read from Injective's public indexer into
the market database (schema `cup`, migration `0005_cup`), and the cup's numbers computed from that
copy (`src/halo_trade/cup/`). It holds no key and places nothing. Service `cup` in `compose.db.yaml`
runs a pass every 5 minutes as `halo_collector`.

```bash
docker compose $F --profile admin run --rm marketdb-admin migrate        # once, for 0005_cup
C="docker compose $F --profile admin run --rm --entrypoint python marketdb-admin -m halo_trade.cup"
$C window r1 2026-12-06T00:00Z 2026-12-11T00:00Z
$C window r2 2026-12-14T00:00Z 2026-12-21T00:00Z
docker compose $F --profile admin run --rm -v "$PWD/wallets.csv:/tmp/wallets.csv:ro" --entrypoint python marketdb-admin \
  -m halo_trade.cup import /tmp/wallets.csv --source form    # address,label,account,registered_at (0x or inj1)
$C add 0xabc... --label @handle --account 1234 --source haloarena
docker compose $F up -d cup
$C status
$C scores --window r1 --csv - > r1.csv                      # or --window all; totals go to stderr; --json prints every row
```

The CSV has full addresses (both forms) and the HaloArena account: keep it off public places.

**What is read, per wallet.** Fills by account address (`derivative/v2/trades`; `spot/v2/trades` too with `HALO_CUP_SPOT=on`):
from the first window's start, in slices of up to 6 hours, each read stopping a minute short of now
and starting 5 minutes before where the last one ended (rows already stored are ignored). Funding per
subaccount (`derivative/v1/fundingPayments`). What the account holds in dollar coins, once an hour
(`portfolio/v2/portfolio/<address>` and `derivative/v2/positions`): the wallet, every subaccount's
deposit, and each open position's margin plus its result at the mark; other assets are not valued.
Then, for up to 300 fills a pass, who traded the other way in the same block of the same market
(`counterparties`, `self_trade`). That is for information only.

**What the indexer does that the code works around** (mainnet, 2026-12-03): the funding call ignores
`accountAddress` and answers with everyone's payments, so it is asked per subaccount and a stray row
refuses the page; it ignores `startTime` (newest first, `endTime` honoured), so older rows are dropped
and paging stops at the first older row; it refuses `limit` above 100 (the trades call takes 1,000).
Its default client name (`Python-urllib`) gets 403.

**The numbers** (`score.py`): a trade is one order (its fills share the order hash; a fill without
one, a synthetic trade, is its own trade); volume is every fill's dollar value, maker and taker; CP is
`--cp-per-trade` (10) per trade in time order across all wallets until `--cp-pool` (100,000) is
used, for trades inside any window; result is Injective's own price-difference result on the
perpetual fills, less fees, plus funding; return is the result over the first account reading in the
window. Decision of 2026-12-03: nothing is left out for being a self-trade, a two-way position or a
small order, so the options that would (`--min-trade-usd`, `--daily-cap`, `--since-registration`)
are off by default. With spot counted, a spot fill quoted in something other than USDC or USDT counts as a trade but
not in volume (`unpriced_fills`). `deactivate ADDRESS` stops the reads and leaves the wallet out of the
scores; nothing is deleted. Setting a window again with an earlier start sends the reads back to it
(`rewound`), so a window moved after collection began is still read whole.

**Load.** A pass reads two fill calls, one value read an hour and one funding call per subaccount
per wallet, plus up to 300 block reads, paced at about 20 calls a second (the public indexer allows
50). A first pass over three of the busiest mainnet accounts (9,744 fills in a day) took under 4
minutes; ordinary wallets take a second or two.

**Checked against the indexer by hand** (2026-12-03, two mainnet wallets, one day): fills, orders and
dollar volume equal to the cent.

## 9q. The site pays the owner's own fees (`HALO_PAY_USER_GAS`)

Off by default. With `HALO_PAY_USER_GAS=on`, the grantee pays the network fee of each owner's
deposit, grant, revoke and withdrawal, so an owner who brings only USDC needs no INJ (SPEC, "The fee
of the owner's own transactions"). A fee is about 0.0001 INJ: 100 owners each depositing, granting
and revoking twice cost well under 0.1 INJ. They come out of the same balance as every order's gas,
so `HALO_GRANTEE_MIN_INJ` should allow for both.

| Variable | Meaning |
|---|---|
| `HALO_PAY_USER_GAS` | `on` to pay. Anything else: owners pay from their own INJ, as before |
| `HALO_PAY_USER_GAS_DAILY` | Fees paid per wallet per UTC day, 100 (12 before 2026-12-04) |
| `HALO_PAY_USER_GAS_GLOBAL_DAILY` | All wallets together, 20,000: about 2 INJ at most (2,000 before) |

Reading what was paid: `SELECT kind, COUNT(*) FROM gas_paid GROUP BY kind`. A refusal is logged as
"a fee was not paid: <code>" and the page goes on with the wallet's own INJ. Verified on testnet on
2026-12-04: a wallet with no INJ deposited, granted and revoked with the server's signature.

## 9r. Hourly rounds (`HALO_ROUNDS`)

What it is: `docs/ROUNDS.md`. Turning it on adds one loop to the server (the `RoundRunner`, one tick a
second) and the round card at the top of the page.

- **On**: `HALO_ROUNDS=on`, `HALO_ROUNDS_FROM=<first hour, UTC>`, and `HALO_MAX_USERS` at least the
  wallets expected (an active member holds a slot). Also raise `HALO_ROUNDS_MAX_MEMBERS` if needed.
  Every new env var goes into the deployment's compose override, or the running server never sees it.
- **Skip an hour**: add it to `HALO_ROUNDS_SKIP` and restart before that hour. A round already open
  carries on.
- **Off**: `HALO_ROUNDS=off` and restart, best between :58 and :00, once the hour's closes are done
  (`round_picks` has none `entered` or `closing`). No new round opens and no pick is taken. Turned off
  earlier, an open position keeps its stop on chain but nothing closes it at :50, and a round member's
  page has no close button of its own: turn the rounds back on (an earlier round's `entered` picks
  are closed at once), or use the kill switch and close by hand.
- **Watch**: `SELECT id, mio_side, pick_mark, close_mark, winner FROM rounds ORDER BY id DESC LIMIT 5;`
  and `SELECT status, code, COUNT(*) FROM round_picks WHERE round_id=<hour> GROUP BY 1,2;`. A pick
  stuck in `closing` for minutes means the close is failing: the `close_failed` alert says the same.
  `decisions` rows of kind `round` hold each entry's size, mark, stop and result.
- **Kill switch**: refuses round entries like any entry; closes still go out.
- **The debate** (`docs/ROUNDS.md`): on by itself when a model is configured. `HALO_ROUNDS_TALK=off`
  gives the fixed lines with no model call. `HALO_ROUNDS_TALK_DAILY_CALLS` (200) caps the calls, about
  120 a day; `SELECT * FROM llm_usage WHERE lane='rounds'` shows calls and tokens. A round whose call
  failed opens on the rule within 40 s; `rounds.call_source` and the log lines ending
  `fixed lines instead` say so. `HALO_ROUNDS_VOICE_DAILY_CHARS` (30000) caps the
  characters spoken aloud per UTC day (`voice_usage` rows `rounds:<day>`).

## 9s. Operations screen (`/ops`)

`/ops` on the site (`web/src/ops.js`, `src/halo_trade/ops_web.py`): the service as it runs, for the
team, without a shell. Read-only: nothing on it changes anything. The kill switch, a risk reset and
hiding a strategy stay with `scripts/ops.py` (section 7).

**Who.** The wallets on `HALO_LAB_OPERATORS`, with the lab's own sign-in (9f): the same signed message
(request id `lab`), the same 12-hour sessions, kept under the same key in the tab, so a tab signed in
to `/lab` is signed in to `/ops` too. Unlike the lab it needs no market database, so it also works on
the mainnet house deployment (section 11) once `HALO_LAB_OPERATORS` is in its `.env`. Any other
wallet is refused before a challenge is stored, and a wallet taken off the list is out at its next
request. Empty list: `/ops` answers `OPS_OFF`.

**What it never shows.** Keys, tokens, session or token hashes, URLs, paths, chat ids, the model's
words, and every setting but the numeric caps and on/off switches it compares against. The invited
list (`HALO_ALLOWED_WALLETS`) and the voice list show as counts. Wallets show as their public 0x address.

**How it reads.** Each panel is one JSON call under `/ops/api/` (`users`, `money`, `agents`,
`server-key`, `spend`, `rounds`, `alerts`), computed at most once every 10 s whoever asks. The
database is read on a read-only connection of its own in a worker thread, so a panel never holds up
the loop that protects positions. The one chain read of its own is the grantee's INJ balance, at most
once a minute. The page reads every panel every 30 s while its tab is visible.

| Panel | What it shows | Amber / red |
|---|---|---|
| Users | Signed up by status, agents running, slots held against `HALO_MAX_USERS` (the same count `/onboard` refuses `USERS_FULL` on), invited and joined, sign-ups a day, the newest 20, wallet apps | Slots at 80 % / 100 % |
| Money | Each wallet's equity, available, position and unrealized P&L from the watcher's own read of the last 2 minutes (else the newest equity record, marked "record"), deposits and withdrawals over 7 days read from that record, USDC brought from other chains and transfers still waiting | Equity near `HALO_MAX_EQUITY_USD`; a transfer in `check` is red |
| Agent health | Decisions an hour (decided, skipped, failed), skip and failure codes, order codes, `SIGNER_BUSY` in the last hour and day, the signer (held, waiting, entries waiting against 3), transactions by purpose with signed-to-final times, open transactions, each wallet's last check and last problem | An open tx at 60 s / 120 s (`tx_unknown`); a wallet 5 min past its next check |
| Server key | The grantee's INJ against `HALO_GRANTEE_MIN_INJ`, fees paid for owners today against `HALO_PAY_USER_GAS_GLOBAL_DAILY` and each wallet's against `HALO_PAY_USER_GAS_DAILY`, 7 days of fees | INJ under twice the floor / under it |
| AI and voice | Each lane's calls today against its own pool (`*_DAILY_CALLS`), the busiest wallet against its share, tokens a day, speech and spoken questions against `HALO_VOICE_*` and each wallet's share, the rounds' and example account's speech | Every cap at 80 % / 100 % |
| Hourly rounds | Members against `HALO_ROUNDS_MAX_MEMBERS`, the last 24 rounds: picks against `HALO_ROUNDS_SEATS`, filled, missed, refused, not filled and their codes, the call and the winner | Seats full is red: the next wallet is not seated |
| Alerts and backups | Watcher heartbeat, kill switch, who alerts reach, the chain stream, throttled reads, the newest app-DB copy (9l) and the database's size, alerts of the last 24 h by kind and of the last 7 days with what each means and what to do (section 8) | Heartbeat over 60 s; backup 2 h / 3 h old |

The figures it cannot know: the INJ each paid fee cost (`gas_paid` keeps the count, not the amount),
a deposit or withdrawal while a position is open and moving (the record cannot tell it from P&L, as
on the dashboard), and anything about a wallet the watcher has not read in 2 minutes beyond its
newest equity record. Times are UTC, and a day is the UTC day every cap counts.

## 10. Residual risks

Stated plainly. These are not fixed by anything in this repository.

- **You can lose the whole deposit.** A stop can fill worse than its worst price or fail in a
  fast or thin market. The watcher then closes at a wider price, which can still lose more than the
  previewed worst case. Nothing here promises a profit. An LLM is making the decisions.
- **The server holds a key that can trade every granted subaccount.** A compromised server or
  stolen grantee key can open bad trades until grants expire (30 days at most) or users revoke
  them. It cannot withdraw, but it can lose the deposit through trading.
- **A phished wallet signature** that the user approves despite the wallet's domain warning can
  start the agent or connect a Telegram chat to it.
- **One signing key, one tx at a time.** A stuck tx (`tx_unknown`) delays every user's protective
  transactions. `HALO_MAX_USERS` limits this. They do not remove it.
- **Single process, single SQLite file.** If the process is down, on-chain stops stay in place, but
  nothing replaces a missing stop or flattens. The database and its hourly copies (9l) are on
  one host: a lost disk loses both. An off-host copy is not set up.
- **Chain halts or a frozen oracle** stop triggers from firing. Entries are refused, positions can
  still move against the user.
- **Alerts go to one webhook, with no paging or delivery guarantee.** Someone has to be watching.
- **Revoking on the page stops the agent but not the on-chain grant.** The user must also do the
  "remove the grant" step, or wait for expiry.
- **A false headline can still produce a wrong market read.** Headlines reach the trading model only
  as closed-list values, so a headline cannot instruct it, but a false story can still push the
  market read the wrong way. Size, stops and limits stay in code either way.
- **Testing limits.** The test suites run on a mock chain. On-chain behaviour is only proven by
  `scripts/testnet_cases.py` and the gate above, on testnet, whose books and oracles differ from
  mainnet.

## 11. Mainnet house deployment (invited wallets only)

A second Compose project, `halo-trade-main`, runs the same code on Injective mainnet for a few house
wallets that the team funds itself. It is not a public launch: `HALO_ALLOWED_WALLETS` lists the only
wallets that may join, and the server refuses mainnet without it. Market: BTC/USDC PERP on
`injective-1`. TEST keeps running on testnet, with the chat that acts and the example account.

It shares nothing with TEST but the host's Traefik (`compose.mainnet.yaml`): its own checkout and
`.env`, volumes (`halo-trade-main_*`), grantee key, image (`halo-trade-main-server`), router and
Telegram bot. It runs no market database; TEST's collector already records the mainnet book.

In order, each step by the person named:

1. **Team:** choose the host name and add its A record, DNS only, pointing at this host (Traefik's
   TLS challenge cannot pass a proxy). Create a second Telegram bot in BotFather for alerts and
   owners (one bot can have one webhook, and TEST's points at TEST).
2. **Operator:** make a checkout of the reviewed commit for the deployment, and its `.env` from
   `.env.mainnet.example` (mode 600) without `HALO_ALLOW_MAINNET` yet. Build:
   `M="-p halo-trade-main -f compose.yaml -f compose.mainnet.yaml"`, `docker compose $M build server`.
   It may run on another host than TEST, one that stays up, since its stops are placed by this server.
   Then the checkout there is a `git archive` of the commit, and the image is built on the TEST host
   (`docker build` with the same build args) and loaded there (`docker save | ssh <host> docker load`),
   so a build never takes the live host's CPU.
3. **Operator, with the team's yes:** generate the mainnet grantee key in the new volume, as in
   section 4 with `docker compose $M run --rm --no-deps -T server ...`. It prints the address. Put it
   in `HALO_EXPECTED_GRANTEE_MAINNET`; check the market id on the Injective explorer.
4. **Team:** send mainnet INJ to the grantee: it pays every order's gas and, with
   `HALO_PAY_USER_GAS=on` (9q), each owner's deposit, grant and revoke. 5 INJ covers 100 owners for
   weeks. Owners then need only USDC on Injective (the market's quote,
   `erc20:0xa00C59fF5a080D2b954d0c75e46E22a0c371235a`), which they can bring in from another chain
   in the deposit step (9n).
5. **Team:** list the invited wallets (the Trading Cup whitelist's Bitget Wallet addresses) in
   `HALO_ALLOWED_WALLETS` and set `HALO_ALLOW_MAINNET=yes-real-money`.
6. **Operator, with the team's yes:** `docker compose $M build server` (the pins are build args), then
   `docker compose $M up -d --no-build --no-deps server app-backup`. Check `https://<host>/v1/health`,
   `/onboard/config` (`network` mainnet, `invite_only` true, the pinned grantee) and the logs.
7. **Team, in Bitget Wallet:** a team wallet on the list signs in, deposits, allows trading and starts its agent.
   The first one with the minimum deposit (gate item 7, section 6). Turn its public record on.
8. **Operator:** watch the first decision, the first order and its stop on the explorer. Stop with
   `scripts/ops.py pause` against the mainnet volume if anything is off; closes are never blocked.

Limits for this stage: deposits 50 to 200 USDC a wallet, 400 at most in an account, up to 100 wallets.
With 3% risk a trade, a 6% daily and a 30% overall loss limit, the planned worst case is about a
third of what is deposited, more if a stop fills badly in a fast market.

Known gaps, accepted for invited house wallets and to close before anyone else is invited:

- The grantee key is a file on this host, not in a key service.
- `traefik-public` is shared with the other services on its host. A public mainnet launch needs its own edge network
  or host.
- One host, no off-host copy of the database (section 10).
- A wallet taken off `HALO_ALLOWED_WALLETS` can still sign in to stop, close and revoke, but cannot
  start again. An agent already running keeps running until its owner or the operator stops it.
