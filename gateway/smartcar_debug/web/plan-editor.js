// Member changes are serialized. Manual watches and cross-plan selections are
// temporary leases. They must not overwrite the active plan or its group switches.
export function createPlanEditor({
  ui, workspace, annotations, plansModel,
  renderSymbols, renderWatch, invalidateWatch, forgetFlash, openLogGroup, isLogPage, showPage,
}) {
  const {$, button, element, run, options, feedback} = ui;
  const {state, client, api, accept, mutate, device, deviceSchemes, watchSession, temporaryWatch, watchDrafts} = workspace;
  const {symbolLabel, annotationForIndex} = annotations;

  function invalidate() {
    planSignature = listSignature = null;
  }

  let library = [], catalogStamp, selection = new Map(), leaseScope;
  const manualKeys=new Set();
  let loadingPlans = false, listSignature;
  const expandedPlans = new Set();

  function libraryUpdate(force = false) {
    const d = device(), snapshot = state.snapshot;
    const stamp = plansModel.stamp(snapshot,d);
    if (stamp === catalogStamp && !force) return;
    const scope = JSON.stringify([snapshot?.instance_id,watchSession(),d?.active_index,d?.online]);
    if (scope !== leaseScope) {
      selection = new Map();
      manualKeys.clear();
      watchDrafts.clear();
      expandedPlans.clear();
      leaseScope = scope;
    }
    catalogStamp = stamp;
    library = [];
    loadingPlans = Boolean(d?.online && deviceSchemes().names?.length);
    invalidate();
    invalidateWatch();
    renderPlans();
    if (!loadingPlans) return;
    plansModel.catalog(snapshot,d,api).then(entries=>{
      if (stamp !== catalogStamp) return;
      library = entries;
      loadingPlans = false;
      invalidate();
      invalidateWatch();
      renderPlans();
      renderSymbols();
      renderWatch();
    }).catch(error=>feedback(error.message,true));
  }

  function currentKeys() {
    return new Set(Object.keys(temporaryWatch.get(watchSession()) || {}));
  }

  function forgetWatch(key) {
    manualKeys.delete(key);
    for (const [id,keys] of selection) {
      keys.delete(key);
      if (!keys.size) selection.delete(id);
    }
    watchDrafts.delete(key);
    forgetFlash(key);
    listSignature=null;
  }

  function planMemberships(key) {
    return library.flatMap(p=>p.groups.filter(g=>g.variables?.[key]).map(g=>({plan:p,group:g})));
  }

  function renderLibrary() {
    syncChecks();
    const index = state.activeIndex;
    const sig = JSON.stringify([catalogStamp,index?.digest,loadingPlans,[...expandedPlans],[...selection].map(([id,keys])=>[id,keys.size]),saving]);
    if (sig===listSignature) return;
    listSignature=sig;
    if(!$("plan-library").hidden){
      const byKey=new Map((index?.variables||[]).map(v=>[v.key,v]));
      const container=$("plan-list");
      container.replaceChildren();
      if (!library.length) container.append(element("small","",loadingPlans ? "正在读取方案…" : "暂无方案，可直接手动监听。"));
      for (const plan of library) {
        const id=plan.id||plan.name, open=expandedPlans.has(id), members=plansModel.members(plan.groups);
        const box=element("div","plan-card"),line=element("div","plan-line");
        const toggle=element("input","");
        toggle.type="checkbox";
        const held=selection.get(id);
        const eligible=members.filter(m=>m.period && byKey.get(m.key)?.readable);
        toggle.checked=!!held?.size;
        toggle.indeterminate=!!held?.size && eligible.some(m=>!held.has(m.key));
        toggle.disabled=saving || !device()?.online || (!toggle.checked && (!!plan.error || !eligible.length));
        toggle.setAttribute("aria-label","监听方案 "+plan.name);
        toggle.title=toggle.checked?"从当前监听移除该方案的变量":"将方案变量加入当前监听";
        toggle.onchange=()=>run(()=>togglePlan(plan,toggle.checked));
        const name=button((open?"▾  ":"▸  ")+plan.name,()=>{
          if(open) expandedPlans.delete(id); else expandedPlans.add(id);
          renderLibrary();
        });
        name.className="plan-name";
        name.setAttribute("aria-expanded",String(open));
        if(plan.name!==deviceSchemes().active||held?.size)line.append(toggle);
        line.append(name);
        if (plan.name===deviceSchemes().active) line.append(element("small","saved-source","当前方案"));
        const siteCount=new Set(plan.groups.flatMap(g=>g.log_sites||[])).size;
        line.append(element("small","",plan.error?"读取失败":members.length+" 变量 · "+siteCount+" 日志"));
        box.append(line);
        if (open) {
          for(const g of plan.groups){
            if(!g.log_sites?.length)continue;
            const row=element("div","plan-member");
            row.append(element("strong","",g.name+" · 日志"),
              element("small","",g.log_sites.length+" 个调用点 · "+(g.log_period_ms??100)+" ms"+(g.log_alarm?" · 告警":"")+(g.enabled===false?" · 停用":"")));
            if(plan.name===deviceSchemes().active)row.append(button("编辑日志",()=>editGroupLogs(g),saving));
            box.append(row);
          }
          if (plan.error || !members.length) box.append(element("small","",plan.error||"暂无变量"));
          for (const m of members) {
            const v=byKey.get(m.key);
            const row=element("div","plan-member");
            row.append(element("strong","",symbolLabel(v?.name||m.key, annotationForIndex(index?.digest,m.key))));
            if (!v) row.append(element("small","","未匹配索引"));
            for (const group of m.groups) {
              const item=element("div","source-line");
              item.append(element("span","",group.name+" · "+group.period+" ms"+(group.enabled?"":" · 停用")));
              const remove = button("移出组", () => {
                if (confirm("从「" + plan.name + " / " + group.name + "」移除 " + (v?.name || m.key) + "？")) {
                  return saveMember(plan, m.key, null, group.id);
                }
              }, saving);
              remove.className="danger-text";
              remove.title="从「"+plan.name+" / "+group.name+"」移除，不影响其他来源";
              item.append(remove);
              row.append(item);
            }
            box.append(row);
          }
        }
        container.append(box);
      }
    }
  }

  async function togglePlan(plan,on) {
    if (saving || !library.includes(plan)) throw Error("方案已变化，请重新选择");
    const scope=leaseScope, owner=selection, id=plan.id||plan.name;
    const readable=new Set(state.activeIndex?.variables.filter(v=>v.readable).map(v=>v.key));
    const keys=owner.get(id)||new Set();
    const entries=plansModel.members(plan.groups);
    const requested=on ? entries.filter(m=>m.period && readable.has(m.key)).map(m=>m.key) : [...keys];
    const shared=new Set();
    if(!on)for(const [other,set] of owner)if(other!==id)for(const key of set)shared.add(key);
    saving=true;
    renderLibrary();
    let changed=0;
    try {
      for(const key of requested){
        if(scope!==leaseScope || !device()?.online)throw Error("设备已切换或离线，请核对监听");
        const present=currentKeys().has(key);
        if(on && present && ![...owner.values()].some(set=>set.has(key)))manualKeys.add(key);
        if(on ? !present : present && !shared.has(key) && !manualKeys.has(key)){
          const entry=entries.find(item=>item.key===key);
          await updateTemporary(key,on?Math.max(entry?.period||20,device().min_period||1):null);
          changed++;
        }
        if(on){keys.add(key);owner.set(id,keys);}
        else keys.delete(key);
      }
      feedback(on?"已添加 "+changed+" 个监听":"已从当前监听移除 "+changed+" 个变量");
    } finally {
      if(!keys.size)owner.delete(id);
      saving=false;
      listSignature=null;
      renderLibrary();
      renderWatch();
    }
  }

  function saveMember(plan,key,period,groupId) {
    return enqueueGroupTask(async () => {
      if (!library.includes(plan)) throw new Error("方案已变化，请重新选择");
      const d = device(), live = deviceSchemes();
      const revision = live.groups_revision ?? (d?.source === "remote" ? undefined : state.snapshot.groups_revision);
      if (!Number.isInteger(revision) || !d?.build_id || !d?.online ||
          (d.source === "remote" && !Number.isInteger(d.edge_revision))) {
        throw new Error("请刷新设备和分组版本");
      }
      const source = plan.name === live.active && hasGroups(live)
        ? {name: live.active, id: live.active_id, groups: live.groups}
        : plan;
      const groups = plansModel.edit(source, key, period, groupId, crypto.randomUUID?.() || client + "-" + Date.now());
      saving = true;
      syncChecks();
      feedback("正在保存…");
      try {
        const result = await mutate("groups_apply", {
          scheme: plan.name, build_id: d.build_id, base_groups_revision: revision,
          groups: groups.map((g, order) => ({...g, order, build_id: g.build_id || d.build_id})),
        });
        if (result.type !== "snapshot") throw new Error("分组保存未确认，请刷新");
        feedback((period === null ? "已移出分组 · " : "已保存到 · ") + plan.name);
      } finally {
        saving = false;
        renderPlans();
        renderSymbols();
        renderWatch();
      }
    });
  }

  let planSignature, planScope;
  let saving = false;
  let groupTaskQueue = Promise.resolve();
  const hasGroups = plan => Boolean(plan.active && Array.isArray(plan.groups));
  const groupKey = group => "group:" + group.id;
  const defaultPeriod = (d = device()) => Math.min(65535, Math.max(20, d?.min_period || 1));

  function enqueueGroupTask(task) {
    // A queued click belongs to the device, session and plan the operator saw.
    // Read the fresh revision at execution time, after earlier saves have completed.
    const target = () => JSON.stringify([state.snapshot?.instance_id, watchSession(), device()?.active_index,
      device()?.build_id, deviceSchemes().active_id, deviceSchemes().active]);
    const submitted = target();
    const next = groupTaskQueue.then(() => {
      if (submitted !== target()) throw new Error("设备或方案已切换，请重新操作");
      return task();
    });
    groupTaskQueue = next.catch(() => {});
    return next;
  }

  function renderPlans() {
    renderLibrary();
    const d = device(), p = deviceSchemes();
    const scope = JSON.stringify([watchSession(), d?.active_index, p.active, p.active_id]);
    const signature = JSON.stringify([scope, d?.online, p.names, p.groups,state.activeIndex?.digest]);
    if (signature === planSignature) return;
    const changed = scope !== planScope;
    planScope = scope;
    planSignature = signature;
    if (changed) {
      feedback("");
      watchDrafts.clear();
    }
    const online = Boolean(d?.online);
    const groups = hasGroups(p) ? p.groups : [];
    const names = p.names || [];
    const plans = names.map(name => [name, name]);
    if (!p.active) plans.unshift(["", "未选择方案"]);
    options($("schemes"), plans, p.active || "");
    $("schemes").disabled = !online || !names.length;
    $("new-plan").disabled = $("save").disabled = !online;
    $("plan-more").hidden = !p.active;
    $("fold-groups").hidden = !groups.length;
    for (const id of ["rename-plan","copy-plan","delete"]) $(id).disabled = !online || !p.active;
    const logCount=new Set(groups.flatMap(g=>g.log_sites||[])).size;
    $("plan-summary").textContent=p.active?groups.length+" 组 · "+plansModel.members(groups).length+" 变量 · "+logCount+" 日志":"";
    $("new-group").disabled=!online||groups.length>=32||!hasGroups(p);
    $("group-count").textContent=groups.length?groups.length+" 组 · 勾选启用监听":"0 组";
    if(changed) {
      closeEdit("group");
      closeEdit("plan");
      expandedGroups.clear();
    }
    const list=$("group-list");
    list.replaceChildren();
    for(const group of groups){
      const item=element("div","group-line");
      const pick=element("input","group-check");
      pick.type="checkbox";
      pick.checked=group.enabled!==false;
      pick.setAttribute("aria-label","启用监听组 "+group.name);
      pick.title="本次连接监听组内变量，不影响日志";
      pick.onchange=()=>run(async()=>{
        const on=pick.checked;
        try{
          await editGroups(all=>{findGroup(all,group.id).enabled=on;});
          feedback((on?"已启用分组 · ":"已停用分组 · ")+group.name);
        }finally{
          planSignature=null;renderPlans();renderSymbols();renderWatch();
        }
      });
      const label=button(group.name,()=>{
        if(expandedGroups.has(group.id))expandedGroups.delete(group.id);else expandedGroups.add(group.id);
        planSignature=null;renderPlans();
      });
      label.className="group-name";
      label.setAttribute("aria-expanded",String(expandedGroups.has(group.id)));
      const rename=button("重命名分组",()=>groupEdit("rename",group),!online);
      const remove=button("删除分组",()=>groupEdit("delete",group),!online);
      remove.className="remove";
      remove.title="删除分组及其订阅 · "+group.name;
      remove.setAttribute("aria-label","删除分组 "+group.name);
      const add=button("找变量",()=>{
        $("query").focus();
        feedback("点击变量旁的「分组」，勾选「"+group.name+"」及其他目标组");
      },!online);
      add.title="将左侧变量添加到 "+group.name;
      const keys=Object.keys(group.variables||{});
      const logCount=(group.log_sites||[]).length;
      const auto=element("label","check");
      const autoBox=element("input","group-default");
      autoBox.type="checkbox";
      autoBox.checked=group.default_enabled??pick.checked;
      autoBox.disabled=!online||saving;
      autoBox.title="下次连接时自动监听组内变量";
      autoBox.onchange=()=>run(async()=>{
        const value=autoBox.checked;
        try{await editGroups(all=>{findGroup(all,group.id).default_enabled=value;});}
        finally{planSignature=null;renderPlans();}
      });
      auto.append(autoBox,document.createTextNode("默认开启"));
      const more = element("details", "more-actions");
      const summary = element("summary", "", "更多");
      summary.setAttribute("aria-label", "更多分组操作 " + group.name);
      const tools = element("div", "");
      tools.append(rename, remove);
      more.append(summary, tools);
      item.append(pick, label, element("small", "", keys.length+" 变量"), auto, add,
        button("日志 "+logCount,()=>editGroupLogs(group),!online), more);
      if(expandedGroups.has(group.id)){
        const rows=element("div","group-members");
        const vars=new Map(state.activeIndex?.variables.map(v=>[v.key,v.name]));
        if(!keys.length)rows.append(element("small","","点「找变量」，再用变量旁的「加入分组」。"));
        for(const key of keys){
          const name=symbolLabel(vars.get(key)||key,annotationForIndex(state.activeIndex?.digest,key));
          const del = button("移出", () => {
            if (confirm("从分组「" + group.name + "」移除 " + name + "？这会修改已保存的方案。")) {
              return changeSource(key, groupKey(group), null);
            }
          }, !online);
          del.title="从 "+group.name+" 移除 "+name;
          del.className="remove";
          del.setAttribute("aria-label", del.title);
          const row=element("div","row");
          row.append(element("span","",name),element("small","",group.variables[key]+" ms"),del);
          rows.append(row);
        }
        item.append(rows);
      }
      list.append(item);
    }
    syncChecks();
    $("group-hint").textContent=!p.active?"在上方选择或新建方案即可添加分组。":
      !hasGroups(p)?"此设备使用旧版方案。":!groups.length?"点「新建分组」保存常用变量和日志。":"";
  }

  const expandedGroups=new Set();
  function syncChecks(){
    const groups=deviceSchemes().groups||[];
    $("group-list").querySelectorAll(".group-check").forEach((pick,i)=>{
      const g=groups[i];
      if(!g)return;
      pick.checked=g.enabled!==false;
      pick.disabled=saving||!device()?.online;
      const automatic = pick.closest(".group-line").querySelector(".group-default");
      automatic.disabled = pick.disabled;
      automatic.checked = g.default_enabled ?? pick.checked;
    });
  }
  function editGroupLogs(group){
    if(!$("plan-library").hidden)$("show-plans").click();
    showPage("logs");
    openLogGroup(group.id);
  }

  function findGroup(groups,id) {
    const g = groups.find(item => item.id === id);
    if (!g) throw new Error("分组已变化，请重新选择");
    return g;
  }

  function editGroups(edit) {
    return enqueueGroupTask(async () => {
      const d = device(), p = deviceSchemes();
      const revision = p.groups_revision ?? (d?.source === "remote" ? undefined : state.snapshot.groups_revision);
      if (!d?.online || !d.build_id || !hasGroups(p) || !Number.isInteger(revision) ||
          (d.source === "remote" && !Number.isInteger(d.edge_revision))) {
        throw new Error("缺少设备、活动方案或分组版本，请刷新后再操作");
      }
      const groups = p.groups.map(g => ({...g, variables:{...g.variables}, log_sites:[...(g.log_sites || [])]}));
      edit(groups);
      saving = true;
      syncChecks();
      feedback("正在保存…");
      try {
        const result = await mutate("groups_apply", {
          scheme:p.active, build_id:d.build_id, base_groups_revision:revision,
          groups:groups.map((g, order) => ({...g,order,build_id:g.build_id || d.build_id,
            enabled:g.enabled !== false,log_period_ms:g.log_period_ms ?? 100,log_alarm:g.log_alarm ?? false}))
        });
        const current = device();
        if (result.type !== "snapshot" || current?.device_id !== d.device_id ||
            current?.session_id !== d.session_id || deviceSchemes().active !== p.active)
          throw new Error("方案已变化，请核对保存结果");
        feedback("已保存到「" + p.active + "」");
        return result;
      } catch (error) {
        feedback(error.message, true);
        throw error;
      } finally {
        saving = false;
        renderPlans();
        renderSymbols();
        renderWatch();
      }
    });
  }

  function closeEdit(kind){
    $(kind+"-edit").hidden=true;
    if(kind==="plan"){
      $("schemes").hidden=false;
      $("plan-actions").hidden=false;
    }
  }

  function inlineEdit(kind,title,value,commit){
    const form=$(kind+"-edit"),input=kind==="plan"?$("scheme-name"):$("group-name");
    const scope=planScope,revision=state.snapshot.revision,edge=device()?.edge_revision,groups=deviceSchemes().groups_revision;
    if(kind==="plan"){
      $("schemes").hidden=true;
      $("plan-actions").hidden=true;
    }else{
      const parent=isLogPage()?$("log-editor"):$("group-tools");
      parent.after(form);
    }
    form.hidden=false;
    input.placeholder=title;
    input.value=value;
    input.select();
    input.focus();
    form.onkeydown=e=>{if(e.key==="Escape"){e.preventDefault();closeEdit(kind);}};
    $(kind+"-cancel").onclick=()=>closeEdit(kind);
    form.onsubmit=async e=>{
      e.preventDefault();
      const name=input.value.trim(),submit=form.querySelector('[type="submit"]');
      if(submit.disabled)return;
      if(!name){feedback("名称不能为空",true);return;}
      if(scope!==planScope||revision!==state.snapshot.revision||edge!==device()?.edge_revision||groups!==deviceSchemes().groups_revision){
        closeEdit(kind);feedback("方案已变化，请重新操作",true);return;
      }
      submit.disabled=true;
      try{await commit(name);closeEdit(kind);}
      catch(err){feedback(err.message,true);}
      finally{submit.disabled=false;}
    };
  }
  const planEdit=(title,value,commit)=>inlineEdit("plan",title,value,commit);
  function groupEdit(action,group){
    if (action === "delete") {
      if (!confirm("删除分组「" + group.name + "」？组内的变量和日志订阅也会移除。")) return;
      return editGroups(groups => {
        findGroup(groups, group.id);
        groups.splice(groups.findIndex(g => g.id === group.id), 1);
      });
    }
    inlineEdit("group",group?"分组新名称":"输入分组名称",group?.name||"",async name=>{
      const id=group?.id||crypto.randomUUID?.()||client+"-"+Date.now();
      await editGroups(groups=>{
        if(groups.some(g=>g.name===name&&g.id!==id))throw Error("分组名已存在");
        if(group)findGroup(groups,id).name=name;
        else groups.push({id,name,enabled:false,default_enabled:false,log_enabled:false,default_log_enabled:false,variables:{},log_sites:[]});
      });
      if(isLogPage())openLogGroup(id);
    });
  }

  // Manual watches are shared across workbenches. Group and plot demand is separate.
  async function updateTemporary(key,period) {
    const scope=leaseScope;
    const result=await mutate("watch_temporary",{key,period});
    if(scope!==leaseScope || result.type!=="temporary_watch" || watchSession(result)!==watchSession())
      throw Error("监听会话已变化，请重新核对");
    const actual=result.entries[key];
    if(period==null ? actual!=null : actual!==period)throw Error("网关未确认监听修改");
    if(period==null)forgetWatch(key);
  }

  async function changeSource(key, id, period) {
    if (id === "temporary") {
      if(saving)throw Error("方案操作进行中，请稍后重试");
      await updateTemporary(key,period);
      forgetFlash(key);
      renderLibrary();
      feedback(period==null?"已从当前监听移除":"已更新监听 · "+period+" ms");
      return;
    }
    else if (id === "plot") await mutate("plot",{key,period});
    else if (id === "legacy" && !hasGroups(deviceSchemes()))
      await mutate("watch",{key,period,scheme:deviceSchemes().active || undefined});
    else if (id.startsWith("group:")) {
      await editGroups(groups => {
        const g = findGroup(groups,id.slice(6));
        if (period === null) delete g.variables[key];
        else g.variables[key] = period;
      });
    } else throw new Error("目标分组已变化，请重新选择");
    feedback(period==null?"已从方案移除":"方案已更新");
  }

  function pickGroups(title, groups, included, help="勾选可加入多个组，取消勾选可移出。不会更改临时监听或组开关。") {
    if (!groups.length) throw new Error("请先在当前方案中新建分组");
    const dialog=element("dialog","membership-picker");
    dialog.append(element("strong","",title),element("p","",help));
    const choices=groups.map(g=>{
      const label=element("label","check");
      const input=document.createElement("input");
      input.type="checkbox";
      input.value=g.id;
      input.checked=included(g);
      label.append(input,document.createTextNode(g.name));
      dialog.append(label);
      return input;
    });
    const actions=element("div","row");
    const confirm=button("确定",()=>dialog.close("save"));
    confirm.className="primary";
    actions.append(button("取消",()=>dialog.close()),confirm);
    dialog.append(actions);
    document.body.append(dialog);
    return new Promise(resolve=>{
      dialog.onclose=()=>{
        dialog.remove();
        resolve(dialog.returnValue==="save"?new Set(choices.filter(c=>c.checked).map(c=>c.value)):null);
      };
      dialog.showModal();
    });
  }

  async function editMembership(key, name, log=false) {
    const version=()=>{
      const p=deviceSchemes();
      return JSON.stringify([state.snapshot.instance_id,watchSession(),device()?.active_index,p.active,p.active_id,p.groups_revision]);
    };
    const before=version(), groups=deviceSchemes().groups||[];
    const has=g=>log?(g.log_sites||[]).includes(key):Object.hasOwn(g.variables||{},key);
    const selected=await pickGroups("分组 · "+name,groups,has);
    if (!selected || groups.every(g=>selected.has(g.id)===has(g))) return;
    await editGroups(list=>{
      if(before!==version())throw new Error("会话或分组已变化，请重新选择");
      const period=temporaryWatch.get(watchSession())?.[key]??defaultPeriod(device());
      for(const g of list){
        const add=selected.has(g.id);
        if(add===has(g))continue;
        if(log)g.log_sites=add?[...g.log_sites,key]:g.log_sites.filter(k=>k!==key);
        else if(add)g.variables[key]=period;
        else delete g.variables[key];
      }
    });
    feedback("已更新分组 · "+name);
  }

  async function setVariableWatch(key, on) {
    if (!device()?.online) throw new Error("设备离线");
    await changeSource(key,"temporary",on?defaultPeriod(device()):null);
  }
  $("show-plans").onclick=()=>{
    const panel=$("plan-library");
    panel.hidden=!panel.hidden;
    if(!panel.hidden){listSignature=null;renderLibrary();}
    $("show-plans").setAttribute("aria-expanded",String(!panel.hidden));
    $("show-plans").textContent=panel.hidden?"跨方案追加 ▾":"收起方案列表 ▴";
  };
  $("refresh-plans").onclick = ()=>run(async()=>{ accept(await api("workspace")); libraryUpdate(true); });
  $("new-group").onclick=$("add-log-group").onclick=()=>{
    if ($("group-list").hidden) $("fold-groups").click();
    groupEdit("create");
  };
  for(const action of ["rename","remove"])$(action+"-log-group").onclick=()=>run(()=>{
    const group=findGroup(deviceSchemes().groups,$("log-group").value);
    return groupEdit(action==="remove"?"delete":"rename",group);
  });
  $("schemes").onchange = () => {
    const name = $("schemes").value;
    $("schemes").value = deviceSchemes().active || "";
    if (name) run(()=>mutate("scheme_load",{name}));
  };
  $("new-plan").onclick = () => planEdit("输入新方案名称","",async name=>{
    const original = watchSession();
    const result = await mutate("scheme_create",{name});
    if (original!==watchSession() || result.selected!==device()?.device_id || !deviceSchemes().names.includes(name))
      throw new Error("请核对设备及新方案，再手动切换");
    await mutate("scheme_load",{name},result);
  });
  $("copy-plan").onclick = () => {
    const source = deviceSchemes().active;
    planEdit("复制方案",source+" 副本",
      async name=>{ await mutate("scheme_copy",{source,name}); feedback("已复制为「"+name+"」"); });
  };
  $("rename-plan").onclick = () => {
    const source = deviceSchemes().active;
    planEdit("重命名方案",source,name=>mutate("scheme_rename",{source,name}));
  };
  $("save").onclick = () => planEdit("输入快照名称","",async name=>{
    if (deviceSchemes().names.includes(name) && !confirm("覆盖「"+name+"」的快照？")) return;
    await mutate("scheme_save",{name});
    feedback("快照已保存 · "+name);
  });
  $("delete").onclick = () => {
    const name = deviceSchemes().active;
    if (name && confirm("删除方案「" + name + "」和其中所有分组？此操作无法撤销。")) run(() => mutate("scheme_delete", {name}));
  };

  return {
    invalidate, libraryUpdate, renderPlans, renderLibrary, currentKeys, forgetWatch, setVariableWatch,
    changeSource, editMembership, hasGroups, groupKey, planMemberships, closeEdit,
    get catalogStamp() { return catalogStamp; },
  };
}
