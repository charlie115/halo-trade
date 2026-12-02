import test from "node:test";
import assert from "node:assert/strict";
import { browserLangs, startLang } from "../src/lang.js";

test("the owner's choice in this browser wins over the browser's languages", () => {
  assert.equal(startLang("en", ["ko-KR", "ko"]), "en");
  assert.equal(startLang("ko", ["en-US"]), "ko");
});

test("with no choice, the first preferred language the agent has", () => {
  assert.equal(startLang(null, ["ko-KR", "en-US"]), "ko");
  assert.equal(startLang(null, ["ja-JP", "ko", "en"]), "ko");
  assert.equal(startLang(null, ["fr-FR", "en-GB", "ko"]), "en");
  assert.equal(startLang(null, ["KO_kr"]), "ko");
});

test("English when the browser prefers nothing the agent has, or says nothing", () => {
  assert.equal(startLang(null, ["ja-JP", "zh-CN"]), "en");
  assert.equal(startLang(null, []), "en");
  assert.equal(startLang(null, undefined), "en");
  assert.equal(startLang("fr", ["de-DE"]), "en"); // an unknown stored value is no choice
});

test("the browser's languages, most preferred first", () => {
  assert.deepEqual(browserLangs({ languages: ["ko-KR", "en-US"], language: "ko-KR" }), ["ko-KR", "en-US"]);
  assert.deepEqual(browserLangs({ languages: [], language: "ko" }), ["ko"]);
  assert.deepEqual(browserLangs({}), []);
  assert.deepEqual(browserLangs(null), []);
});
