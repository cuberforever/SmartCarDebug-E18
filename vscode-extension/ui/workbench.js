(() => {
  "use strict";
  const api=acquireVsCodeApi(), root=document.querySelector("#app"), banner=document.querySelector("#notice");
  const monitor=root.dataset.view==="monitor"||document.body.classList.contains("monitor");
  const full=document.body.classList.contains("full"), local=api.getState()||{};
  const folds=new Set(local.folds||(full?["groupSettings"]:["mcp","flash","logs"]));
  let s, signature, editor, pending, focus, busy=false;
  const el=(tag,cls,text)=>{
    const n=document.createElement(tag);
    if(cls)n.className=cls;
    if(text!==undefined)n.textContent=String(text);
    return n;
  };
  function box(cls,...children){
    const n=el("div",cls); n.append(...children.filter(x=>x!=null));return n;
  }
  const hint=t=>el("span","hint",t);
  const number=n=>n==null?"—":String(n);
  // Keep filters and edits local to this panel and device session.
  // Search never changes subscriptions or sends traffic to the gateway.
  const filters = {watch: "", logs: ""};
  const logDrafts = new Map();
  let inFlight;
  const revisions = () => ({revision:s.revision, groupsRevision:s.groupsRevision, edge:s.edge});
  const saveView = () => api.setState({...local, folds:[...folds]});
  function send(action, data = {}) {
    if (busy) return;
    if (["period","remove"].includes(action) && data.group?.startsWith("named:")) {
      data.group = data.group.slice(6);
      data.named = true;
    }
    const stamp = editor ? {revision:editor.revision, groupsRevision:editor.groupsRevision, edge:editor.edge} : revisions();
    inFlight = {action, scope:s.scope, key:data.key, group:data.group};
    busy = true;
    root.setAttribute("aria-busy","true");
    banner.textContent = "";
    api.postMessage({action, scope:s.scope, ...stamp, ...data});
  }
  function button(title,run,cls="",tip=title,disabled=false) {
    const b=el("button",cls,title);b.type="button";b.title=tip;b.setAttribute("aria-label",tip);
    b.disabled=!!disabled;
    b.onclick=()=>{if(!busy && !b.disabled)typeof run==="string"?send(run):run();};
    return b;
  }
  function check(text,checked,change,disabled=false,title=text) {
    const label=el("label","check"), input=el("input");input.type="checkbox";input.checked=!!checked;
    input.disabled=!!disabled;input.setAttribute("aria-label",title);label.title=title;
    input.onchange=()=>{if(busy||input.disabled){input.checked=!!checked;return;}change(input.checked);};
    label.append(input,document.createTextNode(text));return label;
  }
  if (document.body.classList.contains("annotation-page")) {
    window.startSmartCarAnnotation({api, root, banner, el, box, hint, button});
    return;
  }

  function aiButton(title, action, tip, target) {
    const disabled = s.annotationAIBusy || s.trusted===false || !s.online || !s.bound;
    const reason = s.trusted===false ? "请先信任工作区" : s.annotationAIBusy ? "标注进行中，可在进度通知中取消" : tip;
    return button(title,()=>api.postMessage({action,scope:s.scope,...(target && {target})}),"link",reason,disabled);
  }
  function annotationTools(tools) {
    if (!s.annotationAIAvailable) return;
    tools.append(aiButton("AI 批量标注","annotationBatch","按文件、监听列表或全部变量补全空白，可先预览"),
      aiButton("标注任务","annotationJobs","查看进度、选择写入或撤销本次 AI 标注"));
  }
  function liveValue(row){
    if(row.value==null)return "—";
    const note=row.annotation, enums=note?.enum_labels;
    const label=enums&&Object.hasOwn(enums,String(row.value))?enums[String(row.value)]:"";
    const value=number(row.value)+(note?.unit?" "+note.unit:"");
    return label?label+" ("+value+")":value;
  }
  function section(id,name,count,content,tools=[],sub=false){
    const group=el("section",sub?"sub":""), on=!folds.has(id);
    const toggle=button(name,()=>{
      if(on)folds.add(id);else folds.delete(id);
      saveView();draw();
      if(id==="flash")api.postMessage({action:"flashVisibility",visible:!on});
    },"grow title");
    toggle.setAttribute("aria-expanded",String(on));
    content.id = "section-" + id;
    if (on) toggle.setAttribute("aria-controls",content.id);
    group.dataset.section=id;
    group.append(box("bar",toggle,hint(count),...tools));
    if(on)group.append(content);
    return group;
  }
  function field(value,aria){
    const input=el("input","entry");input.value=value;input.setAttribute("aria-label",aria);
    input.onkeydown=e=>{if(e.key==="Escape"){editor=null;draw();}};
    return input;
  }
  function nameForm(action,group) {
    const form=el("form","tools inset"), input=field(editor?.draftName ?? group?.name ?? "",action==="group"?"分组名":"新方案名称");
    input.oninput=()=>{ if (editor) editor.draftName = input.value; };
    input.maxLength=64;input.required=true;input.placeholder=action==="group"?"输入分组名称":({createPlan:"空方案名称",renamePlan:"新名称",copyPlan:"副本名称",savePlan:"快照名称"})[action];
    const submit=el("button","primary","保存");submit.type="submit";
    form.onsubmit=e=>{
      e.preventDefault();
      if (!input.value.trim()) {input.focus();return;}
      send(action,{name:input.value.trim(),group:group?.id,activate:action==="createPlan"});
    };
    form.append(input,submit,button("取消",()=>{editor=null;draw();}));
    queueMicrotask(()=>input.focus());return form;
  }
  function start(type,key,group) {
    if (type === "group") folds.delete("groupSettings");
    if (!full && type === "createPlan") folds.delete("plans");
    saveView();
    editor = {type, key, group, ...revisions()};
    draw();
  }
  const is=(type,key,group)=>editor?.type===type&&editor.key===key&&editor.group===group;
  const controls = window.createSmartCarControls({box, el, button, field, hint, check});
  const webLinks = () => controls.webLinks(s.status);
  const listFilter = (kind,entries) => controls.listFilter(kind,entries,filters);
  const logRateControl = options => controls.logRateControl(options,{logDrafts,revisions,draw,send});

  function connection() {
    const wrap = controls.connectionPanel(s,local,saveView);
    if (!full) return wrap;
    const plans=el("select","grow");plans.setAttribute("aria-label","当前方案");
    if(!s.active)plans.append(new Option("当前工作区","",true,true));
    for(const n of s.plans)plans.append(new Option(n,n,false,n===s.active));
    plans.disabled=!s.online||!s.plans.length;
    plans.onchange=()=>{if(plans.value)send("load",{name:plans.value});};
    const planTools=box("plan-tools",box("tools",el("strong","","当前方案"),plans,button("新建",()=>start("createPlan"),"primary","新建空方案",!s.online)));
    const actions=box("tools plan-actions",button("导入方案","importPlan","link","从 JSON 导入",!s.online),
      button("保存快照",()=>start("savePlan"),"link","保存 Watch、波形与收藏",!s.online));
    if(s.active)actions.append(button("重新加载",()=>send("load",{name:s.active}),"link"),button("完整复制",()=>start("copyPlan"),"link"),button("重命名",()=>start("renamePlan"),"link"),
      button("导出方案","exportPlan","link"),button("删除方案","deletePlan","danger","删除当前共享方案",!s.online));
    planTools.append(actions,hint("快照包含波形采样。新建后切换方案，复制和导入保留当前方案。"));
    if(editor?.type?.endsWith("Plan"))planTools.append(nameForm(editor.type));
    return box("management-head",wrap,planTools);
  }
  const expandedPlans=new Set();
  function planList(){
    const body=box("items plan-library");
    if(!full&&is("createPlan"))body.append(nameForm("createPlan"));
    if(s.catalog?.some(p=>p.name!==s.active||p.checked)) {
      body.append(el("div","hint append-help","勾选“追加”可临时监听其他方案的变量，当前方案保持不变。"));
    }
    for(const p of s.catalog||[]){
      const open=expandedPlans.has(p.name);
      const toggle=button(p.name,()=>{
        if(open)expandedPlans.delete(p.name);else expandedPlans.add(p.name);
        draw();
      },"grow title");
      toggle.setAttribute("aria-expanded",String(open));
      let append;
      if (p.name!==s.active||p.checked) {
        const available=p.members.some(m=>m.period&&!s.rows.some(r=>r.key===m.key&&r.persistent!=null));
        append=check("追加",p.checked,enabled=>send("togglePlan",{
          plan:p.name,enabled,inline:!full&&!monitor&&!!local.inlineWatch
        }),!s.online||!!p.error||(!p.checked&&!available),"手动追加 "+p.name);
        const reason=!s.online?"设备离线":p.error?"方案读取失败":!p.checked&&!available?"没有可追加的变量":
          "按空格切换。取消时仅移除本次追加的手动监听，保留原有监听和分组。";
        append.title="追加「"+p.name+"」的变量 · "+reason;
        append.children[0].setAttribute("aria-description",reason);
        append.children[0].setAttribute("aria-keyshortcuts","Space");
      }
      const row=box("tools",append,toggle,
        p.name===s.active?el("span","ok","当前"):null,hint(p.error?"读取失败":p.members.length+" 变量 · "+new Set((p.groups||[]).flatMap(g=>g.sites||[])).size+" 日志"));
      const item=box(p.name===s.active?"managed current-plan":"managed",row);
      if(open){
        for(const group of p.groups||[])for(const key of group.sites||[]){
          const site=s.sites.find(x=>x.key===key);
          item.append(hint(group.name+" · LOG · "+(site?site.file+":"+site.line:key)));
        }
        if(!p.members.length)item.append(hint(p.error||"暂无变量"));
        for(const m of p.members){
          item.append(symbolName(m.name,m.displayName));
          for(const group of m.groups)item.append(box("tools",el("span","grow hint",group.name+" · "+group.period+" ms"+(group.enabled?"":" · 停用")),
            button("移出组",()=>send("saveMember",{plan:p.name,key:m.key,group:group.id,remove:true}),"danger","从 "+group.name+" 移除 "+m.name,!s.online)));
        }
      }
      body.append(item);
    }
    if(!s.plans.length)body.append(box("note",hint(s.online ? "新建方案后，即可保存变量和日志分组。" : "连接设备后可查看监听方案。")));
    return section("plans","监听方案",s.plans.length,body,full?[]:[
      button("新建",()=>start("createPlan"),"link","新建方案并切换",!s.online),button("管理","manage","link")]);
  }

  const drafts=new Map();
  function symbolName(raw,display){
    const name=el("strong","sym",display||raw);
    if(display&&display!==raw)name.append(el("small","raw-symbol",raw));
    return name;
  }
  function variable(r){
    const key=r.key, online=s.online, disabled=!online||!s.bound||!r.writable;
    const draft=drafts.get(key)||{};
    const remember=()=>drafts.set(key,draft);
    const name=symbolName(r.name,r.annotation?.display_name);
    name.title=[r.name,r.type,r.file].filter(Boolean).join(" · ");
    const live=el("strong","val",liveValue(r));
    live.dataset.live=key;
    const wrap=box("watch-row",name,live);
    wrap.dataset.key=key;
    wrap.setAttribute("role","group");wrap.setAttribute("aria-label",r.name);
    const period=field(draft.period??r.temporary??r.persistent??r.period??"","采样周期");
    period.type="number";period.min=s.minimum;period.max=65535;period.step=1;period.disabled=!online;
    period.oninput=()=>{draft.period=period.value;draft.periodStamp??=revisions();remember();};
    const apply=()=>{
      if(!busy && period.value && period.reportValidity()){
        const link=shown.length===1 ? shown[0] : undefined;
        if(r.temporary!=null)send("period",{key,group:"temp",period:Number(period.value),...draft.periodStamp});
        else if(link)send("period",{key,group:"named:"+link.id,period:Number(period.value),...draft.periodStamp});
      }
    };
    period.onkeydown=e=>{
      if (e.isComposing) return;
      if (e.key==="Enter") apply();
      if (e.key==="Escape") {delete draft.period;delete draft.periodStamp;draw();}
    };
    const shown=(r.groups||[]).filter(link=>s.visibleGroups?.includes(link.id));
    period.disabled=!online||!s.bound||(r.temporary==null&&shown.length!==1);
    const periodTip=r.temporary!=null?"调整手动监看周期":shown.length===1?"修改所选分组的保存周期":"请单独勾选一个分组后修改周期";
    period.title=periodTip;
    wrap.append(box("period-cell",period,button("应用",apply,"link",periodTip,period.disabled)));
    const target=field(draft.value??"","写入 "+r.name);
    target.placeholder=r.writable?"新值":"只读";
    target.disabled=disabled;
    target.oninput=()=>{
      draft.value=target.value;
      if (!draft.value.trim()) delete draft.version;
      else draft.version ??= s.rows.find(v=>v.key===key)?.version;
      remember();
    };
    const write=persist=>{
      const current=s.rows.find(v=>v.key===key);
      const edited=target.value.trim();
      if(!edited&&!persist)return target.focus();
      if (current?.value == null || disabled) return;
      send("write",{key,value:edited||String(current.value),version:edited?draft.version:current.version,persist});
    };
    target.onkeydown=e=>{
      if (e.isComposing) return;
      if (e.key==="Enter") write(false);
      if (e.key==="Escape") {delete draft.value;delete draft.version;target.value="";}
    };
    const blocked=disabled||r.value==null;
    const permission=check(r.writable?"":"只读",!!r.writable&&r.mcpAllowed,allowed=>send("mcpPermission",{key,allowed}),
      disabled||s.trusted===false,"允许 MCP 修改 RAM · "+r.name);
    const description=!r.writable ? "只读变量，无法授权 MCP 写入" :
      s.trusted===false ? "请先信任此工作区，再设置写入权限" :
      "勾选仅授权 MCP 写入 RAM"+(s.flash?" 并按需保存到 Flash":"")+"，不会立即写入。";
    permission.dataset.readonly=String(!r.writable);
    permission.title=r.name+" · "+description;
    permission.children[0].setAttribute("aria-description",description);
    wrap.append(box("value-cell",target,button("写入",()=>write(false),"link","写入 RAM · "+r.name,blocked)),
      button("保存",()=>write(true),"link","写入新值并保存 Flash，留空保存当前值 · "+r.name,blocked||!s.flash),
      permission);
    const options=box("watch-options");
    if(r.temporary!=null)options.append(hint("临时"));
    const groupNames=shown.map(link=>s.groups.find(group=>group.id===link.id)?.name).filter(Boolean);
    if(r.persistent!=null)options.append(hint(groupNames.length?groupNames.join("、"):"工作区"));
    options.append(button("分组",()=>send("membership",{key}),"link","多选分组 · "+r.name,!online));
    if(s.catalog?.some(p=>p.name!==s.active&&!p.error&&p.groups?.length))
      options.append(button("其他方案",()=>send("otherMembership",{key}),"link","编辑其他方案分组 · "+r.name,!online));
    if (s.annotationAvailable) {
      const target={build_id:s.annotationBuildId,index_digest:s.annotationIndexDigest,var_key:key};
      options.append(button("标注",()=>send("annotationOpen",{target}),"link","查看或编辑标注 · "+r.name,!online));
      if (s.annotationAIAvailable && !r.annotation)
        options.append(aiButton("AI 生成","annotationGenerate","补全空白标注 · "+r.name,target));
    }
    wrap.append(options,r.temporary!=null?button("移除",()=>send("remove",{key,group:"temp"}),"danger",
      "仅取消手动监看 · "+r.name,!online):hint("随组"));
    return wrap;
  }
  function watch(compact=false){
    const rows=s.rows.filter(r=>r.temporary!=null||r.persistent!=null);
    const groups=s.groups||[];
    const picks=box("group-picks");
    if(s.server&&s.active){
      picks.append(hint("方案「"+s.active+"」 · 变量组"));
      for(const g of groups){
        const count=Object.keys(g.variables||{}).length;
        picks.append(check(g.name+" ("+count+")",g.enabled!==false,
          enabled=>send("groupSettings",{group:g.id,enabled}),!s.online,"开启变量组 "+g.name));
      }
      if(!groups.length)picks.append(hint("暂无分组"));
    }
    const tab = local.monitorTab === "logs" ? "logs" : "watch";
    let body;
    if (compact || tab === "watch") {
      const headers = ["变量","当前值","周期 (ms)","目标值 / RAM","Flash","MCP 授权","监听来源","操作"].map(hint);
      headers[5].title = "勾选仅授权 MCP 写入 RAM" + (s.flash ? " 并按需保存到 Flash" : "") + "，不会立即写入。";
      const entries = rows.map(row => {
        const names = (row.groups || []).map(link=>groups.find(g=>g.id === link.id)?.name);
        const terms = [row.name,row.annotation?.display_name,row.file,row.type,...names,...(row.annotation?.tags || [])];
        return [variable(row),terms.filter(Boolean).join(" ").toLowerCase()];
      });
      body = box("watch-grid");
      if (s.registered) body.dataset.registered = "true";
      if (rows.length) {
        body.append(listFilter("watch",entries),box("watch-row columns",...headers),...entries.map(([node])=>node));
      } else {
        const text = !s.online ? "连接设备后可查看实时读数。" : !s.bound ? (s.registered ? "正在等待车控程序注册变量。" : "绑定当前固件的索引后即可添加变量。") :
          "点击「＋ 变量」或代码上方的「＋ 手动监看」。勾选变量组也能恢复已保存的监听。";
        body.append(box("empty",hint(text),!s.online ? button("管理连接","portMenu","link") :
          !s.bound && !s.registered ? button("绑定索引","bindIndex","link") : null));
      }
    }
    if (compact) return body;
    const liveLogs=s.sites.filter(x=>x.listening||x.temp||x.saved||x.grouped).length;

    const tabButton=(id,label,count)=>{
      const b=el("button","monitor-tab"+(tab===id?" active":""),label+" ("+count+")");
      b.id="monitor-"+id;
      b.setAttribute("aria-controls","monitor-pane");
      b.type="button";b.setAttribute("role","tab");b.setAttribute("aria-selected",String(tab===id));
      b.onkeydown=e=>{
        if(["ArrowLeft","ArrowRight","Home","End"].includes(e.key)){
          e.preventDefault();
          const next=e.key==="Home"?"watch":e.key==="End"?"logs":id==="watch"?"logs":"watch";
          root.querySelector("#monitor-"+next).click();
        }
      };
      b.tabIndex=tab===id?0:-1;
      b.onclick=()=>{
        if(busy||tab===id)return;
        local.monitorTab=id;banner.textContent="";saveView();draw();
        root.querySelector("#monitor-"+id)?.focus();
      };
      return b;
    };
    const tabs=box("monitor-tabs",tabButton("watch","变量监听",rows.length),
      tabButton("logs","LOG 监听",liveLogs));
    tabs.setAttribute("role","tablist");
    tabs.setAttribute("aria-label","监听类型");
    const tools = box("tools monitor-tools",el("strong",s.online?"device ok":"device hint",s.device || "未连接"));
    if (tab === "watch") {
      tools.append(button("＋ 变量","add","link","临时监听变量，设备复位后清除",!s.online||!s.bound));
      annotationTools(tools);
    } else {
      tools.append(button("＋ 日志","logSelect","link","选择临时监听的日志调用点",!s.online||!s.bound),
        button("日志输出","logShow","link","在输出面板查看日志",!s.online),
        button("导入日志目录","logImport","link","选择日志目录 JSON",!s.online));
    }
    tools.append(button("方案管理","manage","link"),webLinks());
    const pane=tab==="logs"?box("monitor-pane monitor-log",logs(true)):box("monitor-pane",picks,body);
    pane.id="monitor-pane";
    pane.setAttribute("role","tabpanel");
    pane.setAttribute("aria-labelledby","monitor-"+tab);
    return box("monitor-view",box("monitor-head",tabs,tools),pane);
  }
  function manager() {
    const body=box("items");
    body.append(box("note",hint(s.server?"变量和日志分别控制。默认开启在下次连接时生效，关闭不会删除成员。":"手动监看按设备会话续约。旧网关的分组标签保存在本地。")));
    if(s.legacyGroups.length)body.append(box("tools inset",hint("旧标签 · "+s.legacyGroups.join("、")),button("迁移到当前方案","migrate","link")));
    for(const [field,title] of [["variables","变量"],["log_sites","LOG 站点"]]){
      const missing=s.unmatched?.[field];
      if(missing?.length)body.append(el("div","note danger","未匹配"+title+" · "+missing.join("、")));
    }
    if(!s.active)body.append(box("empty",hint("请选择或新建方案来管理分组。")));
    if(s.active){
      const groups=box("items");
      for(const group of s.groups){
        const inUse=s.rows.some(r=>r.groups.some(x=>x.id===group.id));
        const modify=fields=>send("groupSettings",{group:group.id,...fields});
        const row=box("tools",button(group.name+" ✎",()=>start("group",group.id),"pill","重命名 "+group.name));
        if(s.server){
          const i=s.groups.indexOf(group);
          row.append(check("变量",group.enabled!==false,enabled=>modify({enabled})),
            check("变量默认开启",group.default_enabled??group.enabled,default_enabled=>modify({default_enabled})),
            check("日志",group.log_enabled??group.enabled,log_enabled=>modify({log_enabled})),
            check("日志默认开启",group.default_log_enabled??group.log_enabled??group.enabled,default_log_enabled=>modify({default_log_enabled})),
            button("↑",()=>modify({move:-1}),"link","上移 "+group.name,!i),
            button("↓",()=>modify({move:1}),"link","下移 "+group.name,i===s.groups.length-1),
            hint(Object.keys(group.variables).length+" 变量 · "+group.log_sites.length+" 站点"),
            button("LOG "+(group.log_period_ms??100)+" ms",()=>modify({editPeriod:true}),"link"),
            check("告警",group.log_alarm,alarm=>modify({alarm})));
        }
        if(s.server||!inUse)row.append(button("删除组",()=>send("deleteGroup",{group:group.id}),"danger","删除组 "+group.name));
        const item=box("managed",row);
        if(s.server){
          item.title="Build · "+(group.build_id||"通用");
          for(const site of group.log_sites)if(!s.sites.some(x=>x.key===site))
            item.append(button("未匹配 "+site+" · 移除",()=>modify({site}),"danger source"));
        }
        groups.append(item);
      }
      body.append(groups);
      if(editor?.type==="group")body.append(nameForm("group",s.groups.find(g=>g.id===editor.key)));
    }
    return section("groupSettings","当前方案的分组设置",s.groups.length,body,[button("新建分组",()=>start("group"),"link","新建分组",!s.active)]);
  }

  function logs(compact=false) {
    const live=s.sites.filter(x=>x.listening||x.temp||x.saved||x.grouped);
    const groups=s.groups||[];
    const targetId=groups.some(group=>group.id===local.logGroup)?local.logGroup:
      (groups.find(group=>(group.log_enabled??group.enabled)!==false)?.id||groups[0]?.id||"");
    const targetGroup=groups.find(group=>group.id===targetId);
    const body=box("items");
    if(s.logError||!s.sites.length){
      body.append(box("empty",hint(s.logError||"暂无匹配目录，点击「导入日志目录」选择 JSON")));
    }else{
      if(s.merged){
        const summary=box("managed",hint("分组 "+(s.groupSites?.length??0)+" · 合并 "+s.merged.count+" / "+s.merged.limit+" · 已下发 "+number(s.rules?.length)));
        if(s.merged.over_limit)summary.append(el("span","danger","超过站点上限"));
        for(const g of s.logGroups){
          const missing=g.state==="missing_directory"?"缺少目录":g.missing_sites?.length?"缺站点 "+g.missing_sites.join("、"):"";
          if(full||missing)summary.append(el("span",missing?"danger":"hint",[g.name,g.state,missing,g.reason].filter(Boolean).join(" · ")));
        }
        body.append(summary);
      }
      const switches=box("tools log-switches",hint("日志组"));
      for(const g of groups)switches.append(check(g.name,g.log_enabled??g.enabled,
        log_enabled=>send("groupSettings",{group:g.id,log_enabled}),!s.online,"开启日志组 "+g.name));
      if(groups.length)body.append(switches);
      const groupSelect=el("select","log-target");
      groupSelect.setAttribute("aria-label","日志目标分组");
      groupSelect.append(new Option(groups.length?"组设置…":"当前方案暂无分组",""));
      for(const g of groups)groupSelect.append(new Option("设置 · "+g.name+((g.log_enabled??g.enabled)===false?"（停用）":""),g.id));
      groupSelect.value=targetId;
      groupSelect.disabled=!s.online||!groups.length;
      groupSelect.onchange=()=>{local.logGroup=groupSelect.value;saveView();draw();};
      const tempCount=s.sites.filter(site=>site.temp).length;
      body.append(logRateControl({
        id:"group:"+targetId,label:"日志组",period:targetGroup?.log_period_ms,alarm:targetGroup?.log_alarm,
        disabled:!s.online||!targetId||!s.bound,group:{id:targetId,select:groupSelect}
      }));
      const temp = logRateControl({
        id:"temp",label:"临时监听 · "+tempCount,period:s.temporaryLog?.period_ms,alarm:s.temporaryLog?.alarm,
        disabled:!s.online||!s.bound||!tempCount
      });
      temp.append(box("log-actions",button("全部监听",()=>send("logSelectAll"),"link","临时监听全部调用点，包括筛选隐藏的项目",!s.online||!s.bound),
        button("清空临时监听",()=>send("logClearAll"),"link","取消全部临时监听，保留分组成员",!s.online||!s.bound||!tempCount)));
      body.append(temp);
      const list=box("log-list"), entries=[];
      for(const l of s.sites){
        const badges=box("tools flags");
        if(l.temp)badges.append(el("span","pill","临时"));
        if(l.saved)badges.append(el("span","pill","旧持久"));
        for(const g of l.groups||[])badges.append(el("span","pill",g.name+(g.enabled===false?"（停用）":"")));
        const plan=s.merged?.sites?.[l.id],rule=s.rules?.find(r=>r[2]===l.id);
        const sources=(plan?.sources||[]).map(x=>x.kind==="group"?x.name||x.group_id:x.kind==="legacy"?"旧持久":"手动");
        const meta=box("tools",hint(l.name));
        if(plan)meta.append(hint("合并 "+plan.period_ms+" ms"+(plan.alarm?" · 告警":"")+" · "+sources.join("、")+
          (rule?" · 已下发 "+rule[3]+" ms"+(rule[4]?" 告警":""):" · 等待下发")));
        const node=box("managed log-site",
          box("tools",check(l.file+":"+l.line,l.temp,on=>send("logToggle",{key:l.id,listening:on}),
            !s.online||!s.bound,(l.temp?"取消监听 ":"监听 ")+l.file+":"+l.line),
            button((l.groups||[]).length?"分组 ("+(l.groups||[]).length+")":"加入分组",
              ()=>send("logMembership",{key:l.id}),"link","多选日志分组 · "+l.file+":"+l.line,!s.online||!s.bound),
            button("定位",()=>send("source",{key:l.id}),"link","跳转到 "+l.file+":"+l.line)),
          meta,badges);
        node.dataset.logKey=String(l.id);
        entries.push([node,[l.file+":"+l.line,l.name,...(l.groups||[]).map(g=>g.name)].join(" ").toLowerCase()]);
        list.append(node);
      }
      body.append(listFilter("logs",entries),list);
    }
    return compact?body:section("logs","LOG 订阅",live.length,body,[button("导入日志目录","logImport","link","选择日志目录 JSON",!s.online),button("日志输出","logShow","link","在输出面板查看日志",!s.online)]);
  }
  function flash() {
    const boot=s.online?s.bootList:null;
    const entries=s.online ? boot?.entries||s.ledger?.records||[] : [];
    const summary=!s.online ? "连接设备后可查看保存记录" :
      boot ? "MCU 启动覆盖 · "+entries.length+" / 32" :
      s.flashError || (!s.ledger ? "正在读取保存记录…" :
      !s.ledger.supported ? "设备不支持参数 Flash" :
      entries.length ? "网关确认记录 · 启动标识匹配不代表重新读回 Flash" : "暂无确认记录");
    const body=box("items",box("note",hint(summary)));
    for(const r of entries) {
      const key=r.var_key||r.key;
      const watched=s.rows.find(row=>row.key===key && (row.temporary!=null||row.persistent!=null));
      const values=hint("保存值 "+number(r.value)+" · 当前 "+number(watched?.value??r.current_value));
      if (watched) {
        values.dataset.flashKey=key;
        values.dataset.saved=number(r.value);
      }
      const verified=r.state==="verified_this_boot";
      body.append(box("managed",box("tools",el("strong","sym grow",r.name||r.var_key),
        el("span",verified?"ok":"hint",boot?"启动时覆盖":verified?"本次启动已确认":r.state==="last_confirmed"?"上次确认":"未核验")),
        button(watched?"已在监听":"手动监看",()=>send("flashWatch",{key}),"link","添加到当前监听",watched||!key||!s.online||!s.bound),
        values,
        boot?(boot.can_remove===true&&key?button("移出车端 Flash",()=>send("flashRemove",{key,expected:r.raw_hex}),"danger"):null):
        hint((r.confirmed_at?new Date(r.confirmed_at).toLocaleString():"时间未知")+" · boot "+number(r.boot_id))));
    }
    const count=!s.online ? "离线" : s.ledger ? entries.length : s.flashError ? "未读取" : "按需读取";
    const tools=folds.has("flash") ? [] : [button("刷新",
      ()=>api.postMessage({action:"refreshFlash",scope:s.scope}),"link","重新读取 Flash 记录",!s.online||s.flashLoading)];
    return section("flash",boot?"MCU 启动覆盖":"Flash 保存记录",count,body,tools);
  }
  function mcpPanel(){
    const m=s.mcp||{};
    const actions=box("managed",hint(m.note||"连接本机 Host · 由 AI 客户端按需启动"),
      hint("此开关只管理插件提供的 MCP 服务。变量表中的“MCP 授权”单独控制写入权限，勾选后不会立即写入。"),
      box("tools",check("允许 MCP 监听",m.enabled,on=>send(on?"mcpStart":"mcpStop"),s.trusted===false),
        button("配置路径","mcpConfigure","link"),button("复制 Codex 命令","mcpCopy","link")));
    return section("mcp","AI / MCP",m.enabled?(m.configured===false?"待配置":"已允许"):"已停用",actions);
  }
  // Structural refreshes replace the DOM. Keep keyboard focus and selections
  // only on the same control in the same row, never by its numeric position.
  function rememberFocus() {
    const active = document.activeElement;
    if (!active || !root.contains?.(active)) return;
    const row = active.closest("[data-key],[data-log-key],[data-section]");
    return {
      row:row?.dataset.key, log:row?.dataset.logKey, section:row?.dataset.section,
      id:active.id, label:active.getAttribute("aria-label"), tag:active.tagName,
      start:active.selectionStart, end:active.selectionEnd
    };
  }
  function restoreFocus(previous) {
    if (!previous || (!previous.id && !previous.label)) return;
    const candidates = Array.from(root.querySelectorAll("button,input,select,textarea")).filter(node=>{
      if (node.disabled || node.closest("[hidden]") || node.tagName !== previous.tag) return false;
      if (previous.id) return node.id === previous.id;
      const row = node.closest("[data-key],[data-log-key],[data-section]");
      return node.getAttribute("aria-label") === previous.label && row?.dataset.key === previous.row &&
        row?.dataset.logKey === previous.log && row?.dataset.section === previous.section;
    });
    if (candidates.length !== 1) return;
    const [node] = candidates;
    node.focus({preventScroll:true});
    if (previous.start != null && typeof node.setSelectionRange === "function") {
      node.setSelectionRange(previous.start, previous.end);
    }
  }

  function draw(keepFocus = true){
    const active = keepFocus && rememberFocus();
    if(monitor){
      const previous=root.querySelector(".monitor-pane");
      const view=watch();
      root.replaceChildren(view);
      // Restore only within the same tab. LOG has no variable grid.
      if(previous){
        const pane=view.querySelector(".monitor-pane");
        if(pane.className===previous.className)pane.scrollTo(previous.scrollLeft,previous.scrollTop);
      }
    }
    else {
      const ready = s.online && s.bound;
      const shortcuts = box("tools shortcuts",
        button("＋ 变量","add",ready ? "primary" : "secondary","添加临时变量监听",!ready),
        button("＋ 日志","logSelect","secondary","选择临时监听的日志调用点",!ready));
      annotationTools(shortcuts);
      if(full){
        shortcuts.append(button("变量监听","monitor","link","打开底部变量监听面板"),button("日志输出","logShow","link","在输出面板查看日志",!s.online),webLinks());
        root.replaceChildren(el("h1","management-title","监听方案与分组"),connection(),shortcuts,planList(),manager(),logs(),...(s.registered ? [] : [flash()]),mcpPanel());
      }else{
        const inline=button(local.inlineWatch?"收起列表":"侧栏列表",()=>{
          local.inlineWatch=!local.inlineWatch;
          saveView();draw();
        },"link","在侧栏中显示或收起监听变量");
        inline.setAttribute("aria-expanded",String(!!local.inlineWatch));
        const count=s.rows.filter(row=>row.temporary!=null||row.persistent!=null).length;
        const monitorTools=box("tools monitor-shortcuts",
          button("变量监听","monitor","link","打开底部变量监听面板"),hint(count+" 项"),inline);
        root.replaceChildren(connection(),shortcuts,monitorTools,...(local.inlineWatch?[watch(true)]:[]),
          planList(),logs(),...(s.registered ? [] : [flash()]),mcpPanel(),webLinks());
      }
    }
    if (focus) reveal();
    else restoreFocus(active);
  }
  function reveal(){
    const row=[...root.querySelectorAll("[data-key]")].find(n=>n.dataset.key===focus);
    if(!row)return;
    row.scrollIntoView({block:"nearest"});
    row.querySelector("input:enabled,button:enabled")?.focus();
    focus=undefined;
  }
  function ready() {
    api.postMessage({action:"ready",flashOpen:!monitor&&!folds.has("flash")});
  }
  function startupError(message){
    root.replaceChildren(box("tools inset",hint(message),button("重试",ready,"link")));
  }
  window.addEventListener("message",({data})=>{
    if(data.startupError){startupError(data.startupError);return;}
    if(data.verified && data.scope===s?.scope){
      const draft=drafts.get(data.verified);
      if(draft?.value?.trim()===data.value){delete draft.value;delete draft.version;}
      return;
    }
    if (data.notice) {
      if (inFlight && inFlight.scope !== s?.scope) return;
      if (data.resetEditor) editor=null;
      banner.textContent=data.notice; pending=true;
      return;
    }
    if (data.done) {
      busy=false;
      root.setAttribute("aria-busy","false");
      if (inFlight && s?.scope === inFlight.scope) {
        const {action,key,group}=inFlight;
        if (action==="period") {
          const draft=drafts.get(key);
          if (draft && !pending) {delete draft.period;delete draft.periodStamp;}
          else if (draft) delete draft.periodStamp;
        }
        if (action==="logSaveGroup" || action==="logTempSettings") {
          const id=action==="logSaveGroup"?"group:"+group:"temp";
          if (!pending) logDrafts.delete(id);
          else if (logDrafts.has(id)) delete logDrafts.get(id).stamp;
        }
      }
      inFlight=null;
      if (!pending) editor=null;
      if (s && !editor) draw();
      pending=false;
      return;
    }
    if (data.focus) {
      editor=null;focus=data.focus;
      local.monitorTab="watch";filters.watch="";saveView();
      if (s) draw(false);
      return;
    }
    if(!data.state)return;
    const next=data.state;
    const reset = next.scope!==s?.scope || next.online!==s?.online;
    if (reset) {
      drafts.clear();logDrafts.clear();expandedPlans.clear();
      filters.watch="";filters.logs="";editor=null;signature=null;
      if (s && next.scope !== s.scope) {delete local.logGroup;focus=undefined;saveView();}
      banner.textContent="";
    }
    const activeKeys = new Set(next.rows.filter(r=>r.temporary!=null||r.persistent!=null).map(r=>r.key));
    for(const key of drafts.keys())if(!activeKeys.has(key))drafts.delete(key);
    // Exclude only volatile fields. A changed saved Flash value or enum value
    // must redraw even though both use a property called "value".
    const sig=JSON.stringify({...next, revision:undefined, edge:undefined,
      status:{...next.status,age:undefined},
      rows:next.rows.map(({value,version,...row})=>({...row,hasSample:value!=null}))});
    if(editor?.key && editor.type!=="group" && !next.rows.some(v=>v.key===editor.key))editor=null;
    s=next;
    if(sig!==signature&&!editor){signature=sig;draw(!reset);}
    else {
      const age=root.querySelector("[data-age]");if(age)age.textContent=controls.sampleAge(s.status?.age);
      const values=new Map(s.rows.map(r=>[r.key,r]));
      for(const n of root.querySelectorAll("[data-flash-key]")){
        n.textContent="保存值 "+n.dataset.saved+" · 当前 "+number(values.get(n.dataset.flashKey)?.value);
      }
      for(const n of root.querySelectorAll("[data-live]")){
        const row=values.get(n.dataset.live);
        n.textContent=row?liveValue(row):"—";
      }
    }
  });
  if(typeof setTimeout==="function")setTimeout(()=>{
    if(!s)startupError("扩展尚未返回工作区状态");
  },5000);
  ready();
})();
