// Shared by the browser workbench and the extension host. Device sessions own
// temporary watches. Saved definitions stay on the gateway.
(function expose(root) {
  "use strict";
  const applicable = (g,d) => !g.build_id || g.build_id === d.build_id;
  function fromDocument(scheme,d) {
    const map = scheme.groups || {};
    let owner = d.device_id;
    if (d.source === "remote") {
      // Host keys differ from Edge keys. Do not merge ambiguous device buckets.
      const candidates = Object.keys(map).filter(id=>map[id].some(g=>applicable(g,d)));
      owner = d.remote_id || (Object.hasOwn(map,owner) ? owner : candidates[0]);
      if (!d.remote_id && candidates.length>1 && !Object.hasOwn(map,d.device_id))
        throw new Error("方案包含多台设备，请在对应设备上核对分组");
    }
    const groups = (map[owner] || []).filter(g=>applicable(g,d));
    return {name:scheme.name,id:scheme.id,groups};
  }

  function stamp(snapshot,d) {
    const p=snapshot?.device_schemes?.[d?.device_id];
    return JSON.stringify([snapshot?.instance_id,d?.device_id,d?.session_id,d?.build_id,d?.active_index,
      d?.online,d?.source==="remote"?d.edge_revision:snapshot?.revision,p?.groups_revision,p?.active,p?.names]);
  }

  async function catalog(snapshot,d,read) {
    const p=snapshot.device_schemes[d.device_id];
    const entries=[];
    for (const name of p.names) {
      if (name===p.active && Array.isArray(p.groups)) {
        entries.push({name,id:p.active_id,groups:p.groups});
        continue;
      }
      try {
        let scheme=d.source!=="remote" && Object.hasOwn(snapshot.schemes||{},name) ? snapshot.schemes[name] : null;
        if (!scheme) {
          const doc=await read("schemes/export?"+new URLSearchParams({device_id:d.device_id,name}));
          scheme=doc.scheme;
        }
        if (!scheme || scheme.name!==name || !scheme.groups || Array.isArray(scheme.groups))
          throw new Error("未返回完整的方案分组");
        entries.push(fromDocument(scheme,d));
      } catch(error) {
        entries.push({name,error:error.message,groups:[]});
      }
    }
    return entries;
  }

  function members(groups) {
    const rows=new Map();
    for (const g of groups) for (const [key,period] of Object.entries(g.variables||{})) {
      if (!rows.has(key)) rows.set(key,{key,groups:[],period:null});
      const row=rows.get(key);
      row.groups.push({id:g.id,name:g.name,period,enabled:g.enabled!==false});
      if (g.enabled!==false) row.period=Math.min(period,row.period??Infinity);
    }
    return [...rows.values()];
  }

  function edit(plan,key,period,groupId,newId) {
    if (!plan || plan.error) throw new Error("方案不可用，请刷新");
    const groups=plan.groups.map(g=>({...g,variables:{...g.variables}}));
    let g=groups.find(x=>x.id===groupId);
    if (groupId==null && period!==null) {
      g=groups.find(x=>x.name==="默认组");
      if (!g) {
        g={id:newId,name:"默认组",enabled:false,log_enabled:false,default_enabled:false,default_log_enabled:false,variables:{},log_sites:[],log_period_ms:100,log_alarm:false};
        groups.push(g);
      }
    }
    if (!g) throw new Error("分组已变化，请刷新");
    if (period===null) delete g.variables[key];
    else g.variables[key]=period;
    return groups;
  }

  class Selection {
    constructor() {
      this.checked=new Map();
      this.added=new Set();
    }
    // The batch owns only the keys it actually added. Shared keys survive
    // until the last selection lets go, even if the first box is cleared.
    async toggle(plan,on,existing,send) {
      const id=plan.id||plan.name;
      const next=new Map(this.checked);
      if (on) next.set(id,new Map(members(plan.groups).filter(x=>x.period).map(x=>[x.key,x.period])));
      else next.delete(id);
      const required=new Map();
      for (const set of next.values()) for (const [key,ms] of set)
        required.set(key,Math.min(required.get(key)??Infinity,ms));
      let added=0,removed=0;
      for (const key of this.added) if (!required.has(key)) {
        await send(key,null);
        this.added.delete(key);
        removed++;
      }
      if (on) for (const [key,ms] of next.get(id)) if (!existing.has(key)) {
        // Keep the partial batch releasable when one of the requests fails.
        if (await send(key,ms)===false) {
          next.get(id).delete(key);
          continue;
        }
        this.checked=next;
        this.added.add(key);
        added++;
      }
      if (!next.get(id)?.size) next.delete(id);
      this.checked=next;
      return {added,removed};
    }
    forget(key) {
      this.added.delete(key);
      for (const [id,keys] of this.checked) {
        keys.delete(key);
        if (!keys.size) this.checked.delete(id);
      }
    }
  }
  // Accept only a complete MCU report for the exact session and index.
  function bootList(ledger,d) {
    const b=ledger?.boot_list;
    if (!d?.online || !d.build_id || !d.active_index || !d.session_id ||
        b?.source!=="mcu" || b.complete!==true || b.device_id!==d.device_id ||
        b.session_id!==d.session_id || b.build_id!==d.build_id || b.index_digest!==d.active_index ||
        !Array.isArray(b.entries) || b.entries.length>32) return null;
    const seen=new Set();
    for(const e of b.entries){
      if(!e || ![1,2,4].includes(e.size) || !Number.isSafeInteger(e.address) || e.address<=0 ||
         e.address>0xffffffff-e.size || e.address%e.size || typeof e.raw_hex!=="string" ||
         !/^[0-9a-f]+$/i.test(e.raw_hex) || e.raw_hex.length!==e.size*2)return null;
      for(let i=0;i<e.size;i++){
        if(seen.has(e.address+i))return null;
        seen.add(e.address+i);
      }
    }
    return b;
  }
  const model={catalog,stamp,members,edit,Selection,bootList};
  if (typeof module!=="undefined") module.exports=model;
  else root.SmartCarPlans=model;
})(globalThis);
