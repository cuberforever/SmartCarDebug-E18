const vscode = require("vscode");
const {randomUUID} = require("node:crypto");
const {readFile} = require("node:fs/promises");
const path = require("node:path");

const api=require("./gateway-api");
const plansModel=require(require("node:fs").existsSync(path.join(__dirname,"watch-plans.js"))
  ? "./watch-plans" : "../gateway/smartcar_debug/web/watch-plans");
const id = "smartcar.debug";
const command = name => vscode.commands.executeCommand("rt1064Agent.gateway." + name);
const label = value => {
  const s = String(value || "").trim();
  if (!s || s.length > 64 || /[\x00-\x1f]/.test(s)) throw new Error("名称须为 1–64 个字符");
  return s;
};

const stamp = d => JSON.stringify([d?.device_id,d?.session_id,d?.active_index]);

class Dashboard {
  constructor(context, host, request, onLenses) {
    Object.assign(this,{context,host,request,onLenses});
    this.registration = vscode.window.registerWebviewViewProvider(id, this);
    this.monitorRegistration = vscode.window.registerWebviewViewProvider("smartcar.watch", {
      resolveWebviewView:view=>this.attachView(view,"monitor")
    });
    this.annotationPanels=new Map();
    this.annotationDrafts=new Map();
    this.lastLogRenew=0;
  }
  dispose() { this.registration.dispose(); this.monitorRegistration.dispose(); this.panel?.dispose(); for(const p of this.annotationPanels.values())p.dispose(); }
  get visible() { return !!(this.monitor?.visible || this.side?.visible || this.panel?.visible); }

  resolveWebviewView(view) { this.attachView(view,"side"); }
  attachView(view, slot) {
    this[slot] = view;
    this.setup(view, false);
    view.onDidChangeVisibility(()=>{ if (view.visible) { this.update(view); void this.host.refresh(); } });
    view.onDidDispose(()=>{ if (this[slot]===view) this[slot]=undefined; });
  }
  manage() {
    if (this.panel) return this.panel.reveal();
    const panel = vscode.window.createWebviewPanel("smartcar.plans","SmartCar · 方案管理",vscode.ViewColumn.Active,{retainContextWhenHidden:true});
    this.panel = panel;
    this.setup(panel,true);
    panel.onDidDispose(()=>{ this.panel=undefined; });
  }
  // One editor per build/index/key. A closed tab can be reopened with its
  // unsaved draft for the lifetime of this extension host.
  annotationContext() {
    const h=this.host, d=h.selected(), context=h.annotationContext?.();
    const available=!!(h.annotationAvailable && context && d?.online &&
      (!d.build_id || context.build_id===d.build_id));
    return {annotationAvailable:available,annotationBuildId:context?.build_id,annotationIndexDigest:context?.index_digest};
  }

  annotationVariable(target) {
    const c=this.annotationContext();
    if(!c.annotationAvailable || c.annotationBuildId!==target?.build_id || c.annotationIndexDigest!==target?.index_digest)
      throw new Error("当前固件与标注页不匹配或网关不可用。请切回原设备和固件后重试。");
    const variable=this.host.index.variables.find(v=>v.key===target.var_key);
    if(!variable)throw new Error("当前索引中找不到该变量。");
    return variable;
  }

  openAnnotation(target) {
    const variable=this.annotationVariable(target);
    const {build_id,index_digest,var_key}=target;
    const key=JSON.stringify([build_id,index_digest,var_key]);
    const existing=this.annotationPanels.get(key);
    if(existing)return existing.reveal();
    const title="标注 · "+variable.name;
    const panel=vscode.window.createWebviewPanel("smartcar.annotation",title,vscode.ViewColumn.Beside,
      {retainContextWhenHidden:true});
    const session={key,title,panel,target:{build_id,index_digest,var_key},variable:{
      name:variable.name,file:variable.file,line:variable.line,type:variable.type_name}};
    this.annotationPanels.set(key,panel);
    panel.onDidDispose(()=>{session.closed=true;this.annotationPanels.delete(key);});
    this.setup(panel,false,session);
  }

  async annotationMessage(session,m) {
    const {panel,key,target,variable,title}=session, h=this.host;
    const post=data=>{if(!session.closed)void panel.webview.postMessage({annotation:data});};
    const setDraft=draft=>{
      if(draft)this.annotationDrafts.set(key,draft);
      else this.annotationDrafts.delete(key);
      if(!session.closed)panel.title=(draft?"● ":"")+title;
    };
    if(m.action==="annotationDraft"){setDraft(m.draft);return;}
    if(session.busy)return;
    session.busy=true;
    const confirm=async text=>!session.closed &&
      await vscode.window.showWarningMessage(text,{modal:true},"确认")==="确认" && !session.closed;
    try {
      if(m.action==="annotationCopyDraft"){
        const draft=this.annotationDrafts.get(key);
        if(!draft)throw new Error("没有可复制的本地草稿。");
        if(typeof vscode.env?.clipboard?.writeText!=="function")
          throw new Error("当前 VS Code 不支持复制到剪贴板。");
        await vscode.env.clipboard.writeText(JSON.stringify(draft.values,null,2));
        post({copied:true,action:m.action});
        return;
      }
      if(m.action==="ready")post({target,variable});
      if(m.action==="annotationLoad" && this.annotationDrafts.has(key) &&
        !await confirm("重新加载将放弃 "+variable.name+" 的本地草稿。"))return post({cancelled:true});
      this.annotationVariable(target);
      let record;
      if(m.action==="ready" || m.action==="annotationLoad"){
        record=await h.getAnnotation(target);
        if(m.action==="annotationLoad")setDraft(null);
      }else if(m.action==="annotationRevisions"){
        const result=await h.getAnnotationRevisions(target);
        return post({history:Array.isArray(result)?result:result.items});
      }else{
        const expected=m.expected_revision;
        if(!Number.isSafeInteger(expected)||expected<0)throw new Error("标注版本无效，请重新加载。");
        const removing=m.action==="annotationDelete", restoring=m.action==="annotationRestore";
        if(!removing && !restoring && m.action!=="annotationSave")throw new Error("未知标注操作");
        if(removing || restoring){
          const action=removing?"删除当前标注，保留修订历史":"恢复到 r"+m.revision+" 并创建新修订";
          const warning=this.annotationDrafts.has(key)?"，将放弃未保存的修改":"";
          if(!await confirm(variable.name+" · "+action+warning+"？"))return post({cancelled:true});
        }
        const write=force=>{
          this.annotationVariable(target);
          if(removing)return h.deleteAnnotation(target,expected);
          const options={expected_revision:expected,...(force?{force:true}:{})};
          if(restoring)return h.restoreAnnotation(target,{revision:m.revision,...options});
          const {display_name,description,unit,range,tags,enum_labels}=m.fields;
          return h.saveAnnotation(target,{display_name,description,unit,range,tags,enum_labels,
            provenance:"manual",confidence:null,...options});
        };
        try { record=await write(false); }
        catch(e){
          if(removing || e.status!==409 || e.code!=="provenance_protected" ||
             e.existing?.revision!==expected)throw e;
          if(!await confirm("确认覆盖 "+variable.name+" 受保护的 "+e.existing.provenance+" 标注 r"+expected+"？"))
            return post({cancelled:true});
          record=await write(true);
        }
        if(removing)record=null;
        setDraft(null);
        this.update();
      }
      const draft=this.annotationDrafts.get(key);
      if(draft)setDraft(draft);
      post({record,draft,action:m.action});
    }catch(e){
      post({error:e.message||"标注操作失败",code:e.code,existing:e.existing,action:m.action});
    }finally{session.busy=false;}
  }

  setup(container, full, session) {
    const web=container.webview, base=vscode.Uri.joinPath(this.context.extensionUri,"ui");
    web.options={enableScripts:true,localResourceRoots:[base]};
    const asset=name=>web.asWebviewUri(vscode.Uri.joinPath(base,name));
    const nonce=randomUUID().replaceAll("-","");
    const listener=web.onDidReceiveMessage(async message=>{
      if(session)return this.annotationMessage(session,message);
      if(message.action==="ready"){
        // VS Code can deliver ready before the first visibility notification.
        try { this.update(container); }
        catch(error) { web.postMessage({startupError:error.message||"读取工作区失败"}); }
        if (container===this.monitor && this.focusKey) { web.postMessage({focus:this.focusKey}); this.focusKey=undefined; }
        await this.host.refresh(); return;
      }
      if(this.busy) { web.postMessage({notice:"请等待上一个操作完成"}); this.update(); web.postMessage({done:true}); return; }
      this.busy=true;
      try {
        const result=await this.act(message);
        if(message.action==="write" && result===true)
          web.postMessage({verified:message.key,scope:message.scope,value:message.value});
      } catch (error) {
        web.postMessage({resetEditor:error.conflict||error.status===404,notice:error.message || "操作失败"});
        vscode.window.showErrorMessage(error.message || "操作失败");
      } finally {
        this.busy=false;
        this.lastAux=0;
        await this.host.refresh();
        this.update();
        web.postMessage({done:true});
      }
    });
    container.onDidDispose(()=>listener.dispose());
    web.html=`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
      <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${web.cspSource}; script-src 'nonce-${nonce}'">
      <meta name="viewport" content="width=device-width,initial-scale=1">
      <link rel="stylesheet" href="${asset("workbench.css")}"></head>
      <body class="${session?"annotation-page":container===this.monitor?"monitor":full?"full":"side"}"><div id="notice" role="status"></div><main id="app" data-view="${container===this.monitor?"monitor":full?"full":"side"}">正在加载 SmartCar…</main>
      <script nonce="${nonce}" src="${asset("workbench.js")}"></script></body></html>`;
  }
  async focus(key) {
    this.focusKey=key;
    await vscode.commands.executeCommand("smartcar.watch.focus");
    if(this.monitor) { this.update(); if(await this.monitor.webview.postMessage({focus:key}))this.focusKey=undefined; }
  }

  layout() {
    const p=this.host.schemeOptions();
    if(!p.active || !Array.isArray(p.groups))return {server:false,groups:[],links:{}};
    const groups=p.groups.map(g=>({...g,variables:{...g.variables},log_sites:[...(g.log_sites||[])]}));
    const links={};
    for(const group of groups)for(const [key,ms] of Object.entries(group.variables))
      (links[key]??=[]).push({id:group.id,ms});
    return {server:true,groups,links};
  }
  async apply(groups,c=this.host.snapshot) {
    const p=this.host.schemeOptions(c),d=this.host.selected(c);
    if(!p.active || !d.build_id || !Array.isArray(p.groups))throw new Error("缺少活动方案、固件或服务端分组");
    if(groups.length>32)throw new Error("每台设备最多 32 个组");
    return this.host.change("groups_apply",{scheme:p.active,build_id:d.build_id,groups:groups.map((g,order)=>({
      ...g,order,build_id:g.build_id||d.build_id,enabled:g.enabled!==false,variables:g.variables||{},
      log_sites:g.log_sites||[],log_period_ms:g.log_period_ms??100,log_alarm:g.log_alarm??false
    }))},c);
  }
  async membership(row, group, period) {
    const {groups}=this.layout();
    const target=groups.find(x=>x.id===group);
    if(!target)throw new Error("分组已更改");
    if(period===null)delete target.variables[row.key];else target.variables[row.key]=period;
    return this.apply(groups);
  }
  async group(m) {
    const h=this.host,l=this.layout();
    if(!h.schemeOptions().active) throw new Error("请先选择或创建方案。");
    const g=l.groups.find(g=>g.id===m.group);
    const c=h.snapshot;
    if(m.group&&!g)throw new Error("分组已更改");
    if(!l.server)throw new Error("网关未提供共享分组");
    if(m.action==="groupSettings" && g){
      if(m.move){
        const i=l.groups.indexOf(g),to=i+Math.sign(m.move);
        if(to<0||to>=l.groups.length)return;
        l.groups.splice(i,1);l.groups.splice(to,0,g);
      }
      for(const field of ["enabled","default_enabled","log_enabled","default_log_enabled"]){
        if(typeof m[field]==="boolean")g[field]=m[field];
      }
      if(typeof m.alarm==="boolean")g.log_alarm=m.alarm;
      if(m.site){
        if(!g.log_sites.includes(m.site) && !this.log?.sites?.some(x=>(x.key||x.file_key+":"+x.line)===m.site))throw new Error("LOG 站点已失效");
        g.log_sites=g.log_sites.includes(m.site)?g.log_sites.filter(x=>x!==m.site):[...g.log_sites,m.site];
      }
      if(m.editPeriod){
        const value=await vscode.window.showInputBox({prompt:"LOG 周期 (ms)",value:String(g.log_period_ms??100)});
        if(value===undefined)return;
        if(!Number.isInteger(+value)||+value<1||+value>65535)throw new Error("LOG 周期超出范围");
        g.log_period_ms=+value;
      }
      return this.apply(l.groups,c);
    }
    if(m.action==="deleteGroup"){
      if(await vscode.window.showWarningMessage("删除订阅组「"+g.name+"」及其变量和 LOG 订阅？",{modal:true},"删除")!=="删除")return;
      return this.apply(l.groups.filter(x=>x!==g),c);
    }
    {
      const name=label(m.name);
      if(l.groups.some(x=>x.name===name&&x!==g)||name==="默认组") throw new Error("分组名称重复");
      if(g)g.name=name;else l.groups.push({name,id:randomUUID(),enabled:false,default_enabled:false,log_enabled:false,default_log_enabled:false});
    }
    return this.apply(l.groups,c);
  }
  async plan(m) {
    const h=this.host,c=h.snapshot,d=h.selected(),plans=h.schemeOptions();
    const current=plans.active,ref=plans.active_id?{scheme_id:plans.active_id}:{source:current};
    if(m.action==="load")return h.change("scheme_load",{name:label(m.name)},c);
    if(m.action==="importPlan"){
      const files=await vscode.window.showOpenDialog({canSelectMany:false,filters:{"SmartCar":["json"]}});
      if(!files?.length)return;
      const raw=await vscode.workspace.fs.readFile(files[0]);
      if(raw.length>1048576)throw new Error("文件超过 1 MiB");
      const document=JSON.parse(Buffer.from(raw).toString("utf8").replace(/^\uFEFF/,""));
      const obj=x=>!!x&&typeof x==="object"&&!Array.isArray(x),p=document?.scheme;
      if(document?.format!=="smartcar-scheme"||document.version!==1||!obj(p)||
        ("groups" in p&&(!obj(p.groups)||Object.values(p.groups).some(gs=>!Array.isArray(gs)||!gs.every(obj))))||
        ("vofa" in p&&(!obj(p.vofa)||["wave","log"].some(k=>k in p.vofa&&!obj(p.vofa[k])))))
        throw new Error("方案文件、订阅组或 VOFA 格式错误");
      const note=d.source==="remote"?" · 将组映射到当前 Edge 设备，原波形采样、旧 LOG 和收藏不迁移":"";
      const name=await vscode.window.showInputBox({prompt:"导入到 "+d.name+" · 新方案名"+note,value:p.name});
      if(!name)return;
      const fresh=await this.request("workspace");
      if(stamp(h.selected(fresh))!==stamp(d))throw new Error("导入目标已切换");
      const result=await this.request("schemes/import",{method:"POST",body:{document,name:label(name),device_id:d.device_id}});
      const report=result.import_report?.import_report??result.import_report??result;
      for(const [id,missing] of Object.entries(report.unmatched||{})){
        const keys=[...(missing.variables||[]),...(missing.log_sites||[])];
        if(keys.length)vscode.window.showWarningMessage(id+" 未匹配 · "+keys.join("、"));
      }
      return result;
    }
    if(m.action==="createPlan"){
      const name=label(m.name);
      const result=await h.change("scheme_create",{name},c);
      if(!m.activate)return result;
      if(stamp(h.selected(result))!==stamp(d)||!h.schemeOptions(result).names.includes(name))
        throw new Error("请核对设备并选择新方案");
      return h.change("scheme_load",{name},result);
    }
    if(m.action==="savePlan"){
      const name=label(m.name);
      if(plans.names.includes(name)&&await vscode.window.showWarningMessage("覆盖「"+name+"」的 Watch、波形与收藏快照？",{modal:true},"覆盖")!=="覆盖")return;
      return h.change("scheme_save",{name},c);
    }
    if(!current||!plans.names.includes(current))throw new Error("请先选择已有方案");
    if(m.action==="copyPlan")return h.change("scheme_copy",{name:label(m.name),source:current},c);
    if(m.action==="renamePlan")return h.change("scheme_rename",{...ref,name:label(m.name)},c);
    if(m.action==="exportPlan"){
      const doc=await this.request("schemes/export?"+new URLSearchParams({device_id:d.device_id,name:current}));
      const target=await vscode.window.showSaveDialog({filters:{"SmartCar":["json"]}});
      if(target)await vscode.workspace.fs.writeFile(target,Buffer.from(JSON.stringify(doc,null,2)));
      return;
    }
    if(m.action==="deletePlan"){
      if(await vscode.window.showWarningMessage("删除共享方案「"+current+"」？工作区 Watch、波形、Flash 与历史仍保留。",{modal:true},"删除")!=="删除")return;
      return h.change("scheme_delete",{name:current},c);
    }
  }
  async companion(file,index) {
    const h=this.host,d=h.selected();
    if(!d?.online || d.active_index!==index.digest)return;
    const target=path.join(path.dirname(file),path.parse(file).name+"-log-index.json");
    try {
      const data=await readFile(target);
      if(data.length>1048576)throw new Error("目录过大");
      const catalog=JSON.parse(data.toString("utf8").replace(/^\uFEFF/,""));
      if(catalog.build_id!==d.build_id||catalog.artifact_sha256!==index.artifact)throw new Error("目录与当前 AXF 不一致");
      const view=await h.logs.read(d.device_id);
      if(view.supported&&view.session_id===d.session_id&&catalog.sites?.some(site=>site.eligible)) {
        this.log=await h.logs.update(view,"import",{index:catalog});
        this.update();
      }
    }catch(e){if(e.code!=="ENOENT")vscode.window.showWarningMessage("配套 LOG 目录未导入："+e.message);}
  }
  async quickLog(file,line) {
    const h=this.host, d=h.selected();
    if(!d?.online)throw new Error("请先连接设备");
    const view=await h.logs.read(d.device_id);
    const matches=view.sites.filter(x=>x.source===file&&x.line===line);
    if(matches.length!==1||view.session_id!==d.session_id) throw new Error("当前目录无法唯一匹配该行");
    const site=matches[0], id=site.id;
    const listening=view.temporary.includes(id);
    await this.logToggle(id,!listening,view);
  }

  async logToggle(id,listening,sourceView) {
    const h=this.host,d=h.selected();
    if(!d?.online)throw new Error("请先连接设备");
    let view=sourceView||await h.logs.read(d.device_id);
    if(view.session_id!==d.session_id||!view.sites.some(site=>site.id===id))
      throw new Error("LOG 目录或会话已切换");
    const manual=new Set(view.temporary||[]);
    if(listening)manual.add(id);else manual.delete(id);
    const rules=view.temporary_rules||{};
    const updated=await h.logs.update(view,"select",{sites:[...manual].sort((a,b)=>a-b),
      period_ms:rules.period_ms??100,alarm:rules.alarm??false});
    if(stamp(d)!==stamp(h.selected()))return;
    if(listening)void h.logs.follow(updated);
    this.log=await h.logs.read(d.device_id);
    this.lastAux=Date.now();
    this.update();
    return this.log;
  }

  async chooseGroups(plans,title,member,placeHolder) {
    if(!plans.active||!plans.groups?.length)throw Error("请先在当前方案中新建分组");
    const choices=plans.groups.map(g=>({id:g.id,label:g.name,picked:member(g)}));
    const picked=await vscode.window.showQuickPick(choices,{canPickMany:true,title,placeHolder});
    return picked && new Set(picked.map(item=>item.id));
  }

  async editMembership(m) {
    const h=this.host, snapshot=h.snapshot,d=h.selected(),plans=h.schemeOptions(snapshot);
    const log=m.action==="logMembership";
    const row=log?this.log?.sites.find(x=>x.id===m.key):h.rows().find(x=>x.key===m.key);
    if(!row||log&&this.log.session_id!==d.session_id)throw Error("监听项已变化，请刷新");
    const key=row.key||(row.file_key==null?null:row.file_key+":"+row.line);
    if(!key)throw Error("缺少监听项标识");
    const has=g=>log?(g.log_sites||[]).includes(key):Object.hasOwn(g.variables||{},key);
    const picked=await this.chooseGroups(plans,"分组 · "+(log?row.source+":"+row.line:row.name),has,
      "可多选，取消勾选即移出该组。临时监听和组开关保持不变");
    if(!picked||plans.groups.every(g=>has(g)===picked.has(g.id)))return;
    if(m.scope!==this.scope||d.session_id!==h.selected()?.session_id)throw Error("设备会话已切换");
    const groups=plans.groups.map(g=>{
      const add=picked.has(g.id);
      if(add===has(g))return g;
      if(log)return {...g,log_sites:add?[...(g.log_sites||[]),key]:g.log_sites.filter(k=>k!==key)};
      const variables={...g.variables};
      if(add)variables[key]=Math.max(d.min_period||1,row.temporary||row.period||20);
      else delete variables[key];
      return {...g,variables};
    });
    await this.apply(groups,snapshot);
    if(log)this.log=await h.logs.read(d.device_id);
    this.update();
  }

  async logSaveGroup(m) {
    const h=this.host,d=h.selected(),snapshot=h.snapshot;
    if(!d?.online)throw new Error("请先连接设备");
    const plans=h.schemeOptions();
    if(!plans.active||!Array.isArray(plans.groups))throw new Error("请先选择或新建方案");
    const target=plans.groups.find(group=>group.id===m.group);
    if(!target)throw new Error("请先选择目标分组");
    const period=Number(m.period??target.log_period_ms??100);
    if(!Number.isInteger(period)||period<1||period>65535)throw new Error("LOG 周期须为 1–65535 ms");
    const alarm=m.alarm==null?!!target.log_alarm:!!m.alarm;
    const groups=plans.groups.map(group=>{
      if(group.id!==target.id)return group;
      return {...group,log_period_ms:period,log_alarm:alarm};
    });
    await this.apply(groups,snapshot);
    this.log=await h.logs.read(d.device_id);
    this.lastAux=Date.now();
    this.update();
    return this.log;
  }

  async logTempSettings(m) {
    const h=this.host,d=h.selected();
    if(!d?.online)throw new Error("请先连接设备");
    let view=await h.logs.read(d.device_id);
    if(view.session_id!==d.session_id)throw new Error("设备会话已切换");
    const sites=[...new Set(view.temporary||[])].sort((a,b)=>a-b);
    if(!sites.length)throw new Error("请先勾选要临时监听的日志调用点");
    const period=Number(m.period??view.temporary_rules?.period_ms??100);
    if(!Number.isInteger(period)||period<1||period>65535)throw new Error("LOG 周期须为 1–65535 ms");
    const alarm=m.alarm==null?!!view.temporary_rules?.alarm:!!m.alarm;
    await h.logs.update(view,"select",{sites,period_ms:period,alarm});
    this.log=await h.logs.read(d.device_id);
    this.lastAux=Date.now();
    this.update();
    return this.log;
  }

  async logSetAll(listening) {
    const h=this.host,d=h.selected();
    if(!d?.online)throw new Error("请先连接设备");
    let view=await h.logs.read(d.device_id);
    if(listening){
      const active=new Set(view.temporary||[]);
      const add=view.sites.map(site=>site.id).filter(id=>!active.has(id));
      if(add.length){
        const rules=view.temporary_rules||{};
        view=await h.logs.update(view,"select",{
          sites:[...new Set([...(view.temporary||[]),...add])].sort((a,b)=>a-b),
          period_ms:rules.period_ms??100,alarm:rules.alarm??false});
      }
    }else{
      if(view.temporary?.length){
        const rules=view.temporary_rules||{};
        view=await h.logs.update(view,"select",{sites:[],period_ms:rules.period_ms??100,alarm:rules.alarm??false});
      }
    }
    this.log=await h.logs.read(d.device_id);
    this.lastAux=Date.now();
    this.update();
    return this.log;
  }
  updateCatalog(d) {
    const h=this.host, snapshot=h.snapshot;
    const session=JSON.stringify([snapshot?.instance_id,stamp(d)]);
    if(this.planSession!==session){
      this.planSession=session;
      this.selection=new plansModel.Selection();
    }
    const version=plansModel.stamp(snapshot,d);
    if(this.catalogVersion===version)return;
    this.catalogVersion=version;
    this.catalog=[];
    if(!d?.online||!snapshot?.device_schemes?.[d.device_id]?.names?.length)return;
    plansModel.catalog(snapshot,d,this.request).then(entries=>{
      if(version!==this.catalogVersion)return;
      this.catalog=entries;
      this.update();
    }).catch(error=>vscode.window.showWarningMessage(error.message));
  }

  async planAction(m) {
    const h=this.host,c=h.snapshot,d=h.selected();
    let name=m.plan;
    if(m.action==="otherMembership"){
      const choices=this.catalog.filter(p=>!p.error&&p.groups?.length&&p.name!==h.schemeOptions(c).active);
      const pick=await vscode.window.showQuickPick(choices.map(p=>({label:p.name})),{title:"选择其他方案"});
      if(!pick)return;
      name=pick.label;
    }
    const plan=this.catalog?.find(p=>p.name===name);
    if(!plan||plan.error||plansModel.stamp(c,d)!==this.catalogVersion)throw api.failure(409,"方案已更新");
    if(m.action==="togglePlan"){
      const rows=h.rows();
      const keys=new Set(rows.filter(r=>r.temporary).map(r=>r.key));
      const saved=new Set(rows.filter(r=>r.persistent!=null).map(r=>r.key));
      const readable=new Set((h.index?.variables||[]).filter(v=>v.readable).map(v=>v.key));
      const selection=this.selection;
      const result=await selection.toggle(plan,m.enabled,keys, async(key,period)=>{
        if(stamp(h.selected())!==stamp(d)||this.selection!==selection)throw api.failure(409,"设备已切换");
        if(period&&(saved.has(key)||!readable.has(key)))return false;
        await h.change("watch_temporary",{key,period:period==null?null:Math.max(d.min_period||1,20)},c,false);
      });
      if(m.enabled&&result.added&&!m.inline)await vscode.commands.executeCommand("smartcar.watch.focus");
      vscode.window.setStatusBarMessage(m.enabled?"手动追加 "+result.added+" 个变量，跳过已保存或不可读的变量":"已移除 "+result.removed+" 个手动监听",3000);
      return;
    }
    const row=h.rows().find(r=>r.key===m.key);
    if(!m.remove&&!row)throw new Error("变量不在监听列表中");
    if(m.action==="otherMembership"){
      const has=g=>Object.hasOwn(g.variables||{},m.key);
      const picked=await this.chooseGroups({...plan,active:name},name+" · "+row.name,has,"勾选要保留的分组，可多选");
      if(!picked||plan.groups.every(g=>has(g)===picked.has(g.id)))return;
      if(m.scope!==this.scope)throw Error("设备或方案已切换");
      const groups=plan.groups.map((g,order)=>{
        const variables={...g.variables};
        if(!picked.has(g.id))delete variables[m.key];
        else if(!has(g))variables[m.key]=Math.max(d.min_period||1,row.temporary||row.period||20);
        return {...g,variables,order,build_id:g.build_id||d.build_id};
      });
      return h.change("groups_apply",{scheme:name,build_id:d.build_id,groups},c);
    }
    if(m.remove&&!m.group)throw new Error("请选择要移除的分组");
    const groups=plansModel.edit(plan,m.key,m.remove?null:Math.max(d.min_period||1,row.temporary||row.period),m.group,randomUUID());
    const rev=h.schemeOptions(c).groups_revision;
    if(!Number.isInteger(rev)||!d.build_id)throw new Error("缺少分组版本或固件标识");
    return h.change("groups_apply",{scheme:plan.name,build_id:d.build_id,
      groups:groups.map((g,order)=>({...g,order,build_id:g.build_id||d.build_id}))},c);
  }

  async aux(d) {
    this.polling=true;
    this.lastAux=Date.now();
    try {
      const id=d.device_id, query="?device_id="+encodeURIComponent(id);
      const scope=this.scope;
      const [logs,flash]=await Promise.allSettled([this.host.logs.read(id),this.request("flash"+query)]);
      if(scope!==this.scope || stamp(d)!==stamp(this.host.selected())) return;
      this.log=logs.value?.session_id===d.session_id?logs.value:undefined;
      if(this.log && !this.log.sites.length && this.host.index?.artifact && this.discovery!==stamp(d)){
        this.discovery=stamp(d);
        try{
          const imported=await this.host.logs.discover(this.log,d,this.host.index);
          if(scope!==this.scope || stamp(d)!==stamp(this.host.selected()))return;
          this.log=imported;
        }catch(e){if(scope===this.scope)this.logError=e.message;return;}
      }
      if(this.log?.temporary?.length&&Date.now()-this.lastLogRenew>5000){
        try{
          this.log=await this.host.logs.update(this.log,"renew");
          this.lastLogRenew=Date.now();
        }catch{}
      }
      this.logError=logs.reason?"日志服务未启用或不可达 · "+logs.reason.message:"";
      this.auxiliary={
        bootList:plansModel.bootList(flash.value,d),ledger:flash.value,flashError:flash.reason?.message,
      };
    }finally{this.polling=false;this.update();}
  }
  update(requestingView) {
    const h=this.host,d=h.selected(),snap=h.snapshot,plans=h.schemeOptions();
    const scope=JSON.stringify([stamp(d),plans.active]);
    if(scope!==this.scope){
      this.discovery=undefined;this.scope=scope; this.auxiliary={}; this.log=undefined;this.logError="";
      this.lastAux=0;
      // A session change or a momentary host outage is not a reason to kill
      // the MCU output follower: it re-reads the current session on its own.
      // Only an authoritative snapshot with another selected device stops it.
      if(snap)h.logs.switchSession(d?.session_id,d?.device_id);
    }
    if(!d?.online)this.log=undefined;
    if(d&&snap&&!this.polling&&(!this.lastAux||Date.now()-this.lastAux>=800)) void this.aux(d);
    const layout=d?this.layout():{groups:[],links:{}};
    this.updateCatalog(d);
    const annotations=this.annotationContext();
    const rows=h.rows().map(v=>({annotation:annotations.annotationAvailable?h.annotationSummary(v.key):null,key:v.key,name:v.name,file:v.file,line:v.line,type:v.type_name,
      writable:v.writable,period:v.period,temporary:v.temporary,persistent:v.persistent,plot:v.plot,groups:layout.links[v.key]||[],
      value:h.latest[v.key]??null,version:d.writes?.[v.key]?.version||0,mcpAllowed:snap?.mcp_allowed?.[d.device_id]?.[d.active_index]?.[v.key]===true}));
    const log=this.log;
    const sites=(log?.sites||[]).map(x=>{
      const key=x.key||(x.file_key==null?null:x.file_key+":"+x.line);
      const grouped=!!(log.group_sites?.includes(x.id)||log.merged?.sites?.[x.id]?.sources?.some(v=>v.kind==="group"));
      const temp=log.temporary.includes(x.id);
      return {id:x.id,key,file:x.source,line:x.line,name:x.format,grouped,temp,listening:temp,
        groups:(log.groups||[]).filter(group=>(group.log_sites||[]).includes(key))
          .map(group=>({id:group.id,name:group.name,enabled:group.enabled!==false}))};
    });
    const lenses=JSON.stringify([scope,
      rows.filter(v=>v.temporary!=null||v.persistent!=null).map(v=>[v.key,v.persistent!=null,v.temporary!=null]),
      sites.map(s=>[s.id,s.file,s.line,s.temp,s.grouped])]);
    if(this.lenses!==lenses){this.lenses=lenses;this.onLenses?.();}
    if(!this.visible&&!requestingView)return;
    const state={scope,mcp:h.mcp?.summary(),...annotations,revision:snap?.revision,edge:d?.edge_revision,connected:!!snap,connecting:h.connecting,
      device:d?.name,online:!!d?.online,bound:!!d?.active_index,slots:d?.slots,minimum:d?.min_period||20,
      protocol:d?.protocol,flash:!!d?.param_flash,plans:plans.names,active:plans.active,groups:layout.groups,rows,server:layout.server,groupsRevision:plans.groups_revision,
      catalog:this.catalog.map(plan=>({name:plan.name,error:plan.error,
        checked:this.selection.checked.has(plan.id||plan.name),
        groups:plan.groups.map(g=>({id:g.id,name:g.name,sites:g.log_sites||[],enabled:g.enabled!==false})),
        members:plansModel.members(plan.groups).map(m=>({...m,name:h.byKey?.get(m.key)?.name||m.key,
          displayName:annotations.annotationAvailable?h.annotationSummary(m.key)?.display_name:null}))})),
      unmatched:plans.unmatched,
      ...this.auxiliary,status:api.status(snap,d,h.health),
      recovery:d&&h.recovery?.device===d.device_id?h.recovery:undefined,
      sites,temporaryLog:log?.temporary_rules,visibleGroups:layout.groups.filter(g=>g.enabled!==false).map(g=>g.id),
      logGroups:log?.groups||[],merged:log?.merged,rules:log?.rules,groupSites:log?.group_sites,logError:this.logError||log?.error||(log&&!log.supported?"当前固件未开启 LOG":""),
    };
    for(const v of [this.side,this.panel])if(v&&(v.visible||v===requestingView))v.webview.postMessage({state});
    if(this.monitor && (this.monitor.visible||this.monitor===requestingView)){
      const {scope,device,online,bound,minimum,flash,catalog,revision,edge,groupsRevision,groups,visibleGroups,active,server,
        sites,groupSites,logGroups,logError,merged,rules,temporaryLog}=state;
      this.monitor.webview.postMessage({state:{scope,device,online,bound,minimum,flash,catalog,revision,edge,groupsRevision,
        groups,visibleGroups,active,server,sites,groupSites,logGroups,logError,merged,rules,temporaryLog,
        rows:rows.filter(row=>row.temporary!=null||row.persistent!=null)}});
    }
  }

  async act(m) {
    const h=this.host,d=h.selected(),a=m.action;
    if(a==="monitor")return vscode.commands.executeCommand("smartcar.watch.focus");
    if(a==="manage")return this.manage();
    const commands=["connect","portMenu","select","import","bindIndex","logShow","logFilter","logSelect","logImport","open","joinEdge"];
    if(["mcpStart","mcpStop","mcpConfigure","mcpCopy"].includes(a))return command(a);
    if(a==="add"){
      if(m.scope!==this.scope)throw new Error("设备、固件或方案已切换");
      return command("add");
    }
    if(commands.includes(a))return command(a);
    if(m.scope!==this.scope)throw new Error("设备、固件或方案已切换");
    if(a==="annotationOpen")return this.openAnnotation(m.target);
    if(a==="annotationRefresh")return h.refreshAnnotations();
    if(a==="reconnect"&&d)return h.reconnect(d);
    if(a==="device")return h.deviceAction();
    if(!d?.online)throw new Error("连接设备后再操作");
    if(m.groupsRevision!==h.schemeOptions().groups_revision||m.revision!==h.snapshot.revision||m.edge!==d.edge_revision)throw api.failure(409,"网关配置已变化");
    if(a==="flashRemove"){
      const list=plansModel.bootList(this.auxiliary?.ledger,d);
      const entry=list?.entries.find(e=>e.var_key===m.key && e.raw_hex===m.expected);
      const v=h.index?.variables.find(v=>v.key===m.key);
      if(!entry||list.can_remove!==true||!v?.writable||v.address!==entry.address||
        v.size!==entry.size||v.type_name!==entry.type_name||h.index.digest!==d.active_index)
        throw new Error("启动覆盖项已变化，请刷新");
      const captured=h.snapshot;
      if(await vscode.window.showWarningMessage("从 "+d.name+" 的 MCU 启动覆盖列表移除 "+v.name+"？当前 RAM 不变。",{modal:true},"移除")!=="移除")return;
      if(stamp(d)!==stamp(h.selected()))throw new Error("设备已切换");
      const control_id=(await h.change("control",{},captured)).control_id;
      if(!control_id)throw new Error("未取得调参权限");
      try{
        if(stamp(d)!==stamp(h.selected())||!h.selected().online)throw new Error("设备已切换");
        const result=await h.change("flash_remove",{control_id,key:v.key,index:d.active_index,
          build_id:d.build_id,expected_hex:entry.raw_hex});
        const fresh=plansModel.bootList(await this.request("flash?"+new URLSearchParams({device_id:d.device_id})),d);
        if(stamp(d)!==stamp(h.selected())||result.state!=="removed"||!fresh||
           fresh.entries.some(e=>e.address===entry.address))throw new Error("车端移除尚未核实，请刷新");
        vscode.window.setStatusBarMessage("已从 MCU 启动覆盖列表移除 "+v.name,3500);
      }finally{
        this.lastAux=0;
        if(stamp(d)===stamp(h.selected()))await h.change("release",{control_id}).catch(()=>{});
      }
      return;
    }
    if(a==="flashWatch"){
      if(!(this.auxiliary?.bootList?.entries||this.auxiliary?.ledger?.records)?.some(r=>(r.var_key||r.key)===m.key) ||
         h.index?.digest!==d.active_index || !h.index?.variables?.some(v=>v.key===m.key&&v.readable))
        throw new Error("Flash 变量与当前索引不匹配");
      await h.changeWatch(m.key,Math.max(d.min_period||1,20),true);
      return this.focus(m.key);
    }
    if(a==="togglePlan"||a==="saveMember")return this.planAction(m);
    if(["savePlan","createPlan","copyPlan","renamePlan","importPlan","exportPlan","load","deletePlan"].includes(a))return this.plan(m);
    if(["group","deleteGroup","groupSettings"].includes(a))return this.group(m);
    if(a==="source"){
      const site=this.log?.sites.find(x=>x.id===m.key);
      if(!site) throw new Error("调用点已失效");
      const suffix=site.source.replaceAll("\\","/").toLowerCase();
      const files=(await vscode.workspace.findFiles("**/*.{c,h}")).filter(uri=>
        uri.fsPath.replaceAll("\\","/").toLowerCase().endsWith("/"+suffix));
      const file=files.length===1?files[0]:(await vscode.window.showQuickPick(files.map(uri=>({label:uri.fsPath,uri}))))?.uri;
      if(!files.length)throw new Error("在当前工作区找不到 "+site.source);
      if(file){
        const at=new vscode.Position(site.line-1,0);
        await vscode.window.showTextDocument(file,{selection:new vscode.Range(at,at)});
      }
      return;
    }
    if(a==="logToggle")return this.logToggle(m.key,Boolean(m.listening));
    if(a==="otherMembership")return this.planAction(m);
    if(a==="membership"||a==="logMembership")return this.editMembership(m);
    if(a==="logSaveGroup")return this.logSaveGroup(m);
    if(a==="logTempSettings")return this.logTempSettings(m);
    if(a==="logSelectAll")return this.logSetAll(true);
    if(a==="logClearAll")return this.logSetAll(false);
    if(a==="log"){
      const view=await h.logs.read(d.device_id);
      if(view.session_id!==d.session_id||view.active_scheme!==this.log?.active_scheme||!view.sites.some(x=>x.id===m.key))
        throw new Error("LOG 目录或方案已切换");
      this.log=await h.logs.toggle(view,m.key,m.enabled);
      this.update();
      return;
    }
    const row=h.rows().find(v=>v.key===m.key);
    if(!row)throw new Error("监看已移除，请重新选择");
    if(a==="mcpPermission"){
      if(!vscode.workspace.isTrusted || !row.writable || !d.active_index || typeof m.allowed!=="boolean")
        throw new Error("请在受信任工作区连接设备并选择可写变量");
      return h.change("mcp_permission",{index:d.active_index,key:row.key,allowed:m.allowed});
    }
    if(a==="write")return h.write(row,m);
    if(a==="period"||a==="remove"){
      if(a==="remove"){
        if(row.temporary==null)throw new Error("请在右上角取消勾选分组");
        return h.removeTemporary(row.key);
      }
      const period=Number(m.period);
      if(!Number.isInteger(period)||period<(d.min_period||1)||period>65535)throw new Error("周期超出设备范围");
      if(!m.named&&m.group==="temp"){
        if(row.temporary==null)throw new Error("临时监看已移除");
        return h.changeWatch(row.key,period,true);
      }
      if(!m.named&&m.group==="plot")return h.change("plot",{key:row.key,period});
      return this.membership(row,m.group,period);
    }
    throw new Error("未知操作");
  }
}
module.exports={Dashboard};
