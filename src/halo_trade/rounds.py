"""Hourly rounds: every hour two characters take opposite sides of BTC, and each joined wallet picks one.

docs/ROUNDS.md is the specification. In short, for the hour starting at :00 (UTC):

- :00  the round opens. Mio takes the side the last closed hour moved (up or flat: long), Lobi the other.
- :00-:10  joined wallets pick long or short. Each pick is queued and entered in the order it came,
  one at a time through the one signer: a market order of the balance times the round's multiple,
  then a reduce-only stop `rounds_stop_pct` away (`Service.round_enter`, the agent's own path).
- :10  picks close. The mark now is what the characters are judged from.
- :50  closing starts, in the order the positions were entered (`Service.close`), so every position is
  shut before the funding settles on the hour. A pick not reached by :20 is `missed`.

The debate: with the engine and a model, Mio's side at :00 is the model's own call from the market's
numbers, with her reason, and Lobi argues the other side. They talk again at :20, :30 and :40 and
sum up at :50. One call serves every wallet. The model only ever chooses a side and words; its
words pass `accept_lines` before anyone sees them, and anything else (no engine, no model, a failed
or refused answer, a slow one) gives the fixed lines here, with Mio on the last hour's move.

Nothing here signs or reads a key. Every order goes through `Service`, so every hard rule of
docs/SPEC.md holds: the stop on chain, the close never blocked, one transaction in flight.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from . import plugin
from .chain.base import Candle, ChainUnavailable
from .config import Settings
from .contracts import CloseIn, ErrorCode
from .limits import ApiError
from .service import TERMINAL_STAGES, Service
from .txmachine import transaction

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
PICK_MS = 10 * 60_000  # picks are taken from :00 until :10
ENTER_UNTIL_MS = 20 * 60_000  # a queued pick not entered by :20 is missed
CLOSE_AT_MS = 50 * 60_000  # closing starts at :50
OPEN_FALLBACK_MS = 60_000  # past this, a round opens from the newest closed hour if the last one is not out yet
CLOSE_RETRY_MS = 60_000  # a close still unresolved after this is asked for again
TOKEN_TTL_MS = 24 * HOUR_MS
TICK_S = 1.0
CANDLES = 6
SIDES = ("long", "short")
OPEN_PICKS = ("queued", "entering", "entered", "closing")
SPEAKERS = ("mio", "lobi")
SLOTS = ("open", "m20", "m30", "m40", "close")
TALK_AT_MS = {"m20": 20 * 60_000, "m30": 30 * 60_000, "m40": 40 * 60_000}
TALK_WAIT_MS = 40_000  # a model answer not back by then: the fixed lines instead, and the round goes on
TALK_LATE_MS = 4 * 60_000  # a word not said by then is skipped (after a restart, say)
CLOSE_TALK_LATE_MS = 9 * 60_000
MAX_EN_CHARS = 220
MAX_KO_CHARS = 150
EMOTIONS = ("neutral", "happy", "laughing", "surprised", "explaining", "understood", "question", "empathy", "apology", "encourage", "confused")
RECORD_RECENT = 8


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------------------------------- schedule
def hour_of(ms: int) -> int:
    return ms // HOUR_MS


def phase(now_ms: int) -> str:
    """Where the current hour's round is: picking, running or closing."""
    offset = now_ms % HOUR_MS
    if offset < PICK_MS:
        return "picking"
    if offset < CLOSE_AT_MS:
        return "running"
    return "closing"


def parse_hour(text: str) -> int:
    """'2026-12-06T03' (UTC) -> its hour id."""
    moment = datetime.strptime(text.strip(), "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000) // HOUR_MS


def skipped_hours(text: str) -> frozenset[int]:
    return frozenset(parse_hour(part) for part in text.split(",") if part.strip())


def first_hour(settings: Settings) -> Optional[int]:
    return parse_hour(settings.rounds_from) if settings.rounds_from.strip() else None


def round_due(hour: int, settings: Settings) -> bool:
    """Whether the hour has a round at all."""
    if not settings.rounds_on:
        return False
    first = first_hour(settings)
    if first is not None and hour < first:
        return False
    return hour not in skipped_hours(settings.rounds_skip)


def next_round_hour(now_ms: int, settings: Settings, *, look_ahead: int = 24 * 14) -> Optional[int]:
    """The next hour after this one that has a round, within two weeks."""
    hour = hour_of(now_ms) + 1
    for candidate in range(hour, hour + look_ahead):
        if round_due(candidate, settings):
            return candidate
    return None


# ---------------------------------------------------------------------------------------- the characters
def mio_side(candles: list[Candle], hour: int, now_ms: int) -> Optional[tuple[str, Decimal]]:
    """Mio's side and the move behind it: the hour that ended when the round opened, up or flat ->
    long, down -> short. Until `OPEN_FALLBACK_MS` into the round only that hour will do; after it, the
    newest hour closed by then (a chart can be slow to close its bar)."""
    start = hour * HOUR_MS
    closed = [c for c in candles if c.open_ms + HOUR_MS <= start and c.open > 0]
    exact = [c for c in closed if c.open_ms == start - HOUR_MS]
    if exact:
        chosen = exact[-1]
    elif closed and now_ms - start >= OPEN_FALLBACK_MS and closed[-1].open_ms >= start - 3 * HOUR_MS:
        chosen = max(closed, key=lambda c: c.open_ms)
    else:
        return None
    move = (chosen.close - chosen.open) / chosen.open * 100
    return ("long" if move >= 0 else "short"), move.quantize(Decimal("0.01"))


def other(side: str) -> str:
    return "short" if side == "long" else "long"


def winner(mio: str, pick_mark: Optional[Decimal], close_mark: Optional[Decimal]) -> Optional[str]:
    """Who called it from :10 to :50: 'mio', 'lobi', 'draw', or None while a mark is missing."""
    if pick_mark is None or close_mark is None:
        return None
    if close_mark == pick_mark:
        return "draw"
    went = "long" if close_mark > pick_mark else "short"
    return "mio" if went == mio else "lobi"


# ---------------------------------------------------------------------------------------- store
@dataclass(frozen=True)
class Round:
    id: int
    opened_ms: int
    mio_side: str
    basis_pct: Decimal
    open_mark: Optional[Decimal]
    pick_mark: Optional[Decimal]
    close_mark: Optional[Decimal]
    winner: Optional[str]
    call_source: str = "rule"
    confidence: Optional[int] = None

    @property
    def lobi_side(self) -> str:
        return other(self.mio_side)

    @property
    def starts_ms(self) -> int:
        return self.id * HOUR_MS

    @classmethod
    def from_row(cls, row: Any) -> "Round":
        dec = lambda v: None if v is None else Decimal(v)  # noqa: E731
        return cls(
            row["id"], row["opened_ms"], row["mio_side"], Decimal(row["basis_pct"]), dec(row["open_mark"]), dec(row["pick_mark"]),
            dec(row["close_mark"]), row["winner"], row["call_source"] or "rule", row["confidence"],
        )


def get_round(db: Any, round_id: int) -> Optional[Round]:
    row = db.execute("SELECT * FROM rounds WHERE id=?", (round_id,)).fetchone()
    return None if row is None else Round.from_row(row)


def recent_rounds(db: Any, before: int, limit: int = 12) -> list[Round]:
    rows = db.execute("SELECT * FROM rounds WHERE id<? ORDER BY id DESC LIMIT ?", (before, limit)).fetchall()
    return [Round.from_row(row) for row in rows]


def tally(db: Any) -> dict[str, int]:
    counts = {"mio": 0, "lobi": 0, "draw": 0}
    for row in db.execute("SELECT winner, COUNT(*) AS n FROM rounds WHERE winner IS NOT NULL GROUP BY winner"):
        counts[row["winner"]] = row["n"]
    return counts


def pick_counts(db: Any, round_id: int) -> dict[str, int]:
    counts = {side: 0 for side in SIDES}
    for row in db.execute("SELECT side, COUNT(*) AS n FROM round_picks WHERE round_id=? GROUP BY side", (round_id,)):
        counts[row["side"]] = row["n"]
    return counts


def mio_record(db: Any, before: Optional[int] = None) -> dict[str, Any]:
    """Mio's calls judged so far (Lobi's are the other side of each): wins, losses, draws, the latest
    results newest first, and the run she is on (+3: three wins, -2: two losses)."""
    where, params = ("WHERE winner IS NOT NULL AND id<?", (before,)) if before is not None else ("WHERE winner IS NOT NULL", ())
    counts = {"mio": 0, "lobi": 0, "draw": 0}
    for row in db.execute(f"SELECT winner, COUNT(*) AS n FROM rounds {where} GROUP BY winner", params):
        counts[row["winner"]] = row["n"]
    latest = [row["winner"] for row in db.execute(f"SELECT winner FROM rounds {where} ORDER BY id DESC LIMIT 50", params)]
    results = ["win" if w == "mio" else "loss" if w == "lobi" else "draw" for w in latest]
    streak = 0
    for result in results:
        if result == "draw" or (streak > 0 and result == "loss") or (streak < 0 and result == "win"):
            break
        streak += 1 if result == "win" else -1
    return {"wins": counts["mio"], "losses": counts["lobi"], "draws": counts["draw"], "recent": results[:RECORD_RECENT], "streak": streak}


def record_for_model(record: dict[str, Any]) -> dict[str, Any]:
    """Mio's record as the model is shown it, with the order of the results spelled out."""
    return {"wins": record["wins"], "losses": record["losses"], "draws": record["draws"], "results_newest_first": record["recent"], "streak": record["streak"]}


@dataclass(frozen=True)
class Line:
    slot: str
    seq: int
    speaker: str
    en: str
    ko: str
    emotion: str
    source: str
    created_ms: int

    def out(self) -> dict[str, Any]:
        return {"slot": self.slot, "seq": self.seq, "speaker": self.speaker, "en": self.en, "ko": self.ko, "emotion": self.emotion, "source": self.source, "at_ms": self.created_ms}


def lines_of(db: Any, round_id: int) -> list[Line]:
    rows = db.execute(
        "SELECT * FROM round_lines WHERE round_id=? ORDER BY CASE slot WHEN 'open' THEN 0 WHEN 'm20' THEN 1 WHEN 'm30' THEN 2 WHEN 'm40' THEN 3 ELSE 4 END, seq",
        (round_id,),
    ).fetchall()
    return [Line(r["slot"], r["seq"], r["speaker"], r["text_en"], r["text_ko"], r["emotion"], r["source"], r["created_ms"]) for r in rows]


def line_of(db: Any, round_id: int, slot: str, seq: int) -> Optional[Line]:
    row = db.execute("SELECT * FROM round_lines WHERE round_id=? AND slot=? AND seq=?", (round_id, slot, seq)).fetchone()
    return None if row is None else Line(row["slot"], row["seq"], row["speaker"], row["text_en"], row["text_ko"], row["emotion"], row["source"], row["created_ms"])


def _has_lines(db: Any, round_id: int, slot: str) -> bool:
    return db.execute("SELECT 1 FROM round_lines WHERE round_id=? AND slot=? LIMIT 1", (round_id, slot)).fetchone() is not None


# ---------------------------------------------------------------------------------------- the debate's words
# What may reach the page from a model. Links, addresses and handles are never a line; nor is a
# promise of profit or a push to bet more, which the characters' own notes rule out.
_LINK = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9-]+\.(?:com|io|xyz|ai|net|org|gg|app)\b|0x[0-9a-fA-F]{8,}|inj1[0-9a-z]{20,}|@\w{2,}", re.IGNORECASE)
_PUSH = re.compile(
    r"guarantee|risk[- ]?free|can'?t lose|cannot lose|sure thing|easy money|free money|all[- ]in|borrow|\bloan|to the moon|"
    r"bet (?:it )?all|max(?:imum)? leverage|double down|확실|무조건|보장|손해\s*(?:안|없)|올인|대출|빚|떡상|풀매수|몰빵",
    re.IGNORECASE,
)


def clean_line(text: Any, cap: int) -> Optional[str]:
    """One line of plain text within `cap`, or None: no control characters, no link, address,
    handle or promise."""
    if not isinstance(text, str):
        return None
    line = " ".join("".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch in " \t\n").split())
    if not line or len(line) > cap or _LINK.search(line) or _PUSH.search(line):
        return None
    return line


# A run of results, as a line may tell it. Handed a record that already counted the round, the model
# once added the round again ("two in a row" after one win). So from :20 on a line may tell a run only
# when the record it was given has one (two or more either way), and only by that count. The opening
# is not held to this: there a run of red or green hours is the market's, not Mio's record.
_COUNT_EN = r"(\d{1,2}(?:st|nd|rd|th)?|one|two|three|four|five|six|seven|eight|nine|ten|twice|thrice|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)"
_COUNT_KO = r"(\d{1,2}|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)"
_RUN_TALK = re.compile(
    r"in a row|back[- ]to[- ]back|hat[- ]?trick|streak|\b(?:win|loss|winning|losing|call|round|game)[\s-]+run\b|"
    r"\b(?:\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|second|third|fourth|fifth)\s+straight\b|"
    r"\bstraight\s+(?:wins?|loss(?:es)?|calls?|rounds?|hours?|games?)\b|연속|연승|연패|내리\s*(?:\d|두|세|네|다섯)",
    re.IGNORECASE,
)
_RUN_COUNTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        rf"(?<![\w.:$]){_COUNT_EN}(?:[\s-]+[a-z]+){{0,2}}?\s+in a row",
        rf"(?<![\w.:$]){_COUNT_EN}\s+straight\b",
        rf"(?<![\w.:$]){_COUNT_EN}[\s-]+(?:[a-z]+[\s-]+)?(?:streak|run)\b",
        rf"\b(?:streak|run)(?:'s)?\s+(?:(?:is|of|at|to|now|hits|reaches)\s+)*{_COUNT_EN}(?![\w.%])",
        rf"(?<![\d.:]){_COUNT_KO}\s*(?:번|판|회|차례|시간)(?:\s*째)?\s*(?:연속|내리)",
        rf"(?:연속|내리)\s*(?:으로\s*)?{_COUNT_KO}\s*(?:번|판|회|차례)",
        r"(?<![\d.:])(\d{1,2})\s*연(?:승|패|속)",
    )
)
_SET_RUNS = ((re.compile(r"back[- ]to[- ]back", re.IGNORECASE), 2), (re.compile(r"hat[- ]?trick", re.IGNORECASE), 3))
_COUNT_WORDS = {
    "one": 1, "two": 2, "twice": 2, "second": 2, "three": 3, "thrice": 3, "third": 3, "four": 4, "fourth": 4, "five": 5, "fifth": 5,
    "six": 6, "sixth": 6, "seven": 7, "seventh": 7, "eight": 8, "eighth": 8, "nine": 9, "ninth": 9, "ten": 10, "tenth": 10,
    "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
}


# A clause about the market's own run ("six hours up in a row", "다섯 시간 연속 하락") is not about
# the record, unless it also speaks of calls won or lost.
_CLAUSE = re.compile(r"[.!?;,~…—–\n]+")
_MARKET_WORDS = re.compile(
    r"\b(?:hours?|hourly|candles?|bars?|red|green|up|down|drops?|dropped|falls?|fell|rises?|rose|moves?|ticks?)\b|"
    r"시간|봉|캔들|상승|하락|올랐|내렸|빠졌|떨어|오르|내리막",
    re.IGNORECASE,
)
_RECORD_WORDS = re.compile(
    r"\b(?:wins?|won|winning|loss(?:es)?|lost|losing|calls?|called|right|correct|wrong|for me|for you)\b|맞혔|맞췄|맞춘|맞았|이겼|졌|연승|연패|틀렸",
    re.IGNORECASE,
)


def runs_told(text: str) -> Optional[set[int]]:
    """None when the text tells no run of results; otherwise the counts it gives (empty: a run without a number)."""
    counts: Optional[set[int]] = None
    for clause in _CLAUSE.split(text):
        if not _RUN_TALK.search(clause) or (_MARKET_WORDS.search(clause) and not _RECORD_WORDS.search(clause)):
            continue
        counts = counts or set()
        for pattern in _RUN_COUNTS:
            for match in pattern.finditer(clause):
                word = match.group(1).lower()
                counts.add(int(re.sub(r"\D", "", word)) if word[0].isdigit() else _COUNT_WORDS[word])
        counts.update(count for pattern, count in _SET_RUNS if pattern.search(clause))
    return counts


def run_fits(text: str, run: int) -> bool:
    """True unless the text tells a run the record does not have: any run when `run` is under two
    either way, or a count other than `run`'s."""
    counts = runs_told(text)
    return counts is None or (abs(run) >= 2 and counts <= {abs(run)})


def accept_lines(raw: Any, *, first: Optional[str] = None, run: Optional[int] = None) -> Optional[list[dict[str, str]]]:
    """Two lines, one each for Mio and Lobi (put in order with `first` speaking first when given),
    every word checked; with `run`, no line may tell a run other than that one (`run_fits`). One bad
    line refuses them all: the fixed lines stand in."""
    if not isinstance(raw, list) or len(raw) != 2:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"speaker", "en", "ko", "emotion"}:
            return None
        en, ko = clean_line(item.get("en"), MAX_EN_CHARS), clean_line(item.get("ko"), MAX_KO_CHARS)
        speaker, emotion = item.get("speaker"), item.get("emotion", "neutral")
        if speaker not in SPEAKERS or en is None or ko is None:
            return None
        if run is not None and not (run_fits(en, run) and run_fits(ko, run)):
            return None
        out.append({"speaker": speaker, "en": en, "ko": ko, "emotion": emotion if emotion in EMOTIONS else "neutral"})
    if {line["speaker"] for line in out} != set(SPEAKERS):
        return None
    if first is not None and out[0]["speaker"] != first:
        out.reverse()
    return out


def accept_open(raw: Any) -> Optional[tuple[str, int, list[dict[str, str]]]]:
    """Mio's call (side, confidence 1-5) and the two opening lines, Mio first, or None."""
    if not isinstance(raw, dict) or set(raw) != {"side", "confidence", "lines"}:
        return None
    side, confidence = raw["side"], raw["confidence"]
    if side not in SIDES or isinstance(confidence, bool) or not isinstance(confidence, int) or not 1 <= confidence <= 5:
        return None
    lines = accept_lines(raw["lines"], first="mio")
    return None if lines is None else (side, confidence, lines)


def _pct(value: Decimal) -> str:
    return f"{'+' if value > 0 else ''}{value.quantize(Decimal('0.01'))}%"


_SIDE_KO = {"long": "롱", "short": "숏"}


def fixed_open(side: str, move: Decimal) -> list[dict[str, str]]:
    """The opening without a model: Mio rides the last hour and dares the viewers; Lobi sets the stakes."""
    m = _pct(move)
    return [
        {"speaker": "mio", "en": f"Last hour {m}. I'm going {side.upper()}. Fade me if you dare!", "ko": f"지난 1시간 {m}. 난 {_SIDE_KO[side]}! 반대로 갈 자신 있으면 덤벼!", "emotion": "happy"},
        {"speaker": "lobi", "en": f"…Mio calls {side.upper()}. Ride with her or fade her: picks close at :10.", "ko": f"…미오는 {_SIDE_KO[side]}야. 같이 탈지 맞설지, :10까지 골라 줘.", "emotion": "explaining"},
    ]


def fixed_talk(facts: dict[str, Any]) -> list[dict[str, str]]:
    """A word at :20, :30 or :40 without a model: who is ahead since :10, and the minutes left."""
    leader, move, left = facts["leader"], Decimal(str(facts["move_since_10_pct"])), facts["minutes_to_close"]
    if leader == "even":
        return [
            {"speaker": "mio", "en": "Flat since :10. Come on, move!", "ko": "10분 이후 그대로네. 움직여 봐!", "emotion": "question"},
            {"speaker": "lobi", "en": f"…Still even. {left} minutes to go.", "ko": f"…아직 동점이야. {left}분 남았어.", "emotion": "neutral"},
        ]
    if leader == "mio":
        return [
            {"speaker": "mio", "en": f"{_pct(move)} since :10. Faders, feeling it yet?", "ko": f"10분 이후 {_pct(move)}. 맞선 사람들, 느낌 와?", "emotion": "happy"},
            {"speaker": "lobi", "en": f"…Mio's side is ahead. {left} minutes left.", "ko": f"…지금은 미오 편이 앞서. {left}분 남았어.", "emotion": "neutral"},
        ]
    return [
        {"speaker": "mio", "en": f"{_pct(move)} since :10… it's not over yet!", "ko": f"10분 이후 {_pct(move)}… 아직 안 끝났어!", "emotion": "encourage"},
        {"speaker": "lobi", "en": f"…The faders are ahead. {left} minutes left.", "ko": f"…지금은 맞선 쪽이 앞서. {left}분 남았어.", "emotion": "neutral"},
    ]


def fixed_close(facts: dict[str, Any]) -> list[dict[str, str]]:
    """The result without a model."""
    winner_, move = facts["winner"], Decimal(str(facts["move_pct"]))
    if winner_ == "draw":
        return [
            {"speaker": "mio", "en": "No move from :10 to :50. A draw!", "ko": "10분부터 50분까지 그대로. 무승부!", "emotion": "surprised"},
            {"speaker": "lobi", "en": "…Even this time. Next hour, then.", "ko": "…이번엔 비겼네. 다음 판에 봐.", "emotion": "neutral"},
        ]
    if winner_ == "mio":
        return [
            {"speaker": "mio", "en": f"{_pct(move)} from :10 to :50. That one's mine!", "ko": f"10분부터 50분까지 {_pct(move)}. 이번 판은 내 거!", "emotion": "laughing"},
            {"speaker": "lobi", "en": "…Mio wins this one. The riders take it.", "ko": "…이번 판은 미오 승. 같이 탄 사람들이 웃었어.", "emotion": "neutral"},
        ]
    return [
        {"speaker": "mio", "en": "…You got me this time. Next hour I'm coming back!", "ko": "…이번엔 내가 졌어. 다음 판에 다시 간다!", "emotion": "empathy"},
        {"speaker": "lobi", "en": f"…The faders beat Mio! {_pct(move)} from :10 to :50.", "ko": f"…맞선 사람들이 미오를 이겼어! 10분부터 50분까지 {_pct(move)}.", "emotion": "happy"},
    ]


def other_speaker(who: str) -> str:
    return "lobi" if who == "mio" else "mio"


# ---------------------------------------------------------------------------------------- what the model is told
def open_facts(candles: list[Candle], hour: int, mark: Decimal, move: Decimal, record: dict[str, Any]) -> dict[str, Any]:
    """Numbers only: the round, the last hours of BTC and Mio's record before this round. The engine
    adds the market desk's numbers. Nothing a stranger wrote."""
    start = hour * HOUR_MS
    closed = sorted((c for c in candles if c.open_ms + HOUR_MS <= start and c.open > 0), key=lambda c: c.open_ms)[-CANDLES:]
    return {
        "round_utc": datetime.fromtimestamp(start / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:00"),
        "market": "BTC/USDC perpetual on Injective",
        "mark_now": float(mark),
        "last_hour_move_pct": float(move),
        "hourly_moves_pct_oldest_first": [round(float((c.close - c.open) / c.open * 100), 2) for c in closed],
        "hourly_closes_oldest_first": [float(c.close) for c in closed],
        "six_hour_high": float(max((c.high for c in closed), default=mark)),
        "six_hour_low": float(min((c.low for c in closed), default=mark)),
        "mio_record_before_this_round": record_for_model(record),
    }


def said_at_open(db: Any, round_id: int) -> dict[str, str]:
    return {line.speaker: line.en for line in lines_of(db, round_id) if line.slot == "open"}


def talk_facts(found: Round, slot: str, mark: Decimal, picks: dict[str, int], said: dict[str, str]) -> Optional[dict[str, Any]]:
    """A word in the middle of the round: the move since :10 and who it favours. None without the
    :10 mark, as nobody is ahead of anything then."""
    if found.pick_mark is None or found.pick_mark == 0:
        return None
    move = ((mark - found.pick_mark) / found.pick_mark * 100).quantize(Decimal("0.01"))
    went = "long" if move > 0 else "short" if move < 0 else None
    leader = "even" if went is None else ("mio" if went == found.mio_side else "lobi")
    return {
        "slot": slot,
        "minutes_to_close": (CLOSE_AT_MS - TALK_AT_MS[slot]) // 60_000,
        "mio_side": found.mio_side,
        "lobi_side": found.lobi_side,
        "mark_at_10": float(found.pick_mark),
        "mark_now": float(mark),
        "move_since_10_pct": float(move),
        "leader": leader,
        "picks": picks,
        "said_at_open": said,
    }


def close_facts(found: Round, picks: dict[str, int], said: dict[str, str], record: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The result, and Mio's record with this round already in it (`record`, from `mio_record` once
    the round is judged). Its name says so: the record at :00 is the one before the round."""
    if found.winner is None or found.pick_mark is None or found.close_mark is None or found.pick_mark == 0:
        return None
    move = ((found.close_mark - found.pick_mark) / found.pick_mark * 100).quantize(Decimal("0.01"))
    return {
        "slot": "close",
        "mio_side": found.mio_side,
        "lobi_side": found.lobi_side,
        "mark_at_10": float(found.pick_mark),
        "mark_at_50": float(found.close_mark),
        "move_pct": float(move),
        "winner": found.winner,
        "picks": picks,
        "said_at_open": said,
        "mio_record_with_this_round": record_for_model(record),
    }


def told_run(facts: dict[str, Any]) -> int:
    """The run a line in this slot may tell: the record's at :50, none at :20, :30 and :40, which are given no record."""
    record = facts.get("mio_record_with_this_round")
    return int(record["streak"]) if isinstance(record, dict) else 0


@dataclass(frozen=True)
class Member:
    user_id: int
    joined_ms: int
    token_expires_ms: int
    left_ms: Optional[int]

    @property
    def active(self) -> bool:
        return self.left_ms is None


def member(db: Any, user_id: int) -> Optional[Member]:
    row = db.execute("SELECT * FROM round_members WHERE user_id=?", (user_id,)).fetchone()
    return None if row is None else Member(row["user_id"], row["joined_ms"], row["token_expires_ms"], row["left_ms"])


def member_by_token(db: Any, user_id: int, token: str, now_ms: int) -> Optional[Member]:
    """The wallet's membership if `token` is its current one and still good."""
    row = db.execute("SELECT * FROM round_members WHERE user_id=?", (user_id,)).fetchone()
    if row is None or row["token_expires_ms"] <= now_ms or not secrets.compare_digest(row["token_hash"], _sha256(token)):
        return None
    return Member(row["user_id"], row["joined_ms"], row["token_expires_ms"], row["left_ms"])


def active_members(db: Any) -> int:
    return db.execute("SELECT COUNT(*) FROM round_members WHERE left_ms IS NULL").fetchone()[0]


def join(db: Any, user_id: int, now_ms: int) -> tuple[str, int]:
    """Inside the caller's write: a fresh token, good for a day, and the wallet in. Returns (token, expiry)."""
    token = secrets.token_urlsafe(32)
    expires = now_ms + TOKEN_TTL_MS
    db.execute(
        "INSERT INTO round_members(user_id,joined_ms,token_hash,token_expires_ms,left_ms) VALUES(?,?,?,?,NULL) "
        "ON CONFLICT(user_id) DO UPDATE SET token_hash=excluded.token_hash, token_expires_ms=excluded.token_expires_ms, "
        "joined_ms=CASE WHEN round_members.left_ms IS NULL THEN round_members.joined_ms ELSE excluded.joined_ms END, left_ms=NULL",
        (user_id, now_ms, _sha256(token), expires),
    )
    return token, expires


def leave(db: Any, user_id: int, now_ms: int) -> None:
    """No more picks. A queued pick is dropped; an open position still closes at :50."""
    db.execute("UPDATE round_members SET left_ms=? WHERE user_id=? AND left_ms IS NULL", (now_ms, user_id))
    db.execute("UPDATE round_picks SET status='missed', code='LEFT' WHERE user_id=? AND status='queued'", (user_id,))


@dataclass(frozen=True)
class PickView:
    round_id: int
    side: str
    status: str
    code: Optional[str]
    picked_ms: int
    entered_ms: Optional[int]
    closed_ms: Optional[int]
    quantity: Optional[str]
    entry_price: Optional[str]
    stop_price: Optional[str]
    exit_price: Optional[str]
    pnl_usd: Optional[str]
    close_reason: Optional[str]
    mio_side: Optional[str] = None  # the round's call, so the page can say ride or fade
    winner: Optional[str] = None  # mio, lobi (the side against her) or draw, once judged

    def out(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def battle(self) -> Optional[str]:
        """How this pick went against Mio once judged: beat (faded her and won), with (rode with her and
        won), lost, draw, or None while the round is not judged or the pick never became a position."""
        if self.winner is None or self.mio_side is None or self.status != "closed":
            return None
        if self.winner == "draw":
            return "draw"
        rode = self.side == self.mio_side
        if rode and self.winner == "mio":
            return "with"
        if not rode and self.winner == "lobi":
            return "beat"
        return "lost"


def picks_of(db: Any, user_id: int, limit: int = 12) -> list[PickView]:
    """A wallet's latest picks, newest first, with what its trade did."""
    rows = db.execute(
        "SELECT p.*, i.stop_price AS i_stop, t.quantity AS t_qty, t.entry_price AS t_entry, t.exit_price AS t_exit, "
        "t.pnl_usd AS t_pnl, t.close_reason AS t_reason, t.closed_ms AS t_closed, r.mio_side AS r_mio, r.winner AS r_winner "
        "FROM round_picks p LEFT JOIN intents i ON i.id=p.intent_id LEFT JOIN trades t ON t.intent_id=p.intent_id "
        "LEFT JOIN rounds r ON r.id=p.round_id WHERE p.user_id=? ORDER BY p.round_id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [
        PickView(
            round_id=row["round_id"], side=row["side"], status=row["status"], code=row["code"], picked_ms=row["picked_ms"],
            entered_ms=row["entered_ms"], closed_ms=row["closed_ms"] or row["t_closed"], quantity=row["t_qty"],
            entry_price=row["t_entry"], stop_price=row["i_stop"], exit_price=row["t_exit"], pnl_usd=row["t_pnl"],
            close_reason=row["t_reason"], mio_side=row["r_mio"], winner=row["r_winner"],
        )
        for row in rows
    ]


def battle_record(db: Any, user_id: int) -> dict[str, Any]:
    """A wallet's whole record against Mio: times it beat her (faded and won), times it won riding with
    her, rounds played to a result, and the volume its round trades put on Injective (in and out)."""
    rows = db.execute(
        "SELECT p.side, r.mio_side, r.winner, t.quantity, t.entry_price, t.exit_price FROM round_picks p "
        "JOIN rounds r ON r.id=p.round_id LEFT JOIN trades t ON t.intent_id=p.intent_id "
        "WHERE p.user_id=? AND p.status='closed'",
        (user_id,),
    ).fetchall()
    beat = with_ = played = 0
    volume = Decimal(0)
    for row in rows:
        if row["winner"] is not None:
            played += 1
            rode = row["side"] == row["mio_side"]
            beat += 1 if not rode and row["winner"] == "lobi" else 0
            with_ += 1 if rode and row["winner"] == "mio" else 0
        if row["quantity"] and row["entry_price"]:
            volume += Decimal(row["quantity"]) * (Decimal(row["entry_price"]) + Decimal(row["exit_price"] or row["entry_price"]))
    return {"played": played, "beat_mio": beat, "won_with_mio": with_, "volume_usd": str(volume.quantize(Decimal("0.01")))}


def leaderboard(db: Any, limit: int = 10) -> dict[str, list[dict[str, Any]]]:
    """Who beat Mio most (faded her and won) and who won most riding with her, by wallet, best first."""
    def board(won: str, rode: bool) -> list[dict[str, Any]]:
        same = "=" if rode else "<>"
        rows = db.execute(
            f"SELECT u.eth_address AS eth, COUNT(*) AS wins FROM round_picks p JOIN rounds r ON r.id=p.round_id "
            f"JOIN users u ON u.id=p.user_id WHERE p.status='closed' AND r.winner=? AND p.side {same} r.mio_side "
            "GROUP BY p.user_id ORDER BY wins DESC, MIN(p.picked_ms) LIMIT ?",
            (won, limit),
        ).fetchall()
        return [{"wallet": f"{row['eth'][:6]}…{row['eth'][-4:]}", "wins": row["wins"]} for row in rows]
    return {"hunters": board("lobi", False), "crew": board("mio", True)}


class PickRefused(Exception):
    def __init__(self, code: str, limit: Optional[str] = None) -> None:
        super().__init__(code)
        self.code = code
        self.limit = limit


def add_pick(db: Any, settings: Settings, user_id: int, side: str, round_id: int, now_ms: int) -> None:
    """Inside the caller's write. The checks that need no chain read; the rest come at entry."""
    if side not in SIDES:
        raise PickRefused("BAD_SIDE")
    if not settings.rounds_on:
        raise PickRefused("ROUNDS_OFF")
    if hour_of(now_ms) != round_id or phase(now_ms) != "picking" or get_round(db, round_id) is None:
        raise PickRefused("PICKS_CLOSED")
    status = db.execute("SELECT status FROM users WHERE id=?", (user_id,)).fetchone()
    if status is None or status["status"] == "revoked":
        raise PickRefused("USER_NOT_FOUND")
    marks = ",".join("?" for _ in TERMINAL_STAGES)
    if db.execute(f"SELECT 1 FROM intents WHERE user_id=? AND stage NOT IN ({marks}) LIMIT 1", (user_id, *TERMINAL_STAGES)).fetchone():
        raise PickRefused("POSITION_OPEN")
    if db.execute("SELECT 1 FROM round_picks WHERE round_id=? AND user_id=?", (round_id, user_id)).fetchone():
        raise PickRefused("ALREADY_PICKED")
    taken = db.execute("SELECT COUNT(*) FROM round_picks WHERE round_id=?", (round_id,)).fetchone()[0]
    if taken >= settings.rounds_seats:
        raise PickRefused("ROUND_FULL", f"seats={settings.rounds_seats}")
    db.execute("INSERT INTO round_picks(round_id,user_id,side,picked_ms) VALUES(?,?,?,?)", (round_id, user_id, side, now_ms))


# ---------------------------------------------------------------------------------------- the loop
@dataclass
class _Talk:
    """A model call under way for one slot of a round, and what stands in if it fails."""

    task: "asyncio.Task[Any]"
    started_ms: int
    fallback: Any


class RoundRunner:
    """One loop. Opens each round, enters picks one at a time, closes at :50 and records results.
    Every step reads its state from the database, so a restart carries on where it stopped. The
    characters' model calls run beside the loop as tasks; the loop never waits on one."""

    def __init__(self, service: Service, *, tick_s: float = TICK_S) -> None:
        self.service = service
        self.ctx = service.ctx
        self.tick_s = tick_s
        self._talks: dict[tuple[int, str], _Talk] = {}

    @property
    def db(self) -> Any:
        return self.ctx.db

    async def run(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                try:
                    await self.tick()
                except Exception:  # one bad tick must not end the rounds; the next one reads afresh
                    logger.exception("round tick failed")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.tick_s)
                except TimeoutError:
                    pass
        finally:
            for talk in self._talks.values():
                talk.task.cancel()

    async def tick(self) -> None:
        now = self.ctx.clock()
        hour = hour_of(now)
        self._forget_before(hour)
        await self._open(hour, now)
        await self._marks(hour, now)
        await self._talk(hour, now)
        await self._settle()
        await self._enter(hour, now)
        await self._close(hour, now)
        await self._settle()

    async def _write(self, sql: str, params: tuple[Any, ...]) -> int:
        async with self.ctx.db_lock:
            with transaction(self.db) as conn:
                return conn.execute(sql, params).rowcount

    # ---------------------------------------------------------------- the characters' model calls
    def _talker(self, name: str) -> Any:
        """The engine's call for the debate, or None: talk switched off, no model, or no engine."""
        if not self.ctx.settings.rounds_talk or getattr(self.ctx, "llm", None) is None:
            return None
        engine = plugin.engine()
        return None if engine is None else getattr(engine, name, None)

    def _forget_before(self, hour: int) -> None:
        for key in [key for key in self._talks if key[0] < hour]:
            self._talks.pop(key).task.cancel()

    def _waiting(self, key: tuple[int, str], now: int) -> bool:
        talk = self._talks.get(key)
        return talk is not None and not talk.task.done() and now - talk.started_ms < TALK_WAIT_MS

    def _answer(self, key: tuple[int, str]) -> tuple[Any, Any]:
        """(the model's answer or None, the fallback kept when it was asked). A call still running is cancelled."""
        talk = self._talks.pop(key)
        if not talk.task.done():
            talk.task.cancel()
            logger.warning("round %s %s: the model took too long, fixed lines instead", *key)
            return None, talk.fallback
        if talk.task.cancelled():
            return None, talk.fallback
        error = talk.task.exception()
        if error is not None:
            logger.warning("round %s %s: the model call failed (%s), fixed lines instead", key[0], key[1], type(error).__name__)
            return None, talk.fallback
        return talk.task.result(), talk.fallback

    async def _write_lines(self, round_id: int, slot: str, lines: list[dict[str, str]], source: str, conn: Any = None) -> None:
        rows = [(round_id, slot, seq, line["speaker"], line["en"], line["ko"], line["emotion"], source, self.ctx.clock()) for seq, line in enumerate(lines)]
        sql = "INSERT OR IGNORE INTO round_lines(round_id,slot,seq,speaker,text_en,text_ko,emotion,source,created_ms) VALUES(?,?,?,?,?,?,?,?,?)"
        if conn is not None:
            conn.executemany(sql, rows)
            return
        async with self.ctx.db_lock:
            with transaction(self.db) as tx:
                tx.executemany(sql, rows)

    # ---------------------------------------------------------------- opening and marks
    async def _open(self, hour: int, now: int) -> None:
        key = (hour, "open")
        if not round_due(hour, self.ctx.settings) or now - hour * HOUR_MS >= PICK_MS or get_round(self.db, hour) is not None:
            if key in self._talks:
                self._talks.pop(key).task.cancel()
            return
        if key in self._talks:
            if self._waiting(key, now):
                return
            answer, (side, move, mark) = self._answer(key)
            accepted = accept_open(answer)
            if accepted is not None:
                called, confidence, lines = accepted
                await self._open_round(hour, now, called, move, mark, lines, "ai", confidence)
                return
            if answer is not None:
                logger.warning("round %s: the model's opening was refused, fixed lines instead", hour)
            await self._open_round(hour, now, side, move, mark, fixed_open(side, move), "rule", None)
            return
        try:
            candles = await self.service.chain.candles_1h(CANDLES)
            snapshot = await self.service.chain.snapshot()
        except ChainUnavailable:
            return  # the next tick tries again
        chosen = mio_side(candles, hour, now)
        if chosen is None:
            return
        side, move = chosen
        mark = snapshot.mark_price
        call = self._talker("round_open")
        if call is not None:
            facts = open_facts(candles, hour, mark, move, mio_record(self.db, before=hour))
            self._talks[key] = _Talk(asyncio.create_task(call(self.ctx, facts)), now, (side, move, mark))
            return
        await self._open_round(hour, now, side, move, mark, fixed_open(side, move), "rule", None)

    async def _open_round(
        self, hour: int, now: int, side: str, move: Decimal, mark: Decimal, lines: list[dict[str, str]], source: str, confidence: Optional[int]
    ) -> None:
        """The round and its opening lines, together or not at all."""
        async with self.ctx.db_lock:
            with transaction(self.db) as conn:
                opened = conn.execute(
                    "INSERT OR IGNORE INTO rounds(id,opened_ms,mio_side,basis_pct,open_mark,call_source,confidence) VALUES(?,?,?,?,?,?,?)",
                    (hour, now, side, str(move), str(mark), source, confidence),
                ).rowcount
                if opened:
                    await self._write_lines(hour, "open", lines, "ai" if source == "ai" else "fixed", conn)

    async def _talk(self, hour: int, now: int) -> None:
        """A word at :20, :30 and :40, and the result once the :50 mark is in."""
        current = get_round(self.db, hour)
        if current is None:
            return
        offset = now - hour * HOUR_MS
        for slot, at in TALK_AT_MS.items():
            if at <= offset < at + TALK_LATE_MS and not _has_lines(self.db, hour, slot):
                await self._say(current, slot, now)
        if current.winner is not None and CLOSE_AT_MS <= offset < CLOSE_AT_MS + CLOSE_TALK_LATE_MS and not _has_lines(self.db, hour, "close"):
            await self._say(current, "close", now)

    async def _say(self, found: Round, slot: str, now: int) -> None:
        key = (found.id, slot)
        first: Optional[str]
        if key in self._talks:
            if self._waiting(key, now):
                return
            answer, (facts, fixed, first) = self._answer(key)
            lines = accept_lines(answer.get("lines"), first=first, run=told_run(facts)) if isinstance(answer, dict) else None
            if lines is not None:
                await self._write_lines(found.id, slot, lines, "ai")
                return
            if answer is not None:
                logger.warning("round %s %s: the model's lines were refused, fixed lines instead", found.id, slot)
            await self._write_lines(found.id, slot, fixed, "fixed")
            return
        picks, said = pick_counts(self.db, found.id), said_at_open(self.db, found.id)
        if slot == "close":
            facts = close_facts(found, picks, said, mio_record(self.db))
            if facts is None:
                return
            fixed, first = fixed_close(facts), "mio"  # Battle Mio: she speaks, Lobi calls it after her
        else:
            try:
                mark = (await self.service.chain.snapshot()).mark_price
            except ChainUnavailable:
                return
            facts = talk_facts(found, slot, mark, picks, said)
            if facts is None:
                return
            fixed, first = fixed_talk(facts), "mio"
        call = self._talker("round_talk")
        if call is None:
            await self._write_lines(found.id, slot, fixed, "fixed")
            return
        self._talks[key] = _Talk(asyncio.create_task(call(self.ctx, slot, facts)), now, (facts, fixed, first))

    async def _marks(self, hour: int, now: int) -> None:
        current = get_round(self.db, hour)
        if current is None:
            return
        offset = now - hour * HOUR_MS
        column = "close_mark" if offset >= CLOSE_AT_MS and current.close_mark is None else "pick_mark" if offset >= PICK_MS and current.pick_mark is None else None
        if column is None:
            return
        try:
            mark = (await self.service.chain.snapshot()).mark_price
        except ChainUnavailable:
            return
        await self._write(f"UPDATE rounds SET {column}=? WHERE id=? AND {column} IS NULL", (str(mark), hour))
        done = get_round(self.db, hour)
        if done is not None and done.winner is None:
            called = winner(done.mio_side, done.pick_mark, done.close_mark)
            if called is not None:
                await self._write("UPDATE rounds SET winner=? WHERE id=?", (called, hour))

    # ---------------------------------------------------------------- entering
    async def _enter(self, hour: int, now: int) -> None:
        # Picks left queued from an earlier hour, or past :20 in this one, are not entered.
        late = hour if now - hour * HOUR_MS >= ENTER_UNTIL_MS else hour - 1
        await self._write("UPDATE round_picks SET status='missed', code='TOO_LATE' WHERE status='queued' AND round_id<=?", (late,))
        while True:
            now = self.ctx.clock()
            if now - hour * HOUR_MS >= ENTER_UNTIL_MS:
                return
            await self._marks(hour, now)  # the :10 mark is taken on time however long the queue is
            row = self.db.execute(
                "SELECT p.id, p.user_id, p.side, p.round_id FROM round_picks p WHERE p.round_id=? AND p.status='queued' ORDER BY p.id LIMIT 1",
                (hour,),
            ).fetchone()
            if row is None:
                return
            if await self._write("UPDATE round_picks SET status='entering' WHERE id=? AND status='queued'", (row["id"],)) == 0:
                continue
            await self._enter_one(row["id"], row["user_id"], row["side"], row["round_id"])

    async def _enter_one(self, pick_id: int, user_id: int, side: str, round_id: int) -> None:
        user = self.service.user(user_id)
        try:
            intent = await self.service.round_enter(user, side, round_id)
        except ApiError as error:
            await self._write("UPDATE round_picks SET status='refused', code=? WHERE id=?", (error.out.code.value, pick_id))
            return
        except Exception:
            # Whatever reached the database is found again by its ticket in `_settle`.
            logger.exception("round entry failed for pick %s", pick_id)
            return
        if intent.stage == "protected":
            await self._write("UPDATE round_picks SET intent_id=?, status='entered', entered_ms=? WHERE id=?", (intent.id, self.ctx.clock(), pick_id))
        else:
            await self._write("UPDATE round_picks SET intent_id=? WHERE id=?", (intent.id, pick_id))

    # ---------------------------------------------------------------- closing
    async def _close(self, hour: int, now: int) -> None:
        """At :50, close each entered position in the order it was entered. A position from an earlier
        hour that is somehow still open is closed at once."""
        due = hour if now - hour * HOUR_MS >= CLOSE_AT_MS else hour - 1
        rows = self.db.execute(
            "SELECT id, user_id, status, close_sent_ms FROM round_picks WHERE round_id<=? AND status IN ('entered','closing') "
            "ORDER BY round_id, entered_ms, id",
            (due,),
        ).fetchall()
        for row in rows:
            clock = self.ctx.clock()
            if row["status"] == "closing" and row["close_sent_ms"] is not None and clock - row["close_sent_ms"] < CLOSE_RETRY_MS:
                continue
            await self._write("UPDATE round_picks SET status='closing', close_sent_ms=? WHERE id=?", (clock, row["id"]))
            user = self.service.user(row["user_id"])
            try:
                await self.service.close(user, CloseIn(reason="round_end"))
            except ApiError as error:
                if error.out.code is not ErrorCode.NO_POSITION:
                    logger.warning("round close for pick %s: %s", row["id"], error.out.code.value)
            except Exception:
                logger.exception("round close failed for pick %s", row["id"])

    # ---------------------------------------------------------------- results
    async def _settle(self) -> None:
        """Move each open pick on from its intent's stage."""
        for row in self.db.execute(
            "SELECT p.id, p.user_id, p.round_id, p.status, p.intent_id FROM round_picks p WHERE p.status IN ('entering','entered','closing')"
        ).fetchall():
            intent_id = row["intent_id"]
            if intent_id is None:
                found = self.db.execute("SELECT id FROM intents WHERE ticket_id=?", (f"round:{row['round_id']}:{row['user_id']}",)).fetchone()
                if found is None:
                    continue  # still being entered, or a crash before the intent was written: `_stuck` below
                intent_id = found["id"]
                await self._write("UPDATE round_picks SET intent_id=? WHERE id=?", (intent_id, row["id"]))
            intent = self.service.intent(intent_id)
            now = self.ctx.clock()
            if intent.stage == "protected" and row["status"] == "entering":
                await self._write("UPDATE round_picks SET status='entered', entered_ms=? WHERE id=? AND status='entering'", (now, row["id"]))
            elif intent.stage in TERMINAL_STAGES:
                traded = self.db.execute("SELECT closed_ms FROM trades WHERE intent_id=?", (intent_id,)).fetchone()
                if traded is not None:
                    await self._write(
                        "UPDATE round_picks SET status='closed', closed_ms=?, entered_ms=COALESCE(entered_ms, ?) WHERE id=?",
                        (traded["closed_ms"] or now, now, row["id"]),
                    )
                else:
                    await self._write("UPDATE round_picks SET status='not_filled', code=? WHERE id=?", (intent.error_code or intent.stage.upper(), row["id"]))
        await self._stuck()

    async def _stuck(self) -> None:
        """A pick left 'entering' with no intent never traded: entries run one at a time inside the
        tick, so none is under way here. A crash before the intent was written, or an error raised
        before it, leaves one."""
        await self._write(
            "UPDATE round_picks SET status='not_filled', code='INTERNAL' WHERE status='entering' AND intent_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM intents i WHERE i.ticket_id='round:' || round_picks.round_id || ':' || round_picks.user_id)",
            (),
        )
