import {setupLogs} from "./logs.js?v=12";
import { createFlashManager, flashRows } from "./flash-manager.js?v=6";

const $ = (id) => document.getElementById(id);
const client = crypto.randomUUID?.() || `web-${Date.now()}-${Math.random()}`;
const state = {snapshot: null, index: null, indexes: [], histories: new Map(), values: new Map()};
const palette = ["#69dfb2", "#f6bf72", "#8dc6fa", "#f593af", "#d0b8fc"];
const indexCache = new Map();
const fileLimits = new Map();
const expandedFiles = new Set();
const watchDrafts = new Map();
const temporaryWatch = new Map();
const order = new Intl.Collator("zh-CN", {numeric: true, sensitivity: "base"});
let initializedFiles = false;
let watchSignature;
let pause = false;
let frameDirty = true;
let socket;
let role;
let selectedVariable = null;
let selectedVariableDigest = "";
const pairedToken = sessionStorage.getItem("smartcarPair") || "";
const controlTokens = new Map();
const annotationCaches = new Map();

function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
}

async function api(path, {method = "GET", body, raw = false, signal} = {}) {
  const headers = body && !raw ? {"Content-Type": "application/json"} : {};
  if (pairedToken) headers.Authorization = `Bearer ${pairedToken}`;
  const response = await fetch(`./api/v1/${path}`, {
    method, signal,
    headers,
    body: body && !raw ? JSON.stringify(body) : body,
  });
  const result = await response.json().catch(()=>{
    throw Object.assign(new Error("网关响应异常（HTTP "+response.status+"），请检查设备连接。"),{status:response.status});
  });
  if (!response.ok) {
    if (response.status === 409 && method !== "GET" && !path.startsWith("history/")) {
      accept(await api("workspace"));
      throw Object.assign(new Error("配置已变化，已刷新。请核对后重新操作。"),{status:409});
    }
    if (response.status === 403 && role === "edge") throw new Error("香橙派直访页面无此权限，请在本机工作台连接该地址后操作。");
    throw Object.assign(new Error(String(result.detail || "请求失败")),{status:response.status});
  }
  return result;
}

function device() {
  return state.snapshot?.devices.find((item) => item.device_id === state.snapshot.selected);
}

function valuesFor(section) {
  return state.snapshot?.[section]?.[device()?.device_id] || {};
}

function watchSession(selected = device()) {
  return selected ? `${selected.device_id}/${selected.session_id}` : "";
}

function deviceSchemes(selected = device()) {
  return state.snapshot?.device_schemes?.[selected?.device_id] || {names: [], watch: {}};
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function feedback(message, error = false) {
  $("plan-feedback").textContent = message;
  $("plan-feedback").classList.toggle("error",error);
  $("watch-feedback").textContent = message;
  $("watch-feedback").classList.toggle("error", error);
}

const plansModel = globalThis.SmartCarPlans;
let library = [], catalogStamp, selection = new Map(), leaseScope;
const manualKeys=new Set();
let loadingPlans = false, listSignature;
const expandedPlans = new Set();

function libraryUpdate(force = false) {
  const d = device(), snapshot = state.snapshot;
  const stamp = plansModel.stamp(snapshot,d);
  if (stamp === catalogStamp && !force) return;
  const scope = JSON.stringify([snapshot?.instance_id,watchSession(),d?.active_index,d?.online]);
  if (scope !== leaseScope) {
    selection = new Map();
    manualKeys.clear();
    watchDrafts.clear();
    expandedPlans.clear();
    leaseScope = scope;
  }
  catalogStamp = stamp;
  library = [];
  loadingPlans = Boolean(d?.online && deviceSchemes().names?.length);
  planSignature = listSignature = watchSignature = null;
  renderPlans();
  if (!loadingPlans) return;
  plansModel.catalog(snapshot,d,api).then(entries=>{
    if (stamp !== catalogStamp) return;
    library = entries;
    loadingPlans = false;
    listSignature = watchSignature = planSignature = null;
    renderPlans();
    renderSymbols();
    renderWatch();
  }).catch(error=>feedback(error.message,true));
}

function currentKeys() {
  return new Set(Object.keys(temporaryWatch.get(watchSession()) || {}));
}

function forgetWatch(key) {
  manualKeys.delete(key);
  for (const [id,keys] of selection) {
    keys.delete(key);
    if (!keys.size) selection.delete(id);
  }
  watchDrafts.delete(key);
  flash.forget(key);
  listSignature=null;
}

function planMemberships(key) {
  return library.flatMap(p=>p.groups.filter(g=>g.variables?.[key]).map(g=>({plan:p,group:g})));
}

function renderLibrary() {
  syncChecks();
  const index = state.activeIndex;
  const sig = JSON.stringify([catalogStamp,index?.digest,loadingPlans,[...expandedPlans],[...selection].map(([id,keys])=>[id,keys.size]),saving]);
  if (sig===listSignature) return;
  listSignature=sig;
  const byKey=new Map((index?.variables||[]).map(v=>[v.key,v]));
  if(!$("plan-library").hidden){
    const container=$("plan-list");
    container.replaceChildren();
    if (!library.length) container.append(element("small","",loadingPlans ? "正在读取方案…" : "暂无方案，可直接手动监听。"));
    for (const plan of library) {
      const id=plan.id||plan.name, open=expandedPlans.has(id), members=plansModel.members(plan.groups);
      const box=element("div","plan-card"),line=element("div","plan-line");
      const toggle=element("input","");
      toggle.type="checkbox";
      const held=selection.get(id);
      const eligible=members.filter(m=>m.period && byKey.get(m.key)?.readable);
      toggle.checked=!!held?.size;
      toggle.indeterminate=!!held?.size && eligible.some(m=>!held.has(m.key));
      toggle.disabled=saving || !device()?.online || (!toggle.checked && (!!plan.error || !eligible.length));
      toggle.setAttribute("aria-label","监听方案 "+plan.name);
      toggle.title=toggle.checked?"从当前监听移除该方案的变量":"将方案变量加入当前监听";
      toggle.onchange=()=>run(()=>togglePlan(plan,toggle.checked));
      const name=button((open?"▾  ":"▸  ")+plan.name,()=>{
        if(open) expandedPlans.delete(id); else expandedPlans.add(id);
        renderLibrary();
      });
      name.className="plan-name";
      name.setAttribute("aria-expanded",String(open));
      if(plan.name!==deviceSchemes().active||held?.size)line.append(toggle);
      line.append(name);
      if (plan.name===deviceSchemes().active) line.append(element("small","saved-source","当前方案"));
      const siteCount=new Set(plan.groups.flatMap(g=>g.log_sites||[])).size;
      line.append(element("small","",plan.error?"读取失败":members.length+" 变量 · "+siteCount+" 日志"));
      box.append(line);
      if (open) {
        for(const g of plan.groups){
          if(!g.log_sites?.length)continue;
          const row=element("div","plan-member");
          row.append(element("strong","",g.name+" · 日志"),
            element("small","",g.log_sites.length+" 个调用点 · "+(g.log_period_ms??100)+" ms"+(g.log_alarm?" · 告警":"")+(g.enabled===false?" · 停用":"")));
          if(plan.name===deviceSchemes().active)row.append(button("编辑日志",()=>editGroupLogs(g),saving));
          box.append(row);
        }
        if (plan.error || !members.length) box.append(element("small","",plan.error||"暂无变量"));
        for (const m of members) {
          const v=byKey.get(m.key);
          const row=element("div","plan-member");
          row.append(element("strong","",symbolLabel(v?.name||m.key, annotationForIndex(index?.digest,m.key))));
          if (!v) row.append(element("small","","未匹配索引"));
          for (const group of m.groups) {
            const item=element("div","source-line");
            item.append(element("span","",group.name+" · "+group.period+" ms"+(group.enabled?"":" · 停用")));
            const remove=button("移出组",()=>saveMember(plan,m.key,null,group.id),saving);
            remove.className="danger-text";
            remove.title="从「"+plan.name+" / "+group.name+"」移除，不影响其他来源";
            item.append(remove);
            row.append(item);
          }
          box.append(row);
        }
      }
      container.append(box);
    }
  }
}

async function togglePlan(plan,on) {
  if (saving || !library.includes(plan)) throw Error("方案已变化，请重新选择");
  const scope=leaseScope, owner=selection, id=plan.id||plan.name;
  const readable=new Set(state.activeIndex?.variables.filter(v=>v.readable).map(v=>v.key));
  const keys=owner.get(id)||new Set();
  const entries=plansModel.members(plan.groups);
  const requested=on ? entries.filter(m=>m.period && readable.has(m.key)).map(m=>m.key) : [...keys];
  const shared=new Set();
  if(!on)for(const [other,set] of owner)if(other!==id)for(const key of set)shared.add(key);
  saving=true;
  renderLibrary();
  let changed=0;
  try {
    for(const key of requested){
      if(scope!==leaseScope || !device()?.online)throw Error("设备已切换或离线，请核对监听");
      const present=currentKeys().has(key);
      if(on && present && ![...owner.values()].some(set=>set.has(key)))manualKeys.add(key);
      if(on ? !present : present && !shared.has(key) && !manualKeys.has(key)){
        const entry=entries.find(item=>item.key===key);
        await updateTemporary(key,on?Math.max(entry?.period||20,device().min_period||1):null);
        changed++;
      }
      if(on){keys.add(key);owner.set(id,keys);}
      else keys.delete(key);
    }
    feedback(on?"已添加 "+changed+" 个监听":"已从当前监听移除 "+changed+" 个变量");
  } finally {
    if(!keys.size)owner.delete(id);
    saving=false;
    listSignature=null;
    renderLibrary();
    renderWatch();
  }
}

function saveMember(plan,key,period,groupId) {
  return enqueueGroupTask(async () => {
    if (!library.includes(plan)) throw new Error("方案已变化，请重新选择");
    const d = device(), live = deviceSchemes();
    const revision = live.groups_revision ?? (d?.source === "remote" ? undefined : state.snapshot.groups_revision);
    if (!Number.isInteger(revision) || !d?.build_id || !d?.online ||
        (d.source === "remote" && !Number.isInteger(d.edge_revision))) {
      throw new Error("请刷新设备和分组版本");
    }
    const source = plan.name === live.active && hasGroups(live)
      ? {name: live.active, id: live.active_id, groups: live.groups}
      : plan;
    const groups = plansModel.edit(source, key, period, groupId, crypto.randomUUID?.() || client + "-" + Date.now());
    saving = true;
    feedback("正在保存…");
    try {
      const result = await mutate("groups_apply", {
        scheme: plan.name, build_id: d.build_id, base_groups_revision: revision,
        groups: groups.map((g, order) => ({...g, order, build_id: g.build_id || d.build_id})),
      });
      if (result.type !== "snapshot") throw new Error("分组保存未确认，请刷新");
      feedback((period === null ? "已移出分组 · " : "已保存到 · ") + plan.name);
    } finally {
      saving = false;
      renderPlans();
      renderSymbols();
      renderWatch();
    }
  });
}

let planSignature, planScope;
let saving = false;
let groupTaskQueue = Promise.resolve();
const hasGroups = plan => Boolean(plan.active && Array.isArray(plan.groups));
const groupKey = group => "group:" + group.id;
const defaultPeriod = (d = device()) => Math.min(65535, Math.max(20, d?.min_period || 1));

function enqueueGroupTask(task) {
  const next = groupTaskQueue.then(task, task);
  groupTaskQueue = next.catch(() => {});
  return next;
}

function renderPlans() {
  renderLibrary();
  const d = device(), p = deviceSchemes();
  const scope = JSON.stringify([watchSession(), d?.active_index, p.active, p.active_id]);
  const signature = JSON.stringify([scope, d?.online, p.names, p.groups,state.activeIndex?.digest]);
  if (signature === planSignature) return;
  const changed = scope !== planScope;
  planScope = scope;
  planSignature = signature;
  if (changed) {
    feedback("");
    watchDrafts.clear();
  }
  const online = Boolean(d?.online);
  const groups = hasGroups(p) ? p.groups : [];
  const names = p.names || [];
  const plans = names.map(name => [name, name]);
  if (!p.active) plans.unshift(["", "未选择方案"]);
  options($("schemes"), plans, p.active || "");
  $("schemes").disabled = !online || !names.length;
  $("new-plan").disabled = $("save").disabled = !online;
  for (const id of ["rename-plan","copy-plan","delete"]) $(id).disabled = !online || !p.active;
  const logCount=new Set(groups.flatMap(g=>g.log_sites||[])).size;
  $("plan-summary").textContent=p.active?groups.length+" 组 · "+plansModel.members(groups).length+" 变量 · "+logCount+" 日志":"";
  $("new-group").disabled=!online||groups.length>=32||!hasGroups(p);
  $("group-count").textContent=groups.length?groups.length+" 组 · 勾选启用监听":"0 组";
  if(changed) {
    closeEdit("group");
    closeEdit("plan");
    expandedGroups.clear();
  }
  const list=$("group-list");
  list.replaceChildren();
  for(const group of groups){
    const item=element("div","group-line");
    const pick=element("input","group-check");
    pick.type="checkbox";
    pick.checked=group.enabled!==false;
    pick.setAttribute("aria-label","启用监听组 "+group.name);
    pick.title="本次连接监听组内变量，不影响日志";
    pick.onchange=()=>run(async()=>{
      const on=pick.checked;
      try{
        await editGroups(all=>{findGroup(all,group.id).enabled=on;});
        feedback((on?"已启用分组 · ":"已停用分组 · ")+group.name);
      }finally{
        planSignature=null;renderPlans();renderSymbols();renderWatch();
      }
    });
    const label=button(group.name,()=>{
      if(expandedGroups.has(group.id))expandedGroups.delete(group.id);else expandedGroups.add(group.id);
      planSignature=null;renderPlans();
    });
    label.className="group-name";
    label.setAttribute("aria-expanded",String(expandedGroups.has(group.id)));
    const rename=button("改名",()=>groupEdit("rename",group),!online);
    const remove=button("×",()=>groupEdit("delete",group),!online);
    remove.className="square remove";
    remove.title="删除分组及其订阅 · "+group.name;
    remove.setAttribute("aria-label","删除分组 "+group.name);
    const add=button("＋ 变量",()=>{
      $("query").focus();
      feedback("点击变量旁的「分组」，勾选「"+group.name+"」及其他目标组");
    },!online);
    add.title="将左侧变量添加到 "+group.name;
    const keys=Object.keys(group.variables||{});
    const logCount=(group.log_sites||[]).length;
    const auto=element("label","check");
    const autoBox=element("input","group-default");
    autoBox.type="checkbox";
    autoBox.checked=group.default_enabled??pick.checked;
    autoBox.disabled=!online||saving;
    autoBox.title="下次连接时自动监听组内变量";
    autoBox.onchange=()=>run(async()=>{
      const value=autoBox.checked;
      try{await editGroups(all=>{findGroup(all,group.id).default_enabled=value;});}
      finally{planSignature=null;renderPlans();}
    });
    auto.append(autoBox,document.createTextNode("默认开启"));
    item.append(pick,label,auto,element("small","",keys.length+" 变量"+(logCount?" · "+logCount+" 日志":"")),add,
      button("日志 "+logCount,()=>editGroupLogs(group),!online),rename,remove);
    if(expandedGroups.has(group.id)){
      const rows=element("div","group-members");
      const vars=new Map(state.activeIndex?.variables.map(v=>[v.key,v.name]));
      if(!keys.length)rows.append(element("small","","点击「＋ 变量」后，从变量列表添加。"));
      for(const key of keys){
        const name=symbolLabel(vars.get(key)||key,annotationForIndex(state.activeIndex?.digest,key));
        const del=button("×",()=>changeSource(key,groupKey(group),null),!online);
        del.title="从 "+group.name+" 移除 "+name;
        del.className="square remove";
        const row=element("div","row");
        row.append(element("span","",name),element("small","",group.variables[key]+" ms"),del);
        rows.append(row);
      }
      item.append(rows);
    }
    list.append(item);
  }
  syncChecks();
  $("group-hint").textContent=!p.active?"在上方选择或新建方案即可添加分组。":
    !hasGroups(p)?"请先选择支持分组的方案。":!groups.length?"点击 ＋ 创建第一个分组。":"";
}

const expandedGroups=new Set();
function syncChecks(){
  const groups=deviceSchemes().groups||[];
  $("group-list").querySelectorAll(".group-check").forEach((pick,i)=>{
    const g=groups[i];
    if(!g)return;
    pick.checked=g.enabled!==false;
    pick.disabled=saving||!device()?.online;
  });
}
function editGroupLogs(group){
  if(!$("plan-library").hidden)$("show-plans").click();
  showPage("logs");
  logs.openGroup(group.id);
}

function findGroup(groups,id) {
  const g = groups.find(item => item.id === id);
  if (!g) throw new Error("分组已变化，请重新选择");
  return g;
}

function editGroups(edit) {
  return enqueueGroupTask(async () => {
    const d = device(), p = deviceSchemes();
    const revision = p.groups_revision ?? (d?.source === "remote" ? undefined : state.snapshot.groups_revision);
    if (!d?.online || !d.build_id || !hasGroups(p) || !Number.isInteger(revision) ||
        (d.source === "remote" && !Number.isInteger(d.edge_revision))) {
      throw new Error("缺少设备、活动方案或分组版本，请刷新后再操作");
    }
    const groups = p.groups.map(g => ({...g, variables:{...g.variables}, log_sites:[...(g.log_sites || [])]}));
    edit(groups);
    saving = true;
    feedback("正在保存…");
    try {
      const result = await mutate("groups_apply", {
        scheme:p.active, build_id:d.build_id, base_groups_revision:revision,
        groups:groups.map((g, order) => ({...g,order,build_id:g.build_id || d.build_id,
          enabled:g.enabled !== false,log_period_ms:g.log_period_ms ?? 100,log_alarm:g.log_alarm ?? false}))
      });
      const current = device();
      if (result.type !== "snapshot" || current?.device_id !== d.device_id ||
          current?.session_id !== d.session_id || deviceSchemes().active !== p.active)
        throw new Error("方案已变化，请核对保存结果");
      feedback("已保存到「" + p.active + "」");
      return result;
    } catch (error) {
      feedback(error.message, true);
      throw error;
    } finally {
      saving = false;
      renderPlans();
      renderSymbols();
      renderWatch();
    }
  });
}

function closeEdit(kind){
  $(kind+"-edit").hidden=true;
  if(kind==="plan"){
    $("schemes").hidden=false;
    $("plan-actions").hidden=false;
  }
}

function inlineEdit(kind,title,value,commit){
  const form=$(kind+"-edit"),input=kind==="plan"?$("scheme-name"):$("group-name");
  const scope=planScope,revision=state.snapshot.revision,edge=device()?.edge_revision,groups=deviceSchemes().groups_revision;
  if(kind==="plan"){
    $("schemes").hidden=true;
    $("plan-actions").hidden=true;
  }else{
    const parent=page==="logs"?$("log-editor"):$("group-tools");
    parent.after(form);
  }
  form.hidden=false;
  input.placeholder=title;
  input.value=value;
  input.select();
  input.focus();
  form.onkeydown=e=>{if(e.key==="Escape"){e.preventDefault();closeEdit(kind);}};
  $(kind+"-cancel").onclick=()=>closeEdit(kind);
  form.onsubmit=async e=>{
    e.preventDefault();
    const name=input.value.trim(),submit=form.querySelector('[type="submit"]');
    if(submit.disabled)return;
    if(!name){feedback("名称不能为空",true);return;}
    if(scope!==planScope||revision!==state.snapshot.revision||edge!==device()?.edge_revision||groups!==deviceSchemes().groups_revision){
      closeEdit(kind);feedback("方案已变化，请重新操作",true);return;
    }
    submit.disabled=true;
    try{await commit(name);closeEdit(kind);}
    catch(err){feedback(err.message,true);}
    finally{submit.disabled=false;}
  };
}
const planEdit=(title,value,commit)=>inlineEdit("plan",title,value,commit);
function groupEdit(action,group){
  if(action==="delete")return editGroups(groups=>{
    findGroup(groups,group.id);
    groups.splice(groups.findIndex(g=>g.id===group.id),1);
  });
  inlineEdit("group",group?"分组新名称":"输入分组名称",group?.name||"",async name=>{
    const id=group?.id||crypto.randomUUID?.()||client+"-"+Date.now();
    await editGroups(groups=>{
      if(groups.some(g=>g.name===name&&g.id!==id))throw Error("分组名已存在");
      if(group)findGroup(groups,id).name=name;
      else groups.push({id,name,enabled:false,default_enabled:false,log_enabled:false,default_log_enabled:false,variables:{},log_sites:[]});
    });
    if(page==="logs")logs.openGroup(id);
  });
}

// Manual watches are shared across workbenches. Group and plot demand is separate.
async function updateTemporary(key,period) {
  const scope=leaseScope;
  const result=await mutate("watch_temporary",{key,period});
  if(scope!==leaseScope || result.type!=="temporary_watch" || watchSession(result)!==watchSession())
    throw Error("监听会话已变化，请重新核对");
  const actual=result.entries[key];
  if(period==null ? actual!=null : actual!==period)throw Error("网关未确认监听修改");
  if(period==null)forgetWatch(key);
}

async function changeSource(key, id, period) {
  if (id === "temporary") {
    if(saving)throw Error("方案操作进行中，请稍后重试");
    await updateTemporary(key,period);
    flash.forget(key);
    renderLibrary();
    feedback(period==null?"已从当前监听移除":"已更新监听 · "+period+" ms");
    return;
  }
  else if (id === "plot") await mutate("plot",{key,period});
  else if (id.startsWith("group:")) {
    await editGroups(groups => {
      const g = findGroup(groups,id.slice(6));
      if (period === null) delete g.variables[key];
      else g.variables[key] = period;
    });
  } else throw new Error("目标分组已变化，请重新选择");
  feedback(period==null?"已从方案移除":"方案已更新");
}

function pickGroups(title, groups, included, help="勾选可加入多个组，取消勾选可移出。不会更改临时监听或组开关。") {
  if (!groups.length) throw new Error("请先在当前方案中新建分组");
  const dialog=element("dialog","membership-picker");
  dialog.append(element("strong","",title),element("p","",help));
  const choices=groups.map(g=>{
    const label=element("label","check");
    const input=document.createElement("input");
    input.type="checkbox";
    input.value=g.id;
    input.checked=included(g);
    label.append(input,document.createTextNode(g.name));
    dialog.append(label);
    return input;
  });
  const actions=element("div","row");
  const confirm=button("确定",()=>dialog.close("save"));
  confirm.className="primary";
  actions.append(button("取消",()=>dialog.close()),confirm);
  dialog.append(actions);
  document.body.append(dialog);
  return new Promise(resolve=>{
    dialog.onclose=()=>{
      dialog.remove();
      resolve(dialog.returnValue==="save"?new Set(choices.filter(c=>c.checked).map(c=>c.value)):null);
    };
    dialog.showModal();
  });
}

async function editMembership(key, name, log=false) {
  const version=()=>{
    const p=deviceSchemes();
    return JSON.stringify([state.snapshot.instance_id,watchSession(),device()?.active_index,p.active,p.active_id,p.groups_revision]);
  };
  const before=version(), groups=deviceSchemes().groups||[];
  const has=g=>log?(g.log_sites||[]).includes(key):Object.hasOwn(g.variables||{},key);
  const selected=await pickGroups("分组 · "+name,groups,has);
  if (!selected || groups.every(g=>selected.has(g.id)===has(g))) return;
  await editGroups(list=>{
    if(before!==version())throw new Error("会话或分组已变化，请重新选择");
    const period=temporaryWatch.get(watchSession())?.[key]??defaultPeriod(device());
    for(const g of list){
      const add=selected.has(g.id);
      if(add===has(g))continue;
      if(log)g.log_sites=add?[...g.log_sites,key]:g.log_sites.filter(k=>k!==key);
      else if(add)g.variables[key]=period;
      else delete g.variables[key];
    }
  });
  feedback("已更新分组 · "+name);
}

async function setVariableWatch(key, on) {
  if (!device()?.online) throw new Error("设备离线");
  await changeSource(key,"temporary",on?defaultPeriod(device()):null);
}

function button(label, action, unavailable = false) {
  const item = document.createElement("button");
  item.textContent = label;
  item.disabled = unavailable;
  item.addEventListener("click", () => run(action));
  return item;
}

function options(element, entries, selected) {
  element.replaceChildren(...entries.map(([value, label]) => new Option(label, value)));
  if (entries.some(([value]) => value === selected)) element.value = selected;
}

async function run(action) {
  try {
    await action();
  } catch (error) {
    notice(error.message, true);
    feedback(error.message, true);
  }
}

async function mutate(action, fields = {}, captured = state.snapshot) {
  const selected = captured.devices.find((item) => item.device_id === captured.selected);
  if(action==="watch_temporary"||action==="watch_renew")fields={...fields,shared:true};
  const result = await api("workspace", {
    method: "POST",
    body: {
      action, workspace_id: captured.workspace_id, client_id: client,
      request_id: crypto.randomUUID?.() || `${client}-${performance.now()}`,
      base_revision: captured.revision, device_id: selected?.device_id, session_id: selected?.session_id,
      edge_revision: selected?.edge_revision, ...fields,
    },
  });
  if (result.type === "snapshot") accept(result);
  if (result.type === "temporary_watch") {
    const key = watchSession(result);
    if (captured.instance_id !== state.snapshot.instance_id ||
        !state.snapshot.devices.some(d => d.online && watchSession(d) === key)) {
      throw new Error("设备已离线或会话已变化，请核对监听");
    }
    if (JSON.stringify(temporaryWatch.get(key) || {}) !== JSON.stringify(result.entries)) {
      if (Object.keys(result.entries).length) temporaryWatch.set(key, result.entries);
      else temporaryWatch.delete(key);
      renderSymbols();
      renderWatch();
    }
  }
  return result;
}

function preferredIndex(selected, indexes, current) {
  if (!selected?.online || !selected.build_id) return current || "";
  const matches = indexes.filter(entry => entry.build_id === selected.build_id);
  return matches.find(entry => entry.digest === selected.active_index)?.digest ||
    matches.find(entry => entry.digest === current)?.digest ||
    (matches.length === 1 ? matches[0].digest : "");
}

let indexRequest = 0;
async function refreshIndexes(imported = "") {
  const request = ++indexRequest;
  const indexes = await api("indexes");
  if (request !== indexRequest) return;
  state.indexes = indexes;
  const selected = device();
  const key = imported || preferredIndex(selected, indexes, $("indexes").value);
  options($("indexes"), [["", "选择索引"], ...indexes.map(entry => [
    entry.digest, `${entry.digest === selected?.active_index ? "已绑定 · " :
      selected?.build_id && entry.build_id === selected.build_id ? "匹配 · " : ""}${entry.source} · ${entry.build_id?.slice(0, 8) || "无构建标记"} · ${entry.digest.slice(0, 8)}`,
  ])], key);
  renderBinding();
  if (key && key !== state.index?.digest) await viewIndex(key);
}

function cachedIndex(key) {
  if (!indexCache.has(key)) {
    const pending = api(`indexes/${key}`).catch((error) => {
      indexCache.delete(key);
      throw error;
    });
    indexCache.set(key, pending);
  }
  return indexCache.get(key);
}

async function viewIndex(key) {
  if (!key) return false;
  state.wantedIndex = key;
  const index = await cachedIndex(key);
  if (state.wantedIndex !== key) return false;
  const changing = state.index?.digest !== index.digest;
  // Switching build/index would discard unsaved annotation edits.  Ask the
  // annotation panel first (a cancelable event) and stay on the old index if
  // the user chooses to keep editing.
  if (changing && selectedVariable && selectedVariableDigest !== index.digest) {
    const request = new CustomEvent("smartcar:variable-selection-clear-request", {
      detail: {reason: "索引/构建已切换", build_id: state.index?.build_id || ""},
      cancelable: true,
    });
    if (!window.dispatchEvent(request)) {
      state.wantedIndex = state.index?.digest || "";
      if (state.index?.digest) $("indexes").value = state.index.digest;
      renderBinding();
      return false;
    }
  }
  if (changing) {
    expandedFiles.clear();
    fileLimits.clear();
    initializedFiles = false;
    $("symbol-file").value = "";
  }
  state.index = index;
  if (state.indexes.some((entry) => entry.digest === index.digest)) {
    $("indexes").value = index.digest;
  }
  if (selectedVariable && selectedVariableDigest !== index.digest) clearVariableSelection("索引已切换");
  renderSymbols();
  renderBinding();
  void ensureAnnotations(index.digest, index.build_id);
  if ($("file-manager").open) renderFileManager();
  return true;
}

let bindingBusy = false;
function renderBinding() {
  const selected = device();
  const candidate = state.indexes.find((entry) => entry.digest === $("indexes").value);
  const active = state.indexes.find((entry) => entry.digest === selected?.active_index);
  const matched = Boolean(selected?.build_id && active?.build_id === selected.build_id);
  let status = "未连接设备";
  if (selected?.online && selected.active_index) {
    status = matched ? "固件索引已匹配" : "索引已绑定";
  } else if (selected?.online) {
    const count = state.indexes.filter(entry => entry.build_id === selected.build_id).length;
    status = !selected.build_id ? "设备未提供构建标识" :
      !count ? "缺少匹配索引 · 请导入对应 ELF / AXF" :
      count > 1 ? "多个索引匹配 · 请选择" : "已连接 · 尚未绑定索引";
  }
  if (selected?.online && candidate && candidate.digest !== selected.active_index) {
    if (selected.build_id && candidate.build_id !== selected.build_id) status = `所选构建 ${candidate.build_id?.slice(0, 8) || "未知"} 与固件不匹配`;
    else if (selected.build_id) status = "所选索引匹配 · 待绑定";
    else status = "所选索引待人工核对";
  }
  $("index-state").classList.toggle("warning", status.includes("不匹配"));
  $("index-state").value = status;
  $("index-id").textContent = [
    selected?.build_id && `固件 ${selected.build_id.slice(0, 8)}`,
    selected?.active_index && `活动索引 ${selected.active_index.slice(0, 8)}`,
    candidate && candidate.digest !== selected?.active_index && `所选索引 ${candidate.digest.slice(0, 8)}`,
  ].filter(Boolean).join(" · ");
  const remote = selected?.source === "remote";
  const missing = selected?.online && selected.build_id && !selected.active_index &&
    !state.indexes.some(entry => entry.build_id === selected.build_id);
  $("import-index").hidden = !remote || !missing;
  $("edge-upload").hidden = !remote;
  $("edge-file").disabled = bindingBusy || !selected?.session_id;
  $("bind").hidden = remote;
  const upload = $("upload-bind");
  upload.hidden = !remote || Boolean(missing) || Boolean(selected?.active_index && !candidate);
  const bound = Boolean(candidate && selected?.active_index === candidate.digest);
  upload.textContent = bindingBusy ? "正在同步…" : bound ? "索引已绑定" : "上传并绑定索引";
  const reason = !selected?.online ? "设备离线" : !selected.build_id ? "无法核对固件构建" :
    bound ? "当前索引已生效" : !candidate ? "请在连接与固件中选择索引" :
    candidate.build_id !== selected.build_id ? "所选索引与固件不匹配" :
    state.snapshot.recording?.active ? "请先停止录制" : "";
  upload.title = reason || "通过电脑网关同步索引，已有相同索引时复用。绑定将重设采样订阅。";
  $("bind").disabled = upload.disabled = bindingBusy || Boolean(reason);
  $("indexes").disabled = $("file").disabled = $("import-index").disabled = bindingBusy;
}

async function bindSelectedIndex() {
  if (bindingBusy || recordingBusy) return;
  const selected = device();
  const key = $("indexes").value;
  if (!selected?.online || !key || key === selected.active_index) return;
  if (!selected.build_id || !state.indexes.some(entry => entry.digest === key && entry.build_id === selected.build_id))
    throw new Error("索引与设备构建不匹配，请重新选择");
  const sameTarget = d => d?.online && d.device_id === selected.device_id &&
    d.session_id === selected.session_id && d.build_id === selected.build_id;
  bindingBusy = true;
  renderBinding();
  try {
    const latest = await api("workspace");
    const target = latest.devices.find(d => d.device_id === latest.selected);
    if (!sameTarget(target) || !sameTarget(device()) || target.active_index !== selected.active_index ||
        state.snapshot.instance_id !== latest.instance_id || $("indexes").value !== key ||
        (selected.source === "remote" && !Number.isInteger(target.edge_revision)))
      throw new Error("设备或索引已变化，请刷新后重新选择");
    if (latest.recording?.active || state.snapshot.recording?.active)
      throw new Error("录制期间不能切换活动索引，请先停止录制");
    if (selected.source === "remote" && typeof latest.recording?.active !== "boolean")
      throw new Error("无法核对香橙派录制状态，请刷新后重试");
    await mutate("bind", {index: key}, latest);
    if (!sameTarget(device()) || device().active_index !== key)
      throw new Error("网关未确认索引已绑定，请刷新设备状态");
    notice(selected.source === "remote" ? "香橙派索引已同步并绑定" : "已绑定活动固件索引");
  } finally {
    bindingBusy = false;
    renderBinding();
  }
}

let symbolState;
function reconcileSamples(snapshot) {
  const previous = state.snapshot;
  if (!previous) return;
  const restarted = previous.instance_id !== snapshot.instance_id;
  const devices = new Map(snapshot.devices.map(d => [d.device_id, d]));
  // A reset can take the device offline before the session or generation changes.
  for (const old of previous.devices) {
    const id = old.device_id;
    const next = devices.get(id);
    const ended = restarted || !next?.online || next.session_id !== old.session_id;
    if (ended) temporaryWatch.delete(watchSession(old));
    if (ended || next.generation !== old.generation) {
      state.histories.delete(id);
      state.values.delete(id);
    }
  }
}

function accept(snapshot) {
  if (state.snapshot?.instance_id === snapshot.instance_id && state.snapshot.revision > snapshot.revision) return;
  const previous = device();
  reconcileSamples(snapshot);
  state.snapshot = snapshot;
  for(const unit of snapshot.devices){
    const entries=snapshot.device_schemes?.[unit.device_id]?.manual_watch;
    if(!unit.online||!entries)continue;
    const key=watchSession(unit);
    if(key===watchSession()){
      for(const old of Object.keys(temporaryWatch.get(key)||{})){
        if(!Object.hasOwn(entries,old))forgetWatch(old);
      }
    }
    if(Object.keys(entries).length)temporaryWatch.set(key,entries);
    else temporaryWatch.delete(key);
  }
  recorderOffline=false;
  const selected = device();
  if (previous?.session_id !== selected?.session_id) watchDrafts.clear();
  $("connection").classList.toggle("online", Boolean(selected?.online));
  $("connection").value = selected ? `${selected.online ? "在线" : "离线"} · ${selected.name} · v${selected.protocol}${selected.online ? ` · 最短 ${selected.min_period} ms` : ""}` : "未选择设备";
  options($("devices"), [["", "选择设备"], ...snapshot.devices.map((item) => [
    item.device_id, `${item.name}${item.simulated ? "（模拟）" : ""}`,
  ])], snapshot.selected);
  libraryUpdate();
  renderPlans();
  renderBinding();
  if (!selected?.online && selected?.source!=="remote" && (!previous || previous.online)) $("setup").open = true;
  const targetChanged = previous?.device_id !== selected?.device_id ||
    previous?.session_id !== selected?.session_id || previous?.build_id !== selected?.build_id ||
    previous?.active_index !== selected?.active_index || previous?.online !== selected?.online;
  if (targetChanged && selected?.online && !selected.active_index) $("setup").open = true;
  $("disconnect").disabled = !selected?.online;
  updateWriteAccess();
  updateRecording();
  $("image-on").disabled = !selected?.image;
  if (previous?.device_id !== selected?.device_id) imageIntent();
  if (targetChanged && state.indexesLoaded) {
    state.wantedIndex = "";
    $("indexes").value = "";
    run(() => refreshIndexes());
  }
  if (selected?.active_index !== state.activeIndex?.digest) {
    state.activeIndex = null;
    const activeKey = selected?.active_index;
    if (activeKey) run(async () => {
      const index = await cachedIndex(activeKey);
      if (device()?.active_index !== activeKey) return;
      state.activeIndex = index;
      void ensureAnnotations(index.digest, index.build_id);
      renderLibrary();
      renderWatch();
    });
  }
  const schemeState = deviceSchemes(selected);
  const nextSymbols = JSON.stringify([catalogStamp,temporaryWatch.get(watchSession()),selected?.min_period,valuesFor("watch"),valuesFor("plots"),valuesFor("favorites"),
    schemeState.active,schemeState.groups]);
  if (nextSymbols!==symbolState) {
    symbolState=nextSymbols;
    renderSymbols();
  }
  renderWatch();
  frameDirty = true;
}

function isSupportFile(file) {
  const parts = file.toLowerCase().replaceAll("\\", "/").split("/");
  const roots = /^(libraries|drivers?|vendor|sdk|middleware|freertos(?:-kernel)?|rtos|cmsis(?:[_-].*)?|hal|bsp|startup)$/;
  const supportSources = /^(agent(?:_.*)?|app_(?:dsp|usb|rtos)|isr|system_.*|zf_.*|fsl_.*|stm32.*_hal_.*)\.[ch]$/;
  return parts.slice(0, -1).some((part) => roots.test(part)) || supportSources.test(parts.at(-1));
}

function compareFiles(a, b) {
  const name = (file) => file.split("/").at(-1);
  const mainFirst = Number(!/^main\./i.test(name(a))) - Number(!/^main\./i.test(name(b)));
  return Number(isSupportFile(a)) - Number(isSupportFile(b)) ||
    mainFirst || order.compare(name(a), name(b)) || order.compare(a, b);
}

function filePreferenceKey() {
  return `smartcar.fileVisibility.v1.${state.snapshot?.workspace_id ?? "default"}`;
}

function readFilePreferences() {
  try {
    const entries = JSON.parse(localStorage.getItem(filePreferenceKey()) || "[]");
    return new Map(Array.isArray(entries) ? entries.filter((entry) =>
      Array.isArray(entry) && typeof entry[0] === "string" && typeof entry[1] === "boolean") : []);
  } catch {
    return new Map();
  }
}

function isListed(file, preferences) {
  return preferences.get(file) ?? !isSupportFile(file);
}

function groupVariables(variables) {
  const groups = new Map();
  for (const item of variables) {
    const file = item.file || "未知文件";
    if (!groups.has(file)) groups.set(file, []);
    groups.get(file).push(item);
  }
  return groups;
}

function changeFilePreference(file, visible) {
  const preferences = readFilePreferences();
  if (visible === undefined) preferences.delete(file);
  else preferences.set(file, visible);
  localStorage.setItem(filePreferenceKey(), JSON.stringify([...preferences]));
  renderSymbols();
  return preferences;
}

function renderFileManager() {
  const query = $("file-query").value.trim().toLowerCase();
  const files = groupVariables(state.index?.variables || []);
  const names = [...files.keys()].filter((file) => file.toLowerCase().includes(query)).sort(compareFiles);
  const preferences = readFilePreferences();
  const target = $("managed-files");
  target.replaceChildren();
  if (!names.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "没有匹配的文件。";
    target.append(empty);
    return;
  }
  for (const file of names) {
    const row = document.createElement("div");
    row.className = "managed-file";
    const label = document.createElement("label");
    const check = document.createElement("input");
    check.type = "checkbox";
    check.setAttribute("aria-label", `在我的列表中显示 ${file}`);
    const description = document.createElement("span");
    const name = document.createElement("strong");
    const status = document.createElement("small");
    name.textContent = file;
    description.append(name, status);
    label.append(check, description);
    const reset = button("恢复默认", () => update(undefined, true));
    const sync = (settings) => {
      check.checked = isListed(file, settings);
      reset.hidden = !settings.has(file);
      const mode = settings.has(file) ? "手动设置" : isSupportFile(file) ? "默认隐藏" : "默认显示";
      status.textContent = `${files.get(file).length} 个变量 · ${mode}`;
    };
    function update(visible, focusCheckbox = false) {
      try {
        sync(changeFilePreference(file, visible));
        if (focusCheckbox) check.focus();
      } catch (error) {
        sync(readFilePreferences());
        notice(error.message, true);
      }
    }
    check.onchange = () => update(check.checked);
    sync(preferences);
    row.append(label, reset);
    target.append(row);
  }
}

// ---------------------------------------------------------------------------
// Annotation cache (read-only mirror of the gateway's SQLite annotations)
// ---------------------------------------------------------------------------
// One paginated sweep per build is shared by symbol search, symbol rows and
// the watch list.  Annotations are keyed by (build_id, var_key), so each cache
// is tied to one index digest and never mixes builds.  The index `unit` field
// is a compile-unit path; physical units come only from annotation.unit.

function annotationForIndex(digest, key) {
  if (!digest || !key) return null;
  return annotationCaches.get(digest)?.map.get(key) || null;
}

function symbolLabel(raw, note) {
  const display = note?.display_name;
  return display && display !== raw ? display + " · " + raw : raw;
}

function watchValue(key, value) {
  if (value == null) return "—";
  const labels = annotationForIndex(state.activeIndex?.digest, key)?.enum_labels;
  const raw = String(value);
  return labels && Object.hasOwn(labels, raw) ? labels[raw] + " (" + raw + ")" : raw;
}

function annotationSearchText(annotation) {
  if (!annotation || typeof annotation !== "object") return "";
  const parts = [];
  for (const field of ["display_name", "description", "unit"]) {
    if (typeof annotation[field] === "string" && annotation[field]) parts.push(annotation[field]);
  }
  if (Array.isArray(annotation.tags)) {
    for (const tag of annotation.tags) if (typeof tag === "string" && tag) parts.push(tag);
  }
  if (annotation.enum_labels && typeof annotation.enum_labels === "object" && !Array.isArray(annotation.enum_labels)) {
    for (const label of Object.values(annotation.enum_labels)) {
      if (typeof label === "string" && label) parts.push(label);
    }
  }
  return parts.join(" ");
}

async function fetchBuildAnnotations(buildId) {
  const headers = {Accept: "application/json"};
  if (pairedToken) headers.Authorization = `Bearer ${pairedToken}`;
  const items = [];
  let offset = 0;
  for (let page = 0; page < 200; page += 1) {
    const params = new URLSearchParams({build_id: buildId, limit: "500", offset: String(offset)});
    let response;
    try {
      response = await fetch(`./api/v1/annotations?${params.toString()}`, {headers});
    } catch {
      return {error: "network"};
    }
    if (!response.ok) return {error: `HTTP ${response.status}`};
    let data;
    try {
      data = await response.json();
    } catch {
      return {error: "non-json"};
    }
    if (!data || !Array.isArray(data.items)) return {error: "bad-shape"};
    for (const item of data.items) {
      const annotation = item && item.annotation;
      if (annotation && typeof annotation === "object" && typeof annotation.var_key === "string") {
        items.push(annotation);
      }
    }
    if (!data.has_more) break;
    const step = data.items.length;
    if (!step) break;
    offset += step;
  }
  return {error: "", items};
}

function ensureAnnotations(digest, buildId, {force = false} = {}) {
  if (!digest || !buildId) return Promise.resolve(null);
  let entry = annotationCaches.get(digest);
  if (!entry || entry.buildId !== buildId) {
    entry = {digest, buildId, map: new Map(), loaded: false, loading: false, error: "", seq: 0, promise: null};
    annotationCaches.set(digest, entry);
  }
  if (!force && (entry.loading || (entry.loaded && !entry.error))) {
    return entry.promise || Promise.resolve(entry);
  }
  const seq = ++entry.seq;
  entry.loading = true;
  entry.promise = fetchBuildAnnotations(buildId).then((result) => {
    if (entry.seq !== seq) return entry;
    entry.loading = false;
    entry.loaded = true;
    if (result.error) {
      entry.error = result.error;
    } else {
      entry.map = new Map(result.items.map((annotation) => [annotation.var_key, annotation]));
      entry.error = "";
    }
    if (state.index?.digest === digest || state.activeIndex?.digest === digest) {
      renderSymbols();
      if (state.activeIndex?.digest === digest) {
        planSignature = listSignature = null;
        renderPlans();
      }
      renderWatch();
    }
    return entry;
  });
  return entry.promise;
}

// annotations.js broadcasts this after loads and successful writes/deletes.
// The cache is updated in place for an immediate UI refresh, then reconciled
// with the server for mutations.
function applyAnnotationChange(detail) {
  if (!detail || typeof detail.build_id !== "string" || !detail.build_id) return;
  let touched = false;
  for (const entry of annotationCaches.values()) {
    if (entry.buildId !== detail.build_id) continue;
    touched = true;
    entry.loaded = true;
    entry.error = "";
    if (typeof detail.var_key === "string") {
      if (detail.annotation && typeof detail.annotation === "object" && !Array.isArray(detail.annotation)) {
        entry.map.set(detail.var_key, detail.annotation);
      } else {
        entry.map.delete(detail.var_key);
      }
    }
  }
  if (!touched) return;
  planSignature = listSignature = null;
  renderPlans();
  renderSymbols();
  renderWatch();
  if (detail.refresh === true) {
    for (const entry of [...annotationCaches.values()]) {
      if (entry.buildId === detail.build_id) void ensureAnnotations(entry.digest, entry.buildId, {force: true});
    }
  }
}

function renderSymbols() {
  const target = $("symbols");
  target.replaceChildren();
  const variables = state.index?.variables || [];
  const favorites = valuesFor("favorites");
  const query = $("query").value.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const preferences = readFilePreferences();
  const favoriteOnly = $("favorites-only").checked;
  const grouped = groupVariables(favoriteOnly ? variables.filter((item) => favorites[item.key]) : variables);
  const allFiles = $("symbol-scope").value === "all";
  const files = [...grouped.keys()].filter((file) => favoriteOnly || allFiles || isListed(file, preferences))
    .sort(compareFiles);
  $("manage-files").disabled = !variables.length;
  const previousFile = $("symbol-file").value;
  options($("symbol-file"), [["", "所有文件"], ...files.map((file) => [file, file])], previousFile);
  const selectedFile = $("symbol-file").value;
  const matches = [];
  for (const file of selectedFile ? [selectedFile] : files) {
    const entries = grouped.get(file).filter((item) => {
      if (!query.length) return true;
      const annotation = annotationForIndex(state.index?.digest, item.key);
      const haystack = `${item.name} ${file} ${item.type_name || ""} ${annotationSearchText(annotation)}`.toLowerCase();
      return query.every((word) => haystack.includes(word));
    });
    if (entries.length) matches.push([file, entries.sort((a, b) =>
      Number(!a.readable) - Number(!b.readable) || order.compare(a.name, b.name))]);
  }
  const fieldCount = matches.reduce((sum, [, entries]) => sum + entries.length, 0);
  $("symbol-count").value = state.index ? `${matches.length} 文件 · ${fieldCount} 变量` : "";
  if (!matches.length) {
    const message = document.createElement("p");
    message.className = "empty";
    message.textContent = !state.index ? "连接设备或导入 ELF / AXF 后可浏览变量。" :
      $("symbol-scope").value === "project" && !$("favorites-only").checked ?
        "我的列表没有匹配项。可管理文件或切换到全部变量。" : "没有匹配的变量。";
    target.append(message);
    return;
  }
  if (!initializedFiles && !query.length && !selectedFile) {
    expandedFiles.add(matches[0][0]);
    initializedFiles = true;
  }
  for (const [file, entries] of matches) {
    const group = document.createElement("details");
    group.className = "file-group";
    const summary = document.createElement("summary");
    summary.textContent = `${file} · ${entries.length}`;
    const body = document.createElement("div");
    const forcedOpen = Boolean(selectedFile || query.length);
    group.open = forcedOpen || expandedFiles.has(file);
    const populate = () => {
      const limit = fileLimits.get(file) || 28;
      body.replaceChildren(...entries.slice(0, limit).map(renderSymbolRow));
      if (entries.length > limit) body.append(button("显示更多", () => {
        fileLimits.set(file, limit + 28);
        populate();
      }));
    };
    group.ontoggle = () => {
      if (!forcedOpen) {
        if (group.open) expandedFiles.add(file);
        else expandedFiles.delete(file);
      }
      if (group.open && !body.childNodes.length) populate();
    };
    if (group.open) populate();
    group.append(summary, body);
    target.append(group);
  }
}

function renderSymbolRow(variable) {
  const row = document.createElement("article");
  const selected = isVariableSelected(variable);
  row.className = "symbol-row";
  row.dataset.key = variable.key;
  if (selected) row.classList.add("selected");
  const annotation = annotationForIndex(state.index?.digest, variable.key);
  const title = document.createElement("div");
  title.className = "symbol-title";
  const name = document.createElement("strong");
  name.textContent = annotation?.display_name || variable.name;
  title.append(name);
  if (annotation?.display_name && annotation.display_name !== variable.name) {
    const original = document.createElement("span");
    original.className = "symbol-original";
    original.textContent = variable.name;
    original.title = "原始符号名";
    title.append(original);
  }
  if (annotation && typeof annotation.unit === "string" && annotation.unit) {
    const unit = document.createElement("span");
    unit.className = "symbol-unit";
    unit.textContent = `单位 ${annotation.unit}`;
    unit.title = "物理单位（来自变量标注；不使用索引的 unit 字段）";
    title.append(unit);
  }
  if (annotation && typeof annotation.description === "string" && annotation.description) {
    title.title = annotation.description;
  }
  const meta = document.createElement("small");
  meta.textContent = `${variable.type_name} · 行 ${variable.line} · 0x${variable.address.toString(16)}`;
  const tags = annotation && Array.isArray(annotation.tags)
    ? annotation.tags.filter((tag) => typeof tag === "string" && tag) : [];
  let tagRow = null;
  if (tags.length) {
    tagRow = document.createElement("div");
    tagRow.className = "symbol-tags";
    for (const tag of tags) {
      const chip = document.createElement("span");
      chip.className = "symbol-tag";
      chip.textContent = `#${tag}`;
      tagRow.append(chip);
    }
  }
  const actions = document.createElement("div");
  actions.className = "row";
  const blocked = !variable.readable || state.index?.digest !== device()?.active_index;
  const schemes = deviceSchemes();
  const groups = hasGroups(schemes) ? schemes.groups : [];
  const memberGroups = groups.filter(g => Object.hasOwn(g.variables || {}, variable.key));
  const watching = temporaryWatch.get(watchSession())?.[variable.key] != null;
  const watchLabel = element("label", "check symbol-watch");
  const watchBox = document.createElement("input");
  watchBox.type = "checkbox";
  watchBox.checked = watching;
  watchBox.disabled = blocked || !device()?.online;
  watchBox.setAttribute("aria-label", "监听 " + variable.name);
  watchBox.title = "临时监听，设备 reset 后清除，不改变分组";
  watchBox.onchange = () => run(async () => {
    try {
      await setVariableWatch(variable.key, watchBox.checked);
    } finally {
      renderPlans();
      renderSymbols();
      renderWatch();
    }
  });
  watchLabel.append(watchBox, document.createTextNode(" 监听"));
  actions.append(watchLabel);
  if(schemes.active&&hasGroups(schemes)){
    const add=button(memberGroups.length?"分组 ("+memberGroups.length+")":"加入分组",
      ()=>editMembership(variable.key,variable.name),blocked||!device()?.online);
    add.title="管理分组（可多选）";
    actions.append(add);
  }
  const saved = planMemberships(variable.key);
  if (memberGroups.length) meta.append(element("span","saved-summary",
    "当前组 · "+memberGroups.map(g=>g.name+(g.enabled===false?"（停用）":"")).join("、")));
  const otherPlans = [...new Set(saved.filter(x=>x.plan.name!==schemes.active).map(x=>x.plan.name))];
  if (otherPlans.length) meta.append(element("span","saved-summary transient","其他方案 · "+otherPlans.join("、")));

  for (const [action, section, label] of [["plot", "plots", "波形"], ["favorite", "favorites", "收藏"]]) {
    const shown = valuesFor(section)[variable.key];
    actions.append(button(shown ? `移除${label}` : label,
      () => mutate(action, {key: variable.key, period: shown ? null : Math.max(20, device()?.min_period || 20)}),
      blocked));
    actions.lastElementChild.classList.toggle("active", Boolean(shown));
  }
  const annotate = button("标注", () => selectVariable(variable));
  annotate.className = "annotation-select";
  annotate.title = "在下方变量标注面板中查看或编辑该变量的标注";
  annotate.setAttribute("aria-pressed", String(selected));
  actions.append(annotate);
  row.append(title, meta);
  if (tagRow) row.append(tagRow);
  row.append(actions);
  return row;
}

function isVariableSelected(variable) {
  return Boolean(selectedVariable && state.index && variable &&
    selectedVariable.key === variable.key && selectedVariableDigest === state.index.digest);
}

function updateSelectionHighlight() {
  for (const row of $("symbols").querySelectorAll("article[data-key]")) {
    const selected = Boolean(selectedVariable && state.index &&
      row.dataset.key === selectedVariable.key && selectedVariableDigest === state.index.digest);
    row.classList.toggle("selected", selected);
    const toggle = row.querySelector(".annotation-select");
    if (toggle) toggle.setAttribute("aria-pressed", String(selected));
  }
}

// Selection is intentionally narrow: clicking "标注" pins the variable and
// hands a plain snapshot to annotations.js through a window event.  No
// annotation state lives in the workbench core.
function selectVariable(variable) {
  if (!variable || !state.index || !state.index.digest) return;
  const detail = {
    variable: {
      key: variable.key,
      name: variable.name,
      file: variable.file || "",
      type_name: variable.type_name || "",
      scope: variable.scope || null,
      unit: variable.unit || null,
      line: Number.isInteger(variable.line) ? variable.line : null,
    },
    build_id: state.index.build_id || "",
    index_digest: state.index.digest,
    reveal: true,
  };
  // The annotation panel may veto (user cancelled discarding unsaved edits).
  const request = new CustomEvent("smartcar:variable-select-request", {detail, cancelable: true});
  if (!window.dispatchEvent(request)) return;
  selectedVariable = variable;
  selectedVariableDigest = state.index.digest;
  updateSelectionHighlight();
  window.dispatchEvent(new CustomEvent("smartcar:variable-selected", {
    detail,
  }));
}

function clearVariableSelection(reason = "") {
  if (!selectedVariable) return;
  selectedVariable = null;
  selectedVariableDigest = "";
  updateSelectionHighlight();
  window.dispatchEvent(new CustomEvent("smartcar:variable-selection-cleared", {detail: {reason}}));
}

let flashScope = "", flashRequest = 0, savedFlash = null;
function flashSelection(draft, key) {
  return draft.flash ?? (savedFlash?.has(key) === true);
}

async function syncFlash(d, index, scope) {
  const request = ++flashRequest;
  savedFlash = null;
  flashScope = scope;
  if (!scope) return;
  try {
    const ledger = await api("flash?" + new URLSearchParams({device_id:d.device_id}));
    if (request !== flashRequest || ledger.device_id !== d.device_id || ledger.build_id !== d.build_id) return;
    const {boot, rows} = flashRows(ledger, d, index);
    if (!boot && (ledger.boot_list || !Array.isArray(ledger.records))) return;
    savedFlash = new Map(rows.filter(row => !row.issue).map(row => [row.key, {value:row.value, verified:!!boot}]));
  } catch {
    // Unknown is distinct from a confirmed empty list.
    if (request !== flashRequest) return;
  }
  renderWatch();
}

function renderWatch() {
  const target = $("watch");
  const selected = device();
  const variables = state.activeIndex?.variables || [];
  const temporary = temporaryWatch.get(watchSession(selected)) || {};
  const plans = deviceSchemes(selected);
  const schemeGroups = hasGroups(plans) ? plans.groups : [];
  const persistent = new Map();
  for (const group of schemeGroups) {
    if (group.enabled === false) continue;
    for (const [key, period] of Object.entries(group.variables || {})) {
      if (!Number.isInteger(period)) continue;
      const item = persistent.get(key) || {period: Infinity, groups: []};
      item.groups.push(group);
      item.period = Math.min(item.period, period);
      persistent.set(key, item);
    }
  }

  const keys = [];
  for (const key of [...persistent.keys(), ...Object.keys(temporary)]) {
    if (!keys.includes(key)) keys.push(key);
  }
  const watch = {};
  for (const key of keys) {
    const candidates = [persistent.get(key)?.period, temporary[key]].filter(Number.isInteger);
    watch[key] = candidates.length ? Math.min(...candidates) : 0;
  }
  const plots = valuesFor("plots");
  const active = plans.active;
  const annotationSignature = Object.keys({...watch, ...plots}).map((key) => {
    const annotation = annotationForIndex(state.activeIndex?.digest, key);
    return [key, annotation?.revision || 0, annotation?.display_name || "", annotation?.unit || "",
      Array.isArray(annotation?.tags) ? annotation.tags : []];
  });
  const scope = selected?.online && selected.param_flash && state.activeIndex && page === "live" &&
      Object.keys(watch).length ? JSON.stringify([watchSession(), selected.build_id, selected.active_index,
        Object.values(selected.writes || {}).filter(w => w.flash).map(w => [w.request_id, w.flash])]) : "";
  if (scope !== flashScope) void syncFlash(selected, state.activeIndex, scope);
  const signature = JSON.stringify([savedFlash && [...savedFlash], state.snapshot?.mcp_allowed?.[selected?.device_id], selected?.device_id, selected?.session_id, selected?.online, selected?.min_period,
    selected?.source, selected?.param_flash, state.activeIndex?.digest, watch, temporary, active, plans.groups, plots, selected?.writes,
    annotationSignature]);
  if (signature === watchSignature) return;
  watchSignature = signature;
  target.replaceChildren();
  $("watch-access").hidden=!(needsControl(selected)||selected?.param_flash)||!Object.keys(watch).length;
  updateWriteAccess();
  $("watch-count").value = `${keys.length} 个变量`;
  if (!keys.length || !variables.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = selected?.active_index
      ? "在左侧勾选变量手动监听，或开启分组批量监听。"
      : "绑定设备的固件索引后可使用 Watch。";
    target.append(empty);
  }
  for (const key of keys) {
    const variable = variables.find(item=>item.key===key) || {name:key+" · 索引未匹配"};
    const memberships = persistent.get(key)?.groups || [];
    const temporaryPeriod = temporary[key];
    const annotation = annotationForIndex(state.activeIndex?.digest, key);
    const row = document.createElement("article");
    const heading = document.createElement("div");
    heading.className = "watch-heading";
    const title = document.createElement("div");
    title.className = "watch-title";
    const name = document.createElement("strong");
    const annotationName = annotation && typeof annotation.display_name === "string" ? annotation.display_name : "";
    name.textContent = annotationName || variable.name;
    title.append(name);
    if (annotationName && annotationName !== variable.name) {
      const original = document.createElement("span");
      original.className = "watch-raw";
      original.textContent = variable.name;
      original.title = "原始符号名";
      title.append(original);
    }
    if (annotation && typeof annotation.unit === "string" && annotation.unit) {
      const unit = document.createElement("span");
      unit.className = "watch-unit";
      unit.textContent = `单位 ${annotation.unit}`;
      unit.title = "物理单位（来自变量标注；不使用索引的 unit 字段）";
      title.append(unit);
    }
    if (annotation && typeof annotation.description === "string" && annotation.description) {
      title.title = annotation.description;
    }
    const value = document.createElement("output");
    value.dataset.key = key;
    value.textContent = watchValue(key, state.values.get(selected.device_id)?.get(key));
    const source = element("small","watch-source",[
      ...memberships.map(group => group.name),
      Number.isInteger(temporaryPeriod) ? "手动临时" : "",
    ].filter(Boolean).join(" · "));
    const manual=Number.isInteger(temporaryPeriod);
    const remove=button(manual?"移除手动监听":memberships.length?"移出分组":"移除监听",async()=>{
      if(manual)return setVariableWatch(key,false);
      if(memberships.length>1)return editMembership(key,variable.name);
      const group=memberships[0];
      if(confirm("从分组「"+group.name+"」移除 "+variable.name+"？这会修改已保存的方案。"))
        await changeSource(key,groupKey(group),null);
    },!selected.online);
    remove.className="danger-text remove-watch";
    remove.title=manual?"取消手动监听，保留分组":"修改已保存的分组成员";
    heading.append(title,source,value,remove);
    const fields = document.createElement("div");
    fields.className = "watch-fields";
    const actions = document.createElement("div");
    actions.className = "row watch-actions";
    if(active&&hasGroups(plans))actions.append(button("分组",()=>editMembership(key,variable.name),!selected.online));
    const draft = watchDrafts.get(key) || {};
    watchDrafts.set(key, draft);

    const confirmBox = document.createElement("div");
    confirmBox.className = "write-confirm";
    confirmBox.hidden = true;
    const periodLabel=element("label","","周期 (ms)");
    const periodInput=element("input","source-period");
    Object.assign(periodInput,{type:"number",min:selected.min_period||1,max:65535,required:true,
      disabled:!selected.online||(!manual&&memberships.length>1),value:draft.period??temporaryPeriod??watch[key]});
    periodInput.setAttribute("aria-label",variable.name+" 监听周期");
    const apply=button("应用周期",async()=>{
      if(!periodInput.reportValidity())return;
      const period=Number(periodInput.value);
      if(period===(temporaryPeriod??watch[key]))return;
      if(manual){
        await changeSource(key,"temporary",period);
      }else if(memberships.length===1){
        await changeSource(key,groupKey(memberships[0]),period);
      }else throw new Error("监听来源已变化，请刷新");
      delete draft.period;
    },!selected.online);
    apply.disabled=periodInput.disabled;
    apply.className="apply-period";
    periodInput.oninput=()=>{draft.period=periodInput.value;};
    periodInput.onkeydown=e=>{if(e.key==="Enter")apply.click();};
    periodLabel.append(periodInput);
    fields.append(periodLabel,apply);
    if (variable.writable) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "text";
      input.autocomplete = "off";
      input.value = draft.value ?? "";
      input.placeholder = "输入目标值";
      input.setAttribute("aria-label", `${variable.name} 目标值`);
      input.oninput = () => { draft.value = input.value; confirmBox.hidden = true; };
      label.append("新数值", input);
      input.disabled=!selected.online;
      fields.prepend(label);
      const permission = document.createElement("label");
      permission.className = "check";
      const mcp = document.createElement("input");
      mcp.dataset.permission = "mcp";
      mcp.type = "checkbox";
      mcp.checked = state.snapshot.mcp_allowed?.[selected.device_id]?.[selected.active_index]?.[variable.key] === true;
      mcp.onchange = () => run(async () => {
        mcp.disabled = true;
        try {
          await mutate("mcp_permission", {
            index: selected.active_index, key: variable.key, allowed: mcp.checked,
          });
        } catch (error) {
          mcp.checked = !mcp.checked;
          throw error;
        } finally {
          mcp.disabled = false;
        }
      });
      permission.title = "允许 MCP 修改此变量的 RAM 值，按设备和固件索引保存";
      permission.append(mcp, " 允许 MCP 修改");
      actions.append(permission);
      if (selected.param_flash) {
        const flashLabel = document.createElement("label");
        flashLabel.className = "check";
        const flash = document.createElement("input");
        flash.type = "checkbox";
        const saved = savedFlash?.get(key);
        flash.dataset.permission = "flash";
        flash.checked = flashSelection(draft, key);
        flash.indeterminate = !savedFlash && draft.flash === undefined;
        flashLabel.title = (saved ? (saved.verified ? "MCU 启动覆盖列表" : "网关保存记录") :
          (savedFlash ? "未在保存列表中" : "尚未核实 Flash 状态")) +
          "。勾选后下次写入会保存到 Flash。取消只影响本次写入，删除已有条目请到 Flash 管理。";
        flash.onchange = () => { draft.flash = flash.checked; confirmBox.hidden = true; };
        flash.disabled=!selected.online;
        flashLabel.append(flash, " 保存到 Flash");
        actions.append(flashLabel);
      }
      const prepare = () => prepareWrite(variable, input, confirmBox, draft);
      actions.append(button("写入", prepare, !selected.online));
      input.onkeydown = (event) => { if (event.key === "Enter") void run(prepare); };
    }

    const status = document.createElement("small");
    const write = selected.writes?.[key];
    status.className = "watch-status";
    status.textContent = write?.state === "verified" ? `已读回 ${write.value}` :
      ({pending: "等待设备响应", unknown: "写入结果未知", failed: "写入失败"})[write?.state] || "";
    const stored = savedFlash?.get(key);
    if (stored) {
      status.textContent += (status.textContent ? " · " : "") +
        (stored.verified ? "Flash 保存值 " : "Flash 上次确认值 ") + (stored.value ?? "—");
    }
    if (write?.flash === "failed" || write?.flash === "unknown") {
      status.textContent += write.flash === "failed" ? " · 上次 Flash 保存失败" : " · 上次 Flash 保存未确认";
    }
    row.append(heading,fields);
    if(variable.writable)row.append(actions,confirmBox);
    else fields.prepend(element("span","muted","只读变量"));
    row.append(status);
    target.append(row);
  }
  $("legend").replaceChildren(...Object.keys(plots).map((key, index) => {
    const raw = variables.find((variable) => variable.key === key)?.name || key;
    const note = annotationForIndex(state.activeIndex?.digest, key);
    const label = [symbolLabel(raw, note), note?.unit].filter(Boolean).join(" · ");
    const item = button(`${label} ×`, () => mutate("plot", {key, period: null}));
    item.title = `移除波形 · ${raw}`;
    item.style.setProperty("--trace", palette[index % palette.length]);
    return item;
  }));
}

async function prepareWrite(variable, input, confirmation, draft) {
  const value = input.value.trim();
  if (!value) throw new Error("请输入新数值。");
  const captured = state.snapshot;
  const selected = device();
  const persist = !!selected.param_flash && flashSelection(draft, variable.key);
  const latest = (await api("latest"))[selected.device_id];
  if (device()?.session_id !== selected.session_id || latest?.session_id !== selected.session_id) {
    throw new Error("设备会话已切换，请重新确认。");
  }
  const old = latest.values[variable.key];
  if (old === undefined || old === null) {
    throw new Error("尚无可确认的读数。收到首个有效样本后可调参。");
  }
  if (!input.isConnected || input.value.trim() !== value || persist !== !!(selected.param_flash && flashSelection(draft, variable.key))) return;
  const text = document.createElement("span");
  text.textContent = `${selected.name} · ${variable.name}：${old} → ${value}${persist ? " · 读回后保存到车端 Flash" : ""}`;
  const actions = document.createElement("div");
  actions.className = "row";
  actions.append(button("确认写入", async () => {
    confirmation.hidden = true;
    if (!input.isConnected || input.value.trim()!==value || persist!==!!(selected.param_flash && flashSelection(draft, variable.key))) return;
    if (await write(variable, value, selected, captured, persist)) {
      delete draft.value;
      delete draft.flash;
      if (persist) flashScope = "";
      watchSignature = null;
      renderWatch();
    }
  }), button("取消", () => { confirmation.hidden = true; }));
  confirmation.replaceChildren(text, actions);
  confirmation.hidden = false;
}

async function write(variable, value, selected, captured, persist) {
  if (device()?.device_id !== selected.device_id || device()?.session_id !== selected.session_id ||
      device()?.active_index !== selected.active_index) {
    throw new Error("设备或活动索引已变更，请重新确认。");
  }
  const grant=writeAccess(selected);
  if ((persist || needsControl(selected)) && !grant) throw new Error("请先在当前监听上方申请调参权限");
  const result = await mutate("write", {key: variable.key, value, persist, index: selected.active_index,
    control_id: grant?.id,
    write_version: selected.writes?.[variable.key]?.version || 0}, captured);
  const descriptions = {verified: `读回已验证，值为 ${result.value}`, unknown: "写入结果未知",
    failed: result.detail || "写入失败"};
  const flashProblem = persist && result.flash !== "saved";
  notice(flashProblem ? result.detail || "Flash 保存未确认" : descriptions[result.state] + (result.state==="verified" && result.flash === "saved" ? "，已保存到车端 Flash" : ""),
    result.state !== "verified" || flashProblem);
  return result.state === "verified";
}

function receiveBatch(buffer) {
  const data = new DataView(buffer);
  if (data.byteLength >= 2 && data.getUint8(0) === 2) {
    drawImage(data, buffer);
    return;
  }
  if (data.byteLength < 6 || data.getUint8(0) !== 1) return;
  const length = data.getUint8(1);
  const header = 6 + length;
  if (data.byteLength < header || (data.byteLength - header) % 36 !== 0) return;
  const key = new TextDecoder().decode(new Uint8Array(buffer, 6, length));
  const unit = state.snapshot?.devices.find((item) => item.device_id === key);
  if (!unit?.online || data.getUint32(2, true) !== unit.generation) return;
  if (!state.values.has(key)) state.values.set(key, new Map());
  if (!state.histories.has(key)) state.histories.set(key, new Map());
  const values = state.values.get(key);
  const histories = state.histories.get(key);
  for (let offset = header; offset < data.byteLength; offset += 36) {
    const variable = Array.from(new Uint8Array(buffer, offset, 16), (byte) => byte.toString(16).padStart(2, "0")).join("");
    const micros = Number(data.getBigUint64(offset + 20, true));
    const value = data.getFloat64(offset + 28, true);
    values.set(variable, Number.isFinite(value) ? value : null);
    if (pause && key === device()?.device_id) continue;
    if (!histories.has(variable)) histories.set(variable, []);
    const points = histories.get(variable);
    points.push([micros, value, data.getUint32(offset + 16, true)]);
    if (points.length > 31000) points.splice(0, 1000);
  }
  if (!pause && key === device()?.device_id) frameDirty = true;
}

function imageIntent() {
  const enabled = $("image-on").checked && device()?.image && !document.hidden;
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({image_device: enabled ? device()?.device_id : null}));
  }
  $("image").hidden = !enabled;
  if (!enabled) $("image-time").value = "";
}

function drawImage(header, buffer) {
  if ($("image").hidden || pause) return;
  const length = header.getUint8(1);
  let start = 2 + length;
  if (header.byteLength < start + 28) return;
  const key = new TextDecoder().decode(new Uint8Array(buffer, 2, length));
  if (key !== device()?.device_id) return;
  const micros = Number(header.getBigUint64(start + 5, true));
  const width = header.getUint16(start + 13, true);
  const height = header.getUint16(start + 15, true);
  const stride = header.getUint16(start + 17, true);
  const format = header.getUint8(start + 19);
  start += 28;
  if (buffer.byteLength - start !== stride * height || width * height > 512000 || ![1, 2].includes(format)) return;
  const pixels = new Uint8Array(buffer, start);
  const canvas = $("image");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  const rgba = ctx.createImageData(width, height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const value = format === 1 ? pixels[y * stride + x] :
        ((pixels[y * stride + (x >> 3)] >> (7 - (x & 7))) & 1) * 255;
      const position = 4 * (y * width + x);
      rgba.data.set([value, value, value, 255], position);
    }
  }
  ctx.putImageData(rgba, 0, 0);
  $("image-time").value = `采集时刻 ${(micros / 1000000).toFixed(3)} s`;
}

function renderWave() {
  requestAnimationFrame(renderWave);
  if (!frameDirty || !$("wave-dialog").open) return;
  frameDirty = false;
  const canvas = $("wave");
  const scale = Math.min(devicePixelRatio, 2);
  const width = Math.max(1, Math.round(canvas.clientWidth * scale));
  const height = Math.max(1, Math.round(canvas.clientHeight * scale));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, width, height);

  const histories = state.histories.get(device()?.device_id);
  const channels = Object.keys(valuesFor("plots"));
  const series = channels.map((key) => histories?.get(key) || []);
  const last = Math.max(0, ...series.map((points) => points.at(-1)?.[0] || 0));
  const span = Number($("span").value) * 1_000_000;
  let minimum = Infinity;
  let maximum = -Infinity;
  for (const points of series) {
    for (let i = points.length - 1; i >= 0 && points[i][0] >= last - span; i--) {
      const value = points[i][1];
      if (Number.isFinite(value)) {
        minimum = Math.min(minimum, value);
        maximum = Math.max(maximum, value);
      }
    }
  }
  const empty = $("wave-empty");
  const hint = !channels.length ? "在变量行点击「波形」开始采样" : "等待采样数据…";
  if (empty.textContent !== hint) empty.textContent = hint;
  empty.hidden = Number.isFinite(minimum);
  if (!empty.hidden) return;
  ctx.font = `${11 * scale}px Consolas, monospace`;
  ctx.fillStyle = "#aac3d6";
  ctx.fillText(String(+maximum.toPrecision(5)), 8 * scale, 14 * scale);
  if (maximum !== minimum) ctx.fillText(String(+minimum.toPrecision(5)), 8 * scale, height - 6 * scale);
  series.forEach((points, channel) => {
    ctx.strokeStyle = palette[channel % palette.length];
    ctx.lineWidth = 1.3 * scale;
    ctx.beginPath();
    let previous;
    for (const [time, value, sequence] of points) {
      if (time < last - span || !Number.isFinite(value)) {
        previous = undefined;
        continue;
      }
      const x = (time - last + span) * width / span;
      const y = maximum === minimum ? height / 2 : height - 20 * scale - (height - 40 * scale) * (value - minimum) / (maximum - minimum);
      if (previous && time - previous[0] < Math.max(20000, valuesFor("plots")[channels[channel]] * 2500)) {
        ctx.lineTo(x, y);
      } else {
        ctx.moveTo(x, y);
      }
      previous = [time, sequence];
    }
    ctx.stroke();
  });
}

$("mcp-help").onclick=()=>$("mcp-guide").showModal();
$("close-mcp").onclick=()=>$("mcp-guide").close();
$("show-plans").onclick=()=>{
  const panel=$("plan-library");
  panel.hidden=!panel.hidden;
  if(!panel.hidden){listSignature=null;renderLibrary();}
  $("show-plans").setAttribute("aria-expanded",String(!panel.hidden));
  $("show-plans").textContent=panel.hidden?"跨方案追加 ▾":"收起方案列表 ▴";
};
$("refresh-plans").onclick = ()=>run(async()=>{ accept(await api("workspace")); libraryUpdate(true); });

function subscribe() {
  const url = new URL("./api/v1/events", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  socket = new WebSocket(url);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (message) => {
    if (typeof message.data === "string") accept(JSON.parse(message.data));
    else receiveBatch(message.data);
  };
  socket.onopen = imageIntent;
  socket.onclose = () => {
    $("connection").classList.remove("online");
    state.values.clear();
    state.histories.clear();
    frameDirty = true;
    $("connection").value = "网关连接中断，正在重连";
    setTimeout(subscribe, 1000);
  };
}

$("scan").onclick = () => run(async () => {
  const list = await api("ports");
  state.ports = list;
  options($("ports"), list.map((entry, ix) => [String(ix), `${entry.name} · ${entry.port}`]), "");
});
$("connect").onclick = () => run(async () => {
  const port = state.ports?.[Number($("ports").value)];
  if (!port) throw new Error("请先扫描并选择串口");
  accept(await api("connect", {method: "POST", body: port}));
});
$("devices").onchange = () => run(() => mutate("select", {device_id: $("devices").value}));
$("query").oninput = renderSymbols;
$("favorites-only").onchange = renderSymbols;
$("symbol-scope").onchange = () => { $("symbol-file").value = ""; renderSymbols(); };
$("symbol-file").onchange = renderSymbols;
$("manage-files").onclick = () => {
  $("file-query").value = "";
  renderFileManager();
  $("file-manager").showModal();
  $("file-query").focus();
};
$("file-query").oninput = renderFileManager;
addEventListener("storage", (event) => {
  if (event.key !== filePreferenceKey()) return;
  renderSymbols();
  if ($("file-manager").open) renderFileManager();
});
window.addEventListener("smartcar:annotation-changed", (event) => applyAnnotationChange(event.detail || {}));
$("import-index").onclick = () => $("file").click();
$("edge-file").onchange = () => run(async () => {
  const input = $("edge-file");
  const file = input.files[0];
  input.value = "";
  const target = device();
  if (!file || bindingBusy || target?.source !== "remote") return;
  const kind = file.name.toLowerCase().endsWith(".json") ? "import" : "elf";
  const params = new URLSearchParams({device_id: target.device_id, session_id: target.session_id});
  bindingBusy = true;
  renderBinding();
  try {
    notice(`正在向香橙派上传 ${file.name}`);
    const index = await api(`indexes/edge/${kind}?${params}`, {method: "POST", body: file, raw: true});
    if (watchSession(device()) !== watchSession(target)) return;
    await refreshIndexes(index.digest);
    notice(`香橙派已导入 ${index.variables.length} 个变量字段，当前绑定未变更`);
  } finally {
    bindingBusy = false;
    renderBinding();
  }
});
$("file").onchange = () => run(async () => {
  const file = $("file").files[0];
  if (!file) return;
  $("file").value = "";
  notice(`正在解析 ${file.name}`);
  const index = await api("indexes/elf", {method: "POST", body: file, raw: true});
  await refreshIndexes(index.digest);
  notice(`解析完成，找到 ${index.variables.length} 个变量字段`);
});
$("indexes").onchange = () => run(async () => {
  renderBinding();
  await viewIndex($("indexes").value);
});
$("bind").onclick = () => run(bindSelectedIndex);
$("upload-bind").onclick = () => run(bindSelectedIndex);
$("disconnect").onclick = () => run(() => mutate("disconnect"));
const pages = ["live","logs","flash","records"];
const historyViews = ["detail","segments","samples","events","params","stats"];
const readTab = key => { try {return JSON.parse(sessionStorage.getItem("smartcar.ui."+key));}catch{return null;} };
const saveTab = (key,value) => { try {sessionStorage.setItem("smartcar.ui."+key,JSON.stringify(value));}catch{} };
let page = readTab("page"), pageScope, requestNo=0, detailNo=0;
if(!pages.includes(page)) page="live";
if(location.hash==="#logs")page="logs";
const logs=setupLogs({client,snapshot:()=>state.snapshot,accept,visible:()=>page==="logs",
  editSite:(key,name)=>run(()=>editMembership(key,name,true))});
const positionKey=()=> "record-view."+device()?.device_id;
function recordPosition(){
  const saved=readTab(positionKey())||{};
  const number=n=>Number.isSafeInteger(n)&&n>0?n:1;
  return {sid:typeof saved.sid==="string" ? saved.sid : "",route:historyViews.includes(saved.route)?saved.route:"segments",
    list:number(saved.list),detail:number(saved.detail)};
}
function rememberRecord(values){
  if(device()) saveTab(positionKey(),{...recordPosition(),...values});
}
function highlightSession(){
  const {sid}=recordPosition();
  for(const b of $("history-list").querySelectorAll("[data-session]"))
    b.setAttribute("aria-current",String(sid===b.dataset.session));
}
let recordingBusy=false, vofaStatus=null, lastRecording, recorderOffline=false, checkingRecorder=false;
// A reload in the recording tab must not strand a live recording.
const claimKey=scope=>"smartcar-record:"+JSON.stringify([state.snapshot.instance_id,scope,device()?.build_id,device()?.active_index]);
const recordingClaims={
  get:scope=>sessionStorage.getItem(claimKey(scope)),
  set:(scope,id)=>sessionStorage.setItem(claimKey(scope),id),
  delete:scope=>sessionStorage.removeItem(claimKey(scope))
};
const gatewayWave = d=>role==="host" && d?.source==="local";
const display=value=>value??"—";
const when=ms=>ms?new Date(ms).toLocaleString():"—";
function showPage(name) {
  if(page!==name)closeEdit("group");
  if(location.hash==="#logs"&&name!=="logs")history.replaceState(null,"",location.pathname+location.search);
  page=name;
  saveTab("page",name);
  for (const id of pages) $(id).hidden=id!==name;
  $("notes").hidden=name!=="live";
  for(const b of document.querySelectorAll("#pages [data-page]"))
    b.setAttribute("aria-current",b.dataset.page===name?"page":"false");
  if(state.snapshot)refreshPage();
}
function refreshPage() {
  requestNo++; detailNo++;
  $("session-files").textContent="选择录制会话查看分段和曲线。";
  flash.reset();
  if (flashScope) { flashScope = ""; savedFlash = null; ++flashRequest; }
  renderWatch();
  $("history-list").replaceChildren();
  if(page==="logs")logs.sync();
  if(page==="live")void previewLogs();
  if(page==="flash") run(flash.load);
  if(page==="records"){
    const pos=recordPosition();
    run(()=>loadHistory(pos.list));
    if(pos.sid && device())run(()=>openHistory(pos.sid,pos.route,pos.detail));
  }
}
for(const b of document.querySelectorAll("[data-page]")) b.onclick=()=>showPage(b.dataset.page);

$("refresh-history").onclick=() => refreshPage();
$("open-wave").onclick=()=>{ $("wave-dialog").showModal(); frameDirty=true; };
$("close-wave").onclick=()=>$("wave-dialog").close();
let previewPending=false;
async function previewLogs(){
  const d=device(),scope=pageScope,output=$("log-preview");
  if(!d?.online||document.hidden||page!=="live"||previewPending)return;
  previewPending=true;
  try{
    const view=await api("logs?"+new URLSearchParams({device_id:d.device_id,client_id:client}),{signal:AbortSignal.timeout(3500)});
    if(scope!==pageScope||view.device_id!==d.device_id||view.session_id!==d.session_id)return;
    const names=new Map(view.sites.map(x=>[x.id,x.source+":"+x.line]));
    const nearBottom=output.scrollHeight-output.scrollTop-output.clientHeight<24;
    const previousTop=output.scrollTop;
    const text=view.records.map(e=>(e.source_us/1e6).toFixed(3)+"s  "+(names.get(e.site)??e.site)+"  "+e.text+(e.truncated?" …":"")).join("\n");
    output.textContent=text||(!view.supported?"固件未启用日志":!view.sites.length?"暂无目录，请前往「日志监看」导入":"等待输出 · 在「日志监看」中勾选调用点");
    output.scrollTop=nearBottom?output.scrollHeight:previousTop;
  }catch(e){if(scope===pageScope)output.textContent="日志暂不可用 · "+e.message;}
  finally{previewPending=false;}
}
setInterval(previewLogs,1200);
function updateRecording() {
  const d=device(), r=state.snapshot.recording, scope=JSON.stringify([watchSession(),d?.active_index,d?.build_id,d?.online]);
  if(scope!==pageScope){
    pageScope=scope;
    $("log-preview").textContent=d?.online?"正在读取日志…":"等待设备连接…";
    logs.sync();
    vofaStatus=null;
    if(gatewayWave(d)) void loadVofa();
    refreshPage();
  }
  const owner=recordingClaims.get(watchSession());
  const mine=Boolean(owner && owner===r?.session_id);
  const origin=mine?"本页面":r?.origin==="auto"?"网关自动":r?.origin==="ai"||r?.origin==="mcp"?"AI":"其他客户端";
  const identity=JSON.stringify([scope,r?.active,r?.session_id]);
  if (lastRecording!==identity && page==="records" && lastRecording) run(()=>loadHistory(recordPosition().list));
  lastRecording=identity;
  const recover=!!d && (role==="edge"||d.source==="remote") && (recorderOffline||!d.online);
  const problem=!d?"请选择设备":role!=="edge" && d.source!=="remote"?"Host 本机不支持录制，请连接香橙派":
    recorderOffline?"网关未响应，录制状态待确认":!d.online?"设备离线，录制状态待核对":!d.active_index||!d.build_id?"未绑定索引":typeof r?.active!=="boolean"?"录制状态未知":
    r.active && !mine?"请在启动本次录制的客户端停止":"";
  $("record").disabled=recordingBusy||(!recover&&Boolean(problem));
  $("record").textContent=recover?(recordingBusy?"核对中…":recorderOffline?"刷新状态":"重连并核对"):r?.active?(mine?"停止录制":origin+"录制中"):"开始录制";
  $("record").classList.toggle("recording",!!r?.active && !recover);
  $("record").title=problem||"录制当前采样变量";
  $("record-state").value=recover?problem:r?.active?origin+"录制中 · "+display(r.samples)+" 样本":problem;
  $("record-help").textContent=problem|| (r.active?"本页面正在录制，点击顶部「停止录制」完成本次会话。":"在实时监看中添加变量后，点击顶部「开始录制」。");
  $("record-detail").hidden=!r?.session_id;
  $("record-detail").textContent=r?.active?"查看当前会话":"查看上次会话";
  $("record-error").textContent=[r?.reason,r?.history_error].filter(Boolean).join(" · ");
  const metrics=$("record-metrics");
  metrics.replaceChildren();
  if (r?.session_id) {
    metrics.append(element("strong","",recover?"上次快照 · 状态待核对":r.active?origin+"录制中":"最近一次录制"),element("small","",r.session_id));
    for(const [key,label] of Object.entries({samples:"样本",segments:"分段",dropped:"丢弃",gaps:"缺口",events:"事件与 LOG"}))
      metrics.append(element("span",["dropped","gaps"].includes(key)&&r[key]?"error":"",label+" "+display(r[key])));
    if(Number.isFinite(r.remaining_bytes))metrics.append(element("span","","剩余 "+(r.remaining_bytes/1048576).toFixed(1)+" MiB"));
  }
  $("archive-help").textContent=d?.source==="remote"?
    "可直接下载香橙派分片。LOG 保存在事件中，请另存事件 JSON。":
    "MCAP 保存变量样本，LOG 请在事件中查看或导出 JSON。";
  renderVofa();
}
$("record-detail").onclick=()=>run(()=>openHistory(state.snapshot.recording.session_id,"detail"));
// Edge state can change without changing the Host workspace revision.
async function syncRecorder(){
  const before=state.snapshot,d=device();
  if(!d || (role!=="edge" && d.source!=="remote") || document.hidden || recordingBusy || checkingRecorder)return;
  checkingRecorder=true;
  try {
    const snap=await api("workspace",{signal:AbortSignal.timeout(4500)});
    if(recordingBusy || before!==state.snapshot)return;
    recorderOffline=false;
    if(snap.instance_id!==before.instance_id || snap.selected!==before.selected || snap.revision!==before.revision ||
       JSON.stringify(snap.recording)!==JSON.stringify(before.recording) ||
       snap.devices.some(x=>x.device_id===d.device_id && (x.online!==d.online || x.session_id!==d.session_id || x.active_index!==d.active_index || x.edge_revision!==d.edge_revision)))accept(snap);
    else updateRecording();
  }catch{
    if(before===state.snapshot && !recordingBusy){recorderOffline=true; updateRecording();}
  }finally{checkingRecorder=false;}
}
setInterval(syncRecorder,2500);
document.addEventListener("visibilitychange",syncRecorder);
$("record").onclick=()=>run(async()=>{
  if (bindingBusy) throw new Error("请等待索引绑定完成");
  const d=device(), scope=watchSession(), expected=state.snapshot.recording;
  if(!d)return;
  if(recorderOffline||!d.online){
    recordingBusy=true;
    updateRecording();
    try{
      const latest=await api("workspace",{signal:AbortSignal.timeout(5000)});
      const target=latest.devices.find(x=>x.device_id===latest.selected);
      if(target?.device_id!==d.device_id || latest.instance_id!==state.snapshot.instance_id || scope!==watchSession()){
        accept(latest);
        throw Error("设备发生变化，请核对后再操作");
      }
      accept(latest);
      if(!target.online && target.source===d.source && watchSession(target)===scope){
        await api("devices/"+encodeURIComponent(target.device_id)+"/reconnect",
          {method:"POST",body:{session_id:target.session_id},signal:AbortSignal.timeout(10000)});
        accept(await api("workspace",{signal:AbortSignal.timeout(5000)}));
      }
      const same=device()?.device_id===d.device_id && device()?.online;
      notice(!same?"尚未恢复连接，录制状态待确认":state.snapshot.recording?.active?"已恢复连接，请核对录制会话":"已恢复连接，当前没有活动录制",!same);
    }finally{recordingBusy=false;updateRecording();}
    return;
  }
  const started=expected.active;
  recordingBusy=true;
  updateRecording();
  try {
    for(let attempt=0;;attempt++){
      const snap=await api("workspace");
      const live=(await api("devices")).find(x=>x.device_id===snap.selected);
      const unit=snap.devices.find(x=>x.device_id===snap.selected), r=snap.recording;
      if(scope!==watchSession() || snap.instance_id!==state.snapshot.instance_id || [live,unit].some(x=>!x?.online || watchSession(x)!==scope ||
         d.active_index!==x.active_index || d.build_id!==x.build_id || d.source!==x.source ||
         (d.source==="remote" && (x.transport!=="remote" || !Number.isInteger(unit.edge_revision)))) || (role!=="edge"&&d.source!=="remote") ||
         r?.active!==started || (started && (!r.session_id || expected.session_id!==r.session_id ||
         recordingClaims.get(scope)!==r.session_id))) throw new Error("设备或录制会话已变化，请刷新核对");
      let answer;
      try { answer=await mutate(started?"record_stop":"record_start",{},snap); }
      catch(e){if(attempt || e.status!==409) throw e; await new Promise(resolve=>setTimeout(resolve,300)); continue;}
      if(answer.active!==!started || (answer.device_id!=null && answer.device_id!==d.device_id) ||
         typeof answer.session_id!=="string" || !answer.session_id ||
         (started ? answer.session_id!==r.session_id : answer.session_id===r.session_id))
        throw new Error("录制响应无法确认，请在香橙派核对会话");
      if(started) recordingClaims.delete(scope); else recordingClaims.set(scope,answer.session_id);
      notice(started?"已停止录制":"正在录制");
      break;
    }
  } finally {
    recordingBusy=false;
    accept(await api("workspace"));
    if(started && page==="records") refreshPage();
  }
});

const flash=createFlashManager({$,api,button,element,run,device,cachedIndex,currentKeys,watchSession,
  readTab,saveTab,when,changeSource,writeAccess,mutate,active:()=>page==="flash",
  currentValue:key=>state.values.get(device()?.device_id)?.get(key),
  inspect:key=>{
    showPage("live");
    const item=[...$("watch").querySelectorAll("output[data-key]")].find(x=>x.dataset.key===key)?.closest("article");
    if(!item)return;
    item.querySelector(".source-period")?.focus({preventScroll:true});
    item.scrollIntoView({block:"center"});
  }
});
showPage(page);

function pager(data,load){
  const bar=element("div","row pager");
  bar.append(button("上一页",()=>load(data.page-1),data.page<=1),element("small","","第 "+data.page+" 页 · 共 "+data.total+" 项"),
    button("下一页",()=>load(data.page+1),!data.has_more));
  return bar;
}
function storageSize(n){
  if(!Number.isFinite(n))return "—";
  const i=Math.min(4,Math.floor(Math.log2(Math.max(n,1))/10));
  return (n/1024**i).toFixed(i?2:0)+" "+["B","KiB","MiB","GiB","TiB"][i];
}
let storageScope="", libraryOwner="";
function downloadFile(d,name){
  const url="./api/v1/recordings/"+encodeURIComponent(name)+"?"+new URLSearchParams({device_id:d.device_id});
  const link=element("a","","下载 MCAP");
  link.href=url;
  link.download=name;
  if(pairedToken)link.onclick=e=>{
    e.preventDefault();
    run(async()=>{
      const res=await fetch(url,{headers:{Authorization:"Bearer "+pairedToken}});
      if(!res.ok)throw Error("下载失败");
      saveFile(await res.blob(),name);
    });
  };
  return link;
}
function saveFile(blob,name){
  const link=document.createElement("a");
  link.href=URL.createObjectURL(blob);
  link.download=name;
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
}
function libraryControls(target,d,info,id){
  libraryOwner=info.owner||"";
  const tools=element("div","row");
  tools.append(button("扫描录制目录",async()=>{
    if(id!==requestNo)return;
    await loadHistory(1);
  }));
  if(info.unindexed){
    tools.append(element("span","","当前设备 "+info.current+" · 其他设备 "+info.other+" · 未索引 "+info.unindexed.length));
  }else tools.append(element("small","muted","更新网关后可扫描并恢复索引"));
  target.append(tools);
  for(const file of info.unindexed||[]){
    const row=element("div","file-line");
    row.append(element("strong","",file.name),element("small","",storageSize(file.size_bytes)));
    if(!file.active)row.append(downloadFile(d,file.name));
    row.append(button(file.active?"正在录制":"恢复索引",async()=>{
      if(id!==requestNo||!confirm("从 "+file.name+" 恢复变量样本索引？原文件不变，LOG 和参数事件无法从 MCAP 恢复。"))return;
      const result=await api("history/recover",{method:"POST",body:{
        device_id:d.device_id,session_id:d.session_id,name:file.name,size_bytes:file.size_bytes,mtime:file.mtime}});
      if(id!==requestNo)return;
      rememberRecord({sid:result.session_id,list:1,route:"segments",detail:1});
      refreshPage();
      notice("已恢复 "+result.samples+" 个样本");
    },file.active));
    target.append(row);
  }
  const box=element("details",""), title=element("summary","","固件变量索引");
  box.append(title,element("small","muted","仅管理索引 JSON。删除不会擦除 MCU 固件、录制或方案。"));
  target.append(box);
  box.ontoggle=()=>run(async()=>{
    if(!box.open||box.dataset.loaded)return;
    const route="history/firmware?"+new URLSearchParams({device_id:d.device_id});
    const rows=await api(route);
    if(id!==requestNo||box.dataset.loaded)return;
    box.dataset.loaded="1";
    title.textContent="固件变量索引 · "+rows.length+" 份";
    for(const r of rows){
      const row=element("div","file-line"), active=r.active||d.active_index===r.digest;
      const label=active?"使用中":"非当前";
      row.append(element("strong",active?"":"muted",label+" · "+r.build_id),
        element("small","muted",r.source+" · "+r.digest.slice(0,12)));
      const read=()=>api(route+"&digest="+encodeURIComponent(r.digest));
      row.append(button("查看",async()=>{
        const index=await read();
        const detail=element("pre","history-data",JSON.stringify({build_id:r.build_id,digest:r.digest,
          artifact:r.artifact,变量数:index.variables?.length,变量示例:index.variables?.slice(0,5)},null,2));
        row.querySelector("pre")?.remove();
        row.append(detail);
      }),button("下载 JSON",async()=>saveFile(new Blob([JSON.stringify(await read())],
        {type:"application/json"}),r.digest+".json")),button("删除索引",async()=>{
        if(id!==requestNo||!confirm("从 "+d.name+" 永久删除固件 "+r.build_id+" 的变量索引？再次使用时需要重新导入。"))return;
        await api("history/remove-index",{method:"POST",body:{device_id:d.device_id,session_id:d.session_id,digest:r.digest}});
        row.remove();
        title.textContent="固件变量索引 · "+box.querySelectorAll(".file-line").length+" 份";
      },active));
      box.append(row);
    }
  });
}
async function loadStorage(d,id){
  const target=$("storage-info"),params=new URLSearchParams({device_id:d.device_id});
  target.textContent="正在读取录制存储…";
  storageScope="";
  try{
    const info=await api("history/storage?"+params);
    if(id!==requestNo)return;
    const meter=element("progress","");
    meter.max=info.total;meter.value=info.total-info.free;
    meter.setAttribute("aria-label","录制磁盘已用空间");
    target.replaceChildren(element("strong","","录制目录 · "+info.count+" 个分片 · "+storageSize(info.used)),
      meter,element("small","muted","磁盘剩余 "+storageSize(info.free)+" / "+storageSize(info.total)+
      " · 最低保留 "+storageSize(info.minimum)+" · 单次录制软上限 "+storageSize(info.quota)));
    libraryControls(target,d,info,id);
    storageScope=pageScope;
    for(const b of $("session-files").querySelectorAll(".delete-segment"))b.disabled=false;
  }catch{
    try{
      let used=0,count=0;
      for(let n=1;;n++){
        params.set("page",n);params.set("page_size",100);
        const result=await api("history/segments?"+params);
        if(id!==requestNo)return;
        for(const seg of result.segments)if(!seg.missing){used+=seg.size_bytes||0;count++;}
        if(!result.has_more||!result.segments.length)break;
      }
      target.textContent="当前设备 · "+count+" 个分片 · "+storageSize(used)+" · 磁盘余量与删除功能需新版网关";
    }catch(e){if(id===requestNo)target.textContent="暂时无法读取录制空间 · "+e.message;}
  }
}
async function deleteSegment(d,seg,id){
  if(id!==detailNo||storageScope!==pageScope||d.session_id!==device()?.session_id)return;
  if(!confirm("永久删除 "+d.name+" 上的分片？\n"+seg.name+" · "+storageSize(seg.size_bytes)+" · 录制设备 "+seg.device_id+" · 固件 "+seg.build_id+
    "\n最后一个分片删除后，对应录制历史也会移除。"))return;
  const scope=pageScope;
  const result=await api("history/remove-segment",{method:"POST",body:{
    recorded_device:seg.device_id,device_id:d.device_id,session_id:d.session_id,name:seg.name,size_bytes:seg.size_bytes}});
  if(scope!==pageScope||id!==detailNo)return;
  if(result.deleted!==seg.name)throw Error("未确认删除，请刷新核对");
  rememberRecord(result.session_removed?{sid:"",detail:1}:{detail:1});
  refreshPage();
  notice("已删除分片 · "+storageSize(result.bytes));
}

async function loadHistory(n=1){
  const id=++requestNo, list=$("history-list"), d=device();
  rememberRecord({list:n});
  $("storage-info").replaceChildren();
  libraryOwner="";
  const storageTask=d&&loadStorage(d,id);
  list.textContent=d?"正在读取…":"请选择设备";
  if(!d)return;
  try {
    const data=await api("history/sessions?"+new URLSearchParams({scope:"library",device_id:d.device_id,page:n,page_size:10,order:"desc"}));
    await storageTask;
    if(id!==requestNo)return;
    if(!data.sessions.length && n>1)return loadHistory(1);
    list.textContent=data.sessions.length?"":"暂无录制";
    for (const r of data.sessions){
      const b=button(when(r.started_at)+" · "+(r.active?"录制中":r.incomplete?"未完成":r.status==="completed"?"已完成":r.status),()=>openHistory(r.session_id));
      const other=libraryOwner&&libraryOwner!==r.device_id, old=r.build_id!==d.build_id;
      b.className="session-button"+(other||old?" past-recording":"");
      b.append(element("small","",[other?"其他设备":libraryOwner?"当前设备":"设备",r.device_id,
        old?"非当前固件":"当前固件",r.build_id].join(" · ")));
      b.dataset.session=r.session_id;
      b.append(element("small","",display(r.duration_ms)+" ms · "+display(r.samples)+" 样本 · 缺口 "+display(r.gaps)));
      list.append(b);
    }
    highlightSession();
    if(data.has_more||n>1)list.append(pager(data,loadHistory));
  } catch(e){if(id===requestNo) list.textContent=e.message;}
}
function historyTable(target,headers,rows){
  const wrap=element("div","history-table"), table=element("table");
  const head=table.createTHead().insertRow();
  for(const label of headers)head.append(element("th","",label));
  const body=table.createTBody();
  for(const values of rows){
    const tr=body.insertRow();
    for(const v of values){
      const td=tr.insertCell();
      td.textContent=v!=null&&typeof v==="object"?JSON.stringify(v):display(v);
    }
  }
  wrap.append(table);
  target.append(wrap);
}

async function renderParameters(target,data,sid,d,id){
  const changes=data.changes||data.params||[];
  target.append(element("h3","history-subheading","调参记录 · "+(data.total??changes.length)+" 条"));
  if(!changes.length){
    target.append(element("p","muted",data.total?"这一页没有变更记录。":"录制期间没有记录到参数写入。这里按时间显示调参操作，Flash 保存值请到「Flash 保存记录」查看。"));
  }else{
    const status={verified:"读回已验证",unknown:"结果未知",failed:"写入失败",pending:"等待确认"};
    historyTable(target,["时间","变量","原值","请求值","读回","最终值","结果","操作者"],
      changes.map(c=>[when(c.ts_ms),c.name||c.var_key,c.before,c.requested,c.readback,c.after,
        Object.hasOwn(status,c.result)?status[c.result]:c.result,c.actor]));
  }
  const links=element("div","row");
  links.append(button("查看本次曲线",()=>openHistory(sid,"samples")),button("打开 Flash 保存记录",()=>showPage("flash")));
  target.append(links);
  try{
    const stats=await api("history/stats?"+new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id}));
    if(detailNo!==id)return;
    const vars=Object.entries(stats.variables||{});
    target.append(element("h3","history-subheading","本次采样变量 · "+vars.length+" 个"));
    if(!vars.length){
      target.append(element("p","muted","没有可用的采样统计。"));
      return;
    }
    const fmt=x=>Number.isFinite(x)?Number(x.toPrecision(7)):x;
    const files=vars.some(([,v])=>/\.(?:c|h|cpp|cc)$/i.test(v.unit||""));
    historyTable(target,["变量","采样数","最小值","最大值","平均值",files?"来源 / 单位":"单位"],
      vars.map(([key,v])=>[v.name||v.var_key||key,v.samples??v.raw_samples,fmt(v.min),fmt(v.max),fmt(v.mean),v.unit||"—"]));
  }catch(e){
    if(detailNo===id)target.append(element("p","muted","采样统计暂时不可用 · "+e.message));
  }
}

async function exportSession(sid,d,id){
  const query=new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id});
  const report={session_id:sid,device_id:d.device_id};
  for(const route of ["stats","segments","params","events"]){
    const pages=report[route]=[];
    for(let n=1;;n++){
      if(id!==detailNo)return;
      if(n>1000)throw Error("记录过多，请使用 PC 归档脚本。");
      const result=await api("history/"+route+"?"+query+(route==="stats"?"":"&page="+n+"&page_size=100"));
      pages.push(result);
      if(!result.has_more)break;
    }
  }
  if(id!==detailNo)return;
  const link=element("a","");
  link.download="session-"+sid+".json";
  link.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
}

async function openHistory(sid,route="segments",n=1){
  const id=++detailNo, target=$("session-files"), d=device();
  rememberRecord({sid,route,detail:n});
  highlightSession();
  const tabs=element("div","row pager history-tabs");
  for(const [value,label] of Object.entries({detail:"详情",segments:"文件",samples:"曲线",events:"事件与 LOG",params:"参数变更",stats:"统计"}))
    tabs.append(button(label,()=>openHistory(sid,value),route===value));
  const loading=element("p","muted","正在读取…");
  target.replaceChildren(element("small","",sid),tabs,loading);
  const query=new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id});
  if(route!=="stats"){query.set("page",n); query.set("page_size",route==="samples"?1000:10);}
  if(route==="samples")query.set("max_points",300);
  try{
    const data=route==="detail" ? await api("history/sessions/"+encodeURIComponent(sid)+"?"+new URLSearchParams({device_id:d.device_id})) :
      await api("history/"+route+"?"+query);
    if(id!==detailNo)return;
    loading.remove();
    if(route==="detail"){
      const item=data.session||data;
      target.append(element("p","",when(item.started_at)+" → "+(item.active?"录制中":when(item.stopped_at))),
        element("p","",[item.status,item.incomplete&&"未完成",item.corrupt&&"损坏",item.reason].filter(Boolean).join(" · ")),
        element("p","","样本 "+display(item.samples)+" · 丢弃 "+display(item.dropped)+" · 缺口 "+display(item.gaps)),
        element("small","","固件 "+display(item.build_id)+" · 索引 "+display(item.index_digest)));
    }else if(route==="segments"){
      const exports=element("div","row file-exports");
      exports.append(button("下载统计、事件与参数 JSON",()=>exportSession(sid,d,id)));
      if(d.source==="remote"){
        const help=element("details","archive-options");
        help.append(element("summary","","归档香橙派 MCAP"));
        const endpoint=/^[a-z0-9.-]+:\d+$/i.test(d.name||"")?"https://"+d.name:"https://<Edge地址>:8765";
        const command="python tools/sync_history_to_pc.py --edge "+endpoint+" --ca _local/pki/ca.crt --dest ./smartcar-archive --verify";
        help.append(element("small","","PC 全量归档 · 需直连 Edge，按需追加 --token-file 指向本机授权文件"),
          element("pre","history-data",command),button("复制归档命令",async()=>{await navigator.clipboard.writeText(command);notice("已复制全量归档命令");}));
        exports.append(help);
      }
      target.append(exports);
      for(const seg of data.segments){
        const row=element("div","file-line"), name=seg.name;
        row.append(element("strong","",name),element("small","",storageSize(seg.size_bytes)+" · "+
          (seg.corrupt?"损坏":seg.missing?"缺失":seg.complete?"完整":"未完成")));
        if(!seg.missing && !seg.active && !(state.snapshot.recording?.active&&state.snapshot.recording.session_id===sid)){
          row.append(downloadFile(d,name));
        }
        if(!seg.missing && seg.indexed!==false && !(state.snapshot.recording?.active&&state.snapshot.recording.session_id===sid)){
          const remove=button("删除分片",()=>deleteSegment(d,seg,id),storageScope!==pageScope);
          remove.className="delete-segment danger-text";
          row.append(remove);
        }
        target.append(row);
      }
      if(!data.segments.length)target.append(element("p","muted","当前没有可用的分段文件。"));
    } else if(route==="samples"){
      target.append(element("p","muted",["缺口 "+display(data.gap_count),data.downsampled&&"已降采样",data.time_estimated&&"估算时间",
        data.incomplete&&"未完成",data.corrupt&&"损坏",...(data.gaps||[]).map(g=>g.reason||g.reasons)].filter(Boolean).join(" · ")));
      const series=new Map();
      for (const point of data.samples||[]) if(Number.isFinite(point.value)){
        if(!series.has(point.var_key))series.set(point.var_key,[]);
        series.get(point.var_key).push(point);
      }
      for(const [key,points] of series){
        const canvas=element("canvas","history-chart"); canvas.width=800; canvas.height=140;
        const ctx=canvas.getContext("2d"), values=points.map(x=>x.value);
        const lo=Math.min(...values),hi=Math.max(...values);
        const times=points.map((p,i)=>p.source_us??(p.time_ms!=null?p.time_ms*1000:i));
        const first=Math.min(...times),span=Math.max(...times)-first;
        ctx.lineWidth=2;ctx.strokeStyle=ctx.fillStyle="#006e70";ctx.beginPath();
        points.forEach((p,i)=>{
          const x=6+788*(times[i]-first)/(span||1),y=hi===lo?70:134-128*(p.value-lo)/(hi-lo);
          if(i===0||p.segment!==points[i-1].segment||(!data.downsampled && p.seq>points[i-1].seq+1))ctx.moveTo(x,y);
          else ctx.lineTo(x,y);
          ctx.fillRect(x-2,y-2,4,4);
        });
        ctx.stroke();
        target.append(element("strong","", (points[0].name||key)+" · "+lo+" 至 "+hi),canvas);
      }
      if(!series.size)target.append(element("p","muted","本页没有可绘制的数值样本。"));
    } else if(route==="params"){
      await renderParameters(target,data,sid,d,id);
    } else {
      const rows=route==="stats"?[data]:data[route]||[];
      if(!rows.length)target.append(element("p","muted","本次录制未记录事件。"));
      for(const row of rows)target.append(element("pre","history-data",JSON.stringify(row,null,2)));
    }
    if(id===detailNo&&data.page&&(data.has_more||data.page>1))target.append(pager(data,i=>openHistory(sid,route,i)));
  }catch(e){
    if(id!==detailNo)return;
    loading.remove();
    target.append(element("p","error",e.status===404?"未找到这次录制，请从左侧重新选择会话。":e.message));
  }
}

function renderVofa(){
  $("vofa-tools").hidden=!gatewayWave(device());
  const count=Object.keys(valuesFor("plots")).length;
  $("vofa-state").textContent=vofaStatus?.active?"正在转发 · UDP "+vofaStatus.port:vofaStatus?.error || "已选 "+count+" 路 · 在变量行点击波形";
  $("vofa-select").disabled=!count || !device()?.online || !vofaStatus || !!vofaStatus.error;
  $("vofa-toggle").textContent=vofaStatus?.active?"停止转发":"开始转发";
  $("vofa-toggle").disabled=!vofaStatus?.active && $("vofa-select").disabled;
}
async function loadVofa(){
  const scope=watchSession();
  const v=await api("vofa").catch(e=>({error:e.message}));
  if(scope!==watchSession()||!gatewayWave(device()))return;
  vofaStatus=v;
  renderVofa();
}
async function vofaAction(action){
  const d=device(),keys=Object.keys(valuesFor("plots"));
  if(!gatewayWave(d)) throw new Error("仅 Host 本机可用");
  const snap=await api("workspace");
  if(snap.selected!==d.device_id || snap.devices.find(x=>x.device_id===snap.selected)?.session_id!==d.session_id)
    throw new Error("设备已切换");
  const wave=vofaStatus?.selection?.wave;
  const body=action==="stop"?{action}:{action,keys,device_id:d.device_id,session_id:d.session_id,
    index:d.active_index,port:wave?.port||9871,period_ms:wave?.period_ms||20};
  await api("vofa",{method:"POST",body});
  await loadVofa();
}
$("vofa-select").onclick=()=>run(()=>vofaAction("select"));
$("vofa-toggle").onclick=()=>run(()=>vofaAction(vofaStatus?.active?"stop":"start"));
const needsControl=d=>d && (role==="edge" || d.source==="remote");
function writeAccess(d) {
  const grant=controlTokens.get(d?.device_id);
  return grant && grant.session===d.session_id && grant.expires>Date.now() ? grant : null;
}
let changingAccess=false;
function updateWriteAccess() {
  const d=device(), grant=writeAccess(d);
  for(const b of document.querySelectorAll(".write-access")){
    b.disabled=changingAccess || !d?.online;
    b.textContent=grant?"释放调参权限 · 剩余 "+Math.ceil((grant.expires-Date.now())/1000)+" 秒":"申请 30 秒调参权限";
  }
}
setInterval(updateWriteAccess,1000);
async function toggleWriteAccess() {
  const d=device(), previous=writeAccess(d);
  if(changingAccess || !d?.online || !(needsControl(d)||d.param_flash))return;
  changingAccess=true;
  updateWriteAccess();
  try {
    const expires=Date.now()+30000;
    const answer=await mutate(previous?"release":"control",{control_id:previous?.id});
    if(!previous && !answer.control_id)throw new Error("网关未确认调参权限");
    if(previous)controlTokens.delete(d.device_id);
    else controlTokens.set(d.device_id,{id:answer.control_id,session:d.session_id,expires});
    notice(previous?"已释放调参权限":"已获得本车调参权限，有效期 30 秒");
  } finally { changingAccess=false; updateWriteAccess(); }
}
function edgeAddress() {
  let raw = $("edge-url").value.trim();
  if (!raw) throw new Error("请输入香橙派地址");
  if (!raw.includes("://")) raw = "https://"+raw;
  const url = new URL(raw);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password || url.search || url.hash || url.pathname!=="/")
    throw new Error("请输入不含凭据和路径的香橙派地址");
  if (!url.port && !$("edge-url").value.includes("://")) url.port = "8765";
  return url;
}
$("open-edge").onclick = () => run(() => window.open(edgeAddress().origin,"_blank","noopener,noreferrer"));
$("join-edge").onclick = () => run(async () => {
  const url = edgeAddress();
  const alias = $("edge-alias").value.trim() || url.host;
  const result = await api("edges",{method:"POST",body:{endpoint:url.origin,alias}});
  accept(result);
  if (result.connected_device && result.connected_device !== result.selected)
    await mutate("select",{device_id:result.connected_device});
  notice("已连接 "+alias);
});
$("new-group").onclick=$("add-log-group").onclick=()=>groupEdit("create");
for(const action of ["rename","remove"])$(action+"-log-group").onclick=()=>run(()=>{
  const group=findGroup(deviceSchemes().groups,$("log-group").value);
  return groupEdit(action==="remove"?"delete":"rename",group);
});
$("schemes").onchange = () => {
  const name = $("schemes").value;
  $("schemes").value = deviceSchemes().active || "";
  if (name) run(()=>mutate("scheme_load",{name}));
};
$("new-plan").onclick = () => planEdit("输入新方案名称","",async name=>{
  const original = watchSession();
  const result = await mutate("scheme_create",{name});
  if (original!==watchSession() || result.selected!==device()?.device_id || !deviceSchemes().names.includes(name))
    throw new Error("请核对设备及新方案，再手动切换");
  await mutate("scheme_load",{name},result);
});
$("copy-plan").onclick = () => {
  const source = deviceSchemes().active;
  planEdit("复制方案",source+" 副本",
    async name=>{ await mutate("scheme_copy",{source,name}); feedback("已复制为「"+name+"」"); });
};
$("rename-plan").onclick = () => {
  const source = deviceSchemes().active;
  planEdit("重命名方案",source,name=>mutate("scheme_rename",{source,name}));
};
$("save").onclick = () => planEdit("输入快照名称","",async name=>{
  if (deviceSchemes().names.includes(name) && !confirm("覆盖「"+name+"」的快照？")) return;
  await mutate("scheme_save",{name});
  feedback("快照已保存 · "+name);
});
$("delete").onclick = () => {
  const name = deviceSchemes().active;
  if(name)run(()=>mutate("scheme_delete",{name}));
};
$("flash-access").onclick=()=>run(toggleWriteAccess);
$("watch-access").onclick=()=>run(toggleWriteAccess);

$("pause").onclick = () => { pause = !pause; $("pause").textContent = pause ? "继续" : "暂停"; };
$("image-on").onchange = imageIntent;
document.addEventListener("visibilitychange", imageIntent);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && flashScope) {
    flashScope = "";
    renderWatch();
  }
});
$("span").onchange = () => { frameDirty = true; };
addEventListener("resize", () => { frameDirty = true; });
setInterval(() => {
  flash.tick();
  const latest = state.values.get(device()?.device_id);
  for (const element of $("watch").querySelectorAll("output[data-key]")) {
    element.textContent = watchValue(element.dataset.key, latest?.get(element.dataset.key));
  }
}, 100);
setInterval(() => {
  if (device()?.online && temporaryWatch.has(watchSession())) void run(() => mutate("watch_renew"));
}, 5000);

run(async () => {
  const status = await api("health");
  role = status.mode;
  $("title").textContent = role === "edge" ? "香橙派 · "+location.host : "本机工作台 · Host";
  $("network").hidden = role === "edge";
  accept(await api("workspace"));
  state.indexesLoaded = true;
  subscribe();
  await refreshIndexes();
  renderWave();
});
