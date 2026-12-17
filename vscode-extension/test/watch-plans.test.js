const {test}=require("node:test");
const assert=require("node:assert/strict");
const {Selection,edit,catalog,members}=require("../../gateway/smartcar_debug/web/watch-plans");

const plan=(name,variables)=>({name,groups:[{id:name,name,variables}]});

test("补齐两个方案不会覆盖手动监听，共用变量最后释放",async()=>{
  const state=new Selection(),watch=new Set(["manual"]), calls=[];
  const send=async(k,ms)=>{calls.push([k,ms]);if(ms)watch.add(k);else watch.delete(k);};
  const a=plan("速度",{manual:10,x:20,y:30}),b=plan("方向",{y:10,z:15});
  await state.toggle(a,true,watch,send);
  await state.toggle(b,true,watch,send);
  await state.toggle(a,false,watch,send);
  assert.deepEqual([...watch],["manual","y","z"]);
  await state.toggle(b,false,watch,send);
  assert.deepEqual([...watch],["manual"]);
  assert.deepEqual(calls,[["x",20],["y",30],["z",15],["x",null],["y",null],["z",null]]);
});
test("索引缺失不计数，手工修改只接管对应变量",async()=>{
  const state=new Selection(),p=plan("A",{a:1,b:2,c:3}), calls=[];
  assert.equal((await state.toggle(p,true,new Set(),async k=>k!=="c")).added,2);
  state.forget("a");
  await state.toggle(p,false,new Set(),async k=>calls.push(k));
  assert.deepEqual(calls,["b"]);
});
test("批量补齐中途失败仍可释放已订阅的部分",async()=>{
  const state=new Selection(),p=plan("A",{a:1,b:2});
  await assert.rejects(state.toggle(p,true,new Set(),async k=>{if(k==="b")throw Error("offline");}));
  const calls=[];
  await state.toggle(p,false,new Set(),async k=>calls.push(k));
  assert.deepEqual(calls,["a"]);
});
test("单组移除保留其他组、LOG 和原始对象；停用组不补入",()=>{
  const p=plan("A",{x:25});
  p.groups.push({...plan("B",{x:10}).groups[0],enabled:false,log_sites:["123:4"],log_alarm:true});
  assert.equal(members(p.groups)[0].period,25);
  const saved=edit(p,"x",null,"A");
  assert.equal(members(saved)[0].period,null);
  assert.equal(p.groups[0].variables.x,25);
  assert.deepEqual(saved[1],p.groups[1]);
});
test("远端目录只使用明确的设备或唯一匹配，拒绝同固件歧义",async()=>{
  const d={device_id:"edge-1",source:"remote",build_id:"abc"};
  const snap={device_schemes:{"edge-1":{names:["A","B"],active:"A",groups:[]}},schemes:{B:{name:"B",groups:{local:[]}}}};
  const read=async route=>{
    assert.match(route,/device_id=edge-1&name=B/);
    return {scheme:{name:"B",groups:{serial1:plan("B",{x:20}).groups,serial2:plan("C",{y:30}).groups}}};
  };
  assert.match((await catalog(snap,d,read))[1].error,/多台设备/);
  const rows=await catalog(snap,{...d,remote_id:"serial2"},read);
  assert.deepEqual(rows[1].groups[0].variables,{y:30});
});
