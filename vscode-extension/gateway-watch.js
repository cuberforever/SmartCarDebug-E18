const vscode = require("vscode");
const { readFile } = require("node:fs/promises");
const {createHostRuntime, supportsTriggers} = require("./host-runtime");
const {GatewayAnnotations} = require("./gateway-annotations");
const {AnnotationAI} = require("./annotation-ai");
const {registerGatewayCommands} = require("./gateway-commands");
const {BuildImport} = require("./build-import");
const {statusBarState, transportLabel} = require("./device-labels");
const {sourcePath} = require("./source-paths");
const {registeredDevice, LOGICAL_ARCH} = require("./index-locations");
const path = require("node:path");
const { createHash, randomUUID } = require("node:crypto");

const { Dashboard } = require("./dashboard");
const api = require("./gateway-api");
const CLIENT = randomUUID();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const MAX_PERIOD_MS = 65535;
const chooseFile = "全部源码文件";
const runtime = createHostRuntime(vscode);
const {request, ready, endpoint, gatewayPython} = runtime;

function uartBaud(value) {
  const digits = String(value ?? "").trim();
  const baud = Number(digits);
  if (!/^[0-9]+$/.test(digits) || !Number.isInteger(baud) || baud < 1200 || baud > 4000000)
    throw new Error("请输入与 MCU 一致的波特率，范围为 1200 到 4000000 的整数。");
  return baud;
}

function minimumPeriod(device) {
  return Number.isInteger(device?.min_period) && device.min_period >= 1 &&
    device.min_period <= MAX_PERIOD_MS ? device.min_period : 20;
}

function defaultPeriod(device) {
  const configured = vscode.workspace.getConfiguration("elfAddress").get("gatewayPeriodMs", 20);
  const valid = Number.isInteger(configured) && configured >= 1 && configured <= MAX_PERIOD_MS;
  return Math.max(minimumPeriod(device), valid ? configured : 20);
}

class GatewayWatch {
  constructor(context, variableAtCursor, onIndex, onLenses) {
    this.variableAtCursor = variableAtCursor;
    this.onIndex = onIndex;
    this.onLenses = onLenses;
    this.changed = new vscode.EventEmitter();
    this.latest = {};
    this.health = undefined;
    // Variable annotation cache (v1.0 optional capability).
    this.annotationAvailable = false;
    this.annotationBuildId = "";
    this.annotationIndexDigest = "";
    this.annotationError = null;
    this.annotationCache = null;
    this.temporaryWatch = new Map();
    this.lastRenew = 0;

    this.logs = require("./gateway-log").installLogs(context, ready, request, CLIENT, {
      toggleLog: (id, on, view) => this.view.logToggle(id, on, view),
    });
    this.mcp = require("./mcp-controls").install(context,this,endpoint,gatewayPython);
    this.annotationAI = new AnnotationAI(this, runtime, vscode);
    this.view = new Dashboard(context, this, request, onLenses);
    this.buildImport = new BuildImport(vscode, context, this, runtime);
    this.changed.event(() => this.view.update());
    this.statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 99);
    this.statusBar.name = "SmartCar 设备连接";
    this.statusBar.command = "rt1064Agent.gateway.portMenu";
    this.updateStatus();
    context.subscriptions.push(this.changed, this.view, this.statusBar);
    registerGatewayCommands(vscode, context, this, runtime);
    this.statusBar.show();
    const timer = setInterval(() => {
      if (this.view.visible || (this.temporaryWatch.has(this.temporaryKey(this.selected())) &&
          Date.now() - this.lastRenew > 5000)) void this.refresh();
    }, 250);
    const statusTimer = setInterval(() => { if (!this.view.visible) void this.refresh(true); }, 3000);
    context.subscriptions.push({ dispose: () => { clearInterval(timer); clearInterval(statusTimer); void this.releaseTemporary(this.snapshot); } });
    void this.refresh(!this.view.visible);
  }

  selected(snapshot = this.snapshot) {
    return snapshot?.devices.find((device) => device.device_id === snapshot.selected);
  }

  temporaryKey(selected) {
    return selected ? `${selected.device_id}/${selected.session_id}` : "";
  }

  adoptSnapshot(snapshot) {
    // Mutations can return a workspace before the next /latest or index GET.
    // Never pair the old values or symbols with the new device, even briefly.
    const previous = this.selected();
    const selected = snapshot && this.selected(snapshot);
    if (!selected?.online || this.snapshot?.instance_id !== snapshot.instance_id ||
        this.temporaryKey(previous) !== this.temporaryKey(selected) ||
        previous?.active_index !== selected.active_index) {
      this.latest = {};
      this.lastRenew = 0;
    }
    if (this.index?.digest !== selected?.active_index) {
      this.index = undefined;
      this.byKey = undefined;
      this.cached = undefined;
    }
    this.snapshot = snapshot;
    this.buildImport?.observe();
  }

  schemeOptions(snapshot = this.snapshot) {
    const d=this.selected(snapshot);
    const view=snapshot?.device_schemes?.[d?.device_id];
    if(view)return {...view,groups_revision:view.groups_revision??(d.source==="remote"?undefined:snapshot.groups_revision),names:view.names??[],active:view.active??null};
    return d && d.source!=="remote" ? {names:Object.keys(snapshot.schemes||{}),active:snapshot.active_scheme??null} : {names:[]};
  }


  updateStatus() {
    const state = statusBarState({device: this.selected(), health: this.health,
      connecting: this.connecting, error: this.connectionError});
    Object.assign(this.statusBar, state);
    const hasIndex = !!this.index && this.index.digest===this.selected()?.active_index;
    if (this.hasDeviceIndex !== hasIndex) {
      this.hasDeviceIndex = hasIndex;
      void vscode.commands?.executeCommand?.("setContext","smartcar.hasDeviceIndex",hasIndex);
    }
    const ai = !!this.health?.capabilities?.includes("annotation_ai");
    if (this.hasAnnotationAI !== ai) {
      this.hasAnnotationAI = ai;
      void vscode.commands?.executeCommand?.("setContext","smartcar.annotationAI",ai);
    }
    const drive = supportsTriggers(this.health);
    const registered = registeredDevice(this.selected(),this.index);
    if (this.registered !== registered) {
      this.registered = registered;
      void vscode.commands?.executeCommand?.("setContext","smartcar.registeredDevice",registered);
    }
    if (this.driveAvailable !== drive) {
      this.driveAvailable = drive;
      void vscode.commands?.executeCommand?.("setContext", "smartcar.triggers", drive);
    }
  }

  refresh(statusOnly = false) {
    // A visible view must not inherit the background refresh's omission of
    // /latest. Coalesce concurrent full refreshes, queue at most one upgrade.
    if (this.refreshing) {
      if (statusOnly || !this.statusOnly) return this.refreshing;
      return this.refreshing.then(() => this.refresh(false));
    }
    this.statusOnly = statusOnly;
    this.refreshing = this.refreshState(statusOnly).finally(() => { this.refreshing = undefined; });
    return this.refreshing;
  }

  async refreshState(statusOnly) {
    const epoch = this.workspaceEpoch;
    try {
      const [snapshot, latest, health] = await Promise.all([
        request("workspace"), statusOnly ? undefined : request("latest").catch(()=>({})), runtime.checkHost(),
      ]);
      if (!health) throw new Error("本机网关未启动，请连接设备或打开网页工作台。");
      const selected = this.selected(snapshot);
      let index = this.index;
      if (selected?.active_index && selected.active_index !== index?.digest) {
        index = await request(`indexes/${encodeURIComponent(selected.active_index)}`).catch(() => undefined);
        if (index?.digest !== selected.active_index) index = undefined;
      } else if (!selected?.active_index) {
        index = undefined;
      }
      if (epoch !== this.workspaceEpoch) return;
      this.health = health;
      this.connectionError = selected?.active_index && !index ? "设备已绑定索引，但读取失败，请检查网关。" : "";
      if (index && this.index !== index && this.onIndex) {
        void this.onIndex(index).catch(error => vscode.window.showErrorMessage(error.message));
      }
      this.index = index;
      if(this.snapshot && this.snapshot.selected!==snapshot.selected)void this.releaseTemporary(this.snapshot);
      const live = new Set(snapshot.devices.filter(d => d.online).map(d => this.temporaryKey(d)));
      for (const k of this.temporaryWatch.keys()) if (!live.has(k)) this.temporaryWatch.delete(k);
      this.adoptSnapshot(snapshot);
      for(const d of snapshot.devices){
        const manual=snapshot.device_schemes?.[d.device_id]?.manual_watch;
        if(!d.online||!manual)continue;
        const key=this.temporaryKey(d);
        if(Object.keys(manual).length)this.temporaryWatch.set(key,{...manual});
        else this.temporaryWatch.delete(key);
      }
      if (latest && selected?.online) {
        this.latest = latest[selected?.device_id]?.session_id === selected?.session_id ?
          latest[selected?.device_id]?.values || {} : {};
      }
      if (selected?.online && this.temporaryWatch.has(this.temporaryKey(selected)) && Date.now() - this.lastRenew > 5000) {
        this.lastRenew = Date.now();
        await this.change("watch_renew", {}, this.snapshot, false).catch(() => {});
      }
    } catch (error) {
      if (epoch !== this.workspaceEpoch) return;
      this.connectionError = error.cause?.code === "ECONNREFUSED" ? "" : error.message;
      this.adoptSnapshot(undefined);
      this.health = undefined;
    } finally {
      this.updateStatus();
      this.syncAnnotationState();
      this.changed.fire();
    }
  }

  rows() {
    const selected = this.selected();
    if (!selected?.active_index || selected.active_index !== this.index?.digest) return [];
    const temporary = this.temporaryWatch.get(this.temporaryKey(selected)) || {};
    const plans=this.schemeOptions();
    const grouped={};
    for(const g of plans.groups||[]){
      if(g.enabled===false)continue;
      for(const [key,ms] of Object.entries(g.variables||{}))
        grouped[key]=Math.min(ms,grouped[key]??Infinity);
    }
    const persistent = plans.active && Array.isArray(plans.groups) ? grouped : this.snapshot.watch?.[selected.device_id] || {};
    const plots = this.snapshot.plots?.[selected.device_id] || {};
    if (this.cached !== this.index) {
      this.cached = this.index;
      this.byKey = new Map((this.index?.variables || []).map(v => [v.key, v]));
    }
    return Object.keys({...temporary, ...persistent, ...plots}).flatMap(key => {
      const v = this.byKey?.get(key);
      if (!v) return [];
      const period = Math.min(...[persistent[key], temporary[key], plots[key]].filter(Number.isInteger));
      return [{...v, period, temporary: temporary[key], persistent: persistent[key], plot: plots[key]}];
    });
  }

  async removeTemporary(key,captured=this.snapshot) {
    await this.changeWatch(key,null,true,undefined,captured);
    this.view.selection?.forget(key);
    this.changed.fire();
  }

  // Kept on the watch facade for editor integrations and the Webview.
  get annotations() { return this._annotations ??= new GatewayAnnotations(this, request); }
  annotationContext() { return this.annotations.annotationContext(); }
  annotationTarget(key) { return this.annotations.annotationTarget(key); }
  annotationSummary(key) { return this.annotations.annotationSummary(key); }
  _rememberAnnotation(context, record) { return this.annotations._rememberAnnotation(context, record); }
  syncAnnotationState() { return this.annotations.syncAnnotationState(); }
  refreshAnnotations() { return this.annotations.refreshAnnotations(); }
  openAnnotation(target) { return this.annotations.openAnnotation(target); }
  getAnnotation(target) { return this.annotations.getAnnotation(target); }
  saveAnnotation(target, body) { return this.annotations.saveAnnotation(target, body); }
  deleteAnnotation(target, revision) { return this.annotations.deleteAnnotation(target, revision); }
  getAnnotationRevisions(target) { return this.annotations.getAnnotationRevisions(target); }
  restoreAnnotation(target, body) { return this.annotations.restoreAnnotation(target, body); }

  currentValue(varKey) {
    if (typeof varKey !== "string" || !varKey || !this.annotationContext()) return undefined;
    return Object.hasOwn(this.latest || {}, varKey) ? this.latest[varKey] : undefined;
  }

  async refreshAnnotationsCommand() {
    await ready();
    const result = await this.refreshAnnotations();
    if (result && result.available === false) {
      vscode.window.showInformationMessage("当前网关未启用变量标注能力。");
    } else {
      vscode.window.setStatusBarMessage(`变量标注已刷新 · ${result.total} 条`, 3000);
    }
    return result;
  }

  async change(action, fields = {}, captured = this.snapshot, refresh = true) {
    if (!captured) throw new Error("Host 工作区尚未连接。");
    let result;
    try {
      if(action==="watch_temporary"||action==="watch_renew")fields={...fields,shared:true};
      const body=api.envelope(captured, CLIENT, action, fields);
      result=await request("workspace",{method:"POST",body});
    } catch(error) {
      if(error.conflict || error.status===404){
        const epoch=this.workspaceEpoch=(this.workspaceEpoch || 0) + 1;
        if(this.selected(captured)?.source==="remote")await delay(400);
        const fresh=await request("workspace").catch(()=>undefined);
        if (epoch===this.workspaceEpoch) {
          this.adoptSnapshot(fresh);
          this.changed.fire();
        }
      }
      throw error;
    }
    if (result.type === "snapshot"){
      this.workspaceEpoch = (this.workspaceEpoch || 0) + 1;
      if(captured.selected!==result.selected)void this.releaseTemporary(captured);
      this.adoptSnapshot(result);
    }
    const selected=this.selected();
    if (result.type === "temporary_watch" && selected?.online &&
        this.temporaryKey(this.selected(captured))===this.temporaryKey(selected) &&
        this.selected(captured)?.active_index===selected.active_index &&
        (!result.device_id || result.device_id===selected.device_id) &&
        (!result.session_id || result.session_id===selected.session_id)) {
      const key = this.temporaryKey(this.selected(captured));
      if (Object.keys(result.entries).length) this.temporaryWatch.set(key, result.entries);
      else this.temporaryWatch.delete(key);
    }
    if (refresh) {
      if (this.refreshing) await this.refreshing;
      await this.refresh();
    }
    return result;
  }

  async releaseTemporary(snap) {
    const id=this.temporaryKey(this.selected(snap));
    const entries=this.temporaryWatch.get(id);
    if(!entries)return;
    this.temporaryWatch.delete(id);
    if(snap?.device_schemes?.[snap.selected]?.manual_watch)return;
    for(const key of Object.keys(entries)){
      // Do not merge late replies into the new device's lease.
      const body=api.envelope(snap,CLIENT,"watch_temporary",{key,period:null});
      await request("workspace",{method:"POST",body}).catch(()=>{}); // TTL covers shutdown.
    }
  }

  recordingIssue(d,state) {
    return api.recordingIssue(d,state,this.recordings?.get(d?.device_id),CLIENT);
  }

  async record(start, recordingId) {
    const previous=this.selected();
    this.recordings??=new Map();
    try {
      for(let attempt=0;;attempt++){
        const snap=await request("workspace");
        const d=api.device(snap);
        if(!api.canRecord(this.health,d))throw new Error("录制仅限 Edge 或远端设备");
        const live=api.device({devices:await request("devices")},d.device_id);
        if(!previous||[previous,live].some(x=>this.temporaryKey(x)!==this.temporaryKey(d) ||
           x.active_index!==d.active_index || x.build_id!==d.build_id || x.source!==d.source))
          throw api.failure(409,"录制目标或 MCU 会话已切换");
        if(!d.session_id||!d.active_index||!d.build_id||!d.online||!live.online||
           (d.source==="remote"&&(d.transport!=="remote"||live.transport!=="remote")))
          throw new Error("请先连接设备并绑定索引");
        const state=snap.recording;
        if(state?.active!==!start || (!start && recordingId!==state.session_id))
          throw api.failure(409,"录制状态或会话已变化");
        const issue=this.recordingIssue(d,state);
        if(issue)throw api.failure(409,issue);
        const body=api.envelope(snap,CLIENT,start?"record_start":"record_stop");
        let result;
        try {
          result=await request("workspace",{method:"POST",body});
        } catch(error) {
          // Retry only an explicit rejection, after rebuilding and rechecking everything.
          if(error.status!==409||attempt!==0)throw error;
          await delay(300);
          continue;
        }
        if(start){
          this.recordings.set(d.device_id,api.recordingClaim(body,state.session_id,result));
        }else{
          if(result.active!==false||result.session_id!==recordingId||
             (result.device_id!=null&&result.device_id!==d.device_id))
            throw new Error("停止响应未确认同一录制会话，请刷新核对");
          this.recordings.delete(d.device_id);
        }
        return result;
      }
    } finally {await this.refresh();}
  }

  async connect() {
    const health = await ready();
    let choice;
    do {
      const ports = await request("ports");
      const order = (port) => port.vid === 0x1fc9 && port.pid === 0x0094 ? 0 : port.vid ? 1 : 2;
      const items = ports.sort((a, b) => order(a) - order(b)).map((port) => ({label: port.name, port,
        detail: order(port) === 0 ? `${port.port} · E18 USB CDC` : port.port}));
      choice = await vscode.window.showQuickPick([...items, {label: "重新扫描串口", refresh: true}],
        {placeHolder: items.length ? "选择由网关独占的本地串口" : "未发现串口，可接线后重新扫描"});
    } while (choice?.refresh);
    if (!choice?.port) return;
    const port = choice.port;
    const supportsUart = Array.isArray(health.capabilities) && health.capabilities.includes("uart");
    if (!supportsUart) return this.openPort(port, health);
    const mode = await vscode.window.showQuickPick([
      {label:"USB CDC",description:"默认",detail:"兼容旧版裸 v2，不按串口波特率限速",transport:"usb_cdc"},
      {label:"UART · 8N1",description:"需 CRC 固件",detail:"UART 或 USB 转串口，需匹配带 CRC-16/CCITT-FALSE 的 MCU 固件",transport:"uart"},
    ], {placeHolder:port.port + " · 选择连接方式"});
    if (!mode) return;
    let baud;
    if (mode.transport === "uart") {
      const entered = await vscode.window.showInputBox({
        title:port.port + " · UART 8N1", prompt:"波特率须与带 CRC 的 MCU 固件一致（1200 到 4000000）。旧版裸 v2 请选 USB CDC。",
        value:"115200", ignoreFocusOut:true, validateInput:value=>{
          try { uartBaud(value); } catch (error) { return error.message; }
        },
      });
      if (entered == null) return;
      baud = uartBaud(entered);
    }
    await this.openPort(port, health, mode.transport, baud);
  }

  async openPort(port, health, transport = "usb_cdc", baud) {
    if (!port?.stable_id || !port.port) throw new Error("请重新扫描并选择串口。");
    if (transport !== "uart" && transport !== "usb_cdc")
      throw new Error("本机串口只支持 USB CDC 和 UART。");
    const current = await runtime.checkHost();
    if (!current || current.instance_id !== health?.instance_id)
      throw new Error("本机网关已变化，请重新扫描串口。");
    const supportsUart = Array.isArray(current.capabilities) && current.capabilities.includes("uart");
    if (transport === "uart" && !supportsUart) throw new Error("当前网关不支持 UART，请先更新网关。");
    const body = {stable_id:port.stable_id, port:port.port};
    if (supportsUart) body.transport = transport;
    if (transport === "uart") body.baud = uartBaud(baud);
    const result = await request("connect", {method:"POST", body});
    this.workspaceEpoch = (this.workspaceEpoch || 0) + 1;
    this.adoptSnapshot(result);
    if (result.connected_device) await this.change("select", { device_id: result.connected_device }, result);
    else await this.refresh();
  }

  async reconnect(device) {
    const snap=await request("workspace");
    const target=api.device(snap,device.device_id);
    if(target.session_id!==device.session_id)throw api.failure(409,"会话已切换");
    try {
      const result=await request("devices/"+encodeURIComponent(target.device_id)+"/reconnect",
        {method:"POST",body:{session_id:target.session_id}});
      const info=result.managed||result;
      this.recovery={device:target.device_id,state:result.state??info.state,paused:result.paused??info.paused,
        retry:result.retry_at??info.retry_at,error:result.last_error||info.last_error};
      return result;
    } finally {await this.refresh();}
  }

  async deviceAction(device = this.selected()) {
    if (this.connecting) return;
    if (!device || device.online) return this.portMenu();
    this.connecting = true;
    this.updateStatus();
    this.changed.fire();
    try {
      const health = await ready();
      const now = await request("workspace");
      const unit = now.devices.find(item => item.device_id === device.device_id);
      if(unit && !unit.online && (unit.source==="remote" || unit.transport==="local_socket" || this.health?.capabilities?.includes("reconnect"))){
        if(now.selected!==unit.device_id)await this.change("select",{device_id:unit.device_id},now);
        return this.reconnect(unit);
      }
      if (!unit && device.transport === "local_socket") {
        throw new Error("未找到本机程序，请检查网关的 Socket 配置和程序运行状态。");
      }
      if (unit?.online || device.source === "remote") {
        if (!unit) return this.joinEdge();
        if (now.selected !== unit.device_id) await this.change("select", {device_id: unit.device_id}, now);
        return await this.refresh();
      }
      if ((unit || device).transport === "spi")
        throw new Error("请在车端 Linux 的 TOML 中配置 SPI，并通过远程连接重新加入车端。");
      // Match the gateway's digest(canonical(stable_id)), never a display name or COM number.
      const ports = (await request("ports")).filter(port => port.stable_id &&
        "serial-" + createHash("sha256").update(JSON.stringify(port.stable_id)).digest("hex").slice(0,16) === device.device_id);
      if (ports.length !== 1 || (!ports[0].serial_number && !ports[0].location)) {
        vscode.window.setStatusBarMessage("不能唯一识别原设备，请重新选择串口", 5000);
        return await this.connect();
      }
      const previous = unit || device;
      if (previous.transport === "uart" && !previous.link_budget?.baud) return this.connect();
      await this.openPort(ports[0], health, previous.transport === "uart" ? "uart" : "usb_cdc",
        previous.link_budget?.baud);
      vscode.window.setStatusBarMessage("已重新连接 " + ports[0].port, 3500);
    } finally {
      this.connecting = false;
      this.updateStatus();
      this.changed.fire();
    }
  }

  async portMenu() {
    await ready();
    await this.refresh();
    const device = this.selected();
    const actions = [
      {label: "扫描并连接本地串口", description:"USB CDC / UART", run: () => this.connect()},
      ...(this.snapshot?.devices.length ? [{label: "切换网关设备", run: () => this.select()}] : []),
      {label: "加入远程车端", run: () => this.joinEdge()},
    ];
    const captured = this.snapshot;
    if (device?.online) actions.push({label: `断开 ${device.name}`, run: () => this.change("disconnect", {}, captured)});
    else if (device) actions.push({label: `重连 ${device.name}`, run: () => this.deviceAction(device)});
    const action = await vscode.window.showQuickPick(actions, {placeHolder: "管理本机设备和远程车端"});
    await action?.run();
  }

  async joinEdge() {
    await ready();
    const edges = await request("edges");
    const choice = await vscode.window.showQuickPick([{label: "加入新车端"}, ...edges.map((edge) => ({
      label: edge.alias, detail: edge.endpoint, edge,
    }))], {placeHolder: "选择已保存的远程车端或添加新车端"});
    if (!choice) return;
    const raw=choice.edge?.endpoint || await vscode.window.showInputBox({
      prompt:"车端网关地址 · 输入主机名、IP 或完整 URL",ignoreFocusOut:true});
    if(!raw?.trim())return;
    const url=new URL(raw.includes("://")?raw.trim():"https://"+raw.trim());
    if(!["https:","http:"].includes(url.protocol)||url.username||url.password||url.search||url.hash||url.pathname!=="/")
      throw new Error("请输入不含凭据或路径的车端地址");
    if(!url.port&&!raw.includes("://"))url.port="8765";
    const alias=await vscode.window.showInputBox({prompt:"别名（可选）· 留空显示 "+url.host,
      value:choice.edge?.alias===url.host?"":choice.edge?.alias||"",ignoreFocusOut:true});
    if(alias===undefined)return;
    const result=await request("edges",{method:"POST",body:{endpoint:url.origin,alias:alias.trim()||url.host}});
    this.workspaceEpoch = (this.workspaceEpoch || 0) + 1;
    this.adoptSnapshot(result);
    const deviceId=result.connected_device || result.connected_devices?.[0];
    if (deviceId && deviceId !== result.selected) await this.change("select", {device_id: deviceId});
    else await this.refresh();
    if (Array.isArray(result.connected_devices) && result.connected_devices.length > 1) {
      vscode.window.setStatusBarMessage("该车端有 " + result.connected_devices.length +
        " 台设备。可用“切换设备”选择 MCU 或 Linux 程序。", 7000);
    }
  }

  async select() {
    await ready();
    await this.refresh();
    if (!this.snapshot?.devices.length) return this.portMenu();
    const captured = this.snapshot;
    const choice = await vscode.window.showQuickPick(captured.devices.map((device) => ({
      label: device.name || device.device_id, description: transportLabel(device),
      detail: !device.online ? "离线 · 点击重连" : device.device_id === captured.selected ? "当前设备" : "在线 · 切换", device,
    })), { placeHolder: "选择网页与插件共享的当前设备" });
    if (choice?.device?.online) await this.change("select", { device_id: choice.device.device_id }, captured);
    else if (choice?.device) await this.deviceAction(choice.device);
  }

  async inspectArtifact(file) {
    const index = await vscode.window.withProgress({location:vscode.ProgressLocation.Notification,
      title:"离线解析 " + path.basename(file)}, () => runtime.inspectArtifact(file));
    await this.onIndex(index,file);
    return index;
  }

  async parseArtifact(file, bytes, quiet = false) {
    const parse = async () => request("indexes/elf", {
      method: "POST", body: bytes ?? await readFile(file), raw: true,
    });
    if (quiet) return parse();
    return vscode.window.withProgress({location: vscode.ProgressLocation.Notification,
      title: `网关解析 ${path.basename(file)}`}, parse);
  }

  async importArtifact(file) {
    await ready();
    await this.refresh();
    let captured = this.snapshot;
    if (!file) {
      const chosen = await vscode.window.showOpenDialog({ canSelectMany: false, filters: { "ELF/AXF": ["elf", "axf"] } });
      file = chosen?.[0]?.fsPath;
    }
    if (!file) return;
    const index = await this.parseArtifact(file);
    if (this.onIndex) await this.onIndex(index, file);
    let selected = this.selected(captured);
    if (!selected?.online || selected.build_id !== index.build_id)
      await this.buildImport?.remember(file, index);
    if (registeredDevice(selected,this.index)) {
      vscode.window.showInformationMessage("索引已导入供源码查询。Linux 车控程序自行注册变量，无需同步或绑定 ELF。");
      return index;
    }
    if (selected?.online && selected.source === "remote" && selected.session_id && selected.active_index !== index.digest) {
      const action = await vscode.window.showInformationMessage(
        `已解析 ${path.basename(file)}，找到 ${index.variables?.length ?? 0} 个变量字段。当前已连接车端「${selected.name}」，是否将索引同步到远端？`,
        { modal: true }, "同步到车端", "暂不同步",
      );
      if (action === "同步到车端") {
        await this.syncRemoteIndex(index, selected);
        await this.refresh();
        const latest = this.selected();
        if (this.temporaryKey(latest) !== this.temporaryKey(selected) || registeredDevice(latest,this.index)) {
          throw new Error("同步完成后设备会话已切换，已取消后续绑定。");
        }
        captured = this.snapshot;
        selected = latest;
        vscode.window.showInformationMessage(
          `索引已同步到 ${selected?.name || "车端"} · ${index.variables?.length ?? 0} 个变量字段`,
        );
      }
    }
    if (!selected?.online) return index;
    if (index.build_id !== selected.build_id) {
      vscode.window.showWarningMessage("索引已导入供源码查询。绑定设备需要当前固件对应的 ELF 或 AXF。");
      return index;
    }
    if (index.digest === selected.active_index) {
      await this.view.companion(file, index);
      return index;
    }
    const binding = selected.source === "remote"
      ? `将索引绑定到 ${selected.name}？如远端尚无该索引会先同步。`
      : `将索引绑定到 ${selected.name}？`;
    const choice = await vscode.window.showWarningMessage(
      binding, { modal: true }, "绑定");
    if (choice === "绑定") {
      await this.change("bind", { index: index.digest }, captured);
      await this.view.companion(file, index);
    }
    return index;
  }

  async syncRemoteIndex(index, target, verify) {
    const result = await vscode.window.withProgress({
      location: vscode.ProgressLocation.Notification,
      title: `同步索引到 ${target.name || target.device_id}`,
    }, async () => {
      const body = JSON.stringify(index);
      const latest = await request("workspace");
      verify?.(latest);
      const current = this.selected(latest);
      if (registeredDevice(current,this.index) || !current?.online || current.source !== "remote" || !current.session_id ||
          current.device_id !== target.device_id || current.session_id !== target.session_id) {
        throw new Error("车端或设备会话已切换，已取消同步");
      }
      const query = new URLSearchParams({ device_id: current.device_id, session_id: current.session_id });
      return request(`indexes/edge/import?${query}`, {method: "POST", body, raw: true});
    });
    if (!result || result.digest !== index.digest) {
      throw new Error("车端返回的索引与本地解析结果不一致");
    }
    return result;
  }

  async bindIndex() {
    await ready();
    await this.refresh();
    const captured = this.snapshot;
    const selected = this.selected(captured);
    if (registeredDevice(selected,this.index)) throw new Error("Linux 车控程序会自动注册变量，不支持绑定 ELF 索引。");
    if (!selected?.online || !selected.build_id) throw new Error("请先连接带构建标识的设备。");
    const indexes = (await request("indexes")).filter(index => index.arch !== LOGICAL_ARCH && index.build_id === selected.build_id);
    if (!indexes.length) throw new Error("尚无匹配索引，请先导入当前固件的 ELF 或 AXF。");
    const choice = await vscode.window.showQuickPick(indexes.map((index) => ({
      label: `${index.source} · ${index.build_id.slice(0, 8)}`, description: index.digest.slice(0, 8), index,
    })), {placeHolder: `为 ${selected.name} 绑定已导入的匹配索引`});
    if (choice) await this.change("bind", {index: choice.index.digest}, captured);
  }

  async chooseWatch() {
    await ready();
    await this.refresh();
    const captured = this.snapshot;
    const device = this.selected(captured);
    if (!device?.online || !this.index || this.index.digest !== device.active_index) {
      throw new Error(registeredDevice(device) ? "等待 Linux 车控程序连接并注册变量。" : "请先连接设备并绑定匹配的固件索引。");
    }
    const variables = this.index.variables.filter((item) => item.readable);
    const files = [...new Set(variables.map((item) => item.file).filter(Boolean))].sort((a, b) => a.localeCompare(b));
    const file = files.length > 1 ? await vscode.window.showQuickPick([chooseFile, ...files],
      {placeHolder: "按源码文件筛选变量"}) : chooseFile;
    if (file === undefined) return;
    const items = variables.filter((item) => file === chooseFile || item.file === file).map((item) => {
      const annotation = this.annotationSummary(item.key);
      const tags = annotation && Array.isArray(annotation.tags)
        ? annotation.tags.filter((tag) => typeof tag === "string" && tag).map((tag) => `#${tag}`).join(" ") : "";
      if (!annotation) return {label: item.name, description: item.type_name, detail: item.file, key: item.key};
      return {
        label: annotation.display_name || item.name,
        description: [annotation.display_name && annotation.display_name !== item.name ? item.name : "", annotation.unit ? `单位 ${annotation.unit}` : "", item.type_name]
          .filter(Boolean).join(" · "),
        detail: [item.file, tags].filter(Boolean).join(" · "),
        key: item.key,
      };
    });
    const chosen = await vscode.window.showQuickPick(items, {
      matchOnDetail: true, matchOnDescription: true,
      placeHolder: "从活动索引选择变量（可搜索中文名、标签或文件）",
    });
    if (!chosen) return;
    if (this.temporaryKey(this.selected()) !== this.temporaryKey(device) || this.selected()?.active_index !== device.active_index) {
      throw new Error("设备或活动索引已切换，请重新选择变量。");
    }
    await this.fromEditor("watch", variables.find(v => v.key === chosen.key), device);
  }

  togglePlot(row) {
    const device = this.selected();
    return this.change("plot", {key: row.key, period: this.snapshot?.plots[device?.device_id]?.[row.key] ? null : row.period});
  }

  async vofaCommand(action,target,keys=[],selection={}) {
    if(!api.localWave(this.health,target))throw new Error("波形选择与启停仅限 Host 本机设备");
    const snap=await request("workspace");
    const current=api.device(snap);
    if(this.temporaryKey(current)!==this.temporaryKey(target)||!api.localWave(this.health,current)||
       current.active_index!==target.active_index)throw api.failure(409,"设备或索引已变化");
    const body={action};
    if(action!=="stop"){
      if(!current.online||!current.session_id||!current.active_index||this.index?.digest!==current.active_index)
        throw new Error("请连接设备并绑定匹配索引");
      const available=new Set(this.index.variables.map(x=>x.key));
      if(!keys.length||keys.length>32||keys.some(k=>!available.has(k)))throw new Error("请选择 1–32 个当前索引中的变量");
      const port=selection.port??vscode.workspace.getConfiguration("elfAddress").get("vofaWavePort",9871);
      Object.assign(body,{device_id:current.device_id,session_id:current.session_id,index:current.active_index,
        keys,port,period_ms:selection.period_ms??defaultPeriod(current)});
    }
    const result=await request("vofa",{method:"POST",body});
    const status=await request("vofa");
    if(action==="stop"?status.active!==false:JSON.stringify(status.selection?.wave?.keys)!==JSON.stringify(keys)||
       (action==="start"&&(!status.active||status.device_id!==current.device_id)))throw new Error("VOFA+ 状态未确认，请刷新");
    this.vofaActive=status.active;
    this.view.lastAux=0;
    return result;
  }

  async configureVofa() {
    await ready();
    await this.refresh();
    const target=this.selected();
    if(!api.localWave(this.health,target))throw new Error("波形转发仅限 Host 本机设备");
    const active = await request("vofa");
    if (active.active) {
      const stop = await vscode.window.showQuickPick(["停止转发"],
        {placeHolder: `正在发送 UDP ${active.port} · ${active.channels.join("、")}`});
      if (stop) {
        await this.vofaCommand("stop",target);
      }
      return;
    }
    const candidates = this.rows().filter((row) => row.key);
    if (!target?.online || !candidates.length) throw new Error("请先选定设备并添加 Watch 或波形采样项。");
    const channels = await vscode.window.showQuickPick(candidates.map((row) => ({label: row.name, key: row.key,
      picked: active.selection?.wave?.keys?.includes(row.key)??!!this.snapshot.plots?.[target.device_id]?.[row.key], description: `${row.period} ms`})),
    {canPickMany: true, placeHolder: "选择转发给 VOFA+ 的通道"});
    if (!channels?.length) return;
    const started=await this.vofaCommand("start",target,channels.map(row=>row.key),active.selection?.wave);
    vscode.window.showInformationMessage(`VOFA+ JustFloat 已转发至 UDP ${started.port}。通道顺序 ${started.channels.join("、")}`);
  }

  changeWatch(key, period, temporary, scheme, captured = this.snapshot) {
    const plans=this.schemeOptions(captured);
    if(!temporary&&plans.active&&Array.isArray(plans.groups))throw new Error("请在方案管理中选择要编辑的订阅组");
    return this.change(temporary ? "watch_temporary" : "watch", {key, period, scheme}, captured);
  }

  async fromEditor(action, variable, expectedDevice) {
    await ready();
    await this.refresh(true);
    const captured = this.snapshot;
    const device = this.selected(captured);
    const index = this.index;
    if (!device?.online) throw new Error("请先在 SmartCar 中连接并选择设备。");
    if (expectedDevice && (this.temporaryKey(device) !== this.temporaryKey(expectedDevice) ||
        device.active_index !== expectedDevice.active_index)) throw new Error("设备或活动索引已切换，请重新选择变量。");
    if (!index || index.digest !== device.active_index) throw new Error(registeredDevice(device) ?
      "正在等待车控程序注册变量，请检查设备连接。" : "当前设备未绑定固件索引。请先导入板上固件对应的 ELF/AXF。");
    variable ??= await this.variableAtCursor(index.variables);
    if (!variable) return;
    const file = sourcePath(variable.file);
    const matches = index.variables.filter((item) => {
      if (item.name !== variable.name) return false;
      const source = sourcePath(item.file);
      if (variable.key) {
        return item.key === variable.key && file === source && item.scope === variable.scope &&
          item.type_name === variable.type_name && Number(item.size) === Number(variable.size);
      }
      if (index.arch === LOGICAL_ARCH || variable.section === ".registered") return false;
      return Number(item.address) === Number(variable.address) && (file === source || file.endsWith(`/${source}`));
    });
    if (matches.length !== 1) throw new Error(`${variable.name} 与板上固件的索引不一致。请从网关 Watch 的活动索引选择。`);
    if (action !== "annotate" && action !== "generate" && !matches[0].readable) {
      throw new Error(`${variable.name} 没有可监看的标量地址。请选择具体成员。`);
    }
    const current = this.selected();
    if (current?.device_id !== device.device_id || current?.session_id !== device.session_id ||
        current?.active_index !== index.digest) throw new Error("当前设备或活动索引已切换，请重新选择变量。");
    if (action === "annotate" || action === "generate") {
      const target = {
        build_id: index.build_id || device.build_id || "",
        index_digest: index.digest,
        var_key: matches[0].key,
      };
      return action === "generate" ? this.annotationAI.run("single", target) : this.openAnnotation(target);
    }
    const period = defaultPeriod(device);
    if (action === "quick" || action === "watch") {
      const key = matches[0].key;
      const temporary = this.temporaryWatch.get(this.temporaryKey(device))?.[key];
      if (temporary != null && action === "quick") return this.removeTemporary(key,captured);
      if (temporary == null) await this.changeWatch(key,period,true,undefined,captured);
      return this.view.focus(key);
    }
    await this.change(action, { key: matches[0].key, period }, captured);
    if (action === "plot") vscode.window.showInformationMessage("已添加波形采样，可从网关 Watch 启动 VOFA+ 转发。");
  }

  async changePeriod(row) {
    const captured = this.snapshot;
    const selected = this.selected(captured);
    if (!selected?.online) throw new Error("请先连接要设置采样周期的设备。");
    const minimum = minimumPeriod(selected);
    const range = `${minimum}–${MAX_PERIOD_MS} ms`;
    const period = await vscode.window.showInputBox({
      prompt: `采样周期 · 协议 v${selected.protocol} · ${range}`,
      value: String(row.period),
      validateInput(value) {
        const number = Number(value);
        if (!/^\d+$/.test(value.trim()) || number < minimum || number > MAX_PERIOD_MS) {
          return `请输入 ${range} 范围内的整数。`;
        }
        return undefined;
      },
    });
    if (period === undefined) return;
    if (row.plotOnly) return this.change("plot", {key: row.key, period: Number(period)}, captured);
    await this.changeWatch(row.key, Number(period), row.temporary, row.scheme, captured);
  }

  async write(row, inline) {
    const captured = this.snapshot;
    const selected = this.selected(captured);
    if (!selected?.online || !selected.active_index) throw new Error("请连接设备并绑定固件索引。");
    const latest = (await request("latest"))[selected.device_id];
    const current = () => {
      const d = this.selected();
      return d?.online && d.device_id === selected.device_id && d.session_id === selected.session_id &&
        d.active_index === selected.active_index && captured.instance_id === this.snapshot?.instance_id;
    };
    if (!current() || latest?.session_id !== selected.session_id) {
      throw new Error("设备会话已切换，请重新确认。");
    }
    const old = latest.values?.[row.key];
    if (old === undefined || old === null) {
      throw new Error("尚无可确认的读数。收到首个有效样本后可调参。");
    }
    const value = inline ? inline.value : await vscode.window.showInputBox({prompt: row.name + " 当前值 " + old});
    if (value === undefined) return;
    if (typeof value !== "string" || !value.trim() || !row.writable) throw new Error("请输入可写变量的有效数值。");
    let persist = inline?.persist === true;
    if (!inline && selected.param_flash) {
      const option = await vscode.window.showQuickPick(["仅写 RAM", "同时保存到 Flash"]);
      if (!option) return;
      persist = option === "同时保存到 Flash";
    }
    if (persist && !selected.param_flash) throw new Error("设备未启用参数 Flash。");
    const prompt=selected.name+" · "+row.name+" = "+value+(persist?"，读回后保存到车端 Flash？":"，确认写入 RAM？");
    if(await vscode.window.showWarningMessage(prompt,{modal:true},"写入")!=="写入")return;
    if (!current()) throw new Error("设备会话或固件索引已切换，请重新确认。");
    const version = selected.writes?.[row.key]?.version || 0;
    if ((inline && inline.version !== version) || (this.selected().writes?.[row.key]?.version||0)!==version) throw new Error("变量已被修改，请重新确认。");
    let control;
    try {
      if (selected.source==="remote" || selected.transport==="remote" || this.health?.mode==="edge" || persist) {
        control=(await this.change("control",{},captured)).control_id;
        if(!control)throw new Error("未取得控制权，已取消写入");
      }
      if (!current()) {
        throw new Error("设备会话或固件索引已切换，请重新确认。");
      }
      const result = await this.change("write", {key: row.key, index: selected.active_index, value, persist,
        control_id: control, write_version: selected.writes?.[row.key]?.version || 0});
      if (result.state === "verified" && (!persist || result.flash === "saved")) {
        if (persist) this.view.flash?.observeSave(row.key,result);
        if (result.flash_record_error) vscode.window.showWarningMessage("Flash 账本未更新 · "+result.flash_record_error);
        vscode.window.setStatusBarMessage(`已读回 ${result.value}${persist ? "，已保存到车端 Flash" : ""}`, 4000);
        return true;
      } else vscode.window.showWarningMessage(result.detail || "写入结果未知");
    } finally {
      if (control && this.temporaryKey(this.selected())===this.temporaryKey(selected)) {
        await this.change("release", {control_id: control}).catch(() => {});
      }
    }
  }
}

module.exports = { GatewayWatch };
