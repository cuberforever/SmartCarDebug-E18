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
  function send(action,data={}){
    if(busy)return;
    if(["period","remove"].includes(action)&&data.group?.startsWith("named:")){
      data.group=data.group.slice(6);
      data.named=true;
    }
    busy=true;
    banner.textContent="";
    api.postMessage({action,scope:s.scope,groupsRevision:editor?.groupsRevision??s.groupsRevision,revision:editor?.revision??s.revision,edge:editor?.edge??s.edge,...data});
  }
  function button(title,run,cls="",tip=title,disabled=false) {
    const b=el("button",cls,title);b.type="button";b.title=tip;b.setAttribute("aria-label",tip);
    b.disabled=!!disabled;
    b.onclick=()=>{if(!busy)typeof run==="string"?send(run):run();};
    return b;
  }
  function check(text,checked,change,disabled=false,title=text) {
    const label=el("label","check"), input=el("input");input.type="checkbox";input.checked=!!checked;
    input.disabled=!!disabled;input.setAttribute("aria-label",title);label.title=title;
    input.onchange=()=>{if(busy){input.checked=!input.checked;return;}change(input.checked);};
    label.append(input,document.createTextNode(text));return label;
  }
  // This panel has its own lifecycle. Live Watch updates must never rebuild a draft.
  function annotationEditor(){
    let record=null, expected=0, baseline="", dirty=false, conflict=false, latest, loaded=false;
    const heading=el("h1","","变量标注"), info=el("div","hint"), meta=el("div","hint");
    const status=el("div","annotation-status"), conflictBox=box("conflict");
    status.setAttribute("role","status");
    const form=el("form"), grid=el("fieldset","annotation-grid"), fields={};
    function input(caption,id,placeholder,type="text",maxLength){
      const label=el("label",id==="description"||id==="tags"?"wide":"",caption);
      const n=el(type==="textarea"?"textarea":"input","entry");
      if(type!=="textarea")n.type=type;
      if(type==="number")n.step="any";
      if(maxLength)n.maxLength=maxLength;
      n.id=id;n.placeholder=placeholder;
      label.append(n);grid.append(label);fields[id]=n;
    }
    input("中文名","display_name","如 左轮速度","text",256);
    input("单位","unit","cm/s","text",64);
    input("变量说明","description","用途、方向或计算方式","textarea",4000);
    input("参考下限","min","可留空","number");
    input("参考上限","max","可留空","number");
    grid.append(el("small","hint wide","参考范围仅用于显示，不限制参数写入。"));
    input("标签","tags","以逗号分隔，如 底盘，测速");
    const mappings=box("mappings wide");
    function addMapping(key="",label=""){
      const a=el("input","entry"), b=el("input","entry");
      a.placeholder="原始值";b.placeholder="显示名称";
      a.setAttribute("aria-label","原始值");b.setAttribute("aria-label","枚举名称");
      a.value=key;b.value=label;
      const row=box("mapping",a,b,button("移除",()=>{row.remove();changed();},"link"));
      mappings.append(row);
      return a;
    }
    grid.append(box("tools wide",el("strong","grow","枚举映射"),
      button("＋ 添加枚举",()=>{addMapping().focus();changed();},"link")),
      el("small","hint wide","例如把 1 标为“运行”，监看时显示“运行 (1)”。只改变显示，不改变量值。"),mappings);
    const save=button("保存标注",()=>form.requestSubmit(),"primary");
    const reload=button("重新加载",()=>request("annotationLoad"),"link");
    const remove=button("删除标注",()=>request("annotationDelete"),"danger");
    const history=el("details","revisions"), list=box("revision-list");
    history.append(el("summary","","修订历史"),list);
    history.ontoggle=()=>{if(history.open && loaded && !busy)request("annotationRevisions");};
    const actions=box("tools annotation-actions",save,reload,remove);
    form.append(grid,actions);
    root.replaceChildren(heading,info,meta,status,conflictBox,form,history);
    function controls(){
      grid.disabled=busy||!loaded;save.disabled=busy||!loaded||!dirty||conflict;
      reload.disabled=busy;remove.hidden=!record;remove.disabled=busy||conflict;
      history.hidden=!loaded;
      for(const b of list.querySelectorAll("button"))b.disabled=busy||conflict;
      conflictBox.hidden=!conflict;
    }
    function request(action,data={}){
      if(busy)return;
      busy=true;banner.textContent="";controls();
      api.postMessage({action,expected_revision:expected,...data});
    }
    function snapshot(){
      const values=Object.fromEntries(Object.entries(fields).map(([k,f])=>[k,f.value]));
      values.mappings=Array.from(mappings.children,row=>[row.children[0].value,row.children[1].value]);
      return values;
    }
    function changed(){
      const values=snapshot();
      dirty=JSON.stringify(values)!==baseline;
      status.textContent=dirty?"有未保存修改":record?"已载入 r"+record.revision:"暂无标注";
      status.classList.toggle("dirty",dirty);
      api.postMessage({action:"annotationDraft",draft:dirty?{values,expected}:null});
      controls();
    }
    function populate(values){
      for(const [k,f] of Object.entries(fields))f.value=values[k]??"";
      mappings.replaceChildren();
      for(const [key,label] of values.mappings||[])addMapping(key,label);
    }
    function metadata(){
      const updated=record?.updated_at==null?"":new Date(record.updated_at).toLocaleString();
      meta.textContent=record?["r"+record.revision,record.provenance,record.author,updated].filter(Boolean).join(" · "):"新建人工标注";
    }
    function showConflict(current){
      latest=current;
      conflict=true;
      const summary=latest?"最新 r"+latest.revision+" · "+[latest.display_name,latest.unit,latest.description,
        latest.tags?.join("、")].filter(Boolean).join(" · "):"当前标注已删除";
      conflictBox.replaceChildren(el("strong","","保存冲突，已保留本地输入"),el("p","",summary),
        box("tools",button("载入最新",()=>request("annotationLoad"),"link"),
          button("继续编辑本地内容",()=>{
            record=latest;expected=record?.revision||0;
            baseline="";conflict=false;metadata();changed();
            status.textContent="再次保存将用表单内容覆盖"+(record?" r"+expected:"已删除的标注");
          },"link"),button("复制本地内容",()=>request("annotationCopyDraft"),"link")));
      controls();
    }
    form.oninput=()=>{if(!busy)changed();};
    form.onsubmit=e=>{
      e.preventDefault();if(save.disabled)return;
      const v=snapshot(), min=v.min===""?null:Number(v.min),max=v.max===""?null:Number(v.max);
      if(min!==null && max!==null && min>max){banner.textContent="参考下限不能大于上限";return;}
      const range=min===null&&max===null?null:{...(min!==null?{min}:{}),...(max!==null?{max}:{})};
      const tags=[...new Set(v.tags.split(/[,，]/).map(t=>t.trim()).filter(Boolean))];
      const enum_labels=Object.create(null);
      for(const pair of v.mappings){
        const [k,label]=pair.map(x=>x.trim());
        if(!k&&!label)continue;
        if(!k||!label||Object.hasOwn(enum_labels,k)){banner.textContent="请补全枚举值和名称，原始值不能重复";return;}
        enum_labels[k]=label;
      }
      const data={display_name:v.display_name.trim()||null,description:v.description.trim()||null,
        unit:v.unit.trim()||null,tags,range,enum_labels};
      if(!data.display_name&&!data.description&&!data.unit&&!tags.length&&!range&&!Object.keys(enum_labels).length){
        banner.textContent="请至少填写一项标注内容，清除已有标注请用删除。";return;
      }
      request("annotationSave",{fields:data});
    };
    function revisions(items){
      list.replaceChildren();
      if(!items.length)list.append(hint("暂无修订"));
      for(const item of items){
        const snap=item.snapshot||{};
        const row=box("revision",el("strong","","r"+item.revision),
          hint(({create:"创建",update:"更新",restore:"恢复",delete:"删除"})[item.action]||item.action),
          el("span","grow",[snap.display_name,snap.unit,snap.description].filter(Boolean).join(" · ")));
        if(item.action!=="delete" && item.revision!==record?.revision)
          row.append(button("恢复",()=>request("annotationRestore",{revision:item.revision}),"link","恢复到 r"+item.revision));
        list.append(row);
      }
    }
    window.addEventListener("message",({data:{annotation:a}})=>{
      if(!a)return;
      if(a.target){
        heading.textContent=a.variable.name;
        info.textContent=[a.variable.type,(a.variable.file||"")+" · 行 "+(a.variable.line??"—"),
          "固件 "+a.target.build_id.slice(0,12)].filter(Boolean).join("  /  ");
        return;
      }
      busy=false;
      if(a.copied){banner.textContent="本地草稿已复制为 JSON。";return;}
      if(a.error){
        if(a.code==="revision_mismatch" && a.existing!==undefined)showConflict(a.existing);
        else banner.textContent=a.error;
        if(a.action==="annotationRevisions")list.replaceChildren(hint("历史加载失败，请重新展开。"));
      }else if(a.history)revisions(a.history);
      else if(!a.cancelled){
        record=a.record;expected=record?.revision||0;metadata();
        conflict=false;loaded=true;
        populate({...record,min:record?.range?.min,max:record?.range?.max,
          tags:record?.tags?.join(", "),mappings:Object.entries(record?.enum_labels||{})});
        baseline=JSON.stringify(snapshot());dirty=false;
        status.classList.remove("dirty");
        status.textContent=a.action==="annotationDelete"?"已删除，修订历史仍保留":
          record?(["ready","annotationLoad"].includes(a.action)?"已载入":"已保存")+" r"+expected:"填写后保存为人工标注";
        if(a.draft){
          const stale=a.draft.expected!==expected;
          populate(a.draft.values);expected=a.draft.expected;changed();
          if(stale && dirty)showConflict(record);
        }
        if(history.open)request("annotationRevisions");
      }
      controls();
    });
    busy=true;controls();api.postMessage({action:"ready"});
  }
  // Real VS Code webviews append theme classes (e.g. "annotation-page vscode-dark")
  // to <body>; do not rely on exact className equality.
  if(document.body.classList.contains("annotation-page")){annotationEditor();return;}

  function liveValue(row){
    if(row.value==null)return "—";
    const note=row.annotation, enums=note?.enum_labels;
    const label=enums&&Object.hasOwn(enums,String(row.value))?enums[String(row.value)]:"";
    const value=number(row.value)+(note?.unit?" "+note.unit:"");
    return label?label+" ("+value+")":value;
  }
  function section(id,name,count,content,tools=[],sub=false){
    const group=el("section",sub?"sub":""), on=!folds.has(id);
    const toggle=button((on?"⌄  ":"›  ")+name,()=>{
      if(on)folds.add(id);else folds.delete(id);
      api.setState({...local,folds:[...folds]});draw();
    },"grow title");
    toggle.setAttribute("aria-expanded",String(on));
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
    const form=el("form","tools inset"), input=field(group?.name||"",action==="group"?"分组名":"新方案名称");
    input.maxLength=64;input.placeholder=action==="group"?"输入分组名称":({createPlan:"空方案名称",renamePlan:"新名称",copyPlan:"副本名称",savePlan:"快照名称"})[action];
    const submit=el("button","primary","保存");submit.type="submit";
    form.onsubmit=e=>{
      e.preventDefault(); if(input.value.trim())send(action,{name:input.value.trim(),group:group?.id,activate:action==="createPlan"});
    };
    form.append(input,submit,button("取消",()=>{editor=null;draw();}));
    queueMicrotask(()=>input.focus());return form;
  }
  function start(type,key,group){editor={type,key,group,groupsRevision:s.groupsRevision,revision:s.revision,edge:s.edge};draw();}
  const is=(type,key,group)=>editor?.type===type&&editor.key===key&&editor.group===group;
  function connection(){
    const name=s.connecting?"正在连接…":s.device? (s.online?"● ":"↻ ")+s.device+(s.online?"":" · 重连"):"连接设备";
    const link=button(name,"device","grow device "+(s.online?"ok":"link"),s.online?"管理当前设备":name,s.connecting);
    const head=box("tools",link,button("切换","select","link","切换或重连已知设备"),button("⋯","portMenu","","串口与远程车端"));
    const wrap=box("connect",head);
    if(!full)head.className="side-device";
    const t=s.status, age=hint(number(t.age)+" ms");
    age.dataset.age="1";
    const statusLine=box("tools",el("strong",t.sample==="stale"?"danger":"",t.label),hint([t.mode,t.source,t.transport].filter((v,i,a)=>v&&a.indexOf(v)===i).join(" / ")),age);
    if(full)wrap.append(statusLine);
    const details=el("details","metadata");details.open=!!local.details;
    details.ontoggle=()=>{local.details=details.open;api.setState({...local,folds:[...folds]});};
    details.append(el("summary","","设备详情 · "+(t.index || "未选择索引")));
    for(const [key,v] of Object.entries({"链路":t.link,"采样":t.sample,"托管":t.managed,"暂停":t.paused,"下次重试":t.retry?new Date(t.retry).toLocaleString():null,
      "降级原因":t.reason,"索引":t.digest,"Build":t.build,"能力":(t.capabilities||[]).join(" · ")}))
      if(v!=null)details.append(box("meta",hint(key),el("span","",v)));
    if(s.recovery){
      const r=s.recovery;
      details.append(box("meta",hint("上次重连"),el("span","",[r.state,r.paused==null?"":r.paused?"已暂停":"未暂停",
        r.retry&&new Date(r.retry).toLocaleString(),r.error].filter(Boolean).join(" · "))));
    }
    if(!full){
      wrap.append(box("tools",el("strong",t.sample==="stale"?"danger":"",t.label),age));
      details.append(statusLine);
    }
    wrap.append(details);
    if(s.device)head.append(button("重连","reconnect","link","重新建立设备会话",s.connecting));
    if(t.error)wrap.append(el("div","danger",t.error));
    if(!s.online) {
      wrap.append(box("tools",hint(s.connected?"离线 · 读数已暂停":"网关未连接"),button("扫描串口","connect","link"),button("远程","joinEdge","link")));
    }else{
      (full?wrap:details).append(box("tools",hint("v"+s.protocol+" · "+(s.bound?"索引已绑定":"等待固件索引")),button("导入 AXF","import","link"),button("绑定","bindIndex","link")));
    }
    const plans=el("select","grow");plans.setAttribute("aria-label","当前方案");
    if(!s.active)plans.append(new Option("当前工作区","",true,true));
    for(const n of s.plans)plans.append(new Option(n,n,false,n===s.active));
    plans.disabled=!s.online||!s.plans.length;
    plans.onchange=()=>{if(plans.value)send("load",{name:plans.value});};
    if(full)wrap.append(box("tools",hint("切换方案"),plans,button("新建",()=>start("createPlan"),"link","新建空方案",!s.online)));
    if(full){
      const actions=box("tools",button("导入","importPlan","link","从 JSON 导入",!s.online),
        button("保存快照",()=>start("savePlan"),"link","保存 Watch、波形与收藏",!s.online));
      if(s.active)actions.append(button("重新加载",()=>send("load",{name:s.active}),"link"),button("完整复制",()=>start("copyPlan"),"link"),button("重命名",()=>start("renamePlan"),"link"),
        button("导出","exportPlan","link"),button("删除","deletePlan","danger"));
      wrap.append(actions,hint("快照包含波形采样，加载方案时恢复。新建后自动切换，复制和导入保留当前方案。"));
      if(editor?.type?.endsWith("Plan"))wrap.append(nameForm(editor.type));
    }
    return wrap;
  }
  const expandedPlans=new Set();
  function planList(){
    const body=box("items plan-library");
    if(!full&&is("createPlan"))body.append(nameForm("createPlan"));
    for(const p of s.catalog||[]){
      const open=expandedPlans.has(p.name);
      const row=box("tools",
        p.name===s.active&&!p.checked?null:check("手动",p.checked,enabled=>send("togglePlan",{plan:p.name,enabled,inline:!full&&!monitor&&!!local.inlineWatch}),!s.online||!!p.error||(!p.checked&&!p.members.some(m=>m.period&&!s.rows.some(r=>r.key===m.key&&r.persistent!=null))),"手动追加 "+p.name),
        button((open?"⌄ ":"› ")+p.name,()=>{if(open)expandedPlans.delete(p.name);else expandedPlans.add(p.name);draw();},"grow title"),
        p.name===s.active?el("span","ok","当前"):null,hint(p.error?"读取失败":p.members.length+" 变量 · "+new Set((p.groups||[]).flatMap(g=>g.sites||[])).size+" 日志"));
      const item=box("managed",row);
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
    if(!s.plans.length)body.append(box("note",hint("新建方案后即可保存变量。")));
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
    const key=r.key, online=s.online, disabled=!online||!r.writable;
    const draft=drafts.get(key)||{};
    const remember=()=>drafts.set(key,draft);
    const name=symbolName(r.name,r.annotation?.display_name);
    name.title=[r.name,r.type,r.file].filter(Boolean).join(" · ");
    const live=el("strong","val",liveValue(r));
    live.dataset.live=key;
    const wrap=box("watch-row",name,live);
    wrap.dataset.key=key;
    const period=field(draft.period??r.temporary??r.period??"","采样周期");
    period.type="number";period.min=s.minimum;period.max=65535;period.step=1;period.disabled=!online;
    period.oninput=()=>{draft.period=period.value;remember();};
    const apply=()=>{
      if(!busy && period.value && period.reportValidity()){
        delete draft.period;
        const link=r.groups?.find(x=>x.ms===r.persistent&&s.visibleGroups?.includes(x.id));
        if(r.temporary!=null)send("period",{key,group:"temp",period:Number(period.value)});
        else if(link)send("period",{key,group:"named:"+link.id,period:Number(period.value)});
      }
    };
    period.onkeyup=e=>{if(e.key==="Enter"&&!e.isComposing)apply();};
    const shown=(r.groups||[]).filter(link=>s.visibleGroups?.includes(link.id));
    period.disabled=!online||(r.temporary==null&&shown.length!==1);
    const periodTip=r.temporary!=null?"调整手动监看周期":shown.length===1?"修改所选分组的保存周期":"请单独勾选一个分组后修改周期";
    period.title=periodTip;
    wrap.append(box("period-cell",period,button("应用",apply,"link",periodTip,period.disabled)));
    const target=field(draft.value??"","写入 "+r.name);
    target.placeholder=r.writable?"新值":"只读";
    target.disabled=disabled;
    target.oninput=()=>{draft.value=target.value;draft.version=s.rows.find(v=>v.key===key)?.version;remember();};
    const write=persist=>{
      const current=s.rows.find(v=>v.key===key);
      const edited=target.value.trim();
      if(!edited&&!persist)return target.focus();
      if(current?.value==null)return;
      send("write",{key,value:edited||String(current.value),version:edited?draft.version:current.version,persist});
    };
    target.onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing)write(false);};
    const blocked=disabled||r.value==null;
    wrap.append(box("value-cell",target,button("写入",()=>write(false),"link","写入 RAM · "+r.name,blocked)),
      button("保存",()=>write(true),"link","写入新值并保存 Flash，留空保存当前值 · "+r.name,blocked||!s.flash),
      check("",r.mcpAllowed,allowed=>send("mcpPermission",{key,allowed}),disabled||!s.bound,"允许 MCP 修改 RAM · "+r.name));
    const options=box("watch-options");
    if(r.temporary!=null)options.append(hint("临时"));
    const groupNames=shown.map(link=>s.groups.find(group=>group.id===link.id)?.name).filter(Boolean);
    if(r.persistent!=null)options.append(hint(groupNames.length?groupNames.join("、"):"工作区"));
    options.append(button("分组",()=>send("membership",{key}),"link","多选分组 · "+r.name,!online));
    if(s.catalog?.some(p=>p.name!==s.active&&!p.error&&p.groups?.length))
      options.append(button("其他方案",()=>send("otherMembership",{key}),"link","编辑其他方案分组 · "+r.name,!online));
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
    const body=box("watch-grid",box("watch-row columns",...["变量","当前值","周期 (ms)","目标值","Flash","MCP","监听来源","操作"].map(hint)),...rows.map(variable));
    if(!rows.length)body.append(box("empty",hint("点击「＋ 变量」或源码中的「＋ 手动监看」，也可以勾选分组显示已保存的变量。")));
    if(compact)return body;
    const liveLogs=s.sites.filter(x=>x.listening||x.temp||x.grouped).length;
    const tab=local.monitorTab==="logs"?"logs":"watch";
    const tabButton=(id,label,count)=>{
      const b=el("button","monitor-tab"+(tab===id?" active":""),label+" ("+count+")");
      b.type="button";b.setAttribute("role","tab");b.setAttribute("aria-selected",String(tab===id));
      b.onclick=()=>{
        if(busy||tab===id)return;
        local.monitorTab=id;api.setState({...local,folds:[...folds]});draw();
      };
      return b;
    };
    const tabs=box("monitor-tabs",tabButton("watch","变量监听",rows.length),
      tabButton("logs","LOG 监听",liveLogs));
    const tools=box("tools monitor-tools",el("strong",s.online?"ok":"hint",s.online?s.device:"未连接"),
      hint(tab==="logs"?s.sites.length+" 个调用点":rows.length+" 个变量"),
      button("＋ 变量","add","link","临时监听，reset 后清除",!s.online||!s.bound),
      tab==="logs"?button("＋ 日志","logSelect","link","选择日志调用点",!s.online||!s.bound):null,
      tab==="logs"?button("日志输出","logShow","link"):null,
      tab==="logs"?button("导入日志目录","logImport","link"):null,
      button("方案管理","manage","link"),button("网页工作台","open","link"));
    const pane=tab==="logs"?box("monitor-pane monitor-log",logs(true)):box("monitor-pane",picks,body);
    return box("monitor-view",tabs,tools,pane);
  }
  function manager() {
    const body=box("items");
    body.append(box("note",hint(s.server?"变量和日志分别控制。默认开启在下次连接时生效，关闭不会删除成员。":"请选择支持共享分组的方案。")));
    for(const [field,title] of [["variables","变量"],["log_sites","LOG 站点"]]){
      const missing=s.unmatched?.[field];
      if(missing?.length)body.append(el("div","note danger","未匹配"+title+" · "+missing.join("、")));
    }
    if(!s.active)body.append(box("empty",hint("请选择或新建方案来管理分组。")));
    if(s.active){
      const groups=box("items");
      for(const group of s.groups){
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
        row.append(button("删除组",()=>send("deleteGroup",{group:group.id}),"danger","删除组 "+group.name));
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
    const live=s.sites.filter(x=>x.listening||x.temp||x.grouped);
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
      const switches=box("tools",hint("日志组"));
      for(const g of groups)switches.append(check(g.name,g.log_enabled??g.enabled,
        log_enabled=>send("groupSettings",{group:g.id,log_enabled}),!s.online,"开启日志组 "+g.name));
      if(groups.length)body.append(switches);
      const groupSelect=el("select","log-target");
      groupSelect.setAttribute("aria-label","日志目标分组");
      groupSelect.append(new Option(groups.length?"组设置…":"当前方案暂无分组",""));
      for(const g of groups)groupSelect.append(new Option("设置 · "+g.name+((g.log_enabled??g.enabled)===false?"（停用）":""),g.id));
      groupSelect.value=targetId;
      groupSelect.disabled=!s.online||!groups.length;
      groupSelect.onchange=()=>{
        local.logGroup=groupSelect.value;delete local.logGroupPeriod;delete local.logGroupAlarm;
        api.setState({...local,logGroup:groupSelect.value});draw();
      };
      const groupRate={period:String(local.logGroupPeriod??targetGroup?.log_period_ms??100),
        alarm:Boolean(local.logGroupAlarm??targetGroup?.log_alarm??false)};
      const periodInput=field(groupRate.period,"日志组周期");
      periodInput.type="number";periodInput.min=1;periodInput.max=65535;periodInput.disabled=!s.online;
      periodInput.oninput=()=>{groupRate.period=periodInput.value;local.logGroupPeriod=periodInput.value;
        api.setState({...local,logGroupPeriod:periodInput.value});};
      const alarmBox=check("告警",groupRate.alarm,on=>{groupRate.alarm=on;local.logGroupAlarm=on;
        api.setState({...local,logGroupAlarm:on});},!s.online);
      const validGroupRate=Number.isInteger(Number(groupRate.period))&&Number(groupRate.period)>=1&&Number(groupRate.period)<=65535;
      const saveGroup=button("应用本组设置",
        ()=>send("logSaveGroup",{group:targetId,period:Number(groupRate.period),alarm:groupRate.alarm}),
        "primary","只修改所选日志组的周期和告警，不改成员或临时监听",!s.online||!targetId||!s.bound||!validGroupRate);
      const tempCount=s.sites.filter(l=>l.temp).length;
      const tempRate={period:String(local.tempLogPeriod??s.temporaryLog?.period_ms??100),
        alarm:Boolean(local.tempLogAlarm??s.temporaryLog?.alarm??false)};
      const tempPeriod=field(tempRate.period,"临时日志周期");
      tempPeriod.type="number";tempPeriod.min=1;tempPeriod.max=65535;tempPeriod.disabled=!s.online;
      tempPeriod.oninput=()=>{tempRate.period=tempPeriod.value;local.tempLogPeriod=tempPeriod.value;
        api.setState({...local,tempLogPeriod:tempPeriod.value});};
      const tempAlarm=check("临时告警",tempRate.alarm,on=>{tempRate.alarm=on;local.tempLogAlarm=on;
        api.setState({...local,tempLogAlarm:on});},!s.online);
      const validTempRate=Number.isInteger(Number(tempRate.period))&&Number(tempRate.period)>=1&&Number(tempRate.period)<=65535;
      const applyTemp=button("应用临时设置",()=>send("logTempSettings",{period:Number(tempRate.period),alarm:tempRate.alarm}),
        "link","只修改当前临时监听的周期和告警，不改分组",!s.online||!s.bound||!tempCount||!validTempRate);
      body.append(box("log-controls",hint("日志组"),groupSelect,periodInput,alarmBox,saveGroup),
        box("log-controls",hint("临时监听 · "+tempCount),tempPeriod,tempAlarm,applyTemp,
          box("log-actions",button("全选",()=>send("logSelectAll"),"link","临时监听全部调用点",!s.online||!s.bound),
            button("取消全选",()=>send("logClearAll"),"link","仅取消临时监听，保留分组成员",!s.online||!s.bound))));
      const list=box("log-list");
      for(const l of s.sites){
        const badges=box("tools flags");
        if(l.temp)badges.append(el("span","pill","临时"));
        for(const g of l.groups||[])badges.append(el("span","pill",g.name+(g.enabled===false?"（停用）":"")));
        const plan=s.merged?.sites?.[l.id],rule=s.rules?.find(r=>r[2]===l.id);
        const sources=plan?.sources?.map(x=>x.kind==="group"?x.name||x.group_id:"手动");
        const meta=box("tools",hint(l.name));
        if(plan)meta.append(hint("合并 "+plan.period_ms+" ms"+(plan.alarm?" · 告警":"")+" · "+sources.join("、")+
          (rule?" · 已下发 "+rule[3]+" ms"+(rule[4]?" 告警":""):" · 等待下发")));
        list.append(box("managed log-site",
          box("tools",check(l.file+":"+l.line,l.temp,on=>send("logToggle",{key:l.id,listening:on}),
            !s.online||!s.bound,(l.temp?"取消监听 ":"监听 ")+l.file+":"+l.line),
            button((l.groups||[]).length?"分组 ("+(l.groups||[]).length+")":"加入分组",
              ()=>send("logMembership",{key:l.id}),"link","多选日志分组 · "+l.file+":"+l.line,!s.online||!s.bound),
            button("定位",()=>send("source",{key:l.id}),"link","跳转到 "+l.file+":"+l.line)),
          meta,badges));
      }
      body.append(list);
    }
    return compact?body:section("logs","LOG 订阅",live.length,body,[button("导入日志目录","logImport","link"),button("输出","logShow","link")]);
  }
  function flash() {
    const boot=s.online?s.bootList:null;
    const entries=boot?.entries||s.ledger?.records||[];
    const body=box("items",box("note",hint(boot?"MCU 启动覆盖 · "+entries.length+" / 32":s.flashError||(!s.ledger?"等待读取":!s.ledger.supported?"设备不支持参数 Flash":entries.length?"网关确认记录 · 启动标识匹配不代表重新读回 Flash":"暂无确认记录"))));
    for(const r of entries) {
      const key=r.var_key||r.key;
      const watched=s.rows.some(row=>row.key===key && (row.temporary!=null||row.persistent!=null));
      const verified=r.state==="verified_this_boot";
      body.append(box("managed",box("tools",el("strong","sym grow",r.name||r.var_key),
        el("span",verified?"ok":"hint",boot?"启动时覆盖":verified?"本次启动已确认":r.state==="last_confirmed"?"上次确认":"未核验")),
        button(watched?"已在监听":"手动监看",()=>send("flashWatch",{key}),"link","添加到当前监听",watched||!key||!s.online||!s.bound),
        hint("保存值 "+number(r.value)+" · 当前 "+number(r.current_value)),
        boot?(boot.can_remove===true&&key?button("移出车端 Flash",()=>send("flashRemove",{key,expected:r.raw_hex}),"danger"):null):
        hint((r.confirmed_at?new Date(r.confirmed_at).toLocaleString():"时间未知")+" · boot "+number(r.boot_id))));
    }
    return section("flash",boot?"MCU 启动覆盖":"Flash 保存记录",entries.length,body);
  }
  function mcpPanel(){
    const m=s.mcp||{};
    const actions=box("managed",hint(m.note||"连接本机 Host · 由 AI 客户端按需启动"),
      box("tools",check("允许 MCP 监听",m.enabled,on=>send(on?"mcpStart":"mcpStop")),
        button("配置路径","mcpConfigure","link"),button("复制 Codex 命令","mcpCopy","link")));
    return section("mcp","AI / MCP",m.enabled?(m.configured===false?"待配置":"已允许"):"已停用",actions);
  }
  function draw(){
    if(monitor){
      const previous=root.querySelector(".watch-grid");
      const view=watch();
      root.replaceChildren(view);
      if(previous)view.querySelector(".watch-grid").scrollTo(previous.scrollLeft,previous.scrollTop);
    }
    else {
      const shortcuts=box("tools shortcuts",button("＋ 变量","add","primary"),button("变量监听","monitor","link"),
        full?null:button(local.inlineWatch?"收起列表":"侧栏列表",()=>{
          local.inlineWatch=!local.inlineWatch;
          api.setState({...local,folds:[...folds]});draw();
        },"link"),
        button("网页工作台","open","link"));
      const logTools=box("tools shortcuts",button("＋ 日志","logSelect","link"),button("导入日志目录","logImport","link"),
        button("日志输出","logShow","link"),full?null:button("日志分组","manage","link"));
      root.replaceChildren(connection(),shortcuts,planList(),logTools,...(!full&&local.inlineWatch?[watch(true)]:[]),...(full?[manager()]:[]),logs(),flash(),mcpPanel());
    }
    if(focus)reveal();
  }
  function reveal(){
    const row=[...root.querySelectorAll("[data-key]")].find(n=>n.dataset.key===focus);
    if(!row)return;
    row.scrollIntoView({block:"nearest"});
    row.querySelector("input").focus();
    focus=undefined;
  }
  function startupError(message){
    root.replaceChildren(box("tools inset",hint(message),button("重试",()=>api.postMessage({action:"ready"}),"link")));
  }
  window.addEventListener("message",({data})=>{
    if(data.startupError){startupError(data.startupError);return;}
    if(data.verified && data.scope===s?.scope){
      const draft=drafts.get(data.verified);
      if(draft?.value?.trim()===data.value){delete draft.value;delete draft.version;}
      return;
    }
    if(data.notice){if(data.resetEditor)editor=null;banner.textContent=data.notice;pending=true;return;}
    if(data.done){busy=false;signature=null;if(!pending){editor=null;if(s)draw();}else if(!editor&&s)draw();pending=false;return;}
    if(data.focus){editor=null;focus=data.focus;if(s)draw();return;}
    if(!data.state)return;
    const next=data.state;
    if(next.scope!==s?.scope||next.online!==s?.online){drafts.clear();expandedPlans.clear();editor=null;signature=null;banner.textContent="";}
    for(const key of drafts.keys())if(!next.rows.some(r=>r.key===key&&(r.temporary!=null||r.persistent!=null)))drafts.delete(key);
    const sig=JSON.stringify({...next,readableKeys:next.rows.filter(r=>r.value!=null).map(r=>r.key)},(k,v)=>["age","value","current","revision","edge","version"].includes(k)?undefined:v);
    if(editor?.key && editor.type!=="group" && !next.rows.some(v=>v.key===editor.key))editor=null;
    s=next;
    if(sig!==signature&&!editor){signature=sig;draw();}
    else {
      const age=root.querySelector("[data-age]");if(age)age.textContent=number(s.status?.age)+" ms";
      const values=new Map(s.rows.map(r=>[r.key,r]));
      for(const n of root.querySelectorAll("[data-live]")){
        const row=values.get(n.dataset.live);
        n.textContent=row?liveValue(row):"—";
        n.disabled=!s.online||row?.value==null||!row.writable;
      }
    }
  });
  if(typeof setTimeout==="function")setTimeout(()=>{
    if(!s)startupError("扩展尚未返回工作区状态");
  },5000);
  api.postMessage({action:"ready"});
})();
