import {drawTrend} from "./telemetry.js?v=1";
import {flashRows} from "./flash-manager.js?v=6";

import {watchSources} from "./workspace-client.js?v=2";

export function createWatchPanel({ui, workspace, annotations, plans, permissions, palette, active: isLive}) {
  const {$, button, element, run, notice, readTab, saveTab} = ui;
  const {state, device, deviceSchemes, valuesFor, watchSession, temporaryWatch, watchDrafts, api, mutate} = workspace;
  const {annotationForIndex, symbolLabel, watchValue} = annotations;
  const {hasGroups, groupKey, editMembership, changeSource, setVariableWatch} = plans;
  const {needsControl, updateWriteAccess, writeAccess} = permissions;
  let watchSignature;
  let flashScope = "", flashRequest = 0, savedFlash = null;
  function flashSelection(draft, key) {
    return draft.flash ?? (savedFlash?.has(key) === true);
  }

  async function syncFlash(d, index, scope) {
    const request = ++flashRequest;
    savedFlash = null;
    flashScope = scope;
    if (!scope) return;
    try {
      const ledger = await api("flash?" + new URLSearchParams({device_id:d.device_id}));
      if (request !== flashRequest || ledger.device_id !== d.device_id || ledger.build_id !== d.build_id) return;
      const {boot, rows} = flashRows(ledger, d, index);
      if (!boot && (ledger.boot_list || !Array.isArray(ledger.records))) return;
      savedFlash = new Map(rows.filter(row => !row.issue).map(row => [row.key, {value:row.value, verified:!!boot}]));
    } catch {
      // Unknown is distinct from a confirmed empty list.
      if (request !== flashRequest) return;
    }
    renderWatch();
  }

  function renderWatch() {
    const target = $("watch");
    const selected = device();
    const variables = state.activeIndex?.variables || [];
    const temporary = temporaryWatch.get(watchSession(selected)) || {};
    const plans = deviceSchemes(selected);
    const {persistent, legacy, watch, keys} = watchSources(plans, temporary, valuesFor("watch"));
    const plots = valuesFor("plots");
    const active = plans.active;
    const annotationSignature = Object.keys({...watch, ...plots}).map((key) => {
      const annotation = annotationForIndex(state.activeIndex?.digest, key);
      return [key, annotation?.revision || 0, annotation?.display_name || "", annotation?.unit || "",
        Array.isArray(annotation?.tags) ? annotation.tags : []];
    });
    const scope = selected?.online && selected.param_flash && state.activeIndex && isLive() &&
        Object.keys(watch).length ? JSON.stringify([watchSession(), selected.build_id, selected.active_index,
          Object.values(selected.writes || {}).filter(w => w.flash).map(w => [w.request_id, w.flash])]) : "";
    if (scope !== flashScope) void syncFlash(selected, state.activeIndex, scope);
    const signature = JSON.stringify([savedFlash && [...savedFlash], state.snapshot?.mcp_allowed?.[selected?.device_id], selected?.device_id, selected?.session_id, selected?.online, selected?.min_period,
      selected?.source, selected?.param_flash, state.activeIndex?.digest, watch, temporary, legacy, active, plans.groups, plots, selected?.writes,
      annotationSignature]);
    if (signature === watchSignature) return;
    watchSignature = signature;
    target.replaceChildren();
    $("watch-access").hidden=!(needsControl(selected)||selected?.param_flash)||!Object.keys(watch).length;
    updateWriteAccess();
    $("watch-count").value = `${keys.length} 个变量`;
    const variablesByKey = new Map(variables.map(variable => [variable.key, variable]));
    if (!keys.length || !variables.length) {
      const empty = element("div", "empty");
      const ready = selected?.online && selected.active_index && variables.length;
      empty.append(element("strong", "", ready ? "还没有监听变量" :
        !selected?.online ? "等待设备连接" : !selected.active_index ? "请先绑定固件索引" : "正在加载变量…"));
      if (ready) {
        empty.append(element("span", "", "勾选变量即可查看实时读数，也可以启用已保存的分组。"));
        empty.append(button("查找变量", () => { $("query").focus(); $("query").select(); }));
      } else if (!selected?.online || !selected.active_index) {
        empty.append(button("打开连接与固件", () => {
          $("setup").open = true;
          $("setup").querySelector("summary").focus();
        }));
      }
      target.append(empty);
    }
    for (const key of keys) {
      const variable = variablesByKey.get(key) || {name:key+" · 索引未匹配"};
      const memberships = persistent.get(key)?.groups || [];
      const temporaryPeriod = temporary[key];
      const legacyPeriod = legacy[key];
      const annotation = annotationForIndex(state.activeIndex?.digest, key);
      const row = document.createElement("article");
      const heading = document.createElement("div");
      heading.className = "watch-heading";
      const title = document.createElement("div");
      title.className = "watch-title";
      const name = document.createElement("strong");
      const annotationName = annotation && typeof annotation.display_name === "string" ? annotation.display_name : "";
      name.textContent = annotationName || variable.name;
      title.append(name);
      if (annotationName && annotationName !== variable.name) {
        const original = document.createElement("span");
        original.className = "watch-raw";
        original.textContent = variable.name;
        original.title = "原始符号名";
        title.append(original);
      }
      if (annotation && typeof annotation.unit === "string" && annotation.unit) {
        const unit = document.createElement("span");
        unit.className = "watch-unit";
        unit.textContent = `单位 ${annotation.unit}`;
        unit.title = "物理单位（来自变量标注；不使用索引的 unit 字段）";
        title.append(unit);
      }
      if (annotation && typeof annotation.description === "string" && annotation.description) {
        title.title = annotation.description;
      }
      const value = document.createElement("output");
      value.dataset.key = key;
      value.textContent = watchValue(key, state.values.get(selected.device_id)?.get(key));
      const source = element("small","watch-source",[
        ...memberships.map(group => group.name),
        Number.isInteger(temporaryPeriod) ? "手动临时" : "",
        Number.isInteger(legacyPeriod) ? "旧监听" : "",
      ].filter(Boolean).join(" · "));
      const manual=Number.isInteger(temporaryPeriod);
      const remove=button(manual?"移除手动监听":memberships.length?"移出分组":"移除监听",async()=>{
        if(manual)return setVariableWatch(key,false);
        if(!memberships.length)return changeSource(key,"legacy",null);
        if(memberships.length>1)return editMembership(key,variable.name);
        const group=memberships[0];
        if(confirm("从分组「"+group.name+"」移除 "+variable.name+"？这会修改已保存的方案。"))
          await changeSource(key,groupKey(group),null);
      },!selected.online);
      remove.className="danger-text remove-watch";
      remove.title=manual?"取消手动监听，保留分组":memberships.length?"修改已保存的分组成员":"移除旧监听";
      const trace = element("canvas", "trend");
      trace.width = 168;
      trace.height = 48;
      trace.dataset.trend = key;
      trace.title = "最近 64 个采样点 · 独立缩放 · 随波形暂停";
      trace.setAttribute("role", "img");
      trace.setAttribute("aria-label", variable.name + " 采样趋势");
      heading.append(title, source, trace, value, remove);
      const fields = document.createElement("div");
      fields.className = "watch-fields";
      const actions = document.createElement("div");
      actions.className = "row watch-actions";
      if (active && hasGroups(plans)) {
        const membership = button("分组", () => editMembership(key, variable.name), !selected.online);
        heading.insertBefore(membership, remove);
      }
      const draft = watchDrafts.get(key) || {};
      watchDrafts.set(key, draft);

      const confirmBox = document.createElement("div");
      confirmBox.className = "write-confirm";
      confirmBox.hidden = true;
      const periodLabel=element("label","","周期 (ms)");
      const periodInput=element("input","source-period");
      Object.assign(periodInput,{type:"number",min:selected.min_period||1,max:65535,required:true,
        disabled:!selected.online||(!manual&&memberships.length>1),value:draft.period??temporaryPeriod??watch[key]});
      periodInput.setAttribute("aria-label",variable.name+" 监听周期");
      const apply=button("应用周期",async()=>{
        if(!periodInput.reportValidity())return;
        const period=Number(periodInput.value);
        if(period===(temporaryPeriod??watch[key]))return;
        if(manual){
          await changeSource(key,"temporary",period);
        }else if(memberships.length===1){
          await changeSource(key,groupKey(memberships[0]),period);
        }else if(Number.isInteger(legacyPeriod)){
          await mutate("watch",{key,period,scheme:plans.active||undefined});
        }else throw new Error("监听来源已变化，请刷新");
        delete draft.period;
      },!selected.online);
      apply.disabled=periodInput.disabled;
      apply.className="apply-period";
      periodInput.oninput=()=>{draft.period=periodInput.value;};
      periodInput.onkeydown=e=>{if(e.key==="Enter")apply.click();};
      periodLabel.append(periodInput);
      fields.append(periodLabel,apply);
      if (variable.writable) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "text";
        input.autocomplete = "off";
        input.value = draft.value ?? "";
        input.placeholder = "输入目标值";
        input.setAttribute("aria-label", `${variable.name} 目标值`);
        input.oninput = () => { draft.value = input.value; confirmBox.hidden = true; };
        label.append("新数值", input);
        input.disabled=!selected.online;
        fields.append(label);
        const permission = document.createElement("label");
        permission.className = "check";
        const mcp = document.createElement("input");
        mcp.dataset.permission = "mcp";
        mcp.type = "checkbox";
        mcp.checked = state.snapshot.mcp_allowed?.[selected.device_id]?.[selected.active_index]?.[variable.key] === true;
        mcp.onchange = () => run(async () => {
          mcp.disabled = true;
          try {
            await mutate("mcp_permission", {
              index: selected.active_index, key: variable.key, allowed: mcp.checked,
            });
          } catch (error) {
            mcp.checked = !mcp.checked;
            throw error;
          } finally {
            mcp.disabled = false;
          }
        });
        permission.title = "允许 MCP 写入 RAM 并按需保存到 Flash。按设备和固件索引保存授权，取消勾选可撤销";
        permission.append(mcp, " 允许 MCP 修改");
        actions.append(permission);
        if (selected.param_flash) {
          const flashLabel = document.createElement("label");
          flashLabel.className = "check";
          const flash = document.createElement("input");
          flash.type = "checkbox";
          const saved = savedFlash?.get(key);
          flash.dataset.permission = "flash";
          flash.checked = flashSelection(draft, key);
          flash.indeterminate = !savedFlash && draft.flash === undefined;
          flashLabel.title = (saved ? (saved.verified ? "MCU 启动覆盖列表" : "网关保存记录") :
            (savedFlash ? "未在保存列表中" : "尚未核实 Flash 状态")) +
            "。勾选后下次写入会保存到 Flash。取消只影响本次写入，删除已有条目请到 Flash 管理。";
          flash.onchange = () => { draft.flash = flash.checked; confirmBox.hidden = true; };
          flash.disabled=!selected.online;
          flashLabel.append(flash, " 保存到 Flash");
          actions.append(flashLabel);
        }
        const prepare = () => prepareWrite(variable, input, confirmBox, draft);
        const writeButton = button("核对写入", prepare, !selected.online);
        writeButton.title = "先核对当前读数与目标值，确认后才会写入设备";
        writeButton.className = "write-action";
        actions.append(writeButton);
        input.onkeydown = (event) => { if (event.key === "Enter") void run(prepare); };
      }

      const status = document.createElement("small");
      const write = selected.writes?.[key];
      status.className = "watch-status";
      status.textContent = write?.state === "verified" ? `已读回 ${write.value}` :
        ({pending: "等待设备响应", unknown: "写入结果未知", failed: "写入失败"})[write?.state] || "";
      const stored = savedFlash?.get(key);
      if (stored) {
        status.textContent += (status.textContent ? " · " : "") +
          (stored.verified ? "Flash 保存值 " : "Flash 上次确认值 ") + (stored.value ?? "—");
      }
      if (write?.flash === "failed" || write?.flash === "unknown") {
        status.textContent += write.flash === "failed" ? " · 上次 Flash 保存失败" : " · 上次 Flash 保存未确认";
      }
      row.append(heading,fields);
      if(variable.writable)row.append(actions,confirmBox);
      else fields.append(element("span","muted","只读变量"));
      row.append(status);
      target.append(row);
    }
    $("legend").replaceChildren(...Object.keys(plots).map((key, index) => {
      const raw = variablesByKey.get(key)?.name || key;
      const note = annotationForIndex(state.activeIndex?.digest, key);
      const label = [symbolLabel(raw, note), note?.unit].filter(Boolean).join(" · ");
      const item = button(`${label} ×`, () => mutate("plot", {key, period: null}));
      item.title = `移除波形 · ${raw}`;
      item.style.setProperty("--trace", palette[index % palette.length]);
      return item;
    }));
  }

  async function prepareWrite(variable, input, confirmation, draft) {
    const value = input.value.trim();
    if (!value) throw new Error("请输入新数值。");
    const captured = state.snapshot;
    const selected = device();
    const persist = !!selected.param_flash && flashSelection(draft, variable.key);
    const latest = (await api("latest"))[selected.device_id];
    if (device()?.device_id !== selected.device_id || device()?.active_index !== selected.active_index ||
        device()?.session_id !== selected.session_id || latest?.session_id !== selected.session_id) {
      throw new Error("设备会话已切换，请重新确认。");
    }
    const old = latest.values[variable.key];
    if (old === undefined || old === null) {
      throw new Error("尚无可确认的读数。收到首个有效样本后可调参。");
    }
    if (!isLive() || compactWatch.checked || !input.isConnected || input.value.trim() !== value || persist !== !!(selected.param_flash && flashSelection(draft, variable.key))) return;
    const text = document.createElement("span");
    text.textContent = `${selected.name} · ${variable.name}：${old} → ${value}${persist ? " · 读回后保存到车端 Flash" : ""}`;
    const actions = document.createElement("div");
    actions.className = "row";
    actions.append(button("确认写入", async () => {
      if (confirmation.hidden) return;
      confirmation.hidden = true;
      if (!isLive() || compactWatch.checked || !input.isConnected || input.value.trim()!==value || persist!==!!(selected.param_flash && flashSelection(draft, variable.key))) return;
      if (await write(variable, value, selected, captured, persist)) {
        delete draft.value;
        delete draft.flash;
        if (persist) flashScope = "";
        watchSignature = null;
        renderWatch();
      }
    }), button("取消", () => { confirmation.hidden = true; }));
    confirmation.replaceChildren(text, actions);
    confirmation.hidden = false;
  }

  async function write(variable, value, selected, captured, persist) {
    if (device()?.device_id !== selected.device_id || device()?.session_id !== selected.session_id ||
        device()?.active_index !== selected.active_index) {
      throw new Error("设备或活动索引已变更，请重新确认。");
    }
    const grant=writeAccess(selected);
    if ((persist || needsControl(selected)) && !grant) throw new Error("请先在当前监听上方申请调参权限");
    const result = await mutate("write", {key: variable.key, value, persist, index: selected.active_index,
      control_id: grant?.id,
      write_version: selected.writes?.[variable.key]?.version || 0}, captured);
    const descriptions = {verified: `读回已验证，值为 ${result.value}`, unknown: "写入结果未知",
      failed: result.detail || "写入失败"};
    const flashProblem = persist && result.flash !== "saved";
    notice(flashProblem ? result.detail || "Flash 保存未确认" : descriptions[result.state] + (result.state==="verified" && result.flash === "saved" ? "，已保存到车端 Flash" : ""),
      result.state !== "verified" || flashProblem);
    return result.state === "verified";
  }
  const compactWatch = $("compact-watch");
  compactWatch.checked = readTab("compactWatch") === true;
  $("watch").classList.toggle("compact", compactWatch.checked);
  compactWatch.onchange = () => {
    $("watch").classList.toggle("compact", compactWatch.checked);
    saveTab("compactWatch", compactWatch.checked);
    // A hidden write confirmation should not survive when controls reappear.
    cancelConfirmations();
  };

  function cancelConfirmations() {
    for (const box of $("watch").querySelectorAll(".write-confirm")) box.hidden = true;
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) cancelConfirmations();
  });

  function tick() {
    const selected = device()?.device_id;
    const latest = state.values.get(selected);
    const histories = state.histories.get(selected);
    for (const canvas of $("watch").querySelectorAll("canvas[data-trend]")) {
      drawTrend(canvas, histories?.get(canvas.dataset.trend), palette[0]);
    }
    for (const output of $("watch").querySelectorAll("output[data-key]")) {
      const value = watchValue(output.dataset.key, latest?.get(output.dataset.key));
      if (value !== output.textContent) output.textContent = value;
    }
  }

  return {
    renderWatch, tick, compactWatch, cancelConfirmations,
    invalidate() { watchSignature = null; },
  };
}
