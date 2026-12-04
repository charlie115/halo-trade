// The operations page's calls. Its sign-in is the lab's (the same signature, the same sessions, kept
// under the same key), so a tab signed in to /lab is signed in here, and the other way round.
import { call } from "../lab/api.js";

export { current, remember, whenSignedOut } from "../lab/api.js";

export const ops = {
  start: (eth_address) => call("/ops/api/start", { method: "POST", body: { eth_address }, auth: false }),
  login: (eth_address, signature) => call("/ops/api/login", { method: "POST", body: { eth_address, signature }, auth: false }),
  logout: () => call("/ops/api/logout", { method: "POST" }),
  me: () => call("/ops/api/me"),
  panel: (name) => call(`/ops/api/${name}`),
};

export function errorText(error) {
  const code = error && error.code;
  const texts = {
    NETWORK: "The server did not answer. Check the connection; the page tries again on its next refresh.",
    OPS_OFF: "No operator is set on this server (HALO_LAB_OPERATORS).",
    RATE_LIMITED: "Too many requests at once. The next refresh tries again.",
    CHAIN_UNAVAILABLE: "The chain did not answer.",
  };
  return texts[code] || `Something went wrong (${code || "unknown"}).`;
}
