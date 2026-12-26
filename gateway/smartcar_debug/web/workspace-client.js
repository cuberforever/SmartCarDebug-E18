// Selectors read the current snapshot on each call, including after reconnects.
export function createWorkspaceSelectors(state) {
  function device() {
    return state.snapshot?.devices.find((item) => item.device_id === state.snapshot.selected);
  }

  function valuesFor(section) {
    return state.snapshot?.[section]?.[device()?.device_id] || {};
  }

  function watchSession(selected = device()) {
    return selected ? `${selected.device_id}/${selected.session_id}` : "";
  }

  function deviceSchemes(selected = device()) {
    return state.snapshot?.device_schemes?.[selected?.device_id] || {names: [], watch: {}};
  }

  return {device, valuesFor, watchSession, deviceSchemes};
}

// One row per key. The shortest active subscription wins without erasing
// its other sources, so removing a manual watch keeps enabled groups intact.
export function watchSources(plans, temporary, legacyWatch) {
  const schemeGroups = plans.active && Array.isArray(plans.groups) ? plans.groups : [];
  const persistent = new Map();
  for (const group of schemeGroups) {
    if (group.enabled === false) continue;
    for (const [key, period] of Object.entries(group.variables || {})) {
      if (!Number.isInteger(period)) continue;
      const item = persistent.get(key) || {period: Infinity, groups: []};
      item.groups.push(group);
      item.period = Math.min(item.period, period);
      persistent.set(key, item);
    }
  }
  const legacy = schemeGroups.length ? {} : legacyWatch;
  const keys = [...new Set([...persistent.keys(), ...Object.keys(temporary), ...Object.keys(legacy)])];
  const watch = {};
  for (const key of keys) {
    const candidates = [persistent.get(key)?.period, temporary[key], legacy[key]].filter(Number.isInteger);
    watch[key] = candidates.length ? Math.min(...candidates) : 0;
  }
  return {persistent, legacy, watch, keys};
}

// Workspace operations carry the exact snapshot, including the Edge revision.
// A conflict refreshes the UI. The operator chooses whether to retry the action.
export function createWorkspaceClient({
  state, client, pairedToken, role, accept, watchSession, temporaryWatch,
  refreshWatches, fetcher = fetch,
}) {
  async function api(path, {method = "GET", body, raw = false, signal} = {}) {
    const headers = body && !raw ? {"Content-Type": "application/json"} : {};
    if (pairedToken) headers.Authorization = `Bearer ${pairedToken}`;
    const response = await fetcher(`./api/v1/${path}`, {
      method, signal,
      headers,
      body: body && !raw ? JSON.stringify(body) : body,
    });
    const result = await response.json().catch(()=>{
      throw Object.assign(new Error("网关响应异常（HTTP "+response.status+"），请检查设备连接。"),{status:response.status});
    });
    if (!response.ok) {
      if (response.status === 409 && method !== "GET" && !path.startsWith("history/")) {
        accept(await api("workspace"));
        throw Object.assign(new Error("配置已变化，已刷新。请核对后重新操作。"),{status:409});
      }
      if (response.status === 403 && role() === "edge") throw new Error("车端网关直访页面无此权限，请在本机工作台连接该地址后操作。");
      throw Object.assign(new Error(String(result.detail || "请求失败")),{status:response.status});
    }
    return result;
  }

  async function mutate(action, fields = {}, captured = state.snapshot) {
    const selected = captured.devices.find((item) => item.device_id === captured.selected);
    if(action==="watch_temporary"||action==="watch_renew")fields={...fields,shared:true};
    const result = await api("workspace", {
      method: "POST",
      body: {
        action, workspace_id: captured.workspace_id, client_id: client,
        request_id: crypto.randomUUID?.() || `${client}-${performance.now()}`,
        base_revision: captured.revision, device_id: selected?.device_id, session_id: selected?.session_id,
        edge_revision: selected?.edge_revision, ...fields,
      },
    });
    if (result.type === "snapshot") accept(result);
    if (result.type === "temporary_watch") {
      const key = watchSession(result);
      if (captured.instance_id !== state.snapshot.instance_id ||
          !state.snapshot.devices.some(d => d.online && watchSession(d) === key)) {
        throw new Error("设备已离线或会话已变化，请核对监听");
      }
      if (JSON.stringify(temporaryWatch.get(key) || {}) !== JSON.stringify(result.entries)) {
        if (Object.keys(result.entries).length) temporaryWatch.set(key, result.entries);
        else temporaryWatch.delete(key);
        refreshWatches();
      }
    }
    return result;
  }

  return {api, mutate};
}
