// The same ELF can be present on several independent targets. Exercise
// real workbench events while all writes and target-specific reads are local.
const assert = require("node:assert/strict");
module.exports = async function exerciseAnnotationOwners({browser,base,capture}) {
  assert.match(base,/^http:\/\/127\.0\.0\.1:\d+$/);
  const read = async path=>(await fetch(base+"/api/v1/"+path)).json();
  const health = await read("health");
  assert(health.demo && health.mode==="host");
  const workspace = await read("workspace");
  const original = workspace.devices.find(d=>d.device_id===workspace.selected);
  const index = await read("indexes/"+original.active_index);
  const [label,editable] = index.variables;
  const makeUnit = (name,id,session_id,transport="serial")=>({...original,
    device_id:id,session_id,name,source:"remote",transport:"remote",source_transport:transport,
  });
  const a = makeUnit("甲板 · MCU","board-a-mcu","session-a");
  const b = makeUnit("甲板 · Linux","board-a-linux","session-b","local_socket");
  const c = makeUnit("乙板 · MCU","board-b-mcu","session-c");
  const targets = [a,b,c];
  workspace.type="snapshot";
  workspace.selected=c.device_id;
  workspace.devices=[c];
  workspace.device_schemes={};
  workspace.revision+=10;
  const active=()=>workspace.devices.find(d=>d.device_id===workspace.selected);
  const display = new Map([[a,"甲板单片机"],[b,"甲板车控进程"],[c,"乙板单片机"]]);
  const page=await browser.newPage({viewport:{width:1280,height:830}});
  page.setDefaultTimeout(6500);
  const $=s=>page.locator(s).first(), wait=s=>$(s).waitFor(), click=s=>$(s).click();
  const errors=[],unexpected=[],headers=[],writes=[],selects=[];
  const saveShot=name=>capture("annotation-owner-"+name,page);
  const labelRow='#symbols [data-key="'+label.key+'"]';
  const editRow='#symbols [data-key="'+editable.key+'"]';
  const pick=()=>click(editRow+" .annotation-select");
  const visibleLabel=async unit=>{
    await wait(labelRow+':has-text("'+display.get(unit)+'")');
    for (const other of targets) if(other!==unit) assert(!(await $(labelRow).innerText()).includes(display.get(other)));
  };
  const choose = async unit=>{
    await $("#devices").selectOption(unit.device_id);
    await visibleLabel(unit);
  };
  const snapshot = async unit=>{
    workspace.selected=unit.device_id;
    workspace.revision+=1;
    await page.evaluate(data=>window.switchTarget(data),workspace);
    await visibleLabel(unit);
  };
  let holdRead, holdAI, holdSave, oldRevision=0;
  function barrier() {
    let resume, observe;
    const delay=new Promise(resolve=>{resume=resolve;});
    const started=new Promise((resolve,reject)=>{
      const timeout=setTimeout(()=>reject(Error("未收到预期的模拟设备请求")),7000);
      observe=()=>{clearTimeout(timeout);resolve();};
    });
    return {resume,observe,started,delay};
  }
  function note(unit,var_key) {
    const description=display.get(unit);
    if (var_key===label.key) return {build_id:index.build_id,var_key,display_name:description,provenance:"manual",revision:1};
    if (var_key!==editable.key || unit===a&&!oldRevision) return null;
    return {build_id:index.build_id,var_key,display_name:description+"修订",provenance:"manual",revision:unit===a?oldRevision:2};
  }
  const routeAPI=async route=>{
    const req=route.request(),url=new URL(req.url()),path=url.pathname.slice("/api/v1/".length);
    const method=req.method(), reply=json=>route.fulfill({json});
    if (path==="workspace" && method==="POST") {
      const body=req.postDataJSON();
      if(body.action!=="select") { unexpected.push(body.action);return route.abort(); }
      selects.push(body.device_id);
      workspace.selected=body.device_id;
      workspace.revision+=1;
      return reply(workspace);
    }
    if (path==="edges" && method==="POST") {
      const body=req.postDataJSON();
      if (body.endpoint!=="https://edge.invalid:8765") unexpected.push(body.endpoint);
      workspace.devices=[a,b,c];
      workspace.revision+=1;
      return reply({...workspace,connected_device:a.device_id,connected_devices:[a.device_id,b.device_id]});
    }
    if(path.startsWith("annotations")){
      const h=await req.allHeaders();
      // Bind to the request headers rather than whichever target is now selected.
      const unit=targets.find(d=>d.device_id===decodeURIComponent(h["x-smartcar-device"]||""));
      if (unit) {
        headers.push([unit.device_id,decodeURIComponent(h["x-smartcar-session"]||""),decodeURIComponent(h["x-smartcar-instance"]||"")]);
      } else if (path!=="annotations" || url.search!=="?limit=1") {
        unexpected.push(["unscoped",method,path,url.search]);return route.abort();
      }
      if(method==="PUT" && unit===a && holdSave) {
        const pending=holdSave;holdSave=null;
        writes.push({unit:unit.device_id,body:req.postDataJSON(),h});
        pending.observe();await pending.delay;
        return reply({...note(a,editable.key),var_key:editable.key,build_id:index.build_id,display_name:"迟到的保存",revision:4});
      }
      if(method!=="GET"){unexpected.push([method,path]);return route.abort();}
      if(path.endsWith("/revisions")) return reply({items:[]});
      const key=url.searchParams.get("var_key");
      const items=unit?[label.key,editable.key].filter(k=>!key || key===k).map(k=>note(unit,k)).filter(Boolean).map(annotation=>({annotation})):[];
      if(holdRead && unit===a && key===editable.key) {
        const pending=holdRead;holdRead=null;pending.observe();await pending.delay;
      }
      return reply({items,has_more:false});
    }
    if(path==="annotation-ai") return reply({configured:true,model:"loopback",endpoint_host:"model.invalid",batch_size:3,allow_source:false});
    if(path==="annotation-ai/jobs"&& method==="GET") return reply({jobs:[]});
    if(path==="annotation-ai/jobs"&&method==="POST"&&holdAI) {
      const pending=holdAI;holdAI=null;
      const body=req.postDataJSON();
      writes.push({unit:body.device_id,body});
      pending.observe();await pending.delay;
      return reply({...body,job_id:"a".repeat(32),total:1,processed:1,saved:1,state:"done",can_undo:true,message:"过期任务回包"});
    }
    if(method!=="GET"||path.startsWith("annotation-ai")){unexpected.push([method,path]);return route.abort();}
    if(path==="workspace") return reply(workspace);
    if(path==="indexes") return reply([index]);
    if(path==="indexes/"+index.digest) return reply(index);
    return route.continue();
  };
  try {
    await page.addInitScript(()=>{
      window.WebSocket=class {
        static OPEN=1;readyState=0;send(){}
        constructor(){window.switchTarget=snapshot=>this.onmessage({data:JSON.stringify(snapshot)});}
      };
    });
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("**/api/v1/**",routeAPI);
    await page.goto(base);
    await visibleLabel(c);
    await $("#symbol-scope").selectOption("all");
    await click("#network summary");
    await $("#edge-url").fill("edge.invalid");
    await click("#join-edge");
    await visibleLabel(a);
    assert.deepEqual(selects,[a.device_id]);
    assert.match(await $("#notice").innerText(),/2 台设备.*MCU.*Linux/);
    assert.match(await $("#devices").textContent(),/甲板 · MCU.*甲板 · Linux.*乙板 · MCU/);
    await saveShot("devices");

    // A delayed editor load from A must not replace B's input or label.
    const readWait=holdRead=barrier();
    await pick();
    await readWait.started;
    await choose(b);
    await pick();
    await wait("#annotation-display-name:enabled");
    assert.equal(await $("#annotation-display-name").inputValue(),"甲板车控进程修订");
    readWait.resume();
    await page.waitForLoadState("networkidle");
    assert.equal(await $("#annotation-display-name").inputValue(),"甲板车控进程修订");
    assert.match(await $("#connection").textContent(),/远程 Linux/);
    await choose(a);
    await pick();await wait("#annotation-display-name:enabled");
    await $("#annotation-display-name").fill("甲板草稿");
    await $("#annotation-tags").fill("左轮，右轮");
    await $("#annotation-enum-rows .enum-key").fill("1");
    await $("#annotation-enum-rows .enum-label").fill("运行");
    await choose(c);
    assert(await $("#annotation-body").isHidden());
    assert(await $("#annotation-drafts").isHidden());
    assert.equal(await $("#annotation-display-name").inputValue(),"");
    await pick();await wait("#annotation-display-name:enabled");
    assert.equal(await $("#annotation-display-name").inputValue(),"乙板单片机修订");
    await choose(a);
    await wait('#annotation-drafts button:has-text("继续标注")');
    await click("#ai-open");await wait("#ai-compose");
    assert(await $('#ai-variables input[value="'+editable.key+'"]').isDisabled());
    assert.match(await $("#ai-variables").textContent(),/编辑中，已保护/);
    await click("#ai-close");
    await saveShot("draft");
    // Changing the server revision while away keeps the typed draft and
    // requires the operator to review the new base revision.
    oldRevision=3;
    await click("#annotation-drafts button");
    await wait("#annotation-conflict");
    assert.equal(await $("#annotation-display-name").inputValue(),"甲板草稿");
    assert.equal(await $("#annotation-tags").inputValue(),"左轮，右轮");
    assert.equal(await $("#annotation-enum-rows .enum-label").inputValue(),"运行");
    assert.match(await $("#annotation-conflict-text").innerText(),/r3/);
    const saveWait=holdSave=barrier();
    await click("#annotation-save:enabled");
    await saveWait.started;
    await snapshot(b);
    await pick();await wait("#annotation-display-name:enabled");
    saveWait.resume();
    await page.waitForLoadState("networkidle");
    assert.equal(await $("#annotation-display-name").inputValue(),"甲板车控进程修订");
    assert(!((await $("#symbols").textContent()).includes("迟到的保存")));
    assert.equal(writes[0].unit,a.device_id);
    assert.equal(writes[0].body.expected_revision,3);
    assert.equal(writes[0].body.display_name,"甲板草稿");

    // Start a billable action on B and switch twice before its result.
    await click("#ai-open");await wait("#ai-compose");
    await $("#ai-scope").selectOption("empty");
    await click("#ai-clear");
    await click("#ai-variables input:enabled");
    const aiWait=holdAI=barrier();
    page.once("dialog",dialog=>dialog.accept());
    await click("#ai-start");
    await aiWait.started;
    await snapshot(c);
    await wait('#ai-setup-title:has-text("设备或构建已变化")');
    await snapshot(b);
    aiWait.resume();
    await page.waitForLoadState("networkidle");
    assert(await $("#ai-job").isHidden());
    assert(await $("#ai-undo").isHidden());
    assert.equal(writes[1].unit,b.device_id);
    assert.equal(writes.length,2);
    assert(headers.length>8 && headers.every(([id,session,instance])=>targets.find(t=>t.device_id===id)?.session_id===session && instance===workspace.instance_id));
    assert.deepEqual(errors,[]);
    assert.deepEqual(unexpected,[]);
    console.log("PASS /edges multi-device selection, same-build cross-board catalogues, detached drafts and stale editor/AI responses");
  } catch(error) {
    await saveShot("failure");
    console.error("annotation owners",active().name,errors,unexpected,await $("#notice").textContent());
    throw error;
  } finally {
    await page.close();
  }
};
