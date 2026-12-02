// The sweep: every grid point of a study as maps, two settings across and down and one map per
// value of a third, coloured by the result. Picking a cell shows its months and its neighbours,
// because a setting worth keeping sits on a plateau of good neighbours, not on a lone peak.

import * as charts from "./charts.js";
import { clear, h } from "./dom.js";
import * as m from "./model.js";

export function mountSweep(root, study, actions) {
  const result = study.result;
  const spec = study.spec;
  const grid = spec.grid || {};
  const keys = Object.keys(grid);
  const candidates = result.candidates.map((c, index) => ({ ...c, index }));
  const base = Object.fromEntries(keys.map((k) => [k, m.specValue(spec, k)]));
  const matrix = result.matrix || [];
  const state = {
    axes: m.chooseAxes(keys),
    fixedValues: Object.fromEntries(keys.map((k) => [k, grid[k].some((v) => String(v) === String(base[k])) ? base[k] : grid[k][0]])),
    months: null,
    picked: candidates.find((c) => m.isBase(c.params, base)) || candidates[0] || null,
  };
  const toolbar = h("div", { class: "lab-toolbar" });
  const maps = h("div", { class: "lab-maps" });
  const detail = h("section", { class: "lab-panel lab-detail", "aria-live": "polite" });
  const walk = h("section", { class: "lab-panel lab-walk" });
  clear(root, toolbar, maps, detail, walk);

  const totalOf = (c) => (state.months ? m.totalOver(matrix, c.index, state.months) : c.total);

  function select(label, value, options, onchange) {
    const el = h("select", { "aria-label": label, onchange: (e) => onchange(e.target.value) }, options.map(([v, text]) => h("option", { value: v, text })));
    el.value = value;
    return h("label", { class: "lab-select" }, h("span", { text: label }), el);
  }

  function renderToolbar() {
    const keyOptions = keys.map((k) => [k, m.settingName(k)]);
    const parts = [];
    if (keys.length >= 2) {
      parts.push(
        select("Down", state.axes.rows || "", keyOptions, (v) => swap("rows", v)),
        select("Across", state.axes.columns || "", keyOptions, (v) => swap("columns", v)),
      );
    }
    if (keys.length >= 3) parts.push(select("One map per", state.axes.maps || "", keyOptions, (v) => swap("maps", v)));
    for (const k of keys.filter((k) => ![state.axes.rows, state.axes.columns, state.axes.maps].includes(k))) {
      parts.push(select(`${m.settingName(k)} held at`, String(state.fixedValues[k]), grid[k].map((v) => [String(v), m.valueText(k, v)]), (v) => {
        state.fixedValues[k] = grid[k].find((x) => String(x) === v);
        render();
      }));
    }
    const periods = matrix.length;
    const spans = [[null, `All ${periods} months`], ...[12, 36].filter((n) => periods > n).map((n) => [n, `Last ${n} months`])];
    parts.push(
      h(
        "span",
        { class: "lab-seg", role: "group", "aria-label": "Months counted" },
        spans.map(([n, text]) =>
          h("button", {
            type: "button",
            "aria-pressed": String(state.months === n),
            text,
            onclick: () => {
              state.months = n;
              render();
            },
          }),
        ),
      ),
    );
    clear(toolbar, parts);
  }

  function swap(axis, key) {
    const other = Object.entries(state.axes).find(([name, k]) => k === key && name !== axis);
    if (other) state.axes[other[0]] = state.axes[axis];
    state.axes[axis] = key;
    render();
  }

  function renderMaps() {
    const laid = m.heatMaps(grid, candidates, state.axes, state.fixedValues);
    const shown = laid.flatMap((map) => map.rows.flatMap((row) => row.cells.map((cell) => cell.candidate))).filter(Boolean);
    const scale = Math.max(1e-9, ...shown.map((c) => Math.abs(totalOf(c))));
    const { rows, columns, maps: per } = state.axes;
    clear(
      maps,
      laid.map((map) =>
        h(
          "section",
          { class: "lab-panel lab-map" },
          h("h3", { text: per ? `${m.settingName(per)} ${m.valueText(per, map.value)}` : "Every setting" }),
          h(
            "table",
            { class: "lab-heat" },
            h("caption", { class: "visually-hidden", text: `Results by ${rows ? m.settingName(rows) : ""} and ${columns ? m.settingName(columns) : ""}` }),
            h("thead", null, h("tr", null, h("td", null), map.rows[0].cells.map((cell) => h("th", { scope: "col", text: columns ? m.valueText(columns, cell.value) : "" })))),
            h(
              "tbody",
              null,
              map.rows.map((row) =>
                h(
                  "tr",
                  null,
                  h("th", { scope: "row", text: rows ? m.valueText(rows, row.value) : "" }),
                  row.cells.map((cell) => h("td", null, cellButton(cell.candidate, scale))),
                ),
              ),
            ),
          ),
          h("p", { class: "lab-axis-note", text: [rows && `down: ${m.settingName(rows).toLowerCase()}`, columns && `across: ${m.settingName(columns).toLowerCase()}`].filter(Boolean).join("; ") }),
        ),
      ),
    );
  }

  function cellButton(c, scale) {
    if (!c) return h("span", { class: "lab-cell empty", text: "–" });
    const total = totalOf(c);
    const step = m.heatStep(total, scale);
    const classes = ["lab-cell", step > 0 ? `g${step}` : step < 0 ? `l${-step}` : "z"];
    if (m.isBase(c.params, base)) classes.push("base");
    if (state.picked === c) classes.push("picked");
    return h(
      "button",
      {
        type: "button",
        class: classes.join(" "),
        "aria-pressed": String(state.picked === c),
        "aria-label": `${m.paramsText(c.params)}: ${m.signed(total)} USDC, ${c.trades} trades${m.isBase(c.params, base) ? ", the settings under test" : ""}`,
        onclick: () => {
          state.picked = c;
          render();
        },
      },
      h("strong", { text: m.signed(total, 1) }),
      h("span", { text: `${c.trades} trades` }),
      c.periods ? h("span", { text: `${c.periods_up}/${c.periods} up` }) : null,
    );
  }

  function summary() {
    const totals = candidates.map(totalOf);
    const above = totals.filter((t) => t > 0).length;
    const span = state.months ? `the last ${state.months} months` : "the whole study";
    return `${candidates.length} settings over ${span}. ${above} end above zero. Best ${m.signed(Math.max(...totals))} USDC, worst ${m.signed(Math.min(...totals))}.`;
  }

  function runFor(params) {
    return (study.runs || []).find((r) => (r.role === "candidate" || r.role === "base") && keys.every((k) => String(m.getPath(r.tuning, k)) === String(params[k])));
  }

  function renderDetail() {
    const c = state.picked;
    if (!c) {
      clear(detail, h("p", { class: "lab-note", text: "This study has no settings to show." }));
      return;
    }
    const near = m.neighbours(grid, candidates, c.params);
    const nearTotals = near.map((n) => totalOf(n.candidate));
    const column = matrix.map((row) => row[c.index]);
    const months = state.months ? column.slice(-state.months) : column;
    const isBase = m.isBase(c.params, base);
    const run = runFor(c.params);
    const baseRun = runFor(base);
    const { tuning, rule } = m.atPoint(spec, c.params);
    clear(
      detail,
      h(
        "div",
        { class: "lab-detail-main" },
        h("h2", { text: isBase ? `${m.paramsText(c.params)} (the settings under test)` : m.paramsText(c.params) }),
        h("p", { class: "lab-summary", text: summary() }),
        near.length
          ? h("p", {
              text: `Its ${near.length} neighbours, one step away on one setting, end between ${m.signed(Math.min(...nearTotals))} and ${m.signed(Math.max(...nearTotals))} USDC. Keep a setting whose neighbours are good too; a lone peak is usually luck.`,
            })
          : h("p", { text: "It has no neighbours on this grid." }),
        c.stopped_periods ? h("p", { class: "lab-warn", text: `In ${c.stopped_periods} months the drawdown limit stopped the account before the month ended.` }) : null,
        h("h3", { text: "Month by month" }),
        months.length
          ? charts.columns(months, {
              label: `Result of each month, ${months.length} months`,
              titles: months.map((v, i) => `${m.utcDay(result.periods[result.periods.length - months.length + i][0])}: ${m.signed(v)} USDC`),
            })
          : h("p", { class: "lab-note", text: "No months to show." }),
        h(
          "div",
          { class: "lab-actions" },
          h("button", { type: "button", class: "primary", text: "Replay these settings", onclick: () => actions.newStudy({ kind: "replay", preset: spec.preset, tuning, rule, spec }) }),
          h("button", { type: "button", text: "Test these settings", onclick: () => actions.newStudy({ kind: "robustness", preset: spec.preset, tuning, rule, spec }) }),
          run && baseRun && run.id !== baseRun.id ? h("button", { type: "button", text: "Compare with the settings under test", onclick: () => actions.compare(baseRun.id, run.id) }) : null,
        ),
      ),
      h(
        "dl",
        { class: "lab-facts" },
        [
          ["Result", `${m.signed(totalOf(c))} USDC`, m.tone(totalOf(c))],
          ["Trades", String(c.trades)],
          ["Months up", c.periods ? `${c.periods_up} of ${c.periods}` : "–"],
          ["Worst month's drawdown", `${m.MINUS}${m.fixed(c.max_drawdown_pct, 1)}%`],
          ["Average R", c.avg_r == null ? "–" : m.signed(c.avg_r)],
          ["Worst neighbour", nearTotals.length ? `${m.signed(Math.min(...nearTotals))} USDC` : "–", nearTotals.length ? m.tone(Math.min(...nearTotals)) : ""],
        ].map(([k, v, t]) => h("div", null, h("dt", { text: k }), h("dd", { class: t || null, text: v }))),
      ),
    );
  }

  function renderWalk() {
    const w = result.walk_forward;
    if (!w || !w.tested_months) {
      clear(walk, h("h2", { text: "Choosing settings on the past" }), h("p", { class: "lab-note", text: `Too few months: each test month needs ${spec.train_months} months before it to choose on.` }));
      return;
    }
    const counts = new Map();
    for (const index of w.chosen) counts.set(index, (counts.get(index) || 0) + 1);
    const [often, times] = [...counts.entries()].sort((a, b) => b[1] - a[1])[0];
    const firstTested = result.periods.length - w.tested_months;
    clear(
      walk,
      h("h2", { text: "Choosing settings on the past" }),
      h("p", {
        text: `Each month, the setting with the best ${spec.train_months} months before it was chosen, and only its next month counts. Over ${w.tested_months} months that adds up to ${m.signed(w.total)} USDC, with ${m.share(w.positive_share)} of months above zero. Chosen most often: ${m.paramsText(candidates[often].params)} (${times} months).`,
      }),
      charts.columns(w.results, {
        label: `Result of each tested month, ${w.tested_months} months`,
        titles: w.results.map((v, i) => `${m.utcDay(result.periods[firstTested + i][0])}: ${m.signed(v)} USDC with ${m.paramsText(candidates[w.chosen[i]].params)}`),
      }),
      result.overfit ? h("p", { class: "lab-note", text: `Chance that the best-looking settings only looked best by luck: ${m.share(result.overfit.probability)}.` }) : null,
    );
  }

  function render() {
    renderToolbar();
    renderMaps();
    renderDetail();
    renderWalk();
  }

  render();
  return () => {};
}
