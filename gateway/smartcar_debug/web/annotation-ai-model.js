// Model calls are made by the gateway. No pairing credentials, model keys,
// live values or client-supplied variable metadata belong on this interface.
const TARGET_KEYS = ["device_id", "session_id", "build_id", "index_digest"];
const ACTIVE = new Set(["running", "applying", "undoing"]);
export const jobRunning = job => Boolean(job && ACTIVE.has(job.state));
export const sameTarget = (a, b) => Boolean(a && b && TARGET_KEYS.every(k => a[k] && a[k] === b[k]));

export function annotationTarget(device, index) {
  if (!device?.online || !device.session_id || !device.device_id || !index?.digest ||
      !index.build_id || device.active_index !== index.digest || device.build_id !== index.build_id) return null;
  return {device_id: device.device_id, session_id: device.session_id, build_id: index.build_id, index_digest: index.digest};
}

export function protectedReason(note, activeEdit) {
  if (activeEdit) return "编辑中，已保护";
  if (!note) return "";
  if (note.provenance === "manual") return "人工标注，已保护";
  if (note.provenance === "imported") return "已导入，已保护";
  return "已有标注，跳过";
}

export function buildAnnotationJob({target, variables, selected, config, fill, snippets, reason}) {
  if (!config?.configured || !sameTarget(target, target)) throw Error("请先核对模型与当前设备。");
  const max = Math.min(8192, config.max_items || 8192);
  // Explicit allowlist, independent of any other metadata on the target or row.
  const keys = [...new Set(variables.filter(v => selected.has(v.key) && !reason(v.key)).map(v => v.key))];
  if (!keys.length) throw Error("请选择至少一个未标注的变量。");
  if (keys.length > max) throw Error("每次最多处理 " + max + " 项，请缩小范围。");
  const body = Object.fromEntries(TARGET_KEYS.map(k => [k,target[k]]));
  if (typeof config.model !== "string" || !config.model ||
      typeof config.endpoint_host !== "string" || !config.endpoint_host) throw Error("请先核对服务地址和模型名称。");
  body.model = config.model;
  body.endpoint_host = config.endpoint_host;
  body.var_keys = keys;
  body.mode = fill ? "fill" : "preview";
  const source = keys.filter(key => snippets.get(key)?.trim()).map(key => [key, snippets.get(key).trim()]);
  if (source.length) {
    if (!config.allow_source) throw Error("网关未允许发送源码片段。");
    if (source.length > Math.min(64, config.max_snippets ?? 64)) throw Error("附带的源码片段超过网关限制。");
    if (source.some(([,text]) => text.length > 1500)) throw Error("每个源码片段最多 1500 个字符。");
    body.source_snippets = Object.fromEntries(source);
  }
  return body;
}

export function modelUsage(count, config) {
  const batches = Number.isSafeInteger(config?.batch_size) && config.batch_size > 0
    ? "最多 " + Math.ceil(count / config.batch_size) + " 批" : "按网关设置分批";
  return batches + "，生成预览也可能计费。";
}

export function describeSubmission(payload, config, deviceName) {
  const count = Object.keys(payload.source_snippets || {}).length;
  return [
    "将 " + deviceName + " 的 " + payload.var_keys.length + " 个变量发送给" + (config.local ? "本地" : "云端") + "模型？",
    config.model + " · " + config.endpoint_host,
    modelUsage(payload.var_keys.length,config),
    "包含变量名、类型、源文件名和行号。",
    count ? "另附 " + count + " 段手动粘贴的源码，请确认已移除敏感信息。" : "不附源码、实时值或完整路径。",
    payload.mode === "fill" ? "仅自动补全未标注项，跳过已有标注。" : "只生成预览，审核后由你选择保存。",
  ].join("\n");
}

export function makeAnnotationClient(fetcher = fetch) {
  return async function request(path = "", body) {
    const response = await fetcher("./api/v1/annotation-ai" + path, {
      method: body === undefined ? "GET" : "POST", cache: "no-store",
      mode: "same-origin", credentials: "omit", redirect: "error",
      headers: body === undefined ? {} : {"Content-Type": "application/json"},
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(12000),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      const reason = typeof data?.detail === "string" ? data.detail : "网关未能处理请求";
      throw Object.assign(new Error(reason), {status: response.status});
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) throw Error("网关响应格式错误。");
    return data;
  };
}
