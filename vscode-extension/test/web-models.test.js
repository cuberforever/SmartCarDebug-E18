const {test} = require("node:test");
const assert = require("node:assert/strict");
const loadWebModule = require("./web-import");

let watchSources, createAnnotationCatalog;
test.before(async () => {
  ({watchSources} = await loadWebModule("workspace-client"));
  ({createAnnotationCatalog} = await loadWebModule("annotation-catalog"));
});

test("同一变量来自多个分组或手动监听时选最短周期，移除手动监听仍保留组订阅", () => {
  const plan = {active:"调参", groups:[
    {id:"a",enabled:true,variables:{x:50,y:90}},
    {id:"b",enabled:true,variables:{x:40}},
    {id:"c",enabled:false,variables:{x:1,z:10}},
  ]};
  const manual = {x:25,other:10};
  const first = watchSources(plan, manual, {stale:3});
  assert.deepEqual(first.watch, {x:25,y:90,other:10});
  assert.deepEqual(first.persistent.get("x").groups.map(group=>group.id),["a","b"]);
  assert.deepEqual(watchSources(plan, {}, {}).watch,{x:40,y:90});
  assert.deepEqual(manual,{x:25,other:10});
  assert.deepEqual(plan.groups[0].variables,{x:50,y:90});
});

test("只有旧版方案的直接监听也能正常合并周期", () => {
  const result = watchSources({active:"旧方案"}, {x:50,z:10}, {x:20,y:30});
  assert.deepEqual(result.watch,{x:20,y:30,z:10});
  assert.equal(result.persistent.size,0);
});

test("离线预览与活动构建同名变量各自使用自己的标注", async () => {
  const state={index:{digest:"preview"},activeIndex:{digest:"active"}};
  const fetched=[],changes=[];
  const api=createAnnotationCatalog({state, pairedToken:"test", onChange:active=>changes.push(active),
    fetcher:async (url, options)=>{
      assert.equal(options.headers.Authorization,"Bearer test");
      const build=new URL(url,"http://localhost/").searchParams.get("build_id");
      fetched.push(build);
      return Response.json({items:[{annotation:{var_key:"x",enum_labels:{1:build}}}]});
    }});
  await Promise.all([api.ensureAnnotations("preview","离线"),api.ensureAnnotations("active","车端"),
    api.ensureAnnotations("active","车端")]);
  assert.equal(api.watchValue("x",1),"车端 (1)");
  assert.equal(api.annotationForIndex("preview","x").enum_labels[1],"离线");
  assert.deepEqual(fetched,["离线","车端"]);
  assert.deepEqual(changes,[false,true]);
  api.applyAnnotationChange({build_id:"离线",var_key:"x",annotation:null});
  assert.equal(api.watchValue("x",1),"车端 (1)");
  assert.equal(api.annotationForIndex("preview","x"),null);
});

test("强制刷新后较早返回的标注请求不会覆盖新值", async () => {
  const pending=[];
  const state={activeIndex:{digest:"active"}};
  const api=createAnnotationCatalog({state, onChange(){},
    fetcher:()=>new Promise(resolve=>pending.push(resolve))});
  const stale=api.ensureAnnotations("active","v1");
  const latest=api.ensureAnnotations("active","v1",{force:true});
  const data=name=>Response.json({items:[{annotation:{var_key:"x",display_name:name}}]});
  pending[1](data("新标注"));
  await latest;
  pending[0](data("旧标注"));
  await stale;
  assert.equal(api.annotationForIndex("active","x").display_name,"新标注");
});

test("同一构建和摘要在两块板、两台设备以及重连后的标签和翻页请求互不影响",async()=>{
  const selected = (id,session="s")=>({instance_id:"gw",selected:id,devices:[
    {device_id:id,name:id,online:true,session_id:session,build_id:"build",active_index:"digest"}
  ]});
  const state={snapshot:selected("板一/MCU"),activeIndex:{digest:"digest"}};
  const pending=[],changes=[];
  const catalog=createAnnotationCatalog({state,onChange:active=>changes.push(active),
    fetcher:(url,options)=>new Promise(resolve=>pending.push({url,headers:options.headers,resolve}))});
  const page=(label,has_more=false)=>Response.json({items:[{annotation:{build_id:"build",var_key:"key",display_name:label}}],has_more});
  const original=catalog.owner;
  const late=catalog.ensureAnnotations("digest","build");
  assert.equal(pending[0].headers["X-SmartCar-Device"],encodeURIComponent("板一/MCU"));
  assert.equal(pending[0].headers["X-SmartCar-Instance"],"gw");
  assert.equal(pending[0].headers["X-SmartCar-Session"],"s");
  state.snapshot=selected("板一/Linux");
  assert(catalog.changeTarget());
  const current=catalog.ensureAnnotations("digest","build");
  pending[1].resolve(page("车控进程"));
  await current;
  pending[0].resolve(page("迟到的 MCU 标注",true));
  assert.equal(await late,null);
  assert.equal(pending.length,2,"切换后不再向原目标翻页");
  catalog.applyAnnotationChange({owner:original,build_id:"build",var_key:"key",annotation:null});
  assert.equal(catalog.annotationForIndex("digest","key").display_name,"车控进程");
  assert.deepEqual(changes,[true]);
  for (const identity of [selected("板二/MCU"),selected("板一/MCU"),selected("板一/MCU","new")]) {
    state.snapshot=identity;
    assert(catalog.changeTarget());
    assert.equal(catalog.annotationForIndex("digest","key"),null);
    assert(!catalog.changeTarget());
    const request=catalog.ensureAnnotations("digest","build");
    pending.at(-1).resolve(page(identity.selected));
    await request;
    catalog.applyAnnotationChange({owner:original,build_id:"build",var_key:"key",annotation:null});
    assert.equal(catalog.annotationForIndex("digest","key").display_name,identity.selected);
    assert.notEqual(catalog.owner,original,"切回同一会话也不能接受旧事件");
  }
  state.snapshot.instance_id="restarted";
  assert(catalog.changeTarget());
  assert.equal(catalog.annotationForIndex("digest","key"),null);
});
