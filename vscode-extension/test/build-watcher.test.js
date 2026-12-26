"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs/promises");
const os = require("node:os");
const {createHash} = require("node:crypto");
const {BuildWatcher, compilerTask, configuredFile, latestFiles} = require("../build-watcher");
const {key} = require("../build-artifacts");

function elf(n = 0) {
  const bytes = Buffer.alloc(96);
  bytes.set([127,69,76,70,1,1,1]);
  bytes.writeUInt16LE(2,16);
  bytes.writeUInt16LE(52,40);
  bytes[95] = n;
  return bytes;
}
const digest = bytes => createHash("sha256").update(bytes).digest("hex");

async function setup(t, options = {}) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "smartcar-watcher-"));
  const folder = {name:"race",uri:{fsPath:root, scheme:"file"}};
  const events = {};
  const record = name => listener => {
    events[name] = listener;
    return {dispose() { delete events[name]; }};
  };
  const state = {root, folder, events, visible:[], mode:options.mode || "ask", file:path.join(root,"car.axf"),
    log:path.join(root,"car-log-index.json"), detected:[], errors:[], observers:[], scans:0};
  const vscode = state.vscode = {
    RelativePattern:class { constructor(folder,pattern) { Object.assign(this,{folder,pattern}); }},
    workspace:{
      isTrusted:options.trusted !== false, workspaceFolders:[folder],
      getConfiguration:() => ({get:(k,d) => k === "buildArtifact" ? state.explicit || "" : d}),
      findFiles:async matcher => {
        state.scans++;
        const log = matcher.pattern.includes("log-index");
        return state.visible.filter(f => f.endsWith("json") === log).map(fsPath => ({fsPath}));
      },
      onDidGrantWorkspaceTrust:record("grant"),
      onDidChangeWorkspaceFolders:record("folders"),
      onDidChangeConfiguration:record("settings"),
      createFileSystemWatcher:pattern => {
        const observer = {pattern, onDidCreate(fn) { this.created = fn; }, onDidChange(fn) { this.changed = fn; },
          dispose() { this.closed = true; }};
        state.observers.push(observer);
        return observer;
      },
    },
    tasks:{onDidStartTask:record("started"),onDidEndTaskProcess:record("ended"),onDidEndTask:record("finished")},
  };
  await fs.writeFile(path.join(root,"car.csolution.yml"), options.solution || "solution:\n");
  const watcher = state.watcher = new BuildWatcher(vscode, () => state.mode,
    (batch,valid) => { state.detected.push(...batch); state.valid = valid; }, error => state.errors.push(error.message));
  watcher.start();
  state.current = () => watcher.states.get(key(root));
  state.flush = async () => {
    const current = state.current();
    clearTimeout(current.timer);
    await watcher.flush(current);
    assert.deepEqual(state.errors, []);
  };
  state.write = async n => {
    await fs.writeFile(state.file, elf(n));
    if (!state.visible.includes(state.file)) state.visible.push(state.file);
    state.observers[0].created({fsPath:state.file});
    state.observers[0].changed({fsPath:state.file});
  };
  state.task = () => ({task:{name:"Build E18", scope:folder, definition:{type:"cmsis-csolution.build"}}});
  t.after(async () => { watcher.dispose(); await fs.rm(root,{recursive:true,force:true}); });
  return state;
}

test("recognizes CMSIS / uVision wrappers and ignores flashing, cleaning and setup", () => {
  for (const task of [{definition:{type:"cmsis-csolution.build"}},{definition:{type:"keil-task",command:"project.rebuild"}},
    {name:"cbuild E18"},{group:{id:"build"}},{name:"MDK 重新编译工程"},{name:"uVision"},
    {name:"Build Debug"},{name:"CMSIS Build Flash"},{name:"Build (Debug)",definition:{type:"cmsis-csolution.build"}}])
    assert.ok(compilerTask(task));
  for (const task of [{definition:{type:"cmsis-csolution.build", clean:true}},{definition:{type:"cmsis-csolution.build",setup:true}},
    {name:"CMSIS Flash"},{name:"MDK 擦除"},{name:"CMSIS Load+Run"},{name:"lint"}])
    assert.ok(!compilerTask(task));
});

test("no startup scan, no watch before trust, off mode and disposal release subscriptions", async t => {
  const f = await setup(t,{trusted:false});
  assert.equal(f.observers.length,0);
  assert.equal(f.scans,0);
  f.vscode.workspace.isTrusted = true;
  f.events.grant();
  assert.equal(f.observers.length,2);
  assert.equal(f.scans,0);
  f.mode = "off";
  f.events.settings({affectsConfiguration:() => true});
  assert.ok(f.observers.every(w => w.closed));
  assert.equal(f.watcher.states.size,0);
  f.watcher.dispose();
  assert.deepEqual(f.events,{});
});

test("failed and cancelled tasks suppress complete AXFs and delayed filesystem notifications", async t => {
  const f = await setup(t);
  for (const [i,exitCode] of [9,undefined,130].entries()) {
    const execution = f.task();
    f.events.started({execution});
    await f.write(i);
    await f.flush();
    f.events.finished({execution});
    await f.events.ended({execution,exitCode});
    f.observers[0].changed({fsPath:f.file});
    await f.flush();
    assert.equal(f.detected.length,0);
  }
  const ok = f.task();
  f.events.started({execution:ok});
  await f.write(9);
  await f.events.ended({execution:ok,exitCode:0});
  await f.flush();
  assert.deepEqual(f.detected.map(x => x.hash),[digest(elf(9))]);
});

test("task end discovers a changed AXF when there were no file events", async t => {
  const f = await setup(t);
  const execution = f.task();
  f.events.started({execution});
  await f.watcher.tasks.get(execution).entries[0].before;
  await fs.writeFile(f.file,elf(2));
  f.visible.push(f.file);
  await f.events.ended({execution,exitCode:0});
  await f.flush();
  assert.equal(f.detected.length,1);
  assert.equal(f.valid(),true);
  const again = f.task();
  f.events.started({execution:again});
  assert.equal(f.valid(),false);
  await f.events.ended({execution:again,exitCode:0});
  await f.flush();
  assert.equal(f.detected.length,1);
});

test("the post-link log can finish late, or be the only changed file on an incremental build", async t => {
  const f = await setup(t,{solution:"solution:\n  executes:\n    - execute: GenerateLogIndex\n      output:\n        - car-log-index.json\n"});
  await f.write(1);
  await f.flush();
  assert.equal(f.detected.length,0);
  await fs.writeFile(f.log,JSON.stringify({format:"smartcar-log-index",artifact_sha256:digest(elf(1))}));
  f.observers[1].created({fsPath:f.log});
  f.observers[1].changed({fsPath:f.log});
  await f.flush();
  assert.equal(f.detected.length,1);
  assert.equal(f.detected[0].file,f.file);
});

test("manual choice excludes test output and supports an explicit project-relative path", async t => {
  const f = await setup(t);
  const second = path.join(f.root,"second.elf");
  await fs.writeFile(second,elf(2));
  await f.write(1);
  f.visible.push(second,path.join(f.root,"_local","car.elf"));
  const list = await latestFiles(f.vscode,[f.folder]);
  assert.equal(list.length,2);
  f.explicit = "$" + "{workspaceFolder}/second.elf";
  assert.equal(configuredFile(f.vscode,f.folder),second);
  assert.deepEqual((await latestFiles(f.vscode,[f.folder])).map(x => x.file),[second]);
  await f.flush();
  assert.equal(f.detected.length,0);
  f.explicit = "../other.axf";
  assert.throws(() => configuredFile(f.vscode,f.folder),/工作区/);
  f.explicit = "missing.axf";
  await assert.rejects(latestFiles(f.vscode,[f.folder]),/未找到/);
});
