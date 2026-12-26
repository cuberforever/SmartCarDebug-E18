export function setupLogs({client, snapshot, accept, visible, editSite}) {
  const node = (id) => document.getElementById(id);
  const device = node("devices");
  const sites = node("log-sites");
  const group = node("log-group");
  const output = node("log-output");
  const stable = site => site.key || (site.file_key == null ? null : site.file_key + ":" + site.line);

  let workspace, current, paused = false;
  let outputSession, outputSignature, frozen;
  let tempIds = new Set(), confirmedTemp = new Set();
  let selectionDevice = "", renderedSites = "", sitesSignature = "", inputScope = "", lastGroupValue = "";
  let preferredGroup = null;
  let groupRateDirty = false, tempRateDirty = false;
  let refreshing = false, lastRenew = 0, lastHiddenPoll = 0, pendingOps = 0, queue = Promise.resolve(), generation = 0;

  async function request(path, data) {
    let key;
    try { key = sessionStorage.getItem("smartcarPair"); } catch { /* Local kiosk without storage. */ }
    const headers = key ? {Authorization:`Bearer ${key}`} : {};
    if (data) headers["Content-Type"] = "application/json";
    const response = await fetch(`./api/v1/${path}`, {headers, method:data ? "POST" : "GET",
      body:data ? JSON.stringify(data) : undefined, signal:AbortSignal.timeout(4000)});
    if (response.status === 403) throw new Error("当前页面没有日志权限，请从本机工作台连接车端网关后查看");
    if (response.status === 404) throw new Error("当前网关未启用日志服务");
    const json = await response.json().catch(() => ({}));
    if (response.status === 409) {
      if (path !== "workspace") {
        try { workspace = await request("workspace"); accept(workspace); } catch {}
      }
      throw new Error(typeof json.detail === "string" ? json.detail : "方案或设备已变化，已刷新，请重试");
    }
    if (!response.ok) throw new Error(typeof json.detail === "string" ? json.detail : "日志请求失败");
    return json;
  }

  function send(action, fields, view = current) {
    if (!view || view.device_id !== device.value) throw new Error("设备会话已切换");
    return request("logs", {action, client_id:client, device_id:view.device_id,
      session_id:view.session_id, ...fields});
  }

  function target(view) {
    const d = workspace?.devices.find(item => item.device_id === view.device_id);
    const p = workspace?.device_schemes?.[view.device_id];
    if (!d?.online || d.session_id !== view.session_id || !d.build_id || d.build_id !== view.build_id ||
        !p?.active || !Array.isArray(p.groups) || !Number.isInteger(p.groups_revision) ||
        (d.source === "remote" && !Number.isInteger(d.edge_revision))) return {};
    const version = JSON.stringify([workspace.instance_id, d.device_id, d.session_id, d.build_id, p.active, p.groups_revision]);
    return {d, p, version};
  }

  function enqueue(task) {
    pendingOps++;
    const run = queue.then(task, task);
    queue = run.catch(() => {});
    return run.finally(() => {
      pendingOps--;
      if (current && device.value === current.device_id) render(current);
    });
  }

  function handleError(error, expectedGeneration = generation) {
    if (expectedGeneration !== generation) return;
    tempIds = new Set(confirmedTemp);
    node("log-feedback").classList.add("error");
    node("log-feedback").textContent = error.message;
    if (current) render(current);
    void refreshNow();
  }

  function periodValue(id = "log-period") {
    const input = node(id);
    const value = Number(input.value);
    if (!Number.isInteger(value) || value < 1 || value > 65535) {
      node("log-feedback").classList.add("error");
      node("log-feedback").textContent = (id === "temp-log-period" ? "临时" : "组") + "日志周期须为 1–65535 ms";
      input.focus();
      return null;
    }
    return value;
  }

  async function flushTemp() {
    if (!current) throw new Error("日志目录尚未加载");
    const period = periodValue("temp-log-period");
    if (period == null) throw new Error("日志周期须为 1–65535 ms");
    const allowed = new Set(current.sites.map(site => site.id));
    const ids = [...tempIds].filter(id => allowed.has(id)).sort((a, b) => a - b);
    const view = await send("select", {sites:ids, period_ms:period, alarm:node("temp-log-alarm").checked});
    if (device.value !== view.device_id) return view;
    confirmedTemp = new Set(view.temporary);
    if (pendingOps <= 1) tempIds = new Set(view.temporary);
    current = view;
    tempRateDirty = false;
    render(view);
    return view;
  }

  async function pullView(gen = generation) {
    if (gen !== generation) return null;
    const selected = device.value;
    if (!selected) return null;
    const view = await request(`logs?${new URLSearchParams({device_id:selected, client_id:client})}`);
    if (gen !== generation || device.value !== selected) return null;
    const latest = snapshot();
    if (latest?.selected === selected) workspace = latest;
    current = view;
    confirmedTemp = new Set(view.temporary);
    if (pendingOps <= 1) tempIds = new Set(view.temporary);
    render(view);
    return view;
  }

  async function saveGroups(groups, view = current) {
    const {d, p} = target(view);
    const latest = workspace;
    if (!d || !p || !latest) throw new Error("设备或方案已变化，请重新选择分组");
    const answer = await request("workspace", {
      action:"groups_apply", client_id:client,
      request_id:crypto.randomUUID?.() || client + "-" + Date.now() + "-" + Math.random().toString(36).slice(2),
      workspace_id:latest.workspace_id || "default",
      device_id:d.device_id, session_id:d.session_id, build_id:d.build_id,
      scheme:p.active, base_revision:latest.revision, edge_revision:d.edge_revision,
      base_groups_revision:p.groups_revision,
      groups:groups.map((g, order) => ({...g, order, build_id:g.build_id || d.build_id,
        enabled:g.enabled !== false, log_period_ms:g.log_period_ms ?? 100, log_alarm:g.log_alarm ?? false})),
    });
    if (answer.type !== "snapshot") throw new Error("分组保存未确认，请刷新");
    workspace = answer;
    accept(answer);
    return answer;
  }

  function renderOutput(view) {
    const session = JSON.stringify([view.device_id, view.session_id]);
    if (session !== outputSession) {
      outputSession = session;
      frozen = null;
      paused = false;
      node("log-pause").textContent = "暂停显示";
    }
    if (!paused || !frozen) frozen = view;
    const names = new Map((frozen.sites || []).map(site => [site.id, site.source + ":" + site.line]));
    const filter = node("log-filter").value.trim().toLowerCase();
    const lines = (frozen.records || []).map(entry => [
      (entry.source_us / 1e6).toFixed(3) + "s", names.get(entry.site) ?? entry.site,
      entry.text + (entry.truncated ? " …" : ""),
    ]).filter(parts => parts.join(" ").toLowerCase().includes(filter));
    node("tty-count").textContent = (paused ? "已暂停" : "实时") + " · " + lines.length + " 行";
    const signature = JSON.stringify([session, lines, filter, paused, view.supported, (view.sites || []).length]);
    if (signature === outputSignature) return;
    outputSignature = signature;
    const top = output.scrollTop;
    const fragment = document.createDocumentFragment();
    for (const [time, source, message] of lines) {
      const row = document.createElement("div");
      for (const [cls, text] of [["time", time], ["source", source], ["message", message]]) {
        const span = document.createElement("span");
        span.className = cls;
        span.textContent = text;
        row.append(span);
      }
      row.className = /error|fatal|失败|错误/i.test(message) ? "err" : /warn|警告/i.test(message) ? "warn" : "";
      fragment.append(row);
    }
    if (!lines.length) {
      const text = filter ? "没有匹配的日志" : !view.supported ? "当前固件未开启日志" :
        !view.sites.length ? "暂无目录，请点击「导入目录」选择 JSON" : "等待日志… 勾选调用点即可开始监听";
      fragment.append(text);
    }
    output.replaceChildren(fragment);
    output.scrollTop = node("follow").checked ? output.scrollHeight : top;
  }

  function visibleInputs() {
    return [...sites.children].filter(label => !label.hidden)
      .map(label => label.querySelector('input[type="checkbox"]')).filter(Boolean);
  }

  function filterSites() {
    const query = node("site-query").value.trim().toLowerCase();
    for (const label of sites.children) label.hidden = !label.textContent.toLowerCase().includes(query);
    const visible = visibleInputs();
    const checked = sites.querySelectorAll('input[type="checkbox"]:checked').length;
    node("site-count").textContent = `已监听 ${checked} / ${sites.children.length}`;
    node("pick-sites").textContent = query ? "全选匹配" : "全选";
    node("clear-sites").textContent = query ? "取消匹配" : "取消全选";
    const ready = Boolean(current?.online && current?.supported);
    node("pick-sites").disabled = !ready || !visible.length;
    node("clear-sites").disabled = !ready || !visible.some(input => input.checked);
  }

  function updateControls(view) {
    const ready = Boolean(view?.online && view.supported);
    const {d, p} = target(view);
    const groups = p?.groups || [];
    const selectedGroup = groups.find(g => g.id === group.value);
    node("log-index").disabled = !ready;
    group.disabled = !ready || !p?.active;
    node("add-log-group").disabled = !ready || !d || !p?.active || !Array.isArray(p.groups) || groups.length >= 32;
    node("rename-log-group").disabled = !ready || !selectedGroup;
    node("remove-log-group").disabled = !ready || !selectedGroup;
    const logOn=selectedGroup?.log_enabled??selectedGroup?.enabled??false;
    node("log-enabled").checked=logOn;
    node("log-default").checked=selectedGroup?.default_log_enabled??logOn;
    for(const id of ["log-enabled","log-default"])node(id).disabled=!ready||!selectedGroup;
    const groupPeriod = Number(node("log-period").value);
    const groupAlarm = node("log-alarm").checked;
    node("log-period").disabled = !ready || !selectedGroup;
    node("log-alarm").disabled = !ready || !selectedGroup;
    const groupValid = Number.isInteger(groupPeriod) && groupPeriod >= 1 && groupPeriod <= 65535;
    const groupChanged = Boolean(selectedGroup) && (
      (selectedGroup.log_period_ms ?? 100) !== groupPeriod ||
      Boolean(selectedGroup.log_alarm) !== groupAlarm
    );
    node("log-apply").textContent = "应用本组设置";
    node("log-apply").disabled = !ready || !selectedGroup || !groupValid || !groupChanged;
    const tempPeriod = Number(node("temp-log-period").value);
    const tempAlarm = node("temp-log-alarm").checked;
    node("temp-log-period").disabled = !ready;
    node("temp-log-alarm").disabled = !ready;
    const tempValid = Number.isInteger(tempPeriod) && tempPeriod >= 1 && tempPeriod <= 65535;
    const tempChanged = tempIds.size > 0 && (
      !view?.temporary_rules ||
      view.temporary_rules.period_ms !== tempPeriod ||
      Boolean(view.temporary_rules.alarm) !== tempAlarm
    );
    node("temp-log-apply").disabled = !ready || !tempIds.size || !tempValid || !tempChanged;
    filterSites();
  }

  function syncInputs(view, forceGroup = false, forceTemp = false) {
    const p = workspace?.device_schemes?.[view.device_id];
    const selected = p?.groups?.find(g => g.id === group.value);
    const periodInput = node("log-period");
    if (forceGroup) groupRateDirty = false;
    if (!groupRateDirty && (forceGroup || document.activeElement !== periodInput))
      periodInput.value = selected?.log_period_ms ?? 100;
    const alarmInput = node("log-alarm");
    if (!groupRateDirty && (forceGroup || document.activeElement !== alarmInput))
      alarmInput.checked = selected?.log_alarm ?? false;
    const tempPeriod = node("temp-log-period");
    if (forceTemp) tempRateDirty = false;
    if (!tempRateDirty && (forceTemp || document.activeElement !== tempPeriod))
      tempPeriod.value = view.temporary_rules?.period_ms ?? 100;
    const tempAlarm = node("temp-log-alarm");
    if (!tempRateDirty && (forceTemp || document.activeElement !== tempAlarm))
      tempAlarm.checked = view.temporary_rules?.alarm ?? false;
  }

  function render(view) {
    if (!view) return;
    workspace = workspace || snapshot();
    const id = `${view.device_id}/${view.session_id}`;
    const p = workspace?.device_schemes?.[view.device_id];
    const groups = p?.active && Array.isArray(p.groups) ? p.groups : [];
    const scopeChanged = id !== inputScope;

    if (id !== selectionDevice) {
      selectionDevice = id;
      tempIds = new Set(view.temporary || []);
      confirmedTemp = new Set(view.temporary || []);
      preferredGroup = null;
    } else if (pendingOps === 0) {
      tempIds = new Set(view.temporary || []);
      confirmedTemp = new Set(view.temporary || []);
    } else {
      confirmedTemp = new Set(view.temporary || []);
    }
    if (scopeChanged) inputScope = id;

    const labels = groups.map(g => [g.id, `${g.name}${(g.log_enabled??g.enabled) === false ? "（日志关闭）" : ""} · ${(g.log_sites || []).length} 站点`]);
    const currentOptions = [...group.options].map(option => [option.value, option.text]);
    if (JSON.stringify(labels) !== JSON.stringify(currentOptions)) {
      const previous = group.value;
      group.replaceChildren(...labels.map(([value, text]) => new Option(text, value)));
      if (labels.some(([value]) => value === previous)) group.value = previous;
    }
    let preferredApplied = false;
    if (preferredGroup && labels.some(([value]) => value === preferredGroup)) {
      group.value = preferredGroup;
      preferredGroup = null;
      preferredApplied = true;
    }
    const groupChanged = group.value !== lastGroupValue;
    lastGroupValue = group.value;
    if (scopeChanged) syncInputs(view, true, true);
    else if (preferredApplied || groupChanged) syncInputs(view, true, false);
    else syncInputs(view);

    const rulesById = new Map((view.rules || []).map(rule => [rule[2], rule]));
    const nextSitesSignature = JSON.stringify([
      (view.sites || []).map(site => [site.id, stable(site), site.source, site.line, site.format]),
      [...tempIds].sort((a, b) => a - b),
      view.group_sites || [], (view.groups || []).map(g => [g.id, g.name, g.enabled, g.log_sites]),
      view.persistent || [], view.rules || [], groups.map(g=>g.id),view.online,view.supported,
    ]);
    if (id !== renderedSites || nextSitesSignature !== sitesSignature) {
      renderedSites = id;
      sitesSignature = nextSitesSignature;
      const scrollTop = sites.scrollTop;
      const fragment = document.createDocumentFragment();
      for (const site of view.sites || []) {
        const key = stable(site);
        const label = document.createElement("label");
        label.className = "log-site";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = String(site.id);
        checkbox.dataset.key = key || "";
        checkbox.checked = tempIds.has(site.id);
        checkbox.disabled = !view.online || !view.supported || !key;
        checkbox.title="临时监听，设备复位后清除";
        const text = document.createElement("span");
        text.className = "log-site-text";
        text.append(`${site.source}:${site.line}  ${site.format}`);
        for (const g of (view.groups || []).filter(item => (item.log_sites || []).includes(key))) {
          const badge = document.createElement("span");
          badge.className = "log-badge" + (g.enabled === false ? " disabled" : "");
          badge.textContent = "组 " + g.name + (g.enabled === false ? "（停用）" : "");
          text.append(badge);
        }
        if (tempIds.has(site.id)) {
          const badge = document.createElement("span");
          badge.className = "log-badge temp";
          badge.textContent = "临时";
          text.append(badge);
        }
        const applied = rulesById.get(site.id);
        if (applied) {
          const badge = document.createElement("span");
          badge.className = "log-badge";
          badge.textContent = `已下发 ${applied[3]} ms${applied[4] ? " · 告警" : ""}`;
          text.append(badge);
        }
        label.append(checkbox, text);
        const row=document.createElement("div");
        row.className="site-membership";
        const manage=document.createElement("button");
        const memberships=(view.groups || []).filter(g => (g.log_sites || []).includes(key)).length;
        manage.textContent=memberships ? "分组 (" + memberships + ")" : "加入分组";
        manage.title="管理日志分组（可多选），不改变临时监听或组开关";
        manage.disabled=checkbox.disabled||!groups.length;
        manage.onclick=async()=>{
          if(current?.session_id!==view.session_id||current?.device_id!==view.device_id)return;
          const gen=generation;
          await editSite(key,site.source+":"+site.line);
          if(gen===generation)await pullView(gen).catch(error=>handleError(error,gen));
        };
        row.append(label,manage);
        if(checkbox.checked){
          const remove=document.createElement("button");
          remove.textContent="移除手动监听";
          remove.className="danger-text";
          remove.title="取消临时 LOG，保留分组";
          remove.disabled=checkbox.disabled;
          remove.onclick=()=>{
            if(current?.session_id===view.session_id&&current?.device_id===view.device_id&&checkbox.checked)
              checkbox.click();
          };
          row.append(remove);
        }
        fragment.append(row);
      }
      sites.replaceChildren(fragment);
      sites.scrollTop = scrollTop;
    }

    const status = view.error || (!view.online ? "设备离线" : !view.supported ? "当前固件未启用 LOG" :
      !(view.sites || []).length ? "导入与该车辆当前 AXF 匹配的日志目录" :
      `${view.sites.length} 个调用点 · 勾选临时监听，设备复位后清除 · 分组可多选`);
    node("log-status").textContent = status;
    node("log-active").textContent = `已生效 ${(view.active || []).length} · 手动 ${(view.temporary || []).length} · 分组 ${(view.group_sites || []).length} · 合并 ${view.merged?.count ?? "—"}` +
      (view.active_scheme ? ` · 当前方案 ${view.active_scheme}` : "") +
      (view.stats?.queue_drops === undefined ? "" : ` · 队列丢弃 ${view.stats.queue_drops} · 限频 ${view.stats.rate_limited}`);
    const stateText = {missing_directory:"缺少目录", partial:"部分站点缺失", missing_sites:"站点缺失",
      disabled:"已停用", empty:"未订阅", ready:"已匹配"};
    const notes = [];
    for (const g of view.groups || []) if (g.state && g.state !== "ready") notes.push(`${g.name} · ${stateText[g.state] || g.state}`);
    if (view.merged?.over_limit) notes.push("合并订阅超过上限");
    if (view.error) notes.push(view.error);
    node("log-sources").textContent = notes.join(" / ");
    updateControls(view);
    renderOutput(view);
  }

  async function refreshNow() {
    if (refreshing) return;
    const state = snapshot(), selected = state?.selected;
    if (!state || !selected || device.value !== selected) return;
    if (!visible()) {
      const d = state.devices.find(item => item.device_id === selected);
      const sameSession = current?.device_id === selected && current.session_id === d?.session_id;
      if (sameSession && current.temporary?.length && Date.now() - lastRenew > 5000) {
        try {
          const renewed = await send("renew", {}, current);
          current = renewed;
          confirmedTemp = new Set(renewed.temporary || []);
          if (pendingOps === 0) tempIds = new Set(renewed.temporary || []);
          lastRenew = Date.now();
        } catch {}
      }
      if (sameSession && current?.temporary?.length) return;
      if (Date.now() - lastHiddenPoll <= 5000) return;
      lastHiddenPoll = Date.now();
    }
    if (pendingOps > 0) return;
    refreshing = true;
    try {
      const view = await request(`logs?${new URLSearchParams({device_id:selected, client_id:client})}`);
      if (device.value !== selected || pendingOps > 0) return;
      const latest = snapshot();
      if (latest?.selected !== selected) return;
      const d = latest.devices.find(item => item.device_id === selected);
      if (!d || d.session_id !== view.session_id) return;
      workspace = latest;
      current = view;
      render(view);
      if (view.temporary?.length && Date.now() - lastRenew > 5000) {
        await send("renew", {}, view);
        lastRenew = Date.now();
      }
    } catch (error) {
      if (device.value === selected) node("log-status").textContent = error.message;
    } finally {
      refreshing = false;
    }
  }

  node("follow").onchange = () => {
    if (node("follow").checked && current) {
      output.scrollTop = output.scrollHeight;
      outputSignature = null;
      renderOutput(current);
    }
  };
  node("log-filter").oninput = () => { if (current) renderOutput(current); };
  node("log-pause").onclick = () => {
    paused = !paused;
    node("log-pause").textContent = paused ? "继续显示" : "暂停显示";
    if (current) renderOutput(current);
  };
  node("site-query").oninput = filterSites;

  node("pick-sites").onclick = () => {
    if (!current) return;
    const gen = generation;
    const active = tempIds;
    const ids = visibleInputs().map(input => Number(input.value)).filter(id => !active.has(id));
    if (!ids.length) return;
    for (const id of ids) tempIds.add(id);
    updateControls(current);
    enqueue(async () => {
      if (gen !== generation) return;
      await flushTemp();
    }).catch(error => handleError(error, gen));
  };

  node("clear-sites").onclick = () => {
    if (!current) return;
    const gen = generation;
    const ids = visibleInputs().filter(input => input.checked).map(input => Number(input.value));
    if (!ids.length) return;
    for (const id of ids) tempIds.delete(id);
    updateControls(current);
    enqueue(async () => {
      if (gen !== generation) return;
      await flushTemp();
    }).catch(error => handleError(error, gen));
  };

  sites.addEventListener("change", event => {
    const input=event.target.closest('input[type="checkbox"]');
    if(!input||!current)return;
    const id=Number(input.value),gen=generation;
    if(!current.sites.some(site=>site.id===id))return;
    if(input.checked)tempIds.add(id);else tempIds.delete(id);
    updateControls(current);
    enqueue(async()=>{if(gen===generation)await flushTemp();}).catch(error=>handleError(error,gen));
  });

  function editLogGroup(edit) {
    const id=group.value, gen=generation, view=current;
    enqueue(async()=>{
      if(gen!==generation)return;
      const {p}=target(view);
      if(!p?.groups?.some(g=>g.id===id))throw Error("分组已变化，请刷新");
      await saveGroups(p.groups.map(g=>g.id===id?edit(g):g),view);
      await pullView(gen);
    }).catch(error=>handleError(error,gen));
  }
  for(const [id,field] of [["log-enabled","log_enabled"],["log-default","default_log_enabled"]]){
    node(id).onchange=()=>{
      const value=node(id).checked;
      editLogGroup(g=>({...g,[field]:value}));
    };
  }

  group.addEventListener("change", () => {
    preferredGroup = null;
    if (current) render(current);
  });
  node("log-period").addEventListener("input", () => {
    groupRateDirty = true;
    if (current) updateControls(current);
  });
  node("log-period").addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); if (!node("log-apply").disabled) node("log-apply").click(); }
  });
  node("log-alarm").addEventListener("change", () => {
    groupRateDirty = true;
    if (current) updateControls(current);
  });
  node("temp-log-period").addEventListener("input", () => {
    tempRateDirty = true;
    if (current) updateControls(current);
  });
  node("temp-log-period").addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); if (!node("temp-log-apply").disabled) node("temp-log-apply").click(); }
  });
  node("temp-log-alarm").addEventListener("change", () => {
    tempRateDirty = true;
    if (current) updateControls(current);
  });

  async function applyGroupSettings(gen) {
    const view = current;
    if (!view) return;
    const {d, p} = target(view);
    if (!d || !p) throw new Error("请先选择或新建方案，再编辑日志分组");
    const selectedGroup = p.groups.find(g => g.id === group.value);
    if (!selectedGroup) throw new Error("请先选择目标分组");
    const period = periodValue();
    if (period == null) throw new Error("日志周期须为 1–65535 ms");
    const alarm = node("log-alarm").checked;
    const before = target(view).version;
    if ((selectedGroup.log_period_ms ?? 100) === period && Boolean(selectedGroup.log_alarm) === alarm) return;
    if (gen !== generation || before !== target(view).version) throw Error("会话或分组已变化，请重新选择");
    const groups = p.groups.map(g => g.id === selectedGroup.id
      ? {...g, log_period_ms:period, log_alarm:alarm}
      : g);
    await saveGroups(groups, view);
    if (gen !== generation) return;
    groupRateDirty = false;
    await pullView(gen);
    node("log-feedback").classList.remove("error");
    node("log-feedback").textContent = `已更新「${selectedGroup.name}」的组设置`;
  }

  node("log-apply").onclick = () => {
    if (!current) return;
    const gen = generation;
    enqueue(async () => {
      if (gen !== generation) return;
      await applyGroupSettings(gen);
    }).catch(error => handleError(error, gen));
  };

  node("temp-log-apply").onclick = () => {
    if (!current) return;
    const gen = generation;
    enqueue(async () => {
      if (gen !== generation) return;
      if (periodValue("temp-log-period") == null) return;
      await flushTemp();
      node("log-feedback").classList.remove("error");
      node("log-feedback").textContent = "已更新临时日志设置";
    }).catch(error => handleError(error, gen));
  };

  node("log-index").onchange = () => {
    const input = node("log-index");
    const file = input.files[0];
    input.value = "";
    if (!file || !current) return;
    const gen = generation;
    enqueue(async () => {
      if (gen !== generation) return;
      if (file.size > 1024 * 1024) throw new Error("日志目录超过 1 MiB");
      const view = await send("import", {index:JSON.parse(await file.text())});
      if (gen !== generation || device.value !== view.device_id) return;
      current = view;
      confirmedTemp = new Set(view.temporary || []);
      if (pendingOps <= 1) tempIds = new Set(view.temporary || []);
      render(view);
      node("log-feedback").classList.remove("error");
      node("log-feedback").textContent = `已导入 ${(view.sites || []).length} 个调用点`;
    }).catch(error => handleError(error, gen));
  };

  let lastScope;
  function sync() {
    const state = snapshot(), d = state?.devices.find(item => item.device_id === state.selected);
    const scope = JSON.stringify([state?.instance_id, d?.device_id, d?.session_id, d?.active_index]);
    if (lastScope !== scope) {
      lastScope = scope;
      generation++;
      current = null;
      if (state) workspace = state;
      tempIds = new Set();
      confirmedTemp = new Set();
      selectionDevice = renderedSites = sitesSignature = inputScope = lastGroupValue = "";
      preferredGroup = null;
      groupRateDirty = tempRateDirty = false;
      node("log-apply").disabled = node("log-index").disabled = node("temp-log-apply").disabled = true;
      node("log-feedback").classList.remove("error");
      node("log-feedback").textContent = node("log-sources").textContent = node("log-active").textContent = "";
      node("log-status").textContent = d ? "正在读取调用点…" : "请选择设备";
      output.textContent = d ? "正在读取日志…" : "等待设备连接…";
      outputSignature = null;
      sites.replaceChildren();
      group.replaceChildren();
      node("site-count").textContent = "已监听 0 / 0";
      node("pick-sites").disabled = node("clear-sites").disabled = true;
    }
    if (state) workspace = state;
    void refreshNow();
  }

  setInterval(() => { void refreshNow(); }, 500);
  return {sync, openGroup(id) {
    preferredGroup = id;
    if (current) render(current);
    void refreshNow();
  }};
}
