// The VS Code "MCU 日志" follower must survive transient gateway/device
// failures and keep following subscriptions without requiring a manual reopen.
const test = require("node:test");
const assert = require("node:assert/strict");
const Module = require("node:module");

let output;
const commands = new Map();
const errors = [];
const vscodeMock = {
  window: {
    createOutputChannel: () => output,
    showErrorMessage: async (message) => { errors.push(String(message)); },
  },
  commands: {
    registerCommand(name, run) { commands.set(name, run); return { dispose() {} }; },
  },
};
const originalLoad = Module._load;
Module._load = function (name, parent, isMain) {
  if (name === "vscode") return vscodeMock;
  return originalLoad.call(this, name, parent, isMain);
};
const { installLogs } = require("../gateway-log");

function view(overrides = {}) {
  return {
    device_id: "dev1", session_id: "s1", build_id: "b".repeat(32),
    online: true, supported: true,
    sites: [
      { id: 1, source: "user/src/main.c", line: 58, format: "E18 counter=%lu" },
      { id: 2, source: "user/src/main.c", line: 59, format: "system start" },
    ],
    active: [1, 2], rules: [[1, 58, 1, 100, false], [1, 59, 2, 100, false]],
    persistent: [], temporary: [1, 2],
    temporary_rules: { sites: [1, 2], period_ms: 100, alarm: false },
    merged: { count: 2, limit: 48, over_limit: false, sites: {} },
    groups: [], group_sites: [], records: [], error: null, stats: {},
    ...overrides,
  };
}

function record(sequence, text, overrides = {}) {
  return {
    session_id: "s1", boot_id: "boot1", revision: 7, sequence,
    source_us: sequence * 500000, site: 1, truncated: false, text,
    ...overrides,
  };
}

function textLine(row) {
  const site = row.site === 1 ? "user/src/main.c:58" : "user/src/main.c:59";
  return `${(row.source_us / 1e6).toFixed(6)}s ${site} ${row.text}${row.truncated ? " …" : ""}`;
}

function harness(t) {
  const lines = [];
  const stats = { clears: 0, shows: 0 };
  output = {
    appendLine(value) { lines.push(String(value)); },
    clear() { lines.length = 0; stats.clears++; },
    show() { stats.shows++; },
    dispose() {},
  };
  commands.clear();
  errors.length = 0;

  const realNow = Date.now;
  const realSetInterval = global.setInterval;
  const realClearInterval = global.clearInterval;
  let now = 0;
  Date.now = () => now;
  const timers = new Map();
  let nextTimer = 1;
  global.setInterval = (fn) => { const id = nextTimer++; timers.set(id, fn); return id; };
  global.clearInterval = (id) => { timers.delete(id); };

  const context = { subscriptions: [] };
  const requests = [];
  let latest = view();
  let post;
  const queue = [];
  const request = async (route, options = {}) => {
    requests.push({ route, method: options.method || "GET", body: options.body });
    if (route === "workspace") return { selected: "dev1" };
    if (route === "logs") {
      if (post) return await post(options.body, latest);
      return latest;
    }
    if (route.startsWith("logs?")) {
      if (queue.length) {
        const next = queue.shift();
        if (next instanceof Error) throw next;
        return next;
      }
      return latest;
    }
    throw new Error(`unexpected request ${route}`);
  };
  const logs = installLogs(context, async () => {}, request, "client-1");

  t.after(() => {
    for (const sub of context.subscriptions) {
      try { sub.dispose?.(); } catch { /* keep test cleanup quiet */ }
    }
    global.setInterval = realSetInterval;
    global.clearInterval = realClearInterval;
    Date.now = realNow;
  });

  const tick = async () => {
    for (const fn of [...timers.values()]) await fn();
  };
  return {
    lines, stats, logs, requests, timers, queue,
    async show(next) {
      latest = next;
      await commands.get("rt1064Agent.gateway.logShow")();
    },
    tick,
    setLatest(next) { latest = next; },
    setPost(next) { post = next; },
    setNow(value) { now = value; },
  };
}

test("manual subscriptions start background output once without revealing the panel", async (t) => {
  const h = harness(t);
  const first = record(1, "E18 counter=1");
  const second = record(2, "system start", {site: 2});
  h.setLatest(view({records:[first]}));
  await h.logs.follow(view());
  await h.logs.follow(view());
  h.setLatest(view({records:[first, second]}));
  await h.tick();
  assert.deepEqual(h.lines, [textLine(first), textLine(second)]);
  assert.equal(h.timers.size, 1);
  assert.deepEqual(h.stats, {clears:1, shows:0});
});

test("transient log read failures are shown once and polling resumes", async (t) => {
  const h = harness(t);
  const first = record(1, "E18 counter=1");
  const second = record(2, "E18 counter=2");
  await h.show(view({ records: [first] }));
  assert.deepEqual(h.lines, [textLine(first)]);
  assert.equal(h.timers.size, 1);

  h.queue.push(new Error("HTTP 500 · 网关响应异常"));
  await h.tick();
  assert.equal(h.lines.at(-1), "读取 MCU 日志失败：HTTP 500 · 网关响应异常（自动重试中）");
  assert.equal(h.timers.size, 1, "an error must not clear the follower timer");
  const afterError = h.lines.length;

  h.queue.push(new Error("HTTP 500 · 网关响应异常"));
  await h.tick();
  assert.equal(h.lines.length, afterError, "the same failure is not repeated every poll");

  h.setLatest(view({ records: [first, second] }));
  await h.tick();
  assert.deepEqual(h.lines.slice(-1), [textLine(second)]);
  assert.equal(h.lines.filter((line) => line === textLine(first)).length, 1);
  assert.equal(h.stats.clears, 1, "opening the output was the only clear");
  assert.equal(h.lines.some((line) => line.includes("重新打开")), false);
});

test("offline devices keep the follower alive and resume the same session", async (t) => {
  const h = harness(t);
  const first = record(1, "E18 counter=1");
  const second = record(2, "E18 counter=2");
  await h.show(view({ records: [first] }));

  h.setLatest(view({ online: false, records: [first] }));
  await h.tick();
  assert.equal(h.lines.at(-1), "设备已离线；恢复后将继续输出日志。");
  assert.equal(h.timers.size, 1);
  const offlineLines = h.lines.length;
  await h.tick();
  assert.equal(h.lines.length, offlineLines, "offline notice is not repeated");

  h.setLatest(view({ records: [first, second] }));
  await h.tick();
  assert.deepEqual(h.lines.slice(-1), [textLine(second)]);
  assert.equal(h.lines.filter((line) => line === textLine(first)).length, 1);
  assert.equal(h.timers.size, 1);
});

test("a new session is adopted in place and only a real device switch pauses output", async (t) => {
  const h = harness(t);
  const first = record(1, "E18 counter=1");
  await h.show(view({ records: [first] }));

  h.setLatest(view({ session_id: "s2", temporary: [], temporary_rules: null, records: [] }));
  await h.tick();
  assert.equal(h.lines.at(-1), "设备会话已切换；日志输出会继续跟随当前订阅。");
  assert.equal(h.timers.size, 1);

  // Dashboard scope updates hand over the host's current session/device.
  h.logs.switchSession("s2", "dev1");
  assert.equal(h.timers.size, 1, "same-device session change must not kill the follower");

  const second = record(1, "system start", {
    session_id: "s2", boot_id: "boot2", revision: 9, site: 2, source_us: 1000000,
  });
  h.setLatest(view({
    session_id: "s2", temporary: [2],
    temporary_rules: { sites: [2], period_ms: 100, alarm: false },
    records: [second],
  }));
  await h.tick();
  assert.equal(h.lines.at(-1), textLine(second));

  const before = h.requests.length;
  h.logs.switchSession("s3", "dev2");
  assert.equal(h.timers.size, 0);
  await h.tick();
  assert.equal(h.requests.length, before);
  assert.equal(h.lines.at(-1), "设备已切换，日志输出已暂停。");
});

test("failed lease renewal retries without stopping output or spamming", async (t) => {
  const h = harness(t);
  const first = record(1, "E18 counter=1");
  const second = record(2, "E18 counter=2");
  await h.show(view({ records: [first] }));
  assert.equal(h.requests.filter((item) => item.method === "POST").length, 0);

  h.setNow(6000);
  const posts = [];
  let fail = true;
  h.setPost((body) => {
    posts.push(body);
    if (fail) throw new Error("HTTP 409 · timed out");
    return view();
  });
  h.setLatest(view({ records: [first, second] }));
  await h.tick();
  assert.equal(h.lines.at(-1), "日志续约失败：HTTP 409 · timed out（自动重试中）");
  assert.equal(h.timers.size, 1);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].action, "renew");
  assert.equal(posts[0].client_id, "client-1");
  assert.equal(posts[0].device_id, "dev1");
  assert.equal(posts[0].session_id, "s1");

  await h.tick();
  assert.equal(posts.length, 2, "failed renew is retried on the next poll");
  assert.equal(h.lines.filter((line) => line.startsWith("日志续约失败")).length, 1);
  assert.equal(h.lines.filter((line) => line === textLine(second)).length, 1);

  fail = false;
  h.setNow(6500);
  await h.tick();
  assert.equal(posts.length, 3);
  assert.equal(h.lines.filter((line) => line.startsWith("日志续约失败")).length, 1);

  h.setNow(11500);
  await h.tick();
  assert.equal(posts.length, 3, "the 5 s renewal interval starts at the last success");
  h.setNow(11501);
  await h.tick();
  assert.equal(posts.length, 4);
  assert.equal(h.timers.size, 1);
});

test("LOG QuickPick cannot apply IDs from a different session or replace a concurrent selection",async t=>{
  const h=harness(t);
  const original=vscodeMock.window.showQuickPick;
  t.after(()=>{vscodeMock.window.showQuickPick=original;});
  for (const [changed,warning] of [
    [view({session_id:"second"}),/会话已切换/],
    [view({device_id:"another"}),/设备或会话已切换/],
    [view({sites:[{id:1,source:"other.c",line:5}]}),/目录已更新/],
    [view({temporary:[2]}),/监听已更新/],
  ]) {
    h.setLatest(view());
    vscodeMock.window.showQuickPick=async items=>{h.setLatest(changed);return [items[0]];};
    await commands.get("rt1064Agent.gateway.logSelect")();
    assert.match(errors.at(-1),warning);
  }
  assert(!h.requests.some(x=>x.method==="POST"));
  assert.equal(h.timers.size,0);
});

test("LOG QuickPick preserves rates and alarms changed while the picker was open",async t=>{
  const h=harness(t);
  const original=vscodeMock.window.showQuickPick;
  t.after(()=>{vscodeMock.window.showQuickPick=original;});
  vscodeMock.window.showQuickPick=async items=>{
    h.setLatest(view({temporary_rules:{sites:[1,2],period_ms:15,alarm:true}}));
    return [items[1]];
  };
  await commands.get("rt1064Agent.gateway.logSelect")();
  const [{body}]=h.requests.filter(x=>x.method==="POST");
  assert.deepEqual([body.device_id,body.session_id,body.sites,body.period_ms,body.alarm],["dev1","s1",[2],15,true]);
});
