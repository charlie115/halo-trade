// The robustness report: the verdict, then one card per check with what it measured, a small chart
// and its pass rule. Everything here was worked out by the lab worker; the page only lays it out.

import * as charts from "./charts.js";
import { clear, h, pill } from "./dom.js";
import * as m from "./model.js";

const STATES = { pass: ["Pass", "pass"], fail: ["Fail", "fail"], na: ["Not judged", "na"] };

export function mountRobust(root, study, actions) {
  const result = study.result;
  const spec = study.spec;
  const grid = spec.grid || {};
  const keys = Object.keys(grid);
  const candidates = result.candidates.map((c, index) => ({ ...c, index }));
  const baseParams = result.base.params;
  const said = m.verdictLine(result.verdict);
  const baseRun = (study.runs || []).find((r) => r.role === "base");

  const chartFor = (gate) => {
    const d = gate.detail || {};
    switch (gate.id) {
      case "out_of_sample":
        return result.walk_forward && result.walk_forward.results.length ? charts.columns(result.walk_forward.results, { label: "Each tested month's result" }) : null;
      case "neighbours": {
        const near = m.neighbours(grid, candidates, baseParams);
        return charts.bars(
          [{ label: "as given", value: d.base, strong: true }, ...near.map((n) => ({ label: `${m.shortName(n.key)} ${m.valueText(n.key, n.value)}`, value: n.candidate.total }))],
          { label: "The settings under test and each neighbour" },
        );
      }
      case "timing":
        return result.timing && result.timing.totals.length > 1
          ? charts.columns(result.timing.totals, { label: "Result with decisions 0 to 14 minutes late", highlight: 0, titles: result.timing.offsets.map((o, i) => `+${o} min: ${m.signed(result.timing.totals[i])} USDC`) })
          : null;
      case "costs":
        return charts.bars(
          Object.entries(d.by_multiple || {})
            .sort((a, b) => Number(a[0]) - Number(b[0]))
            .map(([k, v]) => ({ label: k === "1" ? "measured" : `${k} times`, value: v, strong: k === "1" })),
          { label: "Result at higher costs" },
        );
      case "regimes":
        return charts.bars(
          ["up", "sideways", "down", "unknown"].filter((k) => d.regimes && d.regimes[k]).map((k) => ({ label: `${k} (${d.regimes[k].trades})`, value: d.regimes[k].pnl_usd })),
          { label: "Result by market, with the number of trades" },
        );
      case "luck":
        return d.final_pct ? charts.fan(d.final_pct, { label: "Final result of the reshuffled orders, % of the start" }) : null;
      case "overfit":
        return d.probability == null ? null : charts.meter(d.probability, 0.1, { label: "Chance the choice was luck, against the 10% line" });
      case "baseline":
        return result.random && result.random.totals.length ? charts.strip(result.random.totals, d.base, d.random_p75, { label: "Random-entry runs as dots, the settings under test as a line" }) : null;
      default:
        return null;
    }
  };

  clear(
    root,
    h(
      "div",
      { class: `lab-banner ${said.robust ? "good" : "bad"}` },
      h("strong", { text: said.title }),
      h("span", { text: `${said.text} Settings under test: ${m.paramsText(baseParams)}.` }),
    ),
    h(
      "div",
      { class: "lab-gates" },
      result.gates.map((gate) => {
        const [label, cls] = STATES[gate.state] || [gate.state, "na"];
        return h(
          "article",
          { class: "lab-panel lab-gate" },
          h("header", null, h("h3", { text: gate.name }), pill(label, cls)),
          h("p", { text: m.gateText(gate, result) }),
          chartFor(gate),
          h("p", { class: "lab-rule", text: `Pass: ${gate.rule}` }),
        );
      }),
    ),
    h(
      "div",
      { class: "lab-actions" },
      h("button", { type: "button", class: "primary", text: "Replay the settings under test", onclick: () => actions.newStudy({ kind: "replay", preset: spec.preset, tuning: spec.tuning, spec }) }),
      baseRun && baseRun.trades_kept ? h("button", { type: "button", text: "Its trades on the chart", onclick: () => actions.openRun(baseRun.id) }) : null,
    ),
    h("p", {
      class: "lab-footnote",
      text: "What these checks cannot see: the AI's own judgement (the rules only are replayed), news risk (no past record is kept), the order book of the past (costs are from the book recorded lately), and venue (prices are Binance futures).",
    }),
  );
  return () => {};
}
