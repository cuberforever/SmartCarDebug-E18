const {randomUUID} = require("node:crypto");

function failure(status, detail, payload) {
  const reason = Array.isArray(detail) ? detail.map(x=>x.msg || String(x)).join(" · ") :
    typeof detail==="string" ? detail :
    typeof payload?.detail==="string" ? payload.detail : "网关响应异常";
  const conflict = status===409 || (status===422 && /版本已更新|请求 ID|控制权|已存在|会话/.test(reason));
  const error = Object.assign(new Error("HTTP "+status+" · "+reason+(conflict?"，请核对刷新后的状态再操作":"")), {status, conflict});
  // Keep the server's machine-readable fields for callers that need to react
  // to conflicts (annotations: code="revision_mismatch"|... + existing).
  error.detail = detail !== undefined ? detail : (payload && Object.hasOwn(payload, "detail") ? payload.detail : reason);
  if (payload && typeof payload === "object" && !Array.isArray(payload)) {
    if (typeof payload.code === "string") error.code = payload.code;
    if (Object.hasOwn(payload, "existing")) error.existing = payload.existing;
  }
  return error;
}

function device(snapshot, id=snapshot?.selected) {
  const d=snapshot?.devices?.find(x=>x.device_id===id);
  if(!d)throw failure(404,"设备不存在，请刷新设备列表");
  return d;
}

function envelope(snap, client, action, fields={}) {
  const d=device(snap,Object.hasOwn(fields,"device_id")?fields.device_id:snap.selected);
  if(!Number.isInteger(snap.revision))throw new Error("工作区版本缺失");
  const body={...fields,action,client_id:client,request_id:randomUUID(),workspace_id:snap.workspace_id||"default",
    base_revision:snap.revision,device_id:d.device_id};
  if(action==="select")return body;
  body.session_id=d.session_id;
  // Temporary leases follow the MCU session. Let Host supply the current Edge revision.
  if(d.source==="remote" && !["disconnect","watch_temporary","watch_renew"].includes(action)){
    if(Number.isInteger(d.edge_revision))body.edge_revision=d.edge_revision;
    else throw failure(409,"缺少 Edge 版本");
  }
  if(["groups_apply","groups_migrate"].includes(action)){
    const rev=snap.device_schemes?.[d.device_id]?.groups_revision ?? (d.source==="remote"?undefined:snap.groups_revision);
    if(!Number.isInteger(rev))throw failure(409,"缺少设备订阅组版本");
    body.base_groups_revision=rev;
  }
  return body;
}

const localWave=(health,d)=>health?.mode==="host" && d?.source==="local";
const canRecord=(health,d)=>!!d && (health?.mode==="edge" || (health?.mode==="host" && d.source==="remote"));

const nonempty=value=>typeof value==="string"&&value.trim().length>0;

function recordingClaim(command,baseline,answer){
  const {client_id,request_id,device_id,session_id}=command;
  if(command.action!=="record_start" || answer?.active!==true ||
     ![client_id,request_id,device_id,session_id,answer.session_id].every(nonempty) ||
     (baseline!=null&&typeof baseline!=="string") || answer.session_id===baseline ||
     (answer.device_id!=null&&answer.device_id!==device_id))
    throw new Error("无法确认录制归属，请在 Edge 核对录制状态");
  return Object.freeze({client_id,request_id,host_device_id:device_id,device_session_id:session_id,
    recording_session_id:answer.session_id,baseline_session_id:baseline});
}

function recordingIssue(d,recording,claim,client){
  if(recording?.active===false)return "";
  if(recording?.active!==true||!nonempty(recording.session_id))return "录制状态未知，请刷新";
  // Host forwards the Edge recorder snapshot verbatim. Its device_id is Edge-local.
  if(!claim||!nonempty(claim.request_id)||claim.client_id!==client||claim.host_device_id!==d?.device_id)
    return "当前插件无法确认录制归属，请在启动录制的客户端停止";
  if(claim.recording_session_id!==recording.session_id)return "录制会话已被替换，请核对当前录制";
  if(!d.online||!d.active_index||!d.build_id)return "录制设备离线或未就绪";
  if(claim.device_session_id!==d.session_id)return "MCU 会话已切换，请在 Edge 核对录制状态";
  return "";
}

function status(snap,d,health) {
  const managed=d?.managed ?? (d?.source==="remote"?{}:snap?.managed) ?? {};
  const sample=d?.sample_state;
  const label=!snap?"网关不可达":!d?"未选择设备":!d.online?"MCU 离线":
    sample==="idle"?"无需求 · idle":sample==="stale"?"样本停滞 · stale":"在线";
  return {label,source:d?.source,transport:d?.transport,link:d?.link_state,sample,age:d?.last_sample_age_ms,
    managed:d?.managed_state??managed.state,paused:d?.paused??managed.paused,retry:d?.retry_at??managed.retry_at,
    error:d?.last_error||managed.last_error,reason:d?.fallback_reason||d?.degraded_reason||d?.transport_reason,
    index:d?.index_state??d?.index_status??(d?.active_index?"已绑定":"未绑定"),digest:d?.active_index,
    build:d?.build_id,mode:health?.mode,web_ui:health?.web_ui,capabilities:health?.capabilities||[]};
}

async function history(request,id,{route="sessions",session,page=1,keys=[]}={}) {
  if(!["sessions","detail","segments","samples","events","params","stats"].includes(route))throw new Error("历史查询无效");
  if(route!=="sessions" && !/^[\w-]{1,128}$/.test(session||""))throw new Error("无效的会话标识");
  const query=new URLSearchParams({device_id:id});
  if(route!=="detail"){
    if(session && route!=="sessions")query.set("session_id",session);
    if(route!=="stats"){
      query.set("page",page);
      query.set("page_size",route==="samples"?1000:10);
    }
    if(route==="samples"){
      query.set("max_points",300);
      if(keys.length)query.set("var_keys",keys.join(","));
    }
  }
  try {
    const path=route==="detail"?"sessions/"+encodeURIComponent(session):route;
    const data=await request("history/"+path+"?"+query);
    return {route,session,keys,data};
  } catch(e) {
    if(e.status===404 && session)e.message="会话不存在 · "+e.message;
    if(e.status===422)e.message="历史查询参数错误 · "+e.message;
    throw e;
  }
}

async function probeHistory(request,id) {
  const data=await request("history/sessions?page=1&page_size=1&device_id="+encodeURIComponent(id));
  return Array.isArray(data.sessions) && ["total","page","page_size","has_more"].every(k=>Object.hasOwn(data,k));
}

// ---------------------------------------------------------------------------
// Variable annotations (v1.0 HTTP contract)
// ---------------------------------------------------------------------------

// Local (client-side) error with the same fields as HTTP failures so the
// editor/commands always see {status, code, detail, existing}.
function annotationFailure(status, code, detail, existing=null) {
  const error = new Error(detail || code || "变量标注请求失败");
  error.status = status;
  error.code = code;
  error.detail = detail || "";
  error.existing = existing;
  error.conflict = status === 409;
  return error;
}

// Network/timeout errors are not "unannotated": give them a stable shape too.
function annotationTransportError(error) {
  if (error && typeof error.status === "number") return error;
  const timeout = error?.name === "TimeoutError" || error?.name === "AbortError";
  return annotationFailure(0, timeout ? "annotation_timeout" : "annotation_network_error",
    error?.message || (timeout ? "变量标注请求超时" : "无法连接网关"), null);
}

function annotationTarget(target) {
  if (!target || typeof target !== "object" || Array.isArray(target)) {
    throw annotationFailure(422, "invalid_target", "标注目标必须包含 build_id、index_digest、var_key");
  }
  const buildId = target.build_id, indexDigest = target.index_digest, varKey = target.var_key;
  for (const [name, value] of [["build_id", buildId], ["index_digest", indexDigest], ["var_key", varKey]]) {
    if (typeof value !== "string" || !value.trim()) {
      throw annotationFailure(422, "invalid_target", `标注目标缺少有效 ${name}`);
    }
  }
  // index_digest is client-side context only; it is deliberately not part of
  // any HTTP path/body below.
  return {build_id: buildId, index_digest: indexDigest, var_key: varKey};
}

function annotationPath(target) {
  const {build_id: buildId, var_key: varKey} = annotationTarget(target);
  return `annotations/${encodeURIComponent(buildId)}/${encodeURIComponent(varKey)}`;
}

async function annotationList(request, buildId, {limit=500, offset=0}={}) {
  if (typeof buildId !== "string" || !buildId.trim()) {
    throw annotationFailure(422, "invalid_argument", "缺少 build_id");
  }
  if (!Number.isInteger(limit) || limit < 1 || limit > 500) {
    throw annotationFailure(422, "invalid_argument", "limit 必须是 1–500 的整数");
  }
  if (!Number.isInteger(offset) || offset < 0) {
    throw annotationFailure(422, "invalid_argument", "offset 必须是非负整数");
  }
  const query = new URLSearchParams({build_id: buildId, limit: String(limit), offset: String(offset)});
  return request(`annotations?${query.toString()}`);
}

async function annotationGet(request, target) {
  return request(annotationPath(target));
}

async function annotationSave(request, target, body) {
  return request(annotationPath(target), {method: "PUT", body});
}

async function annotationDelete(request, target, expectedRevision) {
  const path = annotationPath(target);
  if (expectedRevision === undefined || expectedRevision === null) {
    return request(path, {method: "DELETE"});
  }
  if (!Number.isInteger(expectedRevision) || expectedRevision < 0) {
    throw annotationFailure(422, "invalid_argument", "expectedRevision 必须是非负整数或 null");
  }
  const query = new URLSearchParams({expected_revision: String(expectedRevision)});
  return request(`${path}?${query.toString()}`, {method: "DELETE"});
}

async function annotationRevisions(request, target) {
  return request(`${annotationPath(target)}/revisions`);
}

async function annotationRestore(request, target, body) {
  return request(`${annotationPath(target)}/restore`, {method: "POST", body});
}

module.exports={failure,device,envelope,localWave,canRecord,recordingClaim,recordingIssue,status,history,probeHistory,
  annotationFailure,annotationTransportError,annotationTarget,annotationPath,
  annotationList,annotationGet,annotationSave,annotationDelete,annotationRevisions,annotationRestore};
