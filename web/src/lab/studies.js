// The list of studies, and one study: its header, then its views by kind (replay, sweep,
// robustness) and the runs it is made of, where two can be picked for a comparison.

import { lab, errorText } from "./api.js";
import { clear, h, pill } from "./dom.js";
import * as m from "./model.js";
import { mountReplay } from "./replay.js";
import { mountRobust } from "./robust.js";
import { mountSweep } from "./sweep.js";

const KIND_NAMES = { replay: "Replay", sweep: "Sweep", robustness: "Robustness" };
const STATUS = { queued: "queued", running: "running", done: "done", failed: "failed", cancel: "stopping", cancelled: "cancelled" };
const ROLE_NAMES = { candidate: "grid point", base: "under test", offset: "timing shift", costs: "higher costs", random: "random entries", replay: "replay" };
const REFRESH_MS = 5000;
const STALE_WORKER_S = 120;

function statusCell(study) {
  const label = STATUS[study.status] || study.status;
  const cls = { done: "pass", failed: "fail", running: "run", queued: "na", cancel: "na", cancelled: "na" }[study.status];
  if (study.status !== "running") return pill(label, cls);
  const p = study.progress || {};
  return h("span", { class: "lab-progress" }, pill(label, cls), h("progress", { max: p.total || 1, value: p.done || 0, "aria-label": `${p.done || 0} of ${p.total || "?"} runs` }), h("span", { class: "mono", text: p.total ? `${p.done}/${p.total}` : "" }));
}

function outcome(study) {
  if (study.status !== "done") return study.status === "failed" ? h("span", { class: "loss", text: "see the error" }) : "";
  if (study.kind === "robustness" && study.verdict) {
    const v = study.verdict;
    return v.robust ? h("span", { class: "gain", text: "robust" }) : h("span", { text: `${v.failed} of ${v.passed + v.failed} checks fail` });
  }
  if (study.kind === "replay" && study.net_usd != null) return h("span", { class: `mono ${m.tone(study.net_usd)}`, text: `${m.signed(study.net_usd)} USDC` });
  if (study.kind === "sweep" && study.best_total != null) return h("span", { class: "mono", text: `best ${m.signed(study.best_total)} USDC` });
  return "";
}

function workerLine(workers, studies) {
  const waiting = studies.filter((s) => s.status === "queued").length;
  if (!workers.length) return h("p", { class: "lab-warn", text: `No lab worker has reported yet. ${waiting ? `${waiting} studies wait in the queue until one runs.` : "Studies wait in the queue until one runs."}` });
  return workers.map((w) => {
    const stale = w.age_s > STALE_WORKER_S;
    const doing = w.study_id && !stale ? `working on study ${w.study_id}${w.detail && w.detail.total ? ` (${w.detail.done} of ${w.detail.total} runs)` : ""}` : "idle";
    return h("p", { class: stale ? "lab-warn" : "lab-note", text: `Worker ${w.name}: ${stale ? `last seen ${m.duration(w.age_s)} ago` : doing}. ${waiting} queued.` });
  });
}

export function mountStudies(root, go) {
  let timer = null;
  let destroyed = false;
  const status = h("div", { class: "lab-worker", "aria-live": "polite" });
  const body = h("tbody");
  const error = h("p", { class: "lab-error", role: "alert", hidden: true });
  clear(
    root,
    h("div", { class: "lab-head" }, h("h1", { text: "Studies" }), h("button", { type: "button", class: "primary", text: "New study", onclick: () => go("#/new") })),
    status,
    error,
    h(
      "div",
      { class: "lab-panel lab-tablewrap" },
      h(
        "table",
        { class: "lab-list" },
        h("thead", null, h("tr", null, ["#", "Name", "Status", "Outcome", "Kind", "Period", "Data", "Queued", ""].map((t) => h("th", { text: t })))),
        body,
      ),
    ),
  );

  async function load() {
    try {
      const data = await lab.studies();
      if (destroyed) return;
      error.hidden = true;
      clear(status, workerLine(data.workers, data.studies));
      clear(
        body,
        data.studies.length
          ? data.studies.map((st) => {
              const open = () => go(`#/study/${st.id}`);
              return h(
                "tr",
                { tabindex: 0, onclick: open, onkeydown: (e) => e.key === "Enter" && open() },
                h("td", { class: "mono", text: String(st.id) }),
                h("td", null, h("span", { text: st.name }), st.error ? h("small", { class: "lab-err-line", text: st.error }) : null),
                h("td", null, statusCell(st)),
                h("td", null, outcome(st)),
                h("td", { text: `${KIND_NAMES[st.kind] || st.kind}, ${m.subjectName(st.preset, st.rule, st.symbol)}` }),
                h("td", { class: "mono", text: st.start_ms ? `${m.utcDay(st.start_ms)} to ${m.utcDay(st.end_ms)}` : "" }),
                h("td", { class: "mono", title: st.engine ? `engine ${st.engine}` : null, text: st.data_version || "" }),
                h("td", { class: "mono", text: m.utcMinute(st.created_ms) }),
                h(
                  "td",
                  null,
                  ["queued", "running"].includes(st.status)
                    ? h("button", {
                        type: "button",
                        class: "lab-small",
                        text: "Cancel",
                        onclick: async (event) => {
                          event.stopPropagation();
                          try {
                            await lab.cancel(st.id);
                          } catch (err) {
                            error.textContent = errorText(err);
                            error.hidden = false;
                          }
                          load();
                        },
                      })
                    : null,
                ),
              );
            })
          : h("tr", null, h("td", { colspan: 9, class: "lab-empty" }, "No studies yet. ", h("a", { href: "#/new", text: "Make the first one" }), ": a replay of a preset over the last 30 days takes under a minute.")),
      );
    } catch (err) {
      if (destroyed) return;
      error.textContent = errorText(err);
      error.hidden = false;
    }
  }
  load();
  timer = setInterval(() => document.visibilityState === "visible" && load(), REFRESH_MS);
  return () => {
    destroyed = true;
    clearInterval(timer);
  };
}

// ---------------------------------------------------------------------- one study
export function mountStudy(root, id, tab, go, actions) {
  let destroyed = false;
  let unmount = () => {};
  let timer = null;
  clear(root, h("p", { class: "lab-note", text: "Loading the study." }));

  async function load() {
    let study;
    try {
      study = (await lab.study(id)).study;
    } catch (error) {
      if (!destroyed) clear(root, h("p", { class: "lab-error", role: "alert", text: errorText(error) }));
      return;
    }
    if (destroyed) return;
    show(study);
    if (["queued", "running", "cancel"].includes(study.status)) timer = setTimeout(load, REFRESH_MS);
  }

  function show(study) {
    unmount();
    const spec = study.spec;
    const tabs = study.status !== "done" ? [] : study.kind === "replay" ? ["replay", "runs"] : study.kind === "sweep" ? ["sweep", "runs"] : ["robust", "sweep", "runs"];
    const current = tabs.includes(tab) ? tab : tabs[0];
    const names = { replay: "Replay", sweep: "Sweep", robust: "Robustness", runs: "Runs" };
    const view = h("div", { class: "lab-view" });

    clear(
      root,
      h(
        "div",
        { class: "lab-study" },
        h("p", { class: "lab-crumb" }, h("a", { href: "#/", text: "Studies" }), ` / ${study.id}`),
        h("div", { class: "lab-head" }, h("h1", { text: study.name }), statusCell(study)),
        h("p", { class: "lab-meta", text: m.studySentence(KIND_NAMES[study.kind], spec) }),
        h("p", { class: "lab-meta mono", text: [study.data_version && `data ${study.data_version}`, study.engine && `engine ${study.engine}`, study.result && study.result.seconds != null && `${m.duration(study.result.seconds)} to run`].filter(Boolean).join("   ") }),
        study.error ? h("p", { class: "lab-error", role: "alert", text: `It failed: ${study.error}` }) : null,
        study.status === "queued" || study.status === "running"
          ? h("div", { class: "lab-actions" }, h("button", { type: "button", class: "danger", text: "Cancel this study", onclick: async () => {
              await lab.cancel(study.id).catch(() => {});
              clearTimeout(timer);
              load();
            } }))
          : null,
        tabs.length > 1
          ? h(
              "div",
              { class: "lab-tabs", role: "tablist" },
              tabs.map((t) => h("a", { role: "tab", href: `#/study/${study.id}/${t}`, "aria-selected": String(t === current), text: names[t] })),
            )
          : null,
        view,
      ),
    );
    if (study.status !== "done") {
      const p = study.progress || {};
      clear(view, h("p", { class: "lab-note", text: study.status === "running" ? `Running: ${p.done || 0} of ${p.total || "?"} runs (${p.phase || "starting"}). This page updates by itself.` : `Waiting for the worker. This page updates by itself.` }));
      unmount = () => {};
      return;
    }
    if (current === "replay") {
      const run = study.runs.find((r) => r.logged) || study.runs[0];
      unmount = () => {};
      lab.run(run.id).then((r) => {
        if (!destroyed) unmount = mountReplay(view, r.run);
      }, (error) => clear(view, h("p", { class: "lab-error", text: errorText(error) })));
    } else if (current === "sweep") unmount = mountSweep(view, study, actions);
    else if (current === "robust") unmount = mountRobust(view, study, actions);
    else unmount = mountRuns(view, study, go, actions);
  }

  load();
  return () => {
    destroyed = true;
    clearTimeout(timer);
    unmount();
  };
}

function mountRuns(root, study, go, actions) {
  const picked = actions.compareSelection();
  const bar = h("div", { class: "lab-compare-bar", "aria-live": "polite" });
  const keys = Object.keys(study.spec.grid || {});
  const groups = {};
  for (const r of study.runs) (groups[r.role] = groups[r.role] || []).push(r);

  function renderBar() {
    const [a, b] = picked;
    clear(
      bar,
      h("span", { text: a ? `A: run ${a}` : "Pick two runs to compare." }),
      b ? h("span", { text: `B: run ${b}` }) : null,
      a && b ? h("button", { type: "button", class: "primary", text: "Compare", onclick: () => actions.compare(a, b) }) : null,
      a ? h("button", { type: "button", text: "Clear", onclick: () => {
        picked.length = 0;
        actions.compareSelection(picked);
        renderBar();
        renderTable();
      } }) : null,
    );
  }

  const table = h("div", { class: "lab-panel lab-tablewrap" });
  function renderTable() {
    clear(
      table,
      h(
        "table",
        { class: "lab-list" },
        h("thead", null, h("tr", null, ["Run", "Role", "Settings", "Result", "Trades", "Worst month", "Time", ""].map((t, i) => h("th", { class: i === 3 || i === 4 || i === 6 ? "r" : null, text: t })))),
        h(
          "tbody",
          null,
          Object.entries(groups).flatMap(([role, list]) =>
            list.map((r) => {
              const on = picked.includes(r.id);
              const settings = r.role === "candidate" ? m.paramsText(Object.fromEntries(keys.map((k) => [k, m.getPath(r.tuning, k)]))) : m.runLabel(r.label);
              return h(
                "tr",
                null,
                h("td", { class: "mono", text: String(r.id) }),
                h("td", { text: ROLE_NAMES[role] || role }),
                h("td", { text: settings }),
                h("td", { class: `r mono ${m.tone(r.summary.net_usd)}`, text: m.signed(r.summary.net_usd) }),
                h("td", { class: "r mono", text: String(r.summary.trades) }),
                h("td", { class: "mono", text: `${m.MINUS}${m.fixed(r.summary.max_drawdown_pct, 1)}%` }),
                h("td", { class: "r mono", text: r.seconds > 0 ? `${r.seconds.toFixed(1)} s` : "reused" }),
                h(
                  "td",
                  { class: "lab-row-actions" },
                  r.trades_kept ? h("button", { type: "button", class: "lab-small", text: r.logged ? "Replay" : "Trades", onclick: () => actions.openRun(r.id) }) : null,
                  h("button", {
                    type: "button",
                    class: "lab-small",
                    "aria-pressed": String(on),
                    text: on ? "Picked" : "Compare",
                    onclick: () => {
                      const at = picked.indexOf(r.id);
                      if (at >= 0) picked.splice(at, 1);
                      else {
                        if (picked.length >= 2) picked.shift();
                        picked.push(r.id);
                      }
                      actions.compareSelection(picked);
                      renderBar();
                      renderTable();
                    },
                  }),
                ),
              );
            }),
          ),
        ),
      ),
    );
  }
  clear(root, bar, table, h("p", { class: "lab-note", text: "A reused run took no time: the same engine, data and settings had run before, so its result was copied." }));
  renderBar();
  renderTable();
  return () => {};
}

export function mountRun(root, id) {
  let unmount = () => {};
  let destroyed = false;
  clear(root, h("p", { class: "lab-note", text: "Loading the run." }));
  lab.run(id).then(
    ({ run }) => {
      if (destroyed) return;
      const view = h("div", { class: "lab-view" });
      clear(
        root,
        h("p", { class: "lab-crumb" }, h("a", { href: "#/", text: "Studies" }), " / ", h("a", { href: `#/study/${run.study_id}/runs`, text: String(run.study_id) }), ` / run ${run.id}`),
        h("div", { class: "lab-head" }, h("h1", { text: `${run.study_name}: ${ROLE_NAMES[run.role] || run.role}${run.label && run.label !== run.role ? `, ${m.runLabel(run.label)}` : ""}` })),
        h("p", { class: "lab-meta", text: `${m.subjectName(run.preset, (run.options && run.options.rule) || run.rule, run.symbol)}, ${m.periodText(run.from_ms, run.to_ms)}.` }),
        view,
      );
      unmount = mountReplay(view, run);
    },
    (error) => clear(root, h("p", { class: "lab-error", role: "alert", text: errorText(error) })),
  );
  return () => {
    destroyed = true;
    unmount();
  };
}
