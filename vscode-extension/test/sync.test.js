// Group-based Watch/LOG sync without VS Code or a running gateway.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const Module = require("node:module");

test("CodeLens, monitor and LOG state follow current scheme groups", async t => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "smartcar-sync-"));
  const state = new Map(), commands = new Map(), errors = [], calls = [];
  const dispose = () => ({dispose(){}});
  const logLines = [];
  let provider, dashboard, monitorProvider, monitorMessages = [], lensFires = 0;
  const mock = {
    Uri:{joinPath:(base, file) => base + "/" + file},
    Range: class {constructor(line){this.line = line;}},
    CodeLens: class {constructor(range, command){this.range = range;this.command = command;}},
    EventEmitter: class {
      constructor(){this.listeners = [];}
      event = fn => {this.listeners.push(fn);return dispose();};
      fire(){for(const fn of this.listeners)fn();}
      dispose(){}
    },
    languages:{registerCodeLensProvider(_, value){
      provider = value;
      value.onDidChangeCodeLenses?.(() => {lensFires++;});
      return dispose();
    }},
    window:{
      registerWebviewViewProvider(id, value){
        if(id === "smartcar.debug")dashboard = value;
        else if(id === "smartcar.watch")monitorProvider = value;
        return dispose();
      },
      createOutputChannel:name => ({...dispose(), show(){}, clear(){}, appendLine(line){
        if(name==="MCU 日志")logLines.push(line);
      }}),
      createStatusBarItem:() => ({...dispose(), show(){}}),
      showQuickPick:async items => items[0],
      showErrorMessage:m => errors.push(m),
      showWarningMessage:async () => undefined,
      setStatusBarMessage(){},
    },
    commands:{
      registerCommand(name, fn){commands.set(name, fn);return dispose();},
      executeCommand:async (name, ...args) => commands.get(name)?.(...args),
      getCommands:async () => [],
    },
    env:{clipboard:{writeText:async () => {}}},
    StatusBarAlignment:{Right:1},
    workspace:{
      isTrusted:true,
      workspaceFolders:[{uri:{fsPath:"D:/work/SmartCarDebug-E18"}}],
      getConfiguration:() => ({get:(_, fallback) => fallback}),
      onDidChangeConfiguration:() => dispose(),
      findFiles:async () => [],
    },
  };
  const originalLoad = Module._load, http = global.fetch;
  const ctx = {subscriptions:[], globalStorageUri:{fsPath:dir},
    globalState:{get:(_, fallback) => fallback},
    workspaceState:{get:(key, fallback) => state.get(key) ?? fallback, update:async (key, val) => state.set(key, val)}};
  t.after(() => {
    for(const sub of ctx.subscriptions)sub.dispose();
    Module._load = originalLoad;
    global.fetch = http;
    fs.rmSync(dir, {recursive:true, force:true});
  });
  Module._load = function(name, ...args){return name === "vscode" ? mock : originalLoad.call(this, name, ...args);};

  const key = "serial-1";
  const index = {digest:"a".repeat(64), build_id:"b", artifact:"axf",
    variables:[{key:"p", name:"a", scope:"global", file:"main.c", line:1, address:0x20000034,
      size:4, readable:true, writable:true, type_name:"unsigned"}]};
  const device = {device_id:key, session_id:"s", active_index:index.digest, online:true,
    name:"CDC", min_period:1, writes:{}, build_id:"b", source:"local"};
  const snap = {type:"snapshot", instance_id:"host-1", workspace_id:"default", revision:1,
    selected:key, devices:[device], watch:{[key]:{}}, plots:{[key]:{}}, mcp_allowed:{},
    device_schemes:{[key]:{names:["日常"], active:"日常", active_id:"sch_1", build_id:"b",
      groups_revision:0, groups:[]}}};
  const tempWatch = {}, logState = {temporary:[], temporary_rules:null, persistent:[], schemes:{},
    imported:true};
  const site = {id:1, key:"100:2", file_key:100, line:2, source:"main.c", format:'E18 counter=%lu'};

  const logView = () => {
    const groups = snap.device_schemes[key].groups.map(group => {
      const matched = (group.log_sites || []).includes(site.key) ? [site.id] : [];
      return {...group, matched_sites:matched, missing_sites:[], site_ids:matched, period_ms:group.log_period_ms ?? 100,
        alarm:group.log_alarm === true, state:(group.log_sites || []).length ? "ready" : "empty"};
    });
    const groupSites = [...new Set(groups.filter(g => g.log_enabled !== false).flatMap(g => g.site_ids))];
    return {device_id:key, session_id:"s", build_id:"b", online:true, supported:true,
      sites:logState.imported ? [site] : [], active:groupSites,
      rules:groupSites.map(id => [site.file_key, site.line, id, 100, false]),
      persistent:logState.persistent, temporary:logState.temporary, group_sites:groupSites,
      groups, merged:{count:groupSites.length, limit:48, over_limit:false, sites:{}},
      temporary_rules:logState.temporary_rules, active_scheme:"日常", schemes:logState.schemes,
      records:logState.temporary.length ? [{session_id:"s",boot_id:1,revision:1,
        sequence:1,source_us:500000,site:1,text:"counter=1"}] : [], error:null, stats:{}};
  };

  global.fetch = async (url, opts) => {
    const route = url.split("/api/v1/")[1];
    const body = opts?.body && typeof opts.body === "string" ? JSON.parse(opts.body) : null;
    const reply = json => ({ok:true, status:200, json:async () => json});
    if(route === "health")return reply({service:"smartcar-debug", api_version:1, mode:"host",
      mcu_handshake:"v2-direct", capabilities:["annotations","log_groups"]});
    if(route.startsWith("indexes/"))return reply(index);
    if(route === "latest")return reply({});
    if(route.startsWith("logs?"))return reply(logView());
    if(route === "logs"){
      calls.push("logs:" + body.action);
      if(body.action === "select"){
        if(body.persistent){
          logState.persistent = [...body.sites];
          if(body.scheme)logState.schemes[body.scheme] = {sites:[...body.sites], period_ms:body.period_ms, alarm:body.alarm};
        }else{
          logState.temporary = [...body.sites];
          logState.temporary_rules = body.sites.length ? {sites:[...body.sites], period_ms:body.period_ms, alarm:body.alarm} : null;
        }
      }else if(body.action === "import"){
        logState.imported = true;
      }
      return reply(logView());
    }
    if(route === "workspace" && (opts?.method || "GET") === "GET")return reply(snap);
    if(route === "workspace" && opts?.method === "POST"){
      calls.push("workspace:" + body.action);
      if(body.action === "watch_temporary"){
        assert.equal(body.shared,true);
        if(body.period == null)delete tempWatch[body.key];else tempWatch[body.key] = body.period;
        return reply({type:"temporary_watch", device_id:key, session_id:"s", entries:tempWatch});
      }
      if(body.action === "groups_apply"){
        snap.device_schemes[key].groups = body.groups;
        snap.device_schemes[key].groups_revision = (snap.device_schemes[key].groups_revision || 0) + 1;
        snap.revision++;
        return reply(snap);
      }
      snap.revision++;
      return reply(snap);
    }
    return reply({});
  };

  const extension = require("../extension");
  extension.activate(ctx);
  const host = dashboard.host;
  for(let i = 0; i < 100; i++){
    if(host.snapshot && host.index && state.get("elfAddress.indexPath"))break;
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  await host.refresh();
  snap.device_schemes[key].manual_watch=tempWatch;
  tempWatch.p=35;
  await host.refresh();
  assert.equal(host.rows()[0].temporary,35);
  delete tempWatch.p;
  await host.refresh();
  assert.deepEqual(host.rows(),[]);
  const base = {visible:true, onDidChangeVisibility:() => dispose(), onDidDispose(){},
    webview:{asWebviewUri:p => p, onDidReceiveMessage:() => dispose(),
      postMessage:async message => {monitorMessages.push(message);return true;}}};
  monitorProvider.resolveWebviewView(base);
  for(let i=0;i<80;i++){
    if(monitorMessages.filter(message=>message.state).at(-1)?.state.sites?.length)break;
    await new Promise(resolve=>setTimeout(resolve,25));
  }
  const logMonitorState=monitorMessages.filter(message=>message.state).at(-1)?.state;
  assert.equal(logMonitorState.sites.length,1);
  assert.ok(Array.isArray(logMonitorState.logGroups));
  assert.ok(Array.isArray(logMonitorState.rules));

  const line = 0;
  const document = {
    fileName:"D:/work/SmartCarDebug-E18/E18/user/src/main.c",
    lineCount:60,
    lineAt:i => ({text:i === line ? "volatile uint32_t a;" : i === 1 ? 'LOG("x");' : ""}),
  };
  const codeLens = async match => {
    for(let i = 0; i < 80; i++){
      const lens = provider.provideCodeLenses(document).find(match);
      if(lens)return lens;
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    throw new Error("CodeLens not available");
  };
  const waitLensFire = async after => {
    for(let i = 0; i < 80; i++){
      if(lensFires > after)return;
      await new Promise(resolve => setTimeout(resolve, 20));
    }
    throw new Error("CodeLens refresh was not fired");
  };
  const watchLens = await codeLens(lens => lens.command.command === "elfAddress.watchDeclaration");
  assert.equal(watchLens.command.title, "＋ 手动监看");

  let fires = lensFires;
  await mock.commands.executeCommand(watchLens.command.command, ...watchLens.command.arguments);
  await waitLensFire(fires);
  await codeLens(lens => lens.command.title === "✓ 手动监看中");
  let groups = snap.device_schemes[key].groups;
  assert.deepEqual(groups,[]);
  assert.deepEqual(tempWatch,{p:20});
  assert(!calls.includes("workspace:groups_apply"));
  const monitorState = monitorMessages.filter(message => message.state).at(-1)?.state;
  assert(monitorState && monitorState.rows.some(row => row.key === "p"), JSON.stringify(monitorMessages.at(-1)));

  const activeWatch = await codeLens(lens => lens.command.title === "✓ 手动监看中");
  fires = lensFires;
  await mock.commands.executeCommand(activeWatch.command.command, ...activeWatch.command.arguments);
  await waitLensFire(fires);
  await codeLens(lens => lens.command.title === "＋ 手动监看");
  assert.deepEqual(tempWatch,{});
  assert.deepEqual(snap.device_schemes[key].groups,[]);
  await dashboard.group({action:"group",name:"日志组"});
  const selectedGroup=snap.device_schemes[key].groups[0];
  selectedGroup.variables.p=40;
  await dashboard.group({action:"groupSettings",group:selectedGroup.id,enabled:true});
  assert.equal(snap.device_schemes[key].groups[0].log_enabled,false);
  assert.equal(host.rows()[0].persistent,40);
  const before=calls.length;
  await mock.commands.executeCommand(watchLens.command.command,...watchLens.command.arguments);
  assert.deepEqual(tempWatch,{p:20});
  await mock.commands.executeCommand(watchLens.command.command,...watchLens.command.arguments);
  assert.deepEqual(tempWatch,{});
  assert.equal(host.rows()[0].persistent,40);
  assert.deepEqual(selectedGroup.variables,{p:40});
  assert(!calls.slice(before).includes("workspace:groups_apply"));

  const logLens = await codeLens(lens => lens.command.command === "rt1064Agent.gateway.quickLog");
  assert.equal(logLens.command.title, "＋ 订阅 LOG");
  fires = lensFires;
  await mock.commands.executeCommand(logLens.command.command, ...logLens.command.arguments);
  await waitLensFire(fires);
  await codeLens(lens => lens.command.title === "✓ 已订阅 LOG");
  assert.deepEqual(logState.temporary, [1]);
  const activeLog = await codeLens(lens => lens.command.title === "✓ 已订阅 LOG");
  assert.equal(logLines.filter(line=>line.endsWith("counter=1")).length,1);
  fires = lensFires;
  await mock.commands.executeCommand(activeLog.command.command, ...activeLog.command.arguments);
  await waitLensFire(fires);
  await codeLens(lens => lens.command.title === "＋ 订阅 LOG");
  assert.deepEqual(logState.temporary, []);

  const groupId = snap.device_schemes[key].groups[0].id;
  await dashboard.logToggle(1, true);
  mock.window.showQuickPick=async (items,options)=>{
    assert.equal(options.canPickMany,true);
    assert.deepEqual(items.map(i=>i.picked),[false]);
    return items;
  };
  await dashboard.editMembership({action:"logMembership",key:1,scope:dashboard.scope});
  assert.deepEqual(snap.device_schemes[key].groups[0].log_sites, ["100:2"]);
  assert.deepEqual(logState.temporary, [1]);
  fires = lensFires;
  await dashboard.logSaveGroup({group:groupId, period:135, alarm:true});
  groups = snap.device_schemes[key].groups;
  assert.deepEqual(groups[0].log_sites, ["100:2"]);
  assert.equal(groups[0].log_period_ms, 135);
  assert.equal(groups[0].log_alarm, true);
  assert.deepEqual(logState.temporary, [1]);
  await dashboard.logTempSettings({period:77, alarm:true});
  assert.deepEqual(logState.temporary, [1]);
  assert.equal(logState.temporary_rules.period_ms, 77);
  assert.equal(logState.temporary_rules.alarm, true);
  assert.deepEqual(snap.device_schemes[key].groups[0].log_sites, ["100:2"]);
  assert.equal(snap.device_schemes[key].groups[0].log_period_ms, 135);
  assert.equal(groups[0].log_enabled,false);
  await codeLens(lens => lens.command.command === "rt1064Agent.gateway.quickLog" && lens.command.title === "✓ 已订阅 LOG");

  await dashboard.logToggle(1, false);
  assert.deepEqual(logState.temporary,[]);
  assert.deepEqual(snap.device_schemes[key].groups[0].log_sites, ["100:2"]);
  await dashboard.group({action:"group",name:"第二组"});
  mock.window.showQuickPick=async (items,options)=>{
    assert.equal(options.canPickMany,true);
    assert.deepEqual(items.map(i=>i.picked),[true,false]);
    return items;
  };
  const assign=(action,key)=>dashboard.editMembership({action,key,scope:dashboard.scope});
  await assign("membership","p");
  await assign("logMembership",1);
  groups=snap.device_schemes[key].groups;
  assert.equal(groups[0].variables.p,40);
  assert(groups[1].variables.p>0);
  assert.deepEqual(groups.map(g=>g.log_sites),[["100:2"],["100:2"]]);
  assert.equal(groups[0].log_period_ms,135);
  mock.window.showQuickPick=async items=>items.slice(1);
  await assign("membership","p");
  await assign("logMembership",1);
  groups=snap.device_schemes[key].groups;
  assert.deepEqual(groups[0].variables,{});
  assert.deepEqual(groups.map(g=>g.log_sites),[[],["100:2"]]);
  assert.deepEqual(logState.temporary,[]);
  assert.deepEqual(tempWatch,{});
  assert.deepEqual(errors, []);
});
