export const isRegisteredDevice = device =>
  device?.transport === "local_socket" || device?.source_transport === "local_socket";

export function preferredIndex(selected, indexes, current) {
  if (isRegisteredDevice(selected) && selected.online) return selected.active_index || "";
  if (!selected?.online || !selected.build_id) return current || "";
  const matches = indexes.filter(entry => entry.build_id === selected.build_id);
  return matches.find(entry => entry.digest === selected.active_index)?.digest ||
    matches.find(entry => entry.digest === current)?.digest ||
    (matches.length === 1 ? matches[0].digest : "");
}

// Keep device selection, serial discovery and index binding in one place.
// Immutable digests are cacheable. Selected targets and live recordings are not.
export function createDeviceManager({
  $, state, api, run, accept, mutate, options, device, notice,
  viewIndex, recordingBusy,
}) {
  const indexCache = new Map();

  async function withBusy(id, label, action) {
    const button = $(id);
    if (button.disabled) return;
    const original = button.textContent;
    button.disabled = true;
    button.textContent = label;
    try { await action(); }
    finally {
      button.textContent = original;
      button.disabled = false;
    }
  }

  const managesLocalProgram = () => state.snapshot?.managed?.transport === "local_socket";
  $("recover-local").onclick = () => run(() => withBusy("recover-local", "连接中…", async () => {
    if (!managesLocalProgram() || device()?.online) return;
    const selected = device();
    const body = selected ? {device_id: selected.device_id, session_id: selected.session_id} : {};
    await api("managed/recover", {method: "POST", body});
    accept(await api("workspace"));
    notice(device()?.online ? "已连接车控程序" : "正在重连，请确认同机车控程序已启动。");
  }));

  let ports = [];
  $("scan").onclick = () => run(() => withBusy("scan", "扫描中…", async () => {
    $("connect").disabled = true;
    ports = [];
    options($("ports"), [["", "正在扫描…"]], "");
    try {
      ports = await api("ports");
    } finally {
      const choices = ports.map((entry, ix) => [String(ix), entry.name + " · " + entry.port]);
      options($("ports"), choices.length ? choices : [["", "未发现串口"]], "0");
      $("connect").disabled = !ports.length;
    }
    notice(ports.length ? "已找到 " + ports.length + " 个串口" : "未发现串口，请检查连接和系统串口权限。", !ports.length);
  }));
  $("connect").onclick = () => run(() => withBusy("connect", "连接中…", async () => {
    const port = ports[$("ports").value];
    if (!port) throw new Error("请先扫描并选择串口");
    $("scan").disabled = true;
    try {
      accept(await api("connect", {method: "POST", body: port}));
      if (device()?.active_index) $("setup").open = false;
    } finally { $("scan").disabled = false; }
  }));
  $("devices").onchange = () => run(async () => {
    const id = $("devices").value;
    $("devices").value = state.snapshot.selected || "";
    if (id) await mutate("select", {device_id: id});
  });

  let indexRequest = 0;
  async function refreshIndexes(imported = "", current = () => true) {
    const request = ++indexRequest;
    const indexes = await api("indexes");
    if (request !== indexRequest || !current()) return;
    state.indexes = indexes;
    const selected = device();
    const key = imported || preferredIndex(selected, indexes, $("indexes").value);
    options($("indexes"), [["", "选择索引"], ...indexes.map(entry => [
      entry.digest, `${entry.digest === selected?.active_index ? "已绑定 · " :
        selected?.build_id && entry.build_id === selected.build_id ? "匹配 · " : ""}${entry.source === "local-catalog" ? "程序注册变量" : entry.source} · ${entry.build_id?.slice(0, 8) || "无构建标记"} · ${entry.digest.slice(0, 8)}`,
    ])], key);
    renderBinding();
    if (key && key !== state.index?.digest) await viewIndex(key);
  }

  function cachedIndex(key) {
    if (!indexCache.has(key)) {
      const pending = api(`indexes/${key}`).catch((error) => {
        indexCache.delete(key);
        throw error;
      });
      indexCache.set(key, pending);
    }
    return indexCache.get(key);
  }

  // A native picker can stay open across a switch or a reconnect. Keep an
  // immutable target per uninterrupted selection, even for A → B → A.
  let liveTarget, pickedTarget, uploading = false, localImport = 0;
  function uploadKey(snapshot, selected) {
    if (!snapshot?.instance_id || !selected?.online || selected.source !== "remote" ||
        selected.device_id !== snapshot.selected || !selected.session_id ||
        snapshot.managed?.transport === "local_socket" || isRegisteredDevice(selected)) return "";
    return JSON.stringify([snapshot.instance_id, snapshot.workspace_id, selected.device_id,
      selected.session_id, selected.build_id]);
  }
  function uploadTarget() {
    const selected = device();
    const key = uploadKey(state.snapshot, selected);
    if (!key) liveTarget = null;
    else if (liveTarget?.key !== key)
      liveTarget = {key, device_id: selected.device_id, session_id: selected.session_id};
    return liveTarget;
  }

  let bindingBusy = false;
  function renderBinding() {
    const selected = device();
    const candidate = state.indexes.find((entry) => entry.digest === $("indexes").value);
    const active = state.indexes.find((entry) => entry.digest === selected?.active_index);
    const matched = Boolean(selected?.build_id && active?.build_id === selected.build_id);
    // A managed socket Edge cannot use the serial connect route, even before
    // its first successful registration. A Host can still add another serial device.
    const localProgram = managesLocalProgram();
    const registered = localProgram || isRegisteredDevice(selected);
    for (const id of ["serial-picker","scan","connect"]) $(id).hidden = localProgram;
    $("recover-local").hidden = !localProgram || Boolean(selected?.online);
    $("disconnect").hidden = localProgram && !selected?.online;
    $("disconnect").textContent = localProgram ? "断开并暂停自动连接" : "断开当前设备";
    let status = "未连接设备";
    if (selected?.online && selected.active_index) {
      status = matched ? "固件索引已匹配" : "索引已绑定";
    } else if (selected?.online) {
      const count = state.indexes.filter(entry => entry.build_id === selected.build_id).length;
      status = !selected.build_id ? "设备未提供构建标识" :
        !count ? "缺少匹配索引 · 请导入对应 ELF / AXF" :
        count > 1 ? "多个索引匹配 · 请选择" : "已连接 · 尚未绑定索引";
    }
    if (selected?.online && candidate && candidate.digest !== selected.active_index) {
      if (selected.build_id && candidate.build_id !== selected.build_id) status = `所选构建 ${candidate.build_id?.slice(0, 8) || "未知"} 与固件不匹配`;
      else if (selected.build_id) status = "所选索引匹配 · 待绑定";
      else status = "所选索引待人工核对";
    }
    if (localProgram && !selected?.online) {
      status = state.snapshot.managed.paused ? "车控程序自动连接已暂停" : "等待同机车控程序连接";
    }
    if (registered && selected?.online) {
      status = candidate && candidate.digest !== selected.active_index
        ? "离线预览 · 车控程序注册的变量保持不变"
        : selected.active_index ? "变量由车控程序注册" : "正在等待车控程序注册变量";
    }
    $("registration-help").hidden = !registered;
    $("index-help").hidden = registered;
    $("return-to-registered").hidden = !registered || !selected?.active_index ||
      selected.active_index === candidate?.digest;
    $("index-state").classList.toggle("warning", status.includes("不匹配"));
    $("index-state").value = status;
    $("index-id").textContent = [
      selected?.build_id && `固件 ${selected.build_id.slice(0, 8)}`,
      selected?.active_index && `活动索引 ${selected.active_index.slice(0, 8)}`,
      candidate && candidate.digest !== selected?.active_index && `所选索引 ${candidate.digest.slice(0, 8)}`,
    ].filter(Boolean).join(" · ");
    const remote = selected?.source === "remote";
    const missing = selected?.online && selected.build_id && !selected.active_index &&
      !state.indexes.some(entry => entry.build_id === selected.build_id);
    $("import-index").hidden = registered || !remote || !missing;
    $("edge-upload").hidden = registered || !remote;
    const target = uploadTarget();
    $("edge-file").disabled = bindingBusy || uploading || !target;
    $("edge-upload").title = target ? "直传 ELF、AXF 或 JSON 到当前车端，不更改绑定" :
      "远程 MCU 未连接，请先重连。仍可将 ELF 或 AXF 导入电脑。";
    $("bind").hidden = registered || remote;
    const upload = $("upload-bind");
    upload.hidden = registered || !remote || Boolean(missing) || Boolean(selected?.active_index && !candidate);
    const bound = Boolean(candidate && selected?.active_index === candidate.digest);
    upload.textContent = bindingBusy ? "正在同步…" : bound ? "索引已绑定" : "上传并绑定索引";
    const reason = registered ? "程序已注册变量，无需绑定 ELF" :
      !selected?.online ? "设备离线" : !selected.build_id ? "无法核对固件构建" :
      bound ? "当前索引已生效" : !candidate ? "请在连接与固件中选择索引" :
      candidate.build_id !== selected.build_id ? "所选索引与固件不匹配" :
      state.snapshot.recording?.active ? "请先停止录制" : "";
    upload.title = reason || "通过电脑网关同步索引，已有相同索引时复用。绑定将重设采样订阅。";
    $("bind").disabled = upload.disabled = bindingBusy || uploading || Boolean(reason);
    $("bind").title = reason || "启用这个固件的变量索引";
    $("bind").textContent = bound ? "索引已绑定" : "绑定到设备";
    $("indexes").disabled = $("file").disabled = $("import-index").disabled = bindingBusy;
  }

  async function bindSelectedIndex() {
    if (bindingBusy || uploading || recordingBusy()) return;
    const selected = device();
    const key = $("indexes").value;
    if (managesLocalProgram() || isRegisteredDevice(selected)) throw new Error("车控程序负责注册变量，无法替换其活动索引");
    if (!selected?.online || !key || key === selected.active_index) return;
    if (!selected.build_id || !state.indexes.some(entry => entry.digest === key && entry.build_id === selected.build_id))
      throw new Error("索引与设备构建不匹配，请重新选择");
    const sameTarget = d => d?.online && !isRegisteredDevice(d) && d.device_id === selected.device_id &&
      d.session_id === selected.session_id && d.build_id === selected.build_id;
    bindingBusy = true;
    renderBinding();
    try {
      const latest = await api("workspace");
      const target = latest.devices.find(d => d.device_id === latest.selected);
      if (!sameTarget(target) || !sameTarget(device()) || target.active_index !== selected.active_index ||
          state.snapshot.instance_id !== latest.instance_id || $("indexes").value !== key ||
          (selected.source === "remote" && !Number.isInteger(target.edge_revision)))
        throw new Error("设备或索引已变化，请刷新后重新选择");
      if (latest.recording?.active || state.snapshot.recording?.active)
        throw new Error("录制期间不能切换活动索引，请先停止录制");
      if (selected.source === "remote" && typeof latest.recording?.active !== "boolean")
        throw new Error("无法核对车端网关录制状态，请刷新后重试");
      await mutate("bind", {index: key}, latest);
      if (!sameTarget(device()) || device().active_index !== key)
        throw new Error("网关未确认索引已绑定，请刷新设备状态");
      notice(selected.source === "remote" ? "车端网关索引已同步并绑定" : "已绑定活动固件索引");
    } finally {
      bindingBusy = false;
      renderBinding();
    }
  }

  $("import-index").onclick = () => $("file").click();
  $("return-to-registered").onclick = () => run(async () => {
    const current = device();
    if (isRegisteredDevice(current) && current.active_index) await viewIndex(current.active_index);
  });
  const input = $("edge-file");
  input.onclick = input.ondrop = () => { pickedTarget = input.disabled ? null : uploadTarget(); };
  input.oncancel = () => { pickedTarget = null; };
  input.onchange = () => run(async () => {
    const file = input.files[0];
    input.value = "";
    const target = pickedTarget;
    pickedTarget = null;
    if (!file || bindingBusy || uploading) return;
    const changed = "设备、会话或网关已变化，未上传文件。请重新选择在线的远程 MCU。";
    if (!target || target !== uploadTarget()) throw new Error(changed);
    const kind = file.name.toLowerCase().endsWith(".json") ? "import" : "elf";
    const params = new URLSearchParams({device_id: target.device_id, session_id: target.session_id});
    const generation = localImport;
    const current = () => generation === localImport && target === uploadTarget();
    uploading = true;
    renderBinding();
    try {
      const latest = await api("workspace");
      const selected = latest.devices.find(unit => unit.device_id === latest.selected);
      if (target !== uploadTarget() || target.key !== uploadKey(latest, selected)) throw new Error(changed);
      notice(`正在向车端网关上传 ${file.name}`);
      const index = await api(`indexes/edge/${kind}?${params}`, {method: "POST", body: file, raw: true});
      if (current()) await refreshIndexes(index.digest, current);
      if (current()) notice(`车端网关已导入 ${index.variables.length} 个变量字段，当前绑定未变更`);
      else if (generation === localImport) notice("上传期间目标已切换，请在原车端核对索引。");
    } finally {
      uploading = false;
      renderBinding();
    }
  });
  $("file").onchange = () => run(async () => {
    const file = $("file").files[0];
    if (!file) return;
    ++localImport;
    $("file").value = "";
    notice(`正在解析 ${file.name}`);
    const index = await api("indexes/elf", {method: "POST", body: file, raw: true});
    await refreshIndexes(index.digest);
    notice(`解析完成，找到 ${index.variables.length} 个变量字段`);
  });
  $("indexes").onchange = () => run(async () => {
    renderBinding();
    await viewIndex($("indexes").value);
  });
  $("bind").onclick = () => run(bindSelectedIndex);
  $("upload-bind").onclick = () => run(bindSelectedIndex);
  $("disconnect").onclick = () => run(async () => {
    const d = device();
    if (!d?.online) return;
    const warning = state.snapshot.recording?.active
      ? "「" + d.name + "」正在录制，断开可能使录制中断或文件不完整。仍要断开吗？"
      : "断开「" + d.name + "」？本次连接的临时监听将清除。";
    const note = managesLocalProgram() ? "断开后将暂停自动连接，可在这里重新连接车控程序。" : "";
    if (confirm(warning + note)) await mutate("disconnect");
  });

  function edgeAddress() {
    let raw = $("edge-url").value.trim();
    if (!raw) throw new Error("请输入车端网关地址");
    if (!raw.includes("://")) raw = "https://"+raw;
    const url = new URL(raw);
    if (!["https:", "http:"].includes(url.protocol) || url.username || url.password || url.search || url.hash || url.pathname!=="/")
      throw new Error("请输入不含凭据和路径的车端网关地址");
    if (!url.port && !$("edge-url").value.includes("://")) url.port = "8765";
    return url;
  }
  $("open-edge").onclick = () => run(() => window.open(edgeAddress().origin,"_blank","noopener,noreferrer"));
  $("join-edge").onclick = () => run(() => withBusy("join-edge", "连接中…", async () => {
    const url = edgeAddress();
    const alias = $("edge-alias").value.trim() || url.host;
    const result = await api("edges",{method:"POST",body:{endpoint:url.origin,alias}});
    accept(result);
    if (result.connected_device && result.connected_device !== result.selected)
      await mutate("select",{device_id:result.connected_device});
    $("network").open = false;
    const ids = Array.isArray(result.connected_devices) ? new Set(result.connected_devices) : null;
    const linked = ids && result.devices?.filter(unit=>ids.has(unit.device_id));
    if (linked?.length > 1) {
      notice("已连接 " + alias + " 的 " + linked.length + " 台设备，可在「设备」中分别选择 " +
        linked.map(unit=>unit.name || unit.device_id).join("、") + "。");
    } else notice("已连接 "+alias);
  }));

  return {refreshIndexes, cachedIndex, renderBinding, get busy() { return bindingBusy || uploading; }};
}
