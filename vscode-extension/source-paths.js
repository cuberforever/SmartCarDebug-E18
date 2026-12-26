"use strict";

const path = require("node:path");

// DWARF and LOG catalogs can be produced on a different OS from the editor.
// Normalize separators on both sides, but never fold names on a Linux host.
function sourcePath(file, platform = process.platform) {
  const normalized = path.posix.normalize(String(file ?? "").replaceAll("\\", "/"));
  if (normalized === ".") return "";
  return platform === "win32" ? normalized.toLowerCase() : normalized;
}

function matchesSource(file, source, platform = process.platform) {
  const candidate = sourcePath(file, platform);
  const expected = sourcePath(source, platform);
  return !!expected && (candidate === expected || candidate.endsWith("/" + expected));
}

function resolveSetting(value, {folder, home, platform = process.platform}) {
  const paths = platform === "win32" ? path.win32 : path.posix;
  const workspacePrefix = "$" + "{workspaceFolder}";
  let setting = String(value ?? "").trim();
  if (!setting) return "";
  if (setting === "~" || /^~[\\/]/.test(setting)) {
    setting = paths.join(home, setting.slice(1));
  } else if (setting === workspacePrefix || setting.startsWith(workspacePrefix + "/") ||
             setting.startsWith(workspacePrefix + "\\")) {
    if (!folder) throw new Error("当前没有打开工作区，请改用绝对路径。");
    setting = paths.join(folder, setting.slice(workspacePrefix.length));
  }
  if (!paths.isAbsolute(setting) && !folder) {
    throw new Error("请先打开工作区，或在 SmartCar 设置中填写绝对路径。");
  }
  return paths.resolve(folder || "", setting);
}

module.exports = {sourcePath, matchesSource, resolveSetting};
