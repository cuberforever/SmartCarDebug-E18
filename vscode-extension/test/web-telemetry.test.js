const {test, before} = require("node:test");
const assert = require("node:assert/strict");
const loadWebModule = require("./web-import");
let SampleHistory, receiveBatch, decodeImage, drawWave;
before(async () => { ({SampleHistory, receiveBatch, decodeImage, drawWave} = await loadWebModule("telemetry")); });

test("高频通道按需扩容，环形回绕后保留最近 31,000 组时间和值", () => {
  const history = new SampleHistory();
  assert.equal(history.times.byteLength + history.values.byteLength, 1024);
  for (let i = 0; i < 80000; i++) history.push(i * 1000, -i);
  assert.equal(history.length, 31000);
  assert.equal(history.version, 80000);
  assert.equal(history.times.byteLength + history.values.byteLength, 496000);
  for (let i = 0; i < history.length; i++) {
    assert.equal(history.time(i), (49000 + i) * 1000);
    assert.equal(history.value(i), -(49000 + i));
  }
});

test("样本解析支持非 ASCII 设备名和小端浮点数，暂停波形仍更新最新值", () => {
  const key = "龙芯 1";
  const state = {snapshot:{selected:key,devices:[{device_id:key,online:true,generation:9}]},
    values:new Map(), histories:new Map()};
  const id = new TextEncoder().encode(key);
  const buffer = new ArrayBuffer(6 + id.byteLength + 36);
  const data = new DataView(buffer);
  new Uint8Array(buffer).set([1, id.length, 9, 0, 0, 0, ...id, 0, 1, 255, 3]);
  data.setBigUint64(6 + id.length + 20, 9876543210n, true);
  data.setFloat64(6 + id.length + 28, 3.14, true);
  assert.equal(receiveBatch(state, buffer.slice(0,-1), false), false);
  assert.equal(receiveBatch(state, buffer, false), true);
  const variable = "0001ff03" + "00".repeat(12);
  const history = state.histories.get(key).get(variable);
  assert.equal(history.value(0), 3.14);
  assert.equal(history.time(0), 9876543210);
  data.setFloat64(6 + id.length + 28, NaN, true);
  assert.equal(receiveBatch(state, buffer, true), false);
  assert.equal(history.length, 1);
  assert.equal(state.values.get(key).get(variable), null);
});

test("图像帧拒绝错误目标、零尺寸、无效步长和不完整帧", () => {
  const buffer = new ArrayBuffer(2 + 1 + 28 + 4);
  const view = new DataView(buffer);
  new Uint8Array(buffer).set([2, 1, 65]);
  const start = 3;
  view.setUint16(start + 13, 2, true);
  view.setUint16(start + 15, 2, true);
  view.setUint16(start + 17, 2, true);
  view.setUint8(start + 19, 1);
  assert.equal(decodeImage(view, buffer, "A").pixels.length, 4);
  assert.equal(decodeImage(view, buffer, "B"), null);
  assert.equal(decodeImage(view, buffer.slice(0,-1), "A"), null);
  view.setUint16(start + 13, 0, true);
  assert.equal(decodeImage(view, buffer, "A"), null);
  view.setUint16(start + 13, 16, true);
  assert.equal(decodeImage(view, buffer, "A"), null);
  view.setUint8(start + 19, 2);
  assert.equal(decodeImage(view, buffer, "A").width, 16);
  view.setUint16(start + 13, 17, true);
  assert.equal(decodeImage(view, buffer, "A"), null);
});

test("波形裁剪到时间窗，遇到无效读数和长间隔断开连线", () => {
  const points = new SampleHistory();
  for (const [time, value] of [[0,99],[10000,1],[13000,2],[14000,NaN],[15000,3],[50000,4]]) {
    points.push(time,value);
  }
  const ops = [], labels = [];
  const ctx = {clearRect(){},beginPath(){},stroke(){},fillText:text=>labels.push(text),
    moveTo:()=>ops.push("M"),lineTo:()=>ops.push("L")};
  const canvas = {clientWidth:400,clientHeight:160,getContext:()=>ctx};
  const empty = {hidden:false};
  drawWave({canvas,empty,histories:new Map([["k",points]]),plots:{k:1},span:40000,palette:["blue"],scale:1});
  assert.equal(empty.hidden,true);
  assert.deepEqual(ops,["M","L","M","M"]);
  assert.deepEqual(labels,["4","1"]);
});
