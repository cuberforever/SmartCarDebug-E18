const {test, before} = require("node:test");
const assert = require("node:assert/strict");
const loadWebModule = require("./web-import");
let createTriggerController;
before(async () => { ({createTriggerController} = await loadWebModule("triggers")); });

const device = {device_id:"车 A", session_id:"s", build_id:"fw", online:true, simulated:true};
const context = {device, visible:true, connected:true, instance:"gw", workspaceRevision:4};
function fixture(overrides = {}, storage) {
  const calls = [], frames = [];
  const status = {...device, enabled:true, demo:true, actions:[{id:1,label:"发车"}, {id:8,label:"灯光"}]};
  const replies = {
    "": () => status,
    "/arm": () => ({ticket:"short", expires_in_ms:5000}),
    "/fire": () => ({accepted:true, request_id:7, demo:true}),
    ...overrides,
  };
  let elapsed = 0;
  const controller = createTriggerController({
    now: () => elapsed, storage,
    render: state => frames.push(state),
    request: async (path, body) => { calls.push([path, body]); return replies[path](); },
  });
  return {controller, calls, status, last: () => frames.at(-1), advance: ms => { elapsed += ms; }};
}

test("解锁与发车分离，重复点击只能发出一条本次会话的指令", async () => {
  const {controller, calls, last} = fixture();
  await controller.sync(context);
  assert.equal(last().mode, "locked");
  await controller.fire();
  assert.equal(calls.length, 1);
  await Promise.all([controller.arm(), controller.arm()]);
  assert.equal(last().mode, "armed");
  await Promise.all([controller.fire(), controller.fire(), controller.arm()]);
  assert.equal(last().mode, "accepted");
  assert.match(last().message, /仅确认接收/);
  assert.deepEqual(calls, [
    ["", undefined],
    ["/arm", {device_id:"车 A", session_id:"s", action_id:1}],
    ["/fire", {device_id:"车 A", session_id:"s", action_id:1, ticket:"short"}],
  ]);
  await controller.fire();
  assert.equal(calls.length, 3);
});

test("计时从申请开始算，响应迟到和浏览器定时器暂停都不能延长解锁", async () => {
  const delayed = fixture({"/arm": () => {
    delayed.advance(5001);
    return {ticket:"late", expires_in_ms:5000};
  }});
  await delayed.controller.sync(context);
  await delayed.controller.arm();
  assert.equal(delayed.last().mode, "locked");
  await delayed.controller.fire();
  assert.equal(delayed.calls.length, 2);
  const {controller, calls, last, advance} = fixture({"/arm": () => ({ticket:"t", expires_in_ms:11000})});
  await controller.sync(context);
  await controller.arm();
  advance(5000);
  await controller.fire();
  assert.equal(last().mode, "locked");
  assert.equal(calls.length, 2);
});

test("隐藏、断网、切换设备、工作区更新和会话变化立即清锁", async () => {
  for (const change of [{visible:false}, {connected:false}, {instance:"new"}, {workspaceRevision:5},
    ...[{online:false}, {session_id:"new"}, {device_id:"B"}, {build_id:"other"}].map(values => ({device:{...device,...values}}))]) {
    const {controller, calls, last} = fixture();
    await controller.sync(context);
    await controller.arm();
    await controller.sync({...context, ...change});
    assert.notEqual(last().mode, "armed");
    await controller.fire();
    assert(!calls.some(([route]) => route === "/fire"));
  }
});

test("取消解锁后忽略迟到的票据，已改变的动作需要重新解锁", async () => {
  let reply;
  const {controller, calls, last} = fixture({"/arm": () => new Promise(resolve => {reply = resolve;})});
  await controller.sync(context);
  const pending = controller.arm();
  controller.cancel();
  reply({ticket:"stale", expires_in_ms:5000});
  await pending;
  assert.equal(last().mode, "locked");
  await controller.fire();
  assert.equal(calls.length, 2);
  controller.choose(8);
  const arm = controller.arm();
  reply({ticket:"lamp", expires_in_ms:5000});
  await arm;
  assert.equal(calls.at(-1)[1].action_id, 8);
  controller.choose(1);
  await controller.fire();
  assert.equal(last().mode, "locked");
  assert.equal(calls.length, 3);
});

test("发送中如果断线或未能核实回执，不重试，必须现场核对后才能重新解锁", async () => {
  for (const fail of [
    () => {throw new Error("网络断开");},
    () => {throw Object.assign(new Error("timeout"), {status:504});},
    () => ({accepted:true, request_id:0, demo:false}),
    () => ({}),
  ]) {
    const {controller, calls, last} = fixture({"/fire": fail});
    await controller.sync(context);
    await controller.arm();
    await controller.fire();
    assert.equal(last().uncertain, true);
    await controller.arm();
    await controller.fire();
    assert.equal(calls.length, 3);
    await controller.sync({...context,visible:false});
    await controller.sync(context);
    await controller.arm();
    assert.equal(last().uncertain, true);
    assert.equal(calls.length, 4);
    controller.acknowledge();
    await controller.sync(context);
    assert.equal(last().mode, "locked");
    assert.equal(last().uncertain, false);
  }
  let finish;
  const {controller, last} = fixture({"/fire": () => new Promise(resolve => {finish = resolve;})});
  await controller.sync(context);
  await controller.arm();
  const pending = controller.fire();
  await controller.sync({...context, connected:false});
  finish({accepted:true, request_id:1, demo:true});
  await pending;
  assert(last().uncertain);
  assert.equal(last().mode, "blocked");
});

test("远程只读、旧网关、未知目标和无效指令列表都不允许解锁", async () => {
  for (const change of [{enabled:false,reason:"只读"}, {session_id:"stale"}, {build_id:"changed"},
    {demo:false}, {actions:[]}, {actions:[{id:0,label:"x"}]}, {actions:[{id:1,label:"x"},{id:1,label:"y"}]}]) {
    const {controller, status, calls, last} = fixture();
    Object.assign(status, change);
    await controller.sync(context);
    assert.equal(last().mode, "blocked");
    await controller.arm();
    assert.equal(calls.length, 1);
  }
  const {controller, last} = fixture({"": () => { throw Object.assign(new Error("旧网关"),{status:404}); }});
  await controller.sync(context);
  assert.equal(last().mode, "blocked");
  assert.equal(last().message, "旧网关");
});

function privateReminder() {
  const saved = new Map();
  return {saved, storage: () => ({
    getItem: key => saved.get(key) ?? null,
    setItem: (key, value) => saved.set(key, value),
    removeItem: key => saved.delete(key),
  })};
}

test("发送前只写入可读的核对提示，刷新后禁用解锁，核实后原标签可以继续", async () => {
  const {storage, saved} = privateReminder();
  let finish;
  const first = fixture({"/fire": () => new Promise(resolve => {finish = resolve;})}, storage);
  await first.controller.sync(context);
  first.controller.choose(8);
  await first.controller.arm();
  assert.equal(saved.size, 0);
  const pending = first.controller.fire();
  assert.equal(saved.size, 1);
  const record = JSON.parse([...saved.values()][0]);
  assert.deepEqual(record,{device:"模拟 · 车 A",command:"灯光 · 8"});
  assert(!JSON.stringify(record).includes("short"));
  await first.controller.sync({...context,visible:false});
  const reloaded = fixture({}, storage);
  await reloaded.controller.sync(context);
  assert(reloaded.last().uncertain);
  assert.match(reloaded.last().message,/车 A.*灯光.*未知/);
  finish({accepted:true, request_id:8, demo:true});
  await pending;
  assert.equal(saved.size,1,"原页面迟到的回执不能清除新页面的核对提示");
  await reloaded.controller.arm();
  await reloaded.controller.fire();
  assert.deepEqual(reloaded.calls.map(([path])=>path),[""]);
  reloaded.controller.acknowledge();
  assert.equal(saved.size,0);
  await reloaded.controller.sync(context);
  assert.equal(reloaded.last().uncertain,false);
  assert.equal(reloaded.last().mode,"locked");
});

test("切车时按原设备和原动作核对，迟到的成功回执不能显示在另一辆车上", async () => {
  const {storage} = privateReminder();
  let finish;
  const f=fixture({"/fire":()=>new Promise(resolve=>{finish=resolve;})}, storage);
  Object.assign(f.status,{name:"甲车"});
  await f.controller.sync(context);
  f.controller.choose(8);
  await f.controller.arm();
  const pending=f.controller.fire();
  const replacement={...device,device_id:"车 B",session_id:"s2",name:"乙车"};
  Object.assign(f.status,replacement);
  await f.controller.sync({...context,device:replacement});
  finish({accepted:true,request_id:45,demo:true});
  await pending;
  assert.equal(f.last().target.device_id,"车 B");
  assert.match(f.last().message,/甲车.*车 A.*灯光.*未知/);
  assert.doesNotMatch(f.last().message,/已接收/);
  assert(f.last().uncertain);
});

test("已确认接收与明确拒绝都清除待核实记录，超时则保留", async () => {
  for(const [reply,expected] of [
    [()=>({accepted:true,request_id:1,demo:true}),"accepted"],
    [()=>{ throw Object.assign(new Error("已过期"),{status:409}); },"rejected"],
    [()=>{ throw Object.assign(new Error("超时"),{status:504}); },"unknown"],
  ]){
    const {storage,saved}=privateReminder();
    const f=fixture({"/fire":reply},storage);
    await f.controller.sync(context);
    await f.controller.arm();
    await f.controller.fire();
    assert.equal(f.last().mode,expected);
    assert.equal(saved.size,expected==="unknown"?1:0);
    const reloaded=fixture({},storage);
    await reloaded.controller.sync(context);
    assert.equal(reloaded.last().uncertain,expected==="unknown");
  }
});

test("禁用会话存储时当前页面仍保留待核实状态，不允许二次解锁", async () => {
  const blocked=()=>{throw new Error("storage unavailable");};
  for(const storage of [blocked,()=>({getItem:()=>null,setItem:blocked,removeItem:blocked})]){
    const f=fixture({"/fire":()=>{throw new Error("连接中断");}},storage);
    await f.controller.sync(context);
    await f.controller.arm();
    await f.controller.fire();
    await f.controller.sync({...context,visible:false});
    await f.controller.sync(context);
    await f.controller.arm();
    assert(f.last().uncertain);
    assert.equal(f.calls.filter(([p])=>p==="/arm").length,1);
    f.controller.acknowledge();
    await f.controller.sync(context);
    assert(!f.last().uncertain);
  }
});
