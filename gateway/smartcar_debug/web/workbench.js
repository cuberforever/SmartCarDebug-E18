import {createAnnotationJobs} from "./annotation-ai.js?v=2";
import {createAnnotationCatalog} from "./annotation-catalog.js?v=2";
import {createVariableBrowser} from "./variable-browser.js?v=3";
import {createPlanEditor} from "./plan-editor.js?v=1";
import {createWatchPanel} from "./watch-panel.js?v=1";
import {createRecordingControls} from "./recording-controls.js?v=2";
import {createScope} from "./scope.js?v=1";
import {reconcileSamples} from "./telemetry.js?v=1";
import {createWorkspaceClient, createWorkspaceSelectors} from "./workspace-client.js?v=2";
import {setupLogs} from "./logs.js?v=14";
import {createNavigation} from "./navigation.js?v=1";
import {createDrivePanel} from "./triggers.js?v=3";
import {createHistoryBrowser} from "./history-browser.js?v=1";
import {createDeviceManager, isRegisteredDevice} from "./device-manager.js?v=3";
import {createFlashManager} from "./flash-manager.js?v=6";

const $ = (id) => document.getElementById(id);
const client = crypto.randomUUID?.() || `web-${Date.now()}-${Math.random()}`;
const state = {snapshot: null, index: null, indexes: [], histories: new Map(), values: new Map()};
const palette = ["#1873c6", "#c65129", "#10845e", "#8340ba", "#976409"];
const watchDrafts = new Map();
const temporaryWatch = new Map();
let role;
let pairedToken = "";
try { pairedToken = sessionStorage.getItem("smartcarPair") || ""; } catch { /* Disabled by kiosk policy. */ }
const controlTokens = new Map();
const {device, valuesFor, watchSession, deviceSchemes} = createWorkspaceSelectors(state);
const {api, mutate} = createWorkspaceClient({
  state, client, pairedToken, role: () => role, accept, watchSession, temporaryWatch,
  refreshWatches() { renderSymbols(); renderWatch(); },
});

function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
}
function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

let feedbackTimer;
function feedback(message, error = false) {
  $("plan-feedback").textContent = message;
  $("plan-feedback").classList.toggle("error",error);
  clearTimeout(feedbackTimer);
  if (message && !error) feedbackTimer = setTimeout(() => { $("plan-feedback").textContent = ""; }, 4500);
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
let symbolState;
function accept(snapshot) {
  if (state.snapshot?.instance_id === snapshot.instance_id && state.snapshot.revision > snapshot.revision) return;
  const previous = device();
  reconcileSamples(state, snapshot, temporaryWatch, watchSession);
  state.snapshot = snapshot;
  const ownerChanged = annotations.changeTarget();
  if (ownerChanged) {
    browser.changeTarget();
    watchDrafts.clear();
    state.wantedIndex = "";
    // Drop stale labels even if both targets use the identical ELF.
    symbolState = null;
    plans.invalidate();
    watchPanel.invalidate();
    const active = device()?.active_index;
    if (previous?.device_id !== device()?.device_id && active !== state.index?.digest) state.index = null;
    if (state.index) void ensureAnnotations(state.index.digest,state.index.build_id);
  }
  drive.update();
  annotationJobs.targetChanged(ownerChanged);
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
  const selected = device();
  $("connection").classList.toggle("online", Boolean(selected?.online));
  $("connection").value = selected
    ? [selected.online ? "在线" : "离线",
      isRegisteredDevice(selected) ? (selected.source === "remote" ? "远程 Linux" : "Linux 本机") :
        selected.source === "remote" ? "远程" : "",
      selected.protocol ? "v" + selected.protocol : "",
      selected.online && selected.min_period ? "最短 " + selected.min_period + " ms" : ""].filter(Boolean).join(" · ")
    : "未选择设备";
  options($("devices"), [["", "选择设备"], ...snapshot.devices.map((item) => [
    item.device_id, `${item.name}${item.simulated ? "（模拟）" : ""}`,
  ])], snapshot.selected);
  libraryUpdate();
  renderPlans();
  renderBinding();
  if (!selected?.online && selected?.source!=="remote" && (!previous || previous.online)) $("setup").open = true;
  const targetChanged = ownerChanged;
  if (targetChanged && selected?.online && !selected.active_index && !isRegisteredDevice(selected)) $("setup").open = true;
  $("disconnect").disabled = !selected?.online;
  updateWriteAccess();
  updatePageContext();
  recorder.acceptSnapshot();
  renderVofa();
  scope.setDevice(targetChanged);
  if (targetChanged && state.indexesLoaded) {
    state.wantedIndex = "";
    $("indexes").value = "";
    run(() => refreshIndexes());
  }
  if (ownerChanged || selected?.active_index !== state.activeIndex?.digest) {
    state.activeIndex = null;
    const activeKey = selected?.active_index;
    const owner = annotations.owner;
    if (activeKey) run(async () => {
      const index = await cachedIndex(activeKey);
      if (device()?.active_index !== activeKey || owner !== annotations.owner) return;
      state.activeIndex = index;
      void ensureAnnotations(index.digest, index.build_id);
      renderLibrary();
      renderWatch();
    });
  }
  const schemeState = deviceSchemes(selected);
  const nextSymbols = JSON.stringify([plans.catalogStamp,temporaryWatch.get(watchSession()),selected?.min_period,valuesFor("watch"),valuesFor("plots"),valuesFor("favorites"),
    schemeState.active,schemeState.groups]);
  if (nextSymbols!==symbolState) {
    symbolState=nextSymbols;
    renderSymbols();
  }
  renderWatch();
  scope.invalidate();
}
$("mcp-help").onclick=()=>$("mcp-guide").showModal();
$("close-mcp").onclick=()=>$("mcp-guide").close();
const readTab = key => { try {return JSON.parse(sessionStorage.getItem("smartcar.ui."+key));}catch{return null;} };
const saveTab = (key,value) => { try {sessionStorage.setItem("smartcar.ui."+key,JSON.stringify(value));}catch{} };

const ui = {$, button, element, options, notice, feedback, run, readTab, saveTab};
const workspace = {
  state, client, api, accept, mutate, device, valuesFor, deviceSchemes, watchSession, temporaryWatch, watchDrafts,
};
const annotations = createAnnotationCatalog({
  state, pairedToken,
  onChange(active) {
    if (active) { plans.invalidate(); renderPlans(); }
    renderSymbols();
    renderWatch();
  },
});
const {ensureAnnotations, applyAnnotationChange} = annotations;
window.addEventListener("smartcar:annotation-changed", (event) => applyAnnotationChange(event.detail || {}));
const devices = createDeviceManager({
  $, state, api, run, accept, mutate, options, device, watchSession, notice, viewIndex: async key => {
    const result = await browser.viewIndex(key);
    annotationJobs.targetChanged();
    return result;
  },
  recordingBusy: () => recorder.busy,
});
const {refreshIndexes, cachedIndex, renderBinding} = devices;
let page = "live", pageScope;

const plans = createPlanEditor({
  ui, workspace, annotations, plansModel: globalThis.SmartCarPlans,
  renderSymbols: () => renderSymbols(), renderWatch: () => renderWatch(),
  invalidateWatch: () => watchPanel.invalidate(), forgetFlash: key => flash.forget(key),
  openLogGroup: id => logs.openGroup(id), isLogPage: () => page === "logs", showPage,
});
const {libraryUpdate, renderPlans, renderLibrary, currentKeys, forgetWatch, changeSource, editMembership, closeEdit} = plans;
const browser = createVariableBrowser({ui, workspace, devices, plans, annotations, renderWatch: () => renderWatch()});
const {renderSymbols} = browser;
const annotationJobs = createAnnotationJobs({ui, workspace, browser, annotations, role:()=>role});
const watchPanel = createWatchPanel({
  ui, workspace, annotations, plans, palette, active: () => page === "live",
  permissions: {needsControl: d => needsControl(d), updateWriteAccess, writeAccess},
});
const {renderWatch, compactWatch} = watchPanel;
const logs=setupLogs({client,snapshot:()=>state.snapshot,accept,visible:()=>page==="logs",
  editSite:(key,name)=>run(()=>editMembership(key,name,true))});

let vofaStatus = null;
const gatewayWave = d=>role==="host" && d?.source==="local";
const display=value=>value??"—";
const when=ms=>ms?new Date(ms).toLocaleString():"—";

function updatePageContext() {
  const d = device();
  const scope = JSON.stringify([state.snapshot.instance_id, watchSession(), d?.active_index, d?.build_id, d?.online]);
  if (scope === pageScope) return;
  pageScope = scope;
  $("log-preview").textContent = d?.online ? "正在读取日志…" : "等待设备连接…";
  logs.sync();
  vofaStatus = null;
  if (gatewayWave(d)) void loadVofa();
  refreshPage();
}

function refreshPage() {
  archive.reset();
  flash.reset();
  renderWatch();
  if(page==="logs")logs.sync();
  if(page==="live")void previewLogs();
  if(page==="flash") run(flash.load);
  if (page === "records") archive.restore();
}

$("refresh-history").onclick=() => refreshPage();
let previewPending=false;
async function previewLogs(){
  const d=device(),scope=pageScope,output=$("log-preview");
  if(!d?.online||document.hidden||page!=="live"||previewPending||output.hidden)return;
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
const flash=createFlashManager({$,api,button,element,run,device,cachedIndex,currentKeys,watchSession,
  readTab,saveTab,when,changeSource,writeAccess,mutate,active:()=>page==="flash",
  currentValue:key=>state.values.get(device()?.device_id)?.get(key),
  inspect:key=>{
    showPage("live");
    if (compactWatch.checked) compactWatch.click();
    const item=[...$("watch").querySelectorAll("output[data-key]")].find(x=>x.dataset.key===key)?.closest("article");
    if(!item)return;
    item.querySelector(".source-period")?.focus({preventScroll:true});
    item.scrollIntoView({block:"center"});
  }
});
const scope = createScope({
  $, state, device, palette, valuesFor, accept, onConnection: () => drive.update(),
});
const drive = createDrivePanel({
  device,
  instance: () => state.snapshot?.instance_id,
  workspaceRevision: () => state.snapshot?.revision,
  connected: () => scope.connected,
});
const navigation = createNavigation({
  readTab, saveTab,
  activate(name, previous) {
    if (previous !== name) {
      closeEdit("group");
      watchPanel.cancelConfirmations();
    }
    page = name;
    drive.activate(name === "drive");
    if (state.snapshot) refreshPage();
  },
});
function showPage(name) { navigation.open(name); }
const archive = createHistoryBrowser({
  $, api, button, element, run, device, state, scope: () => pageScope, pairedToken, palette,
  readTab, saveTab, when, display, refreshPage, showPage, notice,
});

const recorder = createRecordingControls({
  ui, workspace, devices, archive, display, role: () => role,
  currentScope: () => pageScope, inArchive: () => page === "records", refreshPage,
});
navigation.start();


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
$("flash-access").onclick=()=>run(toggleWriteAccess);
$("watch-access").onclick=()=>run(toggleWriteAccess);


setInterval(() => {
  if (document.hidden) return;
  if (page === "flash") flash.tick();
  if (page === "live") watchPanel.tick();
}, 100);
setInterval(() => {
  if (device()?.online && temporaryWatch.has(watchSession())) void run(() => mutate("watch_renew"));
}, 5000);

run(async () => {
  const status = await api("health");
  role = status.mode;
  $("title").textContent = role === "edge" ? "车端网关 · Edge" : "本机工作台 · Host";
  $("title").title = location.host;
  $("network").hidden = role === "edge";
  accept(await api("workspace"));
  state.indexesLoaded = true;
  scope.subscribe();
  await refreshIndexes();
});
