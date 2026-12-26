const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const loadWebModule = require("./web-import");
const root = path.join(__dirname, "../../gateway/smartcar_debug/web");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
let choose, createDeviceManager, createWorkspaceClient;
test.before(async () => {
  ({preferredIndex: choose, createDeviceManager} = await loadWebModule("device-manager"));
  ({createWorkspaceClient} = await loadWebModule("workspace-client"));
});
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
  const context = {
    state, $, recordingBusy: () => false, device: () => selected, client: "demo",
    notice: message => {nodes.message = message;},
    run: fn => fn(),
    fetcher: async (path, options) => {
      assert.equal(path, "./api/v1/workspace");
      if (options.method === "GET") return Response.json(latest);
      const body = JSON.parse(options.body);
      requests.push(body);
      if (!context.skipAck) selected.active_index = body.index;
      return Response.json({});
    },
  };
  $("indexes").value = "new";
  Object.assign(context, createWorkspaceClient(context));
  Object.assign(context, createDeviceManager(context));
  context.renderBinding();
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

test("Linux 车控程序负责注册变量，本地和远程都不能用 ELF 替换活动索引", async () => {
  for (const connection of [{source:"local", transport:"local_socket"},
    {source:"remote", transport:"remote", source_transport:"local_socket"}]) {
    const {context, selected, requests, $, click} = fixture();
    Object.assign(selected, connection, {active_index:current.digest});
    $("indexes").value = old.digest;
    context.renderBinding();
    assert.equal($("bind").hidden, true);
    assert.equal($("upload-bind").hidden, true);
    assert.equal($("edge-upload").hidden, true);
    assert.equal($("file").disabled, false);
    assert.equal($("registration-help").hidden, false);
    assert.equal($("return-to-registered").hidden, false);
    assert.match($("index-state").value,/离线预览/);
    assert.equal(choose(selected, [old, current], old.digest), current.digest);
    await assert.rejects(click(), /车控程序/);
    assert.equal(requests.length, 0);
  }
});

test("同机 Edge 在首次连接前就显示重连，Host 保留串口入口", () => {
  const {state,context,$,selected}=fixture();
  state.snapshot.managed={transport:"local_socket",paused:true};
  Object.assign(selected,{online:false,source:"local",transport:"local_socket"});
  context.renderBinding();
  for(const id of ["scan","connect","serial-picker","bind","upload-bind"]) assert.equal($(id).hidden,true);
  assert.equal($("recover-local").hidden,false);
  assert.match($("index-state").value,/暂停/);
  selected.online=true;
  context.renderBinding();
  assert.equal($("recover-local").hidden,true);
  assert.equal($("disconnect").hidden,false);
  state.snapshot.managed={configured:false};
  Object.assign(selected,{source:"remote",transport:"remote",source_transport:"local_socket"});
  context.renderBinding();
  assert.equal($("scan").hidden,false);
  assert.equal($("recover-local").hidden,true);
});

function uploadFixture() {
  const {$,nodes,state,selected,latest}=fixture();
  const uploaded=[],viewed=[];
  const env={$,state,device:()=>state.snapshot.devices.find(d=>d.device_id===state.snapshot.selected),
    run:fn=>fn(),notice:text=>{nodes.message=text;},
    options:(element,items,value)=>{element.value=value;},viewIndex:async key=>viewed.push(key),
    api:async(path,options)=>{
      if(path==="workspace")return env.preflight ? env.preflight() : latest;
      if(path==="indexes")return env.list ? env.list() : [old,current,second];
      uploaded.push([path,options.method,options.body.name,options.raw]);
      if(env.reply && path.includes("/edge/"))return env.reply();
      return {digest:path==="indexes/elf"?old.digest:second.digest,variables:[]};
    }};
  const manager=createDeviceManager(env), input=$("edge-file");
  manager.renderBinding();
  const pick=(name="demo.axf")=>{input.onclick();input.files=[{name}];};
  return {$,nodes,state,selected,latest,uploaded,viewed,manager,input,pick,env};
}

test("车端离线即使保留旧会话也不能直传，本机照常解析",async()=>{
  const {$,selected,manager,input,pick,uploaded,viewed}=uploadFixture();
  pick();
  selected.online=false;
  manager.renderBinding();
  assert.equal(input.disabled,true);
  assert.equal($("upload-bind").disabled,true);
  assert.equal($("file").disabled,false);
  assert.match($("edge-upload").title,/重连/);
  await assert.rejects(input.onchange(),/未上传/);
  $("file").files=[{name:"local.axf"}];
  await $("file").onchange();
  assert.deepEqual(uploaded,[["indexes/elf","POST","local.axf",true]]);
  assert.deepEqual(viewed,["old"]);
});

test("文件选择期间切换设备、会话、构建或 Host 后不能改投其他目标，切回也需重选",async()=>{
  for(const change of [
    ({state})=>{state.snapshot.instance_id="new-host";},
    ({state})=>{state.snapshot.workspace_id="new-workspace";},
    ({selected})=>{selected.session_id="new-session";},
    ({selected})=>{selected.build_id="new-build";},
    ({selected})=>{selected.source_transport="local_socket";},
    ({selected,state})=>{state.snapshot.devices.push({...selected,device_id:"other"});state.snapshot.selected="other";},
    ({selected,manager})=>{selected.online=false;manager.renderBinding();selected.online=true;},
    ({state,manager})=>{state.snapshot.instance_id="other";manager.renderBinding();state.snapshot.instance_id="gw";},
    ({input})=>{input.oncancel();},
  ]){
    const f=uploadFixture();
    f.pick();
    change(f);
    f.manager.renderBinding();
    await assert.rejects(f.input.onchange(),/未上传/);
    assert.deepEqual(f.uploaded,[]);
  }
});

test("直传先核对网关最新快照，过期、断线或查询期间切换均禁止 POST",async()=>{
  for(const change of [
    f=>{f.latest.devices[0].online=false;},
    f=>{f.latest.devices[0].session_id="s2";},
    f=>{f.latest.instance_id="restarted";},
    f=>{f.latest.selected="another";},
    f=>{f.selected.session_id="s2";},
  ]) {
    const f=uploadFixture();
    f.env.preflight=async()=>{change(f);return f.latest;};
    f.pick();
    await assert.rejects(f.input.onchange(),/未上传/);
    assert.deepEqual(f.uploaded,[]);
  }
});

test("手动直传 ELF、AXF 及 JSON 保留文件和目标参数，普通快照更新不会取消上传",async()=>{
  for(const name of ["car.elf","car.AXF","car.JSON"]){
    const f=uploadFixture();
    f.pick(name);
    f.state.snapshot.revision++;
    f.manager.renderBinding();
    await f.input.onchange();
    const kind=name.endsWith(".JSON")?"import":"elf";
    assert.deepEqual(f.uploaded,[[`indexes/edge/${kind}?device_id=edge&session_id=s`,"POST",name,true]]);
    assert.deepEqual(f.viewed,["second"]);
    assert.match(f.nodes.message,/当前绑定未变更/);
    assert.equal(f.input.value,"");
    assert.equal(f.input.disabled,false);
  }
});

test("车端迟到回包不能改写新目标或本机导入的索引",async()=>{
  for(const stage of ["reply","list","local"]){
    const f=uploadFixture();
    let resolve,arrive;
    const pause=new Promise(done=>{resolve=done;});
    const waiting=new Promise(done=>{arrive=done;});
    f.env[stage==="list"?"list":"reply"]=()=>{arrive();return pause;};
    f.pick();
    const upload=f.input.onchange();
    await waiting;
    assert(f.input.disabled);
    assert(!f.$("file").disabled);
    if(stage==="local"){
      f.$("file").files=[{name:"offline.axf"}];
      await f.$("file").onchange();
    } else {
      f.selected.session_id="next";
      f.manager.renderBinding();
    }
    resolve(stage==="list"?[second]:{digest:second.digest,variables:[]});
    await upload;
    assert.deepEqual(f.viewed,stage==="local"?["old"]:[]);
    assert.doesNotMatch(f.nodes.message,/车端网关已导入/);
  }
});
