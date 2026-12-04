// Each panel of the operations page, drawn from its JSON. Text goes in as text; bars are SVG with
// attributes, never style, under the page's CSP. Red and amber come from the cap they are read against.
import { h, s } from "../lab/dom.js";
import * as m from "./model.js";

// ---------------------------------------------------------------------- pieces
export function table(headers, rows, empty = "Nothing yet.") {
  const head = h("tr", null, headers.map(([label, cls]) => h("th", { class: cls || null, scope: "col", text: label })));
  const body = rows.length
    ? rows.map((cells) => h("tr", null, cells.map((cell) => (cell instanceof Node ? cell : h("td", cell)))))
    : [h("tr", null, h("td", { class: "lab-empty", colspan: headers.length, text: empty }))];
  return h("div", { class: "lab-tablewrap" }, h("table", null, h("thead", null, head), h("tbody", null, body)));
}

const td = (text, cls) => ({ text, class: cls || null });
const num = (text, lvl) => ({ text, class: `r ${lvl && lvl !== "ok" ? `tone-${lvl}` : ""}`.trim() });

function bar(pct, lvl) {
  return s("svg", { class: "ops-bar", viewBox: "0 0 100 6", preserveAspectRatio: "none", "aria-hidden": "true" },
    s("rect", { class: "ops-bar-bed", x: 0, y: 0, width: 100, height: 6, rx: 3 }),
    s("rect", { class: `ops-bar-fill lvl-${lvl}`, x: 0, y: 0, width: Math.max(pct, pct > 0 ? 1.5 : 0), height: 6, rx: 3 }));
}

/** A labelled count against its cap: "Slots held  12 / 200" with a bar, coloured by how near. */
export function meter(label, cap, note) {
  if (!cap) return null;
  const lvl = cap.level || m.level(cap.used, cap.cap);
  const value = cap.cap ? `${m.count(cap.used)} / ${m.count(cap.cap)}` : m.count(cap.used);
  return h("div", { class: `ops-meter lvl-${lvl}`, dataset: { level: lvl } },
    h("span", { class: "ops-meter-label", text: label }),
    bar(m.share(cap.used, cap.cap), lvl),
    h("span", { class: `ops-meter-value mono tone-${lvl}`, text: value }),
    note ? h("small", { class: "ops-meter-note", text: note }) : null);
}

export function cell(label, value, lvl = "ok", hint = "") {
  return h("div", { class: `lab-kpi ops-fig lvl-${lvl}`, dataset: { level: lvl } },
    h("span", { text: label }), h("strong", { class: `tone-${lvl}`, text: value }), hint ? h("small", { text: hint }) : null);
}

function figures(...cells) {
  return h("div", { class: "lab-kpis ops-figs" }, cells.filter(Boolean));
}

function wallet(address, id) {
  return h("td", { class: "mono", title: address || "" }, `${m.short(address)}`, id !== undefined && id !== null ? h("small", { class: "ops-id", text: ` #${id}` }) : null);
}

function pill(text, lvl = "") {
  return h("span", { class: `lab-pill ops-pill ${lvl ? `lvl-${lvl}` : ""}`.trim(), text });
}

function sub(text) {
  return h("h3", { text });
}

/** Small bars over time: [{label, value, level?}], tallest to the top. */
export function columns(points, title) {
  const top = Math.max(1, ...points.map((p) => p.value));
  const width = 100 / Math.max(1, points.length);
  return h("figure", { class: "ops-cols" },
    s("svg", { viewBox: "0 0 100 40", preserveAspectRatio: "none", role: "img", "aria-label": title },
      points.map((p, i) => s("rect", { class: `ops-col lvl-${p.level || "ok"}`, x: i * width + width * 0.15, width: width * 0.7,
        y: 40 - (p.value / top) * 38, height: Math.max((p.value / top) * 38, p.value ? 0.6 : 0) }, s("title", null, `${p.label}: ${p.value}`)))),
    h("figcaption", null, h("span", { text: points[0]?.label || "" }), h("span", { text: `max ${m.count(top)}` }), h("span", { text: points.at(-1)?.label || "" })));
}

// ---------------------------------------------------------------------- 1. users
export function users(d, now) {
  const invited = d.invite_only
    ? meter("Invited wallets joined", { used: d.invited_joined, cap: d.invited, level: "ok" }, `${m.count(d.invited - d.invited_joined)} not yet`)
    : h("p", { class: "lab-note", text: "Open to every wallet (HALO_ALLOWED_WALLETS is empty)." });
  return [
    h("div", { class: "ops-meters" }, meter("Slots held (HALO_MAX_USERS)", d.slots, "a started, funded wallet or a sign-up of the last 24 h"), invited),
    figures(
      cell("Signed up", m.count(d.total)),
      cell("Active", m.count(d.by_status.active)),
      cell("Paused", m.count(d.by_status.paused)),
      cell("Revoked", m.count(d.by_status.revoked)),
      cell("Agents running", m.count(d.running)),
      cell("Telegram linked", m.count(d.telegram_linked)),
    ),
    sub("Sign-ups a day, last 14 days (UTC)"),
    columns(d.signups_by_day.map((x) => ({ label: m.dayOf(x.day_ms), value: x.count })), "Sign-ups a day"),
    sub("Newest sign-ups"),
    table([["Wallet"], ["Signed up"], ["Status"], ["Strategy"], ["Wallet app"], ["Also"]],
      d.newest.map((u) => [wallet(u.eth_address, u.id), td(m.ago(u.created_ms, now)), h("td", null, pill(u.status, u.status === "active" ? "ok" : "")),
        td(u.preset || "–"), td(u.app || "–"), td([u.in_rounds ? "rounds" : "", u.telegram ? "telegram" : ""].filter(Boolean).join(", ") || "–")]),
      "No wallet has signed up yet."),
    sub("Wallet apps (as each app names itself)"),
    table([["App"], ["Wallets", "r"], ["Sign-ins", "r"], ["Last"]],
      d.apps.map((a) => [td(a.app || "–"), num(m.count(a.wallets)), num(m.count(a.sign_ins)), td(m.ago(a.last_ms, now))]), "No sign-in recorded yet."),
  ];
}

// ---------------------------------------------------------------------- 2. money
function position(p) {
  if (!p) return td("flat");
  return h("td", { class: "mono" }, h("span", { class: `lab-pill ${p.side === "long" ? "long" : "short"}`, text: p.side }), ` ${p.quantity} @ ${m.count(p.entry_price)}`);
}

export function money(d, now) {
  const t = d.totals;
  const f = d.flows;
  const inflows = d.inflows;
  return [
    figures(
      cell("Equity, all wallets", `${m.usd(t.equity_usd)}`, "ok", "USD"),
      cell("Available", m.usd(t.available_usd), "ok", "of wallets read by the watcher"),
      cell("Open positions", m.count(t.positions), "ok", `${t.long || 0} long, ${t.short || 0} short`),
      cell("Notional", m.usd(t.notional_usd), "ok", "USD"),
      cell("Unrealized", m.signedUsd(t.unrealized_usd), t.unrealized_usd < 0 ? "red" : "ok", "USD, watched wallets"),
      cell("Deposits", m.signedUsd(f.deposits_24h_usd), "ok", `24 h · ${m.signedUsd(f.deposits_7d_usd)} in 7 d`),
      cell("Withdrawals", m.signedUsd(f.withdrawals_24h_usd), "ok", `24 h · ${m.signedUsd(f.withdrawals_7d_usd)} in 7 d`),
    ),
    sub(`Wallets (equity against HALO_MAX_EQUITY_USD ${m.count(d.limits.max_equity_usd)})`),
    table([["Wallet"], ["Status"], ["Equity", "r"], ["Available", "r"], ["Position"], ["Notional", "r"], ["Unrealized", "r"], ["In 7 d", "r"], ["Out 7 d", "r"], ["Read"]],
      d.wallets.map((w) => [
        wallet(w.eth_address, w.id), td(w.status), num(m.usd(w.equity_usd), w.equity_cap.level), num(m.usd(w.available_usd)), position(w.position),
        num(w.position ? m.usd(w.position.notional_usd) : "–"), num(w.position ? m.signedUsd(w.position.unrealized_usd) : "–", w.position && w.position.unrealized_usd < 0 ? "red" : "ok"),
        num(w.deposits_7d_usd ? m.signedUsd(w.deposits_7d_usd) : "–"), num(w.withdrawals_7d_usd ? m.signedUsd(w.withdrawals_7d_usd) : "–"),
        td(w.source === "watcher" ? `live, ${m.ago(w.read_ms, now)}` : w.source === "snapshot" ? `record, ${m.ago(w.read_ms, now)}` : "not read", w.source === "watcher" ? "" : "lab-note"),
      ]), "No wallet holds money here."),
    h("p", { class: "lab-footnote", text: "Live: the watcher's own read of the chain in the last two minutes. Record: the newest equity it wrote. Deposits and withdrawals are read from that record, the way the dashboard's result reads them." }),
    sub("Recent deposits and withdrawals"),
    table([["Wallet"], ["When"], ["Amount (USD)", "r"]],
      f.recent.map((x) => [wallet(x.eth_address, x.user_id), td(m.ago(x.ts_ms, now)), num(m.signedUsd(x.amount_usd))]), "None in the last 7 days."),
    sub(`Brought from other chains${d.bridge_on ? "" : " (HALO_BRIDGE is off)"}`),
    figures(
      cell("Arrived, 7 d", m.count(inflows.arrived_7d), "ok", `${m.usd(inflows.arrived_7d_usd)} USDC`),
      cell("By route", Object.entries(inflows.by_provider_7d).map(([p, n]) => `${p} ${n}`).join(", ") || "–"),
      cell("Waiting", m.count(inflows.open.length), inflows.open.some((x) => x.state === "check") ? "red" : inflows.open.length ? "amber" : "ok", "sent, arriving or to check"),
      cell("Failed, 7 d", m.count(inflows.states_7d.failed || 0), inflows.states_7d.failed ? "amber" : "ok"),
    ),
    inflows.open.length
      ? table([["Wallet"], ["Route"], ["State"], ["Code"], ["Expected (USD)", "r"], ["Started"]],
        inflows.open.map((x) => [wallet(x.eth_address, x.user_id), td(x.provider), h("td", null, pill(x.state, x.state === "check" ? "red" : "amber")), td(x.detail || "–"),
          num(m.usd(x.expected_usd)), td(m.ago(x.created_ms, now))]))
      : null,
  ];
}

// ---------------------------------------------------------------------- 3. agents
export function agents(d, now) {
  const stacks = m.hourStacks(d.per_hour);
  const sum = m.sumStacks(stacks);
  const top = Math.max(1, ...stacks.map((x) => x.total));
  const width = 100 / 24;
  const chart = h("figure", { class: "ops-cols ops-hours" },
    s("svg", { viewBox: "0 0 100 40", preserveAspectRatio: "none", role: "img", "aria-label": "Decisions an hour, last 24 hours" },
      stacks.map((x, i) => {
        let y = 40;
        return ["decided", "skipped", "failed"].map((k) => {
          const height = (x[k] / top) * 38;
          y -= height;
          return s("rect", { class: `ops-col stack-${k}`, x: i * width + width * 0.15, width: width * 0.7, y, height }, s("title", null, `${m.hourOf(x.hour_ms)} ${k}: ${x[k]}`));
        });
      })),
    h("figcaption", null, h("span", { text: m.hourOf(stacks[0]?.hour_ms ?? now) }),
      h("span", { class: "ops-legend" }, h("i", { class: "stack-decided" }), "decided ", h("i", { class: "stack-skipped" }), "skipped ", h("i", { class: "stack-failed" }), "failed"),
      h("span", { text: `${m.hourOf(stacks.at(-1)?.hour_ms ?? now)} · max ${top}` })));
  const signer = d.signer;
  const oldest = Math.max(0, ...d.open_txs.map((t) => t.age_ms));
  return [
    figures(
      cell("Engine", d.engine ? "In this build" : "Missing", d.engine ? "ok" : "red", d.model_configured ? "model set" : "no model: no agent decides"),
      cell("Decisions 24 h", m.count(sum.total), "ok", `${m.count(sum.decided)} decided, ${m.count(sum.skipped)} skipped`),
      cell("Failed 24 h", m.count(sum.failed), sum.failed ? "amber" : "ok", "rejected, no decision, unknown"),
      cell("SIGNER_BUSY", `${m.count(d.signer_busy.last_hour)} in 1 h`, d.signer_busy.last_hour ? "amber" : "ok", `${m.count(d.signer_busy.last_24h)} in 24 h, ${m.count(d.signer_busy.round_picks_24h)} round picks`),
      cell("Model latency", d.model_latency_ms.p50 === null ? "–" : m.duration(d.model_latency_ms.p50), "ok", `p90 ${m.duration(d.model_latency_ms.p90)}`),
      cell("Tx to final", d.tx_latency_ms.p50 === null ? "–" : m.duration(d.tx_latency_ms.p50), m.ageLevel(d.tx_latency_ms.p90, 30_000, 60_000), `p90 ${m.duration(d.tx_latency_ms.p90)}, ${m.count(d.tx_latency_ms.count)} landed`),
      cell("Overdue", m.count(d.overdue), d.overdue ? "amber" : "ok", "active wallets past their next check by 5 min"),
    ),
    h("div", { class: "ops-meters" },
      meter("New entries waiting for the signer", { used: signer.entries_waiting, cap: signer.max_waiting_entries }, `${signer.held ? "signing now" : "free"}, ${signer.waiting} flows waiting; one more entry is refused SIGNER_BUSY`),
      meter("Oldest open transaction", { used: Math.round(oldest / 1000), cap: m.TX_UNKNOWN_MS / 1000 }, "seconds; tx_unknown at 120: nothing else signs until it is final")),
    sub("Decisions an hour, last 24 hours (UTC)"),
    chart,
    h("div", { class: "ops-two" },
      h("div", null, sub("Skipped and failed, 24 h"),
        table([["Outcome"], ["Code"], ["Count", "r"]], d.codes_24h.map((c) => [td(c.outcome), td(c.code || "–", `tone-${m.codeTone(c.outcome, c.code)}`), num(m.count(c.n))]), "None.")),
      h("div", null, sub("Orders refused or failed, 24 h"),
        table([["Code"], ["Count", "r"], ["Last"]], d.order_codes_24h.map((c) => [td(c.error_code, c.error_code === "SIGNER_BUSY" ? "tone-amber" : "tone-red"), num(m.count(c.n)), td(m.ago(c.last_ms, now))]), "None."))),
    sub("Transactions, 24 h (signed to final)"),
    table([["Purpose"], ["Landed", "r"], ["Failed", "r"], ["Expired", "r"], ["Open", "r"], ["p50", "r"], ["p90", "r"], ["Slowest", "r"]],
      Object.entries(d.txs_24h).map(([purpose, x]) => [td(purpose), num(m.count(x.ok)), num(m.count(x.failed), x.failed ? "amber" : "ok"), num(m.count(x.expired), x.expired ? "amber" : "ok"),
        num(m.count(x.open)), num(m.duration(x.p50_ms)), num(m.duration(x.p90_ms)), num(m.duration(x.max_ms))]), "No transaction in the last 24 hours."),
    d.open_txs.length
      ? table([["Open tx"], ["Wallet #"], ["Purpose"], ["Status"], ["Open for", "r"]],
        d.open_txs.map((t) => [td(`#${t.id}`, "mono"), td(String(t.user_id)), td(t.purpose), td(t.status), num(m.duration(t.age_ms), m.ageLevel(t.age_ms, m.TX_UNKNOWN_MS / 2, m.TX_UNKNOWN_MS))]))
      : null,
    sub("Each wallet's agent"),
    table([["Wallet"], ["Status"], ["Strategy"], ["Last check"], ["Next check"], ["Last problem"]],
      d.wallets.map((w) => [
        wallet(w.eth_address, w.id), td(w.status), td(w.preset || "–"),
        td(w.last ? `${w.last.outcome}${w.last.code ? ` ${w.last.code}` : ""}, ${m.ago(w.last.ms, now)}` : "none in 7 d", w.last && m.FAILED.includes(w.last.outcome) ? "tone-red" : ""),
        td(w.status !== "active" || w.next_run_ms === null ? "–" : m.ago(w.next_run_ms, now), w.overdue ? "tone-amber" : ""),
        td(w.last_error ? `${w.last_error.code} (${w.last_error.where}), ${m.ago(w.last_error.ms, now)}` : "–", w.last_error ? "tone-red" : ""),
      ]), "No active or paused wallet."),
  ];
}

// ---------------------------------------------------------------------- 4. server key
export function serverKey(d, now) {
  const g = d.grantee;
  const gas = d.gas;
  return [
    figures(
      cell("Grantee INJ", m.inj(g.inj), g.level, g.error ? "the chain did not answer" : `read ${m.ago(g.read_ms, now)}`),
      cell("Floor (HALO_GRANTEE_MIN_INJ)", m.inj(g.min_inj), "ok", "amber under twice it; new entries stop under it"),
      cell("Fees paid for owners", d.pay_user_gas ? "On" : "Off", "ok", "HALO_PAY_USER_GAS"),
    ),
    g.address ? h("p", { class: "lab-note" }, "Grantee ", h("span", { class: "mono ops-break", text: g.address })) : null,
    h("div", { class: "ops-meters" },
      meter("Fees paid today, every wallet", gas.today, "HALO_PAY_USER_GAS_GLOBAL_DAILY"),
      h("p", { class: "lab-note", text: `Today by kind: ${Object.entries(gas.today_by_kind).map(([k, n]) => `${k} ${n}`).join(", ") || "none"}. Ever: ${Object.entries(gas.all_time_by_kind).map(([k, n]) => `${k} ${n}`).join(", ") || "none"}.` })),
    sub("Fees paid a day, last 7 days (UTC)"),
    columns(gas.per_day.map((x) => ({ label: m.dayOf(x.day_ms), value: x.count, level: m.level(x.count, gas.today.cap) })), "Fees paid a day"),
    sub(`Wallets today (each may have ${gas.per_wallet_cap})`),
    table([["Wallet"], ["Fees today"], ["Last"]],
      gas.wallets_today.map((w) => [wallet(w.eth_address, w.user_id), h("td", null, meter("", w)), td(m.ago(w.last_ms, now))]), "No fee paid today."),
  ];
}

// ---------------------------------------------------------------------- 5. AI and voice
export function spend(d, now) {
  const v = d.voice;
  const lanes = d.lanes.map((x) => x.lane);
  return [
    d.model_configured ? null : h("p", { class: "lab-warn", text: "No model is configured: no lane makes a call." }),
    sub("Model calls today (UTC), each lane against its own pool"),
    table([["Lane"], ["Calls / day cap"], ["Busiest wallet / its cap"], ["At cap", "r"], ["Input tokens", "r"], ["Output tokens", "r"]],
      d.lanes.map((x) => [td(x.lane), h("td", { class: "ops-meter-cell" }, meter("", x)), h("td", { class: "ops-meter-cell" }, x.top_wallet ? meter("", x.top_wallet) : "service-wide"),
        num(x.top_wallet ? m.count(x.wallets_at_cap) : "–", x.wallets_at_cap ? "amber" : "ok"), num(m.tokens(x.input_tokens)), num(m.tokens(x.output_tokens))])),
    sub("Tokens a day, last 7 days"),
    table([["Day"], ...lanes.map((l) => [l, "r"]), ["All", "r"]],
      d.days.map((day) => [td(m.dayOf(day.day_ms)), ...lanes.map((l) => num(day.lanes[l] ? m.tokens(day.lanes[l].tokens) : "–")), num(m.tokens(m.dayTokens(day)))])),
    sub(`Voice today (${v.day} UTC)`),
    h("p", { class: "lab-note", text: [
      v.configured ? "Voice on." : v.on ? "HALO_VOICE is on but the voice service has no key: replies are in writing." : "Voice off (HALO_VOICE): replies are in writing.",
      !v.configured ? "" : v.team_only ? `Only the team's ${v.team_wallets} wallet${v.team_wallets === 1 ? "" : "s"} (HALO_VOICE_WALLETS).` : "Every owner may use it.",
      v.configured && v.demo_on ? "The example account speaks." : "",
    ].filter(Boolean).join(" ") }),
    h("div", { class: "ops-meters" },
      meter("Speech, every owner (characters)", v.chars, "HALO_VOICE_DAILY_CHARS"),
      meter("Spoken questions, every owner", v.hears, "HALO_VOICE_DAILY_HEARS"),
      meter("Rounds' lines spoken (characters)", v.rounds, "HALO_ROUNDS_VOICE_DAILY_CHARS"),
      meter("Example account speech (characters)", v.demo, "HALO_DEMO_VOICE_DAILY_CHARS"),
      meter("Example account questions", v.demo_hears, "HALO_DEMO_VOICE_DAILY_HEARS")),
    sub(`Each wallet's share (${m.count(v.per_wallet_caps.chars)} characters, ${m.count(v.per_wallet_caps.hears)} questions a day)`),
    table([["Wallet"], ["Speech"], ["Questions"]],
      v.wallets.map((w) => [wallet(w.eth_address, w.user_id), h("td", { class: "ops-meter-cell" }, meter("", w.chars)), h("td", { class: "ops-meter-cell" }, meter("", w.hears))]),
      "No wallet has spoken today."),
    sub("Voice a day, last 7 days (characters)"),
    table([["Day"], ["Owners", "r"], ["Questions", "r"], ["Rounds", "r"], ["Example", "r"]],
      v.days.map((x) => [td(x.day.slice(5)), num(m.count(x.chars)), num(m.count(x.hears)), num(m.count(x.rounds)), num(m.count(x.demo))])),
  ];
}

// ---------------------------------------------------------------------- 6. rounds
export function rounds(d, now) {
  const t = d.totals_last_24;
  const fill = t.picks ? t.filled / t.picks : null;
  return [
    d.on ? null : h("p", { class: "lab-note", text: "Rounds are off (HALO_ROUNDS). What follows is their record." }),
    figures(
      cell("Rounds", d.on ? "On" : "Off", "ok", `seats ${d.seats} a round, ${d.size_mult}× balance, stop ${(d.stop_pct * 100).toFixed(1)}%`),
      cell("Picks, last 24 rounds", m.count(t.picks)),
      cell("Filled", m.count(t.filled), "ok", fill === null ? "" : `${Math.round(fill * 100)}% of picks`),
      cell("Missed", m.count(t.missed), t.missed ? "amber" : "ok", "not reached between :00 and :10"),
      cell("Refused", m.count(t.refused), t.refused ? "amber" : "ok", "an entry check said no"),
      cell("Not filled", m.count(t.not_filled), t.not_filled ? "amber" : "ok"),
      cell("Wins", `Mio ${d.wins_last_24.mio} · Lobi ${d.wins_last_24.lobi}`, "ok", `${d.wins_last_24.draw} draws`),
    ),
    h("div", { class: "ops-meters" },
      meter("Members (HALO_ROUNDS_MAX_MEMBERS)", d.members, `${m.count(d.members.ready)} can pick now, ${m.count(d.members.joined)} ever joined`)),
    sub("Last 24 rounds (hour in UTC)"),
    table([["Hour"], ["Mio"], ["Call"], ["Picks / seats"], ["Filled", "r"], ["Missed", "r"], ["Refused", "r"], ["Not filled", "r"], ["Open", "r"], ["Codes"], ["Winner"]],
      d.rounds.map((r) => [
        td(`${m.dayOf(r.hour_ms)} ${m.hourOf(r.hour_ms)}${r.id === d.current_id ? " (now)" : ""}`), td(`${r.mio_side} (${r.basis_pct >= 0 ? "+" : ""}${r.basis_pct ?? "–"}%)`),
        td(r.call_source ? `${r.call_source}${r.confidence ? ` ${r.confidence}/5` : ""}` : "–"), h("td", { class: "ops-meter-cell" }, meter("", r.picks)),
        num(m.count(r.filled)), num(m.count(r.missed), r.missed ? "amber" : "ok"), num(m.count(r.refused), r.refused ? "amber" : "ok"),
        num(m.count(r.not_filled), r.not_filled ? "amber" : "ok"), num(m.count(r.open)),
        td(Object.entries(r.codes).map(([c, n]) => `${c} ${n}`).join(", ") || "–", Object.keys(r.codes).length ? "tone-amber" : ""), td(r.winner || "–"),
      ]), "No round yet."),
  ];
}

// ---------------------------------------------------------------------- 7. alerts and backups
export function alerts(d, now) {
  const stream = d.chain.stream;
  const last = d.backup.last;
  return [
    figures(
      cell("Watcher", d.heartbeat.age_ms === null ? "No heartbeat" : `${m.duration(d.heartbeat.age_ms)} ago`, d.heartbeat.level, "watcher_stale after 60 s"),
      cell("Kill switch", d.kill_switch ? "On" : "Off", d.kill_switch ? "red" : "ok", "scripts/ops.py pause | resume"),
      cell("Alerts reach", [d.receivers.webhook ? "webhook" : "", d.receivers.telegram ? "Telegram" : ""].filter(Boolean).join(", ") || "nobody", d.receivers.webhook || d.receivers.telegram ? "ok" : "red",
        `${m.count(d.unsent)} not delivered`),
      cell("Chain stream", !d.chain.stream_on ? "Off" : !stream ? "Not running" : stream.healthy ? "Healthy" : "Down",
        !d.chain.stream_on ? "unknown" : !stream ? "unknown" : stream.healthy ? "ok" : "amber",
        stream ? `${stream.watching}/${stream.wanted} watched, block ${m.count(stream.height)}, ${stream.reconnects} reconnects` : "every read is a fresh one"),
      cell("Throttled reads", m.count(d.chain.throttled_total), d.chain.throttled_total ? "amber" : "ok", `since start; HALO_CHAIN_RPS ${d.chain.rps}`),
      cell("App DB backup", !d.backup.configured ? "Not set up" : last ? `${m.duration(last.age_ms)} ago` : "None yet", !d.backup.configured ? "unknown" : last ? last.level : "red",
        last ? `${last.file}, ${m.bytes(last.bytes)}` : "hourly copies; app_backup_stale after 3 h"),
      cell("Database file", m.bytes(d.db_bytes), "ok", last && last.rows ? `${m.count(last.rows.users)} users, ${m.count(last.rows.decision_receipts)} receipts at the last copy` : ""),
    ),
    sub("Last 24 hours by kind"),
    table([["Kind"], ["Level"], ["Count", "r"], ["Last"]],
      d.last_24h.map((k) => [td(k.kind), h("td", null, pill(k.level, k.level === "critical" ? "red" : "amber")), num(m.count(k.n)), td(m.ago(k.last_ms, now))]), "No alert in the last 24 hours."),
    sub("Recent alerts, 7 days"),
    d.recent.length
      ? h("ol", { class: "ops-alert-list" }, d.recent.map((a) => h("li", { class: `lvl-${a.level === "critical" ? "red" : "amber"}` },
        h("div", { class: "ops-alert-head" }, pill(a.level, a.level === "critical" ? "red" : "amber"), h("strong", { text: a.kind }),
          h("span", { class: "mono", text: a.detail }), a.user_id ? h("span", { class: "lab-note", text: `wallet #${a.user_id}` }) : null,
          h("span", { class: "lab-note ops-when", text: `${m.utc(a.created_ms)} UTC · ${a.sent_ms ? "delivered" : "not delivered"}` })),
        a.meaning ? h("p", { lang: "ko", text: `${a.meaning}. ${a.todo}` }) : null)))
      : h("p", { class: "lab-empty", text: "No alert in the last 7 days." }),
  ];
}

export const RENDER = { users, money, agents, "server-key": serverKey, spend, rounds, alerts };
