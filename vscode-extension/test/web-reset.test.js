const {test} = require("node:test");
const assert = require("node:assert/strict");
const loadWebModule = require("./web-import");
let createWorkspaceClient, createWorkspaceSelectors, reconcileSamples, receiveBatch, symbolLabel, formatWatchValue;
test.before(async () => {
  ({createWorkspaceClient, createWorkspaceSelectors} = await loadWebModule("workspace-client"));
  ({symbolLabel, formatWatchValue} = await loadWebModule("annotation-catalog"));
  ({reconcileSamples, receiveBatch} = await loadWebModule("telemetry"));
});

// Exercise the browser's actual snapshot and binary sample handlers without a DOM.
function setup() {
  const a = {device_id:"a", session_id:"s", generation:1, online:true};
  const b = {...a, device_id:"b"};
  const state = {values:new Map(), histories:new Map(),
    snapshot:{instance_id:"gateway", selected:"b", devices:[a,b]}};
  const temporaryWatch = new Map([["a/s",{x:10}], ["b/s",{y:20}]]);
  const ctx = createWorkspaceSelectors(state);
  const transport = createWorkspaceClient({
    state, temporaryWatch, client: "test", watchSession: ctx.watchSession,
    fetcher: async () => Response.json({...a, type:"temporary_watch", entries:{x:10}}),
  });
  ctx.mutate = transport.mutate;
  function sample(id, generation=1) {
    const buffer = new ArrayBuffer(43);
    const view = new DataView(buffer);
    view.setUint8(0,1);
    view.setUint8(1,1);
    view.setUint32(2,generation,true);
    view.setUint8(6,id.charCodeAt(0));
    view.setFloat64(35,42,true);
    receiveBatch(state, buffer, false);
  }
  function update(changes) {
    const snapshot = {...state.snapshot, devices:[{...a,...changes},b]};
    reconcileSamples(state, snapshot, temporaryWatch, ctx.watchSession);
    state.snapshot = snapshot;
  }
  sample("a");
  sample("b");
  return {state,temporaryWatch,sample,update,ctx};
}

test("离线时会话和代次未变也清空读数、曲线和临时监听，迟到的包不能恢复它们",async()=>{
  const {state,temporaryWatch,sample,update,ctx} = setup();
  const renewal = ctx.mutate("watch_renew");
  update({online:false});
  await assert.rejects(renewal,/离线/);
  sample("a");
  for (const cache of [state.values,state.histories]) {
    assert.equal(cache.has("a"),false);
    assert.equal(cache.get("b").size,1);
  }
  assert.deepEqual([...temporaryWatch.keys()],["b/s"]);
  update({session_id:"new",generation:2});
  sample("a");
  assert.equal(state.values.has("a"),false);
  sample("a",2);
  assert.equal(state.values.get("a").get("0".repeat(32)),42);
});

test("普通快照保留采样，代次变化保留临时监听，会话切换释放临时监听",()=>{
  const {state,temporaryWatch,update} = setup();
  update({});
  assert.equal(state.values.get("a").size,1);
  update({generation:2});
  assert.equal(state.values.has("a"),false);
  assert.ok(temporaryWatch.has("a/s"));
  update({session_id:"new"});
  assert.equal(temporaryWatch.has("a/s"),false);
});

test("网页图例带原名，枚举显示保留数值且区分零与空值",()=>{
  const note={display_name:"运行模式",enum_labels:{0:"停止",1:"运行"}};
  assert.equal(symbolLabel("mode",note),"运行模式 · mode");
  assert.equal(symbolLabel("mode",{display_name:"mode"}),"mode");
  assert.equal(formatWatchValue(note,0),"停止 (0)");
  assert.equal(formatWatchValue(note,1),"运行 (1)");
  assert.equal(formatWatchValue(note,2),"2");
  assert.equal(formatWatchValue(note,null),"—");
});
