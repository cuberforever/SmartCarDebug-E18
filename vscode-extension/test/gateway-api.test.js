const test=require("node:test");
const assert=require("node:assert/strict");
const Module=require("node:module");
const api=require("../gateway-api");
const original=Module._load;
const mock={
  window:{registerWebviewViewProvider:()=>({}),showWarningMessage:async()=>undefined},
  workspace:{getConfiguration:()=>({get:(_,fallback)=>fallback})}
};
Module._load=function(name,...args){return name==="vscode"?mock:original.call(this,name,...args);};
const {GatewayWatch}=require("../gateway-watch");
const {Dashboard}=require("../dashboard");
Module._load=original;

function snapshot(){
  return {selected:"edge-a",revision:14,groups_revision:91,recording:{active:false},
    devices:[{device_id:"edge-a",source:"remote",transport:"remote",online:true,session_id:"mcu",edge_revision:6,build_id:"fw",active_index:"idx"},
      {device_id:"local",source:"local",online:true,session_id:"usb",active_index:"idx"}],
    device_schemes:{"edge-a":{names:["A"],active:"A",active_id:"uuid",groups_revision:3,groups:[
      {id:"temp",name:"速度",enabled:false,variables:{a:50},log_sites:["1:2"],log_period_ms:30,log_alarm:true},
      {id:"b",name:"方向",variables:{a:25,b:10},log_sites:[]}
    ]}}};
}
function host(t,handler){
  const old=global.fetch;
  t.after(()=>{global.fetch=old;});
  const calls=[];
  global.fetch=async(url,opts)=>{
    const path=url.split("/api/v1/")[1],body=opts.body&&JSON.parse(opts.body);
    calls.push({path,body});
    const [status,json]=handler(path,body);
    return {ok:status===200,status,json:async()=>structuredClone(json)};
  };
  return Object.assign(Object.create(GatewayWatch.prototype),{
    snapshot:snapshot(),health:{mode:"host"},index:{digest:"idx",variables:[{key:"a"},{key:"b"}]},
    changed:{fire(){}},temporaryWatch:new Map(),latest:{},logs:{switchSession(){}},view:{},
    refresh:async()=>{},calls
  });
}

test("workspace · selected remote, explicit local and missing targets",()=>{
  const snap=snapshot();
  const body=api.envelope(snap,"client","groups_apply");
  assert.deepEqual([body.base_revision,body.edge_revision,body.base_groups_revision],[14,6,3]);
  assert.equal(api.envelope(snap,"client","scheme_load").device_id,"edge-a");
  const local=api.envelope(snap,"client","scheme_load",{device_id:"local"});
  assert.equal(local.session_id,"usb");
  assert.equal(local.edge_revision,undefined);
  assert.throws(()=>api.envelope(snap,"client","scheme_load",{device_id:"gone"}),{status:404});
  delete snap.device_schemes["edge-a"].groups_revision;
  assert.throws(()=>api.envelope(snap,"client","groups_apply"),{status:409});
  delete snap.devices[0].edge_revision;
  assert.throws(()=>api.envelope(snap,"client","record_start"),{status:409});
  assert.equal(api.envelope(snap,"client","watch_renew").base_revision,14);
});

test("409 · fetch new workspace and never replay",async t=>{
  const fresh=snapshot();
  fresh.devices[0].edge_revision=8;
  fresh.device_schemes["edge-a"].groups_revision=5;
  const h=host(t,(_,body)=>body?[409,{detail:"版本已更新",snapshot:snapshot()}]:[200,fresh]);
  await assert.rejects(h.change("groups_apply",{groups:[]}),{status:409,conflict:true});
  assert.equal(h.selected().edge_revision,8);
  assert.equal(h.schemeOptions().groups_revision,5);
  assert.deepEqual(h.calls.map(x=>[x.path,x.body?.action]),[["workspace","groups_apply"],["workspace",undefined]]);
  await assert.rejects(h.change("scheme_load",{device_id:"gone"}),{status:404});
  assert.equal(h.calls.filter(x=>x.body).length,1);
});

test("scheme actions, disabled group members, order and LOG survive full-list edits",async t=>{
  const h=host(t,()=>[200,{}]);
  const view=new Dashboard({},h);
  const act=m=>view.act({revision:14,groupsRevision:3,edge:6,...m});
  for(const action of ["createPlan","load","savePlan","copyPlan","renamePlan"])await act({action,name:"B"});
  assert.deepEqual(h.calls.map(x=>x.body.action),["scheme_create","scheme_load","scheme_save","scheme_copy","scheme_rename"]);
  assert.equal(h.calls[3].body.source,"A");
  assert.equal(h.calls[4].body.scheme_id,"uuid");
  await act({action:"period",key:"a",group:"temp",named:true,period:15});
  const {body}=h.calls.at(-1);
  assert.equal(body.action,"groups_apply");
  assert.equal(body.groups.length,2);
  assert.deepEqual(body.groups[0],{...h.schemeOptions().groups[0],order:0,build_id:"fw",variables:{a:15}});
  assert.equal(body.groups[1].variables.b,10);
  await act({action:"groupSettings",group:"temp",move:1});
  assert.deepEqual(h.calls.at(-1).body.groups.map(g=>g.id),["b","temp"]);
  await act({action:"groupSettings",group:"temp",enabled:true,site:"1:2",alarm:false});
  assert.deepEqual(h.calls.at(-1).body.groups[0].log_sites,[]);
  await assert.rejects(act({action:"group",groupsRevision:2,name:"x"}),{status:409});
  assert.throws(()=>h.changeWatch("a",20,false),/订阅组/);
});

test("组开关独立，共享变量去重，取消手动监听不删除组成员",async t=>{
  const h=host(t,(_,body)=>[200,body.action==="groups_apply"?
    {...h.snapshot,type:"snapshot",device_schemes:{"edge-a":{...h.schemeOptions(),groups:body.groups}}}:
    {type:"temporary_watch",entries:body.period===null?{}:{a:100}}]);
  const view=new Dashboard({},h);
  const group=h.schemeOptions().groups[0];
  Object.assign(group,{log_enabled:false,default_enabled:false,default_log_enabled:true});
  const set=fields=>view.group({action:"groupSettings",group:"temp",...fields});
  await h.changeWatch("a",100,true);
  assert.equal(h.calls[0].body.shared,true);
  await set({enabled:true});
  assert.equal(h.schemeOptions().groups[0].log_enabled,false);
  assert.deepEqual(h.rows().map(r=>[r.key,r.temporary,r.persistent]),[["a",100,25],["b",undefined,10]]);
  await h.removeTemporary("a");
  assert.equal(h.rows()[0].persistent,25);
  await set({log_enabled:true,default_enabled:true,default_log_enabled:false});
  assert.equal(h.schemeOptions().groups[0].enabled,true);
  await set({enabled:false});
  assert.deepEqual(h.schemeOptions().groups[0].variables,{a:50});
  assert.deepEqual(h.schemeOptions().groups[0].log_sites,["1:2"]);
  assert.equal(h.schemeOptions().groups[0].log_enabled,true);
  assert.equal(h.schemeOptions().groups[0].default_enabled,true);
  assert.equal(h.schemeOptions().groups[0].default_log_enabled,false);
});

test("temporary lease · isolated per session, renew then release",async t=>{
  const h=host(t,(_,body)=>[200,{type:"temporary_watch",entries:body.period===null?{}:{a:100}}]);
  await h.changeWatch("a",100,true);
  await h.change("watch_renew");
  assert.equal(h.rows().find(x=>x.key==="a").temporary,100);
  const old=h.snapshot;
  h.snapshot=snapshot();h.selected().session_id="next";
  assert.equal(h.rows().find(x=>x.key==="a")?.temporary,undefined);
  await h.releaseTemporary(old);
  assert.deepEqual(h.calls.map(c=>c.body.action),["watch_temporary","watch_renew","watch_temporary"]);
  assert.equal(h.calls.at(-1).body.session_id,"mcu");
  assert.equal(h.calls.at(-1).body.period,null);
  assert.equal(h.temporaryWatch.size,0);
});

test("record · Host start and Edge-local workspace IDs, fresh revisions and local Host guard",async t=>{
  const fresh=snapshot();
  fresh.revision=17;fresh.devices[0].edge_revision=9;
  const h=host(t,(path,body)=>[200,path==="devices"?fresh.devices:body?
    {active:body.action==="record_start",session_id:"rec",device_id:"edge-a"}:fresh]);
  await h.record(true);
  const start=h.calls.at(-1).body;
  assert.equal(start.base_revision,17);
  assert.equal(start.edge_revision,9);
  assert.equal(h.recordings.get("edge-a").request_id,start.request_id);
  fresh.recording={active:true,session_id:"rec",device_id:"serial-local"};
  assert.equal(h.recordingIssue(h.selected(),fresh.recording),"");
  await assert.rejects(h.record(false,"other"),{status:409});
  fresh.revision++;fresh.devices[0].edge_revision++;
  await h.record(false,"rec");
  assert.equal(h.calls.at(-1).body.base_revision,18);
  assert.equal(h.calls.at(-1).body.edge_revision,10);
  assert.equal(h.recordings.size,0);
  assert.deepEqual(h.calls.filter(c=>c.body).map(c=>c.body.action),["record_start","record_stop"]);
  fresh.selected="local";
  await assert.rejects(h.record(true),/仅限/);
  assert(api.canRecord({mode:"edge"},fresh.devices[1]));
});

test("record · reject missing ownership, replaced recording, new MCU and offline devices",async t=>{
  const fresh=snapshot();
  let live=fresh.devices;
  const h=host(t,(path,body)=>[200,path==="devices"?live:body?{active:true,session_id:"mine"}:fresh]);
  fresh.recording={active:true,session_id:"other"};
  await assert.rejects(h.record(false,"other"),/归属/);
  fresh.recording={active:false};
  await h.record(true);
  fresh.recording={active:true,session_id:"other"};
  await assert.rejects(h.record(false,"other"),/替换/);
  fresh.recording.session_id="mine";
  live=[{...fresh.devices[0],session_id:"new"}];
  await assert.rejects(h.record(false,"mine"),/切换/);
  live=fresh.devices;
  live[0].online=false;
  await assert.rejects(h.record(false,"mine"),/连接/);
  live[0].online=true;
  h.selected().session_id=live[0].session_id="new";
  await assert.rejects(h.record(false,"mine"),/MCU/);
  assert.deepEqual(h.calls.filter(x=>x.body).map(x=>x.body.action),["record_start"]);
});

test("record · malformed, stale and ambiguous starts never establish ownership",async t=>{
  const fresh=snapshot();
  fresh.recording.session_id="old";
  let response;
  const h=host(t,(path,body)=>body?response:[200,path==="devices"?fresh.devices:fresh]);
  for(response of [[200,{active:true}],[200,{active:true,session_id:"old"}],
    [200,{active:true,session_id:"new",device_id:"other"}],[500,{}]]){
    await assert.rejects(h.record(true));
    assert.equal(h.recordings.size,0);
  }
  assert.equal(h.calls.filter(x=>x.body).length,4);
});

test("record · 409 revalidates ownership, stop must confirm same session",async t=>{
  const fresh=snapshot();
  let replace=false,first=true;
  const h=host(t,(path,body)=>{
    if(!body)return [200,path==="devices"?fresh.devices:fresh];
    if(body.action==="record_start")return [200,{active:true,session_id:"mine"}];
    if(first||replace){
      first=false;
      fresh.revision++;
      fresh.devices[0].edge_revision++;
      if(replace)fresh.recording.session_id="other";
      return [409,{}];
    }
    return [200,{active:false,session_id:"wrong"}];
  });
  await h.record(true);
  fresh.recording={active:true,session_id:"mine"};
  await assert.rejects(h.record(false,"mine"),/停止响应/);
  replace=true;
  await assert.rejects(h.record(false,"mine"),/会话已变化/);
  const stops=h.calls.filter(x=>x.body?.action==="record_stop");
  assert.deepEqual(stops.map(x=>[x.body.base_revision,x.body.edge_revision]),[[14,6],[15,7],[15,7]]);
  assert.notEqual(stops[0].body.request_id,stops[1].body.request_id);
});

test("history · route probe, paging, CSV, downsampling and HTTP errors",async()=>{
  const paths=[];
  const get=async path=>{paths.push(path);return {sessions:[],total:0,page:1,page_size:1,has_more:false};};
  assert(await api.probeHistory(get,"edge-a"));
  assert.equal(await api.probeHistory(async()=>({}),"edge-a"),false);
  for(const route of ["sessions","detail","segments","events","params","stats","samples"])
    await api.history(get,"edge-a",{route,session:"rec",keys:["a","b"],page:2});
  assert.match(paths[2],/^history\/sessions\/rec\?device_id=edge-a$/);
  const params=new URLSearchParams(paths.at(-1).split("?")[1]);
  assert.equal(params.get("var_keys"),"a,b");
  assert.equal(params.get("page"),"2");
  assert.equal(params.get("max_points"),"300");
  for(const status of [404,422])await assert.rejects(api.history(async()=>{throw api.failure(status);},"d",{route:"samples",session:"rec"}),status===404?/会话不存在/:/查询参数错误/);
});

test("VOFA · local selected device only, select/start/stop and verify by reading",async t=>{
  const fresh=snapshot();
  fresh.selected="local";
  const status={active:false,device_id:"local"};
  const h=host(t,(path,body)=>{
    if(path==="workspace")return [200,fresh];
    if(body?.keys)status.selection={wave:{keys:body.keys}};
    if(body?.action==="start")status.active=true;
    if(body?.action==="stop")status.active=false;
    return [200,status];
  });
  await assert.rejects(h.vofaCommand("start",h.selected(),["a"]),/本机/);
  assert.equal(h.calls.length,0);
  h.snapshot=fresh;
  for(const action of ["select","start","stop"])await h.vofaCommand(action,h.selected(),["a"]);
  assert.deepEqual(h.calls.filter(x=>x.body).map(x=>x.body.action),["select","start","stop"]);
  h.health.mode="edge";
  await assert.rejects(h.vofaCommand("select",h.selected(),["a"]),/本机/);
});

test("device status, reconnect only, no replay",async t=>{
  const h=host(t,(path)=>[200,path==="workspace"?snapshot():{managed:{paused:false}}]);
  const d=h.selected();
  assert.equal(api.status().label,"网关不可达");
  for(const state of ["idle","stale"])assert(api.status(h.snapshot,{...d,sample_state:state}).label.includes(state));
  assert.equal(api.status(h.snapshot,{...d,online:false}).label,"MCU 离线");
  await h.reconnect(d);
  assert.deepEqual(h.calls.map(x=>x.path),["workspace","devices/edge-a/reconnect"]);
});

test("plan JSON round trip, malformed containers, delete confirmation",async t=>{
  const h=host(t,()=>[200,{}]),calls=[];
  const doc={format:"smartcar-scheme",version:1,scheme:{name:"A",groups:{dev:[{variables:{a:10}}]},vofa:{wave:{keys:["a"]}}}};
  let contents;
  mock.window.showSaveDialog=async()=>"plan";
  mock.window.showOpenDialog=async()=>["plan"];
  mock.window.showInputBox=async()=>"imported";
  mock.workspace.fs={writeFile:async(_,data)=>{contents=data;},readFile:async()=>contents};
  const view=new Dashboard({workspaceState:{update:async()=>{}}},h,async(path,opts)=>{
    calls.push({path,body:opts?.body});
    return path==="workspace"?h.snapshot:doc;
  });
  await view.plan({action:"exportPlan"});
  assert.equal(calls[0].path,"schemes/export?device_id=edge-a&name=A");
  await view.plan({action:"importPlan"});
  assert.deepEqual(calls.at(-1),{path:"schemes/import",body:{document:doc,name:"imported",device_id:"edge-a"}});
  for(const scheme of [{groups:[]},{groups:{dev:[null]}},{vofa:{wave:null}}]){
    contents=Buffer.from(JSON.stringify({...doc,scheme}));
    await assert.rejects(view.plan({action:"importPlan"}),/格式错误/);
  }
  assert.equal(calls.length,3);
  const originalWarning=mock.window.showWarningMessage;
  t.after(()=>{mock.window.showWarningMessage=originalWarning;});
  await view.plan({action:"deletePlan"});
  assert.equal(h.calls.length,0);
  mock.window.showWarningMessage=async()=>"删除";
  await view.plan({action:"deletePlan"});
  assert.equal(h.calls.at(-1).body.action,"scheme_delete");
});

test("inline Flash request stops on cancelled confirmation or missing control",async t=>{
  const h=host(t,path=>[200,path==="latest"?{"edge-a":{session_id:"mcu",values:{a:1}}}:{}]);
  h.selected().param_flash=true;
  const row={key:"a",writable:true,name:"a"},input={value:"2",persist:true,version:0};
  const originalWarning=mock.window.showWarningMessage;
  t.after(()=>{mock.window.showWarningMessage=originalWarning;});
  await h.write(row,input);
  assert(!h.calls.some(x=>x.body));
  mock.window.showWarningMessage=async message=>{
    assert.match(message,/Flash/);
    return "写入";
  };
  await assert.rejects(h.write(row,input),/控制权/);
  assert.deepEqual(h.calls.filter(x=>x.body).map(x=>x.body.action),["control"]);
});

test("a status-only refresh is upgraded once when the monitor becomes visible",async t=>{
  const h=host(t,()=>[200,{}]);
  delete h.refresh;
  const calls=[];
  let release;
  h.refreshState=async statusOnly=>{
    calls.push(statusOnly);
    if (statusOnly) await new Promise(resolve=>{release=resolve;});
  };
  const background=h.refresh(true), full=h.refresh(false), extra=h.refresh(false);
  release();
  await Promise.all([background,full,extra]);
  assert.deepEqual(calls,[true,false]);
});

test("a stale background snapshot cannot revert a workspace change or resurrect old samples",async t=>{
  const h=host(t,()=>[200,{}]);
  h.statusBar={};
  let release;
  const stale=snapshot();
  const fresh=snapshot();
  fresh.type="snapshot"; fresh.revision++; fresh.selected="local";
  global.fetch=async(url,{method})=>{
    const route=url.split("/api/v1/")[1];
    if(route==="workspace"&&method==="GET")await new Promise(resolve=>{release=resolve;});
    const data=route==="health"?{service:"smartcar-debug",api_version:1,mode:"host",mcu_handshake:"v2-direct"}:
      route==="workspace"?(method==="POST"?fresh:stale):route==="latest"?{"edge-a":{session_id:"mcu",values:{a:999}}}:{};
    return {ok:true,json:async()=>structuredClone(data)};
  };
  const refresh=h.refreshState(false);
  await h.change("select",{device_id:"local"},h.snapshot,false);
  release();await refresh;
  assert.equal(h.snapshot.selected,"local");
  assert.equal(h.snapshot.revision,fresh.revision);
  assert.equal(h.latest.a,undefined);
});

test("LOG bulk changes reject a reset between rendering and reading the remote catalog",async t=>{
  const h=host(t,()=>[200,{}]);
  const view=new Dashboard({},h);
  view.scope="edge";
  const changes=[];
  h.logs={
    read:async device_id=>({device_id,session_id:"replacement",sites:[{id:41}],temporary:[41]}),
    update:async(...args)=>changes.push(args)
  };
  await assert.rejects(view.logSetAll(false),{status:409});
  await assert.rejects(view.logSetAll(true),{status:409});
  await assert.rejects(view.logTempSettings({period:51}),{status:409});
  assert.deepEqual(changes,[]);
});

test("late LOG responses cannot be published after a device switch",async t=>{
  const h=host(t,()=>[200,{}]);
  const view=new Dashboard({},h);
  view.scope="before";view.log={device_id:"edge-a",session_id:"mcu",sites:[]};
  const logs={device_id:"edge-a",session_id:"mcu",sites:[{id:8}],temporary:[],temporary_rules:{period_ms:25,alarm:true}};
  let sent;
  h.logs={
    read:async()=>logs,
    update:async(current,action,body)=>{
      sent={action,body};
      h.snapshot={...h.snapshot,selected:"local"};view.scope="after";
      view.log={device_id:"local",session_id:"usb",sites:[]};
      return {...logs,temporary:body.sites};
    }
  };
  await assert.rejects(view.logToggle(8,true),{status:409});
  assert.deepEqual(sent,{action:"select",body:{sites:[8],period_ms:25,alarm:true}});
  assert.equal(view.log.device_id,"local");
});

test("dashboard auxiliary poll discards a late renew after an asynchronous session switch",async t=>{
  const h=host(t,()=>[200,{}]);
  const view=new Dashboard({},h,async()=>({records:[{name:"old"}]}));
  view.scope="before";view.update=()=>{};
  const logs={device_id:"edge-a",session_id:"mcu",sites:[{id:8}],temporary:[8]};
  h.logs={
    read:async()=>logs,
    update:async()=>{
      view.scope="after";
      h.snapshot={...h.snapshot,selected:"local"};
      view.log=undefined;view.flash.invalidate();
      return logs;
    }
  };
  await view.aux(h.selected());
  assert.equal(view.log,undefined);
  assert.deepEqual(view.flash.state,{});
});

test("Linux registered programs skip MCU Flash queries for local and remote connections",async t=>{
  const h=host(t,()=>[200,{}]);
  const calls=[];
  const view=new Dashboard({},h,async route=>{calls.push(route);return {};});
  view.update=()=>{};
  h.logs={read:async id=>({device_id:id,session_id:h.selected().session_id,sites:[],temporary:[]})};
  for (const [selected,field] of [["edge-a","source_transport"],["local","transport"]]) {
    h.snapshot.selected=selected;
    h.selected()[field]="local_socket";
    view.flash.expand({visible:true},true);
    await view.aux(h.selected());
    await view.flash.sync(true);
    assert.equal(view.flash.state.ledger,undefined);
  }
  assert.deepEqual(calls,[]);
});

test("direct workspace responses immediately discard mismatched samples and bound variables",async t=>{
  const h=host(t,()=>[200,{}]);
  assert(h.rows().length>0);
  h.latest={a:42};
  const another=snapshot();
  another.devices[0].active_index="other";
  h.adoptSnapshot(another);
  assert.deepEqual(h.latest,{});
  assert.equal(h.index,undefined);
  assert.deepEqual(h.rows(),[]);
  assert.equal(h.byKey,undefined);
  h.latest={b:12};
  h.adoptSnapshot(undefined);
  assert.equal(h.selected(),undefined);
  assert.deepEqual(h.latest,{});
});

test("stale write confirmation after a session change cannot acquire control on another target",async t=>{
  const h=host(t,path=>[200,path==="latest"?{"edge-a":{session_id:"mcu",values:{a:1}}}:{}]);
  const originalWarning=mock.window.showWarningMessage;
  t.after(()=>{mock.window.showWarningMessage=originalWarning;});
  mock.window.showWarningMessage=async()=>{
    h.adoptSnapshot({...snapshot(),selected:"local"});
    return "写入";
  };
  await assert.rejects(h.write({key:"a",writable:true,name:"a"},{value:"2",version:0}),/已切换/);
  assert(!h.calls.some(x=>x.body));
});

test("a late temporary watch response from another session cannot extend the selected lease",async t=>{
  const h=host(t,()=>[200,{type:"temporary_watch",device_id:"edge-a",session_id:"old",entries:{a:20}}]);
  await h.change("watch_renew",{},h.snapshot,false);
  assert.equal(h.temporaryWatch.size,0);
});

test("cursor log selection cannot reuse the same numeric site on the next device",async t=>{
  const h=host(t,()=>[200,{}]);
  const view=new Dashboard({},h);
  const source={device_id:"edge-a",session_id:"mcu",sites:[{id:3}],temporary:[]};
  h.snapshot.selected="local";
  h.logs={update:async()=>assert.fail("must not write a stale subscription")};
  await assert.rejects(view.logToggle(3,true,source),{status:409});
});
