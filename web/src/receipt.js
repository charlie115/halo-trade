// Checks a decision receipt the way anyone could: the fingerprints are worked out here, in the
// browser, from the exact record, and the transaction is read from Injective, not from our server.
// What a receipt is and how the server makes it: src/halo_trade/receipts.py.

export const PREFIX = "halo:r1:";

export async function sha256Hex(text, subtle = globalThis.crypto.subtle) {
  const digest = await subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

const HASH = /^[0-9A-Fa-f]{64}$/;

/**
 * Reads one transaction from Injective: `{ memo, code, height, at_ms, messages }`, or null when it is
 * not there. The explorer's API keeps every transaction; a public node keeps only about the last day
 * (100,000 blocks), but has a new one a few seconds before the explorer does. So the explorer first,
 * the node second. Throws when neither can be read, so the page can say "try again".
 */
export function txReader({ explorer, rest, fetch: get = (...args) => globalThis.fetch(...args) }) {
  const read = async (url) => {
    const response = await get(url, { headers: { Accept: "application/json" } });
    return { status: response.status, body: response.ok ? await response.json() : null };
  };
  return async (hash) => {
    if (!HASH.test(hash)) return null;
    let explorerSaysMissing = false;
    if (explorer) {
      try {
        const { status, body } = await read(`${explorer}/txs/${hash}`);
        const data = body && body.data;
        if (data && data.hash) {
          return {
            memo: data.memo || "",
            code: Number(data.code || 0),
            height: Number(data.block_number) || null,
            at_ms: Number(data.block_unix_timestamp) || null,
            messages: JSON.stringify(data.messages || []),
          };
        }
        explorerSaysMissing = status === 404;
      } catch {
        // Unreachable: the node may still have it.
      }
    }
    const { status, body } = await read(`${rest}/cosmos/tx/v1beta1/txs/${hash}`);
    if (body) {
      const tx = body.tx && body.tx.body ? body.tx.body : {};
      const response = body.tx_response || {};
      return {
        memo: tx.memo || "",
        code: Number(response.code || 0),
        height: Number(response.height) || null,
        at_ms: response.timestamp ? Date.parse(response.timestamp) : null,
        messages: JSON.stringify(tx.messages || []),
      };
    }
    if (status === 404 && (explorerSaysMissing || !explorer)) return null;
    throw new Error(`transaction unreadable: ${status}`);
  };
}

// What the page says. Short and plain first; the exact reason is kept for the details.
const CHANGED = "This record was changed after it was saved.";
const MISMATCH = "Injective does not match this record.";
const broken = (headline, detail) => ({ state: "broken", headline, detail });

/**
 * receipt: `{ seq, hash, sealed: { tx_hash, seq } | null }` as the agent view sends it.
 * readChain(from, to): the receipts in that range, `[{ seq, prev, hash, body }]`, oldest first.
 * readTx(hash): what `txReader` returns.
 * Returns `{ state: "sealed", record, tx }`, `{ state: "fixed", record }` (not on Injective yet),
 * `{ state: "broken", headline, detail }` or `{ state: "unread", headline }`.
 */
export async function checkReceipt(receipt, { readChain, readTx, prefix = PREFIX, subtle } = {}) {
  const to = receipt.sealed ? receipt.sealed.seq : receipt.seq;
  let rows;
  try {
    rows = await readChain(receipt.seq, to);
  } catch {
    return { state: "unread", headline: "Couldn't check it right now. Try again in a minute." };
  }
  if (!Array.isArray(rows) || !rows.length || rows[0].seq !== receipt.seq || rows[rows.length - 1].seq !== to) {
    return broken(CHANGED, "Part of the record is missing.");
  }
  // Every record matches its own fingerprint, names the one before it, and none is missing.
  let previous = null;
  for (const [index, row] of rows.entries()) {
    const computed = await sha256Hex(row.body, subtle);
    if (computed !== row.hash) return broken(CHANGED, `Entry ${row.seq} has been edited.`);
    let parsed;
    try {
      parsed = JSON.parse(row.body);
    } catch {
      return broken(CHANGED, `Entry ${row.seq} cannot be read.`);
    }
    if (parsed.seq !== row.seq || parsed.prev !== row.prev || (index && row.seq !== rows[index - 1].seq + 1)) {
      return broken(CHANGED, `Entry ${row.seq} is out of order.`);
    }
    if (previous !== null && row.prev !== previous) return broken(CHANGED, `Entry ${row.seq} does not follow the one before it.`);
    previous = computed;
  }
  if (rows[0].hash !== receipt.hash) return broken(CHANGED, "It differs from the decision this page showed.");
  const record = JSON.parse(rows[0].body);
  if (!receipt.sealed) return { state: "fixed", record, mine: receipt.hash };

  // Injective's own copy of the newest fingerprint: the memo of a transaction for this account.
  let tx;
  try {
    tx = await readTx(receipt.sealed.tx_hash);
  } catch {
    return { state: "unread", headline: "Couldn't reach Injective right now. Try again in a minute." };
  }
  if (!tx) return broken(MISMATCH, "The transaction that should lock it is not on Injective.");
  if (tx.code !== 0) return broken(MISMATCH, "The transaction that should lock it failed on Injective.");
  if (tx.memo !== prefix + previous) return broken(MISMATCH, "Injective has a different version locked.");
  if (record.subaccount && !String(tx.messages || "").toLowerCase().includes(String(record.subaccount).toLowerCase())) {
    return broken(MISMATCH, "That transaction belongs to another account.");
  }
  // `mine` is this record's fingerprint; `held` the one on Injective, reached through `later` newer records.
  return { state: "sealed", record, tx, mine: receipt.hash, held: previous, later: rows.length - 1 };
}
