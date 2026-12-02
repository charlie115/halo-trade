// High-five with Clawbie. The ordinary portrait uses the same poses as the Cubism model.
const CLIPS = ["offer", "tapfirst", "tapother", "tapboth", "miss", "fix"];
export const highFiveGroups = CLIPS.map(key => "highfive" + key);
const LABELS = {
  en: { fixing: "Let me fix it!", crown: "Straighten my crown", fixed: "Thank you!", start: "High five", first: "Tap my claw!", other: "Other claw!", both: "Both claws!", done: "High five!", miss: "Maybe next time", near: "High-five the raised claw", far: "High-five the other claw" },
  ko: { fixing: "내가 고칠게!", crown: "왕관 바로잡기", fixed: "딱 맞아, 고마워!", start: "하이파이브", first: "집게를 톡!", other: "반대쪽도!", both: "이번엔 양쪽!", done: "짝! 잘했어!", miss: "다음에 할까?", near: "들고 있는 집게와 하이파이브", far: "반대쪽 집게와 하이파이브" },
};

export function createHighFive({ stage, action, targets, avatar, expand, sound, speaking }) {
  let enabled = false, big = false, words = LABELS.en, phase = "idle";
  let timer = 0, raf = 0;
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const hands = Array.from(targets.querySelectorAll("button[data-hand]"));

  const crown = targets.querySelector("[data-crown]");
  const crownKey = "halo-clawbie-crooked-crown";
  let crooked = false;
  try { crooked = localStorage.getItem(crownKey) === "yes"; } catch {}

  function rememberTilt(value) {
    crooked = value;
    try { if (value) localStorage.setItem(crownKey, "yes"); else localStorage.removeItem(crownKey); } catch {}
  }

  function tip(value, duration) {
    rememberTilt(value);
    avatar()?.setPersistentParameter?.("ParamCrownTilt", Number(value), reduced.matches ? 0 : duration);
  }

  function ready(model) {
    if (!model?.running) return false;
    if (model.motions) return highFiveGroups.every(group => model.motions.has(group + ":0"));
    return [...highFiveGroups, "highfivewaitother", "highfivewaitboth", "highfivecrooked"].every(name => model.imgs?.[name]);
  }

  function pose(key) {
    const model = avatar();
    if (!model) return;
    const name = "highfive" + key;
    if (model.playGesture) {
      model.playGesture(name);
    } else {
      const after = { tapfirst: "highfivewaitother", tapother: "highfivewaitboth" }[key];
      model.setPose(name, { hold: after ? 480 : key === "tapboth" ? 1450 : key === "miss" ? 1250 : 5400, after });
    }
  }

  function locate() {
    const model = avatar();
    const raised = model?.drawablePoint?.("ArtMeshHandwearR", .7);
    const lower = model?.drawablePoint?.("ArtMeshHandwearL", .5);
    // The flat portrait has the same square registration as its authoring plates.
    const farRaised = phase === "other" || phase === "both" || phase === "done";
    const points = [raised || { x: .17, y: .4 }, lower || { x: farRaised ? .72 : .75, y: farRaised ? .65 : .76 }];
    const band = model?.drawablePoint?.("ArtMeshHeadwear", .56) || { x: .55, y: .15 };
    crown.style.left = (band.x * 100).toFixed(1) + "%";
    crown.style.top = (band.y * 100).toFixed(1) + "%";
    for (const [i, point] of points.entries()) {
      hands[i].style.left = (point.x * 100).toFixed(1) + "%";
      hands[i].style.top = (point.y * 100).toFixed(1) + "%";
    }
  }

  function track() {
    cancelAnimationFrame(raf);
    if (targets.hidden) return;
    let last = -Infinity;
    const tick = now => {
      if (now - last >= 70) { locate(); last = now; }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
  }

  function render() {
    action.hidden = !enabled;
    const waiting = ["first", "other", "both"].includes(phase);
    targets.hidden = !enabled || !big || (!waiting && !crooked);
    crown.hidden = !crooked;
    crown.setAttribute("aria-label", words.crown);
    hands.forEach(hand => { hand.hidden = !waiting; });
    hands[0].disabled = phase === "other";
    hands[1].disabled = phase === "first";
    hands[0].setAttribute("aria-label", words.near);
    hands[1].setAttribute("aria-label", words.far);
    action.setAttribute("aria-disabled", String(phase === "fixing"));
    action.textContent = words[phase] || words.start;
    stage.dataset.highFive = phase;
    if (!targets.hidden) locate();
    track();
  }

  function later(ms, next) {
    clearTimeout(timer);
    timer = setTimeout(next, ms);
  }

  function idle() {
    clearTimeout(timer);
    phase = crooked ? "crown" : "idle";
    if (crooked && !avatar()?.playGesture) avatar()?.setPose("highfivecrooked");
    render();
    if (enabled && !crooked && !reduced.matches) later(22000, inviteWhenQuiet);
  }

  function missed() {
    const focused = hands.includes(document.activeElement);
    if (crooked) {
      idle();
      if (focused) crown.focus({ preventScroll: true });
      return;
    }
    pose("miss");
    phase = "miss";
    render();
    if (focused) action.focus({ preventScroll: true });
    later(1250, idle);
  }

  function inviteWhenQuiet() {
    if (reduced.matches || !enabled) return;
    if (speaking()) later(3800, inviteWhenQuiet);
    else offer();
  }

  function offer() {
    if (!enabled) return;
    if (crooked) return;
    phase = "first";
    pose("offer");
    render();
    later(5000, missed);
  }

  function impact(hand) {
    if (reduced.matches) return;
    const ring = document.createElement("span");
    ring.className = "high-five-spark";
    ring.setAttribute("aria-hidden", "true");
    ring.style.left = hand.style.left;
    ring.style.top = hand.style.top;
    stage.append(ring);
    ring.animate([{ opacity: 1, transform: "translate(-50%, -50%) scale(.45)" },
      { opacity: 0, transform: "translate(-50%, -50%) scale(1.36)" }], { duration: 370, easing: "ease-out" }).finished.then(() => ring.remove(), () => ring.remove());
  }

  function hit(which, keyboard) {
    if (!enabled || !big) return;
    if (!["first", "other", "both"].includes(phase) || hands[which].disabled) return;
    locate();
    if (phase === "both") hands.forEach(impact);
    else impact(hands[which]);
    sound();
    if (!crooked) tip(true, .18);
    const reaction = { first: "tapfirst", other: "tapother", both: "tapboth" }[phase];
    pose(reaction);
    phase = { first: "other", other: "both", both: "done" }[phase];
    render();
    if (keyboard) (phase === "done" ? crown : hands[phase === "other" ? 1 : 0]).focus({ preventScroll: true });
    if (phase === "done") later(1450, idle);
    else later(5000, missed);
  }

  function straighten(keyboard) {
    if (!enabled || !crooked || phase === "fixing") return;
    clearTimeout(timer);
    const model = avatar();
    phase = "fixing";
    rememberTilt(false);
    render();
    if (keyboard) action.focus({ preventScroll: true });
    const finish = () => {
      if (phase !== "fixing" || avatar() !== model) return;
      model.setPersistentParameter?.("ParamCrownTilt", 0, 0);
      if (!model.playGesture) model.setPose(null);
      phase = "fixed";
      render();
      later(550, idle);
    };
    if (model.playGesture) {
      model.playGesture("highfivefix", { takeOver: "ParamCrownTilt", onFinish: finish });
    } else {
      const sheet = model.m.frames.highfivefix.sheet;
      model.setPose("highfivefix");
      later(1000 * sheet.frames / sheet.fps, finish);
    }
  }
  crown.addEventListener("click", e => straighten(e.detail === 0));

  for (const [i, hand] of hands.entries()) hand.addEventListener("click", e => hit(i, e.detail === 0));
  action.addEventListener("click", e => {
    if (!enabled || phase === "fixing") return;
    const wasBig = big;
    if (!big) expand();
    if (crooked && (!wasBig || ["crown", "done"].includes(phase))) {
      if (wasBig) straighten(e.detail === 0);
      else crown.focus({ preventScroll: true });
    } else if (!wasBig || ["idle", "fixed", "miss"].includes(phase)) {
      offer();
      if (e.detail === 0) hands[0].focus({ preventScroll: true });
    } else hit(phase === "other" ? 1 : 0, e.detail === 0);
  });

  function sync(visible, expanded, lang) {
    const show = Boolean(visible && !document.hidden && ready(avatar()));
    const labels = LABELS[lang] || LABELS.en;
    if (show === enabled && big === expanded && words === labels) return;
    const wasEnabled = enabled;
    enabled = show;
    big = expanded;
    words = labels;
    if (!enabled) {
      if (wasEnabled && phase !== "idle") {
        const model = avatar();
        if (phase === "fixing") model?.setPersistentParameter?.("ParamCrownTilt", 0, 0);
        if (model?.playGesture) model.playGesture("highfivemiss");
        else if (model?.pose?.startsWith("highfive")) model.setPose(null);
      }
      clearTimeout(timer);
      phase = "idle";
    } else if (!wasEnabled) {
      if (crooked) {
        avatar().setPersistentParameter?.("ParamCrownTilt", 1, 0);
        idle();
      } else if (!reduced.matches) later(3800, inviteWhenQuiet);
    }
    render();
  }
  return { sync, get active() { return enabled && !["idle", "crown"].includes(phase); } };
}

// A short shell click, mixed into the unlocked audio context alongside any speech.
export function shellClick(context) {
  if (!context || context.state !== "running") return;
  const tone = context.createOscillator(), gain = context.createGain(), t = context.currentTime;
  tone.type = "triangle";
  tone.frequency.setValueAtTime(1250, t);
  tone.frequency.exponentialRampToValueAtTime(460, t + .048);
  gain.gain.setValueAtTime(.0001, t);
  gain.gain.exponentialRampToValueAtTime(.13, t + .003);
  gain.gain.exponentialRampToValueAtTime(.0001, t + .06);
  tone.connect(gain).connect(context.destination);
  tone.onended = () => { tone.disconnect(); gain.disconnect(); };
  tone.start(t);
  tone.stop(t + .062);
}
