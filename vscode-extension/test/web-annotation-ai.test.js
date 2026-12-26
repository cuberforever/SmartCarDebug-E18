const test = require("node:test");
const assert = require("node:assert/strict");
const loadWeb = require("./web-import");
const model = loadWeb("annotation-ai-model");

const target = {device_id:"board-a", session_id:"session", build_id:"build", index_digest:"index"};
test("AI batch estimate rounds up and warns about preview charges before submission",async()=>{
  const {modelUsage,describeSubmission,buildAnnotationJob}=await model;
  for (const [count,batches] of [[0,0],[1,1],[8,1],[9,2],[8192,1024]]) {
    assert.equal(modelUsage(count,{batch_size:8}),"最多 "+batches+" 批，生成预览也可能计费。");
  }
  const opts=options();
  opts.config.batch_size=1;
  opts.fill=false;
  assert.match(describeSubmission(buildAnnotationJob(opts),opts.config,"Demo"),/最多 2 批，生成预览也可能计费/);
  assert.doesNotMatch(modelUsage(4,{batch_size:0}),/NaN|Infinity/);
});
function options() {
  return {
    target:{...target, token:"forbidden"},
    variables:[
      {key:"key1",name:"speed",address:786432,file:"/private/main.c",value:7.96},
      {key:"key2",name:"gain",description:"private"},
      {key:"key3",name:"previous"},
      {key:"key1",name:"duplicate"},
    ],
    selected:new Set(["key3","key1","key2","foreign"]),
    config:{configured:true,model:"demo:fake",endpoint_host:"cloud.invalid",local:false,max_items:8192,allow_source:true},
    fill:true, snippets:new Map(), reason:key=>key==="key3"?"人工标注":""
  };
}

test("AI jobs require the online device session, its active index and matching build", async () => {
  const {annotationTarget, sameTarget, jobRunning} = await model;
  const index = {digest:"index",build_id:"build"};
  const unit = {...target, online:true, active_index:index.digest};
  assert.deepEqual(annotationTarget(unit,index),target);
  for (const patch of [{online:false},{session_id:null},{device_id:""},{active_index:"other"},{build_id:"other"}]) {
    assert.equal(annotationTarget({...unit,...patch},index),null);
  }
  for (const field of Object.keys(target)) assert(!sameTarget(target,{...target,[field]:"changed"}));
  assert(!sameTarget(null,null));
  assert(sameTarget(target,{...target,model:"unrelated"}));
  for (const state of ["running","applying","undoing"]) assert(jobRunning({state}));
  for (const state of ["done","cancelled","failed"]) assert(!jobRunning({state}));
});

test("AI submissions allow only bound keys and confirmed model, never values, paths or pairing credentials", async () => {
  const {buildAnnotationJob, describeSubmission, protectedReason} = await model;
  const cfg = options();
  const payload = buildAnnotationJob(cfg);
  assert.deepEqual(payload, {...target, model:"demo:fake",endpoint_host:"cloud.invalid",var_keys:["key1","key2"],mode:"fill"});
  const text = describeSubmission(payload,cfg.config,"Demo");
  for (const part of ["Demo","2 个变量","云端","cloud.invalid","demo:fake","仅自动补全未标注","不附源码"]) assert(text.includes(part));
  for (const provenance of ["manual","imported","ai","future"]) assert(protectedReason({provenance},false));
  assert(protectedReason(null,true));
  assert.equal(protectedReason(null,false),"");
  assert.throws(()=>buildAnnotationJob({...cfg,target:{...target,session_id:null}}),/当前设备/);
  assert.throws(()=>buildAnnotationJob({...cfg,config:{...cfg.config,model:""}}),/模型名称/);
  assert.throws(()=>buildAnnotationJob({...cfg,config:{...cfg.config,max_items:1}}),/最多处理 1/);
  assert.throws(()=>buildAnnotationJob({...cfg,selected:new Set(["foreign","key3"])}),/未标注/);
});

test("AI snippets require opt-in, follow the final selection and obey both server and hard caps",async () => {
  const {buildAnnotationJob, describeSubmission} = await model;
  const cfg = options();
  cfg.fill = false;
  cfg.snippets = new Map([["key1"," short source "],["key3","protected"],["key2"," "],["foreign","hidden"]]);
  const payload = buildAnnotationJob(cfg);
  assert.equal(payload.mode,"preview");
  assert.deepEqual(payload.source_snippets,{key1:"short source"});
  assert.match(describeSubmission(payload,{...cfg.config,local:true},"Demo"),/本地模型.*另附 1 段.*只生成预览/s);
  cfg.config.allow_source = false;
  assert.throws(()=>buildAnnotationJob(cfg),/未允许/);
  cfg.config.allow_source = true;
  cfg.config.max_snippets = 0;
  assert.throws(()=>buildAnnotationJob(cfg),/超过网关限制/);
  cfg.config.max_snippets = 999;
  cfg.snippets.set("key1","x".repeat(1501));
  assert.throws(()=>buildAnnotationJob(cfg),/1500/);
  cfg.variables = Array.from({length:65},(_,i)=>({key:"v"+i}));
  cfg.selected = new Set(cfg.variables.map(v=>v.key));
  cfg.snippets = new Map(cfg.variables.map(v=>[v.key,"float x;"]));
  assert.throws(()=>buildAnnotationJob(cfg),/超过网关限制/);
});

test("AI HTTP calls stay on this origin, omit authorization and cookies, reject redirects and surface gateway errors",async () => {
  const {makeAnnotationClient} = await model;
  const calls = [];
  const request = makeAnnotationClient(async (url,init)=>{
    calls.push({url,init});
    return Response.json({configured:true});
  });
  await request();
  await request("/jobs",{mode:"preview"});
  assert.deepEqual(calls.map(c=>c.url),["./api/v1/annotation-ai","./api/v1/annotation-ai/jobs"]);
  for (const {init} of calls) {
    assert.equal(init.mode,"same-origin");
    assert.equal(init.credentials,"omit");
    assert.equal(init.redirect,"error");
    assert.equal(init.cache,"no-store");
    assert.equal(new Headers(init.headers).has("Authorization"),false);
    assert(init.signal instanceof AbortSignal);
  }
  assert.equal(calls[0].init.method,"GET");
  assert.equal(calls[0].init.body,undefined);
  assert.equal(calls[1].init.method,"POST");
  assert.deepEqual(JSON.parse(calls[1].init.body),{mode:"preview"});
  await assert.rejects(makeAnnotationClient(async()=>Response.json({detail:"会话不匹配"},{status:409}))(),{status:409,message:"会话不匹配"});
  await assert.rejects(makeAnnotationClient(async()=>new Response("<h1>Old gateway</h1>",{status:404}))(),{status:404});
  await assert.rejects(makeAnnotationClient(async()=>new Response("bad json"))(),/响应格式错误/);
});
