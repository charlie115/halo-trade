// Building the page from data. Text always goes in as text, never as markup, and nothing gets a
// style attribute: the page's CSP forbids inline styles, so geometry is drawn on canvas or in SVG.

export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
      else if (key === "dataset") Object.assign(el.dataset, value);
      else if (value === true) el.setAttribute(key, "");
      else el.setAttribute(key, String(value));
    }
  }
  append(el, children);
  return el;
}

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

const SVG = "http://www.w3.org/2000/svg";

export function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs || {})) if (value !== undefined && value !== null) el.setAttribute(key, String(value));
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

export function clear(el, ...children) {
  el.replaceChildren();
  append(el, children);
  return el;
}

export function rows(pairs, cls = "lab-kv") {
  return h("dl", { class: cls }, pairs.map(([k, v, tone]) => h("div", null, h("dt", { text: k }), h("dd", { class: tone || null, text: v }))));
}

export function pill(text, cls) {
  return h("span", { class: `lab-pill ${cls || ""}`.trim(), text });
}

export function note(text, cls = "lab-note") {
  return h("p", { class: cls, text });
}
