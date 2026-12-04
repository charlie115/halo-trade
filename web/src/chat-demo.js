// Scripted answers for the example account at /demo. No model and no server call: the page answers
// from the made-up data it already shows, in English or Korean by what the visitor types.
// Like an owner's agent with HALO_CHAT_ACTS, it acts on what it is told, at once: it opens and closes
// a position at the price on screen, stops and starts, changes its settings and keeps a rule for its
// trading. All of it happens in the example only; nothing is sent anywhere.

import { applyChoice, edited, fieldsFor, stable } from "./tune.js";

const HANGUL = /[ㄱ-힝]/;
const SIDES = { long: "롱", short: "숏" };

const usd = (value) => Math.abs(Number(value)).toFixed(2);
const signed = (value) => `${Number(value) < 0 ? "−" : "+"}${usd(value)}`;
const price = (value) => Number(value).toLocaleString("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const percent = (fraction) => `${Number((Number(fraction) * 100).toFixed(2))}%`;
const clock = (ms) => new Date(ms).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
const day = (ms, korean) => new Date(ms).toLocaleDateString(korean ? "ko-KR" : "en-GB", korean ? { month: "long", day: "numeric" } : { day: "numeric", month: "short" });

const label = (field) => (field.options.find((option) => option.value === field.value) || { label: String(field.value) }).label;

/** Every setting in one line, in the shape the dashboard's Settings list reads. */
export function settingsLine(spec, tuning) {
  return fieldsFor(spec, tuning).map((field) => `${field.label}: ${label(field)}`).join("; ");
}

/** The menu entry one step below (-1) or above (+1) the current one, or null at the end of the menu. */
function step(menu, current, direction) {
  const sorted = [...(menu || [])].sort((a, b) => Number(a) - Number(b));
  const index = sorted.findIndex((item) => String(item) === String(current));
  const next = index === -1 ? undefined : sorted[index + direction];
  return next === undefined ? null : String(next);
}

// A request for a change, the rows it sets, and what the agent says about it.
const CHANGES = [
  {
    match: /\bsafer?\b|less risk|(?:lower|reduce|cut)(?: the| my)? risk|conservative|cautious|안전|보수적|(?:위험|리스크).*(?:낮|줄)/i,
    rows: (spec, tuning) => [
      ["risk.per_trade", step(spec.options.risk.per_trade, tuning.risk.per_trade, -1)],
      ["risk.leverage", "1"],
      ["checks.funding", "5"],
    ],
    en: "Here is a safer version: less risk on each trade, no leverage, and no entries while funding is crowded.",
    ko: "더 안전한 설정입니다. 거래당 위험을 낮추고, 레버리지를 쓰지 않고, 펀딩이 한쪽으로 쏠렸을 때는 진입하지 않습니다.",
  },
  {
    match: /aggressive|more active|more trades|trade more|bolder|more risk|공격적|적극적|더 자주 거래|(?:위험|리스크).*(?:높|올)/i,
    rows: (spec, tuning) => [
      ["risk.per_trade", step(spec.options.risk.per_trade, tuning.risk.per_trade, 1)],
      ["checks.higher_timeframe", "off"],
    ],
    en: "Here is a more active version: more risk on each trade, and entries are allowed against the 4h trend.",
    ko: "더 적극적인 설정입니다. 거래당 위험을 올리고, 4시간 추세와 반대 방향 진입도 허용합니다.",
  },
  {
    match: /both (?:ways|directions|sides)|long and short|양방향/i,
    rows: () => [["direction", "both"]],
    en: "This lets me trade both ways again.",
    ko: "롱과 숏을 모두 거래하도록 되돌립니다.",
  },
  {
    match: /long[- ]only|only (?:go )?long|롱만|롱 ?온리|매수만/i,
    rows: () => [["direction", "long"]],
    en: "This keeps me to longs only. I'll sit out when the trend points down.",
    ko: "롱만 거래하도록 바꿉니다. 추세가 아래를 가리키면 쉬어 갑니다.",
  },
  {
    match: /short[- ]only|only (?:go )?short|숏만|숏 ?온리|매도만/i,
    rows: () => [["direction", "short"]],
    en: "This keeps me to shorts only. I'll sit out when the trend points up.",
    ko: "숏만 거래하도록 바꿉니다. 추세가 위를 가리키면 쉬어 갑니다.",
  },
  {
    match: /tight(?:er|en)?.*stop|(?:closer|smaller) stop|손절.*(?:좁|짧|타이트|가깝)/i,
    rows: (spec, tuning) => [["stop_atr", step(spec.options.stop_atr, tuning.stop_atr, -1)]],
    en: "This moves the stop closer to the entry. A trade is cut sooner, and is stopped out more often.",
    ko: "손절을 진입가에 더 가깝게 둡니다. 손실은 빨리 끊기지만 손절에 더 자주 걸립니다.",
  },
  {
    match: /wid(?:er|en).*stop|(?:looser|bigger) stop|손절.*(?:넓|길|멀)/i,
    rows: (spec, tuning) => [["stop_atr", step(spec.options.stop_atr, tuning.stop_atr, 1)]],
    en: "This gives each trade more room before the stop. The position is sized smaller, so the risk stays the same.",
    ko: "손절까지 여유를 더 둡니다. 그만큼 수량을 줄이므로 거래당 위험은 같습니다.",
  },
  {
    match: /every hour|hourly|once an hour|1 ?시간마다|한 ?시간마다|매시간/i,
    rows: () => [["interval_s", "3600"]],
    en: "I'll check the market once an hour.",
    ko: "한 시간마다 시장을 확인하도록 바꿉니다.",
  },
  {
    match: /every 15|15 ?min|15 ?분/i,
    rows: () => [["interval_s", "900"]],
    en: "I'll check the market every 15 minutes.",
    ko: "15분마다 시장을 확인하도록 바꿉니다.",
  },
  {
    match: /every 30|30 ?min|30 ?분/i,
    rows: () => [["interval_s", "1800"]],
    en: "I'll check the market every 30 minutes.",
    ko: "30분마다 시장을 확인하도록 바꿉니다.",
  },
  {
    match: /(?:4|four) hours|4 ?시간/i,
    rows: () => [["interval_s", "14400"]],
    en: "I'll check the market every 4 hours.",
    ko: "4시간마다 시장을 확인하도록 바꿉니다.",
  },
  {
    match: /less often|check less|덜 자주|가끔/i,
    rows: (spec, tuning) => [["interval_s", step(spec.options.interval_s, tuning.interval_s, 1)]],
    en: "I'll check the market less often.",
    ko: "시장을 덜 자주 확인하도록 바꿉니다.",
  },
  {
    match: /more often|check more|더 자주/i,
    rows: (spec, tuning) => [["interval_s", step(spec.options.interval_s, tuning.interval_s, -1)]],
    en: "I'll check the market more often.",
    ko: "시장을 더 자주 확인하도록 바꿉니다.",
  },
  {
    match: /no leverage|without leverage|\b1x\b|leverage (?:to |of )?1\b|레버리지.*(?:없|1배|낮)/i,
    rows: () => [["risk.leverage", "1"]],
    en: "This turns leverage off.",
    ko: "레버리지를 쓰지 않도록 바꿉니다.",
  },
  {
    match: /\b2x\b|leverage (?:to |of )?2\b|레버리지.*2배/i,
    rows: () => [["risk.leverage", "2"]],
    en: "This allows leverage up to 2×.",
    ko: "레버리지를 최대 2배까지 허용합니다.",
  },
];

// What the visitor tells the example's agent to do. Checked in this order: a question, money, a rule,
// a change of settings, then the orders.
const MOVE_FUNDS = /withdraw|send (?:my |the )?(?:funds|money|usdc)|transfer|출금|송금|이체/i;
const RULE = /(?:\buntil\b|\bbefore\b|\btill\b|ahead of|for (?:the )?(?:next|rest)|today|까지|전(?:엔|에는|까지)|동안|오늘은)[^]*?(?:sit out|hold off|stay out|no new|don'?t (?:trade|enter|open)|wait|쉬|관망|들어가지 ?마|진입하지 ?마|거래하지 ?마|기다려)|(?:sit out|hold off|stay out|no new (?:trades|entries)|쉬어|관망해)[^]*?(?:\buntil\b|\bbefore\b|till|까지|전(?:엔|에는|까지)?|동안)/i;
const CLOSE = /\bclose (?:it|the|my|this|that|position|out)\b|^close[.!]?$|^청산[.!]?$|\bexit (?:it|now|the|my)\b|\bflatten\b|청산해|청산 ?ㄱ|닫아|정리해|포지션 ?(?:종료|정리)해|익절해|손절해/i;
const OPEN_LONG = /\b(?:go|open|enter|buy|get)\b[^.?!]*\blong\b|\blong now\b|롱[^.?!]*(?:잡|진입|들어가|열어|쳐|가자|ㄱ)|매수해|사 ?줘/i;
const OPEN_SHORT = /\b(?:go|open|enter|sell|get)\b[^.?!]*\bshort\b|\bshort now\b|숏[^.?!]*(?:잡|진입|들어가|열어|쳐|가자|ㄱ)|매도해|팔아/i;
const STOP = /\bstop (?:the agent|trading|yourself|it|now)\b|^stop[.!]?$|^pause\b|멈춰|중지해|정지해|그만해/i;
const START = /^(?:start|resume|restart)\b|\b(?:start|resume) (?:again|trading|yourself|the agent)\b|다시 (?:시작|돌려|켜)|재개해|시작해|켜 ?줘/i;

// "Why did you close the last trade?" names an order and is still a question.
const ASKS_WHY = /\bwhy\b|왜|이유/i;

const DID = {
  en: { hold: "I held", entered: "I opened a position", closed: "I closed the position", rejected: "I wanted a trade and the rules refused it" },
  ko: { hold: "유지하기로 했습니다", entered: "포지션을 열었습니다", closed: "포지션을 닫았습니다", rejected: "거래를 원했지만 규칙이 막았습니다" },
};
const ENDED = {
  en: { stop: "hit its stop", take_profit: "reached its target", close: "I closed early" },
  ko: { stop: "손절가에 닿아", take_profit: "목표가에 닿아", close: "제가 먼저 닫아" },
};

function holding(agent, korean) {
  const { position } = agent;
  if (!position) return korean ? "지금 열린 포지션은 없습니다." : "I have no position open.";
  if (korean) {
    return `지금은 ${price(position.entry_price)}에 연 ${SIDES[position.side]}을 들고 있고 손절가는 ${price(position.stop_price)}입니다. 이 거래에서 잃을 수 있는 최대는 ${usd(position.loss_if_stopped_usd)} USDC입니다.`;
  }
  return `I'm holding a ${position.side} from ${price(position.entry_price)} with my stop at ${price(position.stop_price)}, so this trade can lose at most ${usd(position.loss_if_stopped_usd)} USDC.`;
}

const ANSWERS = [
  {
    // The first chip while nothing is open: what has to line up before a trade.
    match: /waiting for|what are you waiting|뭘 기다|무엇을 기다|기다리는/i,
    say: ({ agent }, korean) => {
      if (agent.position) return holding(agent, korean);
      return korean
        ? `1시간 추세와 4시간 추세가 같은 쪽을 가리킬 때까지 기다립니다. 다음 확인은 ${clock(agent.next_run_ms)}입니다.`
        : `I'm waiting for the hourly and the 4-hour trends to point the same way. My next look is at ${clock(agent.next_run_ms)}.`;
    },
  },
  {
    match: /what can you|\bhelp\b|who are you|뭘 할 수|무엇을 할 수|도움|할 수 있/i,
    say: (_, korean) => (korean
      ? "말하면 바로 합니다. 롱이나 숏 열기, 청산, 멈추기와 다시 시작, 설정 바꾸기, 그리고 “CPI 전까지 쉬어” 같은 규칙대로 거래하기. 자금을 빼거나 옮기는 것만은 못 합니다."
      : "Tell me and I do it: open a long or a short, close, stop or start again, change my settings, or keep a rule such as “sit out until the CPI”. The one thing I can't do is withdraw or move your funds."),
  },
  {
    match: /\bwhy\b|reason|decision|decide|왜|이유|판단|결정/i,
    say: ({ agent }, korean) => {
      const last = agent.decisions[0];
      const entry = agent.decisions.find((row) => row.outcome === "entered");
      const did = DID[korean ? "ko" : "en"][last.outcome] || (korean ? "기록을 남겼습니다" : "I logged a check");
      const first = korean ? `${clock(last.created_ms)}에 ${did}. 이유: “${last.reason}”` : `At ${clock(last.created_ms)} ${did}. My reason: “${last.reason}”`;
      if (!entry || entry === last) return first;
      const wrong = entry.snapshot && entry.snapshot.counter;
      if (korean) return `${first}\n\n지금 ${SIDES[entry.side]}은 이런 이유로 열었습니다: “${entry.reason}”${wrong ? ` 이렇게 되면 틀린 판단으로 봅니다: “${wrong}”` : ""}`;
      return `${first}\n\nI opened the ${entry.side} because “${entry.reason}”${wrong ? ` I'd call that wrong if “${wrong}”` : ""}`;
    },
  },
  {
    match: /risk|limit|drawdown|how much can|위험|한도|리스크/i,
    say: ({ agent }, korean) => {
      const { risk } = agent.tuning;
      const { daily_loss: today, position } = agent;
      if (korean) {
        return `거래 한 번에 계좌의 ${percent(risk.per_trade)}까지 위험을 지고, 레버리지는 최대 ${risk.leverage}배입니다. 하루 손실이 ${percent(risk.daily_loss)}에 닿으면 그날 거래를 멈춥니다. 오늘은 ${usd(today.limit_usd)} USDC 중 ${usd(today.used_usd)} USDC를 썼습니다.${position ? ` 열린 ${SIDES[position.side]}은 손절가에서 ${usd(position.loss_if_stopped_usd)} USDC를 잃습니다.` : ""}`;
      }
      return `I risk ${percent(risk.per_trade)} of the account on each trade with leverage up to ${risk.leverage}×, and I stop for the day after a ${percent(risk.daily_loss)} loss. Today ${usd(today.used_usd)} of ${usd(today.limit_usd)} USDC is used.${position ? ` My open ${position.side} loses ${usd(position.loss_if_stopped_usd)} USDC at its stop.` : ""}`;
    },
  },
  {
    match: /settings?|strategy|config|rules|설정|전략|규칙/i,
    say: ({ agent, spec, name }, korean) => {
      const rows = fieldsFor(spec, agent.tuning).map((field) => `${field.label}: ${label(field)}`).join("\n");
      return korean ? `${name} 전략으로 돌고 있습니다. 지금 설정입니다.\n${rows}` : `I run the ${name} strategy with these settings.\n${rows}`;
    },
  },
  {
    match: /position|holding|open (?:trade|long|short)|포지션|보유|들고/i,
    say: ({ agent }, korean) => {
      const { position } = agent;
      if (!position) return holding(agent, korean);
      const now = Number(position.unrealized_pnl_usd);
      if (korean) return `${holding(agent, true)} 지금 평가손익은 ${signed(now)} USDC이고 목표가는 ${price(position.take_profit_price)}입니다.`;
      return `${holding(agent, false)} Right now I'm ${now < 0 ? "down" : "up"} ${usd(now)} USDC on it, and my target is ${price(position.take_profit_price)}.`;
    },
  },
  {
    match: /trades?\b|win ?rate|history|거래|승률|매매|내역/i,
    say: ({ agent }, korean) => {
      const { stats } = agent;
      const latest = agent.trades[0];
      const rate = Math.round(stats.win_rate * 100);
      const how = ENDED[korean ? "ko" : "en"][latest.close_reason];
      if (korean) return `끝난 거래 ${stats.trades}건 중 이익 ${stats.wins}건, 손실 ${stats.losses}건으로 승률은 ${rate}%입니다. 가장 최근 거래는 ${SIDES[latest.side]}이었고 ${how} ${signed(latest.pnl_usd)} USDC로 끝났습니다.`;
      return `I've closed ${stats.trades} trades, ${stats.wins} wins and ${stats.losses} losses, a ${rate}% win rate. The latest was a ${latest.side} that ${how} for ${signed(latest.pnl_usd)} USDC.`;
    },
  },
  {
    match: /how.*(?:going|doing)|status|\bstate\b|performance|result|pnl|p&l|profit|return|어때|어떻|상태|현황|수익|성과|결과/i,
    say: ({ agent }, korean) => {
      const { performance, stats } = agent;
      const net = Number(performance.net_usd);
      if (korean) {
        return `${day(performance.since_ms, true)} 이후 ${signed(net)} USDC입니다. 끝난 거래 ${stats.trades}건 중 ${stats.wins}건이 이익이었습니다. ${holding(agent, true)} 다음 확인은 ${clock(agent.next_run_ms)}입니다.`;
      }
      return `I'm ${net < 0 ? "down" : "up"} ${usd(net)} USDC since ${day(performance.since_ms, false)} across ${stats.trades} closed trades, ${stats.wins} of them wins. ${holding(agent, false)} My next check is at ${clock(agent.next_run_ms)}.`;
    },
  },
];

function proposalFor(change, { agent, spec, name }) {
  let tuning = agent.tuning;
  change.rows(spec, tuning).forEach(([id, value]) => {
    if (value !== null) tuning = applyChoice(spec, tuning, id, value);
  });
  if (stable(tuning) === stable(agent.tuning)) return null;
  return {
    preset: agent.preset,
    name,
    tuning,
    summary: settingsLine(spec, tuning),
    from: { preset: agent.preset, name, tuning: agent.tuning },
  };
}

const RISK_USD = 2; // what the example risks on each trade, as in demo.js
const HOURLY_MOVE = 0.004; // the example's usual hourly move, as a share of the price
const RULE_HOURS = 24;
const round1 = (value) => Math.round(Number(value) * 10) / 10;

function owned(agent, row) {
  agent.decisions.unshift({ code: null, trigger: "owner", ...row, snapshot: { chose: { action: row.outcome === "closed" ? "close" : "enter", side: row.side }, server: row.server || {}, owner: true } });
  agent.last_checked_ms = row.created_ms;
}

/** Opens a position in the example at `mark`, sized like the example's own: its stop at its usual distance. */
export function demoOpen(agent, side, mark, now) {
  const sign = side === "long" ? 1 : -1;
  const stopAway = mark * HOURLY_MOVE * Number(agent.tuning.stop_atr || 2);
  const target = agent.tuning.take_profit_atr ? mark * HOURLY_MOVE * Number(agent.tuning.take_profit_atr) : null;
  const quantity = RISK_USD / stopAway;
  const entry = round1(mark);
  agent.position = {
    side,
    quantity: quantity.toFixed(4),
    entry_price: entry,
    unrealized_pnl_usd: 0,
    stop_price: round1(mark - sign * stopAway),
    take_profit_price: target === null ? null : round1(mark + sign * target),
    loss_if_stopped_usd: String(RISK_USD),
    stop_tx_hash: null,
    opened_ms: now,
    unrealized_r: 0,
  };
  owned(agent, { created_ms: now, outcome: "entered", side, reason: `You asked me to open a ${side}.`, server: { quantity: quantity.toFixed(4), entry_price: entry, stop_price: agent.position.stop_price, take_profit_price: agent.position.take_profit_price } });
  return agent.position;
}

/** Closes the example's position at `mark`. Returns the result in USDC, which the page adds to the balance. */
export function demoClose(agent, mark, now) {
  const position = agent.position;
  const sign = position.side === "long" ? 1 : -1;
  const pnl = (mark - Number(position.entry_price)) * Number(position.quantity) * sign;
  agent.trades.unshift({
    side: position.side,
    quantity: position.quantity,
    entry_price: Number(position.entry_price).toFixed(1),
    exit_price: round1(mark).toFixed(1),
    pnl_usd: pnl.toFixed(2),
    close_reason: "close",
    closed_by: "owner",
    opened_ms: position.opened_ms,
    closed_ms: now,
    tx_hash: null,
  });
  agent.position = null;
  const { stats, performance } = agent;
  stats.trades += 1;
  if (pnl > 0) stats.wins += 1;
  else stats.losses += 1;
  stats.win_rate = stats.wins / stats.trades;
  performance.trades += 1;
  const equity = Number(performance.start_equity) + Number(performance.net_usd);
  performance.points = [...performance.points.slice(0, -1), [now, equity]];
  owned(agent, { created_ms: now, outcome: "closed", side: position.side, reason: "You asked me to close the position." });
  return pnl;
}

function act(text, context, korean) {
  const { agent, mark, now } = context;
  const say = (ko, en) => (korean ? ko : en);
  const running = agent.status === "active";
  if (MOVE_FUNDS.test(text)) {
    return { reply: say("자금을 빼거나 옮기는 건 저도 못 합니다. 권한에 그런 기능이 아예 없어요. 출금은 지갑에서 직접 하세요.", "That's the one thing I can't do: my access has no way to withdraw or move funds. Withdraw from your wallet."), acted: [] };
  }
  if (RULE.test(text)) {
    const rule = text.trim().replace(/\s+/g, " ").slice(0, 200);
    agent.guidance = { text: rule, until_ms: now + RULE_HOURS * 3_600_000, set_ms: now };
    return { reply: say(`알겠어요. 앞으로 ${RULE_HOURS}시간 동안 “${rule}” 이대로 거래할게요.`, `Got it. For the next ${RULE_HOURS} hours I'll trade by “${rule}”.`), acted: ["guidance"] };
  }
  const change = CHANGES.find((row) => row.match.test(text));
  if (change) {
    const proposal = proposalFor(change, context);
    if (!proposal) return { reply: say("이미 그렇게 설정되어 있습니다.", "Those are already my settings."), acted: [] };
    demoApply(agent, proposal, context.spec);
    return { reply: `${korean ? change.ko : change.en} ${say("바로 적용했어요.", "Done, it's in force now.")}`, acted: ["settings"] };
  }
  const priced = Number.isFinite(mark) && mark > 0;
  const noPrice = { reply: say("지금 가격을 읽지 못했어요. 잠시 뒤에 다시 말해 주세요.", "I can't read the price just now. Ask me again in a moment."), acted: [] };
  if (CLOSE.test(text)) {
    if (!agent.position) return { reply: say("지금 열린 포지션이 없어요.", "I have no position open."), acted: [] };
    if (!priced) return noPrice;
    const side = agent.position.side;
    const pnl = demoClose(agent, mark, now);
    const result = `${pnl < 0 ? "−" : "+"}${Math.abs(pnl).toFixed(2)} USDC`;
    return { reply: say(`${SIDES[side]}을 ${price(mark)}에 청산했어요. 결과는 ${result}입니다.`, `Closed my ${side} at ${price(mark)}. Result: ${result}.`), acted: ["close"], balance: pnl };
  }
  const side = OPEN_LONG.test(text) ? "long" : OPEN_SHORT.test(text) ? "short" : null;
  if (side) {
    if (agent.position) {
      const open = agent.position.side;
      return { reply: say(`이미 ${SIDES[open]}을 들고 있어요. 먼저 청산하라고 하면 닫고 새로 열게요.`, `I'm already holding a ${open}. Tell me to close it first, then I'll open the new one.`), acted: [] };
    }
    if (!running) return { reply: say("지금은 멈춰 있어요. “다시 시작해”라고 하면 켜고 열게요.", "I'm stopped right now. Tell me to start again first."), acted: [] };
    if (!priced) return noPrice;
    const position = demoOpen(agent, side, mark, now);
    const target = position.take_profit_price === null ? "" : say(` 목표가는 ${price(position.take_profit_price)}.`, ` Target ${price(position.take_profit_price)}.`);
    return {
      reply: say(`${SIDES[side]} 잡았어요. ${price(position.entry_price)}에 들어갔고 손절가는 ${price(position.stop_price)}예요.${target}`, `Opened a ${side} at ${price(position.entry_price)} with my stop at ${price(position.stop_price)}.${target}`),
      acted: ["open"],
    };
  }
  if (STOP.test(text)) {
    if (!running) return { reply: say("이미 멈춰 있어요.", "I'm already stopped."), acted: [] };
    agent.status = "paused";
    agent.stopped = { reason: "chat", at_ms: now };
    return { reply: say(`멈췄어요. 새 판단은 하지 않습니다.${agent.position ? " 열린 포지션은 손절 주문과 함께 그대로 있어요." : ""}`, `Stopped. I won't make new decisions.${agent.position ? " The open position keeps its stop-loss." : ""}`), acted: ["stop"] };
  }
  if (START.test(text)) {
    if (running) return { reply: say("이미 돌고 있어요.", "I'm already running."), acted: [] };
    agent.status = "active";
    agent.stopped = null;
    return { reply: say("다시 시작했어요. 바로 시장을 확인할게요.", "Started again. I'm checking the market now."), acted: ["start"] };
  }
  return null;
}

/** What the example agent says to `text`, and what it did: `{reply, proposal, acted, balance}`.
 *  `context` is `{agent, spec, name, mark, now}`; a close's result comes back as `balance`. */
export function demoAnswer(text, context) {
  const korean = HANGUL.test(text);
  if (!ASKS_WHY.test(text)) {
    const done = act(text, context, korean);
    if (done) return { proposal: null, ...done };
  }
  const answer = ANSWERS.find((row) => row.match.test(text));
  if (answer) return { reply: answer.say(context, korean), proposal: null, acted: [] };
  return {
    reply: korean
      ? "말로 시키면 바로 합니다. “롱 잡아”, “청산해”, “멈춰”, “더 안전하게”, “CPI 전까지 쉬어”처럼요. 상태, 판단, 거래, 위험, 설정도 물어보세요."
      : "Tell me and I'll do it: “go long”, “close it”, “stop”, “make it safer”, “sit out until the CPI”. Or ask how I'm doing, about my decisions, trades, risk or settings.",
    proposal: null,
    acted: [],
  };
}

/** The change of settings `text` asks for, as a proposal from the example's settings in force, or null. */
export function demoProposal(text, context) {
  const change = CHANGES.find((row) => row.match.test(text));
  return change ? proposalFor(change, context) : null;
}

/** Puts a proposal's settings into the example account. Nothing leaves the page. */
export function demoApply(agent, proposal, spec) {
  agent.tuning = proposal.tuning;
  agent.custom = edited(spec, proposal.tuning);
  agent.settings = proposal.summary;
  agent.daily_loss = {
    ...agent.daily_loss,
    limit_usd: (Number(agent.performance.start_equity) * Number(proposal.tuning.risk.daily_loss)).toFixed(2),
  };
}
