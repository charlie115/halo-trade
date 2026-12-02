"""Records each character's tour of the example account (/demo): the lines in its `lines.json`
"tour" block, spoken once in its own voice and saved beside its art as `art/tour/<lang>.json` plus
one MP3 per line. The example account plays these files and never makes the server speak.

A line whose text, voice and model have not changed is kept as it is, so running this again costs
nothing; a changed line gets a new file name, so no browser keeps playing the old one. Needs
HALO_ELEVENLABS_API_KEY and each character's HALO_VOICE_ID_* variable (HALO_VOICE_MODEL is
optional). Prints file names and counts only, never a key or a voice id.

    python scripts/record_tour.py [characters-dir]
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import httpx

from halo_trade import voice

OUTPUT_FORMAT = "mp3_44100_64"  # speech only: half the size of the server's live lines


def fingerprint(body: dict, voice_id: str) -> str:
    # Preserve existing file names for packs recorded with the original settings.
    parts = [body["model_id"], voice_id, body["language_code"], body["text"], OUTPUT_FORMAT]
    if "seed" in body:
        parts.append(body["seed"])
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:16]


def record(client: httpx.Client, key: str, voice_id: str, body: dict, cue: str | None) -> voice.Speech:
    response = client.post(
        voice.TTS_URL.format(voice=voice_id), params={"output_format": OUTPUT_FORMAT},
        headers={"xi-api-key": key, "Accept": "application/json"},
        json=body, timeout=60.0 if body["model_id"] == "eleven_v3" else voice.TTS_TIMEOUT_S,
    )
    if response.status_code != 200:
        raise SystemExit(f"the voice service answered {response.status_code}")
    return voice.parse_speech(response.content, cue)


def main(root: Path) -> int:
    key = os.environ.get("HALO_ELEVENLABS_API_KEY", "").strip()
    if not key:
        print("HALO_ELEVENLABS_API_KEY is not set")
        return 2
    model = os.environ.get("HALO_VOICE_MODEL", "").strip() or "eleven_flash_v2_5"
    packs = voice.load_characters(root)
    spent = 0
    with httpx.Client(timeout=voice.TTS_TIMEOUT_S) as client:
        for cid, character in packs.items():
            voice_id = voice.voice_id(character, packs)
            if voice_id is None:
                print(f"{cid}: no voice set, skipped")
                continue
            source = packs[character.voice_from] if character.voice_from else character
            folder = root / cid / "art" / "tour"
            for lang, lines in voice.tour_lines(root / cid).items():
                if set(lines) != set(voice.TOUR_KEYS):
                    print(f"{cid} {lang}: the tour needs every line ({', '.join(voice.TOUR_KEYS)}), skipped")
                    continue
                index = folder / f"{lang}.json"
                before = json.loads(index.read_text("utf-8")).get("lines", {}) if index.is_file() else {}
                after: dict[str, dict] = {}
                for name in voice.TOUR_KEYS:
                    line = lines[name]
                    body = source.speech_request(line.text, lang, model)
                    mark = fingerprint(body, voice_id)
                    old = before.get(name) or {}
                    audio = f"{lang}-{name}-{mark[:8]}.mp3"
                    if old.get("mark") == mark and (folder / audio).is_file():
                        after[name] = old
                        continue
                    speech = record(client, key, voice_id, body, source.voice_cue)
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / audio).write_bytes(speech.audio)
                    spent += len(body["text"])
                    entry = {"text": line.text, "emotion": line.emotion, "audio": audio, "mark": mark, "alignment": None}
                    if speech.chars:
                        entry["alignment"] = {"chars": speech.chars, "starts_ms": speech.starts_ms, "durs_ms": speech.durs_ms}
                    after[name] = entry
                    print(f"{cid} {lang} {name}: recorded {audio}")
                index.write_text(json.dumps({"lines": after}, ensure_ascii=False, indent=1) + "\n", "utf-8")
                kept = {entry["audio"] for entry in after.values()}
                for stale in folder.glob(f"{lang}-*.mp3"):
                    if stale.name not in kept:
                        stale.unlink()
    print(f"characters spoken this run: {spent}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "characters"))
