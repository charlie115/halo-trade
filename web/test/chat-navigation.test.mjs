import test from "node:test";
import assert from "node:assert/strict";
import { requestedView } from "../src/chat-navigation.js";

test("explicit spoken or typed dashboard destinations in either language", () => {
  for (const [text, view] of [
    ["클로비야, 차트 좀 보여줘.", "chart"], ["거래 내역으로 가줘", "trades"],
    ["체결 내역을 보여 주세요!", "trades"], ["백테스트 열어봐", "backtest"],
    ["대시보드로 돌아가 줘", "overview"], ["내 계정 화면으로 이동해줘", "account"],
    ["Show me the BTC price chart.", "chart"], ["Could you open my trade history please?", "trades"],
    ["Take me back to the insights tab", "insights"], ["show me the overview", "overview"],
  ]) assert.equal(requestedView(text), view, text);
  for (const text of [
    "차트가 뭐야?", "차트 보여주지 마", "왜 내 거래가 끝났어?", "차트에서 롱 열어줘",
    "Don't open the chart", "How do I open the chart?", "open a long", "open https://example.org",
    "show the chart and sell", "run my backtest", "show my account balance",
  ]) assert.equal(requestedView(text), null, text);
});
