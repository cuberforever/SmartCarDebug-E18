"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {AnnotationAI} = require("../annotation-ai");
const {AnnotationJobs} = require("../annotation-jobs");
const {budget} = require("../annotation-input");

const root = "annotation-ai";
const jobs = root + "/jobs";
const id = "d".repeat(32);
const itemRoute = jobs + "/" + id;
const scope = {device_id:"edge/车 A",session_id:"session/1",build_id:"b".repeat(32),index_digest:"f".repeat(64)};
const target = {build_id:scope.build_id,index_digest:scope.index_digest,var_key:"speed"};
const source = ["// 从编码器读数换算","float speed;","int duty;","const char *private_text;"];
const config = {configured:true,model:"test/cloud",endpoint_host:"model.invalid",local:false,remote:true,
  max_items:8192,max_snippets:64,batch_size:12,allow_source:false};

function job(extra={}) {
  return {...scope,job_id:id,mode:"fill",state:"done",total:1,processed:1,ready:0,saved:1,
    skipped:0,failed:0,undone:0,model:config.model,can_undo:true,...extra};
}

function fixture() {
  const calls=[], info=[], warnings=[], picks=[], reports=[], tokens=[], redraws=[];
  const doc={uri:{scheme:"file"},fileName:"/repo/src/main.c",lineCount:source.length,
    languageId:"c",isDirty:false,version:1,lineAt(i){f.reads++;return {text:source[i]};}};
  const device={device_id:scope.device_id,session_id:scope.session_id,active_index:scope.index_digest,
    online:true,source:"remote",source_transport:"local_socket",build_id:scope.build_id};
  const saved=new Set(["existing"]), drafts=new Set(["draft"]);
  const variables=["existing","draft","speed","duty","other"].map((key,i)=>({
    key,name:key,file:i===4?"other.c":"main.c",line:i===2?2:3,address:0x20000104+i*4,type_name:"float",
    value:12345,writable:false,readable:true,
  }));
  const host={
    snapshot:{instance_id:"host-A"},selected:()=>device,index:{variables},annotationAvailable:true,
    health:{capabilities:["annotations","annotation_ai"]},
    annotationContext:()=>({build_id:device.build_id,index_digest:device.active_index}),
    rows:()=>[{key:"speed",temporary:20},{key:"duty",plot:10},{key:"draft",persistent:100}],
    changed:{fire(){redraws.push(f.ai.busy);}},refresh:async()=>{},
    refreshAnnotations:async()=>{f.refreshes++;return {...host.annotationContext(),available:true};},
    annotationSummary:key=>saved.has(key)?{var_key:key,provenance:"manual",revision:1}:null,
    view:{annotations:{hasDraft:(context,key)=>drafts.has(key),refreshClean(){f.repaints++;}}},
  };
  const vscode={
    workspace:{isTrusted:true,getWorkspaceFolder:()=>({name:"test"})},ProgressLocation:{Notification:15},
    window:{
      activeTextEditor:{document:doc},
      async showInformationMessage(message,opts,...choices) {
        info.push({message,opts,choices});
        if(opts?.modal)return f.confirm?.(message,opts,choices);
      },
      async showWarningMessage(message,opts,...choices) {
        warnings.push({message,opts,choices});
        return f.warning?.(message,opts,choices);
      },
      async showQuickPick(items,opts) {
        picks.push({items,opts});
        return f.pick?.(items,opts);
      },
      async withProgress(opts,run) {
        assert.equal(opts.cancellable,true);
        assert.equal(opts.location,15);
        const token={isCancellationRequested:false};tokens.push(token);
        return run({report(value){reports.push(value);f.progress?.(token,value);}},token);
      },
    },
  };
  const runtime={
    endpoint:()=>"http://127.0.0.1:39552",
    async request(route,options) {
      assert.equal(options.url,"http://127.0.0.1:39552");
      assert.ok(route===root||route.startsWith(jobs),"only allow annotation routes");
      assert.equal(options.headers,undefined);
      calls.push({route,...options});
      if(route===root)return f.config;
      return f.reply(route,options);
    },
  };
  const f={calls,info,warnings,picks,reports,tokens,redraws,doc,device,saved,drafts,host,vscode,runtime,
    config:{...config},reads:0,refreshes:0,repaints:0,delays:0,
    confirm:(_m,_o,choices)=>choices[0],pick:items=>items[0],
    reply(route){if(route===jobs)return job();throw Error("unexpected "+route);},
  };
  f.ai=new AnnotationAI(host,runtime,vscode,async()=>{f.delays++;});
  f.posts=()=>calls.filter(c=>c.method==="POST");
  return f;
}

test("AI fill · sends only scoped keys, pins the cloud model, skips existing notes and drafts",async()=>{
  const f=fixture();
  f.pick=items=>items.find(i=>i.label==="全部未标注变量");
  f.reply=(route,options)=>{
    assert.equal(route,jobs);
    assert.deepEqual(options.body,{...scope,var_keys:["speed","duty","other"],mode:"fill",
      model:config.model,endpoint_host:config.endpoint_host});
    return job({total:3,saved:3,processed:3});
  };
  await f.ai.run("batch");
  assert.equal(f.reads,0);
  assert.equal(f.posts().length,1);
  assert.match(f.info[0].opts.detail,/外部模型 · model\.invalid · test\/cloud/);
  assert.match(f.info[0].opts.detail,/不发送实时值/);
  assert.match(f.info[0].opts.detail,/最多调用模型 1 次.*预览也可能计费/);
  assert.match(f.info.at(-1).message,/已写入 3/);
  assert.equal(f.refreshes,2);
  assert.equal(f.repaints,2);
  assert.deepEqual(f.redraws,[true,false]);
  assert.equal(f.ai.busy,false);
});

test("AI scopes · current file, monitored only, single variable, existing note and draft",async()=>{
  for(const [label,expected] of [["当前文件",["speed","duty"]],["正在监听",["speed"]]]) {
    const f=fixture();
    f.pick=items=>items.find(i=>i.label===label);
    await f.ai.run("batch");
    assert.deepEqual(f.posts()[0].body.var_keys,expected);
  }
  const f=fixture();
  await f.ai.run("single",target);
  assert.deepEqual(f.posts()[0].body.var_keys,["speed"]);
  assert.equal(f.picks.length,0);
  for(const var_key of ["draft","existing"])await f.ai.run("single",{...target,var_key});
  assert.equal(f.posts().length,1);
  assert.match(f.info.at(-1).message,/已跳过/);
  await assert.rejects(f.ai.run("single",{...target,build_id:"other"}),/目标已切换/);
});

test("AI preview · pages results, escapes labels, and writes only checked blank rows",async()=>{
  const f=fixture();
  const preview=job({mode:"preview",total:3,ready:3,saved:0,can_undo:false});
  f.confirm=(_m,_o,choices)=>choices[1];
  f.pick=(items,opts)=>{
    if(!opts.canPickMany)return items.find(i=>i.label==="全部未标注变量");
    assert.equal(items.length,2);
    assert.equal(items[0].label,"转速 $ (gear)");
    assert.match(items[0].description,/rpm · #测速/);
    return [items[0]];
  };
  function item(key){return {var_key:key,name:key,state:"ready",
    fields:{display_name:"转速 $(gear)",description:"按编码器换算",unit:"rpm",tags:["测速"]}};}
  f.reply=(route,opts)=>{
    if(route===jobs){assert.equal(opts.body.mode,"preview");return preview;}
    if(route===itemRoute+"?offset=0&limit=500")return {...preview,items:[item("speed"),item("duty")]};
    if(route===itemRoute+"?offset=2&limit=500"){f.drafts.add("other");return {...preview,items:[item("other")]};}
    assert.equal(route,itemRoute+"/apply");
    assert.deepEqual(opts.body,{var_keys:["speed"]});
    return {...preview,ready:2,saved:1,can_undo:true};
  };
  const result=await f.ai.run("batch");
  assert.equal(result.saved,1);
  assert.equal(f.posts().length,2);
  assert.equal(f.reads,0);
});

test("AI cancellation · one cancel request, serialized status reads until terminal, no apply",async()=>{
  const f=fixture();
  const running=job({state:"running",total:5,processed:2,saved:2});
  f.progress=token=>{token.isCancellationRequested=true;};
  f.reply=(route,opts)=>{
    if(route===jobs)return running;
    if(route===itemRoute+"/cancel"){assert.deepEqual(opts.body,{});return running;}
    assert.equal(route,itemRoute+"?offset=0&limit=0");
    return {...running,state:"cancelled"};
  };
  const result=await f.ai.run("single",target);
  assert.equal(result.state,"cancelled");
  assert.deepEqual(f.posts().map(p=>p.route),[jobs,itemRoute+"/cancel"]);
  assert.equal(f.delays,1);
  assert.match(f.info.at(-1).message,/已取消.*已写入 2/);
  assert.equal(f.refreshes,2);
});

test("AI recent · recovers a cancelled job with scoped query and confirms undo without a configured model",async()=>{
  const f=fixture();
  f.config.configured=false;
  const previous=job({state:"cancelled"});
  f.warning=(_m,_opts,choices)=>choices[0];
  f.reply=(route,opts)=>{
    if(route.startsWith(jobs+"?")){
      assert.deepEqual(Object.fromEntries(new URLSearchParams(route.split("?")[1])),scope);
      return {jobs:[previous]};
    }
    if(route===itemRoute+"?offset=0&limit=0")
      return f.posts().length?job({undone:1,can_undo:false}):previous;
    assert.equal(route,itemRoute+"/undo");
    assert.deepEqual(opts.body,{});
    return job({state:"undoing"});
  };
  await f.ai.run("recent");
  assert.equal(f.warnings[0].opts.modal,true);
  assert.match(f.warnings[0].opts.detail,/保留人工修改/);
  assert.equal(f.calls.some(c=>c.route===root),false);
  assert.match(f.info.at(-1).message,/已撤销 1/);
});

test("AI recent · refuses cross-session results, invalid IDs and truncated previews",async()=>{
  const f=fixture(), client=new AnnotationJobs(f.host,f.runtime);
  for(const invalid of [job({job_id:"../../bad"}),job({session_id:"stale"}),job({index_digest:"other"})]) {
    f.reply=()=>({jobs:[invalid]});
    await assert.rejects(client.recent(),/不匹配/);
  }
  f.reply=()=>({...job(),items:[]});
  await assert.rejects(client.results(job(),{},{}),/分页不完整/);
  assert.equal(f.posts().length,0);
});

test("AI consent · cancel, trust, configuration, old gateway, read failures, limits",async()=>{
  const f=fixture();
  f.confirm=()=>undefined;
  await f.ai.run("single",target);
  f.vscode.workspace.isTrusted=false;
  await assert.rejects(f.ai.run("batch"),/信任/);
  f.vscode.workspace.isTrusted=true;
  f.config.configured=false;f.config.reason="未设置模型";
  await f.ai.run("batch");
  assert.match(f.warnings.at(-1).message,/未设置模型/);
  assert.match(f.warnings.at(-1).opts.detail,/SMARTCAR_AI_BASE_URL.*\nSMARTCAR_AI_MODEL.*\nSMARTCAR_AI_API_KEY/);
  f.config.configured=true;
  f.config.max_items=1;
  await assert.rejects(f.ai.run("batch"),/本次最多/);
  f.host.refreshAnnotations=async()=>({available:true,stale:true});
  await assert.rejects(f.ai.run("single",target),/完整读取/);
  f.host.health.capabilities=["annotations"];
  await assert.rejects(f.ai.run("batch"),/升级/);
  assert.equal(f.posts().length,0);
});

test("AI consent · model, live session, draft and gateway changes cannot redirect an approved request",async()=>{
  for(const [alter,reason] of [
    [f=>{f.config={...f.config,endpoint_host:"another.invalid"};},/模型配置/],
    [f=>{f.config={...f.config,batch_size:1};},/模型配置/],
    [f=>{f.host.snapshot.instance_id="host-B";},/已切换/],
    [f=>{f.device.session_id="other";},/已切换/],
    [f=>{f.runtime.endpoint=()=>"http://127.0.0.1:40000";},/已切换/],
    [f=>{f.drafts.add("speed");},/草稿已更改/],
  ]){
    const f=fixture();
    f.confirm=(_m,_opts,choices)=>{alter(f);return choices[0];};
    await assert.rejects(f.ai.run("single",target),reason);
    assert.equal(f.posts().length,0);
    assert.equal(f.ai.busy,false);
  }
});

test("AI source · only shares explicitly reviewed snippets from a saved visible C/C++ workspace document",async()=>{
  const f=fixture();
  f.config.allow_source=true;
  f.confirm=(_m,_opts,choices)=>{assert.equal(f.reads,0);return choices[2];};
  f.pick=(items,opts)=>{assert(opts.canPickMany);assert.equal(items.length,1);return items;};
  f.warning=(_m,opts,choices)=>{
    assert.match(opts.detail,/1 个源码片段/);
    assert.match(opts.detail,/最多调用模型 1 次.*预览也可能计费/);
    return choices[0];
  };
  await f.ai.run("single",target);
  assert.equal(f.reads>0,true);
  const body=f.posts()[0].body;
  assert.deepEqual(body.source_snippets,{speed:source.slice(0,3).join("\n")});
  assert.doesNotMatch(JSON.stringify(body),/private_text|\/repo|12345|address/);
});

test("AI source · requires opt-in twice and aborts when the selected source changes",async()=>{
  const f=fixture();
  f.config.allow_source=true;
  f.confirm=(_m,_opts,choices)=>choices[2];
  f.pick=items=>items;
  f.warning=()=>undefined;
  await f.ai.run("single",target);
  f.warning=(_m,_opts,choices)=>{f.doc.version++;return choices[0];};
  await assert.rejects(f.ai.run("single",target),/重新核对/);
  assert.equal(f.posts().length,0);
  f.doc.isDirty=true;
  f.confirm=(_m,_opts,choices)=>{assert.equal(choices.length,2);return choices[0];};
  await f.ai.run("single",target);
  assert(!Object.hasOwn(f.posts()[0].body,"source_snippets"));
});

test("AI interaction · a second command cannot enter during confirmation",async()=>{
  const f=fixture();
  f.confirm=async()=>{await assert.rejects(f.ai.run("batch"),/已有 AI 标注任务/);};
  await f.ai.run("single",target);
  assert.equal(f.ai.busy,false);
  assert.equal(f.posts().length,0);
});

test("AI startup · palette waits for the Host and does not send on an invalid variable or model",async()=>{
  const f=fixture();
  let selected;
  f.host.selected=()=>selected;
  f.host.refresh=async()=>{selected=f.device;};
  await f.ai.run("batch");
  assert.equal(f.posts().length,1);
  await assert.rejects(f.ai.run("single",{...target,var_key:"missing"}),/目标已切换/);
  f.config.endpoint_host="";
  await assert.rejects(f.ai.run("single",target),/未发送/);
  assert.equal(f.posts().length,1);
});

test("AI cancellation · a completed job wins a late cancel without hiding its saved result",async()=>{
  const f=fixture();
  f.progress=token=>{token.isCancellationRequested=true;};
  f.reply=route=>{
    if(route===jobs)return job({state:"running"});
    if(route===itemRoute+"/cancel")throw Object.assign(Error("job already completed"),{status:409});
    return job();
  };
  const result=await f.ai.run("single",target);
  assert.equal(result.state,"done");
  assert.equal(result.saved,1);
});

test("AI budget · ceiling for partial batches and no misleading price for a local model",()=>{
  assert.match(budget(5469,{batch_size:8}),/每批最多 8 项，最多调用模型 684 次.*预览也可能计费/);
  assert.match(budget(16,{batch_size:8}),/最多调用模型 2 次/);
  assert.match(budget(5,{batch_size:0}),/最多调用模型 5 次/);
  assert.doesNotMatch(budget(5,{local:true,batch_size:4}),/计费/);
});

test("AI recent · stale summaries explain the loss of apply/undo, even after switching back",async()=>{
  const f=fixture();
  const stale=job({actionable:false,inactive_reason:"已切换设备，请重新生成",mode:"preview",ready:2,can_undo:true});
  f.reply=route=>route.startsWith(jobs+"?")?{jobs:[stale]}:stale;
  await f.ai.run("recent");
  assert.equal(f.picks.length,1);
  assert.match(f.picks[0].items[0].detail,/已切换设备/);
  assert.match(f.picks[0].opts.placeHolder,/8 个任务.*1 小时.*重启/);
  assert.match(f.warnings.at(-1).message,/只可查看.*无法继续写入或撤销.*已切换设备/);
  const client=new AnnotationJobs(f.host,f.runtime);
  for(const operation of ["apply","undo"])await assert.rejects(client.action(stale,operation),/已切换设备/);
  assert.equal(f.posts().length,0);
});

test("AI preview · an invalidated page or expired job never offers to apply",async()=>{
  const f=fixture();
  const preview=job({mode:"preview",ready:1,can_undo:false});
  f.confirm=(_m,_opts,choices)=>choices[1];
  f.reply=route=>route===jobs?preview:{...preview,actionable:false,inactive_reason:"会话已更改"};
  await assert.rejects(f.ai.run("single",target),/会话已更改/);
  assert.equal(f.picks.length,0);
  f.reply=route=>{
    if(route.startsWith(jobs+"?"))return {jobs:[preview]};
    throw Object.assign(Error("missing"),{status:404});
  };
  await assert.rejects(f.ai.run("recent"),/任务已过期.*已保存的标注仍保留/);
  assert.deepEqual(f.posts().map(p=>p.route),[jobs]);
});
