"use strict";

const path = require("node:path");
const {stat} = require("node:fs/promises");
const files = require("./build-artifacts");

const OUTPUTS = "**/{*.[aA][xX][fF],*.[eE][lL][fF]}";
const LOGS = "**/*-log-index.json";
const EXCLUDE = "**/{.git,.venv,node_modules,_local,dist,.cache}/**";
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

function compilerTask(task) {
  const d = task?.definition || {};
  const kind = [d.type, d.task, d.command, d.label, task?.name, task?.source].join(" ");
  if ((d.clean && !d.rebuild) || d.setup || /(?:\b(?:clean|setup|erase|load|download|targetinfo)\b|清理|擦除|下载)/i.test(kind)) return false;
  // "Debug" and "Flash" are also common build configurations and targets.
  if (/(?:cbuild|cmsis-csolution\.build|\b(?:re)?build\b|编译|构建)/i.test(kind)) return true;
  if (/(?:\b(?:debug|flash)\b|调试|烧录)/i.test(kind)) return false;
  return task?.group?.id === "build" || /(?:keil-task|uvision|uv4|mdk)/i.test(kind);
}

function configuredFile(vscode, folder) {
  const config = vscode.workspace.getConfiguration("elfAddress", folder.uri);
  let name = config.get("buildArtifact", "").trim();
  if (!name) return;
  const root = folder.uri.fsPath;
  name = name.replace(/^\$\{workspaceFolder\}(?=[\\/]|$)/, () => root);
  const file = path.resolve(root, name);
  if (!files.isArtifact(file) || files.ignored(root, file))
    throw new Error("编译产物路径应指向当前工作区文件夹内的 AXF 或 ELF。");
  return file;
}

async function candidates(vscode, folder, withLogs = false) {
  const explicit = configuredFile(vscode, folder);
  if (explicit && !withLogs) return [explicit];
  const patterns = explicit ? [LOGS] : withLogs ? [OUTPUTS, LOGS] : [OUTPUTS];
  const lists = await Promise.all(patterns.map(pattern =>
    vscode.workspace.findFiles(new vscode.RelativePattern(folder, pattern), EXCLUDE, 513)));
  if (lists.some(list => list.length > 512))
    throw new Error("工程内的编译产物过多，请用 elfAddress.buildArtifact 指定当前目标。");
  const all = lists.flat().map(uri => uri.fsPath).filter(file => !files.ignored(folder.uri.fsPath, file));
  return explicit ? [explicit, ...all.filter(file => files.key(path.dirname(file)) === files.key(path.dirname(explicit)))] : all;
}

// Task completion and file changes are independent signals. A task can rename
// its AXF before running post-link steps, and those steps can still fail.
class BuildWatcher {
  constructor(vscode, mode, detected, report) {
    this.vscode = vscode;
    this.mode = mode;
    this.detected = detected;
    this.report = report;
    this.states = new Map();
    this.subscriptions = [];
    this.tasks = new Map();
    this.disposed = false;
  }

  start() {
    const {workspace, tasks} = this.vscode;
    if (!workspace.createFileSystemWatcher) return;
    const listen = (event, callback) => { if (event) this.subscriptions.push(event(callback)); };
    listen(workspace.onDidGrantWorkspaceTrust, () => this.reset());
    listen(workspace.onDidChangeWorkspaceFolders, () => this.reset());
    listen(workspace.onDidChangeConfiguration, event => {
      if (event.affectsConfiguration("elfAddress.importAfterBuild") ||
          event.affectsConfiguration("elfAddress.buildArtifact")) this.reset();
    });
    listen(tasks?.onDidStartTask, e => this.started(e.execution));
    listen(tasks?.onDidEndTaskProcess, e => this.ended(e.execution, e.exitCode === 0));
    // CustomExecution tasks may only emit onDidEndTask. Without a success
    // code a cancelled build must not turn into a successful auto-import.
    listen(tasks?.onDidEndTask, e => {
      const job = this.tasks.get(e.execution);
      if (job) job.fallback = setTimeout(() => this.ended(e.execution, false), 400);
    });
    this.reset();
  }

  reset() {
    for (const s of this.states.values()) {
      clearTimeout(s.timer);
      for (const watcher of s.watchers) watcher.dispose();
    }
    this.states.clear();
    for (const job of this.tasks.values()) clearTimeout(job.fallback);
    this.tasks.clear();
    if (this.disposed || !this.vscode.workspace.isTrusted) return;
    for (const folder of this.vscode.workspace.workspaceFolders || []) {
      if (folder.uri.scheme !== "file" || this.mode(folder) === "off") continue;
      const s = {folder, root:folder.uri.fsPath, watchers:[], running:0, events:new Map(),
        failed:new Map(), retries:new Map(), generation:0, busy:false};
      this.states.set(files.key(s.root), s);
      for (const pattern of [OUTPUTS, LOGS]) {
        const watcher = this.vscode.workspace.createFileSystemWatcher(
          new this.vscode.RelativePattern(folder, pattern), false, false, true);
        watcher.onDidCreate(uri => this.enqueue(s, uri.fsPath));
        watcher.onDidChange(uri => this.enqueue(s, uri.fsPath));
        s.watchers.push(watcher);
      }
    }
  }

  dispose() {
    this.disposed = true;
    this.reset();
    for (const sub of this.subscriptions) sub.dispose();
  }

  live(s) {
    return this.states.get(files.key(s.root)) === s && this.vscode.workspace.isTrusted && this.mode(s.folder) !== "off";
  }

  enqueue(s, file) {
    if (!this.live(s) || files.ignored(s.root, file)) return;
    s.retries.delete(files.key(file));
    s.events.set(files.key(file), file);
    this.schedule(s);
  }

  schedule(s, delay = 850) {
    clearTimeout(s.timer);
    if (!s.running && !s.busy && s.events.size && this.live(s))
      s.timer = setTimeout(() => void this.flush(s), delay);
  }

  async scan(s) {
    const list = await candidates(this.vscode, s.folder, true);
    return new Map(await Promise.all(list.map(async file =>
      [files.key(file), {file, stamp:await files.signature(file)}])));
  }

  started(execution) {
    if (!compilerTask(execution.task) || this.tasks.has(execution)) return;
    const scope = execution.task.scope?.uri;
    const entries = [];
    for (const s of this.states.values()) {
      if (scope && files.key(scope.fsPath) !== files.key(s.root)) continue;
      clearTimeout(s.timer);
      if (!s.running) s.failedRun = false;
      s.running++;
      s.generation++;
      s.retries.clear();
      entries.push({s, before:this.scan(s).catch(() => undefined)});
    }
    if (entries.length) this.tasks.set(execution, {entries});
  }

  ended(execution, success) {
    const job = this.tasks.get(execution);
    if (!job) return;
    this.tasks.delete(execution);
    clearTimeout(job.fallback);
    return Promise.all(job.entries.map(async ({s, before}) => {
      if (!success) s.failedRun = true;
      try {
        const [previous, current] = await Promise.all([before, this.scan(s)]);
        if (!this.live(s)) return;
        for (const [id, {file, stamp}] of current) {
          if (previous && stamp && previous.get(id)?.stamp !== stamp) s.events.set(id, file);
        }
        if (s.failedRun) {
          for (const [id, entry] of current) if (entry.stamp) s.failed.set(id, entry.stamp);
        }
      } catch (error) {
        if (this.live(s)) this.report(error);
      } finally {
        s.running--;
        if (!s.running && s.failedRun) s.events.clear();
        this.schedule(s, 400);
      }
    }));
  }

  async flush(s) {
    if (!this.live(s) || s.running || s.busy) return;
    const batch = s.events;
    const generation = s.generation;
    s.events = new Map();
    s.busy = true;
    try {
      const explicit = configuredFile(this.vscode, s.folder);
      const changed = new Map();
      for (const [id, file] of batch) {
        const stamp = await files.signature(file);
        if (!stamp || s.failed.get(id) === stamp) continue;
        s.failed.delete(id);
        const paths = files.isLog(file) ? await files.artifactsForLog(file) : [file];
        for (const candidate of paths) {
          if (explicit ? files.key(candidate) !== files.key(explicit) :
            !await files.isProjectArtifact(s.root, candidate)) continue;
          changed.set(files.key(candidate), candidate);
        }
      }
      // Check one stability window per batch, even for a multi-target build.
      const stamps = new Map(await Promise.all([...changed.values()].map(async file =>
        [file, await files.signature(file)])));
      if (stamps.size) await pause(200);
      const valid = [];
      for (const [file, stamp] of stamps) {
        if (!this.live(s) || s.generation !== generation) return;
        if (!stamp) continue;
        if (stamp !== await files.signature(file)) {
          this.enqueue(s, file);
          continue;
        }
        try {
          const {hash, signature} = await files.readArtifact(s.root, file);
          s.retries.delete(files.key(file));
          valid.push({folder:s.folder, file, hash, signature});
        } catch (error) {
          // The final event can precede the linker closing its file on Windows.
          // Retry briefly, then wait for the next update (e.g. a delayed LOG).
          const id = files.key(file);
          const attempts = s.retries.get(id) || 0;
          if (error.retryable && attempts < 2 && s.generation === generation) {
            s.retries.set(id, attempts + 1);
            s.events.set(id, file);
          } else {
            s.retries.delete(id);
            if (!error.retryable) this.report(error);
          }
        }
      }
      if (valid.length && this.live(s) && s.generation === generation)
        this.detected(valid, () => this.live(s) && s.generation === generation);
    } catch (error) {
      if (this.live(s)) this.report(error);
    } finally {
      s.busy = false;
      this.schedule(s);
    }
  }
}

async function latestFiles(vscode, folders) {
  const options = new Map();
  for (const folder of folders) {
    const explicit = configuredFile(vscode, folder);
    const entries = await candidates(vscode, folder);
    for (const file of entries) {
      const info = await stat(file).catch(() => undefined);
      if (!info?.isFile()) {
        if (explicit) throw new Error("未找到设置中指定的编译产物 " + file + "，请检查 elfAddress.buildArtifact。");
        continue;
      }
      if (!explicit && !await files.isProjectArtifact(folder.uri.fsPath, file)) continue;
      options.set(files.key(file), {folder, file, time:info.mtimeMs});
    }
  }
  return [...options.values()].sort((a, b) => b.time - a.time);
}

module.exports = {BuildWatcher, compilerTask, configuredFile, latestFiles};
