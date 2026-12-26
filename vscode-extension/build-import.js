"use strict";

const path = require("node:path");
const files = require("./build-artifacts");
const {BuildWatcher, latestFiles} = require("./build-watcher");
const {registeredDevice, LOGICAL_ARCH} = require("./index-locations");

const PENDING = "elfAddress.pendingBuildIndexes.v1";
const SEEN = "elfAddress.seenBuildArtifacts.v1";
const hex = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
const validBuild = value => typeof value === "string" && /^[a-f0-9]{32}$/i.test(value);
const display = device => device.name || device.device_id;
const relative = item => path.relative(item.folder.uri.fsPath, item.file);
const modes = [
  {value:"ask", label:"编译后询问", description:"检测到新产物后通知，可一键导入"},
  {value:"auto", label:"自动导入电脑", description:"只导入本机 Host，同步和绑定仍需确认"},
  {value:"off", label:"关闭编译提醒", description:"可随时手动导入最新编译产物"},
];

function identity(snapshot, device) {
  return JSON.stringify([snapshot?.instance_id, snapshot?.workspace_id, snapshot?.selected,
    device?.source, device?.source_transport, device?.transport, device?.session_id, device?.online,
    device?.build_id, device?.active_index]);
}

class BuildImport {
  constructor(vscode, context, host, runtime) {
    this.vscode = vscode;
    this.state = context.workspaceState;
    this.host = host;
    this.runtime = runtime;
    this.generation = 0;
    this.asked = new Set();
    this.importing = new Map();
    this.queue = Promise.resolve();
    const pending = this.state?.get(PENDING, []);
    this.pending = Array.isArray(pending) ? pending.filter(p => p && hex(p.digest) && hex(p.hash) &&
      validBuild(p.build) && typeof p.endpoint === "string" && typeof p.file === "string").slice(0, 8) : [];
    const seen = this.state?.get(SEEN, []);
    this.seen = new Map(Array.isArray(seen) ? seen.filter(v => Array.isArray(v) &&
      typeof v[0] === "string" && hex(v[1])).slice(-32) : []);
    this.watcher = new BuildWatcher(vscode, folder => this.mode(folder),
      (items, valid) => this.run(this.detected(items, valid)), error => this.report(error));
    this.watcher.start();
    context.subscriptions.push(this);
  }

  dispose() {
    this.disposed = true;
    this.watcher.dispose();
  }

  run(promise) {
    void promise.catch(error => this.report(error));
  }

  report(error) {
    const message = error.message || "检测编译产物失败";
    if (this.disposed || (this.lastError === message && Date.now() - this.errorTime < 30000)) return;
    this.lastError = message;
    this.errorTime = Date.now();
    void this.vscode.window.showWarningMessage("SmartCar · " + message);
  }

  folders() {
    return (this.vscode.workspace.workspaceFolders || []).filter(folder => folder.uri.scheme === "file");
  }

  activeFolder() {
    const uri = this.vscode.window.activeTextEditor?.document?.uri;
    return (uri && this.vscode.workspace.getWorkspaceFolder?.(uri)) || this.folders()[0];
  }

  mode(folder = this.activeFolder()) {
    const value = this.vscode.workspace.getConfiguration("elfAddress", folder?.uri).get("importAfterBuild", "ask");
    return modes.some(m => m.value === value) ? value : "ask";
  }

  summary() {
    if (!this.pending.length || !this.vscode.workspace.isTrusted) return "";
    const device = this.host.selected();
    if (registeredDevice(device, this.host.index) || (device?.online && device.active_index)) return "";
    let profile;
    try { profile = this.profile(); } catch { return ""; }
    const entries = this.pending.filter(p => p.endpoint === profile);
    const match = device?.online && entries.find(p => p.build === device.build_id);
    const entry = match || entries[0];
    if (!entry) return "";
    const label = path.basename(entry.file) + " · " + entry.build.slice(0, 8);
    if (match) return label + (this.host.snapshot.recording?.active ? "，录制结束后可绑定" : "，已匹配，可绑定");
    return "电脑已导入 " + label + "，等待匹配的 MCU";
  }

  check(folder) {
    if (this.disposed || !this.vscode.workspace.isTrusted) throw new Error("请先信任当前工作区，再导入编译产物。");
    if (!folder || !this.folders().some(f => files.key(f.uri.fsPath) === files.key(folder.uri.fsPath)))
      throw new Error("请先打开 MDK 或 CMSIS 工程文件夹。");
  }

  async setMode(folder, value) {
    this.check(folder);
    const {workspace, ConfigurationTarget} = this.vscode;
    const config = workspace.getConfiguration("elfAddress", folder.uri);
    const target = workspace.workspaceFile || (workspace.workspaceFolders?.length || 0) > 1
      ? ConfigurationTarget.WorkspaceFolder : ConfigurationTarget.Workspace;
    await config.update("importAfterBuild", value, target);
    this.host.changed.fire();
  }

  async configure() {
    const folders = this.folders();
    const folder = folders.length > 1 ? (await this.vscode.window.showQuickPick(
      folders.map(folder => ({label:folder.name, description:folder.uri.fsPath, folder})),
      {placeHolder:"选择要设置的工程文件夹"}))?.folder : folders[0];
    if (!folder && folders.length) return;
    this.check(folder);
    const current = this.mode(folder);
    const option = await this.vscode.window.showQuickPick(modes.map(m => ({...m,
      label:(current === m.value ? "$(check) " : "") + m.label})),
      {placeHolder:folder.name + " · 编译后导入方式"});
    if (option) await this.setMode(folder, option.value);
  }

  async choose(items, message) {
    if (items.length === 1) return items[0];
    const pick = await this.vscode.window.showQuickPick(items.map((item, i) => ({
      label:path.basename(item.file), description:item.folder.name + " · " + relative(item),
      detail:item.time ? (i ? "" : "最近编译 · ") + new Date(item.time).toLocaleString() : undefined, item,
    })), {placeHolder:message, matchOnDescription:true});
    return pick?.item;
  }

  async importLatest() {
    this.check(this.activeFolder());
    const items = await latestFiles(this.vscode, this.folders());
    if (!items.length) {
      const action = await this.vscode.window.showInformationMessage(
        "当前工程尚未找到 AXF 或 ELF。请先编译，或指定 elfAddress.buildArtifact。", "手动选择文件");
      if (action) return this.host.importArtifact();
      return;
    }
    const item = await this.choose(items, "选择要导入的编译产物 · 按修改时间排序");
    if (!item) return;
    this.check(item.folder);
    const {hash} = await files.readArtifact(item.folder.uri.fsPath, item.file);
    item.hash = hash;
    const target = this.capture();
    if (target?.device.source === "remote") return this.ask(item, target, () => true, true);
    return this.submit(item);
  }

  async recordSeen(items) {
    for (const item of items) {
      const id = files.key(item.file);
      this.seen.delete(id);
      this.seen.set(id, item.hash);
      if (this.seen.size > 32) this.seen.delete(this.seen.keys().next().value);
    }
    await this.state.update(SEEN, [...this.seen]);
  }

  async detected(items, valid) {
    const fresh = items.filter(item => this.seen.get(files.key(item.file)) !== item.hash);
    if (!fresh.length || !valid()) return;
    await this.recordSeen(fresh);
    if (!valid()) return;
    const auto = this.mode(fresh[0].folder) === "auto";
    if (fresh.length > 1) {
      const choice = await this.vscode.window.showInformationMessage(
        "MDK 编译产物已更新 · 检测到 " + fresh.length + " 个目标，请选择要导入的文件。", "选择产物");
      if (!choice || !valid()) return;
    }
    const item = await this.choose(fresh, "同一次编译生成了多个目标，请选择一个");
    if (!item || !valid()) return;
    if (auto) return this.submit(item, {auto:true, valid});
    return this.ask(item, this.capture(), valid, false);
  }

  async ask(item, target, valid, manual) {
    const remote = target?.device.source === "remote";
    const sync = remote && "导入并同步到 " + display(target.device);
    const buttons = remote ? [sync, "仅导入电脑"] : ["导入"];
    if (!manual) buttons.push("以后自动导入");
    if (!manual && !remote) buttons.push("关闭提醒");
    const action = await this.vscode.window.showInformationMessage(
      (manual ? "导入最新编译产物" : "MDK 编译产物已更新") + " · " + relative(item) +
      (remote ? "。同步仅发送索引，匹配后再确认绑定。" : "。无需连接设备，可先导入电脑。"), ...buttons);
    if (!action || this.disposed) return;
    if (!valid()) throw new Error("工程或构建已变化，请使用“导入最新编译产物”重新选择。");
    if (action === "关闭提醒") return this.setMode(item.folder, "off");
    if (action === "以后自动导入") await this.setMode(item.folder, "auto");
    return this.submit(item, {target:action === sync ? target : undefined,
      localOnly:action === "仅导入电脑", valid:action === "以后自动导入" ? undefined : valid});
  }

  profile() {
    return JSON.stringify(this.runtime.target());
  }

  observe() {
    const stamp = identity(this.host.snapshot, this.host.selected());
    if (stamp !== this.stamp) {
      this.stamp = stamp;
      this.generation++;
      this.asked.clear();
    }
    this.reconsider();
  }

  capture(snapshot = this.host.snapshot) {
    const d = snapshot && this.host.selected(snapshot);
    if (!d?.online || !d.session_id || !d.device_id || registeredDevice(d, this.host.index)) return;
    return {device:d, stamp:identity(snapshot, d), generation:this.generation,
      endpoint:this.profile(), recording:snapshot.recording?.active, revision:snapshot.revision};
  }

  verify(target, snapshot) {
    const current = this.capture(snapshot);
    if (this.disposed || !this.vscode.workspace.isTrusted || !current ||
        current.endpoint !== target.endpoint || current.stamp !== target.stamp ||
        current.generation !== target.generation)
      throw new Error("Host、设备或会话已切换，已取消后续同步和绑定。");
    return current;
  }

  async remember(file, index) {
    if (!validBuild(index.build_id) || !hex(index.digest) || !hex(index.artifact) ||
        index.arch === LOGICAL_ARCH || !this.state) return;
    const entry = {file, hash:index.artifact, digest:index.digest, build:index.build_id, endpoint:this.profile()};
    this.pending = [entry, ...this.pending.filter(p => p.digest !== entry.digest ||
      p.endpoint !== entry.endpoint)].slice(0, 8);
    await this.state.update(PENDING, this.pending);
    this.host.changed.fire();
    return entry;
  }

  reconsider() {
    if (this.disposed || this.busy || !this.pending.length || !this.vscode.workspace.isTrusted) return;
    let target;
    try { target = this.capture(); } catch { return; }
    if (!target || target.recording || !target.device.build_id || target.device.active_index) return;
    const pending = this.pending.find(p => p.endpoint === target.endpoint && p.build === target.device.build_id);
    if (pending && !this.asked.has(pending.digest)) this.run(this.offer(pending, target));
  }

  async offer(entry, target, synced = false) {
    const device = target.device;
    this.asked.add(entry.digest);
    const relay = device.source === "remote" && !synced;
    const button = relay ? "同步并绑定到这台 MCU" : "绑定到这台 MCU";
    const action = await this.vscode.window.showInformationMessage(
      path.basename(entry.file) + (synced ? " 已同步" : " 已导入电脑") + "，与「" + display(device) +
      "」的固件匹配（" + entry.build.slice(0, 8) + "）。", button, "暂不绑定");
    if (action !== button || this.disposed) return;
    this.verify(target);
    await this.runtime.ready();
    this.verify(target);
    const index = await this.runtime.request("indexes/" + entry.digest);
    if (index?.digest !== entry.digest || index.artifact !== entry.hash || index.build_id !== entry.build ||
        index.arch === LOGICAL_ARCH) throw new Error("电脑中的索引已变更，请重新导入编译产物。");
    const fresh = await this.runtime.request("workspace");
    const current = this.verify(target, fresh);
    if (current.recording) throw new Error("请先结束录制，再绑定固件索引。");
    if (target.revision !== current.revision || target.device.edge_revision !== current.device.edge_revision)
      throw new Error("网关配置已变化，请重新核对设备后再绑定索引。");
    if (current.device.build_id !== entry.build || current.device.active_index)
      throw new Error("当前固件或绑定已变化，请重新选择匹配的索引。");
    // Host's normal bind operation synchronizes a missing remote index first
    // and applies its existing device/session/revision checks on both hops.
    await this.host.change("bind", {index:entry.digest}, fresh);
    const after = this.capture();
    if (after?.device.active_index === entry.digest && after.device.device_id === device.device_id &&
        after.device.session_id === device.session_id && after.endpoint === target.endpoint)
      await this.host.view.companion(entry.file, index);
  }

  submit(item, options = {}) {
    const id = files.key(item.file) + "/" + item.hash;
    if (this.importing.has(id)) return this.importing.get(id);
    const job = this.queue.then(() => this.importFile(item, options)).finally(() => this.importing.delete(id));
    this.queue = job.catch(() => {});
    this.importing.set(id, job);
    return job;
  }

  async recovery(item, options, error) {
    const choice = await this.vscode.window.showErrorMessage(
      "未能导入电脑 · " + error.message, "重试导入", "离线查看");
    if (!choice || this.disposed) return;
    this.check(item.folder);
    if (choice === "重试导入") {
      await this.queue;
      return this.submit(item, options);
    }
    const {hash} = await files.readArtifact(item.folder.uri.fsPath, item.file);
    if (hash !== item.hash) throw new Error("编译产物已经更新，请重新选择。");
    await this.host.inspectArtifact(item.file);
  }

  async importFile(item, options) {
    const {target, auto, localOnly, valid} = options;
    this.check(item.folder);
    if (valid && !valid()) throw new Error("编译产物或工程设置已变化，请重新导入。");
    this.busy = true;
    try {
      const profile = this.profile();
      const {bytes, hash, signature} = await files.readArtifact(item.folder.uri.fsPath, item.file);
      if (item.hash !== hash) throw new Error("编译产物已经更新，请使用最新通知或“导入最新编译产物”。");
      let index;
      try {
        await this.runtime.ready();
        if (signature !== await files.signature(item.file))
          throw new Error("等待 Host 启动期间产物已更新，请重新选择最新编译产物。");
        this.check(item.folder);
        if (this.profile() !== profile || (valid && !valid()))
          throw new Error("Host 配置或工程已更改，请重新导入。");
        index = await this.host.parseArtifact(item.file, bytes, auto);
        if (index?.artifact !== hash || !hex(index.digest) || index.arch === LOGICAL_ARCH)
          throw new Error("网关返回的索引与本次编译产物不一致。");
      } catch (error) {
        this.run(this.recovery(item, options, error));
        return;
      }
      if (this.disposed) return;
      if (this.profile() !== profile) throw new Error("Host 配置已切换，已停止处理原 Host 的导入结果。");
      if (this.seen.get(files.key(item.file)) !== hash) await this.recordSeen([item]);
      const entry = await this.remember(item.file, index);
      await this.host.refresh();
      // Keep a live MCU or Linux program's CodeLens bound to its own symbols.
      const selected = this.host.selected();
      const live = selected?.online && selected.active_index && selected.active_index !== index.digest;
      if (!live) await this.host.onIndex?.(index, item.file, {quiet:true});
      let current = this.capture();
      if (localOnly && current && entry) this.asked.add(entry.digest);
      if (target) {
        try {
          this.verify(target);
          if (target.device.active_index !== index.digest) {
            await this.host.syncRemoteIndex(index, target.device, latest => this.verify(target, latest));
            await this.host.refresh();
            current = this.verify(target);
          }
        } catch (error) {
          if (entry) this.asked.add(entry.digest);
          this.report(new Error("索引已保存在电脑。远程操作未完成 · " + error.message));
          return index;
        }
      }
      const synced = !!target;
      const result = synced ? "已同步到「" + display(target.device) + "」" : "已导入电脑";
      const summary = path.basename(item.file) + " " + result + " · " + (index.variables?.length ?? 0) + " 个变量字段";
      if (current && entry && current.device.build_id === entry.build && !current.recording &&
          !current.device.active_index && !localOnly) {
        this.run(this.offer(entry, current, synced));
      } else {
        const suffix = current && current.device.build_id !== entry?.build ? " · 与当前固件不匹配，保留现有绑定" :
          registeredDevice(selected, this.host.index) ? " · 保留 Linux 程序的注册变量" :
          live ? " · 保留当前设备的源码索引" : !current && entry ? " · 等待匹配的 MCU" : "";
        this.vscode.window.setStatusBarMessage(summary + suffix, 8000);
        if (synced && suffix) void this.vscode.window.showInformationMessage(summary + suffix);
      }
      return index;
    } finally {
      this.busy = false;
      this.reconsider();
    }
  }
}

module.exports = {BuildImport};
