"use strict";

const {registeredDevice} = require("./index-locations");

function transportLabel(device) {
  if (registeredDevice(device)) return device.source === "remote" ? "远程车端 · Linux 程序" : "Linux 本机程序";
  const remote = device?.source === "remote" || device?.transport === "remote";
  const bus = device?.source_transport || device?.transport;
  const name = {serial:"串口", usb_cdc:"USB CDC", uart:"UART", spi:"SPI"}[bus];
  if (remote) return name ? "远程车端 · MCU · " + name : "远程车端";
  if (bus === "mock") return "模拟设备";
  return name ? (bus === "serial" ? "本机串口" : "本机 · " + name) : bus || "本机设备";
}

function sampleBudget(device) {
  const budget = device?.link_budget;
  if (!budget || !device.online) return;
  const bus = budget.transport || device.source_transport || device.transport;
  if (bus !== "uart" && bus !== "spi") return;
  const valid = n => Number.isFinite(n) && n >= 0;
  const fmt = n => n.toLocaleString("en-US", {maximumFractionDigits: 2});
  const rate = bus === "uart"
    ? (valid(budget.baud) ? budget.baud + " baud · 8N1" : "")
    : [valid(budget.speed_hz) && (budget.speed_hz >= 1000000
      ? fmt(budget.speed_hz / 1000000) + " MHz" : fmt(budget.speed_hz / 1000) + " kHz"),
      valid(budget.poll_us) && "轮询 " + fmt(budget.poll_us) + " µs"].filter(Boolean).join(" · ");
  const usage = (used, limit, unit) => !valid(used) ? "" :
    fmt(used) + (valid(limit) ? " / " + fmt(limit) : "") + " " + unit;
  const used = [usage(budget.sample_bytes_per_second, budget.max_bytes_per_second, "B/s"),
    usage(budget.sample_frames_per_second, budget.max_frames_per_second, "帧/s")].filter(Boolean).join(" · ");
  const free = valid(budget.utilization) ? Math.max(0, 100 * (1 - budget.utilization)) : null;
  const remaining = free == null ? "" : "采样余量 " + (free > 0 && free < 0.1 ? "<0.1" : fmt(free)) + "%";
  return {rate, used, remaining, low: free != null && free <= 10};
}

function statusBarState({device, health, connecting, error}) {
  const name = device?.name || device?.device_id || "";
  const short = name.match(/\bCOM\d+\b/i)?.[0] || name.match(/\/dev\/tty[^\s/]+/)?.[0] || name;
  const label = short.length > 28 ? short.slice(0, 27) + "…" : short;
  const protocol = device?.protocol ? " · v" + device.protocol : "";
  const text = connecting ? "$(sync~spin) 正在连接" :
    device?.online ? "$(plug) " + label + protocol :
    label ? "$(debug-disconnect) " + label + " · 离线" :
    health ? "$(plug) 选择设备" : "$(plug) 连接网关";
  const details = [];
  if (name) {
    details.push(name + " · " + transportLabel(device), device.online ?
      (registeredDevice(device) ? "索引由车控程序注册" : device.active_index ? "索引已绑定" : "请导入或绑定固件索引") : "设备离线");
  }
  const budget = sampleBudget(device);
  if (budget) {
    const info = [budget.rate, budget.remaining].filter(Boolean).join(" · ");
    if (info) details.push(info);
    if (budget.used) details.push("采样用量 " + budget.used);
  }
  if (health) {
    details.push(["Host " + (health.instance_id || "").slice(0, 8), "v" + (health.version || "?"),
      health.tls ? "HTTPS" : "HTTP", health.remote_ca ? "已加载远端 CA" : "未加载远端 CA"].join(" · "));
    if (health.config_path) details.push("配置文件 " + health.config_path);
  }
  if (error) details.push(error);
  details.push("点击管理本机设备和远程车端");
  return {text, tooltip: details.join("\n")};
}

module.exports = {statusBarState, transportLabel, sampleBudget};
