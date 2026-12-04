# Hourly rounds: Battle Mio (2026-12-04)

Every hour Mio makes a bold call on BTC and dares the viewers; each joined wallet rides with her (her side) or fades
her (the other side). Lobi is the commentator and takes no side. The winner is stored as `mio` or `lobi`, `lobi`
meaning the side against Mio (the faders). `/rounds/me` gives each wallet's record against her (`battle`) and each
pick's outcome (`battles`: beat, with, lost, draw); `GET /rounds/board` lists who beat her most and who won most with her. The
server opens the position, protects it with a stop on chain and closes it at :50. Off unless
`HALO_ROUNDS=on`. Code: `rounds.py` (rules, store, loop, the debate's checks and fixed lines),
`rounds_api.py` (routes), `Service.round_enter`, `limits.ROUND_CHECKS`, the page's `web/src/rounds.js`.
Everything in `docs/SPEC.md` about the transaction machine, stops, closes and the watcher holds unchanged.

## The hour (UTC)

| When | What |
|---|---|
| :00 | The round opens. Mio makes her call, long or short, with her reason and her confidence (1-5); Lobi answers for the other side. Without a model (see "The debate") Mio takes the side the hour that just ended moved (up or flat: long, down: short). Picks open once the call is in, within about 40 seconds. |
| :20, :30, :40 | Mio and Lobi say a word each on the move since :10: who is ahead, the minutes left. |
| :00 to :10 | Joined wallets pick long or short, one pick per wallet per round, at most `HALO_ROUNDS_SEATS` (150) a round. Each pick is queued. |
| from :00 | Picks are entered one at a time, in the order they came, through the one signer. A pick not reached by :20 is `missed`. |
| :10 | Picks close. The mark now (`pick_mark`) is what the characters are judged from. |
| :50 | Closing starts, in the order the positions were entered, so all are shut before funding settles on the hour. The mark now is `close_mark`; `winner` is whoever's side the move from :10 to :50 favoured (`draw` when flat). The two sum the round up. |

`HALO_ROUNDS_FROM` names the first round's hour (`2026-12-06T03`); `HALO_ROUNDS_SKIP` names hours
with no round (`2026-12-09T18,2026-12-09T19`). Both are refused at start unless written that way.

## The debate

The characters' words come from the AI engine when the tree carries it and a model is configured
(`HALO_LLM_*`), and `HALO_ROUNDS_TALK` is not `off`. The open code asks through the engine's door
(`round_open` at :00, `round_talk` at :20, :30, :40 and :50) and runs the call as a task beside the
round's loop, which never waits on it.

- **What the model sees**: numbers only. At :00 the round's hour, the mark, the last six hourly moves
  and closes, the six-hour high and low, Mio's record and run before this round
  (`mio_record_before_this_round`), and the market desk's numbers. At :20, :30 and :40, the marks at
  :10 and now, who is ahead, the minutes left, how many picked each side, and what each said at :00,
  and no record. At :50 the result and Mio's record with this round already in it
  (`mio_record_with_this_round`); the two are named apart because the model, handed the second under
  the first's name, once added the round again ("two in a row" after one win). Never a headline,
  never anything a viewer wrote.
- **What it can do**: choose Mio's side and write one line each, in English and Korean, with an
  emotion from a closed list. It never places, sizes or closes an order; each viewer picks a side and
  the server opens that viewer's fixed position.
- **What gets through** (`rounds.accept_open`, `accept_lines`): exactly one line for Mio and one for
  Lobi, at most 220 characters in English and 150 in Korean, no link, domain, address or handle, and
  no promise or push ("guaranteed", "risk-free", "all in", "borrow", "확실", "무조건", "올인" and the
  like). From :20 on, no run of wins or losses ("two in a row", "streak", "2연승", "연속 두 번") unless
  the record given has one, of two or more, and then only by that count (`rounds.run_fits`); a run of
  hours up or down is the market's and passes. One bad line refuses the answer.
- **When it does not**: no engine, no model, the rounds' daily call budget spent, a failed or refused
  answer, or one not back within 40 seconds: the fixed lines in `rounds.py` stand in, and at :00 Mio
  takes the last hour's side. The round never waits longer than that. A word not said within four
  minutes of its time (after a restart) is skipped.
- **Cost**: one call per slot for everyone watching, five a round, about 120 a day, booked on the LLM
  lane `rounds` (`HALO_ROUNDS_TALK_DAILY_CALLS`, 200). `rounds.call_source` says which way each call was made.
- **Voice**: with the site's voice on (`HALO_VOICE=on`, an ElevenLabs key and the characters' voice
  ids), `POST /rounds/voice {round_id, slot, seq, lang}` says one of a round's own lines. Nobody sends
  text to be spoken. A line is recorded once and served from the cache to every viewer, on its own
  daily cap (`HALO_ROUNDS_VOICE_DAILY_CHARS`, 30,000 characters), apart from the owners' chat voice.
  The page's "Listen" plays each new line as it comes.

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

- **Status**: the wallet's AI agent may be on or off (since 2026-12-04). One wallet holds one position: a
  pick is refused while a position is open (`POSITION_OPEN`), and while a pick is queued or in play the
  agent sits out (`ROUND_IN_PLAY`): it neither enters nor manages the round's position.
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

`GET /rounds/now` (public, per-client limit): the round now with its phase, sides, how Mio's call was
made (`call`: source and confidence), the move behind the rule's side, marks, winner, pick counts and
the characters' lines so far (`lines`, both languages); whether one is due this hour, the next round's
start, the last 12 rounds, the characters' tally, Mio's record and run (`record`), and whether the
lines can be heard (`voice`).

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
