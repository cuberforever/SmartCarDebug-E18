import {decodeImage, drawWave, receiveBatch} from "./telemetry.js?v=1";

// The event socket is shared by readings, waveforms, images and device updates.
// Closing the modal drops image demand and stops frame callbacks immediately.
export function createScope({$, state, device, palette, valuesFor, accept, onConnection}) {
  const dialog = $("wave-dialog");
  let socket, reconnectTimer;
  let active = true;
  let paused = false;
  let frame = null;
  let accepting = false;

  function invalidate() {
    if (!dialog.open || document.hidden || frame !== null) return;
    frame = requestAnimationFrame(() => {
      frame = null;
      if (!dialog.open || document.hidden) return;
      drawWave({
        canvas: $("wave"), empty: $("wave-empty"), plots: valuesFor("plots"), palette,
        histories: state.histories.get(device()?.device_id),
        span: Number($("span").value) * 1_000_000,
        scale: Math.min(devicePixelRatio, 2),
      });
    });
  }

  function imageIntent() {
    const target = device();
    const enabled = Boolean(dialog.open && $("image-on").checked && !document.hidden &&
      target?.image && target.online && socket?.readyState === WebSocket.OPEN);
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({image_device: enabled ? target.device_id : null}));
    }
    $("image").hidden = !enabled;
    if (!enabled) $("image-time").value = "";
  }

  function setDevice(changed) {
    $("image-on").disabled = !device()?.image || !device()?.online;
    if (changed) {
      const image = $("image");
      image.getContext("2d").clearRect(0, 0, image.width, image.height);
      $("image-time").value = "";
      imageIntent();
    }
  }

  function drawImage(header, buffer) {
    const canvas = $("image");
    if (canvas.hidden || paused || !dialog.open || !device()?.online) return;
    const image = decodeImage(header, buffer, device().device_id);
    if (!image) return;
    const {width, height, stride, format, micros, pixels} = image;
    if (canvas.width !== width) canvas.width = width;
    if (canvas.height !== height) canvas.height = height;
    const ctx = canvas.getContext("2d");
    const rgba = ctx.createImageData(width, height);
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        const value = format === 1 ? pixels[y * stride + x] :
          ((pixels[y * stride + (x >> 3)] >> (7 - (x & 7))) & 1) * 255;
        const offset = 4 * (y * width + x);
        rgba.data[offset] = rgba.data[offset + 1] = rgba.data[offset + 2] = value;
        rgba.data[offset + 3] = 255;
      }
    }
    ctx.putImageData(rgba, 0, 0);
    $("image-time").value = "采集时刻 " + (micros / 1000000).toFixed(3) + " s";
  }

  function subscribe() {
    if (!active) return;
    const url = new URL("./api/v1/events", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const current = socket = new WebSocket(url);
    socket.binaryType = "arraybuffer";
    socket.onmessage = message => {
      if (current !== socket) return;
      if (typeof message.data === "string") {
        // A TCP reconnect does not establish identity. Wait for the new snapshot.
        const next = JSON.parse(message.data);
        accepting = true;
        accept(next);
        onConnection();
      } else if (accepting && receiveBatch(state, message.data, paused, drawImage)) {
        invalidate();
      }
    };
    socket.onopen = imageIntent;
    socket.onclose = () => {
      if (current !== socket) return;
      accepting = false;
      onConnection();
      $("connection").classList.remove("online");
      state.values.clear();
      state.histories.clear();
      invalidate();
      setDevice(true);
      $("connection").value = "网关连接中断，正在重连";
      reconnectTimer = setTimeout(subscribe, 1000);
    };
  }

  $("open-wave").onclick = () => {
    dialog.showModal();
    imageIntent();
    invalidate();
  };
  $("close-wave").onclick = () => dialog.close();
  dialog.addEventListener("close", () => {
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    imageIntent();
  });
  $("pause").onclick = () => {
    paused = !paused;
    $("pause").textContent = paused ? "继续显示" : "暂停显示";
    $("pause").setAttribute("aria-pressed", String(paused));
    invalidate();
  };
  $("image-on").onchange = imageIntent;
  document.addEventListener("visibilitychange", () => { imageIntent(); invalidate(); });
  $("span").onchange = invalidate;
  window.addEventListener("resize", invalidate);
  // Release the stream on reload or history navigation. A bfcache restoration
  // must await a fresh device snapshot before accepting any new samples.
  window.addEventListener("pagehide", () => {
    active = accepting = false;
    clearTimeout(reconnectTimer);
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    const departing = socket;
    socket = null;
    departing?.close?.();
    state.values.clear();
    state.histories.clear();
  });
  window.addEventListener("pageshow", event => {
    if (!event.persisted) return;
    active = true;
    subscribe();
  });

  return {
    subscribe, setDevice, invalidate,
    get connected() { return accepting && socket?.readyState === WebSocket.OPEN; },
  };
}
