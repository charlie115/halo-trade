// Calls to our own server. Errors carry a code only.

export class ApiError extends Error {
  constructor(code, limit, extra) {
    super(code);
    this.code = code;
    this.limit = limit;
    this.extra = extra;
  }
}

async function request(path, options) {
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError("NETWORK", null, {});
  }
  let body = {};
  try {
    body = await response.json();
  } catch {
    // A non-JSON failure is still a failure, reported by status below.
  }
  if (!response.ok || body.ok === false) {
    throw new ApiError(body.code || `HTTP_${response.status}`, body.limit ?? null, body);
  }
  return body;
}

export function getConfig() {
  return request("/onboard/config");
}

// Hourly candles from the server's usual source are the plain address; the rest name themselves.
export function getCandles(interval = "1h", source = "") {
  const query = [interval === "1h" ? "" : `interval=${interval}`, source ? `source=${source}` : ""].filter(Boolean).join("&");
  return request(query ? `/onboard/candles?${query}` : "/onboard/candles");
}

function post(path, payload) {
  return request(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// A rules-only replay of a preset with these settings on past prices. Public: it names no wallet.
export function postBacktest(payload) {
  return post("/onboard/backtest", payload);
}

// A strategy anyone can read (/strategies/<id>), and putting one up with the wallet's sign-in.
export function getStrategy(id) {
  return request(`/strategies/${encodeURIComponent(id)}/about.json`);
}

export function publishStrategy(payload) {
  return post("/strategies/publish", payload);
}

// One message to the studio: what to change in a draft strategy, in the person's own words.
export function studioSay(payload) {
  return post("/strategies/studio", payload);
}

// The agent's voice module calls a few endpoints by name: a GET without a body, a POST with one.
export function call(path, payload) {
  // Character lists and tour indexes keep their URLs when a name or recording changes.
  return payload === undefined ? request(path, { cache: "no-cache" }) : post(path, payload);
}

export const api = {
  // `preset` and `tuning` go with `resume` only: JSON drops them when undefined, and the server refuses them elsewhere.
  start: (eth_address, action, preset, tuning) => post("/onboard/start", { eth_address, action, preset, tuning }),
  verify: (eth_address, signature) => post("/onboard/verify", { eth_address, signature }),
  status: (eth_address, session) => post("/onboard/status", { eth_address, session }),
  complete: (eth_address, session) => post("/onboard/complete", { eth_address, session }),
  pause: (eth_address, signature) => post("/onboard/pause", { eth_address, signature }),
  resume: (eth_address, signature, preset, tuning) => post("/onboard/resume", { eth_address, signature, preset, tuning }),
  revoke: (eth_address, signature) => post("/onboard/revoke", { eth_address, signature }),
  agent: (eth_address, session) => post("/onboard/agent", { eth_address, session }),
  agentClose: (eth_address, session) => post("/onboard/agent/close", { eth_address, session }),
  telegramLink: (eth_address, signature) => post("/onboard/telegram/link", { eth_address, signature }),
  telegramUnlink: (eth_address, session) => post("/onboard/telegram/unlink", { eth_address, session }),
  chat: (eth_address, session, text) => post("/onboard/chat", { eth_address, session, text }),
  // The same chat with the agent's voice: `voice` is { character, lang, speak } from agent-voice.js.
  voiceChat: (eth_address, session, text, voice) => post("/onboard/voice/chat", { eth_address, session, text, ...voice }),
  chatHistory: (eth_address, session) => post("/onboard/chat/history", { eth_address, session }),
  receipts: (eth_address, session, from_seq, to_seq) => post("/onboard/receipts", { eth_address, session, from_seq, to_seq }),
  // Opens the account's record to anyone with its address (/record/<address>), or closes it again.
  recordPublish: (eth_address, session, isPublic) => post("/onboard/record/publish", { eth_address, session, public: isPublic }),
};
