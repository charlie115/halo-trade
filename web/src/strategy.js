// The strategy pages: /strategies lists them, /strategies/<id> shows one. Everything comes from the
// server's own JSON; the author's words are set as text, never as markup.

import { getConfig, postBacktest } from "./api.js";
import { createBacktest } from "./backtest.js";
import { anchorDefinitions } from "./popover.js";
import { forgetSession, signInHere, savedSession } from "./signin.js";
import { authorFromQuery, chipOf, idFromPath, resultLines, resultView, resultWhen, shortAddress, signedPercent, tone, treeOf } from "./strategy-model.js";
import { bindThemeToggle } from "./theme-toggle.js";

const $ = (id) => document.getElementById(id);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function link(href, text, className) {
  const a = el("a", className || "", text);
  a.href = href;
  return a;
}

const day = (ms) => new Date(ms).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const moment = (ms) => {
  const at = new Date(ms);
  return `${at.toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" })}, ${at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" })} UTC`;
};

async function getJson(url, options) {
  let response;
  try {
    // Asked again every time: a page that just took a strategy down must not read its own old copy.
    response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-cache", ...options });
  } catch {
    return { status: 0, body: { code: "NETWORK" } };
  }
  let body = {};
  try {
    body = await response.json();
  } catch {
    // Not JSON: the status says the rest.
  }
  return { status: response.status, body };
}

function showError(text) {
  $("strategy-error").textContent = text;
  $("strategy-error").hidden = !text;
}

// The header always says which network. The longer note is for the lists; a strategy's page keeps it
// under "How this is measured".
function showNetwork(network, { note = true } = {}) {
  const testnet = network !== "mainnet";
  $("network-note").textContent = testnet ? "Test network" : "Injective mainnet";
  $("network-note").dataset.net = testnet ? "testnet" : "mainnet";
  $("network-note").hidden = false;
  $("strategy-testnet").hidden = !testnet || !note;
}

/** What a strategy changed, as a row of short chips; at most `max`, then "+N". */
function chips(changes, max = 4, className = "chips") {
  const list = el("ul", className);
  const all = (changes || []).map(chipOf);
  list.append(...all.slice(0, max).map((text) => el("li", "chip", text)));
  if (all.length > max) list.append(el("li", "chip chip-more", `+${all.length - max}`));
  return list;
}

/** "3 running now, 2 made from it", or nothing at all when both are zero. */
function usage(strategy) {
  const parts = [];
  if (strategy.running) parts.push(`${strategy.running} running now`);
  if (strategy.children) parts.push(`${strategy.children} made from it`);
  return parts.join(", ");
}

// ------------------------------------------------------------------------------- one card
function card(strategy) {
  const item = el("li", "strategy-card");
  const head = el("p");
  head.append(link(strategy.path, strategy.name, "strategy-card-name"));
  if (strategy.retired_ms) head.append(el("span", "strategy-tag", "Taken down"));
  const used = usage(strategy);
  item.append(head, el("p", "strategy-card-meta", `From ${strategy.preset_name}, by ${shortAddress(strategy.author)}${used ? `. ${used}` : ""}`));
  if (strategy.changes && strategy.changes.length) item.append(chips(strategy.changes, 3));
  return item;
}

// ------------------------------------------------------------------------------- the list
// Before anyone has put a strategy up: HaloTrade's own three, each a way into the maker. Never an
// empty page behind the landing's links.
async function presetCards(open) {
  let config;
  try {
    config = await readConfig();
  } catch {
    return [];
  }
  return (config.presets || []).filter((preset) => preset.tuning && preset.tuning.options).map((preset) => {
    const item = el("li", "strategy-card is-preset");
    const head = el("p");
    head.append(el("span", "strategy-card-name", preset.name), el("span", "strategy-tag", "by HaloTrade"));
    item.append(head);
    if (preset.summary) item.append(el("p", "strategy-card-meta", preset.summary));
    const make = el("button", "inline", `Change ${preset.name} by talking`);
    make.type = "button";
    make.addEventListener("click", () => open(preset.id));
    item.append(make);
    return item;
  });
}

async function showList() {
  const author = authorFromQuery(window.location.search);
  let sort = "new";
  let start = "trend"; // the preset the maker opens on
  $("list-view").hidden = false;
  if (author) {
    $("list-title").textContent = `Strategies by ${shortAddress(author)}`;
    $("list-lede").textContent = "Every strategy this wallet put up, including any it took down.";
    $("list-all").hidden = false;
    document.title = `Strategies by ${shortAddress(author)}, HaloTrade`;
  }

  async function load() {
    const query = new URLSearchParams({ sort });
    if (author) query.set("author", author);
    const { status, body } = await getJson(`/strategies/list.json?${query}`);
    if (status !== 200 || !body.ok) {
      showError(body.code === "RATE_LIMITED" ? "Too many reads in a minute. Try again shortly." : "The strategies cannot be read right now. Reload in a minute.");
      return;
    }
    showError("");
    showNetwork(body.network);
    const none = body.strategies.length === 0;
    const seeded = none && !author ? await presetCards(openOn) : [];
    $("list-cards").replaceChildren(...(seeded.length ? seeded : body.strategies.map(card)));
    $("list-empty").hidden = !none || seeded.length > 0;
  }

  // A preset's card opens the maker on that preset; once it is open, its own picker switches.
  function openOn(preset) {
    if (!$("make").hidden) {
      $("make").scrollIntoView({ block: "start" });
      return;
    }
    start = preset;
    $("list-make").click();
  }

  bindMaker($("list-make"), $("make"), $("make-body"), $("make-error"), () => ({ kind: "preset", preset: start }));
  document.querySelectorAll("[data-sort]").forEach((button) => {
    button.addEventListener("click", () => {
      sort = button.dataset.sort;
      document.querySelectorAll("[data-sort]").forEach((other) => other.setAttribute("aria-pressed", String(other === button)));
      load();
    });
  });
  await load();
}

// ------------------------------------------------------------------------------- the tree
function treeNode(item) {
  const li = el("li", "tree-node");
  li.id = `node-${item.id}`;
  const box = el("div", "tree-card");
  const head = el("p", "tree-name-line");
  head.append(link(item.path, item.name, "tree-name"));
  if (item.since) {
    const traded = Number(item.since.trades) > 0;
    head.append(el("span", `tree-result ${traded ? tone(item.since.net_pct) : "is-quiet"}`, traded ? signedPercent(item.since.net_pct) : "No trades yet"));
  }
  if (item.retired_ms) head.append(el("span", "strategy-tag", "Taken down"));
  box.append(head);
  if (item.changes && item.changes.length) box.append(chips(item.changes, 3, "chips tree-changes"));
  li.append(box);
  if (item.kids.length) {
    const branch = el("ol", "tree-branch");
    branch.append(...item.kids.map(treeNode));
    li.append(branch);
  }
  return li;
}

async function showTree() {
  $("tree-view").hidden = false;
  document.title = "Strategy family tree, HaloTrade";
  const { status, body } = await getJson("/strategies/tree.json");
  if (status !== 200 || !body.ok) {
    showError(body.code === "RATE_LIMITED" ? "Too many reads in a minute. Try again shortly." : "The tree cannot be read right now. Reload in a minute.");
    return;
  }
  showNetwork(body.network);
  const roots = treeOf(body.nodes, body.presets).map((root) => {
    const section = el("section", "tree-root");
    const title = el("h2", "", root.name);
    title.append(el("span", "tree-root-note", " preset"));
    section.append(title);
    if (root.kids.length) {
      const branch = el("ol", "tree-branch");
      branch.append(...root.kids.map(treeNode));
      section.append(branch);
    } else {
      section.append(el("p", "step-note small", `Nothing made from ${root.name} yet.`));
    }
    return section;
  });
  $("tree-roots").replaceChildren(...roots);
  const target = window.location.hash ? document.getElementById(window.location.hash.slice(1)) : null;
  if (target) {
    target.classList.add("is-target");
    target.scrollIntoView({ block: "center" });
  }
}

// ------------------------------------------------------------------------------- one strategy
function showResult(result) {
  const view = resultView(result);
  const lines = $("result-lines");
  lines.toggleAttribute("hidden", view.kind !== "ready"); // an SVG element has no .hidden property
  if (view.kind !== "ready") {
    $("result-say").textContent = view.kind === "error" ? "Past prices cannot be read right now. Reload in a few minutes." : "";
    $("result-vs").replaceChildren();
    $("result-when").textContent = "";
    return;
  }
  $("result-say").textContent = view.say;
  $("result-vs").replaceChildren(...view.rows.map((row) => {
    const box = el("div", `result-row is-${row.key}`);
    const name = el("dt");
    name.append(el("span", "result-key"), row.path ? link(row.path, row.name) : row.name);
    const figure = el("dd", row.pct === null ? "" : tone(row.pct), row.pct === null ? "Unavailable" : signedPercent(row.pct));
    box.append(name, figure);
    if (row.detail) box.append(el("dd", "result-detail", row.detail));
    return box;
  }));
  const points = resultLines(result.lines);
  lines.querySelector(".line-this").setAttribute("points", points.this);
  lines.querySelector(".line-base").setAttribute("points", points.base);
  lines.querySelector(".line-hold").setAttribute("points", points.hold);
  $("result-when").textContent = resultWhen(result, day);
}

function showFamily(strategy) {
  const parent = strategy.parent_card;
  const children = strategy.children_cards || [];
  $("family-fold").hidden = !parent && !children.length;
  $("family-title").textContent = parent ? "Where it came from" : "Made from it";
  $("one-tree-link").href = `/strategies/tree#node-${strategy.id}`;
  $("one-parent").replaceChildren(...(parent ? [card(parent)] : []));
  $("one-children-title").hidden = !parent || !children.length;
  $("one-children-list").replaceChildren(...children.map(card));
}

// The menus every preset offers, read once from the server for whichever editor opens first.
let configRead = null;
async function readConfig() {
  if (!configRead) configRead = getConfig().catch((error) => {
    configRead = null;
    throw error;
  });
  return configRead;
}

/** Opens a maker in `section` (built once, on first open) from what `source()` gives. */
function bindMaker(button, section, body, error, source) {
  let made = null;
  button.onclick = async () => {
    const opening = section.hidden;
    section.hidden = !opening;
    button.setAttribute("aria-expanded", String(opening));
    button.hidden = opening; // the open panel is its own heading: the button above it would only repeat it
    if (!opening) return;
    if (made) {
      section.scrollIntoView({ block: "start" });
      if (!window.matchMedia("(pointer: coarse)").matches) made.focus();
      return;
    }
    error.hidden = true;
    let config;
    try {
      config = await readConfig();
    } catch {
      error.textContent = "The menus cannot be read right now. Try again in a minute.";
      error.hidden = false;
      return;
    }
    const from = source();
    const presets = config.presets || [];
    if (!presets.some((entry) => entry.id === from.preset && entry.tuning && entry.tuning.options)) {
      error.textContent = "This server does not offer that preset's menus any more.";
      error.hidden = false;
      return;
    }
    const { createFork } = await import("./fork.js");
    made = createFork(body, { source: from, presets, signedIn: savedSession, signIn: signInHere, signOut: forgetSession, title: section.querySelector("h2") });
    section.scrollIntoView({ block: "start" });
    if (!location.hash.startsWith("#draft=") && !window.matchMedia("(pointer: coarse)").matches) made.focus();
  };
  if (location.hash.startsWith("#draft=")) button.click();
}

function bindFork(strategy) {
  bindMaker($("one-fork"), $("fork"), $("fork-body"), $("fork-error"), () => ({ kind: "strategy", id: strategy.id, name: strategy.name, preset: strategy.preset, tuning: strategy.tuning }));
}

function showRetire(strategy, refresh) {
  const button = $("one-retire");
  const saved = savedSession();
  button.hidden = !saved || saved.eth.toLowerCase() !== strategy.author || Boolean(strategy.retired_ms);
  button.onclick = async () => {
    // eslint-disable-next-line no-alert
    if (!window.confirm("Take this strategy down? Its page and its record stay, but it is no longer offered to apply.")) return;
    button.disabled = true;
    const { status, body } = await getJson("/strategies/retire", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ eth_address: saved.eth, session: saved.session, id: strategy.id }),
    });
    button.disabled = false;
    if (status !== 200 || !body.ok) {
      showError(body.code === "SESSION_REQUIRED" ? "Your sign-in has ended. Sign in again on the main page, then come back." : "It could not be taken down. Try again.");
      return;
    }
    await refresh();
  };
}

function showOneStrategy(strategy, refresh) {
  showNetwork(strategy.network, { note: false });
  document.title = `${strategy.name}, a HaloTrade strategy`;
  const crumbs = $("one-crumbs");
  crumbs.replaceChildren(link("/strategies", "Strategies"), " › ", strategy.preset_name, " › ");
  if (strategy.parent_card) crumbs.append(link(strategy.parent_card.path, strategy.parent_card.name), " › ");
  $("one-title").textContent = strategy.name;
  const by = $("one-by");
  const author = link(`/strategies?author=${strategy.author}`, shortAddress(strategy.author), "strategy-author");
  author.title = `${strategy.author}: all their strategies`;
  by.replaceChildren("By ", author, `, ${day(strategy.published_ms)}.`);
  const used = usage(strategy);
  if (used) by.append(` ${used[0].toUpperCase()}${used.slice(1)}.`);
  if (strategy.author_record) by.append(" ", link(strategy.author_record, "Their trading record"));
  $("one-description").textContent = strategy.description || "";
  $("one-description").hidden = !strategy.description;
  // Its chips say what it changed from where it came from: its parent, or its preset as designed.
  const own = strategy.from_parent || strategy.changes || [];
  $("one-chips").replaceChildren(...chips(own, 6).children);
  const retired = $("one-retired");
  retired.hidden = !strategy.retired_ms;
  if (strategy.retired_ms) retired.textContent = `Its author took it down on ${day(strategy.retired_ms)}. Its page stays; it is no longer offered to apply.`;
  const apply = $("one-apply");
  if (strategy.retired_ms) apply.removeAttribute("href");
  else apply.href = `/?strategy=${strategy.id}`;
  apply.setAttribute("aria-disabled", String(Boolean(strategy.retired_ms)));
  $("one-rules").replaceChildren(...strategy.words.flatMap((row) => [el("dt", "", row.label), el("dd", "", row.value)]));
  showResult(strategy.result);
  showFamily(strategy);
  showRetire(strategy, refresh);
}

async function showOne(id) {
  let strategy = null;
  let panel = null;
  let bound = false;

  async function refresh() {
    const { status, body } = await getJson(`/strategies/${id}/about.json`);
    if (status === 404) {
      $("one-view").hidden = true;
      $("none-view").hidden = false;
      return;
    }
    if (status !== 200 || !body.ok) {
      showError(body.code === "RATE_LIMITED" ? "Too many reads in a minute. Try again shortly." : "This strategy cannot be read right now. Reload in a minute.");
      return;
    }
    showError("");
    strategy = body;
    $("one-view").hidden = false;
    showOneStrategy(strategy, refresh);
    if (!bound) {
      bound = true;
      bindFork(strategy); // once: the editor keeps what is being made across a reload of the figures
    }
    if (panel) panel.refresh();
  }

  // The older replays are built the first time their fold is opened, and run then.
  $("past-fold").addEventListener("toggle", () => {
    if (!$("past-fold").open || panel) return;
    panel = createBacktest($("one-backtest"), {
      request: () => (strategy ? { preset: strategy.preset, tuning: strategy.tuning, equity: "100.00" } : null),
      run: postBacktest,
      intro: "Its rules alone, from 100 USDC with this site's default limits.",
      replay: true,
    });
    panel.runOnce();
  });

  $("one-share").addEventListener("click", async () => {
    const url = `${window.location.origin}/strategies/${id}`;
    const note = $("one-share-note");
    try {
      await navigator.clipboard.writeText(url);
      note.textContent = "Link copied.";
    } catch {
      note.textContent = url;
    }
    note.hidden = false;
  });
  await refresh();
}

bindThemeToggle();
anchorDefinitions();
const id = idFromPath(window.location.pathname);
if (id) showOne(id);
else if (/^\/strategies\/tree\/?$/.test(window.location.pathname)) showTree();
else if (/^\/strategies\/?$/.test(window.location.pathname)) showList();
else $("none-view").hidden = false;
