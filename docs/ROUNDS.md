# Hourly rounds (2026-12-04)

Every hour two characters take opposite sides of BTC, and each joined wallet picks one. The server
opens the position, protects it with a stop on chain and closes it at :50. Off unless `HALO_ROUNDS=on`.
Code: `rounds.py` (rules, store, loop), `rounds_api.py` (routes), `Service.round_enter`,
`limits.ROUND_CHECKS`, the page's `web/src/rounds.js`. Everything in `docs/SPEC.md` about the
transaction machine, stops, closes and the watcher holds unchanged.

## The hour (UTC)

| When | What |
|---|---|
| :00 | The round opens. Mio takes the side the hour that just ended moved (up or flat: long, down: short); Lobi takes the other. Their lines are fixed words around that move. |
| :00 to :10 | Joined wallets pick long or short, one pick per wallet per round, at most `HALO_ROUNDS_SEATS` (150) a round. Each pick is queued. |
| from :00 | Picks are entered one at a time, in the order they came, through the one signer. A pick not reached by :20 is `missed`. |
| :10 | Picks close. The mark now (`pick_mark`) is what the characters are judged from. |
| :50 | Closing starts, in the order the positions were entered, so all are shut before funding settles on the hour. The mark now is `close_mark`; `winner` is whoever's side the move from :10 to :50 favoured (`draw` when flat). |

`HALO_ROUNDS_FROM` names the first round's hour (`2026-12-06T03`); `HALO_ROUNDS_SKIP` names hours
with no round (`2026-12-09T18,2026-12-09T19`). Both are refused at start unless written that way.

## The position

- **Size**: the balance (the lower of equity and available) × `HALO_ROUNDS_SIZE_MULT` (2) × the
  operator's `HALO_INTERNAL_CAP` (0.98), never above `HALO_MAX_LEVERAGE`, rounded down to the quantity
  tick. The owner chooses neither size nor leverage.
- **Entry**: one market order, worst price `mark ± HALO_COLLAR`, the agent's own entry path
  (`tx.send` → `advance`). No fill inside the collar means no position (`not_filled`).
- **Stop**: reduce-only, `HALO_ROUNDS_STOP_PCT` (5%) from the mark at entry, placed as soon as the
  entry fills, exactly as for the agent (hard rule 3: no stop, flatten). No take-profit.
- **Close**: `Service.close`, never blocked by a limit. A close still unresolved after a minute is asked
  for again; the watcher's own close and stop handling go on underneath.

## Entry checks (`limits.ROUND_CHECKS`)

The agent's checks, in the same order and the same functions, except:

- **Status**: the wallet's AI agent must be off (`paused`). An agent that is on refuses the entry with
  `AGENT_RUNNING`. Joining refuses it too, and starting the agent refuses a wallet in the rounds
  (`IN_ROUNDS`): the two never trade one wallet.
- **Daily loss**: only what was lost today, flat: `HALO_ROUNDS_DAILY_LOSS` (10%) of the UTC day's
  start. The agent's rule also holds a new entry's worst case against what is left of the day; with a
  fixed size one losing round would end the day, so a round does not use it.
- **Not used**: the observation, the stop/take-profit menu, the cooldown after a loss, the take-profit
  distance. Drawdown (30%), the equity cap, size, balance and book depth on both sides still apply.

The signer refuses an entry for a wallet that is not `active`, as before, with one exception: a
round's own entry (its ticket is `round:<hour>:<user>`) for a `paused` wallet still in the rounds.
Leaving the rounds stops a waiting round entry the way stopping the agent stops the agent's.

## Joining and picking

1. Joining needs a wallet that finished `/onboard/complete` (deposit and grant proven), with its agent
   off, on the invite list where there is one. The page creates the wallet first if needed.
2. The wallet signs the `rounds` statement (EIP-4361, through `/onboard/start` action `rounds`), which
   states the size multiple and the stop. `POST /rounds/join` checks it, the grant and the balance, the
   member cap (`HALO_ROUNDS_MAX_MEMBERS`) and the slots (`HALO_MAX_USERS`: an active member holds one,
   like a started agent), and returns a token good for 24 hours. Only its sha256 is kept.
3. `POST /rounds/pick {eth_address, token, round_id, side}`: the current round, before :10, one per
   round, no open position, agent off, a seat left. Refusals are codes (`PICKS_CLOSED`,
   `ALREADY_PICKED`, `ROUND_FULL`, `POSITION_OPEN`, `AGENT_RUNNING`, `NOT_JOINED`).
4. `POST /rounds/me {eth_address, token}`: membership, the latest 12 picks with their trade (entry,
   stop, exit, result, why it ended), and the open position from the newest read the server already
   holds (no read of its own).
5. `POST /rounds/leave`: no more picks, a queued pick is dropped, an open position still closes at :50.
   Revoking access leaves the rounds too.

The token can do nothing but open the round's fixed position in its own wallet, read that wallet's
picks and leave. It never withdraws, never changes size, never starts the agent.

`GET /rounds/now` (public, per-client limit): the round now with its phase, sides, the move behind
Mio's side, marks, winner and pick counts, whether one is due this hour, the next round's start, the
last 12 rounds and the characters' tally.

## Pick states

`queued` → `entering` → `entered` → `closing` → `closed`; or `missed` (not reached by :20, or left),
`refused` (an entry check said no: `code`), `not_filled` (the entry did not fill or failed: `code`).
Every step is read back from the intent and trade rows, so a restart carries on; an entry cut off
after its intent was written is found again by its ticket, one cut off before is `not_filled`.

## Throughput

One signer, one transaction at a time: an entry is two transactions (order, stop), a close one or
two. About 1.7 s each was measured on testnet, so about 150 entries fit between :00 and :10 and the
rest of the queue runs to :20. Putting several wallets' orders in one transaction is the next step
if more are needed.
