// Four-byte status header fields are little-endian. Variable IDs stay in the
// byte order used by the gateway. No symbols or server addresses are inferred.
const keyText = Array.from({length:256}, (_, value) => value.toString(16).padStart(2, "0"));
const decoder = new TextDecoder();
const CHANNEL_LIMIT = 31000;

// Grow lazily, then overwrite the oldest entry in O(1). A 30 s view at 1 kHz
// fits in 496 KB of typed-array storage per channel. The UI only draws values
// and times, so it need not allocate or retain a JS tuple for every sample.
export class SampleHistory {
  constructor() {
    this.times = new Float64Array(64);
    this.values = new Float64Array(64);
    this.start = 0;
    this.length = 0;
    this.version = 0;
  }
  push(time, value) {
    if (this.length === this.times.length && this.length < CHANNEL_LIMIT) {
      const capacity = Math.min(CHANNEL_LIMIT, this.length * 2);
      const times = new Float64Array(capacity);
      const values = new Float64Array(capacity);
      times.set(this.times);
      values.set(this.values);
      this.times = times;
      this.values = values;
    }
    const slot = (this.start + this.length) % this.times.length;
    this.times[slot] = time;
    this.values[slot] = value;
    if (this.length < CHANNEL_LIMIT) this.length++;
    else this.start = (this.start + 1) % CHANNEL_LIMIT;
    this.version++;
  }
  time(i) { return this.times[(this.start + i) % this.times.length]; }
  value(i) { return this.values[(this.start + i) % this.values.length]; }
}

export function reconcileSamples(state, snapshot, temporaryWatch, watchSession) {
  const previous = state.snapshot;
  if (!previous) return;
  const restarted = previous.instance_id !== snapshot.instance_id;
  const devices = new Map(snapshot.devices.map(d => [d.device_id, d]));
  // A reset can take the device offline before the session or generation changes.
  for (const old of previous.devices) {
    const id = old.device_id;
    const next = devices.get(id);
    const ended = restarted || !next?.online || next.session_id !== old.session_id;
    if (ended) temporaryWatch.delete(watchSession(old));
    if (ended || next.generation !== old.generation) {
      state.histories.delete(id);
      state.values.delete(id);
    }
  }
}

export function receiveBatch(state, buffer, paused, image) {
  const data = new DataView(buffer);
  if (data.byteLength >= 2 && data.getUint8(0) === 2) {
    image(data, buffer);
    return false;
  }
  if (data.byteLength < 6 || data.getUint8(0) !== 1) return false;
  const length = data.getUint8(1);
  const header = 6 + length;
  if (!length || data.byteLength <= header || (data.byteLength - header) % 36 !== 0) return false;
  const bytes = new Uint8Array(buffer);
  const key = decoder.decode(bytes.subarray(6, header));
  const unit = state.snapshot?.devices.find(item => item.device_id === key);
  if (!unit?.online || data.getUint32(2, true) !== unit.generation) return false;
  const selected = key === state.snapshot.selected;
  if (!state.values.has(key)) state.values.set(key, new Map());
  if (!state.histories.has(key)) state.histories.set(key, new Map());
  const values = state.values.get(key);
  const histories = state.histories.get(key);
  for (let offset = header; offset < data.byteLength; offset += 36) {
    let variable = "";
    for (let i = offset; i < offset + 16; i++) variable += keyText[bytes[i]];
    const value = data.getFloat64(offset + 28, true);
    values.set(variable, Number.isFinite(value) ? value : null);
    if (paused && selected) continue;
    if (!histories.has(variable)) histories.set(variable, new SampleHistory());
    const micros = Number(data.getBigUint64(offset + 20, true));
    histories.get(variable).push(micros, value);
  }
  return !paused && selected;
}

// A malformed or stale image must never resize the canvas or read past a row.
export function decodeImage(header, buffer, deviceId) {
  const length = header.getUint8(1);
  let start = 2 + length;
  if (!length || header.byteLength < start + 28) return null;
  const key = decoder.decode(new Uint8Array(buffer, 2, length));
  if (key !== deviceId) return null;
  const micros = Number(header.getBigUint64(start + 5, true));
  const width = header.getUint16(start + 13, true);
  const height = header.getUint16(start + 15, true);
  const stride = header.getUint16(start + 17, true);
  const format = header.getUint8(start + 19);
  start += 28;
  if (!width || !height || width * height > 512000 || ![1, 2].includes(format) ||
      stride < (format === 1 ? width : Math.ceil(width / 8)) ||
      buffer.byteLength - start !== stride * height) return null;
  return {width, height, micros, stride, format, pixels: new Uint8Array(buffer, start)};
}

export function drawTrend(canvas, points, color) {
  if (!canvas.clientWidth || (canvas.series === points && canvas.version === points?.version)) return;
  canvas.series = points;
  canvas.version = points?.version;
  const ctx = canvas.getContext("2d");
  const {width, height} = canvas;
  ctx.clearRect(0, 0, width, height);
  if (!points?.length) return;
  const start = Math.max(0, points.length - 64);
  let lo = Infinity, hi = -Infinity;
  for (let i = start; i < points.length; i++) {
    const value = points.value(i);
    if (Number.isFinite(value)) {
      lo = Math.min(lo, value);
      hi = Math.max(hi, value);
    }
  }
  ctx.beginPath();
  ctx.lineWidth = 2.6;
  ctx.strokeStyle = color;
  let drawing = false;
  for (let i = start; i < points.length; i++) {
    const value = points.value(i);
    if (!Number.isFinite(value)) { drawing = false; continue; }
    const x = 2 + (i - start) * (width - 4) / Math.max(1, points.length - start - 1);
    const y = hi === lo ? height / 2 : 4 + (hi - value) / (hi - lo) * (height - 8);
    if (drawing) ctx.lineTo(x, y);
    else ctx.moveTo(x, y);
    drawing = true;
  }
  ctx.stroke();
}

export function drawWave({canvas, empty, histories, plots, span, palette, scale}) {
  const width = Math.max(1, Math.round(canvas.clientWidth * scale));
  const height = Math.max(1, Math.round(canvas.clientHeight * scale));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, width, height);
  const channels = Object.keys(plots);
  const series = channels.map(key => histories?.get(key));
  const last = Math.max(0, ...series.map(points => points?.length ? points.time(points.length - 1) : 0));
  let minimum = Infinity, maximum = -Infinity;
  // Track the first visible point. Rendering short windows must not scan every
  // older point in a 30-second history for every animation frame.
  const starts = series.map(points => {
    if (!points) return 0;
    let i = points.length;
    while (i > 0 && points.time(i - 1) >= last - span) {
      const value = points.value(--i);
      if (Number.isFinite(value)) {
        minimum = Math.min(minimum, value);
        maximum = Math.max(maximum, value);
      }
    }
    return i;
  });
  const hint = channels.length ? "等待采样数据…" : "在变量行点击「波形」开始采样";
  if (empty.textContent !== hint) empty.textContent = hint;
  empty.hidden = Number.isFinite(minimum);
  if (!empty.hidden) return;
  ctx.font = (11 * scale) + "px Consolas, monospace";
  ctx.fillStyle = "#51657a";
  ctx.fillText(String(+maximum.toPrecision(5)), 8 * scale, 14 * scale);
  if (maximum !== minimum) ctx.fillText(String(+minimum.toPrecision(5)), 8 * scale, height - 6 * scale);
  series.forEach((points, channel) => {
    if (!points) return;
    ctx.strokeStyle = palette[channel % palette.length];
    ctx.lineWidth = 1.3 * scale;
    ctx.beginPath();
    const gap = Math.max(20000, plots[channels[channel]] * 2500);
    let previous;
    for (let i = starts[channel]; i < points.length; i++) {
      const time = points.time(i), value = points.value(i);
      if (!Number.isFinite(value)) {
        previous = undefined;
        continue;
      }
      const x = (time - last + span) * width / span;
      const y = maximum === minimum ? height / 2 :
        height - 20 * scale - (height - 40 * scale) * (value - minimum) / (maximum - minimum);
      if (previous !== undefined && time >= previous && time - previous < gap) ctx.lineTo(x, y);
      else ctx.moveTo(x, y);
      previous = time;
    }
    ctx.stroke();
  });
}
