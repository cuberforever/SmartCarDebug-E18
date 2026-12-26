const vscode = require("vscode");
const { readFile } = require("node:fs/promises");
const { createSocket } = require("node:dgram");

function requireLogFirmware(view) {
  if (!view.online) throw new Error("设备已离线。请先在 SmartCar 中连接设备。");
  if (!view.supported) throw new Error("当前固件未启用 LOG。请检查固件的 AGENT_ENABLE_LOG 设置及日志移植接口。");
}

function requireCatalog(view) {
  requireLogFirmware(view);
  if (!view.sites.length) throw new Error("尚未导入当前固件的日志目录。请用「SmartCar: 导入日志目录」选择与当前 AXF 配套的 JSON。");
}

const {sourcePath: logPath, matchesSource} = require("./source-paths");

// Bind a directory to both the running firmware and the exact selected AXF.
async function matchingCatalog(files,build,artifact) {
  if(!build || !artifact)return;
  for(const file of files){
    try {
      const bytes=await readFile(file.fsPath);
      if(bytes.length>1048576)continue;
      const data=JSON.parse(bytes.toString("utf8").replace(/^\uFEFF/,""));
      if(data.format==="smartcar-log-index" && data.build_id===build &&
         data.artifact_sha256===artifact && data.sites?.some(site=>site.eligible))return data;
    }catch{ /* A build can be rewriting this file. Allow manual selection below. */ }
  }
}

function installLogs(context, ready, request, clientId, bridge = {}) {
  const output = vscode.window.createOutputChannel("MCU 日志");
  let timer, polling = false;
  const seen = new Set();
  let lastRenew = 0;
  let filter = "";
  let vofa;
  let vofaPort;
  let vofaSession;
  let selectedSites, session, deviceId, generation = 0;
  let notice = "", renewNotice = "";
  function stopVofa() {
    if (!vofa) return;
    vofa.close();
    vofa = undefined;
  }
  context.subscriptions.push(output, { dispose: () => { clearInterval(timer); stopVofa(); } });

  const read = (device) => request(`logs?${new URLSearchParams({ device_id: device, client_id: clientId })}`);
  const update = (view, action, fields = {}) => request("logs", { method: "POST", body: {
    action, client_id: clientId, device_id: view.device_id, session_id: view.session_id, ...fields,
  } });

  async function current() {
    await ready();
    const workspace = await request("workspace");
    if (!workspace.selected) throw new Error("请先在 SmartCar 中选择设备。");
    return read(workspace.selected);
  }

  async function confirmCatalog(previous) {
    // The QuickPick can outlive the selected device. Site IDs are local to a
    // catalog and may also exist on a completely different car or firmware.
    const fresh=await current();
    if (fresh.device_id!==previous.device_id || fresh.session_id!==previous.session_id ||
        fresh.build_id!==previous.build_id) throw new Error("日志设备或会话已切换，请重新选择。");
    requireLogFirmware(fresh);
    const signature=view=>JSON.stringify(view.sites.map(site=>
      [site.id,site.key,site.source,site.line,site.format]));
    if (signature(fresh)!==signature(previous)) throw new Error("日志目录已更新，请重新选择。");
    return fresh;
  }

  function stopTimer() {
    clearInterval(timer);
    timer = undefined;
  }

  function detach() {
    generation++;
    stopTimer();
    stopVofa();
    session = undefined;
    deviceId = undefined;
    notice = renewNotice = "";
  }

  async function show(view, reveal = true) {
    if (vofa && vofaSession !== view.session_id) stopVofa();
    const epoch = ++generation;
    session = view.session_id;
    deviceId = view.device_id;
    notice = renewNotice = "";
    stopTimer();
    lastRenew=0;
    seen.clear();
    output.clear();
    if (reveal) output.show(true);
    const target = view.device_id;
    const notify = (text) => {
      if (text === notice) return;
      notice = text;
      if (text) output.appendLine(text);
    };
    const poll = async () => {
      if (polling) return;
      polling = true;
      try {
        const latest = await read(target);
        if (epoch !== generation) return;
        if (latest.session_id !== session) {
          session = latest.session_id;
          if (vofa && vofaSession !== session) stopVofa();
          notify("设备会话已切换；日志输出会继续跟随当前订阅。");
        }
        if (!latest.supported) {
          notify("当前固件未启用 LOG。");
          return;
        }
        if (!latest.online) {
          notify("设备已离线；恢复后将继续输出日志。");
          return;
        }
        notice = "";
        const sites = new Map(latest.sites.map((site) => [site.id, `${site.source}:${site.line}`]));
        for (const row of latest.records) {
          const id = `${row.session_id}/${row.boot_id}/${row.revision}/${row.sequence}`;
          if (seen.has(id)) continue;
          if (seen.size >= 512) seen.delete(seen.values().next().value);
          seen.add(id);
          const line = `${(row.source_us / 1e6).toFixed(6)}s ${sites.get(row.site) ?? row.site} ${row.text}${row.truncated ? " …" : ""}`;
          if (!line.toLowerCase().includes(filter)) continue;
          output.appendLine(line);
          if (vofa && (!selectedSites || selectedSites.has(row.site))) {
            vofa.send(`${line}\n`, vofaPort, "127.0.0.1");
          }
        }
        if (latest.temporary.length && Date.now() - lastRenew > 5000) {
          try {
            await update(latest, "renew");
            if (epoch !== generation) return;
            lastRenew = Date.now();
            renewNotice = "";
          } catch (error) {
            if (epoch !== generation) return;
            const text = `日志续约失败：${error.message}（自动重试中）`;
            if (renewNotice !== text) {
              renewNotice = text;
              output.appendLine(text);
            }
          }
        }
      } catch (error) {
        if (epoch === generation) notify(`读取 MCU 日志失败：${error.message}（自动重试中）`);
      } finally {
        polling = false;
      }
    };
    timer = setInterval(poll, 500);
    await poll();
  }

  function add(name, run) {
    context.subscriptions.push(vscode.commands.registerCommand(`rt1064Agent.gateway.${name}`, async () => {
      try { await run(); }
      catch (error) { vscode.window.showErrorMessage(error.message); }
    }));
  }

  let importing;
  async function discover(view,d,index) {
    if(!view?.online || !view.supported || view.sites.length || !vscode.workspace.isTrusted ||
       !vscode.workspace.findFiles || !d?.active_index || d.active_index!==index?.digest ||
       view.device_id!==d.device_id || view.session_id!==d.session_id || view.build_id!==d.build_id)return view;
    const id=JSON.stringify([d.device_id,d.session_id,d.active_index]);
    if(importing?.id===id)return importing.task;
    const task=(async()=>{
      const files=await vscode.workspace.findFiles("**/*-log-index.json","**/{.git,node_modules,_local}/**",64);
      const catalog=await matchingCatalog(files,d.build_id,index.artifact);
      if(!catalog)return view;
      const snap=await request("workspace");
      const active=snap.devices.find(x=>x.device_id===snap.selected);
      if(!active?.online || id!==JSON.stringify([active.device_id,active.session_id,active.active_index]))
        throw new Error("当前设备或索引已切换，请重新选择日志");
      const latest=await read(d.device_id);
      if(latest.session_id!==view.session_id)throw new Error("日志会话已切换");
      if(latest.sites.length)return latest;
      return update(latest,"import",{index:catalog});
    })();
    importing={id,task};
    try{return await task;}finally{if(importing?.task===task)importing=undefined;}
  }

  async function importFile(view){
    requireLogFirmware(view);
    const files = await vscode.window.showOpenDialog({ canSelectMany: false, filters: {"日志目录": ["json"]}});
    if (!files?.length) return;
    const content = await readFile(files[0].fsPath);
    if (content.length > 1024 * 1024) throw new Error("日志目录超过 1 MiB");
    const index=JSON.parse(content.toString("utf8").replace(/^\uFEFF/, ""));
    const imported = await update(await confirmCatalog(view), "import", {index});
    vscode.window.showInformationMessage(`已导入 ${imported.sites.length} 个 LOG 调用点。`);
    return imported;
  }
  add("logImport", async()=>importFile(await current()));

  async function withCatalog(){
    let view=await current();
    requireLogFirmware(view);
    if(view.sites.length)return view;
    const snap=await request("workspace");
    const d=snap.devices.find(x=>x.device_id===snap.selected);
    if(d?.active_index && vscode.workspace.isTrusted){
      const index=await request("indexes/"+encodeURIComponent(d.active_index));
      view=await discover(view,d,index);
    }
    return view.sites.length?view:importFile(view);
  }

  add("logSelect", async () => {
    const view = await withCatalog();
    if(!view)return;
    requireCatalog(view);
    const active = new Set(view.temporary || []);
    const options = view.sites.map(site => ({ label: `${site.source}:${site.line}`, description: site.format,
      id: site.id, picked: active.has(site.id) }));
    const chosen = await vscode.window.showQuickPick(options, { canPickMany: true,
      placeHolder: "选择临时监听的日志调用点，设备复位后清除。可在监听面板中管理分组。" });
    if (!chosen) return;
    const fresh=await confirmCatalog(view);
    if (fresh.temporary.length !== active.size || fresh.temporary.some(id=>!active.has(id))) {
      throw new Error("临时日志监听已更新，请重新选择。");
    }
    const rules = fresh.temporary_rules || {};
    const updated = await update(fresh, "select", {
      sites: chosen.map((item) => item.id).sort((a, b) => a - b),
      period_ms: rules.period_ms ?? 100, alarm: rules.alarm ?? false,
    });
    await show(updated);
  });

  add("logAtCursor", async () => {
    const editor = vscode.window.activeTextEditor;
    if (!editor) throw new Error("请先打开源码中的 LOG 调用点。");
    const file = logPath(editor.document.uri.fsPath);
    const line = editor.selection.active.line + 1;
    const view = await withCatalog();
    if(!view)return;
    requireCatalog(view);
    const fileSites = view.sites.filter((site) => {
      const source = logPath(site.source);
      return matchesSource(file, source);
    });
    if (!fileSites.length) throw new Error("当前固件的日志目录中没有这个文件的调用点。请检查打开的源码是否与烧录时一致。");
    const matches = fileSites.filter((site) => site.line === line);
    const site = matches.length === 1 ? matches[0] : (await vscode.window.showQuickPick(
      (matches.length ? matches : fileSites).map((item) => ({label: `${item.source}:${item.line}`, description: item.format, site: item})),
      {placeHolder: "选择当前文件中已编译的 LOG 调用点", matchOnDescription: true},
    ))?.site;
    if (!site) return;
    const fresh=await confirmCatalog(view);
    const listening = fresh.temporary.includes(site.id);
    if (bridge.toggleLog) {
      await bridge.toggleLog(site.id, !listening, fresh);
      if (!listening) output.show(true);
      return;
    }
    const ids = new Set(fresh.temporary || []);
    if (listening) ids.delete(site.id); else ids.add(site.id);
    const rules = fresh.temporary_rules || {};
    const updated = await update(fresh, "select", {sites: [...ids].sort((a, b) => a - b),
      period_ms: rules.period_ms ?? 100, alarm: rules.alarm ?? false});
    if (!listening) await show(updated);
  });

  add("logShow", async () => show(await current()));
  add("logFilter", async () => {
    const query = await vscode.window.showInputBox({prompt: "筛选 MCU 日志内容或源码文件，留空显示全部", value: filter});
    if (query === undefined) return;
    filter = query.trim().toLowerCase();
    await show(await current());
  });
  async function toggleOutput(ids) {
    if (vofa) {
      stopVofa();
      vscode.window.showInformationMessage("已停止 VOFA+ 日志转发。");
      return;
    }
    const view = await current();
    if (!view.online || !view.supported) throw new Error("请先连接启用 LOG 的设备。");
    const port = vscode.workspace.getConfiguration("elfAddress").get("vofaLogPort", 9872);
    if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("日志 UDP 端口须在 1024–65535 之间。");
    selectedSites = ids ? new Set(ids) : undefined;
    const sender = createSocket("udp4");
    sender.on("error", (error) => {
      if (vofa === sender) stopVofa();
      output.appendLine(`VOFA+ 日志转发失败 ${error.message}`);
    });
    vofa = sender;
    vofaPort = port;
    vofaSession = view.session_id;
    await show(view);
    if (vofa) vscode.window.showInformationMessage(`VOFA+ RawData 日志已转发至 UDP ${port}。`);
  }
  add("vofaLogs", () => toggleOutput());
  add("logStop", async () => {
    detach();
    const view = await current();
    await update(view, "select", {sites: []});
  });
  return {
    read, update, discover, toggleOutput,
    follow(view) {
      if (timer && deviceId === view.device_id) return;
      return show(view, false);
    },
    get forwarding() { return !!vofa; },
    switchSession(id, nextDevice) {
      if (!timer || nextDevice === deviceId) return;
      detach();
      output.appendLine("设备已切换，日志输出已暂停。");
    },
    async toggle(view, id, persistent, enabled) {
      requireCatalog(view);
      const scheme = persistent ? view.active_scheme : undefined;
      if (persistent && !scheme) throw new Error("请先选定要保存的方案");
      const previous = (persistent ? view.schemes[scheme] : view.temporary_rules) || {};
      const ids = new Set(previous.sites || []);
      if (enabled) ids.add(id); else ids.delete(id);
      const result = await update(view, "select", {persistent,scheme,sites:[...ids],
        period_ms:previous.period_ms ?? 100,alarm:previous.alarm ?? false});
      if (enabled && session !== result.session_id) await show(result);
      return result;
    }
  };
}

module.exports = { installLogs, matchingCatalog };
