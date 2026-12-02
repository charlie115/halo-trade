// The indicators the chart can draw, worked out from the candles' closes. Every line is as long as
// its input and null wherever there is not yet enough history behind the bar.

function blank(length) {
  return new Array(length).fill(null);
}

/** A plain moving average. */
export function sma(values, length) {
  const line = blank(values.length);
  let sum = 0;
  for (let index = 0; index < values.length; index += 1) {
    sum += values[index];
    if (index >= length) sum -= values[index - length];
    if (index >= length - 1) line[index] = sum / length;
  }
  return line;
}

/** An exponential average seeded with the plain mean of the first `length` values. Leading nulls
 *  (another indicator's warm-up) are skipped, so an average of an average starts where it can. */
export function ema(values, length) {
  const line = blank(values.length);
  const start = values.findIndex((value) => value !== null && value !== undefined);
  if (start < 0 || values.length - start < length) return line;
  let value = 0;
  for (let index = start; index < start + length; index += 1) value += values[index];
  value /= length;
  line[start + length - 1] = value;
  const alpha = 2 / (length + 1);
  for (let index = start + length; index < values.length; index += 1) {
    value = alpha * values[index] + (1 - alpha) * value;
    line[index] = value;
  }
  return line;
}

/** Bollinger bands: the plain average and `width` population standard deviations either side. */
export function bollinger(closes, length = 20, width = 2) {
  const middle = sma(closes, length);
  const upper = blank(closes.length);
  const lower = blank(closes.length);
  for (let index = length - 1; index < closes.length; index += 1) {
    let spread = 0;
    for (let back = index - length + 1; back <= index; back += 1) spread += (closes[back] - middle[index]) ** 2;
    const deviation = Math.sqrt(spread / length);
    upper[index] = middle[index] + width * deviation;
    lower[index] = middle[index] - width * deviation;
  }
  return { middle, upper, lower };
}

/** Wilder's relative strength index, 0 to 100. */
export function rsi(closes, length = 14) {
  const line = blank(closes.length);
  if (closes.length <= length) return line;
  let gain = 0;
  let loss = 0;
  for (let index = 1; index <= length; index += 1) {
    const change = closes[index] - closes[index - 1];
    if (change > 0) gain += change;
    else loss -= change;
  }
  gain /= length;
  loss /= length;
  const value = () => (loss === 0 ? (gain === 0 ? 50 : 100) : 100 - 100 / (1 + gain / loss));
  line[length] = value();
  for (let index = length + 1; index < closes.length; index += 1) {
    const change = closes[index] - closes[index - 1];
    gain = (gain * (length - 1) + Math.max(change, 0)) / length;
    loss = (loss * (length - 1) + Math.max(-change, 0)) / length;
    line[index] = value();
  }
  return line;
}

/** MACD: the fast average less the slow one, its own average as the signal, and their gap. */
export function macd(closes, fast = 12, slow = 26, signal = 9) {
  const quick = ema(closes, fast);
  const steady = ema(closes, slow);
  const line = closes.map((_, index) => (quick[index] === null || steady[index] === null ? null : quick[index] - steady[index]));
  const trigger = ema(line, signal);
  const histogram = line.map((value, index) => (value === null || trigger[index] === null ? null : value - trigger[index]));
  return { macd: line, signal: trigger, histogram };
}
