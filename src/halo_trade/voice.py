"""The agent's voice and face on the dashboard: it speaks its chat replies, hears the owner, reads the
news word for word and announces its own decisions.

Nothing here can act. What is spoken is either a line built on the server from fixed templates,
numbers, closed-list values, the agent's own reason sentence and news titles read word for word, or
the chat assistant's own reply, which has read-only tools and can only propose a change that the
wallet signs. Nobody can send text to be spoken. News never goes through a model: asked for the
news, the server reads the titles out itself. Speech comes from ElevenLabs when `HALO_VOICE=on`, a
key and the character's voice are set; without them every line still comes back as text.

Characters are packs under `characters/<id>/` (`character.json`, `lines.json`, `art/`), so one can be
swapped for another without touching code. Their art is served at `/img/<id>/`, the paths the
avatar code was written for.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import Field

from . import plugin, rounds
from .chain.base import ChainUnavailable
from .context import AppContext
from .limits import ApiError
from .onboarding import (
    CHAT_PER_MIN, NO_STORE, ChatIn, SessionIn, _client_key, _ctx, _Deny, _limiter, _require_session, _service, _session_user, _Strict, eth_to_inj,
    voice_allowed,
)

logger = logging.getLogger(__name__)
router = APIRouter()

KINDS = ("greet", "idle", "market", "flash", "fed", "decision")
LANGS = ("en", "ko")
RENDERERS = ("portrait", "parts")
EMOTIONS = ("neutral", "happy", "laughing", "surprised", "explaining", "understood", "question", "empathy", "apology", "encourage", "confused")
ART_SUFFIXES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".json": "application/json", ".mp4": "video/mp4", ".mp3": "audio/mpeg",
                ".moc3": "application/octet-stream"}
# Live2D's player files, from the folder HALO_LIVE2D_VENDOR_DIR names (none: no /vendor/ at all).
VENDOR_SUFFIXES = {".js": "text/javascript", ".vert": "text/plain", ".frag": "text/plain"}
# A Live2D model beside a pack's art: art/live2d/<name>.model3.json and the files it lists.
_LIVE2D = re.compile(r"^live2d/[A-Za-z0-9_-]{1,40}\.model3\.json$")
# The example account's tour, recorded once per character by scripts/record_tour.py: the open position,
# how the last trade ended, and where to ask. Its text is in lines.json's "tour" block.
TOUR_KEYS = ("greet", "long", "short", "take_profit", "stop", "close", "invite")
MAX_LINE_CHARS = 400
MAX_TITLE_CHARS = 160
MAX_REASON_CHARS = 220
MAX_PACK_LINES = 12
FLASH_SLOTS = 5
TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps"
STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
STT_MODEL = "scribe_v1"
AUDIO_TYPES = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/wav": "wav"}
MAX_HEARD_BYTES = 1_000_000  # about a minute of speech as the browser records it; a question is seconds
MAX_SPOKEN_REPLY_CHARS = 500
HEAR_PER_MIN = 20  # per session
# The example account (/demo) with HALO_DEMO_VOICE=on: anyone may ask aloud and hear its scripted
# answers. No sign-in, so each address gets few a minute and the day has its own caps, apart from owners'.
DEMO_HEAR_PER_MIN = 6
DEMO_SPEAK_PER_MIN = 12
DEMO_SPEAK_MAX_CHARS = 600  # the example's longest scripted answer is well under this
DEMO_CHARS_PREFIX = "demo:"
ROUNDS_CHARS_PREFIX = "rounds:"  # the hourly rounds' lines, on their own daily cap
ROUNDS_SPEAK_PER_MIN = 30  # per client: a round has ten lines, in two languages
DEMO_HEARS_PREFIX = "demo-hear:"
TTS_TIMEOUT_S = 20.0
MAX_TTS_BYTES = 6 * 1024 * 1024
CACHE_ITEMS = 128

_ID = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
_VOICE_ENV = re.compile(r"^HALO_VOICE_ID_[A-Z0-9_]{1,32}$")
_VOICE_ID = re.compile(r"^[A-Za-z0-9]{10,40}$")
_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")
_ICON = re.compile(r"^[a-z0-9_-]{1,40}\.(?:jpg|png|webp)$")
_TAG = re.compile(r"^\s*\[([a-z]{3,12})\]\s*")
_LINK = re.compile(r"(?:https?://|www\.)\S+|0x[0-9a-fA-F]{8,}|inj1[0-9a-z]{20,}", re.IGNORECASE)


# ---------------------------------------------------------------------- character packs
@dataclass(frozen=True)
class Character:
    id: str
    name: dict[str, str]
    renderer: str
    voice_env: Optional[str]
    voice_from: Optional[str]
    theme: dict[str, str]
    lines: dict[str, dict[str, tuple[str, ...]]] = field(default_factory=dict)  # lang -> greet|idle -> lines
    icon: Optional[str] = None  # a small picture in art/ for the chat button
    tour: tuple[str, ...] = ()  # the languages its recorded tour is in (art/tour/<lang>.json)
    live2d: Optional[str] = None  # a Live2D model in art/ (art/live2d/<name>.model3.json), for the player trial
    live2d_frame: Optional[dict[str, float]] = None  # its framing in the panel, where it differs: zoom, headroom

    voice_model: Optional[str] = None
    voice_cue: Optional[str] = None
    voice_seed: Optional[int] = None

    def speech_request(self, text: str, lang: str, default_model: str) -> dict[str, Any]:
        body = {"text": f"[{self.voice_cue}] {text}" if self.voice_cue else text,
                "model_id": self.voice_model or default_model, "language_code": lang,
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}}
        if self.voice_seed is not None:
            body["seed"] = self.voice_seed
        return body

    def public(self, voiced: bool, live2d: bool = False) -> dict[str, Any]:
        out = {
            "id": self.id, "name": dict(self.name), "renderer": self.renderer, "art": f"/img/{self.id}/", "theme": dict(self.theme), "voiced": voiced,
            "icon": f"/img/{self.id}/{self.icon}" if self.icon else None, "tour": list(self.tour),
        }
        if live2d and self.live2d:  # only where the server offers the player
            out["live2d"] = f"/img/{self.id}/{self.live2d}"
            if self.live2d_frame:
                out["live2d_frame"] = dict(self.live2d_frame)
        return out


def characters_root(ctx: AppContext) -> Path:
    configured = ctx.settings.characters_dir
    return Path(configured) if configured else Path(__file__).resolve().parents[2] / "characters"


def _pack_lines(raw: Any) -> dict[str, dict[str, tuple[str, ...]]]:
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    if not isinstance(raw, dict):
        return out
    for lang in LANGS:
        block = raw.get(lang)
        if not isinstance(block, dict):
            continue
        out[lang] = {}
        for key in ("greet", "idle"):
            lines = block.get(key)
            if isinstance(lines, list):
                kept = tuple(_one_line(line)[:MAX_LINE_CHARS] for line in lines[:MAX_PACK_LINES] if isinstance(line, str) and _one_line(line))
                if kept:
                    out[lang][key] = kept
    return out


def _live2d_frame(frame: Any) -> bool:
    """A Live2D model's framing: how close (zoom 0.5-3) and the room above the eyes (headroom 0-1)."""
    limits = {"zoom": (0.5, 3.0), "headroom": (0.0, 1.0)}
    return isinstance(frame, dict) and bool(frame) and all(
        key in limits and isinstance(value, (int, float)) and not isinstance(value, bool) and limits[key][0] <= value <= limits[key][1]
        for key, value in frame.items())


def load_characters(root: Path) -> dict[str, Character]:
    """Every pack under `root` that reads cleanly and is switched on, by its `order` (then name); the
    first is the one a new viewer sees. A broken pack is skipped with a warning and the rest still
    load; with no folder there are simply no characters."""
    found: dict[str, tuple[int, Character]] = {}
    if not root.is_dir():
        return found
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        try:
            meta = json.loads((folder / "character.json").read_text("utf-8"))
            cid = meta["id"]
            if cid != folder.name or not _ID.match(cid) or meta.get("enabled", True) is not True:
                continue
            name = {lang: _one_line(meta["name"][lang])[:40] for lang in LANGS}
            renderer = meta["renderer"]
            voice_env = meta.get("voice_env")
            voice_from = meta.get("voice_from")
            order = meta.get("order", 100)
            if not isinstance(order, int) or isinstance(order, bool) or not 0 <= order <= 999:
                raise ValueError("bad order")
            theme = {key: value for key, value in (meta.get("theme") or {}).items() if key in ("accent", "accent2", "bg") and isinstance(value, str) and _COLOUR.match(value)}
            if renderer not in RENDERERS or not all(name.values()) or not (folder / "art").is_dir():
                raise ValueError("bad pack")
            if voice_env is not None and not (isinstance(voice_env, str) and _VOICE_ENV.match(voice_env)):
                raise ValueError("bad voice_env")
            if voice_from is not None and not (isinstance(voice_from, str) and _ID.match(voice_from)):
                raise ValueError("bad voice_from")
            model, cue, seed = (meta.get(key) for key in ("voice_model", "voice_cue", "voice_seed"))
            if model is not None and not re.fullmatch(r"[a-z0-9_]{1,64}", model):
                raise ValueError("bad voice_model")
            if cue is not None and not re.fullmatch(r"[a-z ]{1,40}", cue):
                raise ValueError("bad voice_cue")
            if seed is not None and (type(seed) is not int or not 0 <= seed < 2**31):
                raise ValueError("bad voice_seed")
            icon = meta.get("icon")
            if icon is not None and not (isinstance(icon, str) and _ICON.match(icon) and (folder / "art" / icon).is_file()):
                raise ValueError("bad icon")
            lines_path = folder / "lines.json"
            lines = _pack_lines(json.loads(lines_path.read_text("utf-8"))) if lines_path.is_file() else {}
            tour = tuple(lang for lang in LANGS if (folder / "art" / "tour" / f"{lang}.json").is_file())
            live2d = meta.get("live2d")
            if live2d is not None and not (isinstance(live2d, str) and _LIVE2D.match(live2d) and (folder / "art" / live2d).is_file()):
                raise ValueError("bad live2d")
            frame = meta.get("live2d_frame")
            if frame is not None and not (live2d and _live2d_frame(frame)):
                raise ValueError("bad live2d_frame")
            found[cid] = (order, Character(cid, name, renderer, voice_env, voice_from, theme, lines, icon, tour, live2d, dict(frame) if frame else None,
                                          voice_model=model, voice_cue=cue, voice_seed=seed))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("character pack %s skipped: %s", folder.name, type(exc).__name__)
    return {cid: character for cid, (_, character) in sorted(found.items(), key=lambda item: (item[1][0], item[0]))}


def _characters(request: Request) -> dict[str, Character]:
    state = request.app.state
    packs = getattr(state, "voice_characters", None)
    if packs is None:
        packs = state.voice_characters = load_characters(characters_root(_ctx(request)))
    return packs


def voice_id(character: Character, packs: dict[str, Character]) -> Optional[str]:
    """The ElevenLabs voice for this character: its own, or the one it borrows. None when unset."""
    source = packs.get(character.voice_from) if character.voice_from else character
    if source is None or not source.voice_env:
        return None
    value = os.environ.get(source.voice_env, "").strip()
    return value if _VOICE_ID.match(value) else None


# ---------------------------------------------------------------------- lines
def _one_line(text: Any) -> str:
    """One line of plain text: no control characters, no links, addresses or long hex, spaces collapsed."""
    if not isinstance(text, str):
        return ""
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C" or ch in " \t\n")
    return " ".join(_LINK.sub(" ", text).split())


@dataclass(frozen=True)
class Line:
    text: str  # what is said and shown, without the emotion tag
    emotion: str
    empty: bool = False  # the "nothing to say about that" variant: no market read, no news, no decision


def tour_lines(folder: Path) -> dict[str, dict[str, Line]]:
    """The tour's lines from a pack's lines.json, per language: only known keys, each one line."""
    path = folder / "lines.json"
    raw = json.loads(path.read_text("utf-8")).get("tour") if path.is_file() else None
    out: dict[str, dict[str, Line]] = {}
    for lang in LANGS:
        block = raw.get(lang) if isinstance(raw, dict) else None
        if isinstance(block, dict):
            kept = {key: split_tag(block[key]) for key in TOUR_KEYS if isinstance(block.get(key), str)}
            out[lang] = {key: line for key, line in kept.items() if line.text}
    return out


def split_tag(raw: str, empty: bool = False) -> Line:
    """`[happy] Hi!` -> Line("Hi!", "happy"). An unknown tag is dropped and reads as neutral."""
    match = _TAG.match(raw)
    emotion = "neutral"
    if match:
        raw = raw[match.end():]
        if match.group(1) in EMOTIONS:
            emotion = match.group(1)
    return Line(_one_line(raw)[:MAX_LINE_CHARS], emotion, empty)


BIAS = {"en": {"bullish": "leaning up", "bearish": "leaning down", "mixed": "mixed", "neutral": "flat"},
        "ko": {"bullish": "오름 쪽", "bearish": "내림 쪽", "mixed": "엇갈림", "neutral": "보합"}}
RISK = {"en": {"none": "low", "elevated": "elevated", "high": "high"},
        "ko": {"none": "낮음", "elevated": "조금 높음", "high": "높음"}}
SIDE = {"en": {"long": "long", "short": "short"}, "ko": {"long": "롱", "short": "숏"}}
TEXT = {
    "en": {
        "market": "[explaining] Right now the outlook is {bias}, and news risk is {risk}.",
        "market_fear": " Fear and greed sits at {fear}.",
        "market_none": "[understood] I can't read the market desk right now, so I'll leave that one.",
        "flash": "[explaining] Breaking, from {source}: {title}.",
        "flash_none": "[understood] No breaking news in the last few hours.",
        "fed": "[explaining] The Fed decides in about {hours}. By default, Steady and Trend stop opening new trades six hours before.",
        "fed_soon": "less than an hour",
        "fed_hours": "{n} hours",
        "fed_none": "[understood] No Fed decision in the next week.",
        "entered": "[happy] {ago}, the agent went {side}. {reason} Its stop-loss sits on Injective.",
        "hold": "[explaining] {ago}, the agent held. {reason}",
        "closed": "[explaining] {ago}, the agent closed its position. {reason}",
        "rejected": "[understood] {ago}, the agent wanted in, but the rules said no, so nothing was placed.",
        "quiet": "[understood] {ago}, there was no decision. When the agent can't read the market, it stays out.",
        "decision_none": "[understood] No decisions yet. Once the agent is started, it decides on its own interval.",
        "now": "Just now", "minutes": "{n} minutes ago", "hours": "{n} hours ago",
        "news": "[explaining] Here's the latest. {items}",
        "news_none": "[understood] Nothing new in the last few hours.",
    },
    "ko": {
        "market": "[explaining] 지금 시장 흐름은 {bias}이고, 뉴스 위험은 {risk}야.",
        "market_fear": " 공포·탐욕 지수는 {fear}이야.",
        "market_none": "[understood] 지금은 시장 정보를 못 읽었어. 그건 잠깐 넘어갈게.",
        "flash": "[explaining] 속보야, {source}: {title}",
        "flash_none": "[understood] 최근 몇 시간 동안 들어온 속보는 없어.",
        "fed": "[explaining] 연준 금리 발표까지 {hours} 남았어. 기본 설정이면 Steady랑 Trend는 발표 6시간 전부터 새로 들어가지 않아.",
        "fed_soon": "한 시간도 안",
        "fed_hours": "약 {n}시간",
        "fed_none": "[understood] 앞으로 일주일 안에는 연준 발표가 없어.",
        "entered": "[happy] {ago}, 에이전트가 {side}으로 들어갔어. {reason} 손절은 인젝티브 체인에 걸려 있어.",
        "hold": "[explaining] {ago}, 에이전트는 기다리기로 했어. {reason}",
        "closed": "[explaining] {ago}, 에이전트가 포지션을 정리했어. {reason}",
        "rejected": "[understood] {ago}, 에이전트가 들어가려 했는데 규칙이 막아서 주문은 안 나갔어.",
        "quiet": "[understood] {ago} 확인했을 땐 판단이 없었어. 시장을 제대로 못 읽으면 에이전트는 쉬어.",
        "decision_none": "[understood] 아직 판단 기록이 없어. 에이전트를 켜면 정해진 주기마다 판단해.",
        "now": "방금", "minutes": "{n}분 전", "hours": "{n}시간 전",
        "news": "[explaining] 최근 소식이야. {items}",
        "news_none": "[understood] 최근 몇 시간 동안 새 소식이 없어.",
    },
}


def _ago(lang: str, created_ms: int, now_ms: int) -> str:
    minutes = max(0, (now_ms - created_ms) // 60_000)
    if minutes < 2:
        return TEXT[lang]["now"]
    if minutes < 120:
        return TEXT[lang]["minutes"].format(n=minutes)
    return TEXT[lang]["hours"].format(n=minutes // 60)


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def compose(kind: str, character: Character, lang: str, *, now_ms: int, pick: int = 0, index: int = 0,
            market: Optional[dict[str, Any]] = None, decision: Optional[dict[str, Any]] = None) -> Line:
    """The line for `kind`, from templates and data only. Never raises on odd data: it says less."""
    words = TEXT[lang]
    if kind in ("greet", "idle"):
        choices = character.lines.get(lang, {}).get(kind) or character.lines.get("en", {}).get(kind) or (f"[happy] {character.name[lang]}.",)
        return split_tag(choices[pick % len(choices)])
    if kind == "market":
        market = market or {}
        bias, risk = BIAS[lang].get(market.get("bias")), RISK[lang].get(market.get("event_risk"))
        if not bias or not risk:
            return split_tag(words["market_none"], empty=True)
        text = words["market"].format(bias=bias, risk=risk)
        fear = _finite(market.get("fear_greed"))
        if fear is not None and 0 <= fear <= 100:
            text += words["market_fear"].format(fear=int(fear))
        return split_tag(text)
    if kind == "flash":
        flashes = (market or {}).get("flash") or []
        row = flashes[index] if 0 <= index < len(flashes) and isinstance(flashes[index], dict) else None
        title = _one_line(row.get("title"))[:MAX_TITLE_CHARS] if row else ""
        source = _one_line(row.get("source"))[:40] if row else ""
        if not title or not source or _DATA_LINE.search(title):  # a data release is not announced
            return split_tag(words["flash_none"], empty=True)
        return split_tag(words["flash"].format(source=source, title=title.rstrip(".")))
    if kind == "fed":
        hours = _finite((market or {}).get("fomc_in_hours"))
        if hours is None or not 0 <= hours <= 168:
            return split_tag(words["fed_none"], empty=True)
        spoken = words["fed_soon"] if hours < 1 else words["fed_hours"].format(n=round(hours))
        return split_tag(words["fed"].format(hours=spoken))
    if kind == "decision":
        if not decision:
            return split_tag(words["decision_none"], empty=True)
        ago = _ago(lang, int(decision.get("created_ms") or now_ms), now_ms)
        reason = _one_line(decision.get("reason"))[:MAX_REASON_CHARS]
        if reason and reason[-1] not in ".!?。":
            reason += "."
        outcome = decision.get("outcome")
        if outcome == "entered":
            side = SIDE[lang].get(decision.get("side") or "")
            text = words["entered"].format(ago=ago, side=side, reason=reason) if side else words["quiet"].format(ago=ago)
        elif outcome in ("hold", "closed"):
            text = words[outcome].format(ago=ago, reason=reason)
        elif outcome == "rejected":
            text = words["rejected"].format(ago=ago)
        else:
            text = words["quiet"].format(ago=ago)
        return split_tag(text)
    raise ValueError(f"unknown kind {kind!r}")


_NEWS_ASK = re.compile(r"\b(?:news|headlines?|breaking)\b|뉴스|속보|헤드라인", re.IGNORECASE)
_NOT_NEWS = re.compile(r"news[\s-]*risk|뉴스\s*위험", re.IGNORECASE)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
# A data release, not news: a title tagged with its period ("LME nickel inventory change (Nov.25)",
# "ZEW Current Conditions (Nov)", "GDP (Q3)"), a month-on-month figure, or the LME's stock tallies.
# A sentence that reports the figure ("ZEW sentiment rose to 2.3 in November") is news and stays.
_DATA_LINE = re.compile(
    r"\((?:" + _MONTH + r"\.?\s*\d{0,2}|q[1-4]|h[12])\)\s*$|\binventory change\b|\b(?:mom|yoy|qoq)\b|^lme\b[^.]*\b(?:stocks?|inventor(?:y|ies))\b",
    re.IGNORECASE,
)
NEWS_ITEMS = 3
NEWS_FLASHES = 2  # of the three, breaking news first, then a crypto headline
NEWS_HEADLINES = 1


def _news_items(rows: Any) -> list[tuple[str, str]]:
    """(key, "Source: Title.") for each readable row in order: no data releases, no repeats."""
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        title = _one_line(row.get("title"))[:MAX_TITLE_CHARS].rstrip(".")
        source = _one_line(row.get("source"))[:40]
        key = title.casefold()
        if title and source and key not in seen and not _DATA_LINE.search(title):
            seen.add(key)
            items.append((key, f"{source}: {title}."))
    return items


def news_reply(text: str, lang: str, market: Optional[dict[str, Any]]) -> Optional[Line]:
    """For a short "what's the news?", two breaking-news titles and one crypto headline, read word for
    word and never through a model (more of one when the other is short; data releases left out).
    None for anything else, which goes to the chat assistant."""
    asked = " ".join(str(text or "").split())
    if len(asked) > 80 or not _NEWS_ASK.search(asked) or _NOT_NEWS.search(asked):
        return None
    market = market or {}
    flashes = _news_items(market.get("flash"))
    chosen = {key for key, _ in flashes[:NEWS_FLASHES]}
    headlines = [item for item in _news_items(market.get("headlines")) if item[0] not in chosen]
    picked = flashes[:NEWS_FLASHES] + headlines[:NEWS_HEADLINES]
    picked += (headlines[NEWS_HEADLINES:] + flashes[NEWS_FLASHES:])[: NEWS_ITEMS - len(picked)]
    if not picked:
        return split_tag(TEXT[lang]["news_none"], empty=True)
    return split_tag(TEXT[lang]["news"].format(items=" ".join(text for _, text in picked)))


def spoken(text: str) -> str:
    """A reply cut for speech: one line, at most MAX_SPOKEN_REPLY_CHARS, ending at a sentence if it can."""
    line = _one_line(text)
    if len(line) <= MAX_SPOKEN_REPLY_CHARS:
        return line
    cut = line[:MAX_SPOKEN_REPLY_CHARS]
    end = max(cut.rfind(mark) for mark in ".!?。")
    return cut[: end + 1] if end > MAX_SPOKEN_REPLY_CHARS // 2 else cut


# ---------------------------------------------------------------------- speech
@dataclass(frozen=True)
class Speech:
    audio: bytes  # MP3
    chars: list[str]
    starts_ms: list[int]
    durs_ms: list[int]


def parse_speech(body: bytes, cue: Optional[str] = None) -> Speech:
    """ElevenLabs' answer with timestamps, checked. Raises ValueError on anything else."""
    data = json.loads(body)
    audio = base64.b64decode(data["audio_base64"], validate=True)
    if not audio:
        raise ValueError("no audio")
    align = data.get("alignment") or {}
    chars = align.get("characters") or []
    starts = align.get("character_start_times_seconds") or []
    ends = align.get("character_end_times_seconds") or []
    if not (isinstance(chars, list) and isinstance(starts, list) and isinstance(ends, list)) or not len(chars) == len(starts) == len(ends):
        chars, starts, ends = [], [], []
    keep_chars, keep_starts, keep_durs = [], [], []
    for ch, start, end in zip(chars, starts, ends):
        start_f, end_f = _finite(start), _finite(end)
        if not isinstance(ch, str) or start_f is None or end_f is None or end_f < start_f or start_f < 0:
            return Speech(audio, [], [], [])  # a broken alignment: the mouth follows the sound alone
        keep_chars.append(ch[:2])
        keep_starts.append(round(start_f * 1000))
        keep_durs.append(round((end_f - start_f) * 1000))
    # v3 can include the unspoken direction in its timestamps. Keep the original timing of the words.
    if cue and "".join(keep_chars).startswith(f"[{cue}]"):
        count = len(cue) + 2
        if keep_chars[count:count + 1] == [" "]:
            count += 1
        return Speech(audio, keep_chars[count:], keep_starts[count:], keep_durs[count:])
    return Speech(audio, keep_chars, keep_starts, keep_durs)


def owner_chars(user_id: int) -> str:
    """One wallet's own speech count in `voice_usage`, beside the day's total."""
    return f"user:{user_id}:"


def owner_hears(user_id: int) -> str:
    """One wallet's own spoken questions in `voice_usage`."""
    return f"user-hear:{user_id}:"


class Voice:
    """One HTTP client for the voice service, a small cache of finished lines and the daily caps: the
    day's total, and each wallet's own share of it."""

    def __init__(self, ctx: AppContext, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.ctx = ctx
        self._http = httpx.AsyncClient(timeout=TTS_TIMEOUT_S, follow_redirects=False, transport=transport)
        self._cache: OrderedDict[str, Speech] = OrderedDict()

    @property
    def configured(self) -> bool:
        settings = self.ctx.settings
        return settings.voice_on and bool(settings.elevenlabs_api_key)

    def _day(self) -> str:
        return datetime.fromtimestamp(self.ctx.clock() / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

    def used_today(self, prefix: str = "") -> int:
        row = self.ctx.db.execute("SELECT chars FROM voice_usage WHERE day=?", (prefix + self._day(),)).fetchone()
        return int(row["chars"]) if row else 0

    def _spend(self, chars: int, prefix: str = "") -> None:
        self.ctx.db.execute(
            "INSERT INTO voice_usage(day, chars) VALUES(?, ?) ON CONFLICT(day) DO UPDATE SET chars = chars + excluded.chars",
            (prefix + self._day(), chars),
        )

    def heard_today(self, prefix: str = "hear:") -> int:
        return self.used_today(prefix)

    async def hear(
        self, audio: bytes, mime: str, lang: str, *, demo: bool = False, owner: Optional[int] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """(what was said, None), or (None, why not). Each try counts toward the day's cap: the
        owners' one, or with `demo` the example account's own; with `owner`, that wallet's own too."""
        prefix, cap = (DEMO_HEARS_PREFIX, self.ctx.settings.demo_voice_daily_hears) if demo else ("hear:", self.ctx.settings.voice_daily_hears)
        mine = None if demo or owner is None else owner_hears(owner)
        if mine is not None and self.heard_today(mine) >= self.ctx.settings.voice_user_daily_hears:
            return None, "VOICE_USER_BUDGET"
        if self.heard_today(prefix) >= cap:
            return None, "VOICE_BUDGET"
        self._spend(1, prefix)
        if mine is not None:
            self._spend(1, mine)
        try:
            response = await self._http.post(
                STT_URL,
                headers={"xi-api-key": self.ctx.settings.elevenlabs_api_key, "Accept": "application/json"},
                data={"model_id": STT_MODEL, "language_code": lang, "tag_audio_events": "false"},
                files={"file": (f"question.{AUDIO_TYPES[mime]}", audio, mime)},
            )
            if response.status_code != 200:
                logger.warning("speech-to-text answered %s", response.status_code)
                return None, "VOICE_FAILED"
            text = response.json().get("text")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("speech-to-text failed: %s", type(exc).__name__)
            return None, "VOICE_FAILED"
        return (_one_line(text) if isinstance(text, str) else ""), None

    async def speak(
        self, text: str, voice: str, lang: str, character: Character, *, demo: bool = False, budget: Optional[tuple[str, int]] = None,
        owner: Optional[int] = None,
    ) -> tuple[Optional[Speech], Optional[str]]:
        """(speech, None), or (None, why not). A cached line costs nothing and is not counted. With
        `demo` it counts toward the example account's own cap instead of the owners'; `budget`
        names another (prefix, daily cap), as the hourly rounds' lines have. With `owner`, an owner's
        line also counts toward that wallet's own daily share."""
        if budget is not None:
            prefix, cap = budget
        else:
            prefix, cap = (DEMO_CHARS_PREFIX, self.ctx.settings.demo_voice_daily_chars) if demo else ("", self.ctx.settings.voice_daily_chars)
        body = character.speech_request(text, lang, self.ctx.settings.voice_model)
        key = hashlib.sha256(json.dumps([voice, body]).encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached, None
        cost = len(body["text"])
        mine = None if demo or budget is not None or owner is None else owner_chars(owner)
        if mine is not None and self.used_today(mine) + cost > self.ctx.settings.voice_user_daily_chars:
            return None, "VOICE_USER_BUDGET"
        if self.used_today(prefix) + cost > cap:
            return None, "VOICE_BUDGET"
        try:
            async with self._http.stream(
                "POST", TTS_URL.format(voice=voice), params={"output_format": "mp3_44100_128"},
                headers={"xi-api-key": self.ctx.settings.elevenlabs_api_key, "Accept": "application/json"}, json=body,
                timeout=60.0 if body["model_id"] == "eleven_v3" else TTS_TIMEOUT_S,
            ) as response:
                if response.status_code != 200:
                    logger.warning("voice service answered %s", response.status_code)
                    return None, "VOICE_FAILED"
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_TTS_BYTES:
                        return None, "VOICE_FAILED"
            speech = parse_speech(bytes(data), character.voice_cue)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("voice service failed: %s", type(exc).__name__)
            return None, "VOICE_FAILED"
        self._spend(cost, prefix)
        if mine is not None:
            self._spend(cost, mine)
        self._cache[key] = speech
        while len(self._cache) > CACHE_ITEMS:
            self._cache.popitem(last=False)
        return speech, None

    async def aclose(self) -> None:
        await self._http.aclose()


async def _code_only(work: Any) -> Any:
    """The site's code-only body for a refusal, as onboarding's `_denied` gives (which cannot wrap
    these routes: it resolves their annotations in its own module)."""
    try:
        return await work
    except _Deny as deny:
        return JSONResponse({"ok": False, "code": deny.code, "limit": deny.limit, **deny.extra}, status_code=deny.status)
    except ApiError as error:
        return JSONResponse(error.out.model_dump(mode="json"), status_code=error.status)
    except ChainUnavailable:
        return JSONResponse({"ok": False, "code": "CHAIN_UNAVAILABLE", "limit": None}, status_code=503)


def _voice(request: Request) -> Voice:
    state = request.app.state
    voice = getattr(state, "voice", None)
    if voice is None:
        voice = state.voice = Voice(_ctx(request))
    return voice


# ---------------------------------------------------------------------- routes
async def _speak_into(
    request: Request, answer: dict[str, Any], character: Optional[Character], text: str, lang: str, *, demo: bool = False,
    budget: Optional[tuple[str, int]] = None, owner: Optional[int] = None,
) -> None:
    """Adds `audio` and `alignment` to `answer`, or says in `voice_reason` why there is none."""
    packs = _characters(request)
    voice = _voice(request)
    speaker = voice_id(character, packs) if character else None
    answer.update(audio=None, alignment=None, voice_reason=None)
    if not voice.configured:
        answer["voice_reason"] = "VOICE_OFF"
    elif speaker is None:
        answer["voice_reason"] = "NO_VOICE"
    elif text:
        source = packs[character.voice_from] if character.voice_from else character
        speech, why = await voice.speak(text, speaker, lang, source, demo=demo, budget=budget, owner=owner)
        if speech is None:
            answer["voice_reason"] = why
        else:
            answer["audio"] = {"mime": "audio/mpeg", "base64": base64.b64encode(speech.audio).decode()}
            if speech.chars:
                answer["alignment"] = {"chars": speech.chars, "starts_ms": speech.starts_ms, "durs_ms": speech.durs_ms}


class LineIn(_Strict):
    character: str = Field(min_length=2, max_length=24)
    kind: Literal["greet", "idle", "market", "flash", "fed", "decision"]
    lang: Literal["en", "ko"] = "en"
    index: int = Field(default=0, ge=0, lt=FLASH_SLOTS)
    pick: int = Field(default=0, ge=0, lt=1000)
    eth_address: Optional[str] = Field(default=None, max_length=42)
    session: Optional[str] = Field(default=None, min_length=16, max_length=128)


def _session_inj(ctx: AppContext, eth_address: Optional[str], session: Optional[str], *, required: bool = False) -> Optional[str]:
    """The asking wallet's Injective address when a request came with its session. Where the route needs
    it a missing or wrong session is refused; elsewhere the request is answered as to anyone."""
    if eth_address is None or session is None:
        if required:
            raise _Deny(401, "SESSION_REQUIRED")
        return None
    try:
        checked = SessionIn(eth_address=eth_address, session=session)
        inj = eth_to_inj(checked.eth_address)
        _require_session(ctx, inj, checked.session, ctx.clock())
    except ValueError:
        if required:
            raise _Deny(422, "INVALID_INPUT") from None
        return None
    except _Deny:
        if required:
            raise
        return None
    return inj


def _signed_in(ctx: AppContext, body: LineIn, *, required: bool) -> Optional[str]:
    """`_session_inj` for a line: the latest decision needs the session; any other line is said as to
    anyone, on the day's total only."""
    return _session_inj(ctx, body.eth_address, body.session, required=required)


def _owner_of(ctx: AppContext, inj: Optional[str]) -> Optional[int]:
    row = None if inj is None else ctx.db.execute("SELECT id FROM users WHERE inj_address=?", (inj,)).fetchone()
    return None if row is None else int(row["id"])


def _latest_decision(ctx: AppContext, inj: Optional[str]) -> Optional[dict[str, Any]]:
    if inj is None:
        raise _Deny(401, "SESSION_REQUIRED")
    row = ctx.db.execute(
        "SELECT d.outcome, d.side, d.reason, d.created_ms FROM agent_decisions d JOIN users u ON u.id=d.user_id "
        "WHERE u.inj_address=? ORDER BY d.id DESC LIMIT 1",
        (inj,),
    ).fetchone()
    return None if row is None else dict(row)


def _market(ctx: AppContext) -> Optional[dict[str, Any]]:
    engine = plugin.engine()
    if engine is None:
        return None
    try:
        return engine.market_view(ctx)
    except Exception:  # the page view is best effort: the line just says less
        logger.exception("market view for the agent's voice failed")
        return None


class VoiceConfigIn(_Strict):
    eth_address: Optional[str] = Field(default=None, max_length=42)
    session: Optional[str] = Field(default=None, min_length=16, max_length=128)


@router.post("/onboard/voice/config")
async def voice_config_for(request: Request, body: VoiceConfigIn) -> dict[str, Any]:
    """As the GET, for this wallet: with HALO_VOICE_WALLETS set, only a wallet on it is offered the voice."""
    ctx = _ctx(request)
    return _voice_config(request, voice_allowed(ctx, _session_inj(ctx, body.eth_address, body.session)))


@router.get("/onboard/voice/config")
async def voice_config(request: Request) -> dict[str, Any]:
    return _voice_config(request, voice_allowed(_ctx(request), None))


def _voice_config(request: Request, allowed: bool) -> dict[str, Any]:
    packs = _characters(request)
    speaking = _voice(request).configured and allowed
    live2d = _live2d_dir(request) is not None
    return {
        "ok": True,
        "voice": speaking,
        "characters": [pack.public(speaking and voice_id(pack, packs) is not None, live2d) for pack in packs.values()],
        "kinds": list(KINDS),
    }


@router.post("/onboard/voice/line")
async def voice_line(request: Request, body: LineIn) -> Any:
    return await _code_only(_voice_line(request, body))


async def _voice_line(request: Request, body: LineIn) -> dict[str, Any]:
    ctx = _ctx(request)
    now = ctx.clock()
    packs = _characters(request)
    character = packs.get(body.character)
    if character is None:
        raise _Deny(404, "CHARACTER_NOT_FOUND")
    if not _limiter(request, "voice_line_limiter", ctx.settings.voice_per_min).allow(_client_key(request, ctx), now):
        raise _Deny(429, "RATE_LIMITED", limit=f"per_min={ctx.settings.voice_per_min}")
    inj = _signed_in(ctx, body, required=body.kind == "decision")
    decision = _latest_decision(ctx, inj) if body.kind == "decision" else None
    market = _market(ctx) if body.kind in ("market", "flash", "fed") else None
    line = compose(body.kind, character, body.lang, now_ms=now, pick=body.pick, index=body.index, market=market, decision=decision)
    answer: dict[str, Any] = {"ok": True, "text": line.text, "emotion": line.emotion, "empty": line.empty}
    if voice_allowed(ctx, inj):
        await _speak_into(request, answer, character, line.text, body.lang, owner=_owner_of(ctx, inj))
    else:
        answer.update(audio=None, alignment=None, voice_reason="VOICE_OFF")
    answer["reason"] = answer["voice_reason"]
    return answer


class VoiceChatIn(ChatIn):
    opened_view: Optional[Literal["overview", "chart", "trades", "insights", "backtest", "account"]] = None
    character: Optional[str] = Field(default=None, min_length=2, max_length=24)
    lang: Literal["en", "ko"] = "en"
    speak: bool = False


@router.post("/onboard/voice/chat")
async def voice_chat(request: Request, body: VoiceChatIn) -> Any:
    """The dashboard's chat, with the agent's voice. The news is read out by the server; anything
    else goes to the chat assistant exactly as `/onboard/chat` does. With `speak`, the reply comes
    back with its audio in the agent's voice."""
    return await _code_only(_voice_chat(request, body))


async def _voice_chat(request: Request, body: VoiceChatIn) -> JSONResponse:
    ctx = _ctx(request)
    user = _session_user(request, body, "chat_rate_limiter", CHAT_PER_MIN)
    news = None if body.opened_view else news_reply(body.text, body.lang, _market(ctx))
    if body.opened_view:
        reply = "여기서 볼 수 있어요." if body.lang == "ko" else "Here you go."
        answer: dict[str, Any] = {"reply": reply, "emotion": "neutral", "notice": False}
    elif news is not None:
        answer = {"reply": news.text, "notice": False, "proposal": None, "emotion": news.emotion}
    else:
        engine = plugin.engine()
        if engine is None:
            raise _Deny(409, "AGENT_UNAVAILABLE")
        answer = {**await engine.chat(_service(request), user, body.text, bring=getattr(request.app.state, "bridge", None)), "emotion": "neutral"}
    character = _characters(request).get(body.character or "")
    if body.speak and not answer.get("notice") and voice_allowed(ctx, user.inj_address):
        await _speak_into(request, answer, character, spoken(str(answer.get("reply") or "")), body.lang, owner=user.id)
    else:
        answer.update(audio=None, alignment=None, voice_reason="VOICE_OFF" if body.speak and not answer.get("notice") else None)
    return JSONResponse({"ok": True, **answer}, headers=NO_STORE)


class HearIn(SessionIn):
    audio_base64: str = Field(min_length=8, max_length=MAX_HEARD_BYTES * 4 // 3 + 8)
    mime: Literal["audio/webm", "audio/ogg", "audio/mp4", "audio/wav"]
    lang: Literal["en", "ko"] = "en"


@router.post("/onboard/voice/hear")
async def voice_hear(request: Request, body: HearIn) -> Any:
    """What the owner said, as text, so the page can send it as a chat message. Needs the voice on."""
    return await _code_only(_voice_hear(request, body))


async def _voice_hear(request: Request, body: HearIn) -> JSONResponse:
    user = _session_user(request, body, "voice_hear_limiter", HEAR_PER_MIN)
    voice = _voice(request)
    if not voice.configured or not voice_allowed(_ctx(request), user.inj_address):
        raise _Deny(409, "VOICE_OFF")
    try:
        audio = base64.b64decode(body.audio_base64, validate=True)
    except ValueError:
        raise _Deny(422, "INVALID_INPUT") from None
    if not audio or len(audio) > MAX_HEARD_BYTES:
        raise _Deny(413, "AUDIO_TOO_LONG", limit=f"bytes={MAX_HEARD_BYTES}")
    text, why = await voice.hear(audio, body.mime, body.lang, owner=user.id)
    if text is None:
        raise _Deny(503 if why == "VOICE_FAILED" else 429, why or "VOICE_FAILED")
    return JSONResponse({"ok": True, "text": text[:2000]}, headers=NO_STORE)


# ---------------------------------------------------------------------- the example account
def _demo_voice(request: Request, eth_address: Optional[str] = None, session: Optional[str] = None) -> Voice:
    ctx = _ctx(request)
    voice = _voice(request)
    if not (ctx.settings.demo_voice and voice.configured) or not voice_allowed(ctx, _session_inj(ctx, eth_address, session)):
        raise _Deny(409, "VOICE_OFF")
    return voice


def _demo_allow(request: Request, name: str, per_min: int) -> None:
    ctx = _ctx(request)
    if not _limiter(request, name, per_min).allow(_client_key(request, ctx), ctx.clock()):
        raise _Deny(429, "RATE_LIMITED", limit=f"per_min={per_min}")


@router.get("/demo/voice/config", include_in_schema=False)
async def demo_voice_config(request: Request) -> JSONResponse:
    """Whether the example account may hear a question and speak its answers here. Off unless
    HALO_DEMO_VOICE=on, and only with the server's voice itself on; with HALO_VOICE_WALLETS set, only
    for a wallet on it (the POST, with its session)."""
    ctx = _ctx(request)
    on = ctx.settings.demo_voice and _voice(request).configured and voice_allowed(ctx, None)
    return JSONResponse({"ok": True, "voice": on}, headers=NO_STORE)


@router.post("/demo/voice/config", include_in_schema=False)
async def demo_voice_config_for(request: Request, body: VoiceConfigIn) -> JSONResponse:
    ctx = _ctx(request)
    on = ctx.settings.demo_voice and _voice(request).configured and voice_allowed(ctx, _session_inj(ctx, body.eth_address, body.session))
    return JSONResponse({"ok": True, "voice": on}, headers=NO_STORE)


class DemoHearIn(_Strict):
    audio_base64: str = Field(min_length=8, max_length=MAX_HEARD_BYTES * 4 // 3 + 8)
    mime: Literal["audio/webm", "audio/ogg", "audio/mp4", "audio/wav"]
    lang: Literal["en", "ko"] = "en"
    eth_address: Optional[str] = Field(default=None, max_length=42)
    session: Optional[str] = Field(default=None, min_length=16, max_length=128)


@router.post("/demo/voice/hear", include_in_schema=False)
async def demo_voice_hear(request: Request, body: DemoHearIn) -> Any:
    """A visitor's spoken question to the example account, as text. The page answers it as if typed."""
    return await _code_only(_demo_voice_hear(request, body))


async def _demo_voice_hear(request: Request, body: DemoHearIn) -> JSONResponse:
    voice = _demo_voice(request, body.eth_address, body.session)
    _demo_allow(request, "demo_hear_limiter", DEMO_HEAR_PER_MIN)
    try:
        audio = base64.b64decode(body.audio_base64, validate=True)
    except ValueError:
        raise _Deny(422, "INVALID_INPUT") from None
    if not audio or len(audio) > MAX_HEARD_BYTES:
        raise _Deny(413, "AUDIO_TOO_LONG", limit=f"bytes={MAX_HEARD_BYTES}")
    text, why = await voice.hear(audio, body.mime, body.lang, demo=True)
    if text is None:
        raise _Deny(503 if why == "VOICE_FAILED" else 429, why or "VOICE_FAILED")
    return JSONResponse({"ok": True, "text": text[:2000]}, headers=NO_STORE)


class DemoSpeakIn(_Strict):
    character: str = Field(min_length=2, max_length=24)
    lang: Literal["en", "ko"] = "en"
    text: str = Field(min_length=1, max_length=DEMO_SPEAK_MAX_CHARS)
    eth_address: Optional[str] = Field(default=None, max_length=42)
    session: Optional[str] = Field(default=None, min_length=16, max_length=128)


@router.post("/demo/voice/speak", include_in_schema=False)
async def demo_voice_speak(request: Request, body: DemoSpeakIn) -> Any:
    """The example account's scripted answer, in the character's voice. The page writes the answer;
    this only says it. Repeated answers come from the cache and cost nothing."""
    return await _code_only(_demo_voice_speak(request, body))


async def _demo_voice_speak(request: Request, body: DemoSpeakIn) -> JSONResponse:
    _demo_voice(request, body.eth_address, body.session)
    _demo_allow(request, "demo_speak_limiter", DEMO_SPEAK_PER_MIN)
    character = _characters(request).get(body.character)
    if character is None:
        raise _Deny(404, "CHARACTER_NOT_FOUND")
    answer: dict[str, Any] = {"ok": True}
    await _speak_into(request, answer, character, spoken(body.text), body.lang, demo=True)
    return JSONResponse(answer, headers=NO_STORE)


class RoundLineIn(_Strict):
    round_id: int = Field(ge=0)
    slot: Literal["open", "m20", "m30", "m40", "close"]
    seq: int = Field(ge=0, lt=2)
    lang: Literal["en", "ko"] = "en"
    eth_address: Optional[str] = Field(default=None, max_length=42)
    session: Optional[str] = Field(default=None, min_length=16, max_length=128)


@router.post("/rounds/voice", include_in_schema=False)
async def rounds_voice(request: Request, body: RoundLineIn) -> Any:
    """One of a round's lines in its character's voice. The text is the server's own, already on the
    round (`round_lines`): nobody sends words to be spoken. Every viewer of a line shares one recording
    from the cache, so the cost follows the lines, not the viewers."""
    return await _code_only(_rounds_voice(request, body))


async def _rounds_voice(request: Request, body: RoundLineIn) -> JSONResponse:
    ctx = _ctx(request)
    if not ctx.settings.rounds_on:
        raise _Deny(404, "ROUNDS_OFF")
    _demo_allow(request, "rounds_speak_limiter", ROUNDS_SPEAK_PER_MIN)
    line = rounds.line_of(ctx.db, body.round_id, body.slot, body.seq)
    if line is None:
        raise _Deny(404, "LINE_NOT_FOUND")
    character = _characters(request).get(line.speaker)
    if character is None:
        raise _Deny(404, "CHARACTER_NOT_FOUND")
    answer: dict[str, Any] = {"ok": True}
    if not voice_allowed(ctx, _session_inj(ctx, body.eth_address, body.session)):
        answer.update(audio=None, alignment=None, voice_reason="VOICE_OFF")
        return JSONResponse(answer, headers=NO_STORE)
    budget = (ROUNDS_CHARS_PREFIX, ctx.settings.rounds_voice_daily_chars)
    await _speak_into(request, answer, character, line.ko if body.lang == "ko" else line.en, body.lang, budget=budget)
    return JSONResponse(answer, headers=NO_STORE)


@router.get("/img/characters.json", include_in_schema=False)
async def character_list(request: Request) -> JSONResponse:
    """The packs as a public file beside their art, for the example account, which reads files only:
    who they are, their pictures and tours. Nothing here says whether the server can speak."""
    packs = _characters(request)
    live2d = _live2d_dir(request) is not None
    return JSONResponse({"characters": [pack.public(False, live2d) for pack in packs.values()]}, headers={"Cache-Control": "public, max-age=300"})


def _live2d_dir(request: Request) -> Optional[Path]:
    configured = _ctx(request).settings.live2d_vendor_dir
    if not configured:
        return None
    root = Path(configured).resolve()
    return root if root.is_dir() else None


@router.get("/vendor/{file_path:path}", include_in_schema=False)
async def live2d_vendor(request: Request, file_path: str) -> Response:
    """Live2D's player files (Cubism Core, Web Framework and its shaders), only where the server is set
    up with them (HALO_LIVE2D_VENDOR_DIR); elsewhere there is no /vendor/ at all."""
    root = _live2d_dir(request)
    if root is None:
        return JSONResponse({"ok": False, "code": "NOT_FOUND", "limit": None}, status_code=404)
    target = (root / file_path).resolve()
    media_type = VENDOR_SUFFIXES.get(target.suffix.lower())
    if media_type is None or not target.is_relative_to(root) or not target.is_file():
        return JSONResponse({"ok": False, "code": "NOT_FOUND", "limit": None}, status_code=404)
    return FileResponse(target, media_type=media_type, headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


@router.get("/img/{character_id}/{file_path:path}", include_in_schema=False)
async def character_art(request: Request, character_id: str, file_path: str) -> Response:
    """A character's art, only from its own pack's `art/` folder and only of the listed kinds."""
    if character_id not in _characters(request):
        return JSONResponse({"ok": False, "code": "NOT_FOUND", "limit": None}, status_code=404)
    root = (characters_root(_ctx(request)) / character_id / "art").resolve()
    target = (root / file_path).resolve()
    media_type = ART_SUFFIXES.get(target.suffix.lower())
    if media_type is None or not target.is_relative_to(root) or not target.is_file():
        return JSONResponse({"ok": False, "code": "NOT_FOUND", "limit": None}, status_code=404)
    return FileResponse(target, media_type=media_type, headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})
