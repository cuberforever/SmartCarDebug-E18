"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const {createHash} = require("node:crypto");
const {BuildImport} = require("../build-import");

const build = "1".repeat(32);
const digest = "d".repeat(64);
const remote = {device_id:"car1", name:"一号车", source:"remote", session_id:"serial-A",
  online:true, build_id:build, source_transport:"serial", active_index:null};
const turn = () => new Promise(resolve => setImmediate(resolve));
const waitFor = async predicate => {
  for (let n = 0; n < 100 && !predicate(); n++) await new Promise(resolve => setTimeout(resolve, 5));
  assert.ok(predicate(), "expected async UI action to complete");
};

function workspace(device) {
  return {instance_id:"host-1", selected:device?.device_id, workspace_id:"default", revision:1,
    devices:device ? [{...device}] : [], recording:{active:false}};
}

async function fixture(t, initial) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "mdk-import-"));
  const folder = {name:"电机工程", uri:{scheme:"file", fsPath:root}};
  const file = path.join(root, "race.axf");
  const bytes = Buffer.alloc(100);
  bytes.set([127,69,76,70,1,1,1]);
  bytes.writeUInt16LE(2,16);
  bytes.writeUInt16LE(52,40);
  await fs.writeFile(file, bytes);
  await fs.writeFile(path.join(root, "race.uvprojx"), "<Project/>");
  const hash = createHash("sha256").update(bytes).digest("hex");
  const index = {digest, artifact:hash, build_id:build, variables:[{name:"speed"}]};
  const item = {folder, file, hash};
  const data = new Map();
  const context = {subscriptions:[], workspaceState:{
    get:(k,fallback) => data.has(k) ? structuredClone(data.get(k)) : fallback,
    update:async (k,v) => { data.set(k,structuredClone(v)); },
  }};
  const f = {folder,file,root,index,item,bytes,mode:"ask", replies:[], notes:[], errors:[], warnings:[],
    events:[], target:{url:"http://127.0.0.1:8765", port:8765, config:"host.toml"}};
  function next(...args) {
    const reply = f.replies.shift();
    return typeof reply === "function" ? reply(...args) : reply;
  }
  const vscode = f.vscode = {
    workspace:{isTrusted:true, workspaceFolders:[folder], getWorkspaceFolder:() => folder,
      getConfiguration:() => ({
        get:(key, def) => key === "importAfterBuild" ? f.mode : def,
        update:async (k,v,level) => { f.mode = v; f.level = level; },
      }),
      findFiles:async () => [{fsPath:file}]},
    RelativePattern:class {}, ConfigurationTarget:{Workspace:2, WorkspaceFolder:3},
    window:{
      showInformationMessage:async (s,...buttons) => { f.notes.push([s,...buttons]); return next(s,buttons); },
      showErrorMessage:async (s,...buttons) => { f.errors.push(s); return next(s,buttons); },
      showWarningMessage:async s => { f.warnings.push(s); },
      showQuickPick:async (options) => next(options),
      setStatusBarMessage:s => { f.status = s; },
    },
  };
  const host = f.host = {
    snapshot:workspace(initial), changed:{fire() {}}, selected(s = host.snapshot) {
      return s?.devices.find(d => d.device_id === s.selected);
    },
    refresh:async () => { f.coordinator.observe(); },
    parseArtifact:async (name,body,quiet) => {
      assert.equal(name,file);
      assert.deepEqual(body,bytes);
      f.events.push(quiet ? "parse-auto" : "parse");
      return index;
    },
    syncRemoteIndex:async (x,d,verify) => {
      assert.equal(x.digest, digest);
      verify(f.latest || host.snapshot);
      f.events.push("sync:" + d.device_id);
    },
    inspectArtifact:async () => { f.events.push("offline"); },
    onIndex:async () => { f.events.push("cache"); },
    change:async (action,fields,captured) => {
      assert.equal(action,"bind");
      assert.equal(fields.index,digest);
      assert.equal(host.selected(captured).session_id, host.selected().session_id);
      f.events.push("bind:" + captured.selected);
      host.selected().active_index = digest;
      f.coordinator.observe();
    },
    view:{companion:async () => { f.events.push("log"); }},
  };
  const runtime = f.runtime = {
    target:() => f.target, ready:async () => {},
    request:async route => {
      if (route === "workspace") return f.latest || host.snapshot;
      assert.equal(route,"indexes/" + digest);
      return f.remoteIndex || index;
    },
  };
  f.open = () => {
    f.coordinator?.dispose();
    f.coordinator = new BuildImport(vscode, context, host, runtime);
    f.coordinator.observe();
    return f.coordinator;
  };
  f.select = d => { host.snapshot = workspace(d); f.coordinator.observe(); };
  f.open();
  t.after(async () => {
    f.coordinator.dispose();
    await fs.rm(root,{recursive:true,force:true});
  });
  return f;
}

test("offline import persists across reload, prompts once only for the selected matching MCU", async t => {
  const f = await fixture(t);
  await f.coordinator.importLatest();
  assert.deepEqual(f.events, ["parse","cache"]);
  assert.match(f.status, /等待匹配/);
  assert.match(f.coordinator.summary(), /race\.axf · 11111111，等待匹配/);
  f.open();
  f.select({...remote, online:false});
  f.select({...remote, source_transport:"local_socket"});
  assert.equal(f.coordinator.summary(), "");
  f.select({...remote, build_id:"0".repeat(32)});
  assert.equal(f.notes.length,0);
  f.replies.push("同步并绑定到这台 MCU");
  f.select(remote);
  assert.match(f.coordinator.summary(), /已匹配，可绑定/);
  f.coordinator.observe();
  await waitFor(() => f.events.includes("log"));
  assert.equal(f.coordinator.summary(),"");
  assert.equal(f.notes.length,1);
  assert.match(f.notes[0][0],/一号车/);
  assert.deepEqual(f.events,["parse","cache","bind:car1","log"]);
});

test("multiple imports, dismissed notifications, trust and mode changes", async t => {
  const f = await fixture(t);
  const c = f.coordinator;
  await c.detected([f.item], () => true);
  await c.detected([f.item], () => true);
  assert.equal(f.notes.length,1);
  assert.deepEqual(f.events,[]);
  f.replies.push("以后自动导入");
  await c.ask(f.item,undefined,() => true,false);
  assert.equal(f.mode,"auto");
  assert.equal(f.level,2);
  assert.deepEqual(f.events,["parse","cache"]);
  f.replies.push(options => options.find(o => o.value === "off"));
  await c.configure();
  assert.equal(f.mode,"off");
  await c.importLatest();
  assert.equal(f.events.length,4);
  f.vscode.workspace.isTrusted = false;
  await assert.rejects(c.importLatest(), /信任/);
  assert.equal(f.events.length,4);
});

test("a single action stages on the paired MCU, then waits for binding consent", async t => {
  const f = await fixture(t,remote);
  f.replies.push("导入并同步到 一号车", "暂不绑定");
  await f.coordinator.detected([f.item], () => true);
  assert.deepEqual(f.events,["parse","cache","sync:car1"]);
  assert.match(f.notes[1][0],/已同步/);
  assert.equal(f.notes[1][1],"绑定到这台 MCU");
  f.coordinator.observe();
  assert.equal(f.notes.length,2);
});

test("importing with a different live build retains its source index and never binds", async t => {
  const f = await fixture(t,{...remote, build_id:"f".repeat(32), active_index:"a".repeat(64)});
  f.replies.push("导入并同步到 一号车");
  await f.coordinator.importLatest();
  assert.deepEqual(f.events,["parse","sync:car1"]);
  assert.match(f.status,/不匹配/);
  assert.ok(!f.notes.some(m => m[1] === "绑定到这台 MCU"));
});

test("local-only, auto, and Linux registration cannot send a firmware index", async t => {
  const f = await fixture(t,remote);
  f.replies.push("仅导入电脑");
  await f.coordinator.importLatest();
  assert.equal(f.notes.length,1);
  f.select({...remote, active_index:"c".repeat(64), source_transport:"local_socket"});
  await f.coordinator.submit(f.item, {auto:true});
  assert.deepEqual(f.events,["parse","cache","parse-auto"]);
  assert.equal(f.notes.length,1);
  assert.match(f.status,/保留 Linux/);
});

test("auto import on a remote MCU asks before either sync or bind", async t => {
  const f = await fixture(t,remote);
  f.mode = "auto";
  await f.coordinator.detected([f.item], () => true);
  assert.deepEqual(f.events,["parse-auto","cache"]);
  assert.equal(f.notes.length,1);
  assert.equal(f.notes[0][1],"同步并绑定到这台 MCU");
});

test("delayed notification rejects replaced files without parsing the newer output", async t => {
  const f = await fixture(t,remote);
  f.replies.push(async () => {
    await fs.writeFile(f.file, Buffer.concat([f.bytes, Buffer.from([1])]));
    return "导入并同步到 一号车";
  });
  await assert.rejects(f.coordinator.detected([f.item], () => true),/已经更新/);
  assert.deepEqual(f.events,[]);
});

test("rechecking a target includes session, Host process, selection and returning to the same device", async t => {
  for (const variant of ["session", "instance", "roundtrip", "linux", "port"]) {
    const f = await fixture(t,remote);
    f.replies.push(() => {
      if (variant === "session") f.latest = workspace({...remote, session_id:"new"});
      if (variant === "instance") f.latest = {...workspace(remote),instance_id:"host-2"};
      if (variant === "roundtrip") { f.select({...remote,device_id:"car2"}); f.select(remote); }
      if (variant === "linux") f.latest = workspace({...remote, source_transport:"local_socket"});
      if (variant === "port") f.target.port = 9000;
      return "导入并同步到 一号车";
    });
    await f.coordinator.importLatest();
    assert.deepEqual(f.events,["parse","cache"],variant);
    assert.match(f.warnings[0],/保存在电脑/);
    assert.equal(f.notes.length,1);
  }
});

test("a stale bind cannot write after reconnect, recording start, or index replacement", async t => {
  for (const variant of ["session","recording","digest","artifact","profile","revision","edgeRevision"]) {
    const f = await fixture(t);
    await f.coordinator.importLatest();
    f.replies.push(() => {
      if (variant === "session") f.latest = workspace({...remote, session_id:"other"});
      if (variant === "recording") f.latest = {...workspace(remote),recording:{active:true}};
      if (variant === "revision") f.latest = {...workspace(remote),revision:5};
      if (variant === "edgeRevision") f.latest = workspace({...remote,edge_revision:8});
      if (variant === "digest") f.remoteIndex = {...f.index, digest:"f".repeat(64)};
      if (variant === "artifact") f.remoteIndex = {...f.index, artifact:"a".repeat(64)};
      if (variant === "profile") f.target.config = "other.toml";
      return "同步并绑定到这台 MCU";
    });
    f.select(remote);
    await waitFor(() => f.warnings.length);
    assert.deepEqual(f.events,["parse","cache"],variant);
  }
});

test("restored bindings, other Host profiles, offline and recording devices stay quiet", async t => {
  const f = await fixture(t);
  await f.coordinator.importLatest();
  f.select({...remote, active_index:digest});
  f.host.snapshot = {...workspace(remote),recording:{active:true}};
  f.coordinator.observe();
  f.target.port = 9001;
  f.select(remote);
  assert.equal(f.notes.length,0);
  f.target.port = 8765;
  f.select({...remote, source:"local"});
  assert.equal(f.notes[0][1],"绑定到这台 MCU");
  assert.deepEqual(f.events,["parse","cache"]);
});

test("an unavailable Host offers explicit offline inspection and no remembered import", async t => {
  const f = await fixture(t);
  f.runtime.ready = async () => { throw new Error("无法启动 Host"); };
  f.replies.push("离线查看");
  await f.coordinator.importLatest();
  await waitFor(() => f.events.length);
  assert.deepEqual(f.events,["offline"]);
  assert.match(f.errors[0],/无法启动 Host/);
  f.select(remote);
  assert.equal(f.notes.length,0);
});

test("repeated refreshes do not repeat a declined pending prompt, new MCU session permits a new choice", async t => {
  const f = await fixture(t);
  await f.coordinator.importLatest();
  f.select(remote);
  for (let i = 0; i < 5; i++) f.coordinator.observe();
  await turn();
  assert.equal(f.notes.length,1);
  f.select({...remote,session_id:"next"});
  assert.equal(f.notes.length,2);
  assert.deepEqual(f.events,["parse","cache"]);
});

test("a fast click on retry starts a new job and manual imports deduplicate later LOG updates", async t => {
  const f = await fixture(t);
  let attempts = 0;
  f.runtime.ready = async () => { if (++attempts === 1) throw new Error("Host 正在启动"); };
  f.replies.push("重试导入");
  await f.coordinator.importLatest();
  await waitFor(() => f.events.includes("cache"));
  assert.equal(attempts,2);
  assert.deepEqual(f.events,["parse","cache"]);
  await f.coordinator.detected([f.item], () => true);
  assert.equal(f.notes.length,0);
});
