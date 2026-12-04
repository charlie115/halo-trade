// The agent's face and voice in the dashboard's chat panel. The character is the panel's header: its
// face (a tap shows it bigger), its name, what it is doing (speaking, listening), a voice switch and its
// settings (character, spoken language, Announce); its picture is on the chat button and beside each of
// its messages. It speaks its replies, hears the owner (tap the microphone, speak, it stops on a pause),
// greets them aloud when the button first opens the panel, and when "Announce" is on it says each new
// decision and reads new breaking news. What it says comes from the server: a chat reply, or a line
// built from templates; nothing typed here is spoken.
// The example account has the face too, with a recorded tour of what the example shows (its open
// position, how its last trade ended), played when its chat button opens the panel. It reads files
// under /img: the character list, the art and the recorded tour, and makes no /onboard call. Its
// scripted answers move the face without sound, unless the server offers the example a voice
// (HALO_DEMO_VOICE, `/demo/voice/config`): then a visitor may ask aloud (`/demo/voice/hear`) and
// hears each answer (`/demo/voice/speak`), with no sign-in. Without character art (the open copy) the panel shows no face,
// and with the server's voice off an owner's agent writes instead; the chat works as before.
import * as face from "@halo/face";
import { browserLangs, startLang } from "./lang.js";
import { createCompanionTouch, companionGroups } from "./companion-touch.js";
import { createHighFive, highFiveGroups, shellClick } from "./high-five.js";

const HANGUL = /[ㄱ-힝]/; // the example answers in the language the visitor wrote in
const CHARACTER_KEY = "halo-agent-character";
const VOICE_KEY = "halo-agent-voice";
const ANNOUNCE_KEY = "halo-agent-announce";
const LANG_KEY = "halo-agent-lang";
const BIG_KEY = "halo-agent-big";
const MET_KEY = "halo-agent-met"; // the panel was opened once: the button's bubble has done its job
const TEASED_KEY = "halo-agent-teased"; // this tab showed the hello bubble already (sessionStorage)
const TEASER_MS = 8_000; // the hello stays this long, once a session, then the button is only the face
const BUBBLE_MS = 9_000; // a line said outside the panel (just started) stays this long
// The Live2D trial: a character with a Live2D model is drawn with it only in a browser that asked for
// it with ?face=live2d (?face=art goes back), and only where the server offers the player.
const FACE_KEY = "halo-agent-face";
// Head and shoulders filling the square, as the drawn faces do (the player's own framing shows the bust).
const LIVE2D_FRAME = { zoom: 1.5, headroom: 0.34 };
const TOUR_ENDS = ["take_profit", "stop", "close"];
const MAX_LISTEN_MS = 15000;
const SILENCE_STOP_MS = 1200;
const SPEECH_RMS = 0.03;
const RECORD_TYPES = [["audio/webm;codecs=opus", "audio/webm"], ["audio/webm", "audio/webm"], ["audio/mp4", "audio/mp4"], ["audio/ogg;codecs=opus", "audio/ogg"]];
const UNSAID = "agent-unsaid"; // the CSS highlight that dims the words of a line still to be said

const WORDS = {
  voiceOn: "Voice on",
  voiceOff: "Voice off",
  announce: "Announce",
  talk: "Talk",
  listening: "Listening",
  hearing: "Hearing you",
  serverOff: "Voice is off on this server, so the agent writes instead.",
  noVoice: "This character has no voice yet, so it writes instead.",
  budget: "Today's speaking time is used up, so the agent writes instead.",
  userBudget: "You have used today's voice. It comes back at 00:00 UTC; until then the agent writes.",
  micBlocked: "The microphone is blocked. Allow it for this site in your browser, then try again.",
  notHeard: "I did not catch that. Try again, or type it.",
  demoNote: "In this example I say a short recorded tour. My answers here are written.",
  demoTalkNote: "Ask me aloud with the microphone, or type. I answer aloud too.",
  // The tour's last line where the example also speaks: the recorded one says its answers are written.
  talkInvite: {
    en: "Ask me anything below, with the microphone or by typing. I'll answer out loud.",
    ko: "아래에서 마이크로 말하거나 적어서 뭐든 물어봐. 목소리로 답해 줄게.",
  },
  ownerRole: "Your agent",
  demoRole: "Example account",
  speaking: "Speaking",
  voiceUnavailable: "Voice is off on this server",
  noTour: "This character has no recorded tour in this language yet.",
  bigger: "Show the face bigger",
  smaller: "Show the face smaller",
  teaserDemo: "Tap for a quick tour.",
  teaser: "Ask me anything.",
  introDemo: (name) => `I'm ${name}. Ask me how this example is doing, or play the tour.`,
  intro: (name) => `I'm ${name}, your agent. Ask me about my trades, my last decision or your settings.`,
};

function stored(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // A convenience only.
  }
}

function teasedThisTab() {
  try {
    return sessionStorage.getItem(TEASED_KEY) === "yes";
  } catch {
    return false;
  }
}

function markTeased() {
  try {
    sessionStorage.setItem(TEASED_KEY, "yes");
  } catch {
    // Without storage the bubble shows once per page instead.
  }
}

function base64Of(buffer) {
  const bytes = new Uint8Array(buffer);
  let text = "";
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(text);
}

/** host: { request(path, body), session() -> {eth, session}|null, demo() -> bool, heard(text), busy() -> bool,
 *          say(text) puts a line in the chat, tourState() -> { side, last } of the example account,
 *          doing() -> what the agent is doing ("Holding long"), changed() after another character } */
export function createAgentVoice(host) {
  const $ = (id) => document.getElementById(id);
  const els = {
    panel: $("chat"),
    name: $("chat-name"),
    status: $("agent-doing"),
    statusText: $("agent-doing-text"),
    voiceText: $("agent-voice-text"),
    micText: $("chat-mic-text"),
    more: $("agent-more"),
    settings: $("voice-settings"),
    box: $("agent-face"),
    canvas: $("agent-face-canvas"),
    character: $("agent-character"),
    lang: $("agent-lang"),
    voice: $("agent-voice"),
    announce: $("agent-announce"),
    note: $("agent-face-note"),
    mic: $("chat-mic"),
    big: $("agent-face-big"),
    tour: $("agent-tour"),
    launchFace: $("chat-face"),
    launchDot: $("chat-dot"),
    launchWord: $("chat-word"),
    teaser: $("chat-teaser"),
    teaserHello: $("chat-teaser-hello"),
    teaserText: $("chat-teaser-text"),
    askFace: $("ask-face"),
    askInput: $("ask-input"),
    chatInput: $("chat-input"),
  };
  const state = {
    config: null,
    current: null,
    avatar: null,
    // null until chosen: then on in the example (a visitor who taps for the tour wants to hear it), off
    // for an owner. Read through voiceOn(), as the page only knows it is the example once it has loaded.
    voice: stored(VOICE_KEY) === "on" ? true : stored(VOICE_KEY) === "off" ? false : null,
    announceOn: stored(ANNOUNCE_KEY) !== "off",
    lang: startLang(stored(LANG_KEY), browserLangs()), // the browser's language until the owner picks one
    // The face's size as the owner chose it ("on", "off"), or null: then big until the visitor asks
    // something (the example's tour plays with it big), and small once they talk (`short`).
    big: stored(BIG_KEY) === "on" ? true : stored(BIG_KEY) === "off" ? false : null,
    short: true,
    met: stored(MET_KEY) === "yes",
    teased: teasedThisTab(),
    teaserTimer: null,
    bubble: "", // a line said outside the panel, on the button's bubble for a few seconds
    bubbleTimer: null,
    greeted: false, // once per page: the first time the panel opens
    pendingGreeting: false, // opened before the character list arrived
    tourRun: 0, // bumped to stop a tour that is playing
    lineRun: 0,
    settingsOpen: false,
    flash: "", // a passing word under the name (no voice for this line, the microphone is blocked …)
    flashTimer: null,
    speaking: false,
    linePose: null,
    queue: [],
    recorder: null,
    listening: false,
    loading: false,
  };
  const player = face.available ? new face.SpeechPlayer() : null;

  // The size the face shows at: the owner's choice, else big while the conversation is short.
  function faceBig() {
    return (state.big ?? state.short) && !state.settingsOpen;
  }

  function enlarge() {
    state.big = true;
    state.settingsOpen = false;
    store(BIG_KEY, "on");
    paint();
  }

  const highFive = createHighFive({
    stage: els.box, action: $("agent-high-five"), targets: $("high-five-targets"),
    avatar: () => state.avatar, expand: enlarge, speaking: () => state.speaking,
    sound: () => {
      if (voiceOn() && !state.listening) {
        player?.unlock().then(() => shellClick(player.context)).catch(() => {});
      }
    },
  });
  const companion = createCompanionTouch({
    stage: els.box, targets: $("companion-targets"),
    controls: [
      { action: $("agent-character-play"), target: $("companion-target") },
      { action: $("agent-character-play-secondary"), target: $("companion-target-secondary") },
    ],
    avatar: () => state.avatar, expand: enlarge, audible: () => voiceOn() && !state.listening,
    audio: async () => { await player?.unlock(); return player?.context; },
  });
  document.addEventListener("visibilitychange", paint);

  // What stays true (the server has no voice, the example's tour) is in the settings; what just
  // happened is said for a few seconds under the name.
  function note(text) {
    els.note.textContent = text || "";
    els.note.hidden = !text;
  }

  function flash(text) {
    clearTimeout(state.flashTimer);
    state.flash = text || "";
    if (text) {
      state.flashTimer = setTimeout(() => {
        state.flash = "";
        paint();
      }, 6000);
    }
    paint();
  }

  /** The signed-in wallet for the voice routes (HALO_VOICE_WALLETS), or an empty body: asked as anyone. */
  function who() {
    return (host.who && host.who()) || {};
  }

  function voiceOn() {
    return state.voice ?? host.demo();
  }

  function serverVoice() {
    return Boolean(state.config?.voice);
  }

  function owner() {
    return !host.demo() && Boolean(host.session());
  }

  /** Who sees the face: the signed-in owner, or a visitor to the example account. */
  function viewer() {
    return host.demo() || owner();
  }

  /** The example speaks from its recordings (and through the server when it offers the example a
   *  voice), an owner's agent through the server. */
  function canSpeak() {
    if (host.demo()) return serverVoice() || Boolean(state.current?.tour?.includes(state.lang));
    return serverVoice();
  }

  function paint() {
    if (!state.loading && viewer() && face.available) {
      state.loading = true; // the characters are read once, at the first sign-in or in the example
      init();
    }
    const demo = host.demo();
    const shown = Boolean(face.available && state.current && viewer());
    const speaks = canSpeak();
    // The header: with a character, its face, name and state; without one, "Your agent" as before.
    els.panel.classList.toggle("has-face", shown);
    // The settings show every face to pick from, so while they are open the big face steps back to
    // the header: the two together left the conversation no room and pushed the box to type in out.
    const big = faceBig();
    els.panel.classList.toggle("face-big", shown && big);
    els.panel.classList.toggle("is-speaking", shown && state.speaking && voiceOn());
    els.panel.classList.toggle("is-listening", shown && state.listening);
    els.box.hidden = !shown;
    const interactive = shown && !els.panel.hidden && !state.settingsOpen && !state.listening;
    highFive.sync(interactive && state.current.id === "claw", big, state.lang);
    companion.sync(interactive && state.current.id, big, state.lang);
    els.name.textContent = shown ? state.current.name.en : WORDS.ownerRole;
    els.status.hidden = !shown;
    els.statusText.textContent = state.listening
      ? WORDS.listening
      : state.speaking && voiceOn()
        ? WORDS.speaking
        : state.flash || host.doing?.() || (demo ? WORDS.demoRole : WORDS.ownerRole);
    els.big.setAttribute("aria-pressed", String(big));
    els.big.setAttribute("aria-label", big ? WORDS.smaller : WORDS.bigger);
    els.voice.hidden = !shown;
    els.voice.disabled = !speaks;
    els.voice.setAttribute("aria-pressed", String(voiceOn() && speaks));
    els.voiceText.textContent = voiceOn() && speaks ? WORDS.voiceOn : WORDS.voiceOff;
    els.voice.title = speaks ? els.voiceText.textContent : demo ? WORDS.noTour : WORDS.voiceUnavailable;
    els.more.hidden = !shown;
    els.more.setAttribute("aria-expanded", String(shown && state.settingsOpen));
    els.settings.hidden = !(shown && state.settingsOpen);
    els.announce.hidden = demo; // the example has nothing new to announce: it has its tour instead
    els.announce.disabled = !serverVoice(); // it speaks, so without a voice there is nothing to announce
    els.announce.setAttribute("aria-pressed", String(state.announceOn && serverVoice()));
    els.tour.hidden = !(shown && demo);
    for (const pick of els.character.children) checkRadio(pick, pick.dataset.id === state.current?.id);
    for (const pick of els.lang.children) checkRadio(pick, pick.dataset.lang === state.lang);
    const canTalk = shown && serverVoice() && typeof MediaRecorder === "function";
    els.mic.hidden = !canTalk;
    els.micText.textContent = state.listening ? WORDS.listening : WORDS.talk;
    els.mic.title = els.micText.textContent;
    els.mic.setAttribute("aria-pressed", String(state.listening));
    els.mic.disabled = !state.listening && host.busy();
    if (shown && demo) note(serverVoice() ? WORDS.demoTalkNote : speaks ? WORDS.demoNote : WORDS.noTour);
    else if (shown) note(serverVoice() ? "" : WORDS.serverOff);
    // The chat button and the overview's ask row: the character's picture and name, and a hello on the
    // button until the panel has been opened once. The button rings like the face while it speaks.
    const icon = shown ? state.current.icon : null;
    const name = shown ? state.current.name.en : "";
    for (const img of [els.launchFace, els.askFace]) {
      if (icon && img.getAttribute("src") !== icon) img.src = icon;
      img.hidden = !icon;
    }
    els.launchDot.hidden = Boolean(icon);
    els.launchWord.textContent = icon ? `Ask ${name}` : "Ask";
    els.launchFace.parentElement.classList.toggle("has-face", Boolean(icon));
    els.launchFace.parentElement.classList.toggle("is-speaking", Boolean(icon) && state.speaking && voiceOn());
    els.askInput.placeholder = shown ? `Ask ${name} anything` : "Ask your agent anything";
    els.chatInput.placeholder = shown ? `Message ${name}` : "Message your agent";
    // The hello over the button: once a tab, for a few seconds, so it never sits over the page's
    // controls for long. A line said outside the panel (just started) uses the same bubble.
    const hello = Boolean(icon) && !state.met && !state.teased;
    if (hello && !state.teaserTimer) {
      state.teaserTimer = setTimeout(() => {
        state.teased = true;
        markTeased();
        paint();
      }, TEASER_MS);
    }
    els.teaser.hidden = !icon || !(state.bubble || hello);
    els.teaserHello.textContent = icon ? (state.bubble ? name : `Hi, I'm ${name}!`) : "";
    els.teaserText.textContent = state.bubble || (demo ? WORDS.teaserDemo : WORDS.teaser);
  }

  /** A line the agent says outside the panel, on the button's bubble for a few seconds. */
  function hello(text) {
    state.bubble = String(text || "");
    clearTimeout(state.bubbleTimer);
    state.bubbleTimer = setTimeout(() => {
      state.bubble = "";
      paint();
    }, BUBBLE_MS);
    paint();
  }

  /** How many questions the visitor has asked: the face is big until the first, then steps back. */
  function conversation(asked) {
    const short = asked === 0;
    if (short === state.short) return;
    state.short = short;
    paint();
  }

  // One choice of a radio group (characters, languages): checked, and the one Tab lands on.
  function checkRadio(pick, on) {
    pick.setAttribute("aria-checked", String(on));
    pick.tabIndex = on ? 0 : -1;
  }

  /** What the empty conversation says, in the character's words; null without one. */
  function intro() {
    if (!(face.available && state.current && viewer())) return null;
    return (host.demo() ? WORDS.introDemo : WORDS.intro)(state.current.name.en);
  }

  async function loadCharacter(id, preview = false) {
    const characters = state.config?.characters || [];
    const character = characters.find((one) => one.id === id) || characters[0];
    if (!character || !face.available) return;
    if (state.current && character !== state.current) stopTour();
    highFive.sync(false, false, state.lang);
    companion.sync(null, false, state.lang);
    state.avatar?.stop?.();
    state.avatar?.dispose?.(); // a Live2D face holds a WebGL context and listeners
    state.current = character;
    if (preview) store(CHARACTER_KEY, character.id);
    // Its picture beside its messages and its colour on the header and the chat button, through the
    // stylesheet (set with CSSOM, which the page's style policy allows; both were checked by the server).
    const root = document.body.style;
    if (character.icon) root.setProperty("--agent-icon", `url("${character.icon}")`);
    else root.removeProperty("--agent-icon");
    if (character.theme?.accent) root.setProperty("--agent-accent", character.theme.accent);
    else root.removeProperty("--agent-accent");
    host.changed?.();
    const live2d = Boolean(face.Live2DAvatar && character.live2d && wantsLive2d());
    let avatar = makeAvatar(character, live2d);
    paint();
    if (preview) previewVoice();
    else if (state.pendingGreeting) greetOnOpen();
    try {
      await avatar.load();
    } catch {
      if (!live2d || state.avatar !== avatar) return; // the art could not be read: the panel keeps its place, the chat still works
      avatar.dispose(); // no Live2D here (no WebGL2, the player is not offered): the drawn face instead
      avatar = makeAvatar(character, false);
      try {
        await avatar.load();
      } catch {
        return;
      }
    }
    if (state.avatar === avatar) {
      avatar.start();
      playLinePose();
      paint();
      if (avatar.posesReady) {
        avatar.posesReady.then(() => { if (state.avatar === avatar) paint(); });
      }
    }
  }

  function playLinePose() {
    const avatar = state.avatar;
    if (highFive.active || companion.active || !state.linePose || !avatar || (avatar.groups && !avatar.running)) return;
    let pose = state.linePose.greeting && avatar.groups?.hello ? "hello" : state.linePose.emotion;
    if (avatar.groups?.explaining && !avatar.groups[pose]) pose = "explaining";
    if (avatar.poses?.includes(pose)) {
      const authoredHold = avatar.groups?.[pose] && { hello: 1900, explaining: 3500 }[pose];
      avatar.setPose(pose, { hold: authoredHold || 1800 });
    }
  }

  // A fresh canvas each time (a WebGL context stays with its canvas) and the face that draws on it.
  function makeAvatar(character, live2d) {
    const fresh = els.canvas.cloneNode(false);
    els.canvas.replaceWith(fresh);
    els.canvas = fresh;
    let avatar;
    if (live2d) {
      // the model's background (background.webp beside it) behind the clear canvas, through CSSOM
      fresh.classList.add("live2d");
      fresh.style.setProperty("--live2d-backdrop", `url("${new URL("background.webp", new URL(character.live2d, location.href)).pathname}")`);
      // a character whose hood or hair reaches higher gives its own framing (character.json live2d_frame)
      avatar = new face.Live2DAvatar(fresh, character.live2d, {
        label: character.id,
        gestures: character.id === "claw" ? highFiveGroups : companionGroups(character.id),
        frame: { ...LIVE2D_FRAME, ...(character.live2d_frame || {}) },
        // In these portrait rigs vowels shape an already open mouth. Leave room for
        // stressed syllables to open farther than ordinary speech.
        vowelOnOpen: true,
        mouthGain: 1.25,
      });
      avatar.isPlaying = () => Boolean(player?.playing);
      avatar.onRestore = () => {
        if (state.avatar === avatar) loadCharacter(character.id); // the WebGL context was lost: load it again
      };
    } else {
      fresh.classList.remove("live2d");
      fresh.style.removeProperty("--live2d-backdrop");
      avatar = character.renderer === "parts" ? new face.FullBodyAvatar(fresh, character.art) : new face.Avatar(fresh, character.art);
    }
    avatar.mouth = () => player.mouthNow();
    avatar.voice = (lead) => player.voiceNow(lead);
    state.avatar = avatar;
    return avatar;
  }

  function wantsLive2d() {
    try {
      const asked = new URLSearchParams(location.search).get("face");
      if (asked === "live2d") store(FACE_KEY, "live2d");
      if (asked === "art") store(FACE_KEY, "art");
    } catch {}
    return stored(FACE_KEY) === "live2d";
  }

  /** Whether this server lets the example hear and speak. Anything but a clear yes is a no. */
  async function demoVoice() {
    try {
      return (await host.request("/demo/voice/config", who())).voice === true;
    } catch {
      return false;
    }
  }

  async function init() {
    try {
      state.config = host.demo() ? { ...(await host.request("/img/characters.json")), voice: await demoVoice() } : await host.request("/onboard/voice/config", who());
    } catch {
      state.config = { voice: false, characters: [] };
    }
    const characters = state.config.characters || [];
    els.character.replaceChildren(
      ...characters.map((character) => {
        const pick = document.createElement("button");
        pick.type = "button";
        pick.className = "agent-pick";
        pick.setAttribute("role", "radio");
        pick.dataset.id = character.id;
        if (character.icon) {
          const picture = document.createElement("img");
          picture.src = character.icon;
          picture.alt = "";
          pick.append(picture);
        }
        const label = document.createElement("span");
        label.textContent = character.name.en;
        pick.append(label);
        return pick;
      }),
    );
    if (characters.length) {
      const invited = host.demo() && new URLSearchParams(location.search).get("chat") === "claw";
      await loadCharacter(invited ? "claw" : stored(CHARACTER_KEY));
    }
    paint();
  }

  // The words of the line light up in its message as they are said: what is still to come is dimmed
  // with a CSS highlight, so the text itself, and what a screen reader reads, never changes. A browser
  // without highlights, or a message that is not this line, shows the text as it is.
  let following = null;
  function follow(el, text, alignment) {
    const registry = globalThis.CSS?.highlights;
    const words = el?.firstChild;
    if (!registry || typeof Highlight !== "function" || typeof StaticRange !== "function" || !words || words.nodeType !== 3 || words.data !== text) return () => {};
    const mine = {};
    following = mine;
    let frame = 0;
    let lit = -1;
    const tick = () => {
      if (following !== mine) return;
      const at = player.progress();
      const said = at ? face.saidLength(text, alignment, at.ms, at.total) : 0;
      if (said !== lit) {
        lit = said;
        if (said >= text.length) registry.delete(UNSAID);
        else registry.set(UNSAID, new Highlight(new StaticRange({ startContainer: words, startOffset: said, endContainer: words, endOffset: text.length })));
      }
      frame = requestAnimationFrame(tick);
    };
    tick();
    return () => {
      cancelAnimationFrame(frame);
      if (following !== mine) return;
      following = null;
      registry.delete(UNSAID);
    };
  }

  // Says one line: the face takes the line's expression, the mouth follows the audio, or the words when
  // silent. `paced` takes the line's time even without sound, so a tour's lines come one after another.
  // `el` is the line's text in the chat, where its words light up as they are said.
  async function play(line, { paced = false, el = null } = {}) {
    if (!state.avatar || !player) return;
    const run = ++state.lineRun;
    state.speaking = true;
    state.linePose = { greeting: line.greeting, emotion: line.emotion || "neutral" };
    paint();
    const text = String(line.text || "");
    const shape = face.sentenceFace(state.current.id, { emotion: line.emotion || "neutral", text });
    playLinePose();
    state.avatar.setExpression(shape.expression, { question: shape.question });
    const voiced = Boolean(line.audio) && voiceOn();
    if (voiced || voiceOn() || paced) {
      const stop = follow(el, text, line.alignment);
      await player.play({ text, audio: voiced ? line.audio : null, alignment: line.alignment, character: state.current.id });
      stop();
    }
    if (run !== state.lineRun) return;
    state.avatar?.setExpression("idle");
    state.speaking = false;
    state.linePose = null;
    paint();
    const next = state.queue.shift();
    if (next) next();
  }

  function reasonNote(reason) {
    if (reason === "NO_VOICE") flash(WORDS.noVoice);
    else if (reason === "VOICE_BUDGET") flash(WORDS.budget);
    else if (reason === "VOICE_USER_BUDGET") flash(WORDS.userBudget);
  }

  /** A chat reply arrived: from `/onboard/voice/chat`, or the example's scripted answer, said through
   *  `/demo/voice/speak` when the server offers the example a voice. `el` is its text in the chat. */
  async function spoke(body, el = null) {
    if (!state.current || !viewer() || !body || body.notice) return;
    if (!host.demo()) reasonNote(body.voice_reason);
    let said = body;
    if (host.demo() && voiceOn() && serverVoice() && body.reply) {
      const character = state.current;
      try {
        said = { ...body, ...(await host.request("/demo/voice/speak", { character: character.id, lang: HANGUL.test(body.reply) ? "ko" : "en", text: String(body.reply), ...who() })) };
      } catch {
        said = body; // said without sound
      }
      if (character !== state.current) return;
      reasonNote(said.voice_reason);
    }
    play({ text: body.reply, emotion: body.emotion, audio: said.audio, alignment: said.alignment }, { el });
  }

  // The example's tour: hello, the position it holds, how its last trade ended, where to ask. Each line
  // shows in the chat as it is said. Recorded once per character, so the server never speaks for it.
  async function tour(greetingOnly = false) {
    const character = state.current;
    if (!character || !host.demo()) return;
    const run = ++state.tourRun;
    player?.stop();
    state.queue.length = 0;
    const lang = character.tour.includes(state.lang) ? state.lang : null;
    let lines = null;
    try {
      lines = lang ? (await host.request(`${character.art}tour/${lang}.json`)).lines : null;
    } catch {
      lines = null; // no tour to read: the chat is still there
    }
    if (!lines || run !== state.tourRun) return;
    const { side, last } = host.tourState();
    const keys = greetingOnly ? ["greet"] : ["greet", side === "long" || side === "short" ? side : null, TOUR_ENDS.includes(last) ? last : null, "invite"];
    for (const key of keys.filter(Boolean)) {
      let line = lines[key];
      // With the server's voice for the example, its answers are spoken: the last line says so instead.
      const live = key === "invite" && serverVoice() && Boolean(WORDS.talkInvite[lang]);
      if (live) line = { ...line, text: WORDS.talkInvite[lang], audio: null, alignment: null };
      if (!line || typeof line.text !== "string") continue;
      let audio = null;
      let alignment = line.alignment;
      if (voiceOn() && live) {
        try {
          const said = await host.request("/demo/voice/speak", { character: character.id, lang, text: line.text, ...who() });
          audio = said.audio || null;
          alignment = said.alignment || null;
        } catch {
          audio = null; // said without sound
        }
      } else if (voiceOn() && typeof line.audio === "string") {
        try {
          const response = await fetch(`${character.art}tour/${encodeURIComponent(line.audio)}`);
          audio = response.ok ? { bytes: await response.arrayBuffer() } : null;
        } catch {
          audio = null; // said without sound
        }
      }
      if (run !== state.tourRun) return;
      const el = await host.say(line.text);
      if (run !== state.tourRun) return;
      await play({ text: line.text, emotion: line.emotion, audio, alignment, greeting: key === "greet" }, { paced: true, el });
      if (run !== state.tourRun) return;
    }
  }

  function stopTour() {
    state.tourRun += 1;
    state.lineRun += 1;
    state.linePose = null;
    state.queue.length = 0;
    state.speaking = false;
    state.avatar?.setExpression("idle");
    player?.stop();
    paint();
  }

  // Picking a voice in the demo plays a single recorded greeting in that voice.
  function previewVoice() {
    if (!host.demo() || !voiceOn() || !canSpeak()) return;
    player?.unlock().catch(() => {});
    tour(true);
  }

  // The owner's greeting, the first time the panel opens on this page: one of the character's own lines.
  async function greet() {
    try {
      const line = await host.request("/onboard/voice/line", { character: state.current.id, kind: "greet", lang: state.lang, pick: Math.floor(Math.random() * 1000) });
      if (!line.text) return;
      const el = await host.say(line.text);
      const say = () => play({ ...line, greeting: true }, { el });
      if (state.speaking) state.queue.push(say);
      else say();
    } catch {
      // A greeting is a nicety: without it the chat is the same.
    }
  }

  /** The chat panel opened: the tap lets the page play sound, and the first plain opening says hello:
   *  the example's tour, or the owner's agent greeting them aloud. Opened with a question, it answers. */
  function opened(asked = false) {
    player?.unlock().catch(() => {});
    state.bubble = "";
    if (!state.met) {
      state.met = true;
      store(MET_KEY, "yes");
    }
    paint();
    if (asked) state.greeted = true;
    state.pendingGreeting = !state.greeted && viewer();
    if (state.pendingGreeting && state.current) greetOnOpen();
  }

  function greetOnOpen() {
    state.pendingGreeting = false;
    if (host.demo()) {
      state.greeted = true;
      tour();
    } else if (voiceOn() && serverVoice()) {
      state.greeted = true; // a greeting is the voice's: with the voice off the chat starts as it always has
      greet();
    }
  }

  /** The chat panel closed: a tour stops; an owner's announcements go on. */
  function closed() {
    highFive.sync(false, false, state.lang);
    companion.sync(null, false, state.lang);
    state.pendingGreeting = false;
    if (host.demo()) stopTour();
  }

  /** The visitor asked something: the tour gives way to the answer. */
  function asking() {
    state.pendingGreeting = false;
    if (host.demo()) stopTour();
  }

  /** Something new happened: "decision" or "flash". Said only with the voice and Announce on. */
  function announce(kind) {
    const session = host.session();
    if (!state.current || !voiceOn() || !state.announceOn || !serverVoice() || !owner()) return;
    const say = async () => {
      try {
        const line = await host.request("/onboard/voice/line", { character: state.current.id, kind, lang: state.lang, eth_address: session.eth, session: session.session });
        if (!line.empty) await play({ ...line, audio: line.audio });
        else if (state.queue.length) state.queue.shift()();
      } catch {
        state.speaking = false; // a line that cannot be fetched is skipped
      }
    };
    if (state.speaking) {
      if (state.queue.length < 2) state.queue.push(say);
    } else say();
  }

  /** What the chat request carries so the reply comes back spoken, in this character's voice. */
  function request() {
    if (!state.current) return { lang: state.lang };
    return { character: state.current.id, lang: state.lang, speak: Boolean(voiceOn() && serverVoice()) };
  }

  async function listen() {
    if (state.listening) {
      state.recorder?.stop();
      return;
    }
    await player?.unlock().catch(() => {});
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch {
      flash(WORDS.micBlocked);
      return;
    }
    const [type, mime] = RECORD_TYPES.find(([candidate]) => MediaRecorder.isTypeSupported?.(candidate)) || ["", "audio/webm"];
    const recorder = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
    const chunks = [];
    const context = new (globalThis.AudioContext || globalThis.webkitAudioContext)();
    const analyser = context.createAnalyser();
    context.createMediaStreamSource(stream).connect(analyser);
    const samples = new Float32Array(analyser.fftSize);
    let spokeAt = 0;
    const started = performance.now();
    const watch = setInterval(() => {
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const sample of samples) sum += sample * sample;
      const now = performance.now();
      if (Math.sqrt(sum / samples.length) > SPEECH_RMS) spokeAt = now;
      if ((spokeAt && now - spokeAt > SILENCE_STOP_MS) || now - started > MAX_LISTEN_MS) recorder.stop();
    }, 100);
    recorder.ondataavailable = (event) => event.data.size && chunks.push(event.data);
    recorder.onstop = async () => {
      clearInterval(watch);
      stream.getTracks().forEach((track) => track.stop());
      context.close().catch(() => {});
      state.listening = false;
      state.recorder = null;
      paint();
      if (!spokeAt || !chunks.length) return flash(WORDS.notHeard);
      const demo = host.demo();
      const session = host.session();
      if (!demo && !session) return;
      els.micText.textContent = WORDS.hearing;
      els.statusText.textContent = WORDS.hearing;
      try {
        const blob = new Blob(chunks, { type: mime });
        const audio = { mime, lang: state.lang, audio_base64: base64Of(await blob.arrayBuffer()) };
        const heard = demo
          ? await host.request("/demo/voice/hear", { ...audio, ...who() })
          : await host.request("/onboard/voice/hear", { eth_address: session.eth, session: session.session, ...audio });
        const text = String(heard.text || "").trim();
        if (text) host.heard(text);
        else flash(WORDS.notHeard);
      } catch (error) {
        flash(error && error.code === "VOICE_USER_BUDGET" ? WORDS.userBudget : WORDS.notHeard);
      } finally {
        paint();
      }
    };
    state.recorder = recorder;
    state.listening = true;
    flash("");
    recorder.start();
  }

  // A radio group by keyboard: the arrows move the choice and the focus, as a native one does.
  function arrows(group, choose) {
    group.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      const picks = [...group.children];
      const at = picks.indexOf(document.activeElement);
      if (!step || at < 0) return;
      event.preventDefault();
      const next = picks[(at + step + picks.length) % picks.length];
      choose(next);
      next.focus();
    });
  }
  const chooseCharacter = (pick) => {
    if (pick.dataset.id !== state.current?.id) loadCharacter(pick.dataset.id, true);
  };
  const chooseLang = (pick) => {
    if (state.lang === pick.dataset.lang) return;
    state.lang = pick.dataset.lang === "ko" ? "ko" : "en";
    store(LANG_KEY, state.lang);
    window.dispatchEvent(new CustomEvent("halo-lang", { detail: state.lang })); // the round card follows
    if (host.demo()) {
      stopTour();
      previewVoice();
    }
    paint(); // the example's voice is its recordings, which are per language
  };
  // One language for the page: the round card's switch sets the agent's too.
  window.addEventListener("halo-lang", (event) => {
    const lang = event.detail === "ko" ? "ko" : "en";
    if (lang === state.lang) return;
    state.lang = lang;
    store(LANG_KEY, lang);
    paint();
  });
  els.character.addEventListener("click", (event) => {
    const pick = event.target.closest("[data-id]");
    if (pick) chooseCharacter(pick);
  });
  els.lang.addEventListener("click", (event) => {
    const pick = event.target.closest("[data-lang]");
    if (pick) chooseLang(pick);
  });
  arrows(els.character, chooseCharacter);
  arrows(els.lang, chooseLang);
  els.voice.addEventListener("click", () => {
    state.voice = !voiceOn();
    store(VOICE_KEY, state.voice ? "on" : "off");
    if (state.voice && host.demo()) previewVoice();
    else if (state.voice) player?.unlock().catch(() => {});
    else player?.stop();
    paint();
  });
  els.announce.addEventListener("click", () => {
    state.announceOn = !state.announceOn;
    store(ANNOUNCE_KEY, state.announceOn ? "on" : "off");
    paint();
  });
  els.mic.addEventListener("click", listen);
  els.big.addEventListener("click", () => {
    // From the face as it shows: a face kept small by open settings grows, and the settings close.
    state.big = !faceBig();
    if (state.big) state.settingsOpen = false;
    store(BIG_KEY, state.big ? "on" : "off");
    paint();
  });
  els.more.addEventListener("click", () => {
    state.settingsOpen = !state.settingsOpen;
    paint();
  });
  els.tour.addEventListener("click", () => {
    player?.unlock().catch(() => {});
    tour();
  });

  paint();
  function compact() {
    state.big = false;
    state.settingsOpen = false;
    paint();
  }

  return { spoke, announce, request, opened, closed, asking, intro, compact, hello, conversation, sync: paint };
}
