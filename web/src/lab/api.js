// The lab's calls to our own server. Every one but the sign-in carries the lab session; a 401 means
// it ended (time, sign-out, or the wallet taken off the list) and the page asks to sign in again.

const KEY = "halo-lab-session";

export class LabError extends Error {
  constructor(code, limit, status) {
    super(code);
    this.code = code;
    this.limit = limit;
    this.status = status;
  }
}

let session = load();
let onSignedOut = () => {};

function load() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(KEY) || "null");
    if (saved && saved.session && saved.expires_ms > Date.now()) return saved;
  } catch {
    // Storage is blocked: the session lasts for this page only.
  }
  return null;
}

export function current() {
  return session && session.expires_ms > Date.now() ? session : null;
}

export function remember(value) {
  session = value;
  try {
    if (value) sessionStorage.setItem(KEY, JSON.stringify(value));
    else sessionStorage.removeItem(KEY);
  } catch {
    // As above.
  }
}

export function whenSignedOut(callback) {
  onSignedOut = callback;
}

// Also the operations page's (ops/api.js): the same session, other paths.
export async function call(path, { method = "GET", body, auth = true, params } = {}) {
  const query = params ? `?${new URLSearchParams(params)}` : "";
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth) {
    const live = current();
    if (!live) {
      onSignedOut();
      throw new LabError("LAB_SIGN_IN", null, 401);
    }
    headers.Authorization = `Bearer ${live.session}`;
  }
  let response;
  try {
    response = await fetch(`${path}${query}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new LabError("NETWORK", null, 0);
  }
  let data = {};
  try {
    data = await response.json();
  } catch {
    // Reported by status below.
  }
  if (!response.ok || data.ok === false) {
    if (response.status === 401 && auth) {
      remember(null);
      onSignedOut();
    }
    throw new LabError(data.code || `HTTP_${response.status}`, data.limit ?? null, response.status);
  }
  return data;
}

export const lab = {
  start: (eth_address) => call("/lab/api/start", { method: "POST", body: { eth_address }, auth: false }),
  login: (eth_address, signature) => call("/lab/api/login", { method: "POST", body: { eth_address, signature }, auth: false }),
  logout: () => call("/lab/api/logout", { method: "POST" }),
  me: () => call("/lab/api/me"),
  menus: () => call("/lab/api/menus"),
  plan: (spec) => call("/lab/api/plan", { method: "POST", body: { spec } }),
  submit: (spec) => call("/lab/api/studies", { method: "POST", body: { spec } }),
  cancel: (id) => call(`/lab/api/studies/${id}/cancel`, { method: "POST" }),
  studies: () => call("/lab/api/studies", { params: { limit: 100 } }),
  study: (id) => call(`/lab/api/studies/${id}`),
  run: (id) => call(`/lab/api/runs/${id}`),
  trades: (id) => call(`/lab/api/runs/${id}/trades`),
  decisions: (id, from_ms, to_ms) => call(`/lab/api/runs/${id}/decisions`, { params: { from_ms, to_ms } }),
  bars: (length, from_ms, to_ms, symbol) => call("/lab/api/bars", { params: symbol && symbol !== "BTC" ? { length, from_ms, to_ms, symbol } : { length, from_ms, to_ms } }),
  events: (from_ms, to_ms) => call("/lab/api/events", { params: { from_ms, to_ms } }),
  shadow: (book) => call("/lab/api/shadow", book ? { params: { book } } : {}),
};

export function errorText(error) {
  const code = error && error.code;
  const texts = {
    NETWORK: "The server did not answer. Check the connection and try again.",
    LAB_OFF: "The lab is not set up on this server.",
    LAB_DB_UNAVAILABLE: "The market database is not answering. Try again in a minute.",
    LAB_SUBMIT_OFF: "This server can show results but cannot queue studies: its submit role has no password yet.",
    LAB_QUEUE_FULL: "The queue is full. Wait for a study to finish, or cancel one.",
    NOT_FOUND: "There is no such study or run.",
    RATE_LIMITED: "Too many requests at once. Wait a moment.",
    BAD_SPEC: `The study cannot run as set: ${error && error.limit}.`,
  };
  return texts[code] || `Something went wrong (${code || "unknown"}).`;
}
