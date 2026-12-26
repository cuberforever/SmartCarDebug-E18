// VS Code command-layer tests: real extension.js + gateway-watch.js, mocked
// VS Code host + HTTP boundary.  The frontend Dashboard/webview is stubbed so
// this file stays independent of the browser/UI design work and of the real
// VS Code host.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");

const vscodeMock = {};
const originalLoad = Module._load;
Module._load = function (name, parent, isMain) {
  if (name === "vscode") return vscodeMock;
  return originalLoad.call(this, name, parent, isMain);
};

const dashboardStub = {last: null};
class DashboardStub {
  constructor(context, host) {
    this.host = host;
    this.visible = false;
    this.log = undefined;
    this.opened = [];
    dashboardStub.last = this;
  }
  update() {}
  dispose() {}
  manage() {}
  quickLog() {}
  openAnnotation(target) {this.opened.push(target); return Promise.resolve();}
}
const dashboardPath = require.resolve("../dashboard");
require.cache[dashboardPath] = {
  id: dashboardPath, filename: dashboardPath, loaded: true, exports: {Dashboard: DashboardStub},
};
const gatewayLogPath = require.resolve("../gateway-log");
require.cache[gatewayLogPath] = {
  id: gatewayLogPath, filename: gatewayLogPath, loaded: true,
  exports: {installLogs: () => ({switchSession() {}, forwarding: false})},
};
const extension = require("../extension");

const DIGEST = "a".repeat(64);
const BUILD = "b".repeat(32);

test("package.json exposes compact controls and the bottom panel", () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "package.json"), "utf8"));
  const commands = pkg.contributes.commands;
  const byId = new Map(commands.map((item) => [item.command, item]));
  assert.equal(pkg.contributes.views["smartcar-monitor"][0].id,"smartcar.watch");
  for(const name of ["annotate","annotateAtCursor","refreshAnnotations","plot","vofa","mcpGrant","mcpStatus","mcpRevoke"])
    assert(!byId.has("rt1064Agent.gateway."+name));
  for (const name of ["generateAnnotation","generateAnnotations","annotationJobs"])
    assert.ok(byId.has("rt1064Agent.gateway."+name));
  for(const name of ["Start","Stop","Copy","Configure"])
    assert.ok(commands.some(c=>(c.command||c)==="rt1064Agent.gateway.mcp"+name));
  for (const old of ["elfAddress.loadIndex", "elfAddress.openDeclaration", "rt1064Agent.gateway.add",
    "rt1064Agent.gateway.write", "rt1064Agent.gateway.schemes", "rt1064Agent.gateway.logStop"]) {
    assert.ok(byId.has(old), old);
  }
  assert.ok(pkg.contributes.menus["view/title"].some(item=>item.command==="rt1064Agent.gateway.open"));
  assert.equal(pkg.main, "./extension.js");
  assert.ok(pkg.activationEvents.includes("onView:smartcar.debug"));
  // Real VS Code appends theme classes (vscode-dark/vscode-light) to <body>.
  // The annotation bootstrap must test the class token, not exact className.
  const uiScript = fs.readFileSync(path.join(__dirname, "..", "ui", "workbench.js"), "utf8");
  assert.ok(uiScript.includes('document.body.classList.contains("annotation-page")'));
  assert.equal(/document\.body\.className\s*===\s*["']annotation-page["']/.test(uiScript), false);
});

test("annotation commands · CodeLens, QuickPick, Hover, cursor flow and legacy fallback", async (t) => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "smartcar-annotation-command-"));
  const oldFetch = global.fetch;
  t.after(() => {
    global.fetch = oldFetch;
    try {fs.rmSync(temp, {recursive: true, force: true});} catch {}
  });

  let health = {
    service: "smartcar-debug", api_version: 1, mode: "host", mcu_handshake: "v2-direct",
    capabilities: ["workbench", "annotations"],
  };
  const index = {
    digest: DIGEST, build_id: BUILD,
    variables: [
      {key: "k1", name: "speed_left", file: "main.c", type_name: "float", scope: "global",
        line: 1, address: 0x20000000, size: 4, encoding: "float", readable: true, writable: true},
      {key: "k2", name: "drive_mode", file: "main.c", type_name: "int", scope: "global",
        line: 2, address: 0x20000004, size: 4, encoding: "unsigned", readable: true, writable: true},
    ],
  };
  const snapshot = {
    selected: "dev", revision: 0,
    devices: [{device_id: "dev", name: "dev", online: true, session_id: "s1",
      active_index: DIGEST, build_id: BUILD, min_period: 20, writes: {}}],
    watch: {dev: {k1: 20}}, plots: {dev: {}},
  };
  const annotated = {
    build_id: BUILD, var_key: "k1", display_name: "左轮速度",
    description: "左侧轮速，*参考* <b>x</b>", unit: "cm/s", range: {min: 0, max: 200},
    enum_labels: {"0": "IDLE", "1": "RUN"}, tags: ["速度", "左轮"],
    provenance: "manual", confidence: null, author: "local",
    created_at: 1700000000000, updated_at: 1700000000000, revision: 2,
  };

  const calls = [];
  let annotationListCalls = 0;
  const reply = (status, json) => ({
    ok: status >= 200 && status < 300, status,
    json: async () => structuredClone(json),
  });
  global.fetch = async (url, options = {}) => {
    const route = url.split("/api/v1/")[1];
    const method = (options.method || "GET").toUpperCase();
    const body = options.body ? JSON.parse(options.body) : undefined;
    calls.push({route, method, body});
    if (route === "health") return reply(200, health);
    if (route === "workspace") return reply(200, snapshot);
    if (route === "latest") return reply(200, {dev: {session_id: "s1", values: {k1: 12.5}}});
    if (route === `indexes/${DIGEST}`) return reply(200, index);
    if (route.startsWith("annotations?")) {
      annotationListCalls += 1;
      return reply(200, {items: [{annotation: annotated, variable: null}], total: 1,
        limit: 500, offset: 0, has_more: false});
    }
    return reply(404, {detail: "Not Found"});
  };

  const state = {
    commands: new Map(), codeLens: null, hover: null,
    infos: [], errors: [], warnings: [], status: [], lastPick: undefined, quickPick: undefined,
  };
  const disposable = () => ({dispose() {}});
  Object.assign(vscodeMock, {
    Range: class {
      constructor(startLine, startChar, endLine, endChar) {
        this.start = {line: startLine, character: startChar};
        this.end = {line: endLine, character: endChar};
      }
    },
    Position: class {constructor(line, character) {this.line = line; this.character = character;}},
    CodeLens: class {constructor(range, command) {this.range = range; this.command = command;}},
    MarkdownString: class {constructor(value = "") {this.value = value; this.supportHtml = false;}},
    Hover: class {constructor(contents, range) {this.contents = contents; this.range = range;}},
    EventEmitter: class {
      constructor() {this.listeners = [];}
      get event() {return (listener) => {this.listeners.push(listener); return disposable();};}
      fire(...args) {for (const listener of [...this.listeners]) listener(...args);}
      dispose() {this.listeners = [];}
    },
    StatusBarAlignment: {Right: 1},
    languages: {
      registerCodeLensProvider(selector, provider) {state.codeLens = provider; return disposable();},
      registerHoverProvider(selector, provider) {state.hover = provider; return disposable();},
    },
    commands: {
      registerCommand(name, fn) {state.commands.set(name, fn); return disposable();},
      executeCommand: async (name, ...args) => state.commands.get(name)?.(...args),
    },
    window: {
      createStatusBarItem: () => ({text: "", tooltip: "", command: "", show() {}, dispose() {}}),
      showErrorMessage: async (message) => {state.errors.push(String(message));},
      showInformationMessage: async (message, ...items) => {state.infos.push(String(message)); return items[0];},
      showWarningMessage: async (message, ...items) => {state.warnings.push(String(message)); return items[0];},
      setStatusBarMessage: (message) => {state.status.push(String(message));},
      showQuickPick: async (items) => {state.lastPick = items; return state.quickPick;},
      activeTextEditor: undefined,
    },
    workspace: {
      onDidChangeConfiguration: () => ({dispose(){}}),
      getConfiguration: () => ({get: (key, fallback) => fallback}),
      workspaceFolders: [],
    },
  });

  const workspaceState = new Map();
  const context = {
    globalState: {get: (_, fallback) => fallback},
    subscriptions: [],
    globalStorageUri: {fsPath: temp},
    workspaceState: {
      get: (key, fallback) => workspaceState.has(key) ? workspaceState.get(key) : fallback,
      update: async (key, value) => {workspaceState.set(key, value);},
    },
  };
  t.after(() => {
    for (const sub of context.subscriptions) {
      try {sub?.dispose?.();} catch {}
    }
    extension.deactivate();
  });

  const waitFor = async (predicate, timeout = 4000) => {
    const start = Date.now();
    while (Date.now() - start < timeout) {
      if (predicate()) return;
      await new Promise((resolve) => setTimeout(resolve, 15));
    }
    throw new Error("waitFor timeout");
  };

  extension.activate(context);
  const dashboard = dashboardStub.last;
  const host = dashboard.host;
  assert.ok(state.codeLens, "CodeLens provider registered");
  assert.ok(state.hover, "Hover provider registered");
  const document = {
    fileName: path.join(temp, "main.c"), lineCount: 3,
    lineAt: (line) => ({text: ["float speed_left;", "int drive_mode;", "LOG(\"x\");"][line] ?? ""}),
    getText: () => "",
  };
  await waitFor(() => host.index?.digest === DIGEST && !host.refreshing);
  await host.refresh();
  await waitFor(() => host.annotationCache?.loaded === true && Object.keys(host.latest).length === 1 &&
    state.codeLens.provideCodeLenses(document).length > 0);

  // --- commands registered by extension + gateway-watch --------------------
  for (const name of ["rt1064Agent.gateway.annotateAtCursor", "rt1064Agent.gateway.annotate",
    "rt1064Agent.gateway.refreshAnnotations", "elfAddress.selectVariable"]) {
    assert.ok(state.commands.has(name), name);
  }

  // --- CodeLens: annotated k1 (annotation, address, watch) -----------------
  const lenses = state.codeLens.provideCodeLenses(document);
  const line0 = lenses.filter((lens) => lens.range.start.line === 0);
  assert.equal(line0.length,2);
  assert.equal(line0[0].command.command,"elfAddress.openDeclaration");
  assert.match(line0[0].command.title,/左轮速度 · cm\/s.*speed_left/);
  assert.equal(line0[1].command.title,"＋ 手动监看");

  // --- CodeLens: unannotated k2 (address + watch + add annotation) --------
  const line1 = lenses.filter((lens) => lens.range.start.line === 1);
  assert.equal(line1.length, 2, line1.map((lens) => lens.command.title).join(" | "));
  assert.equal(line1[0].command.title, "$(symbol-field) 0x20000004  drive_mode");
  assert.equal(line1[1].command.command, "elfAddress.watchDeclaration");
  assert.equal(line1[1].command.title, "＋ 手动监看");
  // --- QuickPick: raw name, Chinese name, tags and file are searchable -----
  state.quickPick = undefined;
  await state.commands.get("elfAddress.selectVariable")();
  const pick = state.lastPick;
  assert.equal(pick.length, 2);
  const pickK1 = pick.find((item) => item.variable.key === "k1");
  const pickK2 = pick.find((item) => item.variable.key === "k2");
  assert.equal(pickK1.label, "左轮速度");
  assert.match(pickK1.description, /speed_left/);
  assert.match(pickK1.description, /单位 cm\/s/);
  assert.match(pickK1.description, /左侧轮速/);
  assert.match(pickK1.description, /IDLE/);
  assert.match(pickK1.description, /RUN/);
  assert.match(pickK1.description, /0x20000000/);
  assert.match(pickK1.detail, /main\.c:1/);
  assert.match(pickK1.detail, /#速度/);
  assert.match(pickK1.detail, /#左轮/);
  assert.equal(pickK2.label, "drive_mode");
  assert.doesNotMatch(pickK2.description, /单位/);
  assert.doesNotMatch(pickK2.detail, /#/);
  // The physical unit comes only from annotation.unit; the index has no such
  // unit field in our fixture, and nothing is fabricated for k2.

  // --- Hover: cached annotation + current value, no HTTP -------------------
  const callsBeforeHover = calls.length;
  const hover = state.hover.provideHover(document, new vscodeMock.Position(0, 12));
  assert.ok(hover, "annotated variable has hover");
  const hoverText = hover.contents.value;
  assert.match(hoverText, /左轮速度/);
  assert.match(hoverText, /左侧轮速，\\\*参考\\\* \\<b\\>x\\<\/b\\>/);
  assert.match(hoverText, /单位：cm\/s/);
  assert.match(hoverText, /参考范围：最小 0，最大 200/);
  assert.match(hoverText, /#速度/);
  assert.match(hoverText, /0 → IDLE/);
  assert.match(hoverText, /1 → RUN/);
  assert.match(hoverText, /当前值：12\.5/);
  assert.equal(state.hover.provideHover(document, new vscodeMock.Position(1, 8)), undefined);
  assert.equal(calls.length, callsBeforeHover, "Hover must not issue HTTP or add subscriptions");

  // --- annotate command: validates target then opens the editor hook ------
  const target1 = {build_id: BUILD, index_digest: DIGEST, var_key: "k1"};
  dashboard.opened.length = 0;
  await state.commands.get("rt1064Agent.gateway.annotate")(target1);
  assert.deepEqual(dashboard.opened, [target1]);
  assert.deepEqual(state.errors, []);

  // --- annotateAtCursor: resolves cursor variable against the index --------
  vscodeMock.window.activeTextEditor = {
    document, selection: {active: {line: 0, character: 12}},
  };
  dashboard.opened.length = 0;
  await state.commands.get("rt1064Agent.gateway.annotateAtCursor")();
  assert.deepEqual(dashboard.opened, [target1]);
  // The contributed "查看或编辑变量标注" command is also reachable from the
  // command palette without arguments: fall back to the cursor variable.
  dashboard.opened.length = 0;
  await state.commands.get("rt1064Agent.gateway.annotate")();
  assert.deepEqual(dashboard.opened, [target1]);
  vscodeMock.window.activeTextEditor = undefined;

  // --- refreshAnnotations command: refetches and reports -------------------
  state.status.length = 0;
  const beforeRefresh = annotationListCalls;
  await state.commands.get("rt1064Agent.gateway.refreshAnnotations")();
  assert.equal(annotationListCalls, beforeRefresh + 1);
  assert.ok(state.status.some((message) => message.includes("变量标注已刷新")));
  assert.equal(host.annotationSummary("k1").display_name, "左轮速度");

  // Only a trusted, active index with a blank annotation gets an AI lens.
  health.capabilities.push("annotation_ai");
  vscodeMock.workspace.isTrusted = true;
  await host.refresh(true);
  const generated=[];
  const realRun=host.annotationAI.run;
  host.annotationAI.run=async (mode,target)=>generated.push({mode,target});
  const aiLenses=state.codeLens.provideCodeLenses(document).filter(l=>l.command.command==="rt1064Agent.gateway.generateAnnotation");
  assert.equal(aiLenses.length,1);
  assert.equal(aiLenses[0].range.start.line,1);
  const aiTarget={build_id:BUILD,index_digest:DIGEST,var_key:"k2"};
  await state.commands.get(aiLenses[0].command.command)(...aiLenses[0].command.arguments);
  vscodeMock.window.activeTextEditor={document,selection:{active:{line:1,character:8}}};
  await state.commands.get("rt1064Agent.gateway.generateAnnotation")();
  await state.commands.get("rt1064Agent.gateway.generateAnnotations")();
  await state.commands.get("rt1064Agent.gateway.annotationJobs")();
  assert.deepEqual(generated,[{mode:"single",target:aiTarget},{mode:"single",target:aiTarget},
    {mode:"batch",target:undefined},{mode:"recent",target:undefined}]);
  host.annotationAI.run=realRun;
  vscodeMock.window.activeTextEditor=undefined;

  // --- old gateway without the annotations capability ----------------------
  health = {service: "smartcar-debug", api_version: 1, mode: "host", mcu_handshake: "v2-direct",
    capabilities: ["workbench"]};
  await host.refresh(true);
  assert.equal(host.annotationAvailable, false);
  assert.equal(host.annotationSummary("k1"), null);
  const annotationCallsBeforeLegacy = annotationListCalls;
  const legacyLenses = state.codeLens.provideCodeLenses(document);
  assert.equal(legacyLenses.filter((lens) => lens.range.start.line === 0).length, 2);
  assert.equal(legacyLenses.filter((lens) => lens.range.start.line === 1).length, 2);
  assert.ok(legacyLenses.every((lens) => !/标注|左轮速度/.test(lens.command.title)));
  assert.equal(state.hover.provideHover(document, new vscodeMock.Position(0, 12)), undefined);
  await state.commands.get("elfAddress.selectVariable")();
  assert.equal(state.lastPick.find((item) => item.variable.key === "k1").label, "speed_left");

  dashboard.opened.length = 0;
  state.errors.length = 0;
  await state.commands.get("rt1064Agent.gateway.annotate")(target1);
  assert.equal(dashboard.opened.length, 0);
  assert.ok(state.errors.some((message) => /未启用变量标注/.test(message)));
  state.infos.length = 0;
  await state.commands.get("rt1064Agent.gateway.refreshAnnotations")();
  assert.ok(state.infos.some((message) => /未启用变量标注/.test(message)));
  assert.equal(annotationListCalls, annotationCallsBeforeLegacy);

  // A Linux catalog uses logical slot ids. Never label them as raw addresses
  // in CodeLens, quick picks or clipboard actions.
  const registered=path.join(temp,"registered.json");
  fs.writeFileSync(registered,JSON.stringify({
    arch:"EM_SMARTCAR",digest:"e".repeat(64),
    variables:[{...index.variables[0],section:".registered",address:28}]
  }));
  vscodeMock.window.showOpenDialog=async()=>[{fsPath:registered}];
  await state.commands.get("elfAddress.loadIndex")();
  const registeredLenses=state.codeLens.provideCodeLenses(document);
  assert.match(registeredLenses[0].command.title,/注册槽位 #7/);
  assert.doesNotMatch(registeredLenses[0].command.title,/0x0000001C/);
  await state.commands.get("elfAddress.selectVariable")();
  assert.match(state.lastPick[0].description,/注册槽位 #7/);
  const clipboard=[];
  vscodeMock.env={clipboard:{writeText:async text=>clipboard.push(text)}};
  vscodeMock.window.activeTextEditor={document,selection:{active:{line:0,character:12}}};
  await state.commands.get("elfAddress.copyAtCursor")();
  assert.deepEqual(clipboard,[]);
  assert.match(state.infos.at(-1),/不提供原生地址/);
  assert(!registeredLenses.some(lens=>lens.command.command==="elfAddress.watchDeclaration"));
  const localCalls=calls.length;
  await state.commands.get("elfAddress.useDeviceIndex")();
  const restored=state.codeLens.provideCodeLenses(document);
  assert.match(restored[0].command.title,/0x20000000/);
  assert(restored.some(lens=>lens.command.command==="elfAddress.watchDeclaration"));
  assert.equal(calls.length,localCalls,"device index restore uses the existing cache");
});
