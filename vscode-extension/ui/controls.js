"use strict";

// Stateless DOM factories. Each Webview supplies its own state and host API.
// None of the controls has network, filesystem, or VS Code access.
window.createSmartCarControls = function({box, el, button, field, hint, check}) {
  function sampleAge(age) {
    if (age == null || !Number.isFinite(Number(age))) return "";
    return "距上次采样 " + (age >= 1000 ? (age / 1000).toFixed(1)+" s" : Math.round(age)+" ms");
  }

  function buildTools(s) {
    const mode = s.importAfterBuild === "auto" ? "自动导入电脑" :
      s.importAfterBuild === "off" ? "已关闭" : "提示导入";
    const restricted = s.trusted === false;
    const trustedTip = "请先信任工作区，再检测编译产物或更改导入设置";
    const latestTip = s.online && s.status?.source === "remote"
      ? "导入最新的 ELF 或 AXF，可同时将索引同步到当前远程 MCU。固件匹配后再确认绑定"
      : "导入工作区最新的 ELF 或 AXF 到电脑，连接匹配的 MCU 后可确认绑定";
    const latest = button("导入最新产物","importLatest",
      s.online && !s.bound ? "primary" : "secondary",
      restricted ? trustedTip : latestTip, restricted || s.connecting);
    const settings = button("编译后 · "+mode,"configureBuildImport","link",
      restricted ? trustedTip : "编译后导入设置，当前为"+mode+"。点击选择此工程的导入方式",restricted);
    return box("tools connection-actions",latest,settings);
  }

  function manualTools(s) {
    const row = box("tools connection-actions",
      button("手动导入","import","link","选择 ELF 或 AXF 导入网关",s.connecting),
      button("离线查看 ELF","inspectArtifact","link","在本机查看 ELF、AXF 或地址索引，无需连接设备"));
    if (s.online) row.append(button("绑定索引","bindIndex","link","选择已导入的匹配索引",s.connecting));
    return row;
  }

  function connectionPanel(s, local, saveView) {
    const t = s.status || {};
    const wrap = box("connect");
    const title = s.device || (s.connected ? "选择调试设备" : "连接 SmartCar");
    const state = s.connecting ? "连接中" : !s.online ? (s.device ? "离线" : s.connected ? "待选择" : "网关未连接") :
      t.sample === "stale" ? "采样停滞" : t.sample === "idle" ? "在线 · 空闲" : "在线";
    const badge = el("span", "connection-state " + (s.online ? t.sample === "stale" ? "warning" : "ok" : "hint"), state);
    badge.setAttribute("role","status");
    wrap.append(box("device-head",el("strong","device-name",title),badge));
    if (s.device) {
      const age = hint(sampleAge(t.age));
      age.dataset.age = "1";
      const transport = s.transportLabel || (t.source === "remote" ? "远程车端" : t.transport || "本机设备");
      wrap.append(box("tools device-state",hint(transport + (s.protocol ? " · v" + s.protocol : "")),age));
      const budget = s.online && s.linkBudget;
      if (budget?.rate || budget?.remaining) {
        const line = el("div",budget.low ? "hint warning" : "hint",
          [budget.rate,budget.remaining].filter(Boolean).join(" · "));
        if (budget.used) line.title = "采样用量 " + budget.used;
        wrap.append(line);
      }
    }
    const actions = box("tools connection-actions");
    if (!s.device) {
      actions.append(button("扫描串口","connect","primary","扫描本机串口，可选 USB CDC 或 UART 8N1",s.connecting),
        button("加入远程车端","joinEdge","secondary","添加或连接已保存的车端网关",s.connecting));
      if (s.connected) actions.append(button("选择设备","select","link","切换到已知设备"));
    } else {
      if (!s.online) actions.append(button("重新连接","device","primary","重连 "+s.device,s.connecting));
      actions.append(button("切换设备","select","link","选择其他设备或重连离线设备",s.connecting),
        button("管理连接","portMenu","link","连接 USB CDC 或 UART、加入车端或断开当前设备",s.connecting));
    }
    const error = s.connectionError || t.error;
    if (error) wrap.append(el("div","connection-error",error));
    if (!s.connected || error) actions.append(button("网关设置","settings","link","配置 Python、网关端口与 TOML 文件"));
    wrap.append(actions);
    if (!s.registered) {
      const tools = buildTools(s);
      const summary = !s.bound && s.buildImportSummary
        ? el("div","hint build-import-status",s.buildImportSummary) : null;
      if (summary) summary.setAttribute("role","status");
      if (s.online && !s.bound) {
        wrap.append(box("index-needed",summary || hint("导入当前固件并绑定索引后即可监听变量。"),tools,manualTools(s)));
      } else {
        wrap.append(tools);
        if (!s.online) wrap.append(manualTools(s));
        if (summary) wrap.append(summary);
      }
    }
    if (!s.device) return wrap;

    const details = el("details","metadata");
    details.open = !!local.details;
    details.ontoggle = () => {
      if (details.isConnected === false) return;
      local.details = details.open;
      saveView();
    };
    const source = s.registered ? (s.bound ? "程序已注册变量" : "等待程序注册") : s.bound ? "索引已绑定" : t.index || "未绑定索引";
    details.append(el("summary","","设备详情 · " + source));
    const rows = {
      "连接方式":s.transportLabel || t.transport, "网关":t.mode, "链路":t.link, "采样":t.sample, "托管":t.managed,
      "采样用量":s.online ? s.linkBudget?.used || undefined : undefined,
      "暂停":t.paused == null ? null : t.paused ? "是" : "否",
      "下次重试":t.retry ? new Date(t.retry).toLocaleString() : null,
      "降级原因":t.reason, "索引":t.digest, "构建":t.build, "能力":(t.capabilities || []).join(" · ")
    };
    for (const [key,value] of Object.entries(rows)) {
      if (value != null && value !== "") details.append(box("meta",hint(key),el("span","",value)));
    }
    if (s.recovery) {
      const r = s.recovery;
      details.append(box("meta",hint("上次重连"),el("span","",[r.state,r.paused==null?"":r.paused?"已暂停":"未暂停",
        r.retry && new Date(r.retry).toLocaleString(),r.error].filter(Boolean).join(" · "))));
    }
    if (s.online) {
      details.append(box("tools detail-actions",
        button("重新连接","reconnect","link","重新建立设备会话",s.connecting),button("网关设置","settings","link")));
    }
    if (s.registered) {
      details.append(hint("索引由 Linux 车控程序注册。槽位编号仅用于定位变量，不提供原生地址。"),
        button("离线查看 ELF","inspectArtifact","link","仅用于源码查看，不会替换设备索引"));
    } else if (s.online && s.bound) details.append(manualTools(s));
    wrap.append(details);
    return wrap;
  }

  function webLinks(status) {
    const links = box("tools web-links");
    if (status?.web_ui === "off") return links;
    if (status?.web_ui !== "panel")
      links.append(button("网页工作台","open","external","在浏览器打开本机 Host 工作台"));
    if (Array.isArray(status?.capabilities) && status.capabilities.includes("triggers")) {
      links.append(button("触屏控制","openDrive","external","仅打开本机控制页。车载面板请在车端屏幕打开。解锁后才能发送指令"));
    }
    return links;
  }

  function listFilter(kind, entries, filters) {
    const label = kind === "watch" ? "筛选变量" : "筛选日志";
    const input = field(filters[kind],label);
    input.type = "search";
    input.placeholder = kind === "watch" ? "变量名、文件或分组" : "文件、日志内容或分组";
    input.dataset.filter = kind;
    const count = hint("");
    count.setAttribute("role","status");
    const clear = button("清除",reset,"link","清除"+label);
    const apply = () => {
      filters[kind] = input.value;
      const tokens = input.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
      let visible = 0;
      for (const [node, haystack] of entries) {
        node.hidden = !tokens.every(token => haystack.includes(token));
        if (!node.hidden) visible++;
      }
      count.textContent = visible ? visible+" / "+entries.length : "无匹配";
      clear.hidden = !input.value;
    };
    function reset() { input.value = ""; apply(); input.focus(); }
    input.oninput = apply;
    input.onkeydown = event => {
      if (event.key === "Escape" && !event.isComposing) {
        event.preventDefault(); reset();
      }
    };
    apply();
    const search = box("tools list-filter",input,count,clear);
    search.setAttribute("role","search");
    search.setAttribute("aria-label",label);
    return search;
  }

  function logRateControl({id, label, period, alarm, disabled, group}, {logDrafts, revisions, draw, send}) {
    const current = logDrafts.get(id) || {period:String(period ?? 100), alarm:!!alarm};
    const input = field(current.period, group ? "日志组周期" : "临时日志周期");
    input.type="number";
    input.min=1; input.max=65535; input.step=1;
    input.disabled=disabled;
    const valid = () => /^\d+$/.test(current.period) && +current.period >= 1 && +current.period <= 65535;
    const sendSettings = () => {
      if (disabled || !valid()) return;
      const payload = {period:Number(current.period), alarm:current.alarm, ...current.stamp};
      if (group) send("logSaveGroup",{...payload,group:group.id});
      else send("logTempSettings",payload);
    };
    const apply = button(group ? "应用本组设置" : "应用临时设置",sendSettings,group ? "primary" : "link",
      group ? "只修改所选日志组的周期和告警，保留成员和临时监听" : "只修改临时监听的周期和告警，保留分组",disabled || !valid());
    const remember = () => {
      current.stamp ??= revisions();
      logDrafts.set(id,current);
      apply.disabled = disabled || !valid();
      input.setAttribute("aria-invalid",String(!valid()));
    };
    input.oninput = () => { current.period = input.value; remember(); };
    input.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing) sendSettings();
      if (event.key === "Escape") {logDrafts.delete(id);draw();}
    };
    const alarmBox = check(group?"告警":"临时告警",current.alarm,on=>{current.alarm=on;remember();},disabled);
    return box("log-controls",hint(label),group?.select,box("tools log-period",input,hint("ms")),alarmBox,apply);
  }

  return {sampleAge, connectionPanel, listFilter, webLinks, logRateControl};
};
