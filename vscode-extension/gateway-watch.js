const vscode = require("vscode");
const { execFile, spawn } = require("node:child_process");
const { access, readFile, readdir } = require("node:fs/promises");
const path = require("node:path");
const { createHash, randomUUID } = require("node:crypto");

const { Dashboard } = require("./dashboard");
const api = require("./gateway-api");
const CLIENT = randomUUID();
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const MAX_PERIOD_MS = 65535;
const chooseFile = "全部源码文件";
let starting;

function minimumPeriod(device) {
  return Number.isInteger(device?.min_period) && device.min_period >= 1 &&
    device.min_period <= MAX_PERIOD_MS ? device.min_period : 20;
}

function defaultPeriod(device) {
  const configured = vscode.workspace.getConfiguration("elfAddress").get("gatewayPeriodMs", 20);
  const valid = Number.isInteger(configured) && configured >= 1 && configured <= MAX_PERIOD_MS;
  return Math.max(minimumPeriod(device), valid ? configured : 20);
}

function sourcePath(file) {
  const normalized = file.replace(/\\/g, "/").replace(/^\.\//, "");
  return process.platform === "win32" ? normalized.toLowerCase() : normalized;
}

function endpoint() {
  const port = vscode.workspace.getConfiguration("elfAddress").get("gatewayPort", 8765);
  return `http://127.0.0.1:${port}`;
}

function gatewayConfig() {
  const configured = String(vscode.workspace.getConfiguration("elfAddress").get("gatewayConfig", "") || "").trim();
  if (!configured) return "";
  if (path.isAbsolute(configured)) return path.resolve(configured);
  const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
  return folder ? path.resolve(folder, configured) : path.resolve(configured);
}

function comparablePath(value) {
  if (!value) return "";
  const resolved = path.resolve(String(value)).replace(/\\/g, "/");
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

async function request(path, { method = "GET", body, raw = false } = {}) {
  const timeout = path.startsWith("indexes/elf") || path.startsWith("indexes/edge/") ? 30000
    : path === "edges" && method === "POST" ? 15000 : 4500;
  const response = await fetch(`${endpoint()}/api/v1/${path}`, {
    method, body: body && !raw ? JSON.stringify(body) : body,
    headers: body && !raw ? { "Content-Type": "application/json" } : {},
    signal: AbortSignal.timeout(timeout),
  });
  const result = await response.json().catch(()=>null);
  if (!response.ok) throw api.failure(response.status,result?.detail,result);
  if (result===null) throw new Error("网关未返回 JSON");
  return result;
}

async function checkHost() {
  const health = await request("health").catch(() => undefined);
  if (health && (health.service !== "smartcar-debug" || health.api_version !== 1 || health.mode !== "host" || health.mcu_handshake !== "v2-direct")) {
    throw new Error("请使用支持 v2 直握手的新版 Host，或为它选择空闲端口。");
  }
  const configured = gatewayConfig();
  if (health && configured && comparablePath(health.config_path) !== comparablePath(configured)) {
    const actual = health.config_path ? `（当前配置：${health.config_path}）` : "（当前 Host 未报告配置文件）";
    throw new Error(`端口 ${vscode.workspace.getConfiguration("elfAddress").get("gatewayPort", 8765)} 上已有另一个 Host ${actual}。请先停止它，或改用空闲端口/指向同一配置；插件不会结束其他进程。`);
  }
  return health;
}

async function gatewayPython(configured) {
  const candidates = [];
  if (configured && configured !== "python") candidates.push(configured);
  if (process.platform === "win32" && process.env.LOCALAPPDATA) {
    const folder = path.join(process.env.LOCALAPPDATA, "Programs", "Python");
    const entries = await readdir(folder, {withFileTypes: true}).catch(() => []);
    const installs = entries.filter((entry) => entry.isDirectory() && /^Python\d+$/.test(entry.name));
    installs.sort((a, b) => b.name.localeCompare(a.name, undefined, {numeric: true}));
    candidates.push(...installs.map((entry) => path.join(folder, entry.name, "python.exe")));
  }
  candidates.push("python", "python3");
  for (const candidate of new Set(candidates)) {
    const usable = await new Promise((resolve) => execFile(candidate, ["-c", "import smartcar_debug"],
      {windowsHide: true, timeout: 3000}, (error) => resolve(!error)));
    if (usable) return candidate;
  }
  throw new Error("找不到已安装 smartcar-debug 的 Python。请检查 elfAddress.agentPythonPath。");
}

async function launchHost() {
  const config = vscode.workspace.getConfiguration("elfAddress");
  const python = await gatewayPython(config.get("agentPythonPath", "python"));
  const port = config.get("gatewayPort", 8765);
  const configPath = gatewayConfig();
  if (configPath) {
    try {
      await access(configPath);
    } catch {
      throw new Error(`Host 配置文件不存在或不可读：${configPath}`);
    }
  }
  const args = ["-m", "smartcar_debug", "--mode", "host", "--no-browser", "--port", String(port)];
  if (configPath) args.push("--config", configPath);
  const child = spawn(python, args,
    { detached: true, windowsHide: true, stdio: "ignore" });
  let launchError;
  child.once("error", (error) => { launchError = error; });
  child.unref();
  for (let i = 0; i < 20; i++) {
    if (launchError) throw launchError;
    await delay(200);
    if (await checkHost()) return;
  }
  throw new Error("Host 未启动。请检查所选 Python 是否已安装 smartcar-debug，以及端口是否可用。");
}

async function ready() {
  if (await checkHost()) return;
  starting ??= launchHost().finally(() => { starting = undefined; });
  await starting;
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
      toggleLog: (id, on) => this.view.logToggle(id, on),
    });
    this.mcp = require("./mcp-controls").install(context,this,endpoint,gatewayPython);
    this.view = new Dashboard(context, this, request, onLenses);
    this.changed.event(() => this.view.update());
    this.statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 99);
    this.statusBar.name = "SmartCar 网关串口";
    this.statusBar.command = "rt1064Agent.gateway.portMenu";
    this.updateStatus();
    this.statusBar.show();
    const command = (name, fn) => vscode.commands.registerCommand(`rt1064Agent.gateway.${name}`, (...args) =>
      Promise.resolve().then(() => fn(...args)).catch((error) => vscode.window.showErrorMessage(error.message)));
    context.subscriptions.push(this.changed, this.view, this.statusBar,
      ...Object.keys(this.mcp.actions).map(name=>command(name,this.mcp.actions[name])),
      command("device", () => this.deviceAction()),
      command("quickWatch", (variable) => this.fromEditor("quick", variable)),
      command("quickLog", (file, line) => this.view.quickLog(file, line)),
      command("open", async () => {
        await ready();
        await vscode.env.openExternal(vscode.Uri.parse(endpoint()));
      }),
      command("connect", () => this.connect()),
      command("portMenu", () => this.portMenu()),
      command("disconnect", async () => {
        await ready();
        await this.refresh();
        if (this.selected()?.online) await this.change("disconnect");
      }),
      command("select", () => this.select()),
      command("joinEdge", () => this.joinEdge()),
      command("import", () => this.importArtifact()),
      command("bindIndex", () => this.bindIndex()),
      command("add", () => this.chooseWatch()),
      command("schemes", () => this.view.manage()),
      command("annotateAtCursor", () => this.fromEditor("annotate")),
      // CodeLens/sidebar pass a target; the command palette entry has no
      // arguments, so resolve the variable at the cursor in that case.
      command("annotate", (target) => target === undefined ? this.fromEditor("annotate") : this.openAnnotation(target)),
      command("refreshAnnotations", () => this.refreshAnnotationsCommand()),
      command("addAtCursor", () => this.fromEditor("watch")),
      command("plotAtCursor", () => this.fromEditor("plot")),
      command("plot", (row) => this.togglePlot(row)),
      command("vofa", () => this.configureVofa()),
      command("remove", (row) => row.plotOnly ? this.change("plot", {key: row.key, period: null}) :
        this.changeWatch(row.key, null, row.temporary, row.scheme)),
      command("period", (row) => this.changePeriod(row)),
      command("write", (row) => this.write(row)));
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

  schemeOptions(snapshot = this.snapshot) {
    const d=this.selected(snapshot);
    const view=snapshot?.device_schemes?.[d?.device_id];
    if(view)return {...view,groups_revision:view.groups_revision??(d.source==="remote"?undefined:snapshot.groups_revision),names:view.names??[],active:view.active??null};
    return d && d.source!=="remote" ? {names:Object.keys(snapshot.schemes||{}),active:snapshot.active_scheme??null} : {names:[]};
  }

  updateStatus() {
    const device = this.selected();
    const label = device?.name?.match(/\bCOM\d+\b/i)?.[0] || device?.name;
    this.statusBar.text = this.connecting ? "$(sync~spin) 正在连接" : device?.online ? `$(plug) ${label} · v${device.protocol}` : label ? `$(plug) ${label} · 离线` : "$(plug) 网关串口";
    const host = this.health;
    const hostDetail = host ?
      `Host ${String(host.instance_id || "").slice(0, 8)} · v${host.version || "?"} · ${host.tls ? "HTTPS" : "HTTP"} · ${host.remote_ca ? "远端 CA 已加载" : "未加载远端 CA"}${host.config_path ? `\n配置：${host.config_path}` : ""}` :
      "Host 状态未知";
    this.statusBar.tooltip = `${device?.online ? `${device.name}\n${device.active_index ? "索引已绑定" : "等待导入固件索引"}\n点击管理设备` : "点击通过网关选择本地串口或远程设备"}\n${hostDetail}`;
  }

  refresh(statusOnly = false) {
    this.refreshing ??= this.refreshState(statusOnly).finally(() => { this.refreshing = undefined; });
    return this.refreshing;
  }

  async refreshState(statusOnly) {
    try {
      const [snapshot, latest, health] = await Promise.all([
        request("workspace"), statusOnly ? undefined : request("latest").catch(()=>({})), request("health").catch(() => undefined),
      ]);
      this.health = health;
      const selected = this.selected(snapshot);
      if (selected?.active_index && selected.active_index !== this.index?.digest) {
        this.index = await request(`indexes/${selected.active_index}`).catch(()=>undefined);
        if (this.index && this.onIndex) void this.onIndex(this.index).catch((error) => vscode.window.showErrorMessage(error.message));
      } else if (!selected?.active_index) {
        this.index = undefined;
      }
      if (this.temporaryKey(this.selected()) !== this.temporaryKey(selected) || !selected?.online) this.latest = {};
      if(this.snapshot && this.snapshot.selected!==snapshot.selected)void this.releaseTemporary(this.snapshot);
      const live = new Set(snapshot.devices.filter(d => d.online).map(d => this.temporaryKey(d)));
      for (const k of this.temporaryWatch.keys()) if (!live.has(k)) this.temporaryWatch.delete(k);
      this.snapshot = snapshot;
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
    } catch {
      this.snapshot = undefined;
      this.latest = {};
      this.health = undefined;
    } finally {
      this.updateStatus();
      this.syncAnnotationState();
      this.changed.fire();
    }
  }

  rows() {
    const selected = this.selected();
    if (!selected) return [];
    const temporary = this.temporaryWatch.get(this.temporaryKey(selected)) || {};
    const plans=this.schemeOptions();
    const grouped={};
    for(const g of plans.groups||[]){
      if(g.enabled===false)continue;
      for(const [key,ms] of Object.entries(g.variables||{}))
        grouped[key]=Math.min(ms,grouped[key]??Infinity);
    }
    const persistent = grouped;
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

  // -- variable annotations (v1.0; optional gateway capability) ------------
  //
  // The cache is keyed by (build_id, index_digest) and is a read-only mirror
  // of the gateway SQLite annotations.  Reads are synchronous (no HTTP per
  // row); writes validate the target against the current firmware/index,
  // never set force automatically, and preserve HTTP conflicts as
  // {status, code, detail, existing}.

  annotationContext() {
    const selected = this.selected();
    const index = this.index;
    if (!selected || !index || typeof index.digest !== "string" || !index.digest) return null;
    if (selected.active_index !== index.digest) return null;
    const buildId = typeof index.build_id === "string" && index.build_id
      ? index.build_id : (typeof selected.build_id === "string" ? selected.build_id : "");
    if (!buildId) return null;
    return {build_id: buildId, index_digest: index.digest};
  }

  annotationTarget(varKey) {
    if (!this.annotationAvailable || typeof varKey !== "string" || !varKey) return null;
    const context = this.annotationContext();
    if (!context) return null;
    if (!Array.isArray(this.index?.variables) || !this.index.variables.some((item) => item.key === varKey)) return null;
    return {...context, var_key: varKey};
  }

  annotationSummary(varKey) {
    if (!this.annotationAvailable || typeof varKey !== "string" || !varKey) return null;
    const context = this.annotationContext();
    const cache = this._annotationCacheFor(context);
    if (!cache) return null;
    return cache.map.get(varKey) || null;
  }

  currentValue(varKey) {
    if (typeof varKey !== "string" || !varKey || !this.annotationContext()) return undefined;
    return Object.hasOwn(this.latest || {}, varKey) ? this.latest[varKey] : undefined;
  }

  _annotationCacheFor(context) {
    const cache = this.annotationCache;
    if (!context || !cache) return null;
    return cache.build_id === context.build_id && cache.index_digest === context.index_digest ? cache : null;
  }

  _rememberAnnotation(context, record) {
    const current = this.annotationContext();
    if (!current || current.build_id !== context.build_id || current.index_digest !== context.index_digest) return false;
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = {build_id: context.build_id, index_digest: context.index_digest, map: new Map(),
        loaded: false, attempted: false, loading: null, error: null};
      this.annotationCache = cache;
    }
    const previous = cache.map.get(record.var_key);
    cache.map.set(record.var_key, record);
    this.annotationBuildId = context.build_id;
    this.annotationIndexDigest = context.index_digest;
    this.annotationError = null;
    return JSON.stringify(previous) !== JSON.stringify(record);
  }

  _forgetAnnotation(context, varKey) {
    const cache = this._annotationCacheFor(context);
    return cache ? cache.map.delete(varKey) : false;
  }

  _notifyAnnotationsChanged() {
    this.changed.fire();
    if (typeof this.onLenses === "function") this.onLenses();
  }

  // Called from refreshState (and safe to call repeatedly): refreshes the
  // capability flag, invalidates the cache when the firmware/index changes,
  // and starts one background load per context.  Errors are kept in
  // annotationError and never turn existing annotations into "unannotated".
  syncAnnotationState() {
    const capabilities = this.health?.capabilities;
    this.annotationAvailable = Array.isArray(capabilities) && capabilities.includes("annotations");
    const context = this.annotationContext();
    this.annotationBuildId = context ? context.build_id : "";
    this.annotationIndexDigest = context ? context.index_digest : "";
    if (!this.annotationAvailable || !context) {
      this.annotationCache = null;
      this.annotationError = null;
      return;
    }
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = {build_id: context.build_id, index_digest: context.index_digest, map: new Map(),
        loaded: false, attempted: false, loading: null, error: null};
      this.annotationCache = cache;
      this.annotationError = null;
    }
    if (!cache.loaded && !cache.loading && !cache.attempted) {
      void this._fetchAnnotations(context).catch(() => {});
    }
  }

  async _fetchAllAnnotations(context) {
    const map = new Map();
    let offset = 0;
    for (let page = 0; page < 200; page += 1) {
      let data;
      try {
        data = await api.annotationList(request, context.build_id, {limit: 500, offset});
      } catch (error) {
        throw api.annotationTransportError(error);
      }
      if (!data || typeof data !== "object" || !Array.isArray(data.items)) {
        throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回格式异常");
      }
      for (const item of data.items) {
        const annotation = item && item.annotation;
        if (!annotation || typeof annotation !== "object" || typeof annotation.var_key !== "string" || !annotation.var_key) {
          throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回了无效的标注记录");
        }
        if (annotation.build_id && annotation.build_id !== context.build_id) {
          throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回了其他固件的标注");
        }
        map.set(annotation.var_key, annotation);
      }
      const more = data.has_more === true || (data.has_more !== false && Number.isInteger(data.total) &&
        offset + data.items.length < data.total);
      if (!more) return map;
      if (!data.items.length) {
        throw api.annotationFailure(0, "annotation_bad_response", "变量标注分页返回空页但仍声明 has_more");
      }
      offset += data.items.length;
    }
    throw api.annotationFailure(0, "annotation_bad_response", "变量标注分页结果过长，未能完整加载");
  }

  _fetchAnnotations(context) {
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = {build_id: context.build_id, index_digest: context.index_digest, map: new Map(),
        loaded: false, attempted: false, loading: null, error: null};
      this.annotationCache = cache;
    }
    if (cache.loading) return cache.loading;
    cache.attempted = true;
    const task = (async () => {
      try {
        const map = await this._fetchAllAnnotations(context);
        if (this._annotationCacheFor(context) !== cache) {
          return {available: true, build_id: context.build_id, index_digest: context.index_digest,
            total: map.size, stale: true};
        }
        cache.map = map;
        cache.loaded = true;
        cache.error = null;
        this.annotationError = null;
        this.annotationBuildId = context.build_id;
        this.annotationIndexDigest = context.index_digest;
        this._notifyAnnotationsChanged();
        return {available: true, build_id: context.build_id, index_digest: context.index_digest, total: map.size};
      } catch (error) {
        const normalized = api.annotationTransportError(error);
        cache.error = normalized;
        if (this._annotationCacheFor(context) === cache) this.annotationError = normalized;
        throw normalized;
      } finally {
        cache.loading = null;
      }
    })();
    cache.loading = task;
    return task;
  }

  async refreshAnnotations() {
    if (!this.annotationAvailable) return {available: false, build_id: "", index_digest: "", total: 0};
    let context = this.annotationContext();
    if (!context) {
      await this.refresh(true).catch(() => {});
      context = this.annotationContext();
    }
    if (!this.annotationAvailable) return {available: false, build_id: "", index_digest: "", total: 0};
    if (!context) {
      throw api.annotationFailure(409, "annotation_context_unavailable", "当前设备未绑定固件索引，无法刷新变量标注");
    }
    this.annotationBuildId = context.build_id;
    this.annotationIndexDigest = context.index_digest;
    return this._fetchAnnotations(context);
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

  _validateAnnotationTarget(target) {
    const parsed = api.annotationTarget(target);
    if (!this.annotationAvailable) {
      throw api.annotationFailure(404, "annotations_unavailable", "当前网关未启用变量标注能力，请升级网关后重试。");
    }
    const context = this.annotationContext();
    if (!context || parsed.build_id !== context.build_id || parsed.index_digest !== context.index_digest) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    if (!Array.isArray(this.index?.variables) || !this.index.variables.some((item) => item.key === parsed.var_key)) {
      throw api.annotationFailure(409, "target_mismatch", "目标变量已不在当前固件索引中，请重新加载。");
    }
    return {target: parsed, context};
  }

  async _validateAnnotationTargetForWrite(target) {
    const {target: parsed, context} = this._validateAnnotationTarget(target);
    let snapshot;
    try {
      snapshot = await request("workspace");
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    const device = this.selected(snapshot);
    if (!snapshot || snapshot.selected !== this.snapshot?.selected || !device ||
        device.active_index !== parsed.index_digest ||
        (device.build_id && device.build_id !== parsed.build_id)) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    const current = this.annotationContext();
    if (!current || current.build_id !== parsed.build_id || current.index_digest !== parsed.index_digest) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    return {target: parsed, context};
  }

  _annotationPayload(body, {requireExpected = false} = {}) {
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      throw api.annotationFailure(422, "invalid_argument", "标注请求体必须是对象");
    }
    const payload = {...body};
    // index_digest is client-side context validation only; build_id/var_key
    // come from the path.  None of them belong in the frozen HTTP body.
    delete payload.index_digest;
    delete payload.build_id;
    delete payload.var_key;
    if (requireExpected && !Object.hasOwn(payload, "expected_revision")) {
      throw api.annotationFailure(422, "invalid_argument", "保存标注需要 expected_revision（新建用 0）");
    }
    return payload;
  }

  async openAnnotation(target) {
    const parsed = api.annotationTarget(target);
    if (!this.annotationAvailable) {
      throw api.annotationFailure(404, "annotations_unavailable", "当前网关未启用变量标注能力，请升级网关后重试。");
    }
    const context = this.annotationContext();
    if (!context || parsed.build_id !== context.build_id || parsed.index_digest !== context.index_digest) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    if (!Array.isArray(this.index?.variables) || !this.index.variables.some((item) => item.key === parsed.var_key)) {
      throw api.annotationFailure(409, "target_mismatch", "目标变量已不在当前固件索引中，请重新加载。");
    }
    if (typeof this.view?.openAnnotation !== "function") {
      throw api.annotationFailure(0, "annotation_editor_unavailable", "变量标注编辑页尚未就绪，请更新前端面板后重试。");
    }
    await this.view.openAnnotation({...parsed});
    return parsed;
  }

  async getAnnotation(target) {
    const {target: parsed, context} = this._validateAnnotationTarget(target);
    let record;
    try {
      record = await api.annotationGet(request, parsed);
    } catch (error) {
      const normalized = api.annotationTransportError(error);
      // Only the annotation router's explicit "not annotated" 404 means
      // null.  Route-missing 404s, 403/503/500 and network errors are thrown.
      if (normalized.status === 404 && normalized.detail === "标注不存在") {
        this._forgetAnnotation(context, parsed.var_key);
        return null;
      }
      throw normalized;
    }
    if (!record || typeof record !== "object" || Array.isArray(record) ||
        record.var_key !== parsed.var_key || (record.build_id && record.build_id !== parsed.build_id) ||
        !Number.isInteger(record.revision)) {
      throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回的标注记录无效");
    }
    // Read paths update the cache silently: periodic refreshes must never
    // reset an editor's local draft.
    this._rememberAnnotation(context, record);
    return record;
  }

  async saveAnnotation(target, body) {
    const payload = this._annotationPayload(body, {requireExpected: true});
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let record;
    try {
      record = await api.annotationSave(request, parsed, payload);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    if (!record || typeof record !== "object" || Array.isArray(record) ||
        record.var_key !== parsed.var_key || (record.build_id && record.build_id !== parsed.build_id) ||
        !Number.isInteger(record.revision)) {
      throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回的标注记录无效");
    }
    this._rememberAnnotation(context, record);
    this._notifyAnnotationsChanged();
    return record;
  }

  async deleteAnnotation(target, expectedRevision) {
    if (expectedRevision === undefined) {
      throw api.annotationFailure(422, "invalid_argument", "删除标注需要 expectedRevision（当前修订号；无记录可用 0）");
    }
    if (expectedRevision !== null && (!Number.isInteger(expectedRevision) || expectedRevision < 0)) {
      throw api.annotationFailure(422, "invalid_argument", "expectedRevision 必须是非负整数或 null");
    }
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let result;
    try {
      result = await api.annotationDelete(request, parsed, expectedRevision);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    if (!result || typeof result !== "object" || Array.isArray(result) || typeof result.deleted !== "boolean") {
      throw api.annotationFailure(0, "annotation_bad_response", "删除标注接口返回格式异常");
    }
    this._forgetAnnotation(context, parsed.var_key);
    this._notifyAnnotationsChanged();
    return result;
  }

  async getAnnotationRevisions(target) {
    const {target: parsed} = this._validateAnnotationTarget(target);
    let data;
    try {
      data = await api.annotationRevisions(request, parsed);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    if (!data || typeof data !== "object" || !Array.isArray(data.items)) {
      throw api.annotationFailure(0, "annotation_bad_response", "变量标注修订接口返回格式异常");
    }
    // Return the revision list itself; entries are the server's
    // {revision, action, snapshot, actor, recorded_at} objects (newest first).
    return data.items;
  }

  async restoreAnnotation(target, body) {
    const payload = this._annotationPayload(body);
    if (!Object.hasOwn(payload, "revision")) {
      throw api.annotationFailure(422, "invalid_argument", "恢复标注需要 revision");
    }
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let record;
    try {
      record = await api.annotationRestore(request, parsed, payload);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    if (!record || typeof record !== "object" || Array.isArray(record) ||
        record.var_key !== parsed.var_key || (record.build_id && record.build_id !== parsed.build_id) ||
        !Number.isInteger(record.revision)) {
      throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回的标注记录无效");
    }
    this._rememberAnnotation(context, record);
    this._notifyAnnotationsChanged();
    return record;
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
        if(this.selected(captured)?.source==="remote")await delay(400);
        this.snapshot=await request("workspace").catch(()=>undefined);
        this.changed.fire();
      }
      throw error;
    }
    if (result.type === "snapshot"){
      if(captured.selected!==result.selected)void this.releaseTemporary(captured);
      this.snapshot = result;
    }
    if (result.type === "temporary_watch" && this.temporaryKey(this.selected(captured))===this.temporaryKey(this.selected())) {
      const key = this.temporaryKey(this.selected(captured));
      if (Object.keys(result.entries).length) this.temporaryWatch.set(key, result.entries);
      else this.temporaryWatch.delete(key);
    }
    if (refresh) await this.refresh();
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
    await ready();
    let choice;
    do {
      const ports = await request("ports");
      const order = (port) => port.vid === 0x1fc9 && port.pid === 0x0094 ? 0 : port.vid ? 1 : 2;
      const items = ports.sort((a, b) => order(a) - order(b)).map((port) => ({label: port.name, port,
        detail: order(port) === 0 ? `${port.port} · E18 USB CDC` : port.port}));
      choice = await vscode.window.showQuickPick([...items, {label: "重新扫描串口", refresh: true}],
        {placeHolder: items.length ? "选择由网关独占的本地串口" : "未发现串口，可接线后重新扫描"});
    } while (choice?.refresh);
    if (choice?.port) await this.openPort(choice.port);
  }

  async openPort(port) {
    const result = await request("connect", { method: "POST", body: port });
    this.snapshot = result;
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
      await ready();
      const now = await request("workspace");
      const unit = now.devices.find(item => item.device_id === device.device_id);
      if(unit && !unit.online && (unit.source==="remote" || this.health?.capabilities?.includes("reconnect"))){
        if(now.selected!==unit.device_id)await this.change("select",{device_id:unit.device_id},now);
        return this.reconnect(unit);
      }
      if (unit?.online || device.source === "remote") {
        if (!unit) return this.joinEdge();
        if (now.selected !== unit.device_id) await this.change("select", {device_id: unit.device_id}, now);
        return await this.refresh();
      }
      // Match the gateway's digest(canonical(stable_id)), never a display name or COM number.
      const ports = (await request("ports")).filter(port => port.stable_id &&
        "serial-" + createHash("sha256").update(JSON.stringify(port.stable_id)).digest("hex").slice(0,16) === device.device_id);
      if (ports.length !== 1 || (!ports[0].serial_number && !ports[0].location)) {
        vscode.window.setStatusBarMessage("不能唯一识别原设备，请重新选择串口", 5000);
        return await this.connect();
      }
      await this.openPort(ports[0]);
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
      {label: "扫描并连接本地串口", run: () => this.connect()},
      {label: "切换网关设备", run: () => this.select()},
      {label: "加入远程车端", run: () => this.joinEdge()},
    ];
    if (device?.online) actions.push({label: `断开 ${device.name}`, run: () => this.change("disconnect")});
    else if (device) actions.push({label: `重连 ${device.name}`, run: () => this.deviceAction(device)});
    const action = await vscode.window.showQuickPick(actions, {placeHolder: "SmartCar 网关串口"});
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
      prompt:"香橙派地址 · 输入 IP 或完整 URL",ignoreFocusOut:true});
    if(!raw?.trim())return;
    const url=new URL(raw.includes("://")?raw.trim():"https://"+raw.trim());
    if(!["https:","http:"].includes(url.protocol)||url.username||url.password||url.search||url.hash||url.pathname!=="/")
      throw new Error("请输入不含凭据或路径的香橙派地址");
    if(!url.port&&!raw.includes("://"))url.port="8765";
    const alias=await vscode.window.showInputBox({prompt:"别名（可选）· 留空显示 "+url.host,
      value:choice.edge?.alias===url.host?"":choice.edge?.alias||"",ignoreFocusOut:true});
    if(alias===undefined)return;
    this.snapshot=await request("edges",{method:"POST",body:{endpoint:url.origin,alias:alias.trim()||url.host}});
    const deviceId=this.snapshot.connected_device;
    if (deviceId) await this.change("select", {device_id: deviceId});
    else await this.refresh();
  }

  async select() {
    await ready();
    await this.refresh();
    const choice = await vscode.window.showQuickPick((this.snapshot?.devices || []).map((device) => ({
      label: device.name, detail: device.online ? "在线 · 切换" : "离线 · 点击重连", device,
    })), { placeHolder: "选择网页与插件共享的当前设备" });
    if (choice?.device?.online) await this.change("select", { device_id: choice.device.device_id });
    else if (choice?.device) await this.deviceAction(choice.device);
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
    const index = await vscode.window.withProgress({location: vscode.ProgressLocation.Notification,
      title: `网关解析 ${path.basename(file)}`}, async () => request("indexes/elf", {
      method: "POST", body: await readFile(file), raw: true,
    }));
    if (this.onIndex) await this.onIndex(index, file);
    let selected = this.selected(captured);
    if (selected?.source === "remote" && selected.session_id && selected.active_index !== index.digest) {
      const action = await vscode.window.showInformationMessage(
        `已解析 ${path.basename(file)}，找到 ${index.variables?.length ?? 0} 个变量字段。当前已连接远程香橙派「${selected.name}」，是否将索引同步到远端？`,
        { modal: true }, "同步到香橙派", "暂不同步",
      );
      if (action === "同步到香橙派") {
        await this.syncRemoteIndex(index, selected);
        await this.refresh();
        captured = this.snapshot ?? captured;
        selected = this.selected(captured);
        vscode.window.showInformationMessage(
          `索引已同步到 ${selected?.name || "香橙派"} · ${index.variables?.length ?? 0} 个变量字段`,
        );
      }
    }
    if (!selected?.online) return index;
    if (index.build_id !== selected.build_id) {
      vscode.window.showWarningMessage("索引已导入供源码查询。绑定当前设备需要板上固件对应的 AXF。");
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

  async syncRemoteIndex(index, target) {
    const latest = await request("workspace");
    const current = this.selected(latest);
    if (current?.source !== "remote" || !current.session_id ||
        current.device_id !== target.device_id || current.session_id !== target.session_id) {
      throw new Error("远程香橙派或设备会话已切换，已取消同步");
    }
    const query = new URLSearchParams({ device_id: current.device_id, session_id: current.session_id });
    const result = await vscode.window.withProgress({
      location: vscode.ProgressLocation.Notification,
      title: `同步索引到 ${current.name}`,
    }, () => request(`indexes/edge/import?${query}`, {
      method: "POST", body: JSON.stringify(index), raw: true,
    }));
    if (!result || result.digest !== index.digest) {
      throw new Error("香橙派返回的索引与本地解析结果不一致");
    }
    return result;
  }

  async bindIndex() {
    await ready();
    await this.refresh();
    const captured = this.snapshot;
    const selected = this.selected(captured);
    if (!selected?.online || !selected.build_id) throw new Error("请先连接带构建标识的设备。");
    const indexes = (await request("indexes")).filter((index) => index.build_id === selected.build_id);
    if (!indexes.length) throw new Error("尚无匹配索引，请先导入当前固件的 AXF。");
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
    if (!device?.online || !this.index) throw new Error("请先连接设备并绑定匹配的固件索引。");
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
    if (chosen) await this.fromEditor("watch",variables.find(v=>v.key===chosen.key));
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
    if(!temporary)throw new Error("请在方案管理中选择要编辑的订阅组");
    return this.change("watch_temporary", {key, period, scheme}, captured);
  }

  async fromEditor(action, variable) {
    await ready();
    await this.refresh(true);
    const captured = this.snapshot;
    const device = this.selected(captured);
    const index = this.index;
    if (!device?.online) throw new Error("请先在网关 Watch 中连接并选中设备。");
    if (!index || index.digest !== device.active_index) throw new Error("当前设备未绑定固件索引。请先导入板上固件对应的 ELF/AXF。");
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
      return Number(item.address) === Number(variable.address) && (file === source || file.endsWith(`/${source}`));
    });
    if (matches.length !== 1) throw new Error(`${variable.name} 与板上固件的索引不一致。请从网关 Watch 的活动索引选择。`);
    if (action !== "annotate" && !matches[0].readable) {
      throw new Error(`${variable.name} 没有可监看的标量地址。请选择具体成员。`);
    }
    const current = this.selected();
    if (current?.device_id !== device.device_id || current?.session_id !== device.session_id ||
        current?.active_index !== index.digest) throw new Error("当前设备或活动索引已切换，请重新选择变量。");
    if (action === "annotate") {
      const target = {
        build_id: index.build_id || device.build_id || "",
        index_digest: index.digest,
        var_key: matches[0].key,
      };
      return this.openAnnotation(target);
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
    const latest = (await request("latest"))[selected.device_id];
    if (this.selected()?.session_id !== selected.session_id || latest?.session_id !== selected.session_id) {
      throw new Error("设备会话已切换，请重新确认。");
    }
    const old = latest.values[row.key];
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
    const version = selected.writes?.[row.key]?.version || 0;
    if (inline && inline.version !== version) throw new Error("变量已被修改，请重新确认。");
    let control;
    try {
      if (selected.source==="remote" || selected.transport==="remote" || this.health?.mode==="edge" || persist) {
        control=(await this.change("control",{},captured)).control_id;
        if(!control)throw new Error("未取得控制权，已取消写入");
      }
      const target = this.selected();
      if (target?.device_id !== selected.device_id || target?.session_id !== selected.session_id || target?.active_index !== selected.active_index) {
        throw new Error("设备会话或固件索引已切换，请重新确认。");
      }
      const result = await this.change("write", {key: row.key, index: selected.active_index, value, persist,
        control_id: control, write_version: selected.writes?.[row.key]?.version || 0});
      if (result.state === "verified" && (!persist || result.flash === "saved")) {
        if (persist) this.view.lastAux=0;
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
