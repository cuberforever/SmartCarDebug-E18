// A session owner is a browser tab, not every client connected to this Host.
// Preserve ownership across reloads and check a fresh target before start/stop.
export function createRecordingControls({ui, workspace, devices, archive, display, role, currentScope, inArchive, refreshPage}) {
  const {$, element, notice, run} = ui;
  const {state, device, watchSession, accept, api, mutate} = workspace;
  let recordingBusy=false, lastRecording, recorderOffline=false, checkingRecorder=false;
  // A reload in the recording tab must not strand a live recording.
  const claimKey=scope=>"smartcar-record:"+JSON.stringify([state.snapshot.instance_id,scope,device()?.build_id,device()?.active_index]);
  // Private kiosks may disallow Web Storage. Recording ownership then lasts
  // only for this document, and the workbench remains usable without storage.
  const owners = new Map();
  const recordingClaims = {
    get(scope) {
      const key = claimKey(scope);
      if (owners.has(key)) return owners.get(key);
      try { return sessionStorage.getItem(key); } catch { return null; }
    },
    set(scope, id) {
      const key = claimKey(scope);
      owners.set(key, id);
      try { sessionStorage.setItem(key, id); } catch {}
    },
    delete(scope) {
      const key = claimKey(scope);
      owners.delete(key);
      try { sessionStorage.removeItem(key); } catch {}
    },
  };
  function updateRecording() {
    const d=device(), r=state.snapshot.recording, scope=currentScope();
    const owner=recordingClaims.get(watchSession());
    const mine=Boolean(owner && owner===r?.session_id);
    const origin=mine?"本页面":r?.origin==="auto"?"网关自动":r?.origin==="ai"||r?.origin==="mcp"?"AI":"其他客户端";
    const identity=JSON.stringify([scope,r?.active,r?.session_id]);
    if (lastRecording!==identity && inArchive() && lastRecording) archive.reload();
    lastRecording=identity;
    const recover=!!d && (role()==="edge"||d.source==="remote") && (recorderOffline||!d.online);
    const problem=!d?"请选择设备":role()!=="edge" && d.source!=="remote"?"Host 本机不支持录制，请连接车端网关":
      recorderOffline?"网关未响应，录制状态待确认":!d.online?"设备离线，录制状态待核对":!d.active_index||!d.build_id?"未绑定索引":typeof r?.active!=="boolean"?"录制状态未知":
      r.active && !mine?"请在启动本次录制的客户端停止":"";
    $("record").disabled=recordingBusy||(!recover&&Boolean(problem));
    $("record").textContent=recover?(recordingBusy?"核对中…":recorderOffline?"刷新状态":"重连并核对"):r?.active?(mine?"停止录制":origin+"录制中"):"开始录制";
    $("record").classList.toggle("recording",!!r?.active && !recover);
    $("record").title=problem||"录制当前采样变量";
    $("record-state").classList.toggle("local-only", Boolean(d && role() !== "edge" && d.source !== "remote" && !r?.active));
    $("record-state").value=recover?problem:r?.active?origin+"录制中 · "+display(r.samples)+" 样本":problem;
    $("record-help").textContent=problem|| (r.active?"本页面正在录制，点击顶部「停止录制」完成本次会话。":"在实时监看中添加变量后，点击顶部「开始录制」。");
    $("record-detail").hidden=!r?.session_id;
    $("record-detail").textContent=r?.active?"查看当前会话":"查看上次会话";
    $("record-error").textContent=[r?.reason,r?.history_error].filter(Boolean).join(" · ");
    const metrics=$("record-metrics");
    metrics.replaceChildren();
    if (r?.session_id) {
      metrics.append(element("strong","",recover?"上次快照 · 状态待核对":r.active?origin+"录制中":"最近一次录制"),element("small","",r.session_id));
      for(const [key,label] of Object.entries({samples:"样本",segments:"分段",dropped:"录制端丢弃",gaps:"录制端缺口",events:"事件与 LOG"}))
        metrics.append(element("span",["dropped","gaps"].includes(key)&&r[key]?"error":"",label+" "+display(r[key])));
      metrics.append(element("small","muted","录制端计数不含按设备序号推断的缺口。请在会话「统计」中核对采样缺口和缺样数。"));
      if(Number.isFinite(r.remaining_bytes))metrics.append(element("span","","剩余 "+(r.remaining_bytes/1048576).toFixed(1)+" MiB"));
    }
    $("archive-help").textContent=d?.source==="remote"?
      "可直接下载车端网关分片。LOG 保存在事件中，请另存事件 JSON。":
      "MCAP 保存变量样本，LOG 请在事件中查看或导出 JSON。";
  }
  $("record-detail").onclick=()=>run(()=>archive.openHistory(state.snapshot.recording.session_id,"detail"));
  // Edge state can change without changing the Host workspace revision.
  async function syncRecorder(){
    const before=state.snapshot,d=device();
    if(!d || (role()!=="edge" && d.source!=="remote") || document.hidden || recordingBusy || checkingRecorder)return;
    checkingRecorder=true;
    try {
      const snap=await api("workspace",{signal:AbortSignal.timeout(4500)});
      if(recordingBusy || before!==state.snapshot)return;
      recorderOffline=false;
      if(snap.instance_id!==before.instance_id || snap.selected!==before.selected || snap.revision!==before.revision ||
         JSON.stringify(snap.recording)!==JSON.stringify(before.recording) ||
         snap.devices.some(x=>x.device_id===d.device_id && (x.online!==d.online || x.session_id!==d.session_id || x.active_index!==d.active_index || x.edge_revision!==d.edge_revision)))accept(snap);
      else updateRecording();
    }catch{
      if(before===state.snapshot && !recordingBusy){recorderOffline=true; updateRecording();}
    }finally{checkingRecorder=false;}
  }
  setInterval(syncRecorder,2500);
  document.addEventListener("visibilitychange",syncRecorder);
  $("record").onclick=()=>run(async()=>{
    if (devices.busy) throw new Error("请等待索引绑定完成");
    const d=device(), scope=watchSession(), expected=state.snapshot.recording;
    if(!d)return;
    if(recorderOffline||!d.online){
      recordingBusy=true;
      updateRecording();
      try{
        const latest=await api("workspace",{signal:AbortSignal.timeout(5000)});
        const target=latest.devices.find(x=>x.device_id===latest.selected);
        if(target?.device_id!==d.device_id || latest.instance_id!==state.snapshot.instance_id || scope!==watchSession()){
          accept(latest);
          throw Error("设备发生变化，请核对后再操作");
        }
        accept(latest);
        if(!target.online && target.source===d.source && watchSession(target)===scope){
          await api("devices/"+encodeURIComponent(target.device_id)+"/reconnect",
            {method:"POST",body:{session_id:target.session_id},signal:AbortSignal.timeout(10000)});
          accept(await api("workspace",{signal:AbortSignal.timeout(5000)}));
        }
        const same=device()?.device_id===d.device_id && device()?.online;
        notice(!same?"尚未恢复连接，录制状态待确认":state.snapshot.recording?.active?"已恢复连接，请核对录制会话":"已恢复连接，当前没有活动录制",!same);
      }finally{recordingBusy=false;updateRecording();}
      return;
    }
    const started=expected.active;
    recordingBusy=true;
    updateRecording();
    try {
      for(let attempt=0;;attempt++){
        const snap=await api("workspace");
        const live=(await api("devices")).find(x=>x.device_id===snap.selected);
        const unit=snap.devices.find(x=>x.device_id===snap.selected), r=snap.recording;
        if(scope!==watchSession() || snap.instance_id!==state.snapshot.instance_id || [live,unit].some(x=>!x?.online || watchSession(x)!==scope ||
           d.active_index!==x.active_index || d.build_id!==x.build_id || d.source!==x.source ||
           (d.source==="remote" && (x.transport!=="remote" || !Number.isInteger(unit.edge_revision)))) || (role()!=="edge"&&d.source!=="remote") ||
           r?.active!==started || (started && (!r.session_id || expected.session_id!==r.session_id ||
           recordingClaims.get(scope)!==r.session_id))) throw new Error("设备或录制会话已变化，请刷新核对");
        let answer;
        try { answer=await mutate(started?"record_stop":"record_start",{},snap); }
        catch(e){if(attempt || e.status!==409) throw e; await new Promise(resolve=>setTimeout(resolve,300)); continue;}
        if(answer.active!==!started || (answer.device_id!=null && answer.device_id!==d.device_id) ||
           typeof answer.session_id!=="string" || !answer.session_id ||
           (started ? answer.session_id!==r.session_id : answer.session_id===r.session_id))
          throw new Error("录制响应无法确认，请在车端网关核对会话");
        if(started) recordingClaims.delete(scope); else recordingClaims.set(scope,answer.session_id);
        notice(started?"已停止录制":"正在录制");
        break;
      }
    } finally {
      recordingBusy=false;
      accept(await api("workspace"));
      if(started && inArchive()) refreshPage();
    }
  });

  return {
    get busy() { return recordingBusy; },
    acceptSnapshot() { recorderOffline = false; updateRecording(); },
  };
}
