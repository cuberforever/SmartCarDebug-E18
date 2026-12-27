// A ticket lives in this closure only. It is bound to a single gateway, device,
// session and action. Dropping the page or losing the event stream invalidates it.
const MAX_TICKET_MS = 5000;
// Only a human-readable reminder survives a same-tab refresh. Never persist
// the ticket, session, credentials, request body or other replayable material.
const REVIEW_KEY = "smartcar.ui.trigger-review.v1";
function reviewRecord(target, action) {
  const id = String(target.device_id).slice(0, 128);
  const name = String(target.name || "").trim().slice(0, 128);
  const device = name && name !== id ? name + "（" + id + "）" : id;
  return {
    device: (target.simulated ? "模拟 · " : "") + device,
    command: action.label + " · " + action.id,
  };
}

function readReview(storage) {
  try {
    const value = JSON.parse(storage()?.getItem(REVIEW_KEY) || "null");
    if (typeof value?.device === "string" && value.device.length > 0 && value.device.length <= 270 &&
        typeof value.command === "string" && value.command.length > 0 && value.command.length <= 72) {
      return {device: value.device, command: value.command};
    }
  } catch {
    // Some kiosk browsers block storage entirely. The live controller still
    // enforces the confirmation even if it cannot persist across a reload.
  }
  return null;
}

function reviewMessage(review) {
  return review.device + "「" + review.command + "」发送结果未知。请核对原设备，勿重复发送。";
}

export async function triggerRequest(path, body) {
  const response = await fetch("./api/v1/triggers" + path, {
    method: body ? "POST" : "GET",
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(path === "/fire" ? 6000 : 4000),
    headers: body ? {"Content-Type": "application/json"} : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "网关拒绝操作";
    const message = response.status === 404 ? "此网关未提供触发指令，请升级网关。" : detail;
    throw Object.assign(new Error(message), {status: response.status});
  }
  return data;
}

export function createTriggerController({
  request = triggerRequest, render, now = () => performance.now(),
  noDeviceMessage = "请返回工作台，连接并选择在线设备。",
  storage = () => typeof window === "undefined" ? null : window.sessionStorage,
}) {
  let scope;
  let revision = 0;
  let mode = "inactive";
  let target = null;
  let action = null;
  let actions = [];
  let ticket = null;
  let expiresAt = 0;
  let timer = null;
  let review = readReview(storage);
  let uncertain = Boolean(review);

  function remember(value) {
    review = value;
    try {
      if (value) storage()?.setItem(REVIEW_KEY, JSON.stringify(value));
      else storage()?.removeItem(REVIEW_KEY);
    } catch {
      // Keep the in-memory guard when storage is denied or full.
    }
  }

  function clearTicket() {
    ticket = null;
    expiresAt = 0;
    clearInterval(timer);
    timer = null;
  }

  function emit(next, message = "", remainingMs = 0) {
    mode = next;
    render({mode, message: uncertain ? reviewMessage(review) : message,
      remainingMs, target, action, actions, uncertain});
  }

  async function sync(context, force = false) {
    const {visible, connected, instance, device} = context;
    const next = JSON.stringify([visible, connected, instance, context.workspaceRevision, device?.device_id,
      device?.session_id, device?.online, device?.build_id, device?.source, device?.simulated]);
    if (next === scope && (!force || ["arming", "sending", "armed", "loading"].includes(mode))) return;
    if (mode === "sending") uncertain = true;
    scope = next;
    const version = ++revision;
    clearTicket();
    target = device || null;
    action = null;
    actions = [];
    if (!visible) return emit("inactive");
    if (!connected) return emit("blocked", "未连接网关，指令已锁定。");
    if (!device?.online || !device.device_id || !device.session_id) {
      return emit("blocked", noDeviceMessage);
    }
    emit("loading", "正在核对目标设备…");
    try {
      const info = await request("");
      if (version !== revision) return;
      if (info.enabled !== true) return emit("blocked", info.reason || "此设备未启用触发指令。");
      if (info.device_id !== device.device_id || info.session_id !== device.session_id ||
          (info.build_id || "") !== (device.build_id || "") || typeof info.demo !== "boolean" ||
          (device.simulated && !info.demo)) {
        return emit("blocked", "目标与当前会话不一致，请刷新设备状态。");
      }
      target = {...device, simulated: info.demo, name: info.name || device.name};
      if (!Array.isArray(info.actions) || !info.actions.length || info.actions.length > 16 ||
          info.actions.some(item => !Number.isInteger(item?.id) || item.id < 1 || item.id > 255 ||
            typeof item.label !== "string" || !item.label.trim() || item.label.length > 64) ||
          new Set(info.actions.map(item => item.id)).size !== info.actions.length) {
        return emit("blocked", "当前设备没有可识别的指令。");
      }
      actions = info.actions;
      choose((actions.find(item => item.id === 1) || actions[0]).id);
    } catch (error) {
      if (version === revision) emit("blocked", error.status ? error.message : "无法核对设备，请检查网关连接。");
    }
  }

  function choose(id) {
    if (!target || mode === "sending" || !actions.some(action => action.id === id)) return;
    ++revision;
    clearTicket();
    action = {device_id: target.device_id, session_id: target.session_id, action_id: id};
    emit("locked", "请核对目标设备和周围环境，再解锁指令。");
  }

  function cancel(message = "已取消解锁。") {
    if (!["arming", "armed"].includes(mode)) return;
    ++revision;
    clearTicket();
    emit("locked", message);
  }

  function tick() {
    if (mode !== "armed") return;
    const remaining = expiresAt - now();
    if (remaining <= 0) cancel("解锁已过期，请重新解锁。");
    else emit("armed", "已解锁一次，确认安全后点按指令按钮。", remaining);
  }

  async function arm() {
    if (!action || !["locked", "accepted", "rejected"].includes(mode) || uncertain) return;
    const version = ++revision;
    const started = now();
    emit("arming", "正在申请一次性解锁…");
    try {
      const response = await request("/arm", action);
      if (version !== revision) return;
      if (typeof response.ticket !== "string" || !response.ticket ||
          !Number.isFinite(response.expires_in_ms) || response.expires_in_ms <= 0) {
        throw new Error("网关未确认解锁。");
      }
      ticket = response.ticket;
      // Start at request time. Network delay must never extend the server lease.
      expiresAt = started + Math.min(response.expires_in_ms, MAX_TICKET_MS);
      mode = "armed";
      timer = setInterval(tick, 100);
      tick();
    } catch (error) {
      if (version === revision) emit("rejected", error.status ? error.message : "未能确认解锁，请核对连接。");
    }
  }

  async function fire() {
    if (mode !== "armed" || !ticket || uncertain) return;
    if (now() >= expiresAt) return cancel("解锁已过期，请重新解锁。");
    const version = ++revision;
    const payload = {...action, ticket};
    // Consume before the first await, including double clicks and lost replies.
    clearTicket();
    // Store before dispatch. A reload can interrupt the response at any point.
    remember(reviewRecord(target, actions.find(item => item.id === action.action_id)));
    emit("sending", "已发送，等待设备回执…");
    try {
      const result = await request("/fire", payload);
      if (version !== revision) return;
      if (result.accepted !== true || !Number.isSafeInteger(result.request_id) ||
          result.demo !== target.simulated) throw new Error("无法识别设备回执。");
      remember(null);
      emit("accepted", (result.demo ? "模拟指令" : "指令") + "已接收 · 请求 " +
        result.request_id + "。回执仅确认接收，由车控程序决定是否执行。");
    } catch (error) {
      if (version !== revision) return;
      if (error.status >= 400 && error.status < 500 && error.status !== 408) {
        remember(null);
        emit("rejected", error.message);
      } else {
        uncertain = true;
        emit("unknown");
      }
    }
  }

  function acknowledge() {
    if (!uncertain) return;
    uncertain = false;
    remember(null);
    emit("blocked", "请重新核对目标。");
    scope = undefined;
  }

  return {sync, arm, fire, cancel, acknowledge, choose};
}

export function createDrivePanel({device, instance, connected, workspaceRevision}) {
  const $ = id => document.getElementById(id);
  const names = {
    inactive: "已锁定", loading: "核对中", blocked: "不可用", locked: "已锁定",
    arming: "解锁中", armed: "已解锁", sending: "等待回执",
    accepted: "已接收", rejected: "未执行", unknown: "待核实",
  };
  let active = false;
  let shown = true;
  let lostNetwork = false;
  let lastActions;
  const context = () => ({
    visible: active && !document.hidden && shown,
    connected: connected() && !lostNetwork,
    instance: instance(),
    workspaceRevision: workspaceRevision(),
    device: device(),
  });
  const controller = createTriggerController({
    noDeviceMessage: document.body.hasAttribute("data-kiosk")
      ? "未连接车控程序或设备，请检查车端连接。设备上线后将自动核对。" : undefined,
    render({mode, message, remainingMs, target, uncertain, action, actions}) {
      const armed = mode === "armed";
      const label = (id, text) => {
        if ($(id).textContent !== text) $(id).textContent = text;
      };
      $("drive").dataset.state = uncertain ? "unknown" : mode;
      const select = $("drive-action");
      if (lastActions !== actions) {
        select.replaceChildren(...actions.map(item => new Option(item.label + " · " + item.id, String(item.id))));
        $("drive-actions").hidden = actions.length < 2;
        lastActions = actions;
      }
      const name = actions.find(item => item.id === action?.action_id)?.label || "发车";
      if (action) select.value = String(action.action_id);
      select.disabled = uncertain || mode === "sending";
      label("drive-heading", uncertain ? "指令待核实" : name === "发车" ? "发车面板" : "指令面板");
      label("drive-state", uncertain ? "待核实" : names[mode]);
      const nameOrId = target?.name || target?.device_id;
      // Edge's default name can be its generated ID. Keep the full ID in
      // the device field and leave room for state and action feedback.
      const generatedName = document.body.hasAttribute("data-kiosk") &&
        nameOrId === target?.device_id && /^[a-f0-9]{32}(-[a-z0-9]+)?$/i.test(nameOrId);
      label("drive-target", generatedName ? "车端控制器" : nameOrId || "未选择设备");
      label("drive-id", target?.device_id || "—");
      label("drive-build", target?.build_id?.slice(0, 12) || "—");
      const remote = target?.source === "remote" || target?.transport === "remote";
      const bus = {serial:"串口",usb_cdc:"USB CDC",uart:"UART",spi:"SPI",local_socket:"Linux"}[
        target?.source_transport || target?.transport];
      label("drive-link", !target?.online ? "离线" : target.simulated ? "模拟设备" :
        remote ? "远程 " + (bus || "设备") : bus === "Linux" ? "Linux 本机" : bus || "本机直连");
      $("drive-link").classList.toggle("simulation", !!target?.simulated);
      label("drive-feedback", message);
      label("drive-countdown", uncertain ? "请先核实" : armed ? Math.ceil(remainingMs / 1000) + " 秒内有效" : "单次有效");
      $("drive-time").value = remainingMs;
      $("drive-arm").disabled = uncertain || !["locked", "accepted", "rejected", "armed", "arming"].includes(mode);
      $("drive-fire").disabled = uncertain || !armed;
      label("drive-arm-label", uncertain ? "已锁定" :
        armed || mode === "arming" ? "取消解锁" : name === "发车" ? "解锁发车" : "解锁指令");
      label("drive-fire-label", uncertain ? "暂停发送" :
        mode === "sending" ? "发送中" : (target?.simulated ? "模拟" : "") + name);
      $("drive-refresh").disabled = ["arming", "armed", "sending", "loading"].includes(mode);
      $("drive-ack").hidden = !uncertain;
    },
  });
  function update(force = false) { return controller.sync(context(), force); }
  function press(action) {
    return event => {
      if (!event.isTrusted || !context().visible || !context().connected) return;
      void update();
      void action();
    };
  }
  $("drive-arm").onclick = press(() =>
    ["arming", "armed"].includes($("drive").dataset.state) ? controller.cancel() : controller.arm());
  $("drive-fire").onclick = press(controller.fire);
  $("drive-action").onchange = event => controller.choose(Number(event.target.value));
  // The Linux kiosk can legitimately be disconnected from every external
  // network. A new operator check may use a verified loopback socket.
  $("drive-refresh").onclick = () => { lostNetwork = false; void update(true); };
  $("drive-ack").onclick = event => {
    if (!event.isTrusted || !context().visible) return;
    controller.acknowledge();
    void update(true);
  };
  $("drive").addEventListener("keydown", event => {
    if (event.repeat && ["Enter", " "].includes(event.key)) event.preventDefault();
    if (event.key === "Escape") controller.cancel();
  });
  document.addEventListener("visibilitychange", () => update());
  window.addEventListener("offline", () => { lostNetwork = true; void update(); });
  window.addEventListener("online", () => { lostNetwork = false; void update(); });
  window.addEventListener("blur", () => controller.cancel("页面已失去焦点，请重新解锁。"));
  window.addEventListener("pagehide", () => { shown = false; void update(); });
  window.addEventListener("pageshow", () => { shown = true; void update(); });
  return {
    activate(visible) { active = visible; void update(); },
    update: () => { if (active) void update(); },
  };
}
