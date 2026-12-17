// The gateway exposes the last confirmed save for the active build only.
const short = s => s?.slice(0,8) || "未知";
const hex = n => Number.isSafeInteger(n) ? "0x"+n.toString(16).toUpperCase().padStart(8,"0") : "—";
const value = v => v == null ? "—" : String(v);
const label = (v,key) => [v.name,v.file,key,hex(v.address)].join(" ").toLowerCase();
export function review(row,d,index,variable){
  if (!index || !d.build_id || !d.active_index || !d.online) return "未连接或索引不可用";
  const changes=[];
  if (row.build_id!==d.build_id) changes.push("固件已变更");
  if (row.index_digest!==d.active_index) changes.push("索引已变更");
  if (!variable) changes.push("原变量已失配");
  else {
    if (row.address!==variable.address) changes.push("地址已变更");
    if (row.type_name!==variable.type_name || row.size!==variable.size) changes.push("类型或大小已变更");
    if (!variable.writable || !variable.readable) changes.push("当前不可调参");
  }
  return changes.join(" · ");
}

// Both views must prefer a complete MCU list, including an empty list, over older saves.
export function flashRows(ledger,d,index){
  const boot=globalThis.SmartCarPlans.bootList(ledger,d);
  const vars=new Map((index?.variables||[]).map(v=>[v.key,v]));
  const rows=(boot?.entries||ledger?.records||[]).map(item=>{
    const record=boot?{...item,build_id:d.build_id,index_digest:d.active_index}:item;
    const key=record.var_key||record.key, v=vars.get(key);
    return {...record,key,file:v?.file,line:v?.line,record,issue:review(record,d,index,v)};
  });
  return {boot,rows};
}

export function createFlashManager(ctx){
  const {$,api,button,element,run,device,cachedIndex,currentKeys,watchSession,
    readTab,saveTab,when,changeSource,active,currentValue,inspect}=ctx;
  const list=$("flash-list"),query=$("flash-query"),info=$("flash-notice");
  const leases=new Set();
  let generation=0, data, busy=false;
  function reset(){
    generation++;
    data=null;
    list.replaceChildren();
    $("flash-access").hidden=true;
    $("flash-heading").textContent="Flash 保存记录";
    $("flash-source").textContent="网关确认记录 · MCU 启动覆盖表未核实";
    $("flash-build").textContent="";
    $("flash-alert").textContent=info.textContent="";
  }
  async function load(){
    reset();
    const request=generation,d=device();
    if(!d){list.textContent="请选择设备";return;}
    const view=readTab("flash."+d.device_id)||{};
    query.value=typeof view.query==="string"?view.query:"";
    $("flash-build").textContent="固件 "+short(d.build_id)+"  /  索引 "+short(d.active_index);
    list.textContent="正在核对网关账本和当前索引…";
    const [response,idx]=await Promise.allSettled([
      api("flash?"+new URLSearchParams({device_id:d.device_id})),
      d.active_index?cachedIndex(d.active_index):null
    ]);
    if(request!==generation || !active())return;
    const alerts=[];
    let ledger=response.value,index=idx.value;
    if(response.status==="rejected")alerts.push(response.reason.message);
    if(ledger && ((ledger.device_id && ledger.device_id!==d.device_id) ||
        (ledger.build_id && ledger.build_id!==d.build_id))){
      alerts.push("账本与当前设备或固件不匹配，请刷新。");
      ledger=null;
    }
    if(!index || !d.active_index || index.digest!==d.active_index || (index.build_id && index.build_id!==d.build_id)){
      alerts.push("请先绑定与设备匹配的固件索引。");
      index=null;
    }
    if(ledger?.supported===false)alerts.push("当前固件不支持参数 Flash。");
    if(!d.online)alerts.push("设备离线，旧绑定待重新核对。");
    const {boot,rows}=flashRows(ledger,d,index);
    $("flash-alert").textContent=alerts.join(" ");
    if(boot){
      $("flash-heading").textContent="MCU 启动覆盖列表";
      $("flash-source").textContent="本次连接已核对 · "+boot.entries.length+" / 32";
      $("flash-access").hidden=boot.can_remove!==true;
    }
    data={d,request,rows,ledger,boot};
    render();
  }
  function check(){
    if(!data || !active() || data.request!==generation || watchSession()!==watchSession(data.d) ||
       device()?.build_id!==data.d.build_id || device()?.active_index!==data.d.active_index)
      throw Error("设备或索引已变更，请刷新。");
  }
  function render(){
    if(!data)return;
    saveTab("flash."+data.d.device_id,{query:query.value});
    list.replaceChildren();
    const term=query.value.trim().toLowerCase();
    const visible=data.rows.filter(row=>label(row,row.key).includes(term));
    if(!visible.length){
      list.append(element("p","flash-empty",!data.ledger?"网关账本暂时不可用。":term?"没有匹配的变量" :data.boot?"当前构建没有启动覆盖项。":"当前固件暂无确认记录。"));
      return;
    }
    const head=element("div","flash-grid flash-head");
    for(const title of ["变量 / 地址","RAM 最新值","Flash 保存值","状态 / 确认时间","操作"])head.append(element("span","",title));
    list.append(head);
    const watching=currentKeys();
    for(const row of visible){
      const line=element("div","flash-grid ledger-row");
      const name=element("details","flash-identity");
      name.append(element("summary","",row.name||row.key),
        element("small","",[row.file&&row.file+(row.line?":"+row.line:""),"固件 "+short(row.build_id),
          "索引 "+short(row.index_digest),"boot "+value(row.boot_id),row.key].filter(Boolean).join(" · ")));
      const identity=element("div");
      identity.append(name,element("small","",[hex(row.address),row.type_name,row.size&&row.size+" B"].filter(Boolean).join(" · ")));
      const ram=element("strong","flash-number","—");
      if(!row.issue){
        ram.dataset.ram=row.key;
        ram.dataset.baseline=value(row.record?.current_value);
        ram.textContent=value(currentValue(row.key)??row.record?.current_value);
      }
      const saved=element("strong","flash-number",value(row.value));
      const state=element("div","flash-status");
      const stateText=row.issue || (data.boot?"启动时覆盖":row.record.state==="verified_this_boot"?"本次启动确认":
        row.record.state==="last_confirmed"?"上次确认":"未核验");
      state.append(element("span","flash-chip "+(row.issue?"caution":""),stateText));
      if(row.confirmed_at)state.append(element("small","",when(row.confirmed_at)));
      const actions=element("div","row flash-actions");
      if(row.issue)actions.append(element("small","","暂停监看"));
      else if(watching.has(row.key)){
        actions.append(button("查看监听",()=>inspect(row.key)));
        if(leases.has(watchSession()+"/"+row.key))actions.append(button("停止监看",()=>monitor(row,false),busy));
      }else actions.append(button("临时监看",()=>monitor(row,true),busy||!device()?.online));
      if(data.boot?.can_remove===true&&!row.issue){
        const remove=button("移出车端 Flash",()=>removeEntry(row),busy);
        remove.className="danger-text";
        actions.append(remove);
      }
      line.append(identity,ram,saved,state,actions);
      list.append(line);
    }
  }
  async function removeEntry(row){
    check();
    if(busy||!data.rows.includes(row)||row.issue||!data.boot?.can_remove)return;
    const d=device(), grant=ctx.writeAccess(d), request=generation;
    if(!grant)throw Error("请先申请调参权限");
    if(!confirm("从 "+d.name+" 的启动覆盖列表移除 "+row.name+"？当前 RAM 值保持不变。"))return;
    check();
    busy=true;
    try{
      const result=await ctx.mutate("flash_remove",{key:row.key,index:d.active_index,build_id:d.build_id,
        expected_hex:row.raw_hex,control_id:grant.id});
      if(generation!==request)return;
      check();
      await load();
      if(result.state!=="removed"||!data?.boot||watchSession(d)!==watchSession()||
         data.boot.entries.some(e=>e.address===row.address))throw Error("车端移除尚未核实，请刷新");
      info.textContent="已从 MCU 启动覆盖列表移除 "+row.name;
    }finally{busy=false;if(data)render();}
  }
  async function monitor(row,on){
    check();
    if(busy)return;
    const request=generation, lease=watchSession()+"/"+row.key;
    if(row.issue || !device()?.online || (on && currentKeys().has(row.key)) || (!on && !leases.has(lease)))return;
    busy=true;
    try{
      await changeSource(row.key,"temporary",on?Math.max(20,device().min_period||1):null);
      if(on)leases.add(lease);else leases.delete(lease);
      if(request===generation)info.textContent=on?"已临时监看 "+row.name+"，只读取 RAM。":"已停止临时监看 "+row.name;
    }finally{busy=false;if(data)render();}
  }
  $("flash-refresh").onclick=()=>run(load);
  query.oninput=render;
  function tick(){
    if(!active()||!data)return;
    for(const el of list.querySelectorAll("[data-ram]")){
      const text=value(currentValue(el.dataset.ram)??el.dataset.baseline);
      if(el.textContent!==text)el.textContent=text;
    }
  }
  return {load,reset,tick,forget:key=>leases.delete(watchSession()+"/"+key)};
}
