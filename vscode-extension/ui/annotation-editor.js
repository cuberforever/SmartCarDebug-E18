"use strict";

// Loaded only in annotation tabs. A live monitor never recreates form fields.
window.startSmartCarAnnotation = function({api, root, banner, el, box, hint, button}) {
  let busy = false;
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
  const generate=button("AI 生成",()=>request("annotationGenerate"),"secondary","确认发送内容后为此变量生成标注");
  generate.hidden=true;
  const reload=button("重新加载",()=>request("annotationLoad"),"link");
  const remove=button("删除标注",()=>request("annotationDelete"),"danger");
  const history=el("details","revisions"), list=box("revision-list");
  history.append(el("summary","","修订历史"),list);
  history.ontoggle=()=>{if(history.open && loaded && !busy)request("annotationRevisions");};
  const actions=box("tools annotation-actions",save,generate,reload,remove);
  form.append(grid,actions);
  root.replaceChildren(heading,info,meta,status,conflictBox,form,history);
  function controls(){
    grid.disabled=busy||!loaded;save.disabled=busy||!loaded||!dirty||conflict;
    reload.disabled=busy;remove.hidden=!record;remove.disabled=busy||conflict;
    generate.disabled=busy||!loaded||!!record||dirty||conflict;
    generate.title=record||dirty?"已有标注或草稿，AI 只补全空白":"确认发送内容后为此变量生成标注";
    generate.setAttribute("aria-description",generate.title);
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
      generate.hidden=a.ai!==true;
      heading.textContent=a.variable.name;
      info.textContent=[a.variable.type,(a.variable.file||"")+" · 行 "+(a.variable.line??"—"),
        "固件 "+a.target.build_id.slice(0,12)].filter(Boolean).join("  /  ");
      return;
    }
    if(a.action==="annotationUpdate" && (busy||dirty||conflict||!loaded||a.record?.revision===record?.revision))return;
    busy=false;
    if(a.copied){status.textContent="本地草稿已复制为 JSON。";controls();return;}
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
        record?(["ready","annotationLoad","annotationUpdate","annotationGenerate"].includes(a.action)?"已载入":"已保存")+" r"+expected:"填写后保存为人工标注";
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
};
