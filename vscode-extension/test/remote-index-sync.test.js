const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");

const state = {};
const vscode = {
  EventEmitter: class {
    event() { return {dispose() {}}; }
    fire() {}
    dispose() {}
  },
  Uri: {joinPath: (base, file) => base + "/" + file},
  window: {
    createStatusBarItem: () => ({show() {}, dispose() {}}),
    showOpenDialog: async () => [],
    showQuickPick: async items => items[0],
    showInformationMessage: async (message, options, ...buttons) => {
      state.infos.push({message, options, buttons});
      if (!buttons.length) return undefined;
      const answer = state.infoAnswers.shift();
      return typeof answer === "function" ? answer(message, buttons) : answer;
    },
    showWarningMessage: async (message, options, ...buttons) => {
      state.warnings.push({message, options, buttons});
      return typeof state.warningReply === "function" ? state.warningReply(message) : state.warningReply;
    },
    showErrorMessage: async message => { state.errors.push(message); },
    setStatusBarMessage() {},
    withProgress: async (_options, task) => task({report() {}}),
  },
  commands: {registerCommand: () => ({dispose() {}})},
  StatusBarAlignment: {Right: 1},
  ProgressLocation: {Notification: 15},
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({get: (_key, fallback) => fallback}),
  },
};

class DashboardStub {
  constructor(_context, host) {
    this.host = host;
  }
  update() {}
  dispose() {}
  manage() {}
  companion() {}
}

const originalLoad = Module._load;
Module._load = function (name, parent, isMain) {
  if (name === "vscode") return vscode;
  return originalLoad.call(this, name, parent, isMain);
};
const dashboardPath = require.resolve("../dashboard");
const gatewayLogPath = require.resolve("../gateway-log");
const mcpPath = require.resolve("../mcp-controls");
require.cache[dashboardPath] = {
  id: dashboardPath, filename: dashboardPath, loaded: true, exports: {Dashboard: DashboardStub},
};
require.cache[gatewayLogPath] = {
  id: gatewayLogPath, filename: gatewayLogPath, loaded: true,
  exports: {installLogs: () => ({switchSession() {}, forwarding: false})},
};
require.cache[mcpPath] = {
  id: mcpPath, filename: mcpPath, loaded: true,
  exports: {install: () => ({actions: {}})},
};
const {GatewayWatch} = require("../gateway-watch");
Module._load = originalLoad;

const BUILD = "b".repeat(32);
const DIGEST = "a".repeat(64);

function makeIndex(overrides = {}) {
  return {
    digest: DIGEST,
    artifact: "c".repeat(64),
    build_id: BUILD,
    parser: 1,
    arch: "EM_ARM",
    endian: "little",
    bits: 32,
    variables: [{
      key: "k1", name: "speed", scope: "global", file: "main.c", line: 1,
      address: 0x20000000, size: 4, type_name: "float", readable: true, writable: true,
    }],
    ...overrides,
  };
}

function makeSnapshot({selected = "edge-1", buildId = BUILD, activeIndex = null, session = "session-1"} = {}) {
  return {
    type: "snapshot", instance_id: "host-1", workspace_id: "default", revision: 2,
    selected, devices: [
      {device_id: "edge-1", name: "一号车", source: "remote", transport: "remote", online: true,
        session_id: session, build_id: buildId, active_index: activeIndex, edge_revision: 1,
        min_period: 1, writes: {}},
      {device_id: "local-1", name: "COM12", source: "local", online: true, session_id: "usb-1",
        build_id: BUILD, active_index: null, min_period: 1, writes: {}},
    ],
    device_schemes: {}, watch: {}, plots: {}, recording: {active: false},
  };
}

function reply(status, json) {
  return {ok: status >= 200 && status < 300, status, json: async () => structuredClone(json)};
}

function setup(t, snapshot, index = makeIndex()) {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "smartcar-remote-index-"));
  fs.writeFileSync(path.join(temp, "firmware.elf"), "fake-elf");
  Object.assign(state, {
    snapshot, index, infoAnswers: [], warningReply: undefined, infos: [], warnings: [], errors: [],
    calls: [], indexCalls: [], edgeCalls: [], edgeReply: undefined,
  });
  const oldFetch = global.fetch;
  global.fetch = async (url, options = {}) => {
    const raw = url.split("/api/v1/")[1];
    const [route, queryText = ""] = raw.split("?");
    const method = (options.method || "GET").toUpperCase();
    const query = [...new URLSearchParams(queryText)];
    state.calls.push({route, query, method, body: options.body});
    if (route === "health") return reply(200, {
      service: "smartcar-debug", api_version: 1, mode: "host", mcu_handshake: "v2-direct",
      capabilities: ["workbench"],
    });
    if (route === "workspace" && method === "GET") return reply(200, state.snapshot);
    if (route === "latest") return reply(200, {});
    if (route === "indexes/elf") {
      state.indexCalls.push(options.body);
      return reply(200, state.index);
    }
    if (route === "indexes/edge/import") {
      state.edgeCalls.push({query, body: options.body, method});
      return reply(200, state.edgeReply ?? state.index);
    }
    if (route === `indexes/${state.index.digest}`) return reply(200, state.index);
    if (route === "workspace" && method === "POST") return reply(200, state.snapshot);
    return reply(404, {detail: "Not Found"});
  };
  const context = {
    subscriptions: [],
    globalStorageUri: {fsPath: temp},
    workspaceState: {get() {}, update: async () => {}},
  };
  const host = new GatewayWatch(context, async () => undefined, async () => {}, () => {});
  t.after(() => {
    for (const item of context.subscriptions) {
      try { item?.dispose?.(); } catch {}
    }
    global.fetch = oldFetch;
    fs.rmSync(temp, {recursive: true, force: true});
  });
  return {host, file: path.join(temp, "firmware.elf")};
}

test("ELF import asks before syncing parsed index to selected remote Edge", async t => {
  const {host, file} = setup(t, makeSnapshot());
  state.infoAnswers.push("同步到车端");
  await host.importArtifact(file);
  assert.equal(state.indexCalls.length, 1);
  assert.equal(state.edgeCalls.length, 1);
  assert.deepEqual(state.edgeCalls[0].query, [["device_id", "edge-1"], ["session_id", "session-1"]]);
  assert.equal(state.edgeCalls[0].body, JSON.stringify(state.index));
  assert.match(state.infos[0].message, /已解析 firmware\.elf.*一号车.*是否将索引同步到远端/);
  assert.deepEqual(state.infos[0].buttons, ["同步到车端", "暂不同步"]);
  assert.match(state.infos[1].message, /索引已同步到 一号车.*1 个变量字段/);
  assert.match(state.warnings[0].message, /如远端尚无该索引会先同步/);
  assert(!state.calls.some(call => call.route === "workspace" && call.method === "POST"));
});

test("declining remote sync uploads nothing and keeps binding separate", async t => {
  const {host, file} = setup(t, makeSnapshot());
  state.infoAnswers.push("暂不同步");
  await host.importArtifact(file);
  assert.equal(state.indexCalls.length, 1);
  assert.equal(state.edgeCalls.length, 0);
  assert.match(state.warnings[0].message, /如远端尚无该索引会先同步/);
});

test("local selected device and already-bound remote index do not prompt", async t => {
  const local = setup(t, makeSnapshot({selected: "local-1"}));
  await local.host.importArtifact(local.file);
  assert.equal(state.edgeCalls.length, 0);
  assert.equal(state.infos.length, 0);
  assert.match(state.warnings[0].message, /将索引绑定到 COM12/);

  const bound = setup(t, makeSnapshot({activeIndex: DIGEST}));
  await bound.host.importArtifact(bound.file);
  assert.equal(state.edgeCalls.length, 0);
  assert.equal(state.infos.length, 0);
  assert.equal(state.warnings.length, 0);
});

test("remote sync still offers a mismatched build as a cached candidate", async t => {
  const {host, file} = setup(t, makeSnapshot({buildId: "d".repeat(32)}));
  state.infoAnswers.push("同步到车端");
  await host.importArtifact(file);
  assert.equal(state.edgeCalls.length, 1);
  assert.match(state.warnings[0].message, /索引已导入供源码查询/);
});

test("remote sync aborts if the Edge session changes while the prompt is open", async t => {
  const {host, file} = setup(t, makeSnapshot());
  state.infoAnswers.push(() => {
    state.snapshot = makeSnapshot({session: "session-2"});
    return "同步到车端";
  });
  await assert.rejects(() => host.importArtifact(file), /会话已切换，已取消同步/);
  assert.equal(state.indexCalls.length, 1);
  assert.equal(state.edgeCalls.length, 0);
});

test("remote sync rejects a digest mismatch instead of reporting success", async t => {
  const {host, file} = setup(t, makeSnapshot());
  state.infoAnswers.push("同步到车端");
  state.edgeReply = makeIndex({digest: "e".repeat(64)});
  await assert.rejects(() => host.importArtifact(file), /与本地解析结果不一致/);
  assert.equal(state.edgeCalls.length, 1);
  assert(!state.infos.some(item => /索引已同步到/.test(item.message)));
});

test("registered application index allows offline ELF inspection, never pushes or offers to bind it",async t=>{
  const snapshot=makeSnapshot();
  snapshot.devices[0].source_transport="local_socket";
  const {host,file}=setup(t,snapshot);
  await host.importArtifact(file);
  assert.equal(state.indexCalls.length,1);
  assert.match(state.infos.at(-1).message,/自行注册/);
  assert.deepEqual(state.edgeCalls,[]);
  assert.deepEqual(state.warnings,[]);
  await assert.rejects(host.bindIndex(),/不支持绑定/);
  assert(!state.calls.some(x=>x.route==="indexes"||x.route==="workspace"&&x.method==="POST"));
});

test("a device that changes to registered mode during sync confirmation cannot receive an ELF",async t=>{
  const {host,file}=setup(t,makeSnapshot());
  state.infoAnswers.push(()=>{
    state.snapshot.devices[0].source_transport="local_socket";
    return "同步到车端";
  });
  await assert.rejects(host.importArtifact(file),/已取消同步/);
  assert.deepEqual(state.edgeCalls,[]);
});

test("one Edge address adds both MCU and Linux and the existing picker switches independent sessions and indexes",async t=>{
  const initial=makeSnapshot({selected:"local-1"});
  initial.devices=initial.devices.filter(d=>d.source==="local");
  const {host}=setup(t,initial);
  await host.refresh();
  const originalFetch=global.fetch, previous={...vscode.window};
  t.after(()=>Object.assign(vscode.window,previous));
  const mcu={...makeSnapshot({activeIndex:DIGEST}).devices[0],name:"一号车 · MCU",source_transport:"usb_cdc"};
  const linuxIndex=makeIndex({arch:"EM_SMARTCAR",build_id:"c".repeat(32),digest:"d".repeat(64),
    variables:[{name:"speed",file:"car.c",key:"k1",section:".registered",address:4,readable:true}]});
  const linux={...mcu,device_id:"edge-1-linux",name:"一号车 · Linux",source_transport:"local_socket",
    session_id:"program-1",active_index:linuxIndex.digest,build_id:linuxIndex.build_id};
  let picks, select=linux.device_id;
  const status=[],changes=[],joins=[],answers=["board.example:8765","一号车"];
  vscode.window.showInputBox=async()=>answers.shift();
  vscode.window.setStatusBarMessage=message=>status.push(message);
  vscode.window.showQuickPick=async items=>{
    if(items[0].label==="加入新车端")return items[0];
    picks=items;
    return items.find(i=>i.device.device_id===select);
  };
  global.fetch=async (url,options={})=>{
    const route=url.split("/api/v1/")[1];
    if(route==="edges"){
      if(options.method!=="POST")return reply(200,[]);
      joins.push(JSON.parse(options.body));
      state.snapshot={...state.snapshot,devices:[...state.snapshot.devices,mcu,linux],
        connected_device:mcu.device_id,connected_devices:[mcu.device_id,linux.device_id]};
      return reply(200,state.snapshot);
    }
    if(route==="workspace" && options.method==="POST") {
      const command=JSON.parse(options.body);
      assert.equal(command.action,"select");
      changes.push(command.device_id);
      state.snapshot={...state.snapshot,selected:command.device_id,revision:state.snapshot.revision+1};
      return reply(200,state.snapshot);
    }
    if(route==="indexes/"+linuxIndex.digest)return reply(200,linuxIndex);
    if(route==="latest")return reply(200,{
      [mcu.device_id]:{session_id:mcu.session_id,values:{k1:57}},
      [linux.device_id]:{session_id:linux.session_id,values:{k1:99}},
    });
    return originalFetch(url,options);
  };
  await host.joinEdge();
  assert.deepEqual(joins,[{endpoint:"https://board.example:8765",alias:"一号车"}]);
  assert.equal(host.selected().device_id,mcu.device_id);
  assert.equal(host.index.digest,DIGEST);
  assert.equal(host.latest.k1,57);
  assert.match(status.at(-1),/2 台设备.*切换设备/);
  await host.select();
  assert.equal(picks.find(i=>i.device.device_id===mcu.device_id).description,"远程车端 · MCU · USB CDC");
  assert.equal(picks.find(i=>i.device.device_id===linux.device_id).description,"远程车端 · Linux 程序");
  assert.equal(host.selected().session_id,linux.session_id);
  assert.equal(host.index.digest,linuxIndex.digest);
  assert.equal(host.latest.k1,99);
  assert.equal(host.registered,true);
  await assert.rejects(host.bindIndex(),/不支持绑定/);
  select=mcu.device_id;
  await host.select();
  assert.equal(host.registered,false);
  assert.equal(host.latest.k1,57);
  assert.deepEqual(changes,[mcu.device_id,linux.device_id,mcu.device_id]);
  assert.equal(joins.length,1);
});
