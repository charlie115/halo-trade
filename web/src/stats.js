import { bindThemeToggle } from "./theme-toggle.js";
import { anchorDefinitions } from "./popover.js";

// A sum in USDC as the dashboard sets it: the number, its unit small beside it, never split.
function figure(id, amount) {
  const unit = document.createElement("span");
  unit.className = "figure-unit";
  unit.textContent = " USDC";
  document.getElementById(id).replaceChildren(amount, unit);
}

function usd(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "0";
  return number.toLocaleString("en-US", { maximumFractionDigits: 0 });
}

// "19 Nov, 02:16" in UTC, the way the rest of the site writes a time.
function time(ms) {
  const at = new Date(ms);
  const day = at.toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
  return `${day}, ${at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" })}`;
}

// A fill's time in the reader's own clock: today's as a time, older ones with the day.
function when(ms) {
  const at = new Date(ms);
  const clock = at.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  return at.toDateString() === new Date().toDateString() ? clock : `${at.toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${clock}`;
}

const short = (hash) => (hash.length > 14 ? `${hash.slice(0, 6)}\u2026${hash.slice(-6)}` : hash);

function fillRow(fill) {
  const li = document.createElement("li");
  li.className = "fill";
  const at = document.createElement("time");
  at.textContent = Number.isFinite(fill.at_ms) ? when(fill.at_ms) : "";
  if (Number.isFinite(fill.at_ms)) at.dateTime = new Date(fill.at_ms).toISOString();
  const kind = document.createElement("span");
  kind.className = "fill-kind";
  kind.dataset.kind = fill.kind === "close" ? "close" : "open";
  kind.textContent = fill.kind === "close" ? "Closed a trade" : "Opened a trade";
  const a = document.createElement("a");
  a.href = fill.explorer_url;
  a.rel = "noopener noreferrer";
  a.target = "_blank";
  a.className = "fill-hash";
  a.textContent = `${short(fill.tx_hash)} \u2197`;
  a.title = fill.tx_hash;
  a.setAttribute("aria-label", `Transaction ${fill.tx_hash} on the explorer`);
  li.append(at, kind, a);
  return li;
}

// One arrival: when, how much from where, and its transaction on each chain.
function broughtRow(item) {
  const li = document.createElement("li");
  li.className = "fill";
  const at = document.createElement("time");
  at.textContent = Number.isFinite(item.at_ms) ? when(item.at_ms) : "";
  if (Number.isFinite(item.at_ms)) at.dateTime = new Date(item.at_ms).toISOString();
  const what = document.createElement("span");
  what.className = "fill-kind";
  what.dataset.kind = "open";
  what.textContent = `${Number(item.usd).toLocaleString("en-US", { maximumFractionDigits: 2 })} USDC from ${item.chain}`;
  const links = document.createElement("span");
  links.className = "fill-hash";
  for (const [url, text] of [[item.source_url, item.chain], [item.dest_url, "Injective"]]) {
    if (!url) continue;
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener noreferrer";
    a.target = "_blank";
    a.textContent = `${text} \u2197`;
    a.setAttribute("aria-label", `This transfer on ${text}'s explorer`);
    if (links.childNodes.length) links.append(" \u00b7 ");
    links.append(a);
  }
  li.append(at, what, links);
  return li;
}

function showBrought(brought) {
  const section = document.getElementById("brought");
  const latest = document.getElementById("brought-latest");
  section.hidden = !brought;
  latest.hidden = !brought || brought.recent.length === 0;
  if (!brought) return;
  figure("s-brought", usd(brought.usd));
  document.getElementById("s-brought-wallets").textContent = String(brought.wallets);
  document.getElementById("s-brought-onboarded").textContent = String(brought.wallets_onboarded);
  document.getElementById("s-brought-coming").textContent = String(brought.on_the_way);
  const chains = document.getElementById("brought-chains");
  chains.textContent = brought.by_chain.map((row) => `${row.chain}: ${usd(row.usd)} USDC in ${row.transfers}`).join(" \u00b7 ");
  chains.hidden = brought.by_chain.length === 0;
  document.getElementById("brought-list").replaceChildren(...brought.recent.map(broughtRow));
}

// Whether this server runs the hourly rounds, read once: a server without them is never asked for them.
let roundsOn = null;
async function roundsRun() {
  if (roundsOn === null) {
    roundsOn = fetch("/onboard/config", { headers: { Accept: "application/json" } })
      .then((response) => (response.ok ? response.json() : null))
      .then((config) => Boolean(config && config.rounds && config.rounds.on))
      .catch(() => false);
  }
  return roundsOn;
}

// The hourly round's score, from the same public read the round card uses. Hidden while the rounds are off.
async function loadRounds() {
  const box = document.getElementById("stats-rounds");
  if (!await roundsRun()) return;
  try {
    const response = await fetch("/rounds/now", { headers: { Accept: "application/json" }, cache: "no-store" });
    if (!response.ok) throw new Error(String(response.status));
    const now = await response.json();
    box.hidden = !now.on;
    if (!now.on) return;
    const tally = now.tally || {};
    const [mio, lobi, draw] = [tally.mio, tally.lobi, tally.draw].map((n) => Number(n) || 0);
    document.getElementById("s-mio").textContent = String(mio);
    document.getElementById("s-lobi").textContent = String(lobi);
    document.getElementById("s-rounds").textContent = String(mio + lobi + draw);
    const picks = now.round && now.round.picks ? Number(now.round.picks.long) + Number(now.round.picks.short) : 0;
    document.getElementById("s-picks").textContent = String(picks);
    const run = Number(now.record && now.record.streak) || 0;
    const streak = document.getElementById("stats-streak");
    streak.hidden = Math.abs(run) < 2;
    streak.textContent = run >= 2 ? `Mio has won ${run} in a row.` : run <= -2 ? `Lobi has won ${-run} in a row.` : "";
  } catch {
    box.hidden = true; // the money and trades below stand on their own
  }
}

async function load() {
  loadRounds();
  const asof = document.getElementById("stats-asof");
  const errorEl = document.getElementById("stats-error");
  try {
    const response = await fetch("/stats.json", { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(String(response.status));
    const stats = await response.json();
    document.getElementById("s-funded").textContent = String(stats.funded_wallets);
    figure("s-deposits", usd(stats.total_deposits_usd));
    figure("s-volume", usd(stats.volume_usd));
    figure("s-volume24", usd(stats.volume_24h_usd));
    document.getElementById("s-trades").textContent = String(stats.trades);
    document.getElementById("s-open").textContent = String(stats.positions_open);
    document.getElementById("s-stop").textContent =
      stats.stop_coverage_pct === null ? "No open positions" : `${Number(stats.stop_coverage_pct).toFixed(0)}%`;
    document.getElementById("s-sealed").textContent = Number.isFinite(stats.decisions_sealed) ? Number(stats.decisions_sealed).toLocaleString("en-US") : "–";
    asof.textContent = `Updated ${time(stats.as_of_ms)} UTC. Refreshed every 30 seconds.`;
    // The same network mark as the main page: on a test network, no real money is used.
    const net = document.getElementById("network-note");
    const testnet = stats.network !== "mainnet";
    net.textContent = testnet ? "Test network" : "Injective mainnet";
    net.dataset.net = testnet ? "testnet" : "mainnet";
    net.hidden = false;

    showBrought(stats.brought || null);
    const list = document.getElementById("fills-list");
    list.replaceChildren(...stats.last_fills.map(fillRow));
    document.getElementById("fills-empty").hidden = stats.last_fills.length !== 0;
    errorEl.hidden = true;
  } catch {
    asof.textContent = "";
    errorEl.textContent = "Stats are not available right now. Reload this page in a minute.";
    errorEl.hidden = false;
  }
}

bindThemeToggle();
anchorDefinitions();
load();
setInterval(load, 30000);
