// A private demo Host serves the actual application assets. Every AI request
// and annotation write stays in this page's interceptor. No external model.
const assert = require("node:assert/strict");

module.exports = async function exerciseAnnotationAI({browser, base, capture}) {
  assert.match(base,/^http:\/\/127\.0\.0\.1:\d+$/);
  const read = async path => (await fetch(base+"/api/v1/"+path)).json();
  assert.equal((await read("health")).demo,true);
  const workspace = await read("workspace");
  const unit = workspace.devices.find(d=>d.device_id===workspace.selected);
  const index = await read("indexes/"+unit.active_index);
  const bound = {device_id:unit.device_id,session_id:unit.session_id,build_id:unit.build_id,index_digest:index.digest};
  const vars = index.variables = Array.from({length:45},(_,i)=>({
    ...index.variables[i%index.variables.length],name:["speed","gain","wheel_left","wheel_right","steps"][i] || "motor_"+String(i).padStart(2,"0"),
    key:"catalog-"+i,file:i<5?"control.c":"motor.c",line:24+i,
  }));
  const notes = new Map([[vars[0].key,{
    build_id:unit.build_id,var_key:vars[0].key,display_name:"人工车速",provenance:"manual",revision:3,
  }]]);
  const model = {configured:false,endpoint_host:"cloud.invalid",model:"review-model",local:false,remote:false,max_items:8192,max_snippets:64,allow_source:true,batch_size:3};
  const requests = [], errors = [], unexpected = [], tasks = [];
  const page = await browser.newPage({viewport:{width:1280,height:840},hasTouch:true});
  page.setDefaultTimeout(6500);
  const loc = sel => page.locator(sel);
  const wait = sel => loc(sel).first().waitFor({state:"visible"});
  const click = sel => loc(sel).first().click();
  const choose = (sel,value) => loc(sel).selectOption(value);
  const capturePage = name => capture(name,page);
  const checked = sel => loc(sel+":checked").count();
  const approve = async (sel,expected,accept=true) => {
    const response = new Promise(resolve=>page.once("dialog", async dialog=>{
      const message=dialog.message();
      if (accept) await dialog.accept(); else await dialog.dismiss();
      resolve(message);
    }));
    await click(sel);
    assert.match(await response,expected);
  };
  const fit = async () => {
    const bounds = await page.evaluate(()=>{
      const dialog = document.getElementById("ai-dialog"), body=document.getElementById("ai-body");
      const footer = dialog.querySelector(".ai-footer").getBoundingClientRect();
      return {
        contentOverflow:body.scrollWidth-body.clientWidth, dialogOverflow:dialog.scrollWidth-dialog.clientWidth,
        bottom:footer.bottom-innerHeight, rows:body.clientHeight,
      };
    });
    assert(bounds.contentOverflow<=1 && bounds.dialogOverflow<=1 && bounds.bottom<=1 && bounds.rows>100,JSON.stringify(bounds));
  };
  const summary = task => {
    const {items, ...rest} = task;
    const counts = Object.fromEntries(["ready","skipped","saved","failed","undone"].map(s=>[s,items.filter(i=>i.state===s).length]));
    return {...rest,...counts,total:items.length,can_undo:counts.saved>0,processed:items.filter(i=>i.state!=="pending").length};
  };
  const generate = (item,save) => {
    item.fields = {display_name:item.name==="gain"?"增益":"车轮 "+item.name,description:"<img src=x onerror=alert(1)>",unit:"m/s",tags:["控制环"]};
    item.confidence=0.85;
    item.state="ready";
    if (save) store(item);
  };
  function store(item) {
    if (notes.has(item.var_key)) { item.state="skipped"; item.reason="已有标注，已保留"; return; }
    item.revision=1;
    item.state="saved";
    notes.set(item.var_key,{...item.fields,revision:1,build_id:unit.build_id,var_key:item.var_key,provenance:"ai"});
  }
  let oldGateway = true, loseNextPost = false, failHistory = false, holdNextStatus;
  const reply = async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.origin!==base) { unexpected.push(url.origin); return route.abort(); }
    const path = url.pathname.replace("/api/v1/","");
    const ok = json=>route.fulfill({json});
    if (path.startsWith("annotation-ai")) {
      const rel = path.slice("annotation-ai".length);
      const body = req.method()==="POST" ? req.postDataJSON() : null;
      const headers = await req.allHeaders();
      requests.push({rel,body,params:Object.fromEntries(url.searchParams),auth:headers.authorization,cookie:headers.cookie});
      if (rel==="") {
        if (holdNextStatus) await holdNextStatus;
        return oldGateway?route.fulfill({status:404,json:{detail:"not found"}}):ok(model);
      }
      if (rel==="/jobs" && !body) {
        if (failHistory) return route.fulfill({status:503,json:{detail:"无法读取任务"}});
        return ok({jobs:tasks.map(summary)});
      }
      if (rel==="/jobs") {
        const items = body.var_keys.map(key=>({var_key:key,name:vars.find(v=>v.key===key).name,state:"pending"}));
        const task = {...bound,job_id:String(tasks.length+1).padStart(32,"0"),mode:body.mode,state:"running",model:model.model,items};
        tasks.unshift(task);
        if (task.mode==="fill") generate(items[0],true);
        if (loseNextPost) { loseNextPost=false; return route.abort(); }
        return ok(summary(task));
      }
      const [, ,id,action] = rel.split("/");
      const task = tasks.find(t=>t.job_id===id);
      if (!task) { unexpected.push(url.pathname); return route.abort(); }
      if (action==="cancel") {
        task.state="cancelled";
        task.items.filter(item=>item.state==="pending").forEach(item=>{ item.state="skipped"; item.reason="已取消"; });
      } else if (action==="apply") {
        for (const item of task.items) if (item.state==="ready"&&(body.all||body.var_keys.includes(item.var_key))) store(item);
        task.state="applying";
      } else if (action==="undo") {
        for (const item of task.items) if (item.state==="saved"&&notes.get(item.var_key)?.provenance==="ai") {
          notes.delete(item.var_key); item.state="undone";
        }
        task.state="undoing";
      } else if (!action && !body) {
        const offset=Number(url.searchParams.get("offset")), limit=Number(url.searchParams.get("limit"));
        if (task.mode==="preview" && task.state==="running") {
          task.items.forEach(item=>generate(item,false));
          task.state="done";
        } else if (["applying","undoing"].includes(task.state)) task.state="done";
        return ok({...summary(task),items:task.items.slice(offset,offset+limit)});
      } else { unexpected.push(url.pathname); return route.abort(); }
      return ok(summary(task));
    }
    if (req.method()!=="GET") { unexpected.push(req.url()); return route.abort(); }
    if (path==="workspace") return ok(workspace);
    if (path==="indexes") return ok([index]);
    if (path==="indexes/"+index.digest) return ok(index);
    if (path==="annotations") {
      const key = url.searchParams.get("var_key");
      return ok({items:[...notes.values()].filter(n=>!key||n.var_key===key).map(annotation=>({annotation})),has_more:false});
    }
    if (path.startsWith("annotations/")) return ok({items:[]});
    return route.continue();
  };
  try {
    page.on("pageerror",error=>errors.push(error.message));
    await page.addInitScript(()=>{
      window.WebSocket = class {
        static OPEN=1; readyState=0; send() {}
        constructor() { window.demoEvents=this; }
      };
    });
    await page.route("**/*",reply);
    await page.goto(base);
    await wait("#symbols .symbol-row");
    await click("#ai-open");
    await wait('#ai-setup-title:has-text("版本不支持")');
    oldGateway=false;
    await click("#ai-recheck");
    await wait("#ai-config-guide");
    assert.match(await loc("#ai-config-guide").innerText(),/SMARTCAR_AI_API_KEY/);
    assert.match(await loc("#ai-config-guide").innerText(),/电脑.*Host.*车端 Edge 不启用模型/);
    assert.equal(await loc("#ai-dialog input[type=password]").count(),0);
    await capturePage("ai-setup");
    model.configured=true;
    failHistory=true;
    await click("#ai-recheck");
    await wait('#ai-setup-title:has-text("无法读取最近任务")');
    assert(await loc("#ai-start").isHidden());
    failHistory=false;
    await click("#ai-recheck");
    await wait("#ai-compose");
    assert.deepEqual(requests.find(r=>r.rel==="/jobs").params,bound);
    assert.equal(await loc("#ai-destination").textContent(),model.endpoint_host);
    assert(await loc("#ai-fill").isChecked());
    assert(await loc("#ai-variables input[value=catalog-0]").isDisabled());
    await choose("#ai-scope","file");
    await choose("#ai-file","control.c");
    assert.equal(await checked("#ai-variables input"),4);
    assert.match(await loc("#ai-usage").textContent(),/最多 2 批.*预览也可能计费/);
    assert.match(await loc("#ai-retention").textContent(),/最近 8 个任务.*1 小时/);
    await fit();
    await capturePage("ai-scope");
    await approve("#ai-start",/云端模型.*review-model.*cloud.invalid.*仅自动补全未标注/s,false);
    assert.equal(tasks.length,0);
    await approve("#ai-start",/4 个变量.*最多 2 批.*预览也可能计费/s);
    await wait("#ai-cancel:enabled");
    assert.deepEqual(requests.find(r=>r.body&&r.rel==="/jobs").body,{...bound,model:model.model,endpoint_host:model.endpoint_host,
      var_keys:vars.slice(1,5).map(v=>v.key),mode:"fill"});
    await click("#ai-close");
    await wait('#ai-open-label:has-text("1/4")');
    await click("#ai-open");
    await wait("#ai-cancel:enabled");
    await approve("#ai-cancel",/已生成和已保存的结果会保留/);
    await wait('#ai-job-state:has-text("已取消")');
    await wait("#ai-results [data-state=saved]");
    await capturePage("ai-cancelled");
    assert.equal(await loc("#ai-results [data-state=skipped]").count(),3);
    await approve("#ai-undo:enabled",/人工修改的项目将保留/);
    await wait("#ai-results [data-state=undone]");
    assert.equal(notes.size,1);

    await click("#ai-new:enabled");
    await wait("#ai-compose");
    await choose("#ai-scope","empty");
    assert.equal(await loc("#ai-variables input:disabled").count(),0);
    assert.equal(await checked("#ai-variables input"),40);
    await click('#ai-list-pager button:text("下一页")');
    assert.equal(await checked("#ai-variables input"),4);
    await click("#ai-clear");
    await choose("#ai-scope","manual");
    await loc("#ai-search").fill("wheel_");
    await click("#ai-select");
    await loc("#ai-search").fill("gain");
    await click("#ai-variables input[value=catalog-1]");
    await loc("#ai-search").fill("");
    assert.equal(await checked("#ai-variables input"),3);
    await loc("#ai-fill").uncheck();
    await click("#ai-source summary");
    await wait("#ai-source-key");
    await choose("#ai-source-key",vars[1].key);
    await loc("#ai-source-text").fill("float gain = 1.0f;");
    await approve("#ai-start",/另附 1 段.*只生成预览/s);
    await wait("#ai-results [data-state=ready]");
    assert.equal(await loc("#ai-results img").count(),0);
    assert.match(await loc("#ai-results").textContent(),/<img src=x/);
    assert.deepEqual(requests.filter(r=>r.rel==="/jobs" && r.body).at(-1).body,
      {...bound,model:model.model,endpoint_host:model.endpoint_host,var_keys:vars.slice(1,4).map(v=>v.key),mode:"preview",
        source_snippets:{[vars[1].key]:"float gain = 1.0f;"}});
    assert.equal(notes.size,1);
    assert(await loc("#ai-apply").isDisabled());
    await click("#ai-results input[value=catalog-1]");
    await capturePage("ai-preview");
    await approve("#ai-apply",/保存已选 1 项/);
    await wait("#ai-results [data-state=saved]");
    assert.deepEqual(requests.find(r=>r.rel.endsWith("/apply")).body,{var_keys:[vars[1].key]});
    assert.equal(await loc("#ai-results [data-state=ready]").count(),2);
    await page.setViewportSize({width:360,height:640});
    await fit();
    await capturePage("ai-phone-results");
    await click("#ai-page-select");
    await approve("#ai-apply",/保存已选 2 项/);
    await wait('#ai-counts:has-text("已保存 3")');
    await wait("#ai-results [data-state=saved]");
    await approve("#ai-undo:enabled",/撤销本任务/);
    await wait("#ai-results [data-state=undone]");
    assert.equal(notes.size,1);

    await click("#ai-close");
    await page.setViewportSize({width:1280,height:820});
    await page.goto(base);
    await wait("#symbols .symbol-row");
    await click("#ai-open");
    await wait("#ai-compose");
    await choose("#ai-recent",tasks[0].job_id);
    await wait("#ai-results [data-state=undone]");
    await click("#ai-close");
    await choose("#symbol-scope","all");
    await loc("#query").fill("gain");
    await click("#symbols .symbol-row .annotation-select");
    await wait("#ai-single:enabled");
    await loc("#annotation-display-name").fill("未保存的手工修改");
    await click("#ai-single");
    await wait("#ai-compose");
    assert.equal(await loc("#ai-scope").inputValue(),"single");
    assert(await loc("#ai-start").isDisabled());
    assert.match(await loc("#ai-variables").textContent(),/编辑中，已保护/);
    await click("#ai-close");
    assert.equal(await loc("#annotation-display-name").inputValue(),"未保存的手工修改");
    await loc("#annotation-display-name").fill("");
    await click("#ai-single");
    await wait("#ai-start:enabled");
    assert.equal(await checked("#ai-variables input"),1);
    await page.setViewportSize({width:320,height:568});
    await fit();
    await capturePage("ai-phone-single");
    await choose("#ai-scope","file");
    await choose("#ai-file","control.c");
    await fit();
    await capturePage("ai-phone-scope");
    await choose("#ai-scope","single");
    loseNextPost=true;
    await approve("#ai-start",/1 个变量/);
    await wait("#ai-error");
    assert.equal(await loc("#ai-start").isVisible(),false);
    assert(await loc("#ai-new").isHidden());
    await click("#ai-refresh");
    await wait("#ai-cancel:enabled");
    assert.equal(tasks.length,3);
    await approve("#ai-cancel",/停止本次任务/);
    await wait("#ai-results [data-state=saved]");
    await click("#ai-close");
    assert.equal(await loc("#annotation-display-name").inputValue(),"增益");
    await click("#ai-open");
    await wait("#ai-results [data-state=saved]");
    await approve("#ai-undo:enabled",/撤销本任务/);
    await wait("#ai-results [data-state=undone]");
    await click("#ai-close");
    assert.equal(await loc("#annotation-display-name").inputValue(),"");
    assert.equal(notes.size,1);

    // Closing after a lost create reply cannot make a completed job
    // disappear. The next check only retrieves its old ID.
    await click("#ai-single");
    await wait("#ai-start:enabled");
    loseNextPost=true;
    await approve("#ai-start",/1 个变量/);
    await wait("#ai-error");
    tasks[0].state="done";
    await click("#ai-close");
    await click("#ai-open");
    await wait("#ai-results [data-state=saved]");
    assert.equal(await loc("#ai-recent").inputValue(),tasks[0].job_id);
    assert.equal(tasks.length,4);
    await approve("#ai-undo:enabled",/撤销本任务/);
    await wait("#ai-results [data-state=undone]");
    await click("#ai-close");

    const disabled=tasks[0];
    disabled.actionable=false;
    disabled.inactive_reason="原设备选择已失效，请新建任务";
    disabled.items[0].state="ready";
    disabled.items.push({...disabled.items[0],var_key:vars[3].key,name:vars[3].name,state:"saved"});
    const beforeDisabled=requests.filter(r=>r.body).length;
    await click("#ai-open");
    await wait("#ai-inactive");
    await wait("#ai-results [data-state=ready]");
    assert.match(await loc("#ai-inactive").textContent(),/原设备选择已失效/);
    for (const selector of ["#ai-page-select","#ai-apply","#ai-undo","#ai-results input[value=catalog-1]"]) {
      assert(await loc(selector).isDisabled(),selector);
      await loc(selector).evaluate(node=>node.click());
    }
    assert.equal(requests.filter(r=>r.body).length,beforeDisabled);
    await capturePage("ai-inactive");
    await click("#ai-close");

    // Never post to a changed session after a delayed configuration response.
    let release;
    holdNextStatus=new Promise(resolve=>{release=resolve;});
    await click("#ai-open");
    await wait('#ai-setup-title:has-text("正在检查")');
    unit.session_id="unrelated-session";
    workspace.revision+=5;
    workspace.type="snapshot";
    await page.evaluate(snapshot=>window.demoEvents.onmessage({data:JSON.stringify(snapshot)}),workspace);
    await wait('#ai-setup-title:has-text("设备或构建已变化")');
    release();
    await page.waitForLoadState("networkidle");
    assert(await loc("#ai-compose").isHidden());
    assert(await loc("#ai-start").isHidden());
    assert.equal(tasks.length,4);
    assert(requests.some(r=>r.params.limit==="0"));
    assert(requests.every(r=>!r.auth&&!r.cookie));
    assert.deepEqual(unexpected,[]);
    assert.deepEqual(errors,[]);
    console.log("PASS AI status, file/empty/selected scopes, cancel, preview, partial saves, undo, lost reply, editor protection, session change and mobile");
  } catch(error) {
    await capturePage("ai-failure");
    console.error("AI smoke",errors,unexpected,await loc("#ai-dialog").innerText({timeout:1500}).catch(()=>""));
    throw error;
  } finally {
    await page.close();
  }
};
