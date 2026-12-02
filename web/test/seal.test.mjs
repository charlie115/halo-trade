import assert from "node:assert/strict";
import test from "node:test";

import { sealBytes, sealPath } from "../src/seal.js";

const HASH = "99cbbfa94d7480ca2d8c1f8d540af1f1c6f9980dd6071303dcbd4d0b38e67ed2";

test("a seal reads the fingerprint's 32 bytes, with or without 0x, and nothing else", () => {
  const bytes = sealBytes(HASH);
  assert.equal(bytes.length, 32);
  assert.equal(bytes[0], 0x99);
  assert.equal(bytes[31], 0xd2);
  assert.deepEqual(sealBytes(`0x${HASH.toUpperCase()}`), bytes);
  for (const wrong of [null, "", "abc", `${HASH}00`, HASH.replace("9", "g"), 42]) {
    assert.equal(sealBytes(wrong), null, String(wrong));
  }
});

test("the same fingerprint draws the same ring, and a changed byte changes it", () => {
  const path = sealPath(sealBytes(HASH));
  assert.equal(path, sealPath(sealBytes(HASH)));
  assert.equal((path.match(/M/g) || []).length, 32); // one tick per byte
  const other = `${HASH.slice(0, 10)}00${HASH.slice(12)}`;
  assert.notEqual(sealPath(sealBytes(other)), path);
  // The first tick points straight up, and a larger byte draws a longer tick.
  const [, x1, y1, x2, y2] = /^M(-?[\d.]+) (-?[\d.]+)L(-?[\d.]+) (-?[\d.]+)/.exec(path).map(Number);
  assert.ok(Math.abs(x1) < 0.01 && Math.abs(x2) < 0.01 && y2 < y1 && y1 < 0);
  const tickLength = (bytes) => Math.abs(Number(/L-?[\d.]+ (-?[\d.]+)/.exec(sealPath(bytes))[1]));
  assert.ok(tickLength([255, ...sealBytes(HASH).slice(1)]) > tickLength([0, ...sealBytes(HASH).slice(1)]));
});
