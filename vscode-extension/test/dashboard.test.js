// No serial device or running gateway needed. Mock only the VS Code host and HTTP boundary.
const test = require("node:test");
const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const Module = require("node:module");

test("extension commands, multi-group Watch and reconnect",async t=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),"smartcar-test-"));
  const state=new Map(), commands=new Map(), errors=[], calls=[], clipboard=[], annotationMessages=[];
  const dispose=()=>({dispose(){}});
  let provider, dashboard, monitorProvider;
  const mock={
    Uri:{joinPath:(base,file)=>base+"/"+file},
    Range: class {constructor(line){this.line=line;}},
    CodeLens: class {constructor(range,command){Object.assign(this,{range,command});}},
    EventEmitter: class {
      constructor(){this.event=fn=>{this.listener=fn;return dispose();};}
      fire(){this.listener?.();}
      dispose(){}
    },
    languages:{registerCodeLensProvider(_,value){provider=value;return dispose();}},
    window:{
      registerWebviewViewProvider(id,value){if(id==="smartcar.debug")dashboard=value;else {assert.equal(id,"smartcar.watch");monitorProvider=value;}return dispose();},
      createOutputChannel:()=>({...dispose(),show(){},clear(){},appendLine(){}}),
      createStatusBarItem:()=>({...dispose(),show(){}}),
      showQuickPick:async items=>items[0],showErrorMessage:m=>errors.push(m),setStatusBarMessage(){},
    },
    commands:{
      registerCommand(name,fn){commands.set(name,fn);return dispose();},
      executeCommand:async(name,...args)=>commands.get(name)?.(...args)
    },
    env:{clipboard:{writeText:async value=>clipboard.push(value)}},
    StatusBarAlignment:{Right:1}, workspace:{isTrusted:true,getConfiguration:()=>({get:(_,d)=>d}),onDidChangeConfiguration:()=>({dispose(){}})}
  };
  const original=Module._load, http=global.fetch;
  const ctx={subscriptions:[],globalStorageUri:{fsPath:dir},
    globalState:{get:(_,fallback)=>fallback},
    workspaceState:{get:(key,d)=>state.get(key)??d,update:async(k,v)=>state.set(k,v)}};
  t.after(()=>{
    for(const sub of ctx.subscriptions)sub.dispose();
    Module._load=original;global.fetch=http;
    fs.rmSync(dir,{recursive:true,force:true});
  });
  Module._load=function(name,...args){return name==="vscode"?mock:original.call(this,name,...args);};
  const port={name:"CDC",port:"COM12",vid:0x1fc9,pid:0x0094,stable_id:"test:1",serial_number:"serial"};
  const key="serial-"+createHash("sha256").update(JSON.stringify(port.stable_id)).digest("hex").slice(0,16);
  const index={digest:"a".repeat(64),variables:[{name:"kp",scope:"global",file:"main.c",line:1,key:"p",
    address:0x20000000,size:4,readable:true,writable:true,type_name:"float"}]};
  const device={device_id:key,session_id:"s",active_index:index.digest,online:true,name:port.name,min_period:1,writes:{}};
  const snap={selected:key,revision:0,devices:[device],watch:{[key]:{}},plots:{},
    device_schemes:{[key]:{active:"tuning",names:["tuning"]}}};
  const temp={},permissions=[],connections=[];
  const health={service:"smartcar-debug",api_version:1,mode:"host",mcu_handshake:"v2-direct",watch_schemes:true};
  global.fetch=async(url,opts)=>{
    const api=url.split("/api/v1/")[1],body=opts?.body?JSON.parse(opts.body):null;
    const reply=json=>({ok:true,json:async()=>json});
    if(api==="health")return reply(health);
    if(api.startsWith("indexes/"))return reply(index);
    if(api.startsWith("logs?"))return reply({device_id:key,session_id:"s",sites:[{id:1,source:"main.c",line:2}],temporary:[],persistent:[]});
    if(api==="ports")return reply([port]);
    if(api==="connect"){connections.push(body);calls.push(api);return reply({...snap,connected_device:key});}
    if(api!=="workspace")return reply({});
    if(body?.action==="mcp_permission"){
      permissions.push(body);
      snap.mcp_allowed={[key]:{[index.digest]:{p:body.allowed}}};
      snap.revision++;
    }
    if(body?.action==="watch_temporary"){
      calls.push(body.action);
      if(body.period==null)delete temp[body.key];else temp[body.key]=body.period;
      return reply({type:"temporary_watch",device_id:key,session_id:"s",entries:temp});
    }
    if(body?.action==="watch"){
      assert.equal(body.scheme,"tuning");
      if(body.period===null)delete snap.watch[key][body.key];else snap.watch[key][body.key]=body.period;
      snap.revision++;
    }
    return reply(snap);
  };
  const extension=require("../extension");
  extension.activate(ctx);
  const manifest=require("../package.json");
  const contributed=manifest.contributes.commands.map(c=>c.command);
  assert.equal(contributed.length,new Set(contributed).size,"each command should have one palette entry");
  for(const id of contributed) assert.equal(typeof commands.get(id),"function","unregistered command "+id);
  for(const menu of Object.values(manifest.contributes.menus)) {
    for (const item of menu) assert(commands.has(item.command),"unknown menu action "+item.command);
  }
  const h=dashboard.host;
  // Webview commands choose a target in the extension host. A payload from
  // the webview must never supply its own path or trigger an arbitrary command.
  {
    const execute=mock.commands.executeCommand, routed=[];
    mock.commands.executeCommand=async (...args)=>routed.push(args);
    try {
      for (const action of ["importLatest","configureBuildImport"]) {
        await dashboard.act({action,scope:dashboard.scope,path:"untrusted.axf",mode:"auto"});
        assert.deepEqual(routed.at(-1),["rt1064Agent.gateway."+action]);
      }
      await assert.rejects(dashboard.act({action:"importLatest",scope:"old-device"}),/已切换/);
      assert.equal(routed.length,2);
    } finally { mock.commands.executeCommand=execute; }
  }
  const logFile=path.join(dir,"demo-log-index.json");
  const catalog={format:"smartcar-log-index",build_id:"firmware",artifact_sha256:"axf",sites:[{eligible:true}]};
  fs.writeFileSync(logFile,JSON.stringify(catalog));
  const {matchingCatalog}=require("../gateway-log");
  const files=[{fsPath:logFile}];
  assert.equal(await matchingCatalog(files,"firmware","wrong"),undefined);
  assert.equal(await matchingCatalog(files,"other","axf"),undefined);
  assert.deepEqual(await matchingCatalog(files,"firmware","axf"),catalog);

  const annotationSession={key:"test-annotation",panel:{title:"标注 · kp",webview:{postMessage:async message=>annotationMessages.push(message)}},
    target:{build_id:"b",index_digest:"a",var_key:"p"},variable:{name:"kp"},closed:false,busy:false};
  await dashboard.annotationMessage(annotationSession,{action:"annotationDraft",draft:{values:{display_name:"速度",unit:"cm/s"},expected:2}});
  await dashboard.annotationMessage(annotationSession,{action:"annotationCopyDraft"});
  assert.deepEqual(JSON.parse(clipboard[0]),{display_name:"速度",unit:"cm/s"});
  assert.equal(annotationMessages.at(-1).annotation.copied,true);
  await h.refresh();
  const document={fileName:path.join(os.tmpdir(),"E18","main.c"),lineCount:2,lineAt:i=>({text:i?'LOG("kp");':"float kp;"})};
  let lenses=[];
  for(let n=0;n<50;n++){
    lenses=provider.provideCodeLenses(document);
    if(lenses.length===3)break;
    await new Promise(resolve=>setTimeout(resolve,10));
  }
  assert.equal(lenses.length,3);
  const watch=lenses.find(l=>l.command.command==="elfAddress.watchDeclaration").command;
  await mock.commands.executeCommand(watch.command,...watch.arguments);
  await mock.commands.executeCommand(watch.command,...watch.arguments);
  assert.equal(calls.filter(x=>x==="watch_temporary").length,2);
  assert(!provider.provideCodeLenses(document).some(l=>l.command.title.includes("监看中")));
  await mock.commands.executeCommand(watch.command,...watch.arguments);
  assert(provider.provideCodeLenses(document).some(l=>l.command.title.includes("监看中")));
  for(const allowed of [true,false]){
    const msg={action:"mcpPermission",key:"p",scope:dashboard.scope,allowed,revision:snap.revision,groupsRevision:h.schemeOptions().groups_revision};
    await assert.rejects(()=>dashboard.act({...msg,scope:"old"}),/已切换/);
    await dashboard.act(msg);
    const b=permissions.at(-1);
    assert.deepEqual([b.device_id,b.session_id,b.index,b.key,b.allowed],[key,"s",index.digest,"p",allowed]);
  }
  for(const name of ["speed","turn"])await dashboard.group({action:"group",name});
  const [a,b]=dashboard.layout(device).groups;
  await dashboard.membership(h.rows()[0],a.id,1);
  await dashboard.membership(h.rows()[0],b.id,5);
  assert.equal(snap.watch[key].p,1);
  await dashboard.membership(h.rows()[0],a.id,null);
  assert.equal(snap.watch[key].p,5);
  assert.equal(h.rows()[0].temporary,20);
  await assert.rejects(()=>dashboard.act({scope:"stale",action:"write"}),/已切换/);
  device.online=false;
  await Promise.all([h.deviceAction(),h.deviceAction()]);
  await h.select();
  assert.equal(calls.filter(x=>x==="connect").length,2);
  // The status bar must allow switching to a local port even with an offline edge selected.
  const edge={device_id:"edge",name:"192.0.2.25:8765",source:"remote",online:false,session_id:"offline"};
  snap.devices.push(edge);
  snap.selected=edge.device_id;
  await h.refresh();
  const menus=[];
  const pick=mock.window.showQuickPick;
  mock.window.showQuickPick=async items=>{menus.push(items);return items[0];};
  await mock.commands.executeCommand(h.statusBar.command);
  assert.equal(menus[0][0].label,"扫描并连接本地串口");
  assert.ok(menus[0].some(item=>item.label==="重连 "+edge.name));
  assert.match(menus[1][0].detail,/COM12/);
  assert.equal(calls.filter(x=>x==="connect").length,3);
  // A legacy Host does not receive transport or a fictional CDC baud.
  assert.deepEqual(connections.at(-1),{stable_id:port.stable_id,port:port.port});
  health.capabilities=["serial","uart"];
  const selectMode=mode=>async items=>{
    const chosen=items.find(i=>i.transport===mode);
    if (chosen) {
      assert.deepEqual(items.map(i=>i.transport),["usb_cdc","uart"]);
      assert.match(items[0].detail,/旧版裸 v2/);
      assert.match(items[1].detail,/CRC-16\/CCITT-FALSE.*MCU 固件/);
    }
    return chosen || items[0];
  };
  mock.window.showQuickPick=selectMode("usb_cdc");
  await h.connect();
  assert.deepEqual(connections.at(-1),{stable_id:port.stable_id,port:port.port,transport:"usb_cdc"});
  mock.window.showQuickPick=selectMode("uart");
  mock.window.showInputBox=async form=>{
    assert.match(form.title,/UART 8N1/);
    assert.match(form.prompt,/CRC.*旧版裸 v2.*USB CDC/);
    for(const bad of ["","1200.5","0x10000","1e5","4000001","1199"])assert.match(form.validateInput(bad),/1200/);
    for(const good of ["1200","4000000","1300000"])assert.equal(form.validateInput(good),undefined);
    return "1300000";
  };
  await h.connect();
  assert.deepEqual(connections.at(-1),{stable_id:port.stable_id,port:port.port,transport:"uart",baud:1300000});
  const count=connections.length;
  mock.window.showInputBox=async()=>undefined;
  await h.connect();
  mock.window.showInputBox=async()=>"0";
  await assert.rejects(h.connect(),/1200/);
  mock.window.showInputBox=async()=>{health.capabilities=["serial"];return "115200";};
  await assert.rejects(h.connect(),/更新网关/);
  await assert.rejects(h.openPort(port,health,"spi"),/只支持/);
  assert.equal(connections.length,count);
  delete mock.window.showInputBox;
  mock.window.showQuickPick=pick;
  snap.selected=key;
  snap.devices.pop();
  await h.refresh();
  assert.deepEqual(errors,[]);
  for(const [provider,slot] of [[monitorProvider,"monitor"],[dashboard,"side"]]){
    let receive,visibility;
    const messages=[];
    const view={visible:false,onDidChangeVisibility:fn=>{visibility=fn;},onDidDispose(){},
      webview:{asWebviewUri:p=>p,onDidReceiveMessage:fn=>{receive=fn;return dispose();},
        postMessage:async msg=>{messages.push(msg);return true;}}};
    provider.resolveWebviewView(view,{state:undefined},{isCancellationRequested:false});
    assert.equal(dashboard[slot],view);
    await receive({action:"ready"});
    assert.ok(messages.some(m=>Array.isArray(m.state?.rows)),slot+" needs initial state before visibility event");
    if(slot==="side") {
      assert.equal(messages.find(m=>m.state).state.importAfterBuild,"ask");
      const buildImport=h.buildImport,refresh=h.refresh;
      try {
        const dispatched=[];
        h.buildImport={mode:()=>"auto",summary:()=>"电脑已导入 E18.axf",
          importLatest:()=>dispatched.push("importLatest"),configure:()=>dispatched.push("configureBuildImport")};
        h.refresh=()=>dispatched.push("unexpected refresh");
        dashboard.update(view);
        assert.equal(messages.at(-1).state.importAfterBuild,"auto");
        assert.equal(messages.at(-1).state.buildImportSummary,"电脑已导入 E18.axf");
        for(const action of ["importLatest","configureBuildImport"]) {
          await receive({action,scope:dashboard.scope});
          assert.equal(messages.at(-1).done,true);
        }
        assert.deepEqual(dispatched,["importLatest","configureBuildImport"]);
      } finally { h.buildImport=buildImport;h.refresh=refresh; }
    }
    messages.length=0;
    view.visible=true;
    visibility();
    assert.ok(messages.some(m=>m.state),slot+" needs state after reveal");
  }
});

test("MDK 与 CMSIS 工作区可直接激活编译导入，配置项按文件夹隔离",()=>{
  const manifest=require("../package.json"), config=manifest.contributes.configuration.properties;
  const events=manifest.activationEvents.filter(v=>v.startsWith("workspaceContains:"));
  for (const key of ["uvprojx","uvproj","csolution","cproject"]) assert(events.some(e=>e.includes(key)),key);
  const mode=config["elfAddress.importAfterBuild"],file=config["elfAddress.buildArtifact"];
  assert.equal(mode.scope,"resource");
  assert.equal(mode.default,"ask");
  assert.deepEqual(mode.enum,["ask","auto","off"]);
  assert.equal(mode.enumDescriptions.length,mode.enum.length);
  assert.equal(file.scope,"resource");
  assert.equal(file.default,"");
  assert(file.description.includes("${workspaceFolder}"));
  for (const key of ["importLatest","configureBuildImport"]) {
    const id="rt1064Agent.gateway."+key;
    assert.equal(manifest.contributes.commands.find(c=>c.command===id).enablement,"isWorkspaceTrusted");
    assert(manifest.contributes.menus["view/title"].some(item=>item.command===id && item.when.includes("!smartcar.registeredDevice")));
  }
});
