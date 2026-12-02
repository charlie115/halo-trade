// Making a study: what to run, the settings under test, the grid around them and the period. While
// it is being set, the server checks it against the same menus the live service accepts and says
// how many replays it takes and roughly how long. Queuing is the only thing the page writes.

import { lab, errorText } from "./api.js";
import { clear, h } from "./dom.js";
import * as m from "./model.js";

const KINDS = [
  ["replay", "Replay", "One run with every decision kept, to play back step by step."],
  ["sweep", "Sweep", "Every combination of a grid of settings, month by month."],
  ["robustness", "Robustness", "The grid, then nine checks: later decisions, higher costs, markets, luck and random entries."],
];
const PERIODS = [
  [30, "30 days"],
  [90, "90 days"],
  [365, "1 year"],
  [1095, "3 years"],
  ["all", "From the start"],
  ["range", "Dates"],
];
const RULE = "rule:breakout";
const ROLES = { replay: "replay", candidate: "grid points", base: "settings under test", offset: "timing shifts", costs: "higher costs", random: "random-entry runs" };
const RESTARTS = [["", "No restart"], ["month", "Every month"], ["quarter", "Every quarter"]];

const copy = (value) => JSON.parse(JSON.stringify(value));

export function mountNewStudy(root, prefill, go) {
  let destroyed = false;
  let menus = null;
  let form = null;
  let planned = null;
  let sequence = 0;
  let debounce = null;
  const plan = h("aside", { class: "lab-panel lab-plan", "aria-live": "polite" });
  const body = h("div", { class: "lab-form" });
  clear(root, h("p", { class: "lab-crumb" }, h("a", { href: "#/", text: "Studies" }), " / new"), h("h1", { text: "New study" }), h("div", { class: "lab-new" }, body, plan));
  clear(plan, h("p", { class: "lab-note", text: "Loading the menus." }));

  lab.menus().then(
    (data) => {
      if (destroyed) return;
      menus = data;
      form = initial(data, prefill);
      render();
    },
    (error) => clear(body, h("p", { class: "lab-error", role: "alert", text: errorText(error) })),
  );

  function ruleTuning(data) {
    return { ...copy(data.presets.trend.defaults), interval_s: data.rules.breakout.interval_s };
  }

  function initial(data, given) {
    const kind = given && given.kind ? given.kind : "replay";
    const spec = given && given.spec;
    const rule = (given && given.rule) || (spec && spec.rule) || null;
    const preset = rule ? "trend" : given && given.preset ? given.preset : "trend";
    const defaultGrid = rule ? data.rules.breakout.grid : data.presets[preset].grid;
    const grid = spec && spec.grid && Object.keys(spec.grid).length ? copy(spec.grid) : copy(defaultGrid);
    return {
      kind,
      preset,
      rule: rule ? copy(rule) : null,
      symbol: (spec && spec.symbol) || "BTC",
      // What an open position pays: Injective's own hourly funding unless an earlier study used Binance's.
      funding: (spec && spec.funding) || (spec ? "binance" : (data.fundings || []).includes("injective") ? "injective" : "binance"),
      tuning: given && given.tuning ? copy(given.tuning) : rule ? ruleTuning(data) : copy(data.presets[preset].defaults),
      grid,
      period: spec ? { kind: "ms", start_ms: spec.start_ms, end_ms: spec.end_ms } : { kind: "days", days: 30 },
      restart: kind === "replay" || rule ? (spec && spec.restart) || null : "month",
      restartTouched: false,
      periodTouched: Boolean(spec),
      market: (spec && spec.market) || "testnet",
      costs: (spec && spec.costs) || "measured",
      seeds: (spec && spec.seeds) || 20,
      trainMonths: (spec && spec.train_months) || 6,
      trail: (spec && spec.trail_r) || null,
      name: "",
    };
  }

  function changed() {
    render();
  }

  function field(label, control, hint) {
    return h("label", { class: "lab-field" }, h("span", { text: label }), control, hint ? h("small", { text: hint }) : null);
  }

  function choose(label, value, options, onchange) {
    const el = h("select", { dataset: { key: label }, onchange: (e) => onchange(e.target.value) }, options.map(([v, text]) => h("option", { value: String(v), text })));
    el.value = String(value);
    return field(label, el);
  }

  // The first day this study can start: Ether's minutes begin later, and a rule needs its look-back.
  function firstDay() {
    const by = menus.first_days_ms && menus.first_days_ms[form.symbol];
    return by ? (form.rule ? by.breakout : by.preset) : menus.first_day_ms;
  }

  function ruleSection() {
    const r = form.rule;
    const rm = menus.rules.breakout.menus;
    const options = menus.presets.trend.options;
    const pickRule = (key) =>
      choose(m.settingName(`rule.${key}`), r[key], rm[key].map((v) => [v, m.valueText(`rule.${key}`, v)]), (raw) => {
        r[key] = rm[key].find((v) => String(v) === raw);
        changed();
      });
    const pick = (key, values) =>
      choose(m.settingName(key), m.getPath(form.tuning, key), values.map((v) => [v, m.valueText(key, v)]), (raw) => {
        m.setPath(form.tuning, key, values.find((v) => String(v) === raw));
        changed();
      });
    const parts = ["entry_days", "exit_days", "direction", "stop_atr"].map(pickRule);
    parts.push(pick("interval_s", options.interval_s));
    for (const [param, menu] of Object.entries(options.risk)) parts.push(pick(`risk.${param}`, menu));
    return h(
      "fieldset",
      { class: "lab-panel lab-fieldset" },
      h("legend", { text: form.kind === "replay" ? "Rule" : "Rule under test" }),
      h("p", { class: "lab-note", text: "A day closing above the highest high of the days before it opens a position; a day closing below the lowest low of the exit days closes it. The stop is on the live menu and there is no take-profit. Research only: the live service does not trade this rule." }),
      h("div", { class: "lab-fields" }, parts),
      h("div", { class: "lab-actions" }, h("button", { type: "button", class: "lab-small", text: "Back to the 20-day breakout", onclick: () => {
        form.rule = { name: "breakout", ...copy(menus.rules.breakout.defaults) };
        form.tuning = ruleTuning(menus);
        changed();
      } })),
    );
  }

  function settingsSection() {
    if (form.rule) return ruleSection();
    const options = menus.presets[form.preset].options;
    const t = form.tuning;
    const pick = (key, values) =>
      choose(m.settingName(key), m.getPath(t, key), values.map((v) => [v, m.valueText(key, v)]), (raw) => {
        const value = values.find((v) => String(v) === raw);
        m.setPath(t, key, value);
        changed();
      });
    const toggle = (key) =>
      h(
        "label",
        { class: "lab-check" },
        h("input", { type: "checkbox", dataset: { key }, checked: Boolean(m.getPath(t, key)), onchange: (e) => {
          m.setPath(t, key, e.target.checked);
          changed();
        } }),
        h("span", { text: m.settingName(key) }),
      );
    const parts = [pick("direction", options.direction), pick("stop_atr", options.stop_atr), pick("take_profit_atr", options.take_profit_atr), pick("interval_s", options.interval_s)];
    if (options.extend_target) parts.push(toggle("extend_target"));
    for (const [name, entry] of Object.entries(options.checks)) {
      if (entry.toggle) parts.push(toggle(`checks.${name}.on`));
      for (const [param, menu] of Object.entries(entry)) if (param !== "toggle" && Array.isArray(menu)) parts.push(pick(`checks.${name}.${param}`, menu));
    }
    for (const [param, menu] of Object.entries(options.risk)) parts.push(pick(`risk.${param}`, menu));
    return h(
      "fieldset",
      { class: "lab-panel lab-fieldset" },
      h("legend", { text: form.kind === "replay" ? "Settings" : "Settings under test" }),
      h("div", { class: "lab-fields" }, parts),
      h("div", { class: "lab-actions" }, h("button", { type: "button", class: "lab-small", text: "Back to the preset as designed", onclick: () => {
        form.tuning = copy(menus.presets[form.preset].defaults);
        changed();
      } })),
    );
  }

  function gridSection() {
    const options = menus.presets[form.preset].options;
    const choices = form.rule
      ? [
          ...Object.entries(menus.rules.breakout.menus).map(([key, values]) => ({ key: `rule.${key}`, values })),
          { key: "interval_s", values: options.interval_s },
          ...Object.entries(options.risk || {}).filter(([, menu]) => Array.isArray(menu)).map(([param, values]) => ({ key: `risk.${param}`, values })),
        ]
      : m.gridChoices(options);
    const size = m.gridSize(form.grid);
    return h(
      "fieldset",
      { class: "lab-panel lab-fieldset" },
      h("legend", { text: "Grid" }),
      h("p", { class: "lab-note", text: `Every combination of the values picked runs, ${size} in all (at most ${menus.limits.candidates}). A setting with one value picked runs at that value; with none, at the settings under test.` }),
      h(
        "div",
        { class: "lab-grid-rows" },
        choices.map(({ key, values }) => {
          const picked = form.grid[key] || [];
          return h(
            "div",
            { class: "lab-grid-row" },
            h("span", { class: "lab-grid-name", text: m.settingName(key) }),
            h(
              "span",
              { class: "lab-chips", role: "group", "aria-label": m.settingName(key) },
              values.map((v) => {
                const on = picked.some((x) => String(x) === String(v));
                return h("button", {
                  type: "button",
                  class: "lab-chip",
                  dataset: { key: `${key}=${v}` },
                  "aria-pressed": String(on),
                  text: m.valueText(key, v),
                  onclick: () => {
                    const next = on ? picked.filter((x) => String(x) !== String(v)) : values.filter((x) => x === v || picked.some((p) => String(p) === String(x)));
                    if (next.length) form.grid[key] = next;
                    else delete form.grid[key];
                    changed();
                  },
                });
              }),
            ),
          );
        }),
      ),
    );
  }

  function periodSection() {
    const p = form.period;
    const first = firstDay();
    const active = p.kind === "days" ? p.days : p.kind === "ms" ? "same" : p.from === m.utcDay(first) && !p.to ? "all" : "range";
    const periods = PERIODS.map(([v, label]) => [v, v === "all" ? `Since ${m.utcDay(first)}` : label]);
    const options = p.kind === "ms" ? [["same", "Same as before"], ...periods] : periods;
    const set = (value) => {
      if (value === "same") return;
      if (value === "all") form.period = { kind: "range", from: m.utcDay(first), to: "" };
      else if (value === "range") form.period = { kind: "range", from: m.utcDay(menus.last_hour_ms - 365 * m.DAY), to: m.utcDay(menus.last_hour_ms) };
      else form.period = { kind: "days", days: value };
      form.periodTouched = true;
      changed();
    };
    const dates =
      p.kind === "range" && active === "range"
        ? h(
            "div",
            { class: "lab-fields" },
            field("From (UTC)", h("input", { type: "date", dataset: { key: "from" }, value: p.from, min: m.utcDay(first), max: m.utcDay(menus.last_hour_ms), onchange: (e) => {
              form.period.from = e.target.value;
              changed();
            } })),
            field("To (UTC, not included)", h("input", { type: "date", dataset: { key: "to" }, value: p.to, min: m.utcDay(first), max: m.utcDay(menus.last_hour_ms + m.DAY), onchange: (e) => {
              form.period.to = e.target.value;
              changed();
            } })),
          )
        : null;
    return h(
      "fieldset",
      { class: "lab-panel lab-fieldset" },
      h("legend", { text: "Period" }),
      h(
        "span",
        { class: "lab-seg", role: "group", "aria-label": "Period" },
        options.map(([value, label]) => h("button", { type: "button", dataset: { key: `period-${value}` }, "aria-pressed": String(String(active) === String(value)), text: label, onclick: () => set(value) })),
      ),
      p.kind === "ms" ? h("p", { class: "lab-note", text: m.periodText(p.start_ms, p.end_ms) }) : null,
      dates,
      h(
        "div",
        { class: "lab-fields" },
        choose("Start again from the same size", form.restart || "", RESTARTS, (v) => {
          form.restart = v || null;
          form.restartTouched = true;
          changed();
        }),
      ),
      h("p", { class: "lab-note", text: "Starting again each month makes every month its own test and keeps the drawdown limit from ending a long test early, but it closes every position at the month's end. With no restart a position runs as it would live, and each month counts the trades that closed in it: use that for strategies that hold for weeks." }),
    );
  }

  function moreSection() {
    const parts = [
      choose("Fees", form.market, [["testnet", "Testnet"], ["mainnet", "Mainnet"]], (v) => {
        form.market = v;
        changed();
      }),
      field(
        "Spread and slippage",
        (() => {
          const el = h("select", { dataset: { key: "Spread and slippage" }, onchange: (e) => {
            form.costs = e.target.value;
            changed();
          } }, [["measured", "Measured on the order book"], ["assumed", "Assumed, fixed"]].map(([v, text]) => h("option", { value: v, text })));
          el.value = form.costs;
          return el;
        })(),
        form.symbol !== "BTC" ? "Only Bitcoin's book is recorded: Ether runs at the assumed spread either way." : null,
      ),
      field(
        "Funding paid",
        (() => {
          const el = h("select", { dataset: { key: "Funding paid" }, onchange: (e) => {
            form.funding = e.target.value;
            changed();
          } }, [["injective", "Injective, hourly (as a position there pays)"], ["binance", "Binance, 8-hourly"]].filter(([v]) => (menus.fundings || ["binance"]).includes(v)).map(([v, text]) => h("option", { value: v, text })));
          el.value = form.funding;
          return el;
        })(),
        form.funding === "injective" ? "Before Injective's rates begin (May 2026), Binance's plus the premium Injective has paid over it. The decisions still read Binance's funding, as the live desk does." : null,
      ),
      field(
        "Trailing stop",
        (() => {
          const el = h("select", { dataset: { key: "trail" }, onchange: (e) => {
            form.trail = e.target.value ? Number(e.target.value) : null;
            changed();
          } }, [h("option", { value: "", text: "Off (as live)" }), ...(menus.trails || []).map((t) => h("option", { value: String(t), text: `${t}× the first stop's distance` }))]);
          el.value = form.trail ? String(form.trail) : "";
          return el;
        })(),
        "Research only: the live service does not move its stop yet.",
      ),
    ];
    if (form.kind !== "replay")
      parts.push(field("Months to choose on", h("input", { type: "number", dataset: { key: "train" }, min: 1, max: 36, value: form.trainMonths, onchange: (e) => {
        form.trainMonths = Math.round(Number(e.target.value));
        changed();
      } }), "For the out-of-sample check: settings are chosen on this many months, then tested on the next."));
    if (form.kind === "robustness")
      parts.push(field("Random-entry runs", h("input", { type: "number", dataset: { key: "seeds" }, min: 0, max: 200, value: form.seeds, onchange: (e) => {
        form.seeds = Math.round(Number(e.target.value));
        changed();
      } }), "The bar a strategy must beat: entries at random with the same exits, sizes and limits."));
    parts.push(field("Name (optional)", h("input", { type: "text", dataset: { key: "name" }, maxlength: 120, value: form.name, placeholder: `${m.subjectName(form.preset, form.rule, form.symbol)} ${form.kind}`.toLowerCase(), onchange: (e) => {
      form.name = e.target.value.trim();
      changed();
    } })));
    return h("fieldset", { class: "lab-panel lab-fieldset" }, h("legend", { text: "More" }), h("div", { class: "lab-fields" }, parts));
  }

  function render() {
    const focused = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.key : null;
    clear(
      body,
      h(
        "fieldset",
        { class: "lab-panel lab-fieldset" },
        h("legend", { text: "What to run" }),
        h(
          "div",
          { class: "lab-kinds", role: "radiogroup" },
          KINDS.map(([kind, label, text]) =>
            h(
              "label",
              { class: "lab-kind" },
              h("input", { type: "radio", name: "kind", value: kind, dataset: { key: `kind-${kind}` }, checked: form.kind === kind, onchange: () => {
                form.kind = kind;
                if (!form.restartTouched) form.restart = kind === "replay" || form.rule ? null : "month";
                // A month-by-month study needs months: a year unless a period was chosen.
                if (!form.periodTouched) form.period = { kind: "days", days: kind === "replay" ? 30 : 365 };
                changed();
              } }),
              h("strong", { text: label }),
              h("span", { text }),
            ),
          ),
        ),
        h(
          "div",
          { class: "lab-fields" },
          choose("Strategy", form.rule ? RULE : form.preset, [...Object.entries(menus.presets).map(([id, p]) => [id, `${p.name} (live preset)`]), [RULE, "Daily breakout (research)"]], (v) => {
            if (v === RULE) {
              form.preset = "trend";
              form.rule = { name: "breakout", ...copy(menus.rules.breakout.defaults) };
              form.tuning = ruleTuning(menus);
              form.grid = copy(menus.rules.breakout.grid);
              if (!form.restartTouched) form.restart = null;
            } else {
              form.preset = v;
              form.rule = null;
              form.tuning = copy(menus.presets[v].defaults);
              form.grid = copy(menus.presets[v].grid);
              if (!form.restartTouched) form.restart = form.kind === "replay" ? null : "month";
            }
            changed();
          }),
          choose("Market", form.symbol, (menus.symbols || ["BTC"]).map((s) => [s, `${m.coinName(s)} (${s}/USDC)`]), (v) => {
            form.symbol = v;
            changed();
          }),
        ),
      ),
      settingsSection(),
      form.kind !== "replay" ? gridSection() : null,
      periodSection(),
      moreSection(),
    );
    if (focused) {
      const again = [...body.querySelectorAll("[data-key]")].find((el) => el.dataset.key === focused);
      if (again) again.focus();
    }
    schedule();
  }

  function schedule() {
    clearTimeout(debounce);
    clear(plan, h("h2", { text: "Plan" }), h("p", { class: "lab-note", text: "Checking the study…" }));
    debounce = setTimeout(check, 300);
  }

  async function check() {
    const id = ++sequence;
    const spec = m.buildSpec(form);
    try {
      planned = await lab.plan(spec);
      if (destroyed || id !== sequence) return;
      showPlan(spec, null);
    } catch (error) {
      if (destroyed || id !== sequence) return;
      planned = null;
      showPlan(spec, error);
    }
  }

  function showPlan(spec, error) {
    const submit = h("button", { type: "button", class: "primary", text: "Queue the study", disabled: Boolean(error) || !menus.submit });
    const status = h("p", { class: "lab-error", role: "alert", hidden: true });
    submit.addEventListener("click", async () => {
      submit.disabled = true;
      try {
        const queued = await lab.submit(spec);
        go(`#/study/${queued.id}`);
      } catch (err) {
        status.textContent = errorText(err);
        status.hidden = false;
        submit.disabled = false;
      }
    });
    if (error) {
      clear(plan, h("h2", { text: "Plan" }), h("p", { class: "lab-error", role: "alert", text: errorText(error) }), submit);
      return;
    }
    const p = planned;
    clear(
      plan,
      h("h2", { text: "Plan" }),
      h("p", { class: "lab-plan-big mono", text: `${p.total_runs.toLocaleString("en-US")} ${p.total_runs === 1 ? "replay" : "replays"}` }),
      h("ul", { class: "lab-plan-list" }, Object.entries(p.runs).filter(([, n]) => n).map(([role, n]) => h("li", null, h("span", { text: ROLES[role] || role }), h("span", { class: "mono", text: String(n) })))),
      h("p", { text: `About ${m.duration(p.estimate_s)} once the worker starts it${p.ahead ? `, after the ${p.ahead} ${p.ahead === 1 ? "study" : "studies"} ahead in the queue` : ""}. Runs already made with the same engine, data and settings are reused and take no time.` }),
      h("p", { class: "lab-note", text: m.periodText(p.spec.start_ms, p.spec.end_ms) }),
      m.periodWarnings(p.spec.kind, p.spec.start_ms, p.spec.end_ms, p.spec.restart, p.spec.train_months).map((text) => h("p", { class: "lab-warn", text })),
      menus.submit ? null : h("p", { class: "lab-warn", text: "This server cannot queue studies yet: its submit role has no password." }),
      submit,
      status,
    );
  }

  return () => {
    destroyed = true;
    clearTimeout(debounce);
  };
}
