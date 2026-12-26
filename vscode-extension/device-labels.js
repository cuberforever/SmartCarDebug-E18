"use strict";

const {registeredDevice} = require("./index-locations");

function transportLabel(device) {
  if (registeredDevice(device)) return device.source === "remote" ? "远程车端 · Linux 程序" : "Linux 本机程序";
  if (device?.source === "remote") {
    if (["serial","usb_cdc","uart","spi"].includes(device.source_transport)) return "远程车端 · MCU";
    return "远程车端";
  }
  switch (device?.transport) {
    case "serial": return "本机串口";
    case "spi": return "SPI";
    case "uart": return "UART";
    case "mock": return "模拟设备";
    default: return device?.transport || "本机设备";
  }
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
  if (health) {
    details.push(["Host " + (health.instance_id || "").slice(0, 8), "v" + (health.version || "?"),
      health.tls ? "HTTPS" : "HTTP", health.remote_ca ? "已加载远端 CA" : "未加载远端 CA"].join(" · "));
    if (health.config_path) details.push("配置文件 " + health.config_path);
  }
  if (error) details.push(error);
  details.push("点击管理本机设备和远程车端");
  return {text, tooltip: details.join("\n")};
}

module.exports = {statusBarState, transportLabel};
