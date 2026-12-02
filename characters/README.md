# Character packs for the agent's face and voice (dashboard chat panel)

One folder per character. Swap or remove a character by changing its folder; no code changes.

| File | What it is |
|---|---|
| `character.json` | `id` (the folder name), `name` (en, ko), `renderer` (`portrait` or `parts`), `voice_env` (the env var holding its ElevenLabs voice id, e.g. `HALO_VOICE_ID_TAKAKI`) or `voice_from` (another character's voice), `order` (lower comes first; the first is the default), `icon` (a file in `art/` for the chat button), `theme` colours, `enabled` |
| `lines.json` | Its own greeting and idle lines per language, each starting with an emotion tag such as `[happy]`, and its `tour` of the example account (`greet`, `long`, `short`, `take_profit`, `stop`, `close`, `invite`) |
| `persona.md` | Notes on the character's personality, for whoever writes its lines |
| `art/` | Served at `/img/<id>/`: `manifest.json` for a portrait, `assets.json` for parts; the chat button's picture (`icon` in `character.json`, a small `.webp`, `.jpg` or `.png`); `tour/`, the recorded tour made by `scripts/record_tour.py` (run it again after changing a tour line) |

Takaki, Chloe, Twintail (`luna`) and Popo were taken from pokki-lounge (`ang562112/pokki-lounge`, branch `feat/takaki-voice`, commit `9b33b4c`). The art and the
avatar code are pokki's work: confirm the right to use them before a public deployment. These folders stay out of the open copy of this repository.

Mio (`mio`) and Lobi (`lobi`), both 2026-11-26, are HaloTrade's own: drawn with Codex image_gen from a reference picture the team supplied, in the way pokki made
Chloe, and built by `scripts/build_portrait.mjs` (ported from pokki's Chloe build, so it stays private too). Each `src/README.md` says how
to draw and build her again; the drawn frames (`src/raw/`) stay out of git and of the image.

Mio and Lobi also have Live2D models, as a trial (2026-11-27): `<id>/art/live2d/`, made as `mio/src/live2d/README.md`
and `lobi/src/live2d/README.md` say.
The chat panel draws it only with `?face=live2d` on a server that has Live2D's player files.

Clawbie is the default character in the slot previously used by Popo. Its portrait and Live2D models
share the approved crowned mascot artwork. The raised pincer moves at the shoulder and opens at its own hinge
during idle, greeting and speaking motions. Its Lumi voice uses `HALO_VOICE_ID_CLAW`.
The recorder and live speech both use the pack's optional `voice_model`, `voice_cue` and `voice_seed`. See `claw/src/live2d/README.md` for the authoring and export steps.
