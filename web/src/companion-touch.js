// Hotspots follow the named drawable on the model. x/y locate the same part on the flat portrait.
const touches = {
  mio: [
    { motion: "headphonebeat", vertical: .68, horizontal: .43, x: .52, y: .59,
      en: ["Tap headphones", "Listening ♪"], ko: ["헤드폰 톡", "같이 들어봐 ♪"] },
    { motion: "ribbonswish", mesh: "ArtMeshBackHair", vertical: .63, horizontal: .26, x: .22, y: .31,
      pose: "ribbonswish", en: ["Tap ribbon", "Swish!"], ko: ["리본 톡", "찰랑!"] },
  ],
  lobi: [
    { motion: "hoodboop", vertical: .967, horizontal: .22, x: .23, y: .05, pose: "hoodboop",
      en: ["Tap antenna", "Boing!"], ko: ["더듬이 톡", "뿅!"] },
    { motion: "sleevewave", vertical: .19, horizontal: .19, x: .21, y: .82, pose: "sleevewave",
      en: ["Wave hello", "Hi there!"], ko: ["손 흔들기", "반가워!"] },
  ],
};

export function companionGroups(id) { return (touches[id] || []).map(item => item.motion); }

export function createCompanionTouch({ stage, controls, targets, avatar, expand, audio, audible }) {
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let available = [], big = false, language = "en", playing = null, owner = null;
  let timer, frame, animation, generation = 0;
  const tones = new Set();

  function stopTones() {
    for (const tone of tones) { try { tone.stop(); } catch {} }
    tones.clear();
  }
  function reset() {
    generation++;
    clearTimeout(timer);
    animation?.cancel();
    animation = null;
    stopTones();
    if (playing?.pose && owner === avatar() && owner?.pose === playing.pose) owner.setPose(null);
    playing = owner = null;
  }
  function locate() {
    available.forEach((item, i) => {
      if (!item) return;
      const point = avatar()?.drawablePoint?.(item.mesh || "ArtMeshTopwear", item.vertical, item.horizontal, true) || item;
      const edge = Math.min(.5, 22 / (stage.clientWidth || 44));
      const { target } = controls[i];
      target.style.left = 100 * Math.max(edge, Math.min(1 - edge, point.x)) + "%";
      target.style.top = 100 * Math.max(edge, Math.min(1 - edge, point.y)) + "%";
    });
  }
  function paint() {
    targets.hidden = !big || !available.some(Boolean);
    stage.dataset.accessory = playing && !targets.hidden ? playing.motion : "idle";
    controls.forEach(({ action, target }, i) => {
      const item = available[i];
      action.hidden = target.hidden = !item;
      if (!item) return;
      const labels = item[language] || item.en;
      action.textContent = labels[Number(item === playing)];
      target.setAttribute("aria-label", labels[0]);
      for (const button of [action, target]) button.setAttribute("aria-disabled", String(Boolean(playing)));
    });
    if (!targets.hidden) locate();
  }
  function track() {
    cancelAnimationFrame(frame);
    if (targets.hidden || !avatar()?.drawablePoint) return;
    let last = -Infinity;
    function tick(now) {
      if (now - last >= 80) { locate(); last = now; }
      frame = requestAnimationFrame(tick);
    }
    frame = requestAnimationFrame(tick);
  }
  async function beat(soundRun) {
    if (!audible()) return;
    const ctx = await audio();
    if (!ctx || ctx.state !== "running" || soundRun !== generation || !available.length || !audible()) return;
    const t = ctx.currentTime;
    for (const [delay, hz] of [[.23, 392], [.62, 494], [1.03, 587]]) {
      const osc = ctx.createOscillator(), gain = ctx.createGain(), start = t + delay;
      tones.add(osc);
      osc.type = "sine";
      osc.frequency.value = hz;
      gain.gain.setValueAtTime(.0001, start);
      gain.gain.exponentialRampToValueAtTime(.065, start + .015);
      gain.gain.exponentialRampToValueAtTime(.0001, start + .16);
      osc.connect(gain).connect(ctx.destination);
      osc.onended = () => { tones.delete(osc); osc.disconnect(); gain.disconnect(); };
      osc.start(start);
      osc.stop(start + .17);
    }
  }
  function play(i) {
    const item = available[i];
    if (!item || playing) return;
    const model = avatar();
    const run = ++generation;
    owner = model;
    playing = item;
    const finish = () => {
      if (run !== generation) return;
      reset();
      paint();
    };
    if (item.motion === "headphonebeat") beat(run).catch(() => {});
    if (model.playGesture) {
      if (!model.playGesture(item.motion, { onFinish: finish })) finish();
    } else if (item.pose) {
      const sheet = model.m.frames[item.pose].sheet;
      model.setPose(item.pose, sheet ? {} : { hold: 480 });
      timer = setTimeout(finish, sheet ? 1000 * sheet.frames / sheet.fps : 1440);
    } else {
      if (!reduced.matches) {
        const beats = [[0, 0, 1], [.17, -3, 1.06], [.29, 0, 1.03], [.40, 3, 1.06],
          [.52, 0, 1.03], [.64, -3, 1.06], [1, 0, 1]];
        animation = stage.querySelector("canvas").animate(beats.map(([offset, angle, scale]) => ({
          offset, transform: "scale(" + scale + ") rotate(" + angle + "deg)", transformOrigin: "50% 70%",
        })), { duration: 1700, easing: "linear" });
      }
      timer = setTimeout(finish, 1700);
    }
    paint();
  }
  controls.forEach(({ action, target }, i) => {
    action.addEventListener("click", e => {
      if (!available[i] || playing) return;
      if (!big) expand();
      play(i);
      if (e.detail === 0) target.focus({ preventScroll: true });
    });
    target.addEventListener("click", () => play(i));
  });
  return {
    sync(id, expanded, lang) {
      const model = avatar();
      const items = !document.hidden && model?.running ? (touches[id] || []) : [];
      const next = items.map(item => (model.motions ? model.motions.has(item.motion + ":0")
        : !item.pose || model.imgs?.[item.pose]) ? item : null);
      if (!audible() || !next.length) stopTones();
      if (playing && (owner !== model || (!next.length && !owner.playGesture))) reset();
      if (next.length === available.length && next.every((v, i) => v === available[i])
        && expanded === big && lang === language) return;
      available = next;
      big = expanded;
      language = lang;
      paint();
      track();
    },
    get active() { return Boolean(playing && available.includes(playing)); },
  };
}
