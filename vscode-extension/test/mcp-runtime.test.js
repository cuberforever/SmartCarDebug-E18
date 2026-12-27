"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");
const {install, codexCommand} = require("../mcp-controls");

async function fixture(t, {trusted=true, legacy=false, native=true}={}) {
  const dir=await fs.mkdtemp(path.join(os.tmpdir(),"smartcar-mcp-"));
  t.after(()=>fs.rm(dir,{recursive:true,force:true}));
  const checkout=path.join(dir,"team's source");
  const pkg=path.join(checkout,"gateway","smartcar_debug");
  await fs.mkdir(pkg,{recursive:true});
  for(const file of ["__init__.py","mcp_server.py"])await fs.writeFile(path.join(pkg,file),"");
  const prefs=new Map();
  const key="smartcar.mcp.source";
  if(legacy)prefs.set(key,checkout);
  const context={
    globalState:{get:(key,fallback)=>prefs.get(key)??fallback,
      update:async(key,value)=>value===undefined?prefs.delete(key):prefs.set(key,value)},
    globalStorageUri:{fsPath:path.join(dir,"extension data")},subscriptions:[],
    extension:{packageJSON:{version:"test-version"}},
  };
  const calls={probes:[],folders:0,picks:0,mode:0,updates:0};
  const vscode={
    window:{
      showOpenDialog:async()=>{calls.folders++;return [{fsPath:checkout}];},
      showQuickPick:async items=>{calls.picks++;return items[calls.mode];},
      showInformationMessage:async()=>{},
    },
    workspace:{isTrusted:trusted,getConfiguration:()=>({get:(_,fallback)=>fallback}),onDidChangeConfiguration(){}},
    EventEmitter:class {event(){} fire(){}},
    env:{clipboard:{writeText:async text=>{calls.clipboard=text;}}},
    lm:native?{registerMcpServerDefinitionProvider(id,provider){
      assert.equal(id,"smartcar.gateway");calls.provider=provider;
    }}:undefined,
    McpStdioServerDefinition:class {
      constructor(name,command,args,env,version){Object.assign(this,{name,command,args,env,version});}
    },
  };
  const command=path.join(dir,"Python 3","python");
  const probe=async(configured,options)=>{
    calls.probes.push({configured,...options});
    if(calls.error)throw new Error(calls.error);
    if(calls.duringProbe)await calls.duringProbe();
    return command;
  };
  const load=Module._load;
  Module._load=function(id,...args){return id==="vscode"?vscode:load.call(this,id,...args);};
  let runtime;
  try{
    runtime=install(context,{changed:{fire:()=>calls.updates++}},()=>"http://127.0.0.1:19421",probe);
  }finally{Module._load=load;}
  const provider=()=>calls.provider.provideMcpServerDefinitions();
  return {...runtime,provider,calls,prefs,vscode,command,checkout,pkg,marker:path.join(context.globalStorageUri.fsPath,"mcp.disabled")};
}

test("wheel users get a native definition and matching Codex command without choosing a checkout",async t=>{
  const {actions,summary,provider,calls,command,marker}=await fixture(t);
  const [definition]=await provider();
  assert.equal(definition.command,command);
  assert.deepEqual(definition.args.slice(0,7),["-I","-B",path.resolve(__dirname,"../mcp-launch.py"),
    "--installed",marker,"--base-url","http://127.0.0.1:19421"]);
  assert.deepEqual(definition.env,{});
  assert.equal(definition.version,"test-version");
  assert.deepEqual(calls.probes,[{configured:"python",mcp:true,source:""}]);
  await actions.mcpCopy();
  assert.equal(calls.clipboard,codexCommand([command,...definition.args]));
  assert.equal(calls.folders+calls.picks,0);
  assert.equal(summary().configured,true);
});

test("legacy source selection is explicit, validated, and reversible",async t=>{
  const {actions,provider,calls,checkout,pkg,prefs}=await fixture(t,{legacy:true});
  assert.equal((await provider())[0].args[3],checkout);
  assert.equal(calls.probes[0].source,checkout);
  await fs.unlink(path.join(pkg,"mcp_server.py"));
  assert.deepEqual(await provider(),[]);
  await assert.rejects(actions.mcpStart(),/未找到已指定的网关源码/);
  assert.equal(calls.probes.length,1);
  await actions.mcpConfigure();
  assert(!prefs.has("smartcar.mcp.source"));
  assert.equal((await provider())[0].args[3],"--installed");
  await fs.writeFile(path.join(pkg,"mcp_server.py"),"");
  calls.mode=1;
  await actions.mcpConfigure();
  assert.equal(calls.folders,1);
  assert.equal((await provider())[0].args[3],checkout);
});

test("discovery uses the disabled marker and re-enables on demand",async t=>{
  const {actions,provider,marker,calls}=await fixture(t);
  await actions.mcpStop();
  assert.equal(await fs.readFile(marker,"utf8"),"disabled\n");
  assert.deepEqual(await provider(),[]);
  assert.equal(calls.probes.length,0);
  await actions.mcpStart();
  await assert.rejects(fs.access(marker),{code:"ENOENT"});
  assert.equal((await provider()).length,1);
  assert.equal(calls.picks,0);
});

test("untrusted workspaces and trust changes during discovery cannot publish MCP",async t=>{
  const {actions,provider,calls,vscode}=await fixture(t,{trusted:false});
  assert.deepEqual(await provider(),[]);
  for(const action of Object.values(actions)) await assert.rejects(action(),/受信任工作区/);
  assert.equal(calls.probes.length+calls.picks+calls.folders,0);
  vscode.workspace.isTrusted=true;
  calls.duringProbe=()=>{vscode.workspace.isTrusted=false;};
  assert.deepEqual(await provider(),[]);
});

test("failed discovery stays silent, surfaces the installation error and can recover",async t=>{
  const {actions,summary,provider,calls}=await fixture(t);
  calls.error="请安装 smartcar-debug";
  assert.deepEqual(await provider(),[]);
  assert.deepEqual(await provider(),[]);
  assert.equal(calls.updates,1);
  assert.equal(summary().configured,false);
  assert.match(summary().note,/smartcar-debug/);
  await assert.rejects(actions.mcpStart(),/smartcar-debug/);
  delete calls.error;
  assert.equal((await provider()).length,1);
  assert.equal(summary().configured,true);
});

test("Codex-only clients can copy an installed command without native VS Code MCP support",async t=>{
  const {actions,summary,calls}=await fixture(t,{native:false});
  assert.match(summary().note,/Codex/);
  await actions.mcpCopy();
  assert.match(calls.clipboard,/--installed/);
  assert.equal(calls.folders+calls.picks,0);
});
