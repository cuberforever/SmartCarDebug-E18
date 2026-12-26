// Execute the bundled Webview script with a minimal DOM, without a VS Code process.
const test=require("node:test");
const assert=require("node:assert/strict");
const vm=require("node:vm");
const script=["controls","workbench"].map(file=>
  require("node:fs").readFileSync(require.resolve("../ui/"+file+".js"),"utf8")).join("\n");

function render(full=true){
  class Element {
    constructor(tag){this.tag=tag;this.children=[];this.dataset={};}
    append(...children){this.children.push(...children);}
    prepend(...children){this.children.unshift(...children);}
    replaceChildren(...children){this.children=children;}
    setAttribute(k,v){this[k]=v;}
    querySelectorAll(){return [];}
    querySelector(selector){
      if(selector.startsWith("."))return this.all().find(e=>e.className?.split(" ").includes(selector.slice(1)))||null;
      return this.all().find(e=>e.id===selector.slice(1))||null;
    }
    scrollTo(x,y){this.scrollLeft=x;this.scrollTop=y;}
    focus(){}
    click(){this.onclick();}
    select(){}
    reportValidity(){return true;}
    getContext(){return {beginPath(){},moveTo(){},lineTo(){},fillRect(){},stroke(){}};}
    all(){return [this,...this.children.flatMap(c=>c.all())];}
  }
  const root=new Element("main"),notice=new Element("div"),messages=[];
  let fire;
  // Real VS Code bodies carry multiple classes (e.g. "full vscode-dark");
  // model a class set instead of answering true for every token.
  const bodyClasses=new Set([full==="monitor"?"monitor":full?"full":"side"]);
  const document={body:{classList:{contains:cls=>bodyClasses.has(cls)}},createElement:t=>new Element(t),
    createTextNode:textContent=>Object.assign(new Element("text"),{textContent}),
    querySelector:k=>k==="#app"?root:notice};
  vm.runInNewContext(script,{document,Option:class extends Element{},queueMicrotask,
    window:{addEventListener:(_,listener)=>{fire=data=>listener({data});}},
    getComputedStyle:()=>({getPropertyValue:()=>""}),
    acquireVsCodeApi:()=>({getState(){},setState(){},postMessage:m=>messages.push(m)})});
  return {fire,messages,notice,all:()=>root.all(),text:()=>root.all().map(c=>c.textContent).join(" "),
    button:title=>root.all().find(c=>c.tag==="button"&&c.textContent===title)};
}

function state(){
  return {scope:"one",online:true,device:"test",revision:4,edge:6,groupsRevision:9,
    plans:["A"],active:"A",server:true,legacyGroups:[],bound:true,canRecord:true,rec:{active:false},
    groups:[{name:"速度",id:"temp",variables:{a:25},log_sites:["123:1"],enabled:true}],
    rows:[{key:"a",name:"kp",temporary:20,writable:true,groups:[{id:"temp",ms:25}],value:2}],
    status:{source:"remote",label:"在线",capabilities:[]},waveKeys:[],vofa:{},localWave:false,
    historyAvailable:true,sites:[{id:5,key:"123:1",file:"main.c",line:1,grouped:true,listening:true,temp:false,saved:false,
      groups:[{id:"temp",name:"速度",enabled:true}],name:"test"}],
    groupSites:[5],rules:[[123,1,5,50,true]],logGroups:[{name:"速度",state:"partial",missing_sites:["123:2"]}],
    merged:{count:1,limit:48,sites:{5:{period_ms:50,sources:[{kind:"legacy"},{kind:"group",name:"速度"}]}}},
    ledger:{supported:true,records:[{name:"p",value:20,current_value:12,state:"last_confirmed"}]},
    demand:{variables:{a:{name:"kp",requested_period_ms:25,effective_period_ms:30,consumers:[{kind:"group",name:"速度",period_ms:25}]}}}};
}

test("Webview · plan editor pins revisions, displays LOG sources, and Flash",()=>{
  const ui=render(),s=state();
  ui.fire({state:s});
  assert.match(ui.text(),/旧持久、速度/);
  assert.match(ui.text(),/已下发 50 ms/);
  assert.match(ui.text(),/缺站点 123:2/);
  assert.match(ui.text(),/保存值 20 · 当前 12/);
  assert.doesNotMatch(ui.text(),/采样需求|录制历史|VOFA/);
  assert.equal(ui.button("▷ 启动波形"),undefined);
  ui.button("完整复制").onclick();
  const form=ui.all().find(n=>n.tag==="form");
  form.children[0].value="B";
  ui.fire({state:{...s,groupsRevision:10}});
  form.onsubmit({preventDefault(){}});
  const sent=ui.messages.at(-1);
  assert.deepEqual([sent.action,sent.name,sent.revision,sent.edge,sent.groupsRevision],["copyPlan","B",4,6,9]);
  ui.fire({notice:"请核对",resetEditor:true});ui.fire({done:true});
  assert(!ui.all().some(n=>n.tag==="form"));
  const groupTarget=ui.all().find(n=>n["aria-label"]==="日志目标分组");
  assert.equal(groupTarget.value,"temp");
  const site=ui.all().find(n=>n.tag==="input"&&n["aria-label"]==="监听 main.c:1");
  assert.equal(site.checked,false);site.checked=true;site.onchange();
  assert.deepEqual([ui.messages.at(-1).action,ui.messages.at(-1).key,ui.messages.at(-1).listening],["logToggle",5,true]);
  ui.fire({done:true});
  ui.button("应用本组设置").onclick();
  const saved=ui.messages.at(-1);
  assert.deepEqual([saved.action,saved.group,saved.period,saved.alarm,saved.groupsRevision],
    ["logSaveGroup","temp",100,false,10]);
  assert.equal(saved.multi,undefined);
  assert.equal(saved.sites,undefined);
  s.sites[0].temp=true;s.temporaryLog={sites:[5],period_ms:100,alarm:false};
  ui.fire({state:s});ui.fire({done:true});
  ui.button("应用临时设置").onclick();
  const temp=ui.messages.at(-1);
  assert.deepEqual([temp.action,temp.period,temp.alarm],["logTempSettings",100,false]);
});


test("MCU report must match the active device, session, index and build",()=>{
  const {bootList}=require("../watch-model");
  const d={online:true,device_id:"d",session_id:"s",active_index:"i",build_id:"b"};
  const e={var_key:"a",address:4,size:2,raw_hex:"ef00"};
  const b={source:"mcu",device_id:"d",session_id:"s",index_digest:"i",build_id:"b",complete:true,entries:[e]};
  assert.equal(bootList({boot_list:b},d),b);
  assert.equal(bootList({records:[e]},d),null);
  for(const delta of [{complete:false},{device_id:"x"},{session_id:"old"},{index_digest:"old"},
    {build_id:"old"},{entries:[e,e]},{entries:[{...e,raw_hex:"ff"}]}])
    assert.equal(bootList({boot_list:{...b,...delta}},d),null);
});
test("MCU removal and MCP availability are independent of RAM writes",()=>{
  const ui=render(),s=state();
  s.mcp={enabled:true};
  s.bootList={entries:[{var_key:"p",raw_hex:"0a",name:"p"}],can_remove:false};
  ui.fire({state:s});
  assert(!ui.button("移出车端 Flash"));
  ui.fire({state:{...s,bootList:{...s.bootList,can_remove:true}}});
  ui.button("移出车端 Flash").onclick();
  const m=ui.messages.at(-1);
  assert.deepEqual([m.action,m.key,m.expected],["flashRemove","p","0a"]);
  ui.fire({done:true});
  const box=ui.all().find(n=>n["aria-label"]==="允许 MCP 监听");
  box.checked=false;box.onchange();
  assert.equal(ui.messages.at(-1).action,"mcpStop");
  assert(!ui.messages.some(m=>m.action==="write"||m.action==="mcpGrant"));
});
test("Webview · sidebar plan list, save target, Flash watch and MCP entries",()=>{
  const s=state();
  s.mcp={enabled:true};
  s.catalog=[{name:"副本",members:[{key:"b",name:"speed",period:20,groups:[{name:"控制",id:"G",period:20,enabled:true}]}],groups:[{id:"G",name:"控制"}]}];
  s.ledger.records[0].var_key="p";
  const ui=render(false);
  ui.fire({state:s});
  assert.match(ui.text(),/变量监听.*监听方案.*AI \/ MCP/);
  assert.equal(ui.button("副本")["aria-expanded"],"false");
  ui.button("副本").onclick();
  assert.equal(ui.button("副本")["aria-expanded"],"true");
  assert.match(ui.text(),/speed.*控制/);
  const checkbox=ui.all().find(n=>n["aria-label"]==="手动追加 副本");
  assert.match(ui.text(),/临时监听其他方案的变量/);
  assert.match(checkbox["aria-description"],/空格/);
  assert.equal(checkbox["aria-keyshortcuts"],"Space");
  checkbox.checked=true;checkbox.onchange();
  assert.equal(ui.messages.at(-1).action,"togglePlan");
  ui.fire({done:true});
  const table=render("monitor");
  table.fire({state:s});
  table.all().find(n=>n["aria-label"]==="多选分组 · kp").onclick();
  const last=table.messages.at(-1);
  assert.deepEqual([last.action,last.key],["membership","a"]);
  ui.fire({done:true});
  ui.button("Flash 保存记录").onclick();
  ui.button("手动监看").onclick();
  assert.equal(ui.messages.at(-1).action,"flashWatch");
  ui.fire({done:true});
  ui.button("AI / MCP").onclick();
  assert(!ui.button("生成 RAM 授权"));
  assert(!ui.button("写入"));
  ui.button("网页工作台").onclick();
  assert.equal(ui.messages.at(-1).action,"open");
});
test("监看同时显示标注、原名和枚举值，未匹配时保留原值",()=>{
  const ui=render("monitor"),s=state(),row=s.rows[0];
  row.name="test_instance.mode";
  row.annotation={display_name:"运行模式",enum_labels:{"0":"停止","2":"运行"}};
  ui.fire({state:s});
  assert.match(ui.text(),/运行模式.*test_instance\.mode/);
  assert.equal(ui.all().find(n=>n.className==="val").textContent,"运行 (2)");
  assert.equal(ui.all().find(n=>n["aria-label"]==="写入 test_instance.mode").value,"");
  row.annotation.display_name=row.name;
  row.value=3;
  ui.fire({state:s});
  assert.equal(ui.all().filter(n=>n.className==="raw-symbol").length,0);
  assert.equal(ui.all().find(n=>n.className==="val").textContent,"3");
  row.value=null;
  ui.fire({state:s});
  assert.equal(ui.all().find(n=>n.className==="val").textContent,"—");
});

test("Bottom panel · grouped and temporary variables share one watch row",()=>{
  const ui=render("monitor"),s=state();
  s.rows[0].temporary=20; s.rows[0].persistent=25; s.visibleGroups=["temp"];
  ui.fire({state:s});
  assert.equal(ui.all().filter(n=>n.className==="watch-row").length,1);
  assert.match(ui.text(),/临时.*速度/);
  assert(!ui.button("×"));
  assert(ui.button("移除"));
  const field=ui.all().find(x=>x["aria-label"]==="采样周期");
  field.reportValidity=()=>true;
  field.value="15";
  ui.button("应用").onclick();
  const last=ui.messages.at(-1);
  assert.deepEqual([last.action,last.group,last.key,last.period],["period","temp","a",15]);
});

test("Bottom panel · LOG monitor keeps call sites, temporary toggles and group switches",()=>{
  const ui=render("monitor"),s=state();
  s.groups[0].enabled=false;
  s.groups[0].log_enabled=false;
  s.sites[0].listening=false;
  s.sites[0].temp=false;
  ui.fire({state:s});
  assert(ui.button("变量监听 (1)"));
  ui.button("LOG 监听 (1)").onclick();
  assert.match(ui.text(),/LOG 监听 \(1\).*main\.c:1/);
  const logCheck=ui.all().find(n=>n["aria-label"]==="监听 main.c:1");
  assert(logCheck);
  logCheck.checked=true;logCheck.onchange();
  assert.deepEqual([ui.messages.at(-1).action,ui.messages.at(-1).key,ui.messages.at(-1).listening],
    ["logToggle",5,true]);
  ui.fire({done:true});
  const groupCheck=ui.all().find(n=>n["aria-label"]==="开启日志组 速度");
  assert(groupCheck);
  groupCheck.checked=true;groupCheck.onchange();
  assert.deepEqual([ui.messages.at(-1).action,ui.messages.at(-1).group,ui.messages.at(-1).log_enabled],
    ["groupSettings","temp",true]);
});


test("Bottom panel · Flash, RAM and MCP use separate actions",()=>{
  const ui=render("monitor"),s=state();
  s.flash=true;s.rows[0].version=7;
  ui.fire({state:s});
  ui.button("保存").onclick();
  assert.equal(ui.messages.at(-1).value,"2");
  assert.equal(ui.messages.at(-1).persist,true);
  ui.fire({done:true});
  const input=ui.all().find(n=>n["aria-label"]==="写入 kp");
  input.value="4";input.oninput();
  ui.button("写入").onclick();
  const m=ui.messages.at(-1);
  assert.deepEqual([m.value,m.persist,m.version],["4",false,7]);
  ui.fire({done:true});
  const check=ui.all().find(n=>n["aria-label"]==="允许 MCP 修改 RAM · kp");
  check.checked=true;check.onchange();
  assert.equal(ui.messages.at(-1).action,"mcpPermission");
  assert.equal(ui.messages.at(-1).allowed,true);
  ui.fire({done:true});
  ui.fire({state:{...s,online:false}});
  assert(ui.button("保存").disabled);
  assert(ui.all().find(n=>n["aria-label"]==="允许 MCP 修改 RAM · kp").disabled);
});

test("Monitor: manual add has no group, group picker supports multiple selections",()=>{
  const ui=render("monitor"),s=state();
  s.rows=[];s.active="组合1";s.visibleGroups=["temp"];
  s.groups.push({id:"two",name:"方向",variables:{}});
  ui.fire({state:s});
  assert.match(ui.text(),/组合1/);
  ui.button("＋ 变量").onclick();
  assert.equal(ui.messages.at(-1).action,"add");
  assert.equal(ui.messages.at(-1).group,undefined);
  ui.fire({done:true});
  assert.ok(ui.all().find(n=>n["aria-label"]==="开启变量组 速度").checked);
  const input=ui.all().find(n=>n["aria-label"]==="开启变量组 方向");
  input.checked=true;input.onchange();
  const m=ui.messages.at(-1);
  assert.deepEqual([m.action,m.group,m.enabled],["groupSettings","two",true]);
});

test("Side inline watch and bottom group checkboxes are available without management",()=>{
  const s=state();
  s.catalog=[{name:"快调",members:[{key:"a",name:"kp",period:20,groups:[]}],groups:[{sites:["123:1"]}]}];
  const side=render(false);side.fire({state:s});
  assert(side.button("导入日志目录"));
  side.button("侧栏列表").onclick();
  assert(side.button("写入"));
  assert.match(side.text(),/1 变量 · 1 日志/);
  const table=render("monitor");table.fire({state:s});
  const c=table.all().find(n=>n["aria-label"]==="开启变量组 速度");
  c.checked=true;c.onchange();
  assert.equal(table.messages.at(-1).action,"groupSettings");
});

test("Monitor · keep scroll on refresh, reset on LOG switch and support keyboard tabs",()=>{
  const ui=render("monitor"),s=state();
  ui.fire({state:s});
  const pane=()=>ui.all().find(n=>n.role==="tabpanel");
  pane().scrollTo(0,72);
  ui.fire({state:{...s,device:"replacement label"}});
  assert.equal(pane().scrollTop,72);
  ui.button("LOG 监听 (1)").onclick();
  assert.equal(pane()["aria-labelledby"],"monitor-logs");
  assert.notEqual(pane().scrollTop,72);
  assert(!ui.all().some(n=>n.className==="watch-grid"));
  ui.button("LOG 监听 (1)").onkeydown({key:"ArrowLeft",preventDefault(){}});
  assert.equal(pane()["aria-labelledby"],"monitor-watch");
  assert.equal(ui.button("变量监听 (1)")["aria-selected"],"true");
});

test("touch controls are capability-gated and only request navigation",()=>{
  const ui=render(false),s=state();
  ui.fire({state:s});
  assert(!ui.button("触屏控制"));
  ui.fire({state:{...s,status:{...s.status,capabilities:["triggers"]}}});
  ui.button("触屏控制").click();
  assert.equal(ui.messages.at(-1).action,"openDrive");
  assert(!ui.messages.some(m=>m.action==="trigger"||m.action==="write"));
});

test("registered Linux connections hide MCU binding and Flash, but keep variable and LOG actions",()=>{
  const ui=render(false),s=state();
  s.registered=true;s.transportLabel="远程车端 · Linux 程序";
  ui.fire({state:s});
  assert.match(ui.text(),/程序已注册变量/);
  assert(!ui.button("手动导入")&&!ui.button("绑定索引")&&!ui.button("Flash 保存记录"));
  assert(!ui.button("导入最新产物")&&!ui.text().includes("编译后 ·"));
  assert(ui.button("离线查看 ELF"));
  assert(!ui.button("＋ 变量").disabled);
  assert(!ui.button("＋ 日志").disabled);
});

test("离线侧栏提供工作区最新产物、手动选择与纯离线查看，分别路由到既有命令",()=>{
  for (const [title,action] of [["导入最新产物","importLatest"],["手动导入","import"],
    ["离线查看 ELF","inspectArtifact"],["编译后 · 提示导入","configureBuildImport"]]) {
    const ui=render(false);
    const s={...state(),device:"",connected:false,online:false,bound:false,status:{},rows:[],groups:[],sites:[]};
    ui.fire({state:s});
    assert(!ui.button("绑定索引"));
    assert(!ui.all().some(n=>n.tag==="details" && n.all().includes(ui.button(title))));
    ui.button(title).click();
    assert.equal(ui.messages.at(-1).action,action);
    assert.equal(ui.messages.at(-1).scope,s.scope);
    assert.equal(ui.messages.at(-1).path,undefined);
  }
});

test("MCU 主操作显示编译导入模式，已绑定后收起手动导入和绑定入口",()=>{
  const ui=render(false),s={...state(),bound:false,importAfterBuild:"auto"};
  ui.fire({state:s});
  assert.equal(ui.button("导入最新产物").className,"primary");
  assert(ui.button("编译后 · 自动导入电脑"));
  assert(ui.button("绑定索引"));
  assert(ui.all().find(n=>n.className==="index-needed").all().includes(ui.button("手动导入")));
  ui.fire({state:{...s,bound:true,importAfterBuild:"off"}});
  const details = ui.all().find(n=>n.className==="metadata");
  assert(details.all().includes(ui.button("手动导入")));
  assert(details.all().includes(ui.button("绑定索引")));
  assert(!details.all().includes(ui.button("导入最新产物")));
  assert(ui.button("编译后 · 已关闭"));
  ui.button("导入最新产物").click();
  assert.equal(ui.messages.at(-1).action,"importLatest","关闭检测后仍可按需导入");
});

test("最近导入状态在未绑定时显示纯文本，切换已绑定 MCU 或 Linux 后隐藏",()=>{
  const ui=render(false),s={...state(),bound:false};
  const summary=()=>ui.all().find(n=>n.className==="hint build-import-status");
  ui.fire({state:{...s,device:"",online:false,buildImportSummary:""}});
  assert(!summary());
  const waiting="电脑已导入 <img>.axf · fe690ee5，等待匹配的 MCU";
  ui.fire({state:{...s,device:"",online:false,buildImportSummary:waiting}});
  assert.equal(summary().textContent,waiting);
  assert.equal(summary().all().length,1);
  const matched={...s,buildImportSummary:"E18.axf · fe690ee5，已匹配，可绑定"};
  ui.fire({state:matched});
  assert.equal(summary().textContent,matched.buildImportSummary);
  assert(!ui.text().includes("导入当前固件"));
  ui.fire({state:{...matched,bound:true}});
  assert(!summary());
  ui.fire({state:{...matched,registered:true}});
  assert(!summary());
  ui.fire({state:s});
  assert(!summary());
  assert(ui.text().includes("导入当前固件"));
});

test("未受信工作区禁用产物检测与配置，文件选择和离线查看仍可用",()=>{
  const ui=render(false);
  ui.fire({state:{...state(),trusted:false,bound:false}});
  const count=ui.messages.length;
  for (const label of ["导入最新产物","编译后 · 提示导入"]) {
    assert(ui.button(label).disabled);
    assert.match(ui.button(label).title,/信任工作区/);
    ui.button(label).click();
  }
  assert.equal(ui.messages.length,count);
  assert(!ui.button("手动导入").disabled);
  assert(!ui.button("离线查看 ELF").disabled);
});

test("editing periods keeps the initial revision, validates immediately, and clears on session change",()=>{
  const ui=render("monitor"),s=state();
  ui.fire({state:s});
  const field=name=>ui.all().find(node=>node["aria-label"]===name);
  const period=field("采样周期");
  period.value="17";period.oninput();
  ui.fire({state:{...s,groupsRevision:21,revision:9}});
  ui.button("应用").click();
  assert.deepEqual([ui.messages.at(-1).period,ui.messages.at(-1).revision,ui.messages.at(-1).groupsRevision],[17,4,9]);
  ui.fire({done:true});
  ui.button("LOG 监听 (1)").click();
  const log=field("日志组周期");
  log.value="0";log.oninput();
  assert(ui.button("应用本组设置").disabled);
  log.value="700";log.oninput();
  assert(!ui.button("应用本组设置").disabled);
  ui.fire({state:{...s,scope:"new-session"}});
  assert.equal(String(field("日志组周期").value),"100");
});

test("a hidden group form opens when creating a new group and a folded plan list opens for creation",()=>{
  const full=render(),side=render(false);
  full.fire({state:state()});side.fire({state:state()});
  full.button("新建分组").click();
  assert(full.all().some(node=>node["aria-label"]==="分组名"));
  side.button("监听方案").click();
  side.button("新建").click();
  assert(side.all().some(node=>node["aria-label"]==="新方案名称"));
});

test("local variable filter preserves subscriptions and matches annotated names, tags and groups",()=>{
  const ui=render("monitor"),s=state();
  s.rows[0].annotation={display_name:"左轮速度",tags:["里程"]};
  ui.fire({state:s});
  const filter=ui.all().find(n=>n.type==="search");
  const row=ui.all().find(n=>n.dataset.key==="a");
  filter.value="里程 速度";filter.oninput();
  assert.equal(row.hidden,false);
  filter.value="不存在";filter.oninput();
  assert.equal(row.hidden,true);
  filter.onkeydown({key:"Escape",preventDefault(){}});
  assert.equal(row.hidden,false);
  assert.deepEqual(ui.messages.map(m=>m.action),["ready"]);
});

test("the Write version remains pinned through additional keystrokes and a live update",()=>{
  const ui=render("monitor"),s=state();
  s.rows[0].version=7;
  ui.fire({state:s});
  const input=ui.all().find(x=>x["aria-label"]==="写入 kp");
  input.value="1";input.oninput();
  ui.fire({state:{...s,rows:[{...s.rows[0],value:9,version:8}]}});
  input.value="1.4";input.oninput();
  ui.button("写入").click();
  assert.deepEqual([ui.messages.at(-1).version,ui.messages.at(-1).value],[7,"1.4"]);
});

test("Flash section reports demand separately from mutation messages",()=>{
  const side=render(false), monitor=render("monitor"), management=render();
  assert.equal(side.messages[0].flashOpen,false);
  assert.equal(monitor.messages[0].flashOpen,false);
  assert.equal(management.messages[0].flashOpen,true);
  side.fire({state:state()});
  side.button("Flash 保存记录").onclick();
  assert.equal(side.messages.at(-1).action,"flashVisibility");
  assert.equal(side.messages.at(-1).visible,true);
  const refresh=side.all().find(e=>e.title==="重新读取 Flash 记录");
  refresh.onclick();
  assert.deepEqual([side.messages.at(-1).action,side.messages.at(-1).scope],["refreshFlash","one"]);
  side.button("Flash 保存记录").onclick();
  assert.equal(side.messages.at(-1).visible,false);
  assert(!side.all().some(e=>e.title==="重新读取 Flash 记录"));
});

test("read-only variables cannot grant MCP write access even with a stale permission flag",()=>{
  const ui=render("monitor"),s=state();
  s.rows[0].writable=false;
  s.rows[0].mcpAllowed=true;
  ui.fire({state:s});
  const box=()=>ui.all().find(n=>n["aria-label"]==="允许 MCP 修改 RAM · kp");
  assert(ui.button("写入").disabled && ui.button("保存").disabled && box().disabled);
  assert.equal(box().checked,false);
  assert.match(ui.text(),/只读/);
  assert.match(box()["aria-description"],/只读变量/);
  box().checked=true;
  box().onchange();
  assert.equal(box().checked,false);
  assert.deepEqual(ui.messages.map(m=>m.action),["ready"]);
  s.rows[0].writable=true;
  s.rows[0].mcpAllowed=false;
  ui.fire({state:s});
  assert.match(box()["aria-description"],/不会立即写入/);
});

test("AI controls · require capability, pin the annotation target, keep monitoring independent",()=>{
  const ui=render("monitor"),s=state();
  Object.assign(s,{annotationAvailable:true,annotationBuildId:"firmware",annotationIndexDigest:"index"});
  ui.fire({state:s});
  assert(ui.button("标注"));
  assert(!ui.button("AI 生成"));
  const available={...s,annotationAIAvailable:true};
  ui.fire({state:available});
  ui.button("AI 生成").click();
  assert.deepEqual(JSON.parse(JSON.stringify(ui.messages.at(-1))),{
    action:"annotationGenerate",scope:"one",target:{build_id:"firmware",index_digest:"index",var_key:"a"},
  });
  ui.button("AI 批量标注").click();
  assert.equal(ui.messages.at(-1).action,"annotationBatch");
  ui.button("标注任务").click();
  assert.equal(ui.messages.at(-1).action,"annotationJobs");
  ui.fire({state:{...available,annotationAIBusy:true}});
  assert(ui.button("AI 批量标注").disabled);
  ui.button("LOG 监听 (1)").click();
  assert.equal(ui.button("LOG 监听 (1)")["aria-selected"],"true");
  ui.button("变量监听 (1)").click();
  ui.fire({state:{...available,rows:[{...s.rows[0],annotation:{display_name:"速度"}}]}});
  assert(ui.button("标注"));
  assert(!ui.button("AI 生成"));
  ui.fire({state:{...available,trusted:false}});
  assert(ui.button("AI 生成").disabled);
  assert(ui.button("标注任务").disabled);
});

test("web_ui panel/off suppress incompatible browser links while legacy Host still works",()=>{
  const ui=render(false),s=state();
  for(const [mode,full,drive] of [[undefined,true,true],["full",true,true],["panel",false,true],["off",false,false]]) {
    ui.fire({state:{...s,status:{...s.status,capabilities:["triggers"],web_ui:mode}}});
    assert.equal(!!ui.button("网页工作台"),full);
    assert.equal(!!ui.button("触屏控制"),drive);
  }
});
