// Session counters describe the recorder. Historical totals come from the
// gateway's merged gap ranges, including samples inferred from sequence numbers.
const GAP_EXPLANATION = "采样缺口合并了录制端记录和按设备序号推断的缺口。缺样数只统计能确定的样本。";
const GAP_REASONS = new Map([
  ["sequence_gap", "设备序号不连续"], ["queue_full", "录制队列已满"],
  ["event_queue_full", "事件队列已满"], ["quota_exhausted", "录制配额用尽"],
  ["disk_low", "磁盘空间不足"], ["disk_full", "磁盘已满"],
  ["write_failed", "分片写入失败"], ["gap", "未标注原因"],
]);

export function summarizeGapReasons(data) {
  const gaps = Array.isArray(data.gaps) ? data.gaps : [];
  const counts = new Map();
  let multiple = false;
  for (const gap of gaps) {
    const raw = Array.isArray(gap.reasons) && gap.reasons.length ? gap.reasons :
      String(gap.reason || (gap.source === "inferred" ? "sequence_gap" : "gap")).split("+");
    // A single merged range can carry more than one event reason.
    const labels = new Set(raw.map(name => GAP_REASONS.get(name) || String(name)));
    if (labels.size > 1) multiple = true;
    for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1);
  }
  if (!counts.size) return "";
  const reasons = [...counts].sort((a,b) => b[1] - a[1])
    .map(([reason, count]) => reason + " " + count + " 段").join(" · ");
  const notes = [data.gaps_truncated && "仅汇总返回的前 " + gaps.length + " 段",
    multiple && "同一段可有多个原因"].filter(Boolean);
  return reasons + (notes.length ? "（" + notes.join("，") + "）" : "");
}

export function historyTotals(data) {
  // Never derive full counts from the paginated/downsampled lists.
  return {
    samples: data.raw_total ?? data.samples?.count ?? null,
    gaps: data.gap_count ?? data.gaps?.count ?? null,
    missing: data.missing_samples ?? data.gaps?.missing_samples ?? null,
  };
}

// A jump in the sequence of displayed points is expected after downsampling.
// Break the line only around an attributed gap completely inside this interval.
export function crossesSampleGap(previous, current, gaps = []) {
  const key = current.var_key;
  if (!key || key !== previous.var_key || previous.session_id !== current.session_id) return false;
  const hasTimes = Number.isFinite(previous.source_us) && Number.isFinite(current.source_us);
  const [first, last] = hasTimes && previous.source_us > current.source_us
    ? [current, previous] : [previous, current];
  const sequence = n => Number.isInteger(n) && n >= 0 && n <= 0xffffffff;
  return gaps.some(gap => {
    if (gap.var_key !== key || (gap.session_id && first.session_id && gap.session_id !== first.session_id)) return false;
    if (hasTimes && Number.isFinite(gap.from_us) && Number.isFinite(gap.to_us)) {
      if (gap.from_us === gap.to_us) return first.source_us < gap.from_us && gap.to_us < last.source_us;
      return gap.from_us < gap.to_us && first.source_us <= gap.from_us && gap.to_us <= last.source_us;
    }
    if (![first.seq, last.seq, gap.from_seq, gap.to_seq].every(sequence)) return false;
    // Subtract modulo 2^32. Reject reversed or ambiguous ranges and resets.
    const span = (last.seq - first.seq) >>> 0;
    const start = (gap.from_seq - first.seq) >>> 0, end = (gap.to_seq - first.seq) >>> 0;
    return span < 0x80000000 && start > 0 && start <= end && end < span;
  });
}

// File operations stay bound to the recording session and device which
// produced the view. Ignore stale list and detail responses independently.
export function createHistoryBrowser({
  $, api, button, element, run, device, state, scope, pairedToken, palette,
  readTab, saveTab, when, display, refreshPage, showPage, notice,
}) {
  let requestNo = 0, detailNo = 0;
  const historyViews = ["detail","segments","samples","events","params","stats"];
  const positionKey=()=> "record-view."+device()?.device_id;
  function recordPosition(){
    const saved=readTab(positionKey())||{};
    const number=n=>Number.isSafeInteger(n)&&n>0?n:1;
    return {sid:typeof saved.sid==="string" ? saved.sid : "",route:historyViews.includes(saved.route)?saved.route:"segments",
      list:number(saved.list),detail:number(saved.detail)};
  }
  function rememberRecord(values){
    if(device()) saveTab(positionKey(),{...recordPosition(),...values});
  }
  function highlightSession(){
    const {sid}=recordPosition();
    for(const b of $("history-list").querySelectorAll("[data-session]"))
      b.setAttribute("aria-current",String(sid===b.dataset.session));
  }
  function pager(data,load){
    const bar=element("div","row pager");
    bar.append(button("上一页",()=>load(data.page-1),data.page<=1),element("small","","第 "+data.page+" 页 · 共 "+data.total+" 项"),
      button("下一页",()=>load(data.page+1),!data.has_more));
    return bar;
  }
  function storageSize(n){
    if(!Number.isFinite(n))return "—";
    const i=Math.min(4,Math.floor(Math.log2(Math.max(n,1))/10));
    return (n/1024**i).toFixed(i?2:0)+" "+["B","KiB","MiB","GiB","TiB"][i];
  }
  let storageScope="", libraryOwner="";
  function downloadFile(d,name){
    const url="./api/v1/recordings/"+encodeURIComponent(name)+"?"+new URLSearchParams({device_id:d.device_id});
    const link=element("a","","下载 MCAP");
    link.href=url;
    link.download=name;
    if(pairedToken)link.onclick=e=>{
      e.preventDefault();
      run(async()=>{
        const res=await fetch(url,{headers:{Authorization:"Bearer "+pairedToken}});
        if(!res.ok)throw Error("下载失败");
        saveFile(await res.blob(),name);
      });
    };
    return link;
  }
  function saveFile(blob,name){
    const link=document.createElement("a");
    link.href=URL.createObjectURL(blob);
    link.download=name;
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
  }
  function libraryControls(target,d,info,id){
    libraryOwner=info.owner||"";
    const tools=element("div","row");
    tools.append(button("扫描录制目录",async()=>{
      if(id!==requestNo)return;
      await loadHistory(1);
    }));
    if(info.unindexed){
      tools.append(element("span","","当前设备 "+info.current+" · 其他设备 "+info.other+" · 未索引 "+info.unindexed.length));
    }else tools.append(element("small","muted","更新网关后可扫描并恢复索引"));
    target.append(tools);
    for(const file of info.unindexed||[]){
      const row=element("div","file-line");
      row.append(element("strong","",file.name),element("small","",storageSize(file.size_bytes)));
      if(!file.active)row.append(downloadFile(d,file.name));
      row.append(button(file.active?"正在录制":"恢复索引",async()=>{
        if(id!==requestNo||!confirm("从 "+file.name+" 恢复变量样本索引？原文件不变，LOG 和参数事件无法从 MCAP 恢复。"))return;
        const result=await api("history/recover",{method:"POST",body:{
          device_id:d.device_id,session_id:d.session_id,name:file.name,size_bytes:file.size_bytes,mtime:file.mtime}});
        if(id!==requestNo)return;
        rememberRecord({sid:result.session_id,list:1,route:"segments",detail:1});
        refreshPage();
        notice("已恢复 "+result.samples+" 个样本");
      },file.active));
      target.append(row);
    }
    const box=element("details",""), title=element("summary","","固件变量索引");
    box.append(title,element("small","muted","仅管理索引 JSON。删除不会擦除 MCU 固件、录制或方案。"));
    target.append(box);
    box.ontoggle=()=>run(async()=>{
      if(!box.open||box.dataset.loaded)return;
      const route="history/firmware?"+new URLSearchParams({device_id:d.device_id});
      const rows=await api(route);
      if(id!==requestNo||box.dataset.loaded)return;
      box.dataset.loaded="1";
      title.textContent="固件变量索引 · "+rows.length+" 份";
      for(const r of rows){
        const row=element("div","file-line"), active=r.active||d.active_index===r.digest;
        const label=active?"使用中":"非当前";
        row.append(element("strong",active?"":"muted",label+" · "+r.build_id),
          element("small","muted",r.source+" · "+r.digest.slice(0,12)));
        const read=()=>api(route+"&digest="+encodeURIComponent(r.digest));
        row.append(button("查看",async()=>{
          const index=await read();
          const detail=element("pre","history-data",JSON.stringify({build_id:r.build_id,digest:r.digest,
            artifact:r.artifact,变量数:index.variables?.length,变量示例:index.variables?.slice(0,5)},null,2));
          row.querySelector("pre")?.remove();
          row.append(detail);
        }),button("下载 JSON",async()=>saveFile(new Blob([JSON.stringify(await read())],
          {type:"application/json"}),r.digest+".json")),button("删除索引",async()=>{
          if(id!==requestNo||!confirm("从 "+d.name+" 永久删除固件 "+r.build_id+" 的变量索引？再次使用时需要重新导入。"))return;
          await api("history/remove-index",{method:"POST",body:{device_id:d.device_id,session_id:d.session_id,digest:r.digest}});
          row.remove();
          title.textContent="固件变量索引 · "+box.querySelectorAll(".file-line").length+" 份";
        },active));
        box.append(row);
      }
    });
  }
  async function loadStorage(d,id){
    const target=$("storage-info"),params=new URLSearchParams({device_id:d.device_id});
    target.textContent="正在读取录制存储…";
    storageScope="";
    try{
      const info=await api("history/storage?"+params);
      if(id!==requestNo)return;
      const meter=element("progress","");
      meter.max=info.total;meter.value=info.total-info.free;
      meter.setAttribute("aria-label","录制磁盘已用空间");
      target.replaceChildren(element("strong","","录制目录 · "+info.count+" 个分片 · "+storageSize(info.used)),
        meter,element("small","muted","磁盘剩余 "+storageSize(info.free)+" / "+storageSize(info.total)+
        " · 最低保留 "+storageSize(info.minimum)+" · 单次录制软上限 "+storageSize(info.quota)));
      libraryControls(target,d,info,id);
      storageScope=scope();
      for(const b of $("session-files").querySelectorAll(".delete-segment"))b.disabled=false;
    }catch{
      try{
        let used=0,count=0;
        for(let n=1;;n++){
          params.set("page",n);params.set("page_size",100);
          const result=await api("history/segments?"+params);
          if(id!==requestNo)return;
          for(const seg of result.segments)if(!seg.missing){used+=seg.size_bytes||0;count++;}
          if(!result.has_more||!result.segments.length)break;
        }
        target.textContent="当前设备 · "+count+" 个分片 · "+storageSize(used)+" · 磁盘余量与删除功能需新版网关";
      }catch(e){if(id===requestNo)target.textContent="暂时无法读取录制空间 · "+e.message;}
    }
  }
  async function deleteSegment(d,seg,id){
    if(id!==detailNo||storageScope!==scope()||d.session_id!==device()?.session_id)return;
    if(!confirm("永久删除 "+d.name+" 上的分片？\n"+seg.name+" · "+storageSize(seg.size_bytes)+" · 录制设备 "+seg.device_id+" · 固件 "+seg.build_id+
      "\n最后一个分片删除后，对应录制历史也会移除。"))return;
    const confirmedScope = scope();
    const result=await api("history/remove-segment",{method:"POST",body:{
      recorded_device:seg.device_id,device_id:d.device_id,session_id:d.session_id,name:seg.name,size_bytes:seg.size_bytes}});
    if (confirmedScope !== scope() || id !== detailNo) return;
    if(result.deleted!==seg.name)throw Error("未确认删除，请刷新核对");
    rememberRecord(result.session_removed?{sid:"",detail:1}:{detail:1});
    refreshPage();
    notice("已删除分片 · "+storageSize(result.bytes));
  }

  async function loadHistory(n=1){
    const id=++requestNo, list=$("history-list"), d=device();
    rememberRecord({list:n});
    $("storage-info").replaceChildren();
    libraryOwner="";
    const storageTask=d&&loadStorage(d,id);
    list.textContent=d?"正在读取…":"请选择设备";
    if(!d)return;
    try {
      const data=await api("history/sessions?"+new URLSearchParams({scope:"library",device_id:d.device_id,page:n,page_size:10,order:"desc"}));
      await storageTask;
      if(id!==requestNo)return;
      if(!data.sessions.length && n>1)return loadHistory(1);
      list.textContent=data.sessions.length?"":"暂无录制";
      for (const r of data.sessions){
        const b=button(when(r.started_at)+" · "+(r.active?"录制中":r.incomplete?"未完成":r.status==="completed"?"已完成":r.status),()=>openHistory(r.session_id));
        const other=libraryOwner&&libraryOwner!==r.device_id, old=r.build_id!==d.build_id;
        b.className="session-button"+(other||old?" past-recording":"");
        b.append(element("small","",[other?"其他设备":libraryOwner?"当前设备":"设备",r.device_id,
          old?"非当前固件":"当前固件",r.build_id].join(" · ")));
        b.dataset.session=r.session_id;
        b.append(element("small","",display(r.duration_ms)+" ms · "+display(r.samples)+" 样本 · 录制端缺口 "+display(r.gaps)));
        list.append(b);
      }
      highlightSession();
      if(data.has_more||n>1)list.append(pager(data,loadHistory));
    } catch(e){if(id===requestNo) list.textContent=e.message;}
  }
  function historyTable(target,headers,rows){
    const wrap=element("div","history-table"), table=element("table");
    const head=table.createTHead().insertRow();
    for(const label of headers)head.append(element("th","",label));
    const body=table.createTBody();
    for(const values of rows){
      const tr=body.insertRow();
      for(const v of values){
        const td=tr.insertCell();
        td.textContent=v!=null&&typeof v==="object"?JSON.stringify(v):display(v);
      }
    }
    wrap.append(table);
    target.append(wrap);
  }

  function rawJson(target, title, data) {
    const details = element("details", "archive-options");
    details.append(element("summary", "", title));
    details.addEventListener("toggle", () => {
      if (details.open && !details.querySelector("pre")) {
        details.append(element("pre", "history-data", JSON.stringify(data,null,2)));
      }
    });
    target.append(details);
  }

  function renderTotals(target, data) {
    const total = historyTotals(data);
    const summary = element("div", "row file-exports sampling-totals");
    summary.append(element("strong", "", "样本合计 " + display(total.samples)),
      element("strong", total.gaps > 0 ? "warning" : "", "采样缺口 " + display(total.gaps) + " 段"),
      element("strong", total.missing > 0 ? "warning" : "", "缺样数 " + display(total.missing)));
    target.append(summary, element("p", "muted", GAP_EXPLANATION));
    const flags = [data.downsampled && "曲线已降采样，合计按原始样本计算", data.time_estimated && "时间为估算值",
      data.incomplete && "录制未完成", data.corrupt && "分片损坏"].filter(Boolean);
    if (flags.length) target.append(element("p", data.corrupt || data.incomplete ? "warning" : "muted", flags.join(" · ")));
  }

  function renderStatistics(target, stats) {
    const vars = Object.entries(stats.variables || {});
    target.append(element("h3", "history-subheading", "本次采样变量 · " + vars.length + " 个"));
    renderTotals(target, stats);
    const counters = [];
    if (stats.samples?.recorded != null) counters.push("录制端记录 " + stats.samples.recorded + " 个样本");
    if (stats.samples?.dropped != null) counters.push("录制端丢弃 " + stats.samples.dropped);
    if (counters.length) target.append(element("p", "muted", counters.join(" · ")));
    if (vars.length) {
      const fmt = x => Number.isFinite(x) ? Number(x.toPrecision(7)) : x;
      const files = vars.some(([,v]) => /\.(?:c|h|cpp|cc)$/i.test(v.unit || ""));
      historyTable(target, ["变量","样本数","采样缺口（段）","缺样数","最小值","最大值","平均值",files?"来源 / 单位":"单位"],
        vars.map(([key,v]) => [v.name || v.var_key || key, v.raw_samples ?? v.samples, v.gap_count, v.missing_samples,
          fmt(v.min), fmt(v.max), fmt(v.mean), v.unit || "—"]));
      if (vars.reduce((sum,[,v]) => sum + (v.gap_count ?? 0), 0) < stats.gaps?.count) {
        target.append(element("p", "muted", "合计还包含未归入上表变量的缺口。"));
      }
    } else {
      target.append(element("p", "muted", "没有可用的变量统计。"));
    }
    rawJson(target, "查看原始统计 JSON", stats);
  }

  async function renderParameters(target,data,sid,d,id){
    const changes=data.changes||data.params||[];
    target.append(element("h3","history-subheading","调参记录 · "+(data.total??changes.length)+" 条"));
    if(!changes.length){
      target.append(element("p","muted",data.total?"这一页没有变更记录。":"录制期间没有记录到参数写入。这里按时间显示调参操作，Flash 保存值请到「Flash 保存记录」查看。"));
    }else{
      const status={verified:"读回已验证",unknown:"结果未知",failed:"写入失败",pending:"等待确认"};
      historyTable(target,["时间","变量","原值","请求值","读回","最终值","结果","操作者"],
        changes.map(c=>[when(c.ts_ms),c.name||c.var_key,c.before,c.requested,c.readback,c.after,
          Object.hasOwn(status,c.result)?status[c.result]:c.result,c.actor]));
    }
    const links=element("div","row");
    links.append(button("查看本次曲线",()=>openHistory(sid,"samples")),button("打开 Flash 保存记录",()=>showPage("flash")));
    target.append(links);
    try{
      const stats=await api("history/stats?"+new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id}));
      if(detailNo!==id)return;
      renderStatistics(target, stats);
    }catch(e){
      if(detailNo===id)target.append(element("p","muted","采样统计暂时不可用 · "+e.message));
    }
  }

  async function exportSession(sid,d,id){
    const query=new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id});
    const report={session_id:sid,device_id:d.device_id};
    for(const route of ["stats","segments","params","events"]){
      const pages=report[route]=[];
      for(let n=1;;n++){
        if(id!==detailNo)return;
        if(n>1000)throw Error("记录过多，请使用 PC 归档脚本。");
        const result=await api("history/"+route+"?"+query+(route==="stats"?"":"&page="+n+"&page_size=100"));
        pages.push(result);
        if(!result.has_more)break;
      }
    }
    if(id!==detailNo)return;
    const link=element("a","");
    link.download="session-"+sid+".json";
    link.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
    link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),30000);
  }

  async function openHistory(sid,route="segments",n=1){
    const id=++detailNo, target=$("session-files"), d=device();
    rememberRecord({sid,route,detail:n});
    highlightSession();
    const tabs=element("div","row pager history-tabs");
    for(const [value,label] of Object.entries({detail:"详情",segments:"文件",samples:"曲线",events:"事件与 LOG",params:"参数变更",stats:"统计"}))
      tabs.append(button(label,()=>openHistory(sid,value),route===value));
    const loading=element("p","muted","正在读取…");
    target.replaceChildren(element("small","",sid),tabs,loading);
    const query=new URLSearchParams({scope:"library",session_id:sid,device_id:d.device_id});
    if(route!=="stats"){query.set("page",n); query.set("page_size",route==="samples"?1000:10);}
    if(route==="samples")query.set("max_points",300);
    try{
      const data=route==="detail" ? await api("history/sessions/"+encodeURIComponent(sid)+"?"+new URLSearchParams({device_id:d.device_id})) :
        await api("history/"+route+"?"+query);
      if(id!==detailNo)return;
      loading.remove();
      if(route==="detail"){
        const item=data.session||data;
        target.append(element("p","",when(item.started_at)+" → "+(item.active?"录制中":when(item.stopped_at))),
          element("p","",[item.status,item.incomplete&&"未完成",item.corrupt&&"损坏",item.reason].filter(Boolean).join(" · ")),
          element("p","","样本 "+display(item.samples)+" · 录制端丢弃 "+display(item.dropped)+" · 录制端缺口 "+display(item.gaps)),
          element("p","muted","录制端计数不含按设备序号推断的缺口。请在「统计」查看合并后的采样缺口和缺样数。"),
          element("small","","固件 "+display(item.build_id)+" · 索引 "+display(item.index_digest)));
      }else if(route==="segments"){
        const exports=element("div","row file-exports");
        exports.append(button("下载统计、事件与参数 JSON",()=>exportSession(sid,d,id)));
        if(d.source==="remote"){
          const help=element("details","archive-options");
          help.append(element("summary","","归档车端网关 MCAP"));
          const endpoint=/^[a-z0-9.-]+:\d+$/i.test(d.name||"")?"https://"+d.name:"https://<Edge地址>:8765";
          const command="python tools/sync_history_to_pc.py --edge "+endpoint+" --ca _local/pki/ca.crt --dest ./smartcar-archive --verify";
          help.append(element("small","","PC 全量归档 · 需直连 Edge，按需追加 --token-file 指向本机授权文件"),
            element("pre","history-data",command),button("复制归档命令",async()=>{await navigator.clipboard.writeText(command);notice("已复制全量归档命令");}));
          exports.append(help);
        }
        target.append(exports);
        for(const seg of data.segments){
          const row=element("div","file-line"), name=seg.name;
          row.append(element("strong","",name),element("small","",storageSize(seg.size_bytes)+" · "+
            (seg.corrupt?"损坏":seg.missing?"缺失":seg.complete?"完整":"未完成")));
          if(!seg.missing && !seg.active && !(state.snapshot.recording?.active&&state.snapshot.recording.session_id===sid)){
            row.append(downloadFile(d,name));
          }
          if(!seg.missing && seg.indexed!==false && !(state.snapshot.recording?.active&&state.snapshot.recording.session_id===sid)){
            const remove=button("删除分片",()=>deleteSegment(d,seg,id),storageScope!==scope());
            remove.className="delete-segment danger-text";
            row.append(remove);
          }
          target.append(row);
        }
        if(!data.segments.length)target.append(element("p","muted","当前没有可用的分段文件。"));
      } else if(route==="samples"){
        renderTotals(target, data);
        const reasons = summarizeGapReasons(data);
        if (reasons) target.append(element("p", "muted history-reasons", reasons));
        const summaries = new Map((data.series || []).map(item => [item.var_key, item]));
        const gapsByVariable = new Map();
        for (const gap of data.gaps || []) {
          if (!gap.var_key) continue;
          if (!gapsByVariable.has(gap.var_key)) gapsByVariable.set(gap.var_key, []);
          gapsByVariable.get(gap.var_key).push(gap);
        }
        const series=new Map();
        for (const point of data.samples||[]) if(Number.isFinite(point.value)){
          if(!series.has(point.var_key))series.set(point.var_key,[]);
          series.get(point.var_key).push(point);
        }
        for(const [key,points] of series){
          const canvas=element("canvas","history-chart"); canvas.width=800; canvas.height=140;
          canvas.setAttribute("role", "img");
          canvas.setAttribute("aria-label", (points[0].name || key) + " 历史采样曲线");
          const ctx=canvas.getContext("2d"), values=points.map(x=>x.value);
          const lo=Math.min(...values),hi=Math.max(...values);
          const times=points.map((p,i)=>p.source_us??(p.time_ms!=null?p.time_ms*1000:i));
          const first=Math.min(...times),span=Math.max(...times)-first;
          const gaps = gapsByVariable.get(key) || [];
          ctx.lineWidth=2;ctx.strokeStyle=ctx.fillStyle=palette[0];ctx.beginPath();
          points.forEach((p,i)=>{
            const x=6+788*(times[i]-first)/(span||1),y=hi===lo?70:134-128*(p.value-lo)/(hi-lo);
            const previous = points[i-1];
            if (!previous || p.segment !== previous.segment || p.session_id !== previous.session_id ||
                (!data.downsampled && p.seq > previous.seq + 1) ||
                (gaps.length && crossesSampleGap(previous, p, gaps))) ctx.moveTo(x,y);
            else ctx.lineTo(x,y);
            ctx.fillRect(x-2,y-2,4,4);
          });
          ctx.stroke();
          const stats = summaries.get(key);
          const counts = stats ? " · 采样缺口 " + display(stats.gap_count) + " 段 · 缺样数 " + display(stats.missing_samples) : "";
          target.append(element("strong","", (points[0].name||key)+" · "+lo+" 至 "+hi+counts),canvas);
        }
        if(!series.size)target.append(element("p","muted","本页没有可绘制的数值样本。"));
        rawJson(target, "查看本页原始曲线 JSON", data);
      } else if (route === "stats") {
        renderStatistics(target, data);
      } else if(route==="params"){
        await renderParameters(target,data,sid,d,id);
      } else {
        const rows=data[route]||[];
        if(!rows.length)target.append(element("p","muted","本次录制未记录事件。"));
        for(const row of rows)target.append(element("pre","history-data",JSON.stringify(row,null,2)));
      }
      if(id===detailNo&&data.page&&(data.has_more||data.page>1))target.append(pager(data,i=>openHistory(sid,route,i)));
    }catch(e){
      if(id!==detailNo)return;
      loading.remove();
      target.append(element("p","error",e.status===404?"未找到这次录制，请从左侧重新选择会话。":e.message));
    }
  }

  function reset() {
    ++requestNo;
    ++detailNo;
    storageScope = "";
    $("history-list").replaceChildren();
    $("session-files").textContent = "选择录制会话查看分段和曲线。";
  }

  function restore() {
    const position = recordPosition();
    run(() => loadHistory(position.list));
    if (position.sid && device()) run(() => openHistory(position.sid, position.route, position.detail));
  }
  return {reset, restore, openHistory, reload: () => run(() => loadHistory(recordPosition().list))};
}
