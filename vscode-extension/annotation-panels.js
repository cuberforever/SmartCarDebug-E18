"use strict";

const vscode = require("vscode");
const {annotationOwner} = require("./gateway-annotations");

// One draft per session, firmware, index and variable. It outlives individual
// editor tabs but is independent of live Watch and log repaints.
class AnnotationPanels {
  constructor(host, setup, update) {
    this.host = host;
    this.setup = setup;
    this.update = update;
    this.annotationPanels = new Map();
    this.annotationDrafts = new Map();
  }

  dispose() {
    for (const {panel} of this.annotationPanels.values()) panel.dispose();
    this.annotationPanels.clear();
    this.annotationDrafts.clear();
  }

  annotationContext() {
    const h=this.host, d=h.selected(), context=h.annotationContext?.();
    const available=!!(h.annotationAvailable && context && d?.online &&
      (!d.build_id || context.build_id===d.build_id));
    return {annotationAvailable:available,annotationBuildId:context?.build_id,annotationIndexDigest:context?.index_digest,
      annotationAIAvailable:available && !!h.annotationAI?.available, annotationAIBusy:!!h.annotationAI?.busy};
  }

  draftKey(scope, varKey) {
    return JSON.stringify([annotationOwner(this.host),scope.build_id,scope.index_digest,varKey]);
  }

  hasDraft(scope, varKey) {
    return this.annotationDrafts.has(this.draftKey(scope, varKey));
  }

  refreshClean(scope) {
    for (const session of this.annotationPanels.values()) {
      const {target,key,panel} = session;
      if (session.closed || session.busy || session.owner !== annotationOwner(this.host) || this.annotationDrafts.has(key) ||
          target.build_id !== scope.build_id || target.index_digest !== scope.index_digest) continue;
      const record = this.host.annotationSummary(target.var_key);
      void panel.webview.postMessage({annotation:{action:"annotationUpdate",record}});
    }
  }

  annotationVariable(target, owner) {
    if (owner && owner !== annotationOwner(this.host))
      throw new Error("设备会话已切换，原标注页和草稿仍保留。请打开当前设备的标注页。");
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
    const key=this.draftKey(target,var_key);
    const existing=this.annotationPanels.get(key);
    if(existing)return existing.panel.reveal();
    const title="标注 · "+variable.name;
    const panel=vscode.window.createWebviewPanel("smartcar.annotation",title,vscode.ViewColumn.Beside,
      {retainContextWhenHidden:true});
    const session={key,title,panel,owner:annotationOwner(this.host),target:{build_id,index_digest,var_key},variable:{
      name:variable.name,file:variable.file,line:variable.line,type:variable.type_name}};
    this.annotationPanels.set(key,session);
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
      if(m.action==="ready")post({target,variable,ai:this.annotationContext().annotationAIAvailable && vscode.workspace.isTrusted});
      if(m.action==="annotationLoad" && this.annotationDrafts.has(key) &&
        !await confirm("重新加载将放弃 "+variable.name+" 的本地草稿。"))return post({cancelled:true});
      this.annotationVariable(target,session.owner);
      let record;
      if(m.action==="ready" || m.action==="annotationLoad"){
        record=await h.getAnnotation(target);
        if(m.action==="annotationLoad")setDraft(null);
      }else if(m.action==="annotationGenerate"){
        if (this.annotationDrafts.has(key) || m.expected_revision!==0)
          throw new Error("已有标注或未保存的草稿，已跳过。");
        await h.annotationAI.run("single",target);
        this.annotationVariable(target,session.owner);
        record=await h.getAnnotation(target);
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
          this.annotationVariable(target,session.owner);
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
}

module.exports = {AnnotationPanels};
