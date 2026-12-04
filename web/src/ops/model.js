// The operations page's arithmetic and wording: how near a cap is, how long ago, how much. No DOM here,
// so the unit tests read it as it is (test/ops-model.test.mjs).

export const SECOND = 1000;
export const MINUTE = 60 * SECOND;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
export const TX_UNKNOWN_MS = 2 * MINUTE; // a tx open this long raises tx_unknown (RUNBOOK section 8)

/** How near `used` is to `cap`: amber from 80 %, red at the cap. No cap: ok. The server says the same. */
export function level(used, cap) {
  if (!cap) return "ok";
  const share = (Number(used) || 0) / cap;
  return share >= 1 ? "red" : share >= 0.8 ? "amber" : "ok";
}

/** 0 to 100, for a bar. */
export function share(used, cap) {
  if (!cap) return 0;
  return Math.max(0, Math.min(100, ((Number(used) || 0) / cap) * 100));
}

export function ageLevel(ageMs, amberMs, redMs) {
  if (ageMs === null || ageMs === undefined) return "unknown";
  return ageMs >= redMs ? "red" : ageMs >= amberMs ? "amber" : "ok";
}

const whole = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const cents = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function count(n) {
  return n === null || n === undefined ? "–" : whole.format(n);
}

export function usd(n) {
  if (n === null || n === undefined) return "–";
  const text = cents.format(Math.abs(n));
  return n < 0 && text !== "0.00" ? `−${text}` : text;
}

export function signedUsd(n) {
  if (n === null || n === undefined) return "–";
  const text = usd(n);
  return n > 0 && text !== "0.00" ? `+${text}` : text;
}

export function inj(n) {
  return n === null || n === undefined ? "–" : `${Number(n).toFixed(n < 1 ? 4 : 2)} INJ`;
}

export function tokens(n) {
  if (n === null || n === undefined) return "–";
  if (n >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1)}M`;
  if (n >= 1e4) return `${Math.round(n / 1e3)}k`;
  return whole.format(n);
}

export function bytes(n) {
  if (n === null || n === undefined) return "–";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)} GB`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} MB`;
  if (n >= 1e3) return `${Math.round(n / 1e3)} kB`;
  return `${n} B`;
}

/** "3.4 s", "12 min", "2 h 5 min", "3 d". */
export function duration(ms) {
  if (ms === null || ms === undefined) return "–";
  const a = Math.abs(ms);
  if (a < MINUTE) return a < 10 * SECOND ? `${(a / SECOND).toFixed(1)} s` : `${Math.round(a / SECOND)} s`;
  if (a < HOUR) return `${Math.floor(a / MINUTE)} min`;
  if (a < DAY) {
    const minutes = Math.floor((a % HOUR) / MINUTE);
    return minutes ? `${Math.floor(a / HOUR)} h ${minutes} min` : `${Math.floor(a / HOUR)} h`;
  }
  return `${Math.floor(a / DAY)} d`;
}

export function ago(ms, now) {
  if (ms === null || ms === undefined) return "never";
  const d = now - ms;
  if (d < 0) return `in ${duration(-d)}`;
  if (d < 5 * SECOND) return "just now";
  return `${duration(d)} ago`;
}

const pad = (n) => String(n).padStart(2, "0");

/** "12-04 14:25" in UTC. */
export function utc(ms) {
  if (ms === null || ms === undefined) return "–";
  const d = new Date(ms);
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

export function clock(ms) {
  const d = new Date(ms);
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`;
}

export function hourOf(ms) {
  return `${pad(new Date(ms).getUTCHours())}:00`;
}

export function dayOf(ms) {
  const d = new Date(ms);
  return `${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
}

export function short(address) {
  return address ? `${address.slice(0, 6)}…${address.slice(-4)}` : "–";
}

// ---------------------------------------------------------------------- the agents' hours
export const DECIDED = ["hold", "entered", "closed"];
export const FAILED = ["rejected", "no_decision", "unknown"];

/** Each hour's decisions as three stacks: decided (the model answered), skipped, failed. */
export function hourStacks(perHour) {
  return (perHour || []).map((h) => {
    const decided = DECIDED.reduce((n, k) => n + (h[k] || 0), 0);
    const failed = FAILED.reduce((n, k) => n + (h[k] || 0), 0);
    const skipped = h.skipped || 0;
    return { hour_ms: h.hour_ms, decided, skipped, failed, total: decided + skipped + failed };
  });
}

export function sumStacks(stacks) {
  return stacks.reduce((t, s) => ({ decided: t.decided + s.decided, skipped: t.skipped + s.skipped, failed: t.failed + s.failed, total: t.total + s.total }),
    { decided: 0, skipped: 0, failed: 0, total: 0 });
}

/** A code's reading for the table: NO_CHANGE is the scheduled check with nothing new, not a fault. */
export function codeTone(outcome, code) {
  if (outcome === "skipped") return code === "NO_CHANGE" ? "ok" : "amber";
  return "red";
}

/** The tokens of each day, every lane together. */
export function dayTokens(day) {
  return Object.values(day.lanes || {}).reduce((n, lane) => n + (lane.tokens || 0), 0);
}

/** The status strip from whatever panels have arrived: [label, value, level, hint]. A panel not yet read leaves its tile out. */
export function strip(data) {
  const tiles = [];
  const { agents, alerts, users, key, money } = data;
  if (agents) {
    tiles.push(["Kill switch", agents.kill_switch ? "On: no new entries" : "Off", agents.kill_switch ? "red" : "ok"]);
    const oldest = Math.max(0, ...agents.open_txs.map((t) => t.age_ms));
    const signer = agents.signer;
    tiles.push(["Signer", agents.open_txs.length ? `${agents.open_txs.length} open, oldest ${duration(oldest)}` : signer.held ? "Signing" : "Idle",
      ageLevel(agents.open_txs.length ? oldest : 0, TX_UNKNOWN_MS / 2, TX_UNKNOWN_MS),
      `${signer.waiting} waiting, ${signer.entries_waiting} of ${signer.max_waiting_entries} entries`]);
  }
  if (alerts) {
    const hb = alerts.heartbeat;
    tiles.push(["Watcher", hb.age_ms === null ? "No heartbeat" : `${duration(hb.age_ms)} ago`, hb.level]);
    tiles.push(["Alerts 24 h", alerts.critical_24h ? `${alerts.critical_24h} critical` : `${count(alerts.last_24h.reduce((n, k) => n + k.n, 0))}`,
      alerts.critical_24h ? "red" : alerts.last_24h.length ? "amber" : "ok", alerts.unsent ? `${alerts.unsent} not delivered` : "all delivered"]);
    const last = alerts.backup.last;
    tiles.push(["Backup", !alerts.backup.configured ? "Not set up" : last ? `${duration(last.age_ms)} ago` : "None yet",
      !alerts.backup.configured ? "unknown" : last ? last.level : "red"]);
  }
  if (users) tiles.push(["Wallets", `${count(users.slots.used)} of ${count(users.slots.cap)} slots`, users.slots.level, `${count(users.total)} signed up`]);
  if (key) tiles.push(["Server key", inj(key.grantee.inj), key.grantee.level, `floor ${inj(key.grantee.min_inj)}`]);
  if (money) tiles.push(["Open positions", count(money.totals.positions), "ok", `${usd(money.totals.notional_usd)} USD notional`]);
  return tiles.map(([label, value, lvl, hint]) => ({ label, value, level: lvl, hint: hint || "" }));
}
