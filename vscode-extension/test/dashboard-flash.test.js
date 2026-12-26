"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const Module = require("node:module");
const {setImmediate:nextTurn} = require("node:timers/promises");

const mock = {
  workspace:{isTrusted:true},
  Uri:{joinPath:(base,file)=>base+"/"+file},
  window:{
    state:{focused:true},
    registerWebviewViewProvider:()=>({dispose(){}}),
    onDidChangeWindowState(fn) {
      this.focus=focused=>fn({focused});
      return {dispose(){}};
    },
  }
};
const original=Module._load;
Module._load=function(name,...args){return name==="vscode"?mock:original.call(this,name,...args);};
const {Dashboard}=require("../dashboard");
Module._load=original;

function webview() {
  const callbacks=[], messages=[];
  let receive, change;
  const view={
    visible:true,
    webview:{
      asWebviewUri:uri=>uri,
      onDidReceiveMessage(fn){ receive=fn;return {dispose(){}}; },
      postMessage:async message=>messages.push(message),
    },
    send:message=>receive(message), messages,
    onDidChangeVisibility(fn){change=fn;},
    onDidDispose:fn=>callbacks.push(fn),
    show(visible){view.visible=visible;return change();},
    dispose(){for(const fn of callbacks) fn();},
  };
  return view;
}

const device = (device_id="car", session_id="boot") => ({
  device_id, session_id, build_id:"fw", active_index:"idx", param_flash:true, online:true,
});
const ledger = d => ({device_id:d.device_id,build_id:d.build_id,supported:true,
  records:[{name:d.session_id}], boot_list:{source:"mcu",complete:true,device_id:d.device_id,
    session_id:d.session_id,build_id:d.build_id,index_digest:d.active_index,entries:[]}});
function fixture(t, response) {
  const calls=[];
  const host={
    d:device(), snapshot:{instance_id:"host"}, latest:{},
    selected(){return this.d;}, schemeOptions:()=>({names:[]}), rows:()=>[],
    logs:{switchSession(){},read:async id=>({device_id:id,session_id:host.d.session_id,sites:[]})},
    refresh:async()=>{},
  };
  const dashboard=new Dashboard({extensionUri:"/extension",workspaceState:{get(){}}},host,async route=>{
    calls.push(route);
    return response ? response(host.d,calls.length) : ledger(host.d);
  });
  t.after(()=>dashboard.dispose());
  const side=webview();
  dashboard.resolveWebviewView(side);
  return {dashboard,host,calls,side,flash:dashboard.flash};
}

test("Flash is demand-driven across sidebar, monitor and window visibility",async t=>{
  const {dashboard,side,host,calls,flash}=fixture(t);
  const monitor=webview();
  dashboard.attachView(monitor,"monitor");
  await monitor.send({action:"ready",flashOpen:true});
  await side.send({action:"ready",flashOpen:false});
  await monitor.send({action:"flashVisibility",visible:true});
  for(let n=0;n<30;n++)dashboard.update();
  assert.deepEqual(calls,[]);
  await side.send({action:"flashVisibility",visible:true});
  await flash.pending;
  assert.deepEqual(calls,["flash?device_id=car"]);
  assert.equal(flash.state.bootList.session_id,"boot");
  for(let n=0;n<100;n++) {
    dashboard.lastAux=0;
    dashboard.update();
    await Promise.resolve();
  }
  assert.equal(calls.length,1,"ordinary workspace and LOG ticks cannot query the MCU");
  await side.show(false);
  assert.equal(dashboard.visible,true,"the monitor is still visible");
  assert.deepEqual(flash.state,{});
  host.d=device("other","new");
  dashboard.update();
  assert.equal(calls.length,1);
  await side.show(true);
  await flash.pending;
  assert.equal(calls[1],"flash?device_id=other");
  mock.window.focus(false);
  assert.equal(dashboard.visible,false);
  assert.deepEqual(flash.state,{});
  await side.send({action:"refreshFlash",scope:dashboard.scope});
  for(let n=0;n<40;n++)dashboard.update();
  assert.equal(calls.length,2);
  let resume;
  host.refresh=()=>new Promise(resolve=>{resume=resolve;});
  mock.window.focus(true);
  for(let n=0;n<20;n++)dashboard.update();
  assert.equal(calls.length,2,"resume waits for a fresh workspace");
  host.d=device("third","boot3");
  resume();
  await nextTurn();
  assert.equal(calls[2],"flash?device_id=third");
  assert.equal(flash.state.bootList.session_id,"boot3");
  await side.send({action:"refreshFlash",scope:"old"});
  assert.equal(calls.length,3);
  await side.send({action:"refreshFlash",scope:dashboard.scope});
  await flash.pending;
  assert.equal(calls.length,4);
  side.dispose();
  assert.equal(flash.views.size,0);
  assert.deepEqual(flash.state,{});
});

test("a delayed Flash read is serialized, discarded at disconnect and never reaches the next session",async t=>{
  const queue=[];
  let active=0, maximum=0;
  const {dashboard,side,host,calls,flash}=fixture(t,d=>new Promise(resolve=>{
    maximum=Math.max(maximum,++active);
    queue.push(()=>{active--;resolve(ledger(d));});
  }));
  await side.send({action:"ready",flashOpen:true});
  for (let n=0;n<50;n++){
    dashboard.update();
    await side.send({action:"refreshFlash",scope:dashboard.scope});
  }
  assert.equal(calls.length,1);
  host.d={...host.d,online:false};
  dashboard.update();
  host.d=device("car","second");
  dashboard.update();
  assert.equal(calls.length,1);
  queue.shift()();
  await nextTurn();
  assert.equal(calls.length,2);
  assert.deepEqual(flash.state,{});
  queue.shift()();
  await flash.pending;
  assert.equal(flash.state.bootList.session_id,"second");
  assert(!side.messages.some(msg=>msg.state?.ledger?.records[0]?.name==="boot"));
  assert.equal(maximum,1);
  host.d=undefined;
  dashboard.update();
  assert.deepEqual(flash.state,{});
});

test("Flash save receipts refresh once, RAM edits stay local and errors require explicit retry",async t=>{
  const {dashboard,side,host,calls,flash}=fixture(t,(d,count)=>
    count===1 ? ledger(device("wrong")) : ledger(d));
  await side.send({action:"ready",flashOpen:true});
  await flash.pending;
  assert.match(flash.state.flashError,/不匹配/);
  for(let n=0;n<20;n++)dashboard.update();
  assert.equal(calls.length,1);
  await side.send({action:"refreshFlash",scope:dashboard.scope});
  await flash.pending;
  assert.equal(flash.state.ledger.device_id,"car");
  host.d.writes={key:{version:1,state:"verified"}};
  dashboard.update();
  assert.equal(calls.length,2);
  host.d.writes.key={version:2,flash:"saved"};
  dashboard.update();
  await flash.pending;
  flash.observeSave("key",host.d.writes.key);
  dashboard.update();
  assert.equal(calls.length,3);
  host.d.writes.key={version:3,state:"verified"};
  dashboard.update();
  assert.equal(calls.length,3);
  await side.send({action:"flashVisibility",visible:false});
  host.d.writes.key={version:4,flash:"saved"};
  dashboard.update();
  assert.equal(calls.length,3);
});

test("post-removal verification drains earlier Flash reads and supplies the visible result",async t=>{
  let finish;
  const {dashboard,side,calls,flash}=fixture(t,(d,n)=>n===1
    ? new Promise(resolve=>{finish=()=>resolve(ledger(d));}) : ledger(d));
  await side.send({action:"ready",flashOpen:true});
  const fresh=flash.verifyRemoval(flash.target());
  dashboard.update();
  assert.equal(calls.length,1);
  finish();
  const verified=await fresh;
  assert.equal(verified.session_id,"boot");
  assert.equal(flash.state.bootList,verified);
  assert.equal(calls.length,2);
});
