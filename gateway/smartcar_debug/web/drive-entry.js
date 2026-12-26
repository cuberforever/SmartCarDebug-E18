// Direct kiosk loads need only the command module and workspace snapshots.
// Returning to the workbench starts the normal application with fresh state.
async function openDrive() {
  document.body.dataset.page = "drive";
  document.title = "发车面板 · SmartCar";
  // Suppress the initial live grid at every breakpoint, before the first
  // snapshot, even on browsers that have no :has() support.
  const live = document.getElementById("live");
  if (live) live.hidden = true;
  const panel = document.getElementById("drive");
  panel.hidden = false;
  const {createDrivePanel} = await import("./triggers.js?v=3");
  let socket, snapshot, timer;
  let active = true;
  const drive = createDrivePanel({
    device: () => snapshot?.devices.find(unit => unit.device_id === snapshot.selected),
    instance: () => snapshot?.instance_id,
    workspaceRevision: () => snapshot?.revision,
    connected: () => !!snapshot && socket?.readyState === WebSocket.OPEN,
  });

  function connect() {
    if (!active) return;
    const url = new URL("./api/v1/events?status_only=1", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const current = socket = new WebSocket(url);
    current.onmessage = event => {
      // Legacy gateways may stream binary readings as well.
      if (current !== socket || typeof event.data !== "string") return;
      const next = JSON.parse(event.data);
      if (next.type !== "snapshot" || !Array.isArray(next.devices)) return;
      snapshot = next;
      drive.update();
    };
    current.onclose = () => {
      if (current !== socket) return;
      snapshot = null;
      drive.update();
      if (active) timer = setTimeout(connect, 1000);
    };
  }
  function leave() {
    active = false;
    drive.activate(false);
    clearTimeout(timer);
    socket?.close();
  }
  const back = document.getElementById("drive-back");
  if (back) {
    back.onclick = () => {
      leave();
      history.replaceState(null, "", location.pathname + location.search + "#live");
      location.reload();
    };
    window.addEventListener("hashchange", () => {
      if (location.hash !== "#drive") { leave(); location.reload(); }
    });
  } else {
    // The standalone Edge page has no other views. A history navigation
    // still resets a pending unlock, just like leaving the Host panel.
    window.addEventListener("hashchange", () => {
      drive.activate(false);
      if (active) drive.activate(true);
    });
  }
  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", event => {
    if (!event.persisted) return;
    active = true;
    snapshot = null;
    drive.activate(true);
    connect();
  });
  drive.activate(true);
  connect();
}

openDrive().catch(error => {
  console.error(error);
  document.getElementById("drive-feedback").textContent = "无法加载发车面板，指令已锁定。请检查网关连接后刷新。";
  document.getElementById("drive-refresh").onclick = () => location.reload();
});
