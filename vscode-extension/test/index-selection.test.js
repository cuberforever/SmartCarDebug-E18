const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const root = path.join(__dirname, "../../gateway/smartcar_debug/web");
const script = fs.readFileSync(path.join(root, "workbench.js"), "utf8");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const choose = vm.runInNewContext(script.slice(script.indexOf("function preferredIndex("),
  script.indexOf("let indexRequest")) + "\npreferredIndex");
const device = {online:true, build_id:"12345678new"};
const old = {digest:"old", build_id:"12345678old"};
const current = {digest:"new", build_id:device.build_id};
const second = {...current, digest:"second"};

test("new build replaces stale selection even when short IDs match", () => {
  assert.equal(choose(device, [old,current], old.digest), current.digest);
  assert.equal(choose(device, [old], old.digest), "");
});
test("multiple candidates require an explicit choice", () => {
  assert.equal(choose(device, [current,second], ""), "");
  assert.equal(choose(device, [current,second], second.digest), second.digest);
});
test("matching active index wins and offline previews remain available", () => {
  assert.equal(choose({...device,active_index:current.digest}, [current,second], second.digest), current.digest);
  assert.equal(choose({...device,online:false}, [old,current], old.digest), old.digest);
});

function fixture() {
  const nodes = {};
  const $ = id => nodes[id] ??= {classList:{toggle(){}}};
  const selected = {...device, device_id:"edge", source:"remote", session_id:"s", edge_revision:2};
  const snapshot = {instance_id:"gw",selected:"edge",devices:[selected],recording:{active:false},revision:1};
  const latest = structuredClone(snapshot);
  latest.devices[0].edge_revision = 8;
  latest.revision = 7;
  const requests = [];
  const state = {indexes:[old,current],snapshot};
  const context = {state,$,recordingBusy:false,device:()=>selected,client:"demo",crypto:{randomUUID:()=>"r"},
    notice:message=>{nodes.message=message;},run:fn=>fn(),api:async (path,options)=>{
      assert.equal(path,"workspace");
      if(!options)return latest;
      requests.push(options.body);
      if(!context.skipAck)selected.active_index=options.body.index;
      return {};
    }};
  $("indexes").value="new";
  vm.runInNewContext(script.slice(script.indexOf("async function mutate("), script.indexOf("function preferredIndex(")) +
    script.slice(script.indexOf("let bindingBusy"), script.indexOf("let symbolState;")) +
    script.slice(script.indexOf('$("bind").onclick'),script.indexOf('$("disconnect").onclick')) + "renderBinding();",context);
  return {nodes,$,selected,state,latest,requests,context,click:$("upload-bind").onclick};
}

test("remote toolbar waits for click and sends a single bind with fresh revisions", async () => {
  assert.match(html,/id="upload-bind"[^>]*>上传并绑定索引/);
  const {nodes,$,requests,click}=fixture();
  assert.equal($("upload-bind").hidden,false);
  assert.equal($("upload-bind").disabled,false);
  assert.equal($("bind").hidden,true);
  assert.equal(requests.length,0);
  await Promise.all([click(),click()]);
  assert.equal(requests.length,1);
  const body=requests[0];
  assert.deepEqual([body.action,body.index,body.device_id,body.session_id,body.base_revision,body.edge_revision],
    ["bind","new","edge","s",7,8]);
  assert.equal($("upload-bind").disabled,true);
  assert.match(nodes.message,/已同步并绑定/);
});

test("missing or wrong build, changed session and active recording prevent binding", async () => {
  const {state,context,$,latest,click,requests}=fixture();
  state.indexes=[old];
  context.renderBinding();
  assert.equal($("import-index").hidden,false);
  assert.equal($("upload-bind").hidden,true);
  await assert.rejects(click(),/不匹配/);
  state.indexes.push(current);
  latest.recording.active=true;
  await assert.rejects(click(),/录制/);
  latest.recording.active=false;
  latest.devices[0].session_id="other";
  await assert.rejects(click(),/变化/);
  assert.equal(requests.length,0);
});

test("unconfirmed binding does not report success",async()=>{
  const {context,click,nodes}=fixture();
  context.skipAck=true;
  await assert.rejects(click(),/未确认/);
  assert.equal(nodes.message,undefined);
});
