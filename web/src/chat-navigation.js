// Accept a request to open one dashboard view. Questions about what a chart means and requests
// to place a trade still belong to the conversation, even when they mention a view by name.
const destinations = [
  ["overview", /^(?:overview|dashboard|home|개요|대시보드|홈|메인)$/],
  ["chart", /^(?:(?:btc|bitcoin|price|btc price) )?chart$|^(?:비트코인|btc|가격|시세)?차트$/],
  ["trades", /^(?:trades|trade history|trading history|fills|(?:거래|체결)(?:내역|기록|이력))$/],
  ["insights", /^(?:insights|인사이트|분석)$/],
  ["backtest", /^(?:backtest(?:ing)?|백테스트|백테스팅)$/],
  ["account", /^(?:account|wallet|계정|계좌|지갑)$/],
];

const english = /^(?:(?:can|could|would) you )?(?:please )?(?:show(?: me)?|open|go (?:back )?to|take me (?:back )?to|switch to|bring up) (?:the |my |our )?(.+?)(?: (?:page|view|screen|tab))?(?: please)?$/;
const korean = /^(?:내|제)?(.+?)(?:페이지|화면|탭)?(?:으로|로|을|를|에)?(?:좀)?(?:보여|띄워|열어|이동해|넘어가|돌아가|전환해|가)(?:봐요|봐|다오|주세요|주실래요|주실래|줄래요|줄래|줘요|줘|세요|자)?$/;

export function requestedView(raw) {
  const text = raw.normalize("NFKC").trim().toLowerCase().replace(/[.!?。,！？]+$/u, "").trim()
    .replace(/^(?:클로비|미오|로비)(?:야|아)?[, ]+|^(?:clawbie|clovy|mio|lobi)[, ]+/u, "")
    .replace(/\s+/gu, " ");
  const match = /[가-힣]/u.test(text) ? korean.exec(text.replaceAll(" ", "")) : english.exec(text);
  return match ? destinations.find(([, name]) => name.test(match[1]))?.[0] ?? null : null;
}
