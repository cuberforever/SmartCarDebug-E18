"use strict";

const {readFile} = require("node:fs/promises");
const path = require("node:path");
const vscode = require("vscode");
const api = require("./gateway-api");

const matchesLog = (view, d) => !!d && !!view && view.device_id === d.device_id && view.session_id === d.session_id;
const logPeriod = value => {
  const ms = Number(value);
  if (!Number.isInteger(ms) || ms < 1 || ms > 65535) throw new Error("LOG 周期须为 1–65535 ms");
  return ms;
};

// All manual log changes use a scoped view. A pending file picker or read
// cannot update a different device that happens to have the same site IDs.
class DashboardLogs {
  constructor(dashboard) {
    this.dashboard = dashboard;
    this.host = dashboard.host;
  }

  capture() {
    const d = this.host.selected();
    if (!d?.online) throw new Error("请先连接设备");
    return {d, scope:this.dashboard.scope, snapshot:this.host.snapshot};
  }

  assertCurrent(target, view) {
    const {d, scope} = target;
    const selected = this.host.selected();
    if (!selected?.online || scope !== this.dashboard.scope || selected.device_id !== d.device_id ||
        selected.session_id !== d.session_id || selected.active_index !== d.active_index ||
        (view !== undefined && !matchesLog(view,d))) {
      throw api.failure(409,"设备或日志会话已切换");
    }
  }

  async read(target) {
    const view = await this.host.logs.read(target.d.device_id);
    this.assertCurrent(target,view);
    return view;
  }

  async refresh(target) {
    const view = await this.read(target);
    this.dashboard.log = view;
    this.dashboard.lastAux = Date.now();
    this.dashboard.logGeneration++;
    this.dashboard.update();
    return view;
  }

  async companion(file,index) {
    const d = this.host.selected();
    if (!d?.online || d.active_index !== index.digest) return;
    const target = this.capture();
    const filename = path.join(path.dirname(file),path.parse(file).name+"-log-index.json");
    try {
      const bytes = await readFile(filename);
      if (bytes.length > 1048576) throw new Error("目录过大");
      const catalog = JSON.parse(bytes.toString("utf8").replace(/^\uFEFF/,""));
      if (catalog.build_id !== d.build_id || catalog.artifact_sha256 !== index.artifact) {
        throw new Error("目录与当前 ELF 或 AXF 不一致");
      }
      const view = await this.read(target);
      if (!view.supported || !catalog.sites?.some(site=>site.eligible)) return;
      const updated = await this.host.logs.update(view,"import",{index:catalog});
      this.assertCurrent(target,updated);
      this.dashboard.log = updated;
      this.dashboard.logGeneration++;
      this.dashboard.update();
    } catch (error) {
      if (error.code !== "ENOENT") vscode.window.showWarningMessage("配套 LOG 目录未导入 · "+error.message);
    }
  }

  async quick(file,line) {
    const target = this.capture();
    const view = await this.read(target);
    const matches = view.sites.filter(x=>x.source===file && x.line===line);
    if (matches.length !== 1) throw new Error("当前目录无法唯一匹配该行");
    const id = matches[0].id;
    return this.toggle(id,!view.temporary.includes(id),view);
  }

  async select(target,view,ids,options = {}) {
    this.assertCurrent(target,view);
    const rules = view.temporary_rules || {};
    const sites = [...new Set(ids)].sort((a,b)=>a-b);
    const updated = await this.host.logs.update(view,"select",{
      sites, period_ms:logPeriod(options.period ?? rules.period_ms ?? 100),
      alarm:options.alarm ?? rules.alarm ?? false
    });
    this.assertCurrent(target,updated);
    if (options.follow) void this.host.logs.follow(updated);
    return this.refresh(target);
  }

  async toggle(id,listening,sourceView) {
    const target = this.capture();
    const view = sourceView || await this.read(target);
    if (!view.sites.some(site=>site.id===id)) throw new Error("日志调用点已更改，请刷新");
    const ids = new Set(view.temporary || []);
    if (listening) ids.add(id);
    else ids.delete(id);
    return this.select(target,view,ids,{follow:listening});
  }

  async setAll(listening) {
    const target = this.capture();
    const view = await this.read(target);
    const before = new Set(view.temporary || []);
    const ids = listening ? new Set([...before,...view.sites.map(site=>site.id)]) : new Set();
    if (ids.size === before.size) return this.refresh(target);
    return this.select(target,view,ids,{follow:listening});
  }

  async temporarySettings(message) {
    const target = this.capture();
    const view = await this.read(target);
    if (!view.temporary?.length) throw new Error("请先勾选要临时监听的日志调用点");
    return this.select(target,view,view.temporary,{period:message.period, alarm:message.alarm});
  }

  async saveGroup(message) {
    const target = this.capture();
    const plans = this.host.schemeOptions(target.snapshot);
    if (!plans.active || !Array.isArray(plans.groups)) throw new Error("请先选择或新建方案");
    const current = plans.groups.find(group=>group.id===message.group);
    if (!current) throw new Error("请先选择目标分组");
    const period = logPeriod(message.period ?? current.log_period_ms ?? 100);
    const alarm = message.alarm == null ? !!current.log_alarm : !!message.alarm;
    const groups = plans.groups.map(group=>group.id === current.id ?
      {...group,log_period_ms:period,log_alarm:alarm} : group);
    await this.dashboard.apply(groups,target.snapshot);
    return this.refresh(target);
  }
}

module.exports = {DashboardLogs, matchesLog};
