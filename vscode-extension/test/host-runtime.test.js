"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const {EventEmitter} = require("node:events");
const {createHostRuntime, pythonCandidates, validateHost, timeoutFor} = require("../host-runtime");
const {sourcePath, matchesSource, resolveSetting} = require("../source-paths");
const {codexCommand} = require("../mcp-controls");
const {transportLabel, statusBarState} = require("../device-labels");
const {registeredDevice, locationLabel, entriesForIndex} = require("../index-locations");

const linux = {platform:"linux",folder:"/home/车队/项目 A",home:"/home/车队",env:{},trusted:true};
const host = {service:"smartcar-debug",mode:"host",api_version:1,mcu_handshake:"v2-direct",capabilities:["triggers"]};
const json = (data,status=200)=>({ok:status>=200 && status<300,status,json:async()=>data});
function fixture({settings={}, adapters={}, trusted=true}={}) {
  const opened=[], requests=[], launches=[], probes=[];
  const vscode = {
    workspace:{workspaceFolders:[{uri:{fsPath:linux.folder}}],isTrusted:trusted,
      getConfiguration:()=>({get:(key,fallback)=>settings[key]??fallback})},
    env:{openExternal:async uri=>{opened.push(uri);return true;}},
    Uri:{parse:uri=>uri}
  };
  const runtime=createHostRuntime(vscode,{
    ...linux,
    fetch:async(url,opt)=>{requests.push([url,opt]);return json(host);},
    access:async()=>{}, delay:async()=>{},
    execFile:(python,args,opt,done)=>{probes.push([python,args,opt]);done();},
    spawn:(python,args,opt)=>{
      launches.push([python,args,opt]);
      return Object.assign(new EventEmitter(),{unref(){},exitCode:null});
    },
    ...adapters
  });
  return {runtime,opened,requests,launches,probes};
}

test("source paths preserve case on Linux, normalize DWARF separators, and require a complete suffix",()=>{
  assert.equal(sourcePath(".\\Control\\speed.c","linux"),"Control/speed.c");
  assert(matchesSource("/src/control/a.c","control/a.c","linux"));
  assert(!matchesSource("/src/control/a.c","Control/a.c","linux"));
  assert(!matchesSource("/src/control/extra.c","a.c","linux"));
  assert(matchesSource("D:\\car\\Control\\A.c","control/a.c","win32"));
  assert(!matchesSource("/src/car.c","","linux"));
});

test("settings recognize home, trusted workspace, spaces and platform-specific absolute paths",()=>{
  assert.equal(resolveSetting("~/config/car.toml",linux),"/home/车队/config/car.toml");
  assert.equal(resolveSetting(" ${workspaceFolder}/.venv/bin/python ",linux),linux.folder+"/.venv/bin/python");
  assert.equal(resolveSetting("../config/host.toml",linux),"/home/车队/config/host.toml");
  assert.throws(()=>resolveSetting("./host.toml",{...linux,folder:""}),/绝对路径/);
  const win = {platform:"win32",folder:"D:\\车队\\main",home:"C:\\Users\\Test"};
  assert.equal(resolveSetting(".\\env\\python.exe",win),"D:\\车队\\main\\env\\python.exe");
  assert.equal(resolveSetting("~/test.toml",win),"C:\\Users\\Test\\test.toml");
});

test("Python discovery prefers configured interpreters, then venv, then platform defaults",async()=>{
  const env={VIRTUAL_ENV:"/opt/car"};
  assert.deepEqual(await pythonCandidates("./tools/python",{...linux,env}),
    [linux.folder+"/tools/python","/opt/car/bin/python",linux.folder+"/.venv/bin/python",linux.folder+"/Gateway/.venv/bin/python","python3","python"]);
  assert.deepEqual(await pythonCandidates("python",{...linux,trusted:false}),["python3","python"]);
  const win = {platform:"win32",env:{LOCALAPPDATA:"C:\\Local"},home:"C:\\Users\\A",trusted:false,
    readdir:async()=>["Python39","Python314","Docs"].map(name=>({name,isDirectory:()=>true}))};
  assert.deepEqual(await pythonCandidates("python",win),[
    "C:\\Local\\Programs\\Python\\Python314\\python.exe","C:\\Local\\Programs\\Python\\Python39\\python.exe","python","python3"]);
});

test("the release root and its Gateway folder discover the same environment on Linux and Windows",async()=>{
  for(const folder of [linux.folder,linux.folder+"/Gateway"]){
    const candidates=await pythonCandidates("python",{...linux,folder});
    assert(candidates.includes(linux.folder+"/Gateway/.venv/bin/python"));
    assert(!candidates.some(path=>path.includes("Gateway/Gateway")));
  }
  const win={platform:"win32",env:{},trusted:true,folder:"C:\\Vehicle kit"};
  const python="C:\\Vehicle kit\\Gateway\\.venv\\Scripts\\python.exe";
  assert((await pythonCandidates("python",win)).includes(python));
  assert((await pythonCandidates("python",{...win,folder:win.folder+"\\Gateway"})).includes(python));
  assert(!(await pythonCandidates("python",{...win,trusted:false})).includes(python));
});

test("isolated MCP discovery does not treat a source-only interpreter as an installed gateway",async()=>{
  const calls=[];
  const {runtime}=fixture({adapters:{execFile:(python,args,options,done)=>{
    calls.push({python,args,options});
    if (!python.includes("/Gateway/")) return done(new Error("missing MCP module"));
    done(null,"/opt/demo/bin/python\n");
  }}});
  assert.equal(await runtime.gatewayPython("python",{mcp:true}),"/opt/demo/bin/python");
  assert.equal(calls.length,2);
  assert(calls.every(c=>c.args.includes("-I")&&c.args.includes("-c")&&!c.options.shell));
  assert(calls[0].args.at(-1).includes("import smartcar_debug.mcp_server"));
});

test("Host, offline index and explicit source MCP probe their actual entry modules",async()=>{
  const {runtime,probes}=fixture();
  await runtime.gatewayPython("python");
  await runtime.gatewayPython("python",{offline:true});
  const source="/src/车队 A";
  await runtime.gatewayPython("python",{mcp:true,source});
  assert(probes[0][1].at(-1).includes("import smartcar_debug.__main__"));
  assert(probes[1][1].at(-1).includes("import smartcar_debug.index"));
  assert(probes[2][1].at(-2).includes("import smartcar_debug.mcp_server"));
  assert.equal(probes[2][1].at(-1).replaceAll("\\","/"),source+"/gateway");
});

test("concurrent actions start one loopback Host without a shell and pass TOML paths as a single argument",async()=>{
  const cfg=linux.folder+"/host config.toml";
  let online=false;
  const {runtime,launches,probes}=fixture({
    settings:{gatewayConfig:"host config.toml",gatewayPort:9011},
    adapters:{
      fetch:async url=>{
        assert.equal(url,"http://127.0.0.1:9011/api/v1/health");
        if(!online)throw Object.assign(new TypeError("fetch failed"),{cause:{code:"ECONNREFUSED"}});
        return json({...host,config_path:cfg});
      },
      delay:async()=>{online=true;}
    }
  });
  const results=await Promise.all([runtime.ready(),runtime.ready(),runtime.ready()]);
  assert(results.every(health=>health.mode==="host"));
  assert.equal(launches.length,1);
  assert.equal(probes.length,1);
  const [executable,args,options]=launches[0];
  assert.equal(executable,linux.folder+"/.venv/bin/python");
  assert.deepEqual(args.slice(-5),["--no-browser","--port","9011","--config",cfg]);
  assert.equal(args[args.indexOf("--listen")+1],"127.0.0.1");
  assert(args.includes("-P")&&args.includes("-B")&&args.includes("utf8"));
  assert.equal(options.shell,undefined);
  assert.equal(options.windowsHide,true);
  assert.equal(options.detached,true);
});

test("untrusted workspaces cannot execute a Python interpreter even when explicitly configured",async()=>{
  const {runtime,probes,launches}=fixture({trusted:false});
  await assert.rejects(runtime.gatewayPython("./.venv/bin/python"),/信任工作区/);
  assert.deepEqual(probes,[]);assert.deepEqual(launches,[]);
});

test("an incompatible, stale or partially started server does not trigger a second launch",async()=>{
  for(const fetch of [
    async()=>json({...host,mode:"edge"}),
    async()=>json({...host,api_version:2}),
    async()=>json({detail:"occupied"},404),
    async()=>json(null),
    async()=>{throw Object.assign(new Error("timeout"),{name:"TimeoutError"});},
    async()=>json({...host,config_path:"/etc/other.toml"})
  ]) {
    const {runtime,launches}=fixture({settings:{gatewayConfig:"/etc/car.toml"},adapters:{fetch}});
    await assert.rejects(runtime.ready());assert.deepEqual(launches,[]);
  }
  const health={...host,config_path:"c:\\host\\CONFIG.toml"};
  assert.equal(validateHost(health,{config:"C:/host/config.toml"},"win32"),health);
  assert.throws(()=>validateHost(health,{config:"C:/host/config.toml"},"linux"),/其他配置/);
});

test("a failed launch can be retried, but a change of port while connecting cancels an open",async()=>{
  const settings={gatewayPort:9122};
  const {runtime,opened}=fixture({settings,adapters:{fetch:async()=>{settings.gatewayPort=9123;return json(host);}}});
  await assert.rejects(runtime.openWorkbench(true),/设置已更改/);
  assert.deepEqual(opened,[]);
  let attempts=0;
  const fail=fixture({adapters:{
    fetch:async()=>{throw Object.assign(new Error("offline"),{code:"ECONNREFUSED"});},
    spawn:()=>{attempts++;throw new Error("启动失败");}
  }});
  for(let i=0;i<2;i++)await assert.rejects(fail.runtime.ready(),/启动失败/);
  assert.equal(attempts,2);
});

test("Drive opens a browser only, checks current capabilities, and never posts a command",async()=>{
  const {runtime,opened,requests,launches}=fixture();
  await runtime.openWorkbench(true);
  await runtime.openWorkbench();
  assert.deepEqual(opened,["http://127.0.0.1:8765/#drive","http://127.0.0.1:8765/"]);
  assert(requests.every(([url,opt])=>url.endsWith("/api/v1/health")&&opt.method==="GET"&&opt.body===undefined));
  assert.deepEqual(launches,[]);
  for(const capabilities of [undefined,[],["workbench"],"triggers"]) {
    const old=fixture({adapters:{fetch:async()=>json({...host,capabilities})}});
    await assert.rejects(old.runtime.openWorkbench(true),/未提供触屏控制/);
    assert.deepEqual(old.opened,[]);
  }
});

test("HTTP keeps binary files, error payloads and routing timeouts intact",async()=>{
  const {runtime,requests}=fixture();
  const raw=Buffer.from([0x7f,0x45,0x4c,0x46]);
  await runtime.request("indexes/elf",{method:"POST",raw:true,body:raw});
  await runtime.request("workspace",{method:"POST",body:{action:"select"}});
  assert.equal(requests[0][1].body,raw);
  assert.deepEqual(requests[0][1].headers,{});
  assert.equal(requests[1][1].headers["Content-Type"],"application/json");
  assert.equal(requests[1][1].redirect,"error");
  assert.deepEqual(JSON.parse(requests[1][1].body),{action:"select"});
  assert.deepEqual([timeoutFor("edges","POST"),timeoutFor("indexes/edge/import","POST"),timeoutFor("latest","GET")],
    [15000,30000,4500]);
  const old=fixture({adapters:{fetch:async()=>json({detail:"版本已更新",code:"revision_mismatch",existing:{revision:7}},409)}});
  await assert.rejects(old.runtime.request("workspace"),{status:409,conflict:true,code:"revision_mismatch",existing:{revision:7}});
  assert.throws(()=>fixture({settings:{gatewayPort:"9000/path"}}).runtime.endpoint(),/1024/);
});

test("Codex commands quote spaces, quotes and non-ASCII paths in PowerShell and POSIX shells",()=>{
  const args=["/opt/车队 A/it's python","--audit-log","a $b; echo \"hello\""];
  assert.equal(codexCommand(args,"linux"),"codex mcp add smartcar -- '/opt/车队 A/it'\\''s python' '--audit-log' 'a $b; echo \"hello\"'");
  assert.equal(codexCommand(args,"win32"),"codex mcp add smartcar -- '/opt/车队 A/it''s python' '--audit-log' 'a $b; echo \"hello\"'");
});

test("registered Linux indexes show slots and never the numeric wire offset as an address",()=>{
  const fixture={name:"velocity",file:"car.c",line:3,writable:true,address:48};
  const [row]=entriesForIndex({arch:"EM_SMARTCAR"},[fixture]);
  assert.equal(locationLabel(row),"注册槽位 #12");
  assert.equal(locationLabel({...row,address:49}),undefined);
  assert.equal(locationLabel({...row,address:0}),undefined);
  assert.equal(locationLabel({...row,address:65536*4}),undefined);
  assert.equal(locationLabel({...fixture,section:".registered"}),"注册槽位 #12");
  assert.equal(locationLabel(fixture),"0x00000030");
  const remote={source:"remote",transport:"remote",source_transport:"local_socket",name:"car",online:true};
  assert(registeredDevice(remote));
  assert(registeredDevice({transport:"local_socket"}));
  assert(registeredDevice({active_index:"i"},{digest:"i",arch:"EM_SMARTCAR"}));
  assert.equal(registeredDevice({source:"remote",transport:"remote"}),false);
  assert.equal(transportLabel(remote),"远程车端 · Linux 程序");
  const state=statusBarState({device:remote,health:host});
  assert.match(state.tooltip,/注册/);
  assert.doesNotMatch(state.text,/undefined|串口/);
});


test("串口与车端 SPI 连接文案区分来源，采样预算使用网关回报的实际速率",()=>{
  const {sampleBudget}=require("../device-labels");
  const d={online:true,name:"一号车",source:"remote",transport:"remote",source_transport:"uart",link_budget:{
    transport:"uart",baud:921600,utilization:0.75,sample_frames_per_second:86,max_frames_per_second:null,
    sample_bytes_per_second:30000,max_bytes_per_second:40000}};
  assert.equal(transportLabel(d),"远程车端 · MCU · UART");
  assert.deepEqual(sampleBudget(d),{rate:"921600 baud · 8N1",remaining:"采样余量 25%",low:false,
    used:"30,000 / 40,000 B/s · 86 帧/s"});
  assert.match(statusBarState({device:d}).tooltip,/采样余量 25%/);
  Object.assign(d,{source_transport:"spi",link_budget:{...d.link_budget,transport:"spi",
    speed_hz:8000000,poll_us:500,max_frames_per_second:100,utilization:0.94}});
  assert.equal(transportLabel(d),"远程车端 · MCU · SPI");
  const spi=sampleBudget(d);
  assert.equal(spi.rate,"8 MHz · 轮询 500 µs");
  assert.match(spi.used,/86 \/ 100 帧\/s/);
  assert(spi.low);
  assert(!sampleBudget({...d,online:false}));
  assert(!sampleBudget({...d,link_budget:null}));
  assert.equal(transportLabel({transport:"usb_cdc"}),"本机 · USB CDC");
  assert.equal(transportLabel({transport:"serial"}),"本机串口");
  assert(!registeredDevice(d));
});

test("offline inspection runs the packaged parser without contacting a Host or starting a service",async()=>{
  const file="/opt/程序 A/车控.axf",calls=[];
  const document={digest:"a".repeat(64),variables:[{name:"speed"}]};
  const {runtime,requests,launches}=fixture({adapters:{
    execFile:(python,args,options,done)=>{
      calls.push({python,args,options});
      done(null,JSON.stringify(document),"");
    }
  }});
  assert.deepEqual(await runtime.inspectArtifact(file),document);
  assert.equal(calls.length,2);
  const parser=calls[1];
  assert.equal(parser.python,linux.folder+"/.venv/bin/python");
  assert.match(parser.args.at(-2),/[\\/]offline-index\.py$/);
  assert.equal(parser.args.at(-1),file);
  assert.equal(parser.options.shell,undefined);
  assert.equal(parser.options.encoding,"utf8");
  assert.deepEqual([requests,launches],[[],[]]);
});

test("offline parsing reports bad input and ignores invalid or truncated index output",async()=>{
  for(const [error,body,stderr,pattern] of [
    [new Error("parser"),"","缺少 DWARF",/缺少 DWARF/],
    [Object.assign(new Error("timeout"),{killed:true}),"","",/超时/],
    [null,"{","",/无效索引/], [null,JSON.stringify({variables:[]}),"",/无效索引/]
  ]) {
    const {runtime}=fixture({adapters:{execFile:(_,args,opts,done)=>args.includes("-c")?done():done(error,body,stderr)}});
    await assert.rejects(runtime.inspectArtifact("bad.axf"),pattern);
  }
  for(const address of [null,undefined,NaN,"",true,"0xffjunk","1.2","-1","1e3",{},[]]) {
    assert.equal(locationLabel({address}),undefined);
  }
  assert.equal(locationLabel({address:"0x20000000"}),"0x20000000");
  assert.equal(locationLabel({address:"512"}),"0x00000200");
});

test("web_ui distinguishes full Host, Edge touch panel and API-only mode",async()=>{
  const panel=fixture({adapters:{fetch:async()=>json({...host,web_ui:"panel"})}});
  await assert.rejects(panel.runtime.openWorkbench(),/只提供触屏面板/);
  await panel.runtime.openWorkbench(true);
  assert.deepEqual(panel.opened,["http://127.0.0.1:8765/#drive"]);
  const edge=fixture({adapters:{fetch:async()=>json({...host,mode:"edge",web_ui:"panel"})}});
  await assert.rejects(edge.runtime.openWorkbench(true),/车端 Edge.*本机 Host.*加入远程车端/);
  assert.deepEqual(edge.launches,[]);assert.deepEqual(edge.opened,[]);
  const off=fixture({adapters:{fetch:async()=>json({...host,web_ui:"off"})}});
  await assert.rejects(off.runtime.openWorkbench(),/已关闭网页界面/);
  await assert.rejects(off.runtime.openWorkbench(true),/已关闭网页界面/);
  assert.deepEqual(off.opened,[]);
});

test("an untrusted project cannot start a configured Host or even probe its TOML path",async()=>{
  let inspected=false;
  const {runtime,probes,launches}=fixture({trusted:false,settings:{gatewayConfig:"local.toml"},adapters:{
    fetch:async()=>{throw Object.assign(new Error("offline"),{code:"ECONNREFUSED"});},
    access:async()=>{inspected=true;},
  }});
  await assert.rejects(runtime.ready(),/信任工作区/);
  assert.equal(inspected,false);
  assert.deepEqual(probes,[]);assert.deepEqual(launches,[]);
});
