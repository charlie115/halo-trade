# halo-trade MVP specification

An AI agent trades one Injective perpetual market through this service. The agent holds no chain
key. It reads state, previews and submits intents. The server sizes the position, re-checks limits,
signs through a trade-only AuthZ grant, and places the stop as an on-chain conditional order.

`docs/HOSTED_SPEC.md` describes the hosted agent and overrides this file where they differ. The
`/v1/*` agent API below remains in the code but no token is issued for it.

Shares nothing with HaloArena: separate repo, DB, network. Market: BTC/USDC PERP (config).

Authoritative shared code, do not fork or redefine: `src/halo_trade/contracts.py`,
`src/halo_trade/chain/base.py`, `src/halo_trade/db.py`, `src/halo_trade/config.py`.
If you need a change there, make the smallest additive change and say so in your report.

## Hard rules (these are the product)

1. No chain key in the agent. No endpoint accepts a raw transaction, address or calldata.
2. Size, leverage, stop price and limits are computed and enforced by server code. A number in the skill text is documentation only.
3. Every position has a reduce-only on-chain stop. If the stop cannot be placed, flatten immediately and verify the flatten.
4. Any failure ends in no new risk. Never invent an action. `POST /v1/close` is never blocked by a limit.
5. One entry intent per (user, 15-minute window). A ticket is single-use. Missed windows are never replayed.
6. Sign once. Persist tx bytes, hash, sequence and timeout_height BEFORE broadcast. On a transport error re-broadcast the SAME bytes only. "Unknown" is resolved by `timeout_height`: included => final; latest height > timeout_height and not found => not executed. Only then may a new tx be built. Never use `MsgBatchUpdateOrders` for entry+stop. One in-flight tx per signing key. Every user shares that key: when several flows wait for it, a stop, a flatten or a close signs first, a take-profit or a cancel next, a new entry last, and at most three new entries wait (one more is refused unsigned as `SIGNER_BUSY`).
7. `cid` is deterministic and is for matching only, never for dedupe: from the receipt of the decision
   that opened the trade and the leg (RUNBOOK 9i), or from (user, window, leg) for an order with no
   decision behind it.
8. Error responses carry codes and limit values only, never commands or free text from third parties. State contains numbers and enums, no external text.
9. All money math uses `Decimal`. Prices and quantities are rounded to market ticks, in the direction that cannot increase risk.
10. No telemetry, no third-party calls other than Injective endpoints and the optional alert webhook.

## Time

`window_id = floor(now_ms / 900000)`. Inject the clock (`now_ms` argument or a `Clock`), never read wall time inside pure logic.

## Agent API (Bearer token; token stored only as sha256)

| Call | Behaviour |
|---|---|
| `GET /v1/state` | `StateOut`. Issues a fresh `observation_id` for this user and window. Blocked reasons are listed, it never errors for a limit |
| `POST /v1/preview` | `PreviewIn` -> `PreviewOut`: quantity, stop price, take-profit price, worst loss, ticket valid 30 s. Runs all entry checks. No side effects except the ticket and the decision log |
| `POST /v1/submit` | `SubmitIn` -> `SubmitOut`. Executes the ticket. Same ticket again returns the stored result |
| `POST /v1/close` | `CloseIn` -> `SubmitOut`. Reduce-only market close, cancels remaining stop and take-profit. Never blocked by a limit, the kill switch or the rate limiter. A failing close is retried at most 3 times per minute; calling it again within that minute does not buy more attempts |
| `GET /v1/health` | Liveness, no token. Reports the age of the watcher heartbeat |

Error body is always `ErrorOut` with HTTP 4xx/5xx. `outcome`:
- `rejected`: nothing happened, the agent may try a new decision in a later window
- `failed`: attempted and definitively did not take effect
- `unknown`: result not yet known. The agent must NOT retry; next cycle reads `/v1/state`

Rate limit per token: 60 requests/min -> `RATE_LIMITED`.

## Entry checks (order matters, all in `limits.py`, pure functions, each has a test proving it rejects)

Kill switch (`PAUSED`), user status, grant valid (`GRANT_MISSING`), grantee gas balance at or above `HALO_GRANTEE_MIN_INJ` (`GRANTEE_LOW_GAS`, never blocks a close), market data fresh < 30 s (`MARKET_UNAVAILABLE`, also when either side of the book is empty, or at state and preview when there are too few closed hourly candles or the newest is over 2 h old; `as_of_ms` is the older of the block header time and the oracle's own timestamp), observation exists, belongs to user, same window, age < 120 s (`STALE_OBSERVATION`), intent menu valid and stop price above zero (`INVALID_INTENT`), no open position (`POSITION_OPEN`), window unused (`WINDOW_USED`), cooldown (`COOLDOWN`), daily loss, including `worst_loss` having to fit the remaining day budget (`DAILY_LOSS_LIMIT`), drawdown (`DRAWDOWN_LIMIT`), over equity cap (`OVER_CAP`), take-profit distance >= `MIN_TP_COST_MULT` x round-trip cost (`TP_TOO_CLOSE`), size, at the mark and at the stop's worst price (`SIZE_TOO_SMALL`), balance (`BALANCE_TOO_LOW`), depth on both the entry and the exit side (`BOOK_TOO_THIN`).

At submit, repeat the checks with a fresh snapshot, plus ticket valid (`TICKET_EXPIRED`, `TICKET_USED`), drift `abs(mark_now - ticket.mark) / ticket.mark <= DRIFT_MAX` else `STALE_DECISION`, and risk growth: with `worst_entry_now = mark_now * (1 +/- COLLAR)`, `qty * (worst_entry_now - stop)` (sign-adjusted) must not exceed `MAX_RISK_GROWTH` x `qty * abs(worst_entry_at_ticket - stop)`, where `worst_entry_at_ticket` is the ticket's mark with the same collar, else `STALE_DECISION`. A submit refused by any of these burns the ticket and uses up the window. Default `DRIFT_MAX` is 0.0025, half of `MIN_STOP_PCT`; default `MAX_RISK_GROWTH` is 1.5.

## Sizing (`sizing.py`, pure)

```
risk_amount   = min(equity * RISK_PER_TRADE, day_left)
day_left      = max(0, equity - day_start_equity * (1 - DAILY_LOSS))   what is left of today's loss limit
stop_distance = max(stop_atr * atr_1h, mark * MIN_STOP_PCT)
stop_price    = mark - stop_distance (long) | mark + stop_distance (short)
entry_worst   = mark * (1 +/- COLLAR)                  rounded so it never leaves the collar
stop_worst    = stop_price * (1 -/+ STOP_WORST_PCT)    rounded so it never exceeds STOP_WORST_PCT
worst_loss(q) = q * abs(entry_worst - stop_worst) + q * (entry_worst + stop_worst) * taker_fee
qty           = risk_amount / worst_loss(1)
qty           = min(qty, equity * MAX_LEVERAGE * INTERNAL_CAP / mark)
qty rounded DOWN to quantity tick; notional must be >= market min notional
margin_needed = notional / MAX_LEVERAGE  must be <= available
tp_price      = mark +/- take_profit_atr * atr_1h, or none
```
`RISK_PER_TRADE` is a budget for the worst case: entry filled at the collar, stop filled at its worst price, the taker fee on both legs. So `worst_loss(qty) <= risk_amount`; the leverage cap and the rounding can only shrink it.

Defaults: `HALO_RISK_PER_TRADE` 0.03, `HALO_COLLAR` 0.003, `HALO_STOP_WORST_PCT` 0.015, `HALO_CLOSE_WORST_PCT` 0.03, `HALO_DRIFT_MAX` 0.0025, `HALO_DAILY_LOSS` 0.06. The rest are in `config.py` and `.env.example`.

Stop price rounds so that the stop distance does not grow. Worst price for a market entry is `mark * (1 +/- COLLAR)` and must also respect depth. Stop worst price is `trigger * (1 -/+ STOP_WORST_PCT)`. A reduce-only close or flatten takes `mark * (1 -/+ CLOSE_WORST_PCT)`, wider than a stop because getting out matters most.

## Execution flow

1. Insert the intent in one `BEGIN IMMEDIATE` transaction under `UNIQUE(user_id, window_id)`.
2. Build, persist, broadcast the market entry. Resolve the outcome through the tx machine.
3. Confirm the position from chain state. Partial fill: use the actual position quantity.
4. Build, persist, broadcast the reduce-only STOP order sized to the actual quantity, in a separate tx from the entry (a market entry + reduce-only stop in one tx is rejected by the chain with code 81). A TAKE, if requested, goes in its own tx once the stop is live. It is best effort: a failure raises `take_failed` and never flattens.
5. If the stop is not live: retry once with a fresh tx after the previous is final, then flatten with a reduce-only market order and report `STOP_FAILED_FLATTENED`. A stop whose trigger the mark has already passed would be refused, so that case flattens at once. Any failure on the way to a live stop other than a transport outage counts as "stop not placed" and raises an alert. Code 97 on a retry means the earlier stop is still live: re-read, do not flatten. When the last flatten is final and the position is still open, one fresh stop attempt goes out before the next flatten.

Intent stages: `entry_pending -> entry_sent -> entry_filled -> stop_pending -> protected -> closed`; terminal alternatives `rejected`, `failed`, `flattened`. While unresolved the stage stays where it is and the intent's outcome is `unknown`.

## Watcher (`watcher.py`, every `WATCH_INTERVAL_S`, also on startup)

- Resolve txs in `signed`/`sent` state; resume intents from their persisted stage. Restart must never rebroadcast a closed window's entry.
- For each active or paused user, and any user with an open intent: position without a live stop covering its whole size for more than `STOP_GRACE_BLOCKS` blocks: replace it, else flatten. Past grace this always raises `stop_missing`, whatever stage the intent is in. A position with no intent has no known stop price, so past grace it is flattened.
- Position exists and mark is beyond the stop trigger for more than `STOP_GRACE_BLOCKS` blocks (trigger failed on a thin book): reduce-only market close.
- No position but stop/take orders remain: cancel them. Position closed: write `trades`, cooldown after a stop and after any other exit that lost money except a take-profit. A position counts as closed on two flat reads at increasing heights, or one read at or past our own landed close; a read at a height already passed is ignored.
- Equity snapshot every 60 s. A balance move > 1% between snapshots that are both flat or both in a position, balance being equity without unrealized pnl, is a deposit/withdrawal: rebase day-start and peak against the last non-zero balance. Not while realized pnl can be in the difference: a trade closed since the last snapshot, or an open intent whose position is gone or changed size. Withdrawing everything and redepositing clears nothing. `scripts/ops.py reset-risk USER_ID` resets a user's baselines by hand.
- Alerts: stop missing, flatten happened, unknown unresolved > 2 min, watcher heartbeat stale, grant lost, grantee gas low, close attempts exhausted, take-profit failed.
- At most once an hour, delete observations older than 7 days and tickets older than 7 days that are used or expired.
- Each user step and the whole grant check run under a time limit, so a hung call cannot stall the tick. Protective txs are limited to `RETRY_LIMIT` per user per `RETRY_WINDOW_MS`, and fewer while the grant is bad.

## Chain reads

Every chain call has a deadline and raises `ChainUnavailable` past it. Heights on account reads come from each response's `x-cosmos-block-height` header, and an account read is only as new as its oldest response. The position's mark is carried on the account read, so the stop, close and flatten paths depend neither on the book nor on the display-only oracle field. The market's candles come from `HALO_CANDLE_NETWORK` (default `HALO_NETWORK`); on testnet it may be set to mainnet to read the same ticker's candles, read-only, because the testnet chart API has almost none. `HALO_TX_TIMEOUT_BLOCKS` defaults to 20. One grantee key serves all users for the MVP; users are staggered by cron minute.

## Onboarding (web page plus `/onboard/*`)

1. Connect a wallet: Bitget Wallet only (the Trading Cup counts one Bitget Wallet address per person). Where `HALO_REOWN_PROJECT_ID` is set, a computer goes straight to Bitget Wallet's QR code in Reown's AppKit (WalletConnect) and the browser extension is not used unless `HALO_WALLET_EXTENSION=on`; a phone opens the page inside the Bitget Wallet app's own browser or hands over to the app from its own browser. Without a project the extension is a computer's way in. Every way gives the page the same EIP-1193 provider, so every later step is the same.
2. Prove address ownership: the page asks the wallet to `personal_sign` a server-issued EIP-4361 (Sign-In with Ethereum) message, so the wallet can check the domain itself. The statement says plainly that the signature can issue a trading token, for this site only.
3. Deposit USDC into the dedicated subaccount (`MIN_DEPOSIT_USD`, default 50, to `MAX_DEPOSIT_USD`, default 200). At $20 some stops fall under the market's minimum size.
4. Sign one trade-only AuthZ grant: two typed exchange authorizations, market and conditional orders plus cancel, limited to the subaccount and the single market, with no transfer permission (`docs/GRANTS.md`).
5. `POST /onboard/complete` verifies grant and balance on chain and creates the wallet stopped. Starting the agent is a separate, signed step (`docs/HOSTED_SPEC.md`).

Limits and rules:

- `MAX_USERS` slot rules are in `docs/HOSTED_SPEC.md`.
- Challenges are keyed by (address, action) and sessions are stored apart from them: `/onboard/start` from anyone can never disturb another action's pending signature or a verified session. Each is single-use.
- `/onboard/start` is limited per client for addresses not yet in `users`; the cap on pending challenges never applies to addresses already in `users`, so they can always pause or revoke. `/onboard/status` is limited per session and reads the chain at most every 10 s per address.
- A request body above 16 KB gets 413 whether or not it declares a length. Every string field has a maximum length.
- The client address used for limits is the socket peer unless `HALO_TRUSTED_PROXY` (comma-separated IPs/CIDRs, default none, never `*`) names the proxy in front of the service. `FORWARDED_ALLOW_IPS=*` is refused at startup too.
- The server refuses to start with a `HALO_PUBLIC_BASE_URL` that is not `https` (unless localhost) or holds anything but scheme, host and port; on mainnet it also needs the `injective` backend, the grantee key and `HALO_ALLOW_MAINNET=yes-real-money`.
- The page derives the Injective address and subaccount itself and refuses a mismatch from the server. The allowed authorizations, the market id and the expected grantee per network are compiled in at build time (`HALO_EXPECTED_*` build args); a mismatch is refused, as is mainnet with none compiled in. Grant expiry is capped at 30 days on the client.
- **Bitget Wallet only.** The chooser offers Bitget Wallet alone; no other injected wallet (`window.ethereum`) is ever used. Before an Injective signature the page moves the wallet to the chain it signs for (Ethereum on mainnet, Sepolia on testnet); a wallet that does not know that chain is offered it once (`wallet_addEthereumChain`). AppKit lists Bitget Wallet alone, and a wallet app that scans its code under another name is disconnected and the chooser says why. Each sign-in records the wallet app as it names itself (`wallet_apps`: `bitget-extension`, `bitget-app`, or a WalletConnect app's name): a record for counting, not a proof.
- AppKit is loaded only when "WalletConnect" is chosen (or when the tab was connected that way), so the first load is unchanged. With a project set, the page's security policy names Reown's relay, node, wallet list, typeface and Verify frame, allows AppKit's five `<style>` texts by hash and inline style attributes, and is otherwise as before: scripts from this site only, no wildcard source. Without a project it names none of them. AppKit offers only what goes through WalletConnect here: the page reaches extensions itself, and analytics, email and social sign-in, swaps and on-ramp are off.
- Users can pause or revoke. If the server revoke fails, the page still offers the on-chain "remove the grant" step. On chain, the grant can always be removed from any Injective wallet.

Residual risks: a hostile page, which the build-time checks do not help against if the attacker serves it, and a phished wallet signature that the user approves despite the wallet's domain warning.

## The fee of the owner's own transactions (`POST /onboard/gas`, off unless `HALO_PAY_USER_GAS=on`)

The deposit, the grant, the revoke and a withdrawal are signed by the owner's wallet, and each needs a network fee in INJ, which a new owner often does not have. With this on, the site pays it through Injective's fee delegation: the page sends the typed data it is about to have the wallet sign, with the grantee named as the fee's `payer`; the server checks it and signs the same typed data as the payer; the transaction carries the payer and its signature in its web3 extension, and the chain takes the fee from the grantee. The page asks before the wallet's prompt, so a refusal costs no extra prompt: the wallet then pays from its own INJ, as before.

- **What the server signs**: only the page's own four transactions, for the signed-in wallet: its deposit to or withdrawal from its own trading account in the market's quote token, its grant of exactly this site's trade-only access to this grantee for this market, or the revoke of it. The payer must be the grantee, the fee at most 0.001 INJ for at most 700,000 gas, the memo empty, the chain this network's. Each wallet has `HALO_PAY_USER_GAS_DAILY` (12) a UTC day, everyone together `HALO_PAY_USER_GAS_GLOBAL_DAILY` (2,000). Each signature is a row in `gas_paid`.
- **Why it cannot be turned against us**: the chain rebuilds the typed data from the transaction and checks the payer's signature against it, so a signature fits only the transaction it was made for. The worst is paying the fee of one of those four transactions for the wallet that asked.
- **Not a fee grant**: Injective's route for typed-data (MetaMask, Bitget Wallet) transactions takes fees without looking at cosmos fee grants. Both were tried on testnet on 2026-12-04; only the delegation worked.

## Bringing USDC from another chain (`/bridge/*`, off unless `HALO_BRIDGE=on`)

A wallet with USDC, USDT or ETH on another chain brings it to Injective inside the deposit step: it signs on the chain the funds are on, and the USDC arrives at the same address on Injective. The server holds no key and never the money. Routes: Circle's burn-and-mint (CCTP, through Skip Go) from Arbitrum, Base and Ethereum, free and slow; deBridge from BNB Chain (mainnet only, with its flat fee shown); LI.FI from Arbitrum and Base (mainnet only, about 0.3%): the same USDC in seconds when the reader ticks "the quick way", and USDT or ETH swapped into USDC on the way. On the test network: Circle's from Arbitrum, Base and Ethereum Sepolia.

- All four calls need the wallet's session. `POST /bridge/sources`: what the wallet holds on each source chain, and its last transfers. `POST /bridge/quote`: a transfer to sign. `POST /bridge/sent`: the transaction's hash. `POST /bridge/status`: where it is.
- **One step for the reader.** The block picks the source holding the most and an amount (what the wallet lacks for the smallest deposit, or else what the account still has room for), and asks for the cost by itself once the block is open, again when the source, the amount or the way changes (after 0.7 s of no typing). The reader's step is Send; the wallet then asks once or twice on the source chain.
- **From the agent's chat.** Asked to bring or swap funds in, the agent calls `propose_bring`, which reads the wallet's balances on the source chains (no quote, nothing stored) and hands the page a card: the source, an amount if the owner named one, and whether the quick way was asked for. The card drives the same transfer as the block: the page asks for the cost, shows it, and the wallet signs on "Sign in your wallet". When the USDC has arrived the card offers to deposit what the account may take, signed like the Deposit button. A newer card replaces an older one; a transfer already on its way is shown, not replaced.
- **Nothing reaches the wallet unchecked.** A provider's answer is handed over only if: it goes to a contract on our list (`bridge.CONTRACTS`), the calldata holds the wallet's own address, the destination is USDC on Injective, it is one plain transfer, the amount out is within what a route may keep (1% Circle, 3% deBridge, 1.5% LI.FI, flat fees apart and capped), and the approval is of exactly the amount to that contract. Anything else is `BRIDGE_UNAVAILABLE` and no row is written. The page asks no provider itself, so its content security policy is unchanged.
- **LI.FI's transaction is read word by word.** It is one call to LI.FI's contract (`swapAndStartBridgeTokensViaPolymerCCTP`), and what it will do is taken from its calldata, not from LI.FI's description of it: the receiver is the wallet, the chain is Injective, what crosses is the source chain's USDC, nothing is called after arrival, no other kind of receiver is named, leftovers go back to the wallet, and what is taken from the wallet is the amount, once. The least that can arrive (what crosses at worst, less both fees in full) is computed from the same words and is what counts as arrival.
- **A coin is valued by its chain's own price.** ETH is not a dollar, so the limits and the cost check need its worth: Chainlink's ETH / USD feed on the source chain, read from that chain's node. A feed that cannot be read, or whose price is over an hour old, leaves the coin out of the list and refuses a quote for it; LI.FI is not asked. The coin goes with the call itself (no approval), and the page keeps 0.0003 ETH back for the network fee.
- **One row per transfer** (`inflows`): `quoted` → `sent` → `arriving` → `arrived`, or `failed`, or `check` (needs a person). A reported transaction is compared with what that row handed out (sender, contract, calldata hash) before it counts as sent, so a transfer not made here cannot be claimed.
- **Arrived means read on Injective.** The provider names the Injective transaction; the row is `arrived` only when that transaction's own receipt, read from Injective's node, shows at least the quoted minimum of USDC transferred to the wallet. One Injective transaction can count for one row only.
- Limits: `HALO_BRIDGE_MIN_USD` to `HALO_BRIDGE_MAX_USD` a transfer (deBridge from `HALO_BRIDGE_DEBRIDGE_MIN_USD`, LI.FI from `HALO_BRIDGE_LIFI_MIN_USD`), `HALO_BRIDGE_WALLET_DAILY` sent a day and three on the way at once per wallet, per-session rate limits. A quote lasts 3 minutes.
- A background pass follows transfers nobody is watching, so a closed page changes nothing. A transfer past its time (3 h Circle, 1 h deBridge or LI.FI) becomes `check` with an `inflow_check` alert, and is still looked up for 48 h in case it lands.
- **A signed send is never offered twice.** Once the wallet has signed the send, the page shows it as sent until the server has it, offers only to tell the server again, and keeps its hash in the browser for a reload or a new sign-in. The server takes a report up to a day after the quote ran out (checked like any other). A reported transaction the source chain has not heard of after 30 minutes may have been sped up in the wallet: the same call from the wallet to the same contract, found by the token's move, is followed instead; failing that the row fails with an `inflow_unseen` alert. A transfer whose route or node cannot be read still reaches `check` on time.
- **What the wallet cannot pay is said first.** A route with a flat fee in the chain's coin (deBridge) is quoted only when the wallet holds the fee and the network's for its steps (`FEE_SHORT`, with the figure, otherwise). Without our own LI.FI key one wallet takes at most 15 LI.FI quotes in two hours, and after LI.FI refuses for being asked too often it is left alone for 10 minutes (`ROUTE_BUSY`, alert `bridge_lifi_limited`).
- Not done here: paying the user's gas on Injective, and telling a transfer in from the same money going round (the stats show what arrived, not what stayed).

## Hourly rounds (`/rounds/*`, off unless `HALO_ROUNDS=on`)

`docs/ROUNDS.md`. Each hour two characters take opposite sides, joined wallets pick by :10, the server
enters each pick through the same entry, stop and close path as the agent (size and stop from the
round's rules, `limits.ROUND_CHECKS`) and closes at :50. A wallet is in the rounds or runs its agent,
never both; the signer takes a paused wallet's entry only for its own round while it is a member.

## Public stats (`GET /stats.json`, `GET /stats`)

Aggregate only: funded wallets, total deposits, cumulative and 24 h volume, trades, positions open, stop coverage percent, last fills with explorer links (tx hash only). With USDC bringing on (or once used), `brought`: USDC that arrived through this site, transfers, wallets, how many of those wallets opened an account, by source chain, and the newest arrivals as a transaction link on each chain. No token, no per-user PII. The linked transactions are public and show the wallet that traded.

## Public record (`GET /record/<address>`, `about.json`, `receipts.json`)

Off until the wallet's owner turns it on with their session, and off again when they revoke. It
serves the wallet's receipts exactly as stored and where Injective keeps its side; the page checks
them and adds up Injective's own figures in the browser. The server computes no result for it
(RUNBOOK 9i).

## Strategies (`/strategies`, `/strategies/<id>`, `/strategies/tree`; `list.json`, `about.json`, `tree.json`, `publish`, `retire`)

A strategy is a preset with its rule settings: direction, stop-loss and take-profit, filters and
how often it checks. Its id is 16 hex characters of a SHA-256 of those settings, so the same rules
are one strategy and one page whoever sends them; the first wallet to publish them is the author.
Risk limits are never part of it: whoever applies it keeps their own. Publishing needs a signed-in
wallet, not a deposit. The preset as designed cannot be published (everyone's), three may be up per
wallet, 300 on a server. Names and descriptions are plain text with no links or addresses, and no
model reads them. Its page replays the rules on the last 7, 30 or 90 days and on prices after it
went up (rules only, 100 USDC, the server's default limits). It counts wallets whose runs started
those rules after it went up, running or not. A strategy can name the one it was made from. The
author can retire it (the page stays); the operator can hide it (`scripts/ops.py hide-strategy`).
A wallet applies one from `/?strategy=<id>`, signing the same message Start signs.
Its page is one screen: where it came from, its name, what it changed as short chips (each change
carries the editor's values, `from_value`/`to_value`), one result card, and Apply, Make your version
and Share; all rules, older replays and how it is measured are folded. The result card (`result`)
replays its rules against the ones it was made from (its parent, or its preset as designed) and
against holding BTC, all on the same prices from 100 USDC: over its stretch since it went up, or the
last 30 days while that is under an hour. "Make your version" shows direction, stop and target first
(the rest under More rules), one line of 30-day result, and a wallet sign-in there (no deposit) to
publish it with `parent` set. The tree hangs every strategy under its parent, or its preset when there
is none or the parent was hidden; the newest 20 carry their result since they were published ("No trades yet" when none). A wallet's
dashboard names the published strategy its settings are (`/onboard/agent` `shared`).

Making a strategy by talking (`POST /strategies/studio`, studio.py): on a strategy's page ("Make
your version") and on the list ("Make a strategy", from a preset), a signed-in wallet with no deposit
says what it wants and a model picks it off the same menus. It has two tools only: `propose_rules`
(checked here with `tuning.apply`; the rule rows only, never a limit) and `note_missing` (kept in
`studio_requests` without the wallet, one a message). It is told to state no result: the page's
numbers come from the replay. The page holds the conversation (8 turns) and the draft; the server
keeps neither. Each wallet has `HALO_CHAT_DAILY_LIMIT` messages a day there (`studio_usage`), and all
of them `HALO_STUDIO_DAILY_CALLS` model calls a day (llm lane `studio`, under the service user).
Before a wallet is connected, the same conversation goes to `POST /strategies/studio/try`: 10 messages
a day and 6 a minute per address (kept in `studio_usage` only as `guest:<hash>`), and all visitors
together `HALO_STUDIO_GUEST_DAILY` (200; 0 asks every visitor to connect a wallet). Past those it
answers `STUDIO_SIGN_IN`, and the page connects the wallet on the next message. Publishing always
takes the wallet.

A link to a strategy's page (`/strategies/<id>`) is served with its own title and the tags a pasted
link is previewed from: "<name>, made from <parent or preset>", what it changed from there in the
editor's words, its author's line, and one card image for every strategy (`/share/card.png`, drawn
from `share/card.html`). A strategy taken down, or none, gets the plain page.

The result card leads with the stretch since publishing. While that is under an hour, or while
neither side has traded in it, it shows the last 30 days instead and says why (`recent_because`
"new" or "quiet"), with each side's trade count and deepest fall beside its result.

## Words on screen

One idea, one word. What a visitor reads first uses these; the technical words stay inside "How
to check this yourself" folds and definitions, where each is explained once.

| The idea | On screen (English) | In speech (Korean) | Kept for the folds |
|---|---|---|---|
| A decision's fingerprint went onto Injective with its order, so no one can change it unseen | locked, locked on Injective | 잠김, 인젝티브에 잠겨 있음 | fingerprint (SHA-256), memo, seal (the drawing) |
| One saved item: a decision, a start or a stop | entry; "decision" when it is one | 기록 | receipt, record N |
| One buy or sell Injective carried out | buy or sell, buys and sells | 매수·매도 | fill |
| What the server may do for a wallet | trading access | 거래 권한 | grant, grantee, authz |
| Everything that decides how the agent trades | settings, settings code | 설정 | manifest, strategy fingerprint |
| The line that shows the lock on a decision | Proof | 증거 | receipt |
| Rules someone made from a preset and put up for anyone to apply | a strategy, made from Trend | 전략 | strategy id |

Never coin a new word for an idea already in this table.

## Decision log

Every state, preview, submit and close that reaches the service writes a row to `decisions` (payload JSON), except a close that finds no position (`NO_POSITION`), where nothing was attempted. This is the future replay dataset. Never log tokens.

## Validation

Docker only: `docker compose -p halo-trade -f compose.yaml --profile test run --rm --build test`. Do not run plain `docker compose up`, do not touch any container, volume or network that is not in project `halo-trade`, never `docker system/volume prune`.
Every rule above needs a test that fails if the rule is removed. Tests run against `chain/mock.py`, which must enforce Injective's documented behaviour (see `chain/base.py` docstrings).
Mainnet transactions are out of scope for all code tasks here: nothing in tests or scripts may broadcast to mainnet.
