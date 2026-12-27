"use strict";

const os = require("node:os");
const path = require("node:path");
const fs = require("node:fs/promises");
const childProcess = require("node:child_process");
const api = require("./gateway-api");
const {resolveSetting, sourcePath} = require("./source-paths");

const supportsTriggers = health => health?.web_ui !== "off" &&
  Array.isArray(health?.capabilities) && health.capabilities.includes("triggers");

function validateHost(health, target, platform = process.platform) {
  if (health?.service === "smartcar-debug" && health.mode === "edge") {
    const panel = health.web_ui === "panel" ? "车载触屏面板仅在车端本机打开。" : "";
    throw new Error("端口 " + target.port + " 已由车端 Edge 使用。" + panel +
      "请为本机 Host 设置其他 gatewayPort，再从 SmartCar 选择“加入远程车端”。");
  }
  if (health?.service !== "smartcar-debug" || health.api_version !== 1 ||
      health.mode !== "host" || health.mcu_handshake !== "v2-direct") {
    throw new Error("端口 " + target.port + " 上的服务不是兼容的 SmartCar Host。请更新网关或更换端口。");
  }
  if (target.config && sourcePath(health.config_path, platform) !== sourcePath(target.config, platform)) {
    throw new Error("端口 " + target.port + " 上的 Host 使用了其他配置（" +
      (health.config_path || "未报告配置文件") + "）。请指向同一配置或更换端口。插件不会停止现有服务。");
  }
  return health;
}

async function pythonCandidates(configured, options) {
  const {platform, env, folder, trusted, readdir = fs.readdir} = options;
  const windows = platform === "win32";
  const paths = windows ? path.win32 : path.posix;
  const fromEnvironment = root => paths.join(root, ...(windows ? ["Scripts", "python.exe"] : ["bin", "python"]));
  const names = [];
  const custom = String(configured || "").trim();
  if (custom && custom !== "python") {
    names.push(/[\\/]/.test(custom) ? resolveSetting(custom, options) : custom);
  }
  if (env.VIRTUAL_ENV) names.push(fromEnvironment(env.VIRTUAL_ENV));
  if (trusted && folder) {
    names.push(fromEnvironment(paths.join(folder, ".venv")));
    // A release can be opened as a whole or directly in its Gateway folder.
    if (paths.basename(folder) !== "Gateway") {
      names.push(fromEnvironment(paths.join(folder, "Gateway", ".venv")));
    }
  }
  if (windows && env.LOCALAPPDATA) {
    const installs = paths.join(env.LOCALAPPDATA, "Programs", "Python");
    const entries = await readdir(installs, {withFileTypes: true}).catch(() => []);
    names.push(...entries.filter(entry => entry.isDirectory() && /^Python\d+$/.test(entry.name))
      .sort((a, b) => b.name.localeCompare(a.name, undefined, {numeric: true}))
      .map(entry => paths.join(installs, entry.name, "python.exe")));
  }
  names.push(...(windows ? ["python", "python3"] : ["python3", "python"]));
  return [...new Set(names)];
}

function timeoutFor(route, method) {
  if (route.startsWith("indexes/elf") || route.startsWith("indexes/edge/")) return 30000;
  return route === "edges" && method === "POST" ? 15000 : 4500;
}

// No VS Code or subprocess globals are needed in the tests. The transport owns
// only the loopback Host. Device selection and writes stay in GatewayWatch.
function createHostRuntime(vscode, adapters = {}) {
  const {workspace} = vscode;
  const {
    platform = process.platform, env = process.env, home = os.homedir(),
    execFile = childProcess.execFile, spawn = childProcess.spawn, access = fs.access,
    fetch = (...args) => globalThis.fetch(...args),
    delay = ms => new Promise(resolve => setTimeout(resolve, ms)),
  } = adapters;
  const config = () => workspace.getConfiguration("elfAddress");
  const paths = () => ({
    platform, env, home, folder: workspace.workspaceFolders?.[0]?.uri.fsPath,
    trusted: workspace.isTrusted === true, readdir: adapters.readdir,
  });
  const port = () => {
    const value = config().get("gatewayPort", 8765);
    if (!Number.isInteger(value) || value < 1024 || value > 65535) {
      throw new Error("请将 elfAddress.gatewayPort 设置为 1024 到 65535 之间的整数。");
    }
    return value;
  };
  const endpoint = () => "http://127.0.0.1:" + port();
  const target = () => ({
    url: endpoint(), port: port(), config: resolveSetting(config().get("gatewayConfig", ""), paths()),
  });
  const launches = new Map();

  async function request(route, {method = "GET", body, raw = false, url = endpoint(), timeout, headers = {}} = {}) {
    const response = await fetch(url + "/api/v1/" + route, {
      method, body: body != null && !raw ? JSON.stringify(body) : body,
      headers: body != null && !raw ? {...headers, "Content-Type": "application/json"} : headers,
      signal: AbortSignal.timeout(timeout ?? timeoutFor(route, method)),
      redirect: "error",
    });
    const result = await response.json().catch(() => null);
    if (!response.ok) throw api.failure(response.status, result?.detail, result);
    if (result === null) throw new Error("网关未返回 JSON，请核对端口。");
    return result;
  }

  async function checkHost(expected = target(), timeout) {
    let health;
    try {
      health = await request("health", {url: expected.url, timeout});
    } catch (error) {
      // A foreign HTTP server or a slow, running Host must never cause a
      // second start. Only absence of a listener permits automatic launch.
      if (error.cause?.code === "ECONNREFUSED" || error.code === "ECONNREFUSED") return undefined;
      if (error.name === "TimeoutError") throw new Error("本机网关响应超时，请检查服务状态。");
      throw error;
    }
    return validateHost(health, expected, platform);
  }

  async function gatewayPython(configured, {mcp = false, source = "", offline = false} = {}) {
    if (workspace.isTrusted !== true) throw new Error("请先信任工作区，再启动本机网关或 MCP。");
    const candidates = await pythonCandidates(configured, paths());
    // Probe the same isolated module search path as mcp-launch.py. An ambient
    // PYTHONPATH must not count as an installed MCP server. Resolve the actual
    // interpreter so a copied command also works outside VS Code's shell.
    const entry = mcp ? "smartcar_debug.mcp_server" :
      (offline ? "smartcar_debug.index" : "smartcar_debug.__main__");
    // Importing an empty package or finding a module does not prove its
    // dependencies are present. A partial installation should not win.
    const probe = [mcp ? "-I" : "-P", "-B", "-X", "utf8", "-c",
      "import sys; sys.path[:0] = sys.argv[1:]; import " + entry +
      "; print(sys.executable); sys.exit(sys.version_info < (3, 11))"];
    if (mcp && source) probe.push(path.join(source, "gateway"));
    for (const candidate of candidates) {
      if (workspace.isTrusted !== true) break;
      const found = await new Promise(resolve => execFile(candidate, probe,
        {windowsHide: true, timeout: 6000, encoding: "utf8"}, (error, stdout) => {
          const actual = mcp && typeof stdout === "string" && stdout.trim();
          resolve(error ? undefined : (actual && path.isAbsolute(actual) ? actual : candidate));
        }));
      if (found && workspace.isTrusted === true) return found;
    }
    throw new Error("找不到适用于" + (mcp ? " MCP " : "网关") +
      "的 Python 3.11+。请安装 smartcar-debug 或检查 elfAddress.agentPythonPath 和 .venv。");
  }

  async function inspectArtifact(file) {
    // No Host, serial port, Edge or HTTP client is involved in this path.
    const python = await gatewayPython(config().get("agentPythonPath", "python"), {offline: true});
    const args = ["-B", "-P", "-X", "utf8", path.join(__dirname,"offline-index.py"), file];
    const body = await new Promise((resolve,reject) => execFile(python,args,{
      windowsHide:true, encoding:"utf8", timeout:60000, maxBuffer:16 * 1024 * 1024,
    }, (error, stdout, stderr) => {
      if (error) {
        const reason = error.killed ? "解析超时" : error.code==="ERR_CHILD_PROCESS_STDIO_MAXBUFFER"
          ? "生成的索引过大" : String(stderr || "").trim().slice(0,500) || "Python 未能解析固件";
        reject(new Error(reason));
      } else resolve(stdout);
    }));
    let index;
    try { index = JSON.parse(body); } catch {}
    if (!Array.isArray(index?.variables) || !/^[a-f0-9]{64}$/.test(index.digest)) {
      throw new Error("本机解析器返回了无效索引，请检查 smartcar-debug 安装。");
    }
    return index;
  }

  async function launchHost(expected) {
    if (workspace.isTrusted === false) throw new Error("请先信任工作区，再启动本机网关。");
    if (expected.config) {
      try { await access(expected.config); }
      catch { throw new Error("Host 配置文件不存在或不可读：" + expected.config); }
    }
    const python = await gatewayPython(config().get("agentPythonPath", "python"));
    const args = ["-B", "-P", "-X", "utf8", "-m", "smartcar_debug", "--mode", "host",
      "--listen", "127.0.0.1", "--no-browser", "--port", String(expected.port)];
    if (expected.config) args.push("--config", expected.config);
    const child = spawn(python, args, {detached: true, windowsHide: true, stdio: "ignore"});
    let launchError;
    child.once("error", error => { launchError = error; });
    child.unref();
    for (let attempt = 0; attempt < 35; attempt++) {
      await delay(250);
      if (launchError) throw launchError;
      const health = await checkHost(expected, 1500);
      if (health) return health;
      if (child.exitCode != null) break;
    }
    throw new Error("Host 启动失败，请检查 Python 环境、TOML 配置和端口 " + expected.port + "。");
  }

  async function ready() {
    const expected = target();
    let health = await checkHost(expected);
    if (!health) {
      const key = JSON.stringify(expected);
      if (!launches.has(key)) launches.set(key, launchHost(expected).finally(() => launches.delete(key)));
      health = await launches.get(key);
    }
    if (JSON.stringify(expected) !== JSON.stringify(target())) throw new Error("网关设置已更改，请重新连接。");
    return health;
  }

  async function openWorkbench(drive = false) {
    const health = await ready();
    if (health.web_ui === "off") throw new Error("本机网关已关闭网页界面，请在 Host 上启用网页后重试。");
    if (!drive && health.web_ui === "panel") throw new Error("当前网关只提供触屏面板，请选择“触屏控制”。");
    if (drive && !supportsTriggers(health)) {
      throw new Error("当前网关未提供触屏控制，请升级网关后重试。");
    }
    // Opening this page cannot arm a device or send a command.
    const uri = vscode.Uri.parse(endpoint() + (drive ? "/#drive" : "/"));
    if (!await vscode.env.openExternal(uri)) throw new Error("浏览器未打开，请在本机访问 " + uri.toString());
  }

  return {endpoint, target, request, checkHost, gatewayPython, inspectArtifact, ready, openWorkbench};
}

module.exports = {createHostRuntime, pythonCandidates, supportsTriggers, validateHost, timeoutFor};
