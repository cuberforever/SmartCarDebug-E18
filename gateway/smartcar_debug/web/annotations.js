/*
 * Variable annotation panel for the SmartCarDebug workbench.
 *
 * This is an optional, self-contained module.  It talks to the gateway's
 * /api/v1/annotations HTTP router, reuses the workbench's pairing token
 * (sessionStorage "smartcarPair"), and never imports a framework or build
 * tool. The browser sends selection and device context through window events:
 *
 *   smartcar:variable-selected  {variable, build_id, index_digest, reveal, owner}
 *   smartcar:variable-selection-cleared  {reason}
 *   smartcar:annotation-context-changed {owner}
 *
 * Design rules (see docs/变量标注前端接入.md):
 *  - the server is authoritative: expected_revision is always sent, no
 *    automatic retries and never an automatic force;
 *  - force=true is only sent after the user confirmed a window.confirm
 *    dialog that shows the server's explanation (or, for AI candidates,
 *    after the user explicitly confirmed overwriting a protected record);
 *  - Local rule candidates are shown as "未保存" and only persisted by an explicit
 *    "采纳并保存" click (provenance="code-ai" + candidate confidence);
 *  - a missing/unreachable annotation API degrades to a friendly message
 *    without touching the rest of the workbench;
 *  - all text coming from the server or user input is rendered with
 *    textContent / DOM nodes (no innerHTML).
 */
(() => {
  "use strict";

  const API = "./api/v1/annotations";
  const PROVENANCE_LABELS = {manual: "人工标注", "code-ai": "AI 推断", imported: "导入"};
  const ACTION_LABELS = {create: "创建", update: "更新", delete: "删除", restore: "恢复"};
  const FIELD_LABELS = {
    display_name: "显示名称", description: "说明", unit: "单位",
    range: "范围", tags: "标签", enum_labels: "枚举标签",
  };
  const $ = (id) => document.getElementById(id);

  const els = {};
  let probePromise = null;
  let owner = null;
  const drafts = new Map();

  const state = {
    target: null,              // {variable, buildId, varKey, indexDigest}
    available: null,           // null unknown | true | false
    unavailableReason: "",
    seq: 0,
    loading: false,
    loaded: false,             // current target's annotation state loaded from server
    current: null,             // annotation record or null (no annotation yet)
    status: {kind: "", text: ""},
    loadError: "",
    busy: false,               // a write (save / delete / accept) is in flight
    busyKind: "",
    revisions: [],
    revisionsLoaded: false,
    revisionsError: "",
    revisionsSeq: 0,
    candidates: [],
    candidatesMeta: null,      // suggest envelope
    aiStatus: {kind: "", text: ""},
    aiBusy: false,
    baseline: null,            // form snapshot right after loading/saving
    conflict: null,            // {latest, detail, action} after 409 revision_mismatch
  };

  // ---------------------------------------------------------------------
  // Small helpers
  // ---------------------------------------------------------------------

  function formatTime(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    const pad = (part) => String(part).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
      `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function formatConfidence(value) {
    if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? number.toFixed(2) : "—";
  }

  function provenanceText(value) {
    return PROVENANCE_LABELS[value] ? `${value}（${PROVENANCE_LABELS[value]}）` : String(value || "未知来源");
  }

  function isRecord(data) {
    return Boolean(data) && typeof data === "object" && !Array.isArray(data) &&
      Number.isInteger(data.revision) && data.revision >= 1 &&
      typeof data.build_id === "string" && typeof data.var_key === "string";
  }

  function targetFromEvent(detail) {
    const variable = detail && detail.variable;
    if (!variable || typeof variable !== "object") return null;
    if (typeof variable.key !== "string" || !variable.key.trim()) return null;
    if (typeof variable.name !== "string" || !variable.name.trim()) return null;
    return {
      owner: detail.owner || owner,
      variable: {
        key: variable.key.trim(),
        name: variable.name,
        file: typeof variable.file === "string" ? variable.file : "",
        type_name: typeof variable.type_name === "string" ? variable.type_name : "",
        scope: typeof variable.scope === "string" && variable.scope ? variable.scope : null,
        unit: typeof variable.unit === "string" && variable.unit ? variable.unit : null,
        line: Number.isInteger(variable.line) && variable.line >= 0 ? variable.line : null,
      },
      buildId: typeof detail.build_id === "string" ? detail.build_id.trim() : "",
      varKey: variable.key.trim(),
      indexDigest: typeof detail.index_digest === "string" ? detail.index_digest : "",
    };
  }

  function pathFor(target) {
    return `/${encodeURIComponent(target.buildId)}/${encodeURIComponent(target.varKey)}`;
  }

  // ---------------------------------------------------------------------
  // HTTP layer (same-origin, relative URL, Bearer token from sessionStorage)
  // ---------------------------------------------------------------------

  function errorDetail(data) {
    if (!data || typeof data !== "object") return "";
    const detail = data.detail;
    if (typeof detail === "string") return detail.trim();
    if (Array.isArray(detail)) {
      return detail.map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const location = Array.isArray(item.loc) ? item.loc.filter((part) => part !== "body").join(".") : "";
          const message = typeof item.msg === "string" ? item.msg : "";
          return [location, message].filter(Boolean).join("：") || "参数无效";
        }
        return String(item);
      }).filter(Boolean).join("；");
    }
    if (detail && typeof detail === "object") {
      return typeof detail.message === "string" ? detail.message : "请求被拒绝";
    }
    return "";
  }

  function describeFailure(res, fallback = "请求失败") {
    if (!res) return fallback;
    if (res.network) return res.detail || "无法连接网关，请检查网络后重试。";
    if (!res.json) return `网关返回了无法识别的响应（HTTP ${res.status}），变量标注功能可能未启用。`;
    if (res.status === 404 && (!res.detail || res.detail === "Not Found")) {
      return "变量标注接口不存在（HTTP 404），当前网关可能未启用该功能。";
    }
    if (res.detail) return res.detail;
    return `${fallback}（HTTP ${res.status}）`;
  }

  function isCapabilityFailure(res) {
    if (!res) return true;
    if (res.network || !res.json) return true;
    return res.status === 404;
  }

  function probeFailureMessage(res) {
    if (res.network) return "无法连接网关，变量标注暂不可用；请检查网络或网关状态后重试。";
    if (!res.json) return `变量标注接口返回异常（HTTP ${res.status}），当前无法使用标注功能。`;
    if (res.status === 404) return "当前网关未启用变量标注功能（接口不存在）。";
    if (res.status === 401 || res.status === 403) {
      return "当前页面没有变量标注权限，请从本机工作台连接车端网关后重试。";
    }
    if (res.status === 503) return `标注库繁忙，请稍后重试：${res.detail || "服务暂时不可用"}`;
    return `变量标注服务暂不可用：${res.detail || `HTTP ${res.status}`}`;
  }

  async function apiRequest(path, {method = "GET", body, timeoutMs = 20000} = {}) {
    const headers = {Accept: "application/json", ...owner?.headers};
    let payload;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(body);
    }
    let token = "";
    try {
      token = sessionStorage.getItem("smartcarPair") || "";
    } catch {
      token = "";
    }
    if (token) headers.Authorization = `Bearer ${token}`;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    let response;
    try {
      response = await fetch(`${API}${path}`, {
        method,
        headers,
        body: payload,
        signal: controller.signal,
      });
    } catch (error) {
      clearTimeout(timer);
      const timedOut = error && error.name === "AbortError";
      return {
        ok: false, status: 0, json: false, network: true, data: null, detail: "",
        message: timedOut ? "请求超时，请稍后重试。" : "无法连接网关，请检查网络或网关状态后重试。",
      };
    }
    clearTimeout(timer);

    let text = "";
    try {
      text = await response.text();
    } catch {
      text = "";
    }
    let data = null;
    let json = false;
    if (text) {
      try {
        data = JSON.parse(text);
        json = true;
      } catch {
        json = false;
      }
    }
    return {
      ok: response.ok,
      status: response.status,
      json,
      data,
      detail: json ? errorDetail(data) : "",
      network: false,
      message: "",
    };
  }

  function failureDetail(res, fallback) {
    if (res && res.network) return res.message || res.detail || "无法连接网关，请检查网络后重试。";
    return describeFailure(res, fallback);
  }

  // ---------------------------------------------------------------------
  // Availability probing (never prevents the rest of the workbench)
  // ---------------------------------------------------------------------

  async function probe() {
    const context = owner;
    const res = await apiRequest("?limit=1", {timeoutMs: 8000});
    if (context !== owner) return false;
    if (res.ok && res.json && res.data && Array.isArray(res.data.items)) {
      state.available = true;
      state.unavailableReason = "";
      return true;
    }
    state.available = false;
    state.unavailableReason = probeFailureMessage(res);
    return false;
  }

  async function ensureAvailable() {
    // When the last probe failed (gateway restarted, pairing just completed,
    // ...) re-probe so the panel can recover without a page reload.
    if (state.available === true) return true;
    if (!probePromise) {
      const pending = probe().finally(() => { if (probePromise === pending) probePromise = null; });
      probePromise = pending;
    }
    return probePromise;
  }

  // ---------------------------------------------------------------------
  // Form model
  // ---------------------------------------------------------------------

  function appendEnumRow(key = "", label = "") {
    const row = document.createElement("div");
    row.className = "enum-row";

    const keyInput = document.createElement("input");
    keyInput.type = "text";
    keyInput.className = "enum-key";
    keyInput.placeholder = "原始值，如 0";
    keyInput.setAttribute("aria-label", "枚举原始值");
    keyInput.maxLength = 64;
    keyInput.autocomplete = "off";
    keyInput.value = key;

    const labelInput = document.createElement("input");
    labelInput.type = "text";
    labelInput.className = "enum-label";
    labelInput.placeholder = "显示标签，如 IDLE";
    labelInput.setAttribute("aria-label", "枚举标签");
    labelInput.maxLength = 128;
    labelInput.autocomplete = "off";
    labelInput.value = label;

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "enum-remove";
    remove.textContent = "移除";
    remove.title = "移除此枚举项";
    remove.addEventListener("click", () => {
      row.remove();
      syncEnumEmpty();
      renderDirty();
    });

    row.append(keyInput, labelInput, remove);
    els.enumRows.append(row);
    return row;
  }

  function syncEnumEmpty() {
    if (els.enumEmpty) els.enumEmpty.hidden = els.enumRows.children.length > 0;
  }

  function snapshotForm() {
    const rows = [...els.enumRows.children].map((row) => [
      row.querySelector(".enum-key")?.value ?? "",
      row.querySelector(".enum-label")?.value ?? "",
    ]);
    return JSON.stringify([
      els.displayName.value,
      els.description.value,
      els.unit.value,
      els.rangeMin.value,
      els.rangeMax.value,
      els.tags.value,
      rows,
    ]);
  }

  function fillForm(record) {
    const data = record && typeof record === "object" ? record : null;
    els.displayName.value = data && typeof data.display_name === "string" ? data.display_name : "";
    els.description.value = data && typeof data.description === "string" ? data.description : "";
    els.unit.value = data && typeof data.unit === "string" ? data.unit : "";
    const range = data && data.range && typeof data.range === "object" && !Array.isArray(data.range) ? data.range : {};
    els.rangeMin.value = Number.isFinite(range.min) ? String(range.min) : "";
    els.rangeMax.value = Number.isFinite(range.max) ? String(range.max) : "";
    els.tags.value = data && Array.isArray(data.tags) ? data.tags.join(", ") : "";

    els.enumRows.replaceChildren();
    const enumLabels = data && data.enum_labels && typeof data.enum_labels === "object" &&
      !Array.isArray(data.enum_labels) ? data.enum_labels : {};
    const entries = Object.entries(enumLabels);
    if (entries.length) {
      for (const [key, label] of entries) appendEnumRow(String(key), String(label ?? ""));
    } else {
      appendEnumRow("", "");
    }
    syncEnumEmpty();
    return snapshotForm();
  }

  function readForm() {
    const errors = [];
    const display_name = els.displayName.value.trim() || null;
    const description = els.description.value.trim() || null;
    const unit = els.unit.value.trim() || null;

    const parseRange = (element, label) => {
      const raw = element.value.trim();
      if (!raw) return null;
      const value = Number(raw);
      if (!Number.isFinite(value)) {
        errors.push(`${label}必须是有限数字`);
        return null;
      }
      return value;
    };
    const min = parseRange(els.rangeMin, "范围最小值");
    const max = parseRange(els.rangeMax, "范围最大值");
    if (min !== null && max !== null && min > max) errors.push("范围最小值不能大于范围最大值");
    let range = null;
    if (min !== null || max !== null) {
      range = {};
      if (min !== null) range.min = min;
      if (max !== null) range.max = max;
    }

    const tags = [];
    const seenTags = new Set();
    for (const raw of els.tags.value.split(/[,，\n]/)) {
      const tag = raw.trim().replace(/\s+/g, " ");
      if (!tag) continue;
      const folded = tag.toLowerCase();
      if (seenTags.has(folded)) continue;
      seenTags.add(folded);
      tags.push(tag);
    }
    if (tags.length > 32) errors.push("标签最多 32 个");

    // Null prototype keeps a literal "__proto__" key as ordinary data.
    const enum_labels = Object.create(null);
    for (const row of els.enumRows.querySelectorAll(".enum-row")) {
      const key = (row.querySelector(".enum-key")?.value || "").trim();
      const label = (row.querySelector(".enum-label")?.value || "").trim();
      if (!key && !label) continue;
      if (!key || !label) {
        errors.push("枚举每一项需要同时填写原始值和标签");
        continue;
      }
      if (Object.prototype.hasOwnProperty.call(enum_labels, key)) {
        errors.push(`枚举原始值重复：${key}`);
        continue;
      }
      enum_labels[key] = label;
    }

    return {
      fields: {display_name, description, unit, range, enum_labels, tags},
      errors,
    };
  }

  function renderDirty() {
    const dirty = isDirtyForSwitch();
    els.dirty.hidden = !dirty;
    return dirty;
  }

  // True when the form differs from what was last loaded/saved.  Used both
  // for the "未保存修改" marker and for the discard confirmations when the
  // workbench asks to switch variables, reload or change build/index.
  function isDirtyForSwitch() {
    return Boolean(state.loaded) && state.baseline !== null && snapshotForm() !== state.baseline;
  }

  // ---------------------------------------------------------------------
  // Rendering
  // ---------------------------------------------------------------------

  function renderStatusText(element, status) {
    element.textContent = status && status.text ? status.text : "";
    element.dataset.kind = status && status.kind ? status.kind : "";
  }

  function provenanceBadge(provenance) {
    const badge = document.createElement("span");
    badge.className = "annotation-badge";
    badge.dataset.provenance = PROVENANCE_LABELS[provenance] ? provenance : "none";
    badge.textContent = PROVENANCE_LABELS[provenance] || "未知来源";
    if (PROVENANCE_LABELS[provenance]) badge.title = provenanceText(provenance);
    return badge;
  }

  function metaItem(label, content, title = "") {
    const item = document.createElement("span");
    item.className = "meta-item";
    const name = document.createElement("span");
    name.className = "meta-label";
    name.textContent = label;
    const value = document.createElement("span");
    value.className = "meta-value";
    if (content instanceof Node) value.append(content);
    else value.textContent = String(content);
    item.append(name, value);
    if (title) item.title = title;
    return item;
  }

  function renderMeta() {
    els.meta.replaceChildren();
    const record = state.current;
    if (!record) {
      const empty = document.createElement("span");
      empty.className = "annotation-meta-empty";
      const wasDeleted = state.revisions.some((entry) => entry && entry.action === "delete");
      empty.textContent = wasDeleted
        ? "当前没有标注（历史中最近一次为删除）；修订记录仍保留在下方。"
        : "当前没有标注；填写左侧内容并保存即可创建。";
      els.meta.append(empty);
      return;
    }
    const items = [];
    items.push(metaItem("来源", provenanceBadge(record.provenance), provenanceText(record.provenance)));
    if (record.confidence !== null && record.confidence !== undefined && Number.isFinite(Number(record.confidence))) {
      items.push(metaItem("AI 置信度", `${formatConfidence(record.confidence)}（推断，不是事实）`));
    }
    items.push(metaItem("作者", record.author || "—"));
    items.push(metaItem("版本", `r${record.revision}`));
    items.push(metaItem("更新时间", formatTime(record.updated_at)));
    const tags = Array.isArray(record.tags) ? record.tags.filter((tag) => typeof tag === "string") : [];
    if (tags.length) {
      const chips = document.createElement("span");
      chips.className = "annotation-tag-chips";
      for (const tag of tags) {
        const chip = document.createElement("span");
        chip.className = "annotation-tag-chip";
        chip.textContent = `#${tag}`;
        chips.append(chip);
      }
      items.push(metaItem("标签", chips));
    } else {
      items.push(metaItem("标签", "无"));
    }
    els.meta.append(...items);
  }

  function formatFieldValue(field, value) {
    if (field === "tags" && Array.isArray(value)) {
      return value.length ? value.join("、") : "（空）";
    }
    if (field === "range" && value && typeof value === "object") {
      const hasMin = Number.isFinite(value.min);
      const hasMax = Number.isFinite(value.max);
      if (hasMin && hasMax) return `${value.min} ~ ${value.max}`;
      if (hasMin) return `≥ ${value.min}`;
      if (hasMax) return `≤ ${value.max}`;
      return "—";
    }
    if (field === "enum_labels" && value && typeof value === "object") {
      const entries = Object.entries(value);
      return entries.length ? entries.map(([key, label]) => `${key} → ${label}`).join("；") : "（空）";
    }
    if (value === null || value === undefined || value === "") return "（空）";
    return typeof value === "string" ? value : JSON.stringify(value);
  }

  function renderCandidates(blocked) {
    els.candidates.replaceChildren();
    const envelope = state.candidatesMeta;
    if (!envelope) return;

    const banner = document.createElement("div");
    banner.className = "candidate-banner";
    const title = document.createElement("strong");
    title.textContent = "AI 候选 · 未保存";
    const meta = document.createElement("small");
    meta.textContent = `生成器：${envelope.generator || "未知"} · 服务端返回 persisted=${String(envelope.persisted)}、` +
      `requires_confirmation=${String(envelope.requires_confirmation)} · 候选未写入数据库`;
    banner.append(title, meta);
    const warnings = Array.isArray(envelope.warnings) ? envelope.warnings : [];
    if (warnings.length) {
      const list = document.createElement("ul");
      list.className = "candidate-warnings";
      for (const warning of warnings) {
        const item = document.createElement("li");
        item.textContent = String(warning);
        list.append(item);
      }
      banner.append(list);
    }
    els.candidates.append(banner);

    const candidates = Array.isArray(state.candidates) ? state.candidates : [];
    if (!candidates.length) {
      const empty = document.createElement("p");
      empty.className = "history-empty candidate-empty";
      empty.textContent = "本次没有生成候选，未保存任何内容。可补充变量声明与注释片段后重试。";
      els.candidates.append(empty);
      return;
    }

    candidates.forEach((candidate, index) => {
      if (!candidate || typeof candidate !== "object") return;
      const card = document.createElement("div");
      card.className = "candidate-card";

      const head = document.createElement("div");
      head.className = "candidate-head";
      const name = document.createElement("strong");
      name.textContent = `候选 ${index + 1}`;
      const confidence = document.createElement("span");
      confidence.className = "candidate-conf";
      confidence.textContent = `整体置信度 ${formatConfidence(candidate.confidence)}`;
      const unsaved = document.createElement("span");
      unsaved.className = "candidate-unsaved";
      unsaved.textContent = "未保存";
      head.append(name, confidence, unsaved);
      card.append(head);

      const fields = candidate.fields && typeof candidate.fields === "object" && !Array.isArray(candidate.fields)
        ? candidate.fields : {};
      const fieldNames = Object.keys(fields);
      if (fieldNames.length) {
        const dl = document.createElement("dl");
        dl.className = "candidate-fields";
        const fieldConfidence = candidate.field_confidence && typeof candidate.field_confidence === "object"
          ? candidate.field_confidence : {};
        for (const field of fieldNames) {
          const row = document.createElement("div");
          const dt = document.createElement("dt");
          dt.textContent = FIELD_LABELS[field] || field;
          const dd = document.createElement("dd");
          dd.textContent = formatFieldValue(field, fields[field]);
          if (Number.isFinite(Number(fieldConfidence[field]))) {
            const fc = document.createElement("small");
            fc.textContent = `字段置信度 ${formatConfidence(fieldConfidence[field])}`;
            dd.append(fc);
          }
          row.append(dt, dd);
          dl.append(row);
        }
        card.append(dl);
      }

      const evidence = Array.isArray(candidate.evidence)
        ? candidate.evidence.filter((item) => typeof item === "string" && item.trim()) : [];
      if (evidence.length) {
        const label = document.createElement("small");
        label.className = "candidate-subtitle";
        label.textContent = "证据（来自请求中的变量元数据与源码片段）";
        const list = document.createElement("ul");
        list.className = "candidate-evidence";
        for (const item of evidence) {
          const li = document.createElement("li");
          li.textContent = item;
          list.append(li);
        }
        card.append(label, list);
      }

      if (typeof candidate.notes === "string" && candidate.notes.trim()) {
        const notes = document.createElement("small");
        notes.className = "candidate-notes";
        notes.textContent = candidate.notes;
        card.append(notes);
      }

      const accept = document.createElement("button");
      accept.type = "button";
      accept.className = "primary candidate-accept";
      accept.textContent = state.busyKind === "accept" ? "保存中…" : "采纳并保存";
      accept.disabled = Boolean(blocked) || state.aiBusy;
      accept.setAttribute("aria-label", `采纳候选 ${index + 1} 并保存`);
      accept.title = "将候选字段以 code-ai 来源显式保存；受保护来源会先弹出确认";
      accept.addEventListener("click", () => { void runAcceptCandidate(index); });
      card.append(accept);
      els.candidates.append(card);
    });
  }

  function revisionSnapshotSummary(snapshot) {
    if (!snapshot || typeof snapshot !== "object") return "（无快照详情）";
    const displayName = typeof snapshot.display_name === "string" && snapshot.display_name
      ? snapshot.display_name : "（无显示名）";
    const unit = typeof snapshot.unit === "string" && snapshot.unit ? snapshot.unit : "—";
    const tags = Array.isArray(snapshot.tags) && snapshot.tags.length ? snapshot.tags.join("、") : "无";
    const parts = [`名称 ${displayName}`, `单位 ${unit}`, `标签 ${tags}`, `来源 ${provenanceText(snapshot.provenance)}`];
    if (typeof snapshot.description === "string" && snapshot.description) {
      const text = snapshot.description.replace(/\s+/g, " ");
      parts.push(`说明 ${text.length > 48 ? `${text.slice(0, 48)}…` : text}`);
    }
    if (snapshot.range && typeof snapshot.range === "object") {
      const range = formatFieldValue("range", snapshot.range);
      if (range !== "—") parts.push(`范围 ${range}`);
    }
    return parts.join("；");
  }

  function renderRevisions(blocked) {
    els.history.replaceChildren();
    const items = Array.isArray(state.revisions) ? state.revisions : [];
    els.historyCount.textContent = state.revisionsLoaded
      ? (items.length ? `共 ${items.length} 条` : "暂无记录")
      : "加载中…";
    if (state.revisionsError) {
      const error = document.createElement("p");
      error.className = "history-empty";
      error.textContent = state.revisionsError;
      els.history.append(error);
    }
    if (!items.length) {
      if (!state.revisionsError) {
        const empty = document.createElement("p");
        empty.className = "history-empty";
        empty.textContent = "暂无修订记录；保存后这里会出现可回滚的历史版本。";
        els.history.append(empty);
      }
      return;
    }
    for (const entry of items) {
      const row = document.createElement("div");
      row.className = "history-row";
      row.dataset.action = typeof entry?.action === "string" ? entry.action : "";
      const head = document.createElement("div");
      head.className = "history-head";
      const rev = document.createElement("span");
      rev.className = "history-rev";
      rev.textContent = `r${entry?.revision ?? "?"}`;
      const action = document.createElement("span");
      action.className = "history-action";
      action.textContent = ACTION_LABELS[entry?.action] || String(entry?.action || "未知");
      const actor = document.createElement("span");
      actor.className = "history-who";
      actor.textContent = `操作者 ${entry?.actor || "—"}`;
      const time = document.createElement("span");
      time.className = "history-meta";
      time.textContent = formatTime(entry?.recorded_at);
      head.append(rev, action, actor, time);
      const isDelete = entry?.action === "delete";
      if (!isDelete) {
        const restore = document.createElement("button");
        restore.type = "button";
        restore.className = "history-restore";
        restore.textContent = state.busyKind === "restore" ? "恢复中…" : "恢复到此版本";
        restore.disabled = Boolean(blocked);
        restore.title = `以 r${entry?.revision} 的快照内容写入一条新修订；不会删除历史`;
        restore.setAttribute("aria-label", `恢复标注到版本 r${entry?.revision}`);
        restore.addEventListener("click", () => { void runRestore(entry); });
        head.append(restore);
      }
      row.append(head);
      const summary = document.createElement("small");
      summary.className = "history-summary";
      summary.textContent = `${isDelete ? "删除前快照" : "快照"}：${revisionSnapshotSummary(entry?.snapshot)}` +
        (isDelete ? "（删除记录不可恢复，请选择更早的版本）" : "");
      row.append(summary);
      els.history.append(row);
    }
  }

  function render() {
    const target = state.target;
    if (target) {
      const variable = target.variable;
      els.target.textContent = (target.owner?.name ? target.owner.name + " · " : "") +
        `${variable.name} · ${variable.file || "未知文件"}:${variable.line ?? "?"} · ` +
        `${variable.type_name || "未知类型"}`;
      els.build.hidden = false;
      els.build.textContent = target.buildId ? `构建 ${target.buildId}` : "缺少构建标识 build_id";
      els.build.classList.toggle("missing", !target.buildId);
      els.build.title = target.buildId
        ? "当前设备与所选索引的构建标识"
        : "当前索引没有 build_id，无法定位归属构建";
    } else {
      els.target.textContent = "在上方变量列表中点击「标注」选择变量。";
      els.build.hidden = true;
      els.build.textContent = "";
      els.build.classList.remove("missing");
    }

    renderStatusText(els.status, state.status);

    const errorText = state.loadError;
    els.loadError.hidden = !errorText;
    els.loadErrorText.textContent = errorText || "";
    els.retry.hidden = !errorText || !target || !target.buildId;

    const showBody = Boolean(target) && state.loaded && !errorText && state.available !== false;
    els.body.hidden = !showBody;
    if (!showBody) return;

    renderMeta();
    renderConflict();
    renderDirty();

    const blocked = state.busy || state.loading;
    const missingBuild = !target.buildId;
    const loaded = state.loaded;

    els.save.disabled = blocked || missingBuild || !loaded;
    els.save.textContent = state.busyKind === "save" ? "保存中…" : (state.current ? "保存修改" : "保存标注");
    els.saveHint.textContent = missingBuild
      ? "缺少 build_id，无法保存"
      : state.conflict
        ? (state.current
          ? `本地输入已保留；再次保存将以最新版本 r${state.current.revision} 为基准提交`
          : "本地输入已保留；再次保存将作为新标注创建")
        : state.current
          ? `基于当前 r${state.current.revision} 保存，将生成新的修订`
          : "尚无标注；保存将创建新标注";

    els.reload.disabled = blocked || !loaded;
    els.delete.hidden = !state.current;
    els.delete.disabled = blocked || missingBuild || !loaded;
    els.delete.textContent = state.busyKind === "delete" ? "删除中…" : "删除标注";

    $("ai-single").disabled = blocked || missingBuild || !loaded;
    els.suggest.disabled = blocked || state.aiBusy || missingBuild || !loaded;
    els.suggest.textContent = state.aiBusy ? "生成中…" : "生成候选";
    els.source.disabled = state.aiBusy || state.loading;
    renderStatusText(els.aiStatus, state.aiStatus);
    renderCandidates(blocked || missingBuild || !loaded);
    renderRevisions(blocked || missingBuild || !loaded);
  }

  function renderConflict() {
    const conflict = state.conflict;
    els.conflict.hidden = !conflict;
    if (!conflict) {
      els.conflictText.textContent = "";
      return;
    }
    const latest = conflict.latest && typeof conflict.latest === "object" ? conflict.latest : null;
    const latestText = latest
      ? `最新版本 r${latest.revision}：${revisionSnapshotSummary(latest)}。`
      : "最新状态：无标注（原标注可能已被他人删除）。";
    const actionLabel = conflict.action || "保存";
    els.conflictText.textContent = `${actionLabel}冲突：${conflict.detail}\n${latestText}\n` +
      "本地输入已保留，尚未覆盖任何内容。" +
      (latest ? `再次点击「保存修改」将以最新版本 r${latest.revision} 为基准提交。` : "再次点击「保存修改」将作为新标注创建。");
    const blocked = state.busy || state.loading;
    els.conflictLoad.textContent = latest ? "载入最新（覆盖本地）" : "载入最新（清空表单）";
    els.conflictLoad.disabled = blocked;
    els.conflictEdit.disabled = blocked;
    els.conflictCopy.disabled = blocked;
  }

  // ---------------------------------------------------------------------
  // Loading / refreshing
  // ---------------------------------------------------------------------

  async function fetchAnnotation(target) {
    const query = new URLSearchParams({build_id: target.buildId, var_key: target.varKey, limit: "1"});
    const [listRes, revisionsRes] = await Promise.all([
      apiRequest(`?${query.toString()}`),
      apiRequest(`${pathFor(target)}/revisions`),
    ]);
    if (!(listRes.ok && listRes.json && listRes.data && Array.isArray(listRes.data.items))) {
      return {
        error: failureDetail(listRes, "加载标注失败"),
        capability: isCapabilityFailure(listRes),
        record: null,
        revisions: [],
        revisionsError: "",
      };
    }
    const item = listRes.data.items[0];
    const record = item && item.annotation && typeof item.annotation === "object" &&
      !Array.isArray(item.annotation) ? item.annotation : null;
    let revisions = [];
    let revisionsError = "";
    if (revisionsRes.ok && revisionsRes.json && revisionsRes.data && Array.isArray(revisionsRes.data.items)) {
      revisions = revisionsRes.data.items;
    } else {
      revisionsError = `修订记录暂不可用：${failureDetail(revisionsRes, "读取修订失败")}`;
    }
    return {error: "", capability: false, record, revisions, revisionsError};
  }

  async function loadTarget(target, seq) {
    state.loading = true;
    state.loadError = "";
    state.conflict = null;
    const result = await fetchAnnotation(target);
    if (state.target !== target || seq !== state.seq) return;
    state.loading = false;
    if (result.error) {
      state.loaded = false;
      state.current = null;
      state.loadError = result.error;
      if (result.capability) {
        state.available = false;
        state.unavailableReason = result.error;
      }
      state.revisions = [];
      state.revisionsLoaded = false;
      state.revisionsError = "";
      state.revisionsSeq += 1;
      state.status = {kind: "", text: ""};
      state.baseline = fillForm(null);
      render();
      return;
    }
    state.loaded = true;
    state.current = result.record;
    state.revisions = result.revisions;
    state.revisionsError = result.revisionsError;
    state.revisionsLoaded = true;
    state.revisionsSeq += 1;
    state.status = result.record
      ? {kind: "info", text: `已加载当前标注（r${result.record.revision}）。`}
      : {kind: "info", text: "该变量在此构建下尚无标注，可填写后点击「保存标注」创建。"};
    state.baseline = fillForm(result.record);
    restoreDraft(target);
    notifyAnnotationChanged(target, result.record, {refresh: false});
    render();
  }

  async function loadCurrentTarget(target) {
    const seq = ++state.seq;
    state.loading = true;
    state.loaded = false;
    state.current = null;
    state.loadError = "";
    state.conflict = null;
    state.revisions = [];
    state.revisionsLoaded = false;
    state.revisionsError = "";
    state.revisionsSeq += 1;
    state.status = {kind: "info", text: "正在加载标注…"};
    render();
    if (!target.buildId) {
      state.loading = false;
      state.loadError = "当前所选索引没有构建标识 build_id（固件构建标记缺失），无法定位该构建下的标注；请先使用带 build_id 的固件/索引。";
      state.status = {kind: "", text: ""};
      state.baseline = fillForm(null);
      render();
      return;
    }
    const ok = await ensureAvailable();
    if (state.target !== target || seq !== state.seq) return;
    if (!ok) {
      state.loading = false;
      state.loadError = state.unavailableReason || "变量标注功能暂不可用。";
      state.status = {kind: "", text: ""};
      state.baseline = fillForm(null);
      render();
      return;
    }
    await loadTarget(target, seq);
  }

  async function refreshRevisions(target) {
    if (!target || !target.buildId) return;
    const seq = ++state.revisionsSeq;
    const res = await apiRequest(`${pathFor(target)}/revisions`);
    if (state.target !== target || seq !== state.revisionsSeq) return;
    state.revisionsLoaded = true;
    if (res.ok && res.json && res.data && Array.isArray(res.data.items)) {
      state.revisions = res.data.items;
      state.revisionsError = "";
    } else {
      state.revisionsError = `修订记录暂不可用：${failureDetail(res, "读取修订失败")}`;
    }
    render();
  }

  // Tell the workbench which annotation just changed so its per-build cache
  // (search + symbol/watch display) updates immediately.  Mutations also ask
  // it to reconcile with the server; read-only loads only update the cache.
  function notifyAnnotationChanged(target, annotation, {refresh = true} = {}) {
    if (!target || !target.buildId || !target.varKey || target !== state.target || target.owner !== owner) return;
    try {
      window.dispatchEvent(new CustomEvent("smartcar:annotation-changed", {
        detail: {
          owner:target.owner,
          build_id: target.buildId,
          var_key: target.varKey,
          annotation: annotation && typeof annotation === "object" && !Array.isArray(annotation) ? annotation : null,
          refresh: Boolean(refresh),
        },
      }));
    } catch {
      // The annotation panel stays usable even if the workbench listener is absent.
    }
  }

  // ---------------------------------------------------------------------
  // Unsaved-edit protection when the workbench switches target/build
  // ---------------------------------------------------------------------

  // An external selection change cannot be vetoed. Keep unfinished form
  // fields in this tab only. Never cache model snippets, credentials or a
  // previous target's revision as authority for a future write.
  function draftId(target) {
    return JSON.stringify([target.owner?.identity,target.buildId,target.indexDigest,target.varKey]);
  }

  function onContextChanged(event) {
    const previous = state.target;
    if (previous && (isDirtyForSwitch() || state.conflict)) {
      drafts.set(draftId(previous), {
        identity:previous.owner?.identity, buildId:previous.buildId, digest:previous.indexDigest,
        key:previous.varKey, name:previous.variable.name, revision:state.current?.revision ?? null,
        form:snapshotForm(),
      });
      event.detail.savedDraft = "已在本标签页保留「" + previous.variable.name + "」的标注草稿。切回原设备和会话可继续编辑。";
    }
    owner = event.detail.owner;
    state.available = null;
    state.unavailableReason = "";
    probePromise = null;
    onSelectionCleared();
  }

  function restoreDraft(target) {
    const key = draftId(target), draft = drafts.get(key);
    if (!draft) return;
    const [name,description,unit,min,max,tags,rows] = JSON.parse(draft.form);
    els.displayName.value = name;
    els.description.value = description;
    els.unit.value = unit;
    els.rangeMin.value = min;
    els.rangeMax.value = max;
    els.tags.value = tags;
    els.enumRows.replaceChildren();
    for (const [raw,label] of rows) appendEnumRow(raw,label);
    syncEnumEmpty();
    drafts.delete(key);
    if (draft.revision !== (state.current?.revision ?? null)) {
      state.conflict = {latest:state.current,detail:"离开期间此变量的标注已改变",action:"恢复草稿"};
      state.status = {kind:"warning",text:"已恢复本标签页的标注草稿，请对照最新修订确认后再保存。"};
    } else {
      state.status = {kind:"info",text:"已恢复本设备的标注草稿，尚未保存。"};
    }
    window.dispatchEvent(new CustomEvent("smartcar:annotation-drafts-updated"));
  }

  function setExpanded(expanded) {
    els.content.hidden = !expanded;
    els.toggle.setAttribute("aria-expanded", String(expanded));
    els.toggle.title = expanded ? "收起变量标注" : "展开变量标注";
    els.toggle.setAttribute("aria-label", els.toggle.title);
    try { sessionStorage.setItem("smartcar.ui.annotationsCollapsed", String(!expanded)); } catch {}
  }

  function onVariableSelectRequest(event) {
    const pending = targetFromEvent(event && event.detail);
    if (!pending) return;
    const current = state.target;
    const same = Boolean(current) && current.buildId === pending.buildId && current.varKey === pending.varKey;
    if (same && els.content.hidden && current.indexDigest === pending.indexDigest) {
      event.preventDefault();
      setExpanded(true);
      els.panel.scrollIntoView({block: "nearest"});
      return;
    }
    if (!isDirtyForSwitch()) return;
    const message = same
      ? "当前变量标注有未保存的修改，重新加载将丢弃这些修改。是否继续？"
      : `当前变量${current ? `「${current.variable.name}」` : ""}的标注有未保存的修改，切换变量将丢弃这些修改。是否继续？`;
    if (!window.confirm(message)) event.preventDefault();
  }

  function onSelectionClearRequest(event) {
    if (!isDirtyForSwitch()) return;
    const current = state.target;
    const message = `当前变量${current ? `「${current.variable.name}」` : ""}的标注有未保存的修改，切换构建/索引将丢弃这些修改。是否继续？`;
    if (!window.confirm(message)) event.preventDefault();
  }

  // ---------------------------------------------------------------------
  // 409 revision_mismatch: keep the local form, move the base to the latest
  // server record, and let the user choose what to do next.
  // ---------------------------------------------------------------------

  function conflictLatest(response, fallback) {
    const data = response && response.data && typeof response.data === "object" ? response.data : {};
    if (Object.prototype.hasOwnProperty.call(data, "existing")) {
      return data.existing && typeof data.existing === "object" && !Array.isArray(data.existing)
        ? data.existing : null;
    }
    return fallback === undefined ? null : fallback;
  }

  async function onConflictLoad() {
    const target = state.target;
    if (!target || !state.conflict || state.busy || state.loading) return;
    if (isDirtyForSwitch() && !window.confirm("载入最新版本将丢弃本地未保存的修改，是否继续？")) return;
    const latest = state.conflict.latest && typeof state.conflict.latest === "object" ? state.conflict.latest : null;
    state.current = latest;
    state.conflict = null;
    state.loaded = true;
    state.loadError = "";
    state.baseline = fillForm(latest);
    state.status = {
      kind: "info",
      text: latest
        ? `已载入最新版本 r${latest.revision}；本地未保存的修改已丢弃。`
        : "已载入最新状态（当前无标注）；本地未保存的修改已丢弃。",
    };
    render();
    void refreshRevisions(target);
  }

  function onConflictEdit() {
    if (!state.conflict) return;
    state.conflict = null;
    state.status = {
      kind: "info",
      text: "已保留本地输入，可继续编辑；再次保存将以最新版本为基准重新校验。",
    };
    render();
  }

  async function onConflictCopy() {
    const target = state.target;
    if (!target || !state.conflict) return;
    const parsed = readForm();
    const payload = {
      build_id: target.buildId,
      var_key: target.varKey,
      variable: target.variable.name,
      fields: parsed.fields,
      errors: parsed.errors,
    };
    const text = JSON.stringify(payload, null, 2);
    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied) {
      try {
        const area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.top = "-1000px";
        area.style.opacity = "0";
        document.body.append(area);
        area.select();
        copied = document.execCommand("copy");
        area.remove();
      } catch {
        copied = false;
      }
    }
    if (state.target !== target) return;
    state.status = copied
      ? {kind: "success", text: "已复制本地内容（JSON）到剪贴板。"}
      : {kind: "error", text: "复制失败：浏览器未允许访问剪贴板；可手动选择表单内容复制。"};
    render();
  }

  // ---------------------------------------------------------------------
  // Explicit overwrite flow shared by manual save and candidate acceptance
  // ---------------------------------------------------------------------

  function describeExisting(record) {
    if (!record || typeof record !== "object") return "（无当前标注）";
    return `${provenanceText(record.provenance)} · 作者 ${record.author || "—"} · r${record.revision} · ` +
      `更新于 ${formatTime(record.updated_at)}`;
  }

  /**
   * PUT an annotation body.  A 409 provenance_protected response is shown to
   * the user with the server's own explanation; only after window.confirm
   * returns true the *same* body is resent with force:true.  No automatic
   * retry happens for revision_mismatch or any other failure.
   *
   * Returns {kind: "ok", record} | {kind: "cancelled"} | {kind: "stale", response?}
   *       | {kind: "stale-target"} | {kind: "response", response}.
   */
  async function putWithProvenanceConfirm(target, body, confirmTitle) {
    let res = await apiRequest(pathFor(target), {method: "PUT", body});
    if (state.target !== target) return {kind: "stale-target"};
    if (res.ok && isRecord(res.data)) return {kind: "ok", record: res.data};
    if (!(res.status === 409 && res.json && res.data && res.data.code === "provenance_protected")) {
      return {kind: "response", response: res};
    }
    if (body.force === true) {
      // Already explicitly forced by the caller after confirmation; never loop.
      return {kind: "response", response: res};
    }
    const existing = res.data.existing && typeof res.data.existing === "object" ? res.data.existing : null;
    if (existing && Number.isInteger(existing.revision) && existing.revision !== body.expected_revision) {
      // State changed under us: refresh first instead of forcing a stale base.
      return {kind: "stale", response: res};
    }
    const serverText = typeof res.detail === "string" && res.detail
      ? res.detail : "当前标注受来源保护，继续会覆盖现有内容。";
    const current = existing || state.current;
    const message = `${confirmTitle}\n\n服务端说明：${serverText}\n\n现有标注：${describeExisting(current)}\n\n` +
      `确认后将带 force=true 覆盖保存（基于 r${body.expected_revision}）。是否继续？`;
    if (!window.confirm(message)) return {kind: "cancelled"};
    if (state.target !== target) return {kind: "stale-target"};
    if ((state.current ? state.current.revision : 0) !== body.expected_revision) return {kind: "stale"};
    res = await apiRequest(pathFor(target), {method: "PUT", body: {...body, force: true}});
    if (state.target !== target) return {kind: "stale-target"};
    if (res.ok && isRecord(res.data)) return {kind: "ok", record: res.data};
    if (res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
      return {kind: "stale", response: res};
    }
    return {kind: "response", response: res};
  }

  /**
   * POST /restore with the same confirm-then-force rules as the upsert helper.
   * A 409 revision_mismatch is returned as "stale" so the caller reloads
   * instead of forcing a stale base.  No request is retried automatically.
   */
  async function restoreWithConfirm(target, body) {
    const path = `${pathFor(target)}/restore`;
    let res = await apiRequest(path, {method: "POST", body});
    if (state.target !== target) return {kind: "stale-target"};
    if (res.ok && isRecord(res.data)) return {kind: "ok", record: res.data};
    if (!(res.status === 409 && res.json && res.data && res.data.code === "provenance_protected")) {
      return {kind: "response", response: res};
    }
    if (body.force === true) return {kind: "response", response: res};
    const existing = res.data.existing && typeof res.data.existing === "object" ? res.data.existing : null;
    const expected = body.expected_revision === undefined ? null : body.expected_revision;
    const base = expected === null ? 0 : expected;
    const currentRevision = existing && Number.isInteger(existing.revision) ? existing.revision : 0;
    if (expected !== null && currentRevision !== base) {
      // State changed under us: refresh first instead of forcing a stale base.
      return {kind: "stale", response: res};
    }
    const serverText = typeof res.detail === "string" && res.detail
      ? res.detail : "恢复目标的内容受来源保护，继续会覆盖现有内容。";
    const message = `恢复修订将覆盖受保护的现有标注。\n\n服务端说明：${serverText}\n\n` +
      `现有标注：${describeExisting(existing || state.current)}\n\n` +
      `确认后将带 force=true 恢复到 r${body.revision}（基于 r${base}）。是否继续？`;
    if (!window.confirm(message)) return {kind: "cancelled"};
    if (state.target !== target) return {kind: "stale-target"};
    if ((state.current ? state.current.revision : 0) !== base) return {kind: "stale"};
    res = await apiRequest(path, {method: "POST", body: {...body, force: true}});
    if (state.target !== target) return {kind: "stale-target"};
    if (res.ok && isRecord(res.data)) return {kind: "ok", record: res.data};
    if (res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
      return {kind: "stale", response: res};
    }
    return {kind: "response", response: res};
  }

  async function handleStale(target, response, actionLabel) {
    if (state.target !== target) return;
    const detail = response && response.detail ? response.detail : "标注已被他人修改";
    const latest = conflictLatest(response, state.current);
    // The local form is intentionally NOT reset: only the server base moves
    // to the latest record.  The user decides via the conflict bar.
    state.current = latest;
    state.loaded = true;
    state.loadError = "";
    state.conflict = {latest, detail, action: actionLabel};
    notifyAnnotationChanged(target, latest, {refresh: true});
    state.status = {
      kind: "warning",
      text: `${actionLabel}冲突：${detail}。已读取最新状态（${latest ? `r${latest.revision}` : "无标注"}）；本地输入已保留，尚未覆盖任何内容。`,
    };
    render();
    void refreshRevisions(target);
  }

  async function handleAcceptStale(target, response) {
    if (state.target !== target) return;
    const detail = response && response.detail ? response.detail : "标注已被他人修改";
    const latest = conflictLatest(response, state.current);
    state.current = latest;
    state.loaded = true;
    state.loadError = "";
    state.conflict = {latest, detail, action: "保存"};
    notifyAnnotationChanged(target, latest, {refresh: true});
    state.status = {
      kind: "warning",
      text: `标注已被他人修改（${detail}）；已读取最新状态（${latest ? `r${latest.revision}` : "无标注"}），本地表单内容保留，候选仍保留。`,
    };
    state.aiStatus = {
      kind: "warning",
      text: "标注已被他人修改；已读取最新版本。本地表单内容与候选均保留；请确认后再次点击「采纳并保存」。",
    };
    render();
    void refreshRevisions(target);
  }

  // ---------------------------------------------------------------------
  // Actions: selection, reload, save, delete, AI suggest / accept
  // ---------------------------------------------------------------------

  async function onVariableSelected(event) {
    const target = targetFromEvent(event && event.detail);
    if (!target) return;
    if (target.owner && owner && target.owner !== owner) return;
    if (target.owner && !owner) owner = target.owner;
    state.target = target;
    state.loaded = false;
    state.loading = false;
    state.current = null;
    state.loadError = "";
    state.conflict = null;
    state.status = {kind: "", text: ""};
    state.busy = false;
    state.busyKind = "";
    state.revisions = [];
    state.revisionsLoaded = false;
    state.revisionsError = "";
    state.revisionsSeq += 1;
    state.candidates = [];
    state.candidatesMeta = null;
    state.aiStatus = {kind: "", text: ""};
    state.aiBusy = false;
    els.source.value = "";
    state.baseline = fillForm(null);
    els.panel.hidden = false;
    render();
    const reveal = event.detail?.reveal !== false;
    if (reveal) setExpanded(true);
    await loadCurrentTarget(target);
    // The editor has no height until its fields (or the load error) are visible.
    if (!reveal || state.target !== target || els.content.hidden || !els.panel.getClientRects().length) return;
    els.panel.scrollIntoView({block: "start"});
  }

  function onSelectionCleared() {
    state.seq += 1;
    state.revisionsSeq += 1;
    state.target = null;
    state.loaded = false;
    state.loading = false;
    state.current = null;
    state.loadError = "";
    state.conflict = null;
    state.status = {kind: "", text: ""};
    state.busy = false;
    state.busyKind = "";
    state.revisions = [];
    state.revisionsLoaded = false;
    state.revisionsError = "";
    state.candidates = [];
    state.candidatesMeta = null;
    state.aiStatus = {kind: "", text: ""};
    state.aiBusy = false;
    els.source.value = "";
    state.baseline = fillForm(null);
    render();
  }

  function retryLoad() {
    const target = state.target;
    if (!target || state.busy || !target.buildId) return;
    void loadCurrentTarget(target);
  }

  async function onReload() {
    const target = state.target;
    if (!target || state.busy || state.loading || !target.buildId) return;
    if (renderDirty() && !window.confirm("重新加载将丢弃当前未保存的修改，是否继续？")) return;
    const seq = ++state.seq;
    state.loading = true;
    state.loadError = "";
    state.conflict = null;
    state.status = {kind: "info", text: "正在重新加载…"};
    render();
    const ok = await ensureAvailable();
    if (state.target !== target || seq !== state.seq) return;
    if (!ok) {
      state.loading = false;
      state.loaded = false;
      state.current = null;
      state.loadError = state.unavailableReason || "变量标注功能暂不可用。";
      state.status = {kind: "", text: ""};
      state.revisions = [];
      state.revisionsLoaded = false;
      state.revisionsError = "";
      state.baseline = fillForm(null);
      render();
      return;
    }
    await loadTarget(target, seq);
  }

  async function onSave(event) {
    if (event && typeof event.preventDefault === "function") event.preventDefault();
    const target = state.target;
    if (!target || !state.loaded || state.busy || state.loading) return;
    if (!target.buildId) {
      state.status = {kind: "error", text: "当前索引缺少构建标识 build_id，无法保存标注。"};
      render();
      return;
    }
    if (state.available === false) {
      state.status = {kind: "error", text: "变量标注功能当前不可用，无法保存。"};
      render();
      return;
    }
    const parsed = readForm();
    if (parsed.errors.length) {
      state.status = {kind: "error", text: `无法保存：${parsed.errors.join("；")}`};
      render();
      return;
    }
    const expected = state.current ? state.current.revision : 0;
    const body = {
      ...parsed.fields,
      provenance: "manual",
      confidence: null,
      expected_revision: expected,
    };
    state.busy = true;
    state.busyKind = "save";
    state.status = {kind: "info", text: "正在保存标注…"};
    render();
    try {
      const result = await putWithProvenanceConfirm(target, body, "保存操作需要覆盖受保护的现有标注。");
      if (state.target !== target || result.kind === "stale-target") return;
      if (result.kind === "ok") {
        const record = result.record;
        state.loaded = true;
        state.loadError = "";
        state.conflict = null;
        state.current = record;
        state.status = {kind: "success", text: `已保存为 r${record.revision}，来源 ${provenanceText(record.provenance)}。`};
        state.baseline = fillForm(record);
        notifyAnnotationChanged(target, record, {refresh: true});
        render();
        void refreshRevisions(target);
        return;
      }
      if (result.kind === "cancelled") {
        state.status = {kind: "info", text: "已取消覆盖，未保存；表单内容保留。"};
        return;
      }
      if (result.kind === "stale") {
        await handleStale(target, result.response, "保存");
        return;
      }
      const res = result.response;
      if (res && res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
        await handleStale(target, res, "保存");
        return;
      }
      state.status = {kind: "error", text: `保存失败：${failureDetail(res, "保存标注失败")}`};
    } finally {
      endBusy(target);
    }
  }

  async function runRestore(entry) {
    const target = state.target;
    if (!target || !state.loaded || state.busy || state.loading) return;
    if (!target.buildId) {
      state.status = {kind: "error", text: "当前索引缺少构建标识 build_id，无法恢复修订。"};
      render();
      return;
    }
    const revision = entry && Number.isInteger(entry.revision) ? entry.revision : null;
    if (revision === null || revision < 1) {
      state.status = {kind: "error", text: "修订号无效，无法恢复。"};
      render();
      return;
    }
    if (entry.action === "delete") {
      state.status = {kind: "error", text: "不能恢复到删除版本；请选择更早的创建/更新版本。"};
      render();
      return;
    }
    const current = state.current;
    const expected = current ? current.revision : 0;
    const snapshot = entry.snapshot && typeof entry.snapshot === "object" ? entry.snapshot : null;
    const message = `恢复到 r${revision}？\n\n` +
      `将把 r${revision} 的快照内容写成一条新修订（不会删除历史，也不会改动其他变量）。\n\n` +
      `目标快照：${snapshot ? revisionSnapshotSummary(snapshot) : "（无快照详情）"}\n` +
      `当前标注：${current ? describeExisting(current) : "无（恢复将重新创建标注）"}\n\n` +
      "确定继续吗？";
    if (!window.confirm(message)) {
      state.status = {kind: "info", text: `已取消恢复到 r${revision}。`};
      render();
      return;
    }
    if (state.target !== target || state.busy) return;
    state.busy = true;
    state.busyKind = "restore";
    state.status = {kind: "info", text: `正在恢复到 r${revision}…`};
    render();
    try {
      const result = await restoreWithConfirm(target, {revision, expected_revision: expected});
      if (state.target !== target || result.kind === "stale-target") return;
      if (result.kind === "ok") {
        const record = result.record;
        state.loaded = true;
        state.loadError = "";
        state.conflict = null;
        state.current = record;
        state.baseline = fillForm(record);
        state.status = {
          kind: "success",
          text: `已恢复到 r${revision} 的内容，并写入新修订 r${record.revision}（来源 ${provenanceText(record.provenance)}）。`,
        };
        notifyAnnotationChanged(target, record, {refresh: true});
        render();
        void refreshRevisions(target);
        return;
      }
      if (result.kind === "cancelled") {
        state.status = {kind: "info", text: `已取消覆盖，未恢复 r${revision}。`};
        return;
      }
      if (result.kind === "stale") {
        await handleStale(target, result.response, "恢复");
        return;
      }
      const res = result.response;
      if (res && res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
        await handleStale(target, res, "恢复");
        return;
      }
      state.status = {kind: "error", text: `恢复失败：${failureDetail(res, "恢复修订失败")}`};
    } finally {
      endBusy(target);
    }
  }

  async function onDelete() {
    const target = state.target;
    if (!target || !state.loaded || !state.current || state.busy || state.loading) return;
    const record = state.current;
    const message = `删除该变量的标注？\n\n变量：${target.variable.name}\n构建：${target.buildId}\n` +
      `当前标注：${provenanceText(record.provenance)} · r${record.revision} · 作者 ${record.author || "—"}\n\n` +
      "删除只移除当前标注及标签索引，不会修改变量、设备或索引；修订历史仍会保留（本面板不提供一键恢复）。";
    if (!window.confirm(message)) {
      state.status = {kind: "info", text: "已取消删除。"};
      render();
      return;
    }
    if (state.target !== target || state.busy) return;
    state.busy = true;
    state.busyKind = "delete";
    state.status = {kind: "info", text: "正在删除标注…"};
    render();
    try {
      const path = `${pathFor(target)}?expected_revision=${encodeURIComponent(record.revision)}`;
      const res = await apiRequest(path, {method: "DELETE"});
      if (state.target !== target) return;
      if (res.ok && res.json && res.data && res.data.deleted === true) {
        state.current = null;
        state.loaded = true;
        state.loadError = "";
        state.conflict = null;
        state.baseline = fillForm(null);
        state.status = {kind: "success", text: "已删除标注；修订历史仍保留在下方。"};
        notifyAnnotationChanged(target, null, {refresh: true});
        render();
        void refreshRevisions(target);
        return;
      }
      if (res.ok && res.json && res.data && res.data.deleted === false) {
        state.current = null;
        state.loaded = true;
        state.loadError = "";
        state.conflict = null;
        state.baseline = fillForm(null);
        state.status = {kind: "info", text: "标注已不存在（可能已被删除）；已同步为无标注状态。"};
        notifyAnnotationChanged(target, null, {refresh: true});
        render();
        void refreshRevisions(target);
        return;
      }
      if (res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
        await handleStale(target, res, "删除");
        return;
      }
      state.status = {kind: "error", text: `删除失败：${failureDetail(res, "删除标注失败")}`};
    } finally {
      endBusy(target);
    }
  }

  async function onSuggest() {
    const target = state.target;
    if (!target || !state.loaded || state.aiBusy || state.busy || state.loading) return;
    if (!target.buildId) {
      state.aiStatus = {kind: "error", text: "当前索引缺少构建标识 build_id，无法生成候选。"};
      render();
      return;
    }
    const sourceText = els.source.value;
    const variable = target.variable;
    state.aiBusy = true;
    state.candidates = [];
    state.candidatesMeta = null;
    state.aiStatus = {kind: "info", text: "正在生成候选（不会写入数据库）…"};
    render();
    try {
      const res = await apiRequest("/suggest", {
        method: "POST",
        timeoutMs: 60000,
        body: {
          var: {
            key: target.varKey,
            name: variable.name,
            file: variable.file || "",
            type_name: variable.type_name || "",
            line: variable.line,
            scope: variable.scope,
            unit: variable.unit,
            build_id: target.buildId,
          },
          source_text: sourceText,
        },
      });
      if (state.target !== target) return;
      if (res.ok && res.json && res.data && Array.isArray(res.data.candidates)) {
        state.candidatesMeta = res.data;
        state.candidates = res.data.candidates;
        state.aiStatus = state.candidates.length
          ? {kind: "info", text: `已生成 ${state.candidates.length} 个候选（未保存）；请人工确认后点击「采纳并保存」。`}
          : {kind: "info", text: "没有生成候选（未保存）；可补充源码声明与注释后重试。"};
      } else {
        state.aiStatus = {kind: "error", text: `生成候选失败：${failureDetail(res, "生成候选失败")}`};
      }
    } finally {
      if (state.target === target) {
        state.aiBusy = false;
        render();
      }
    }
  }

  async function runAcceptCandidate(index) {
    const target = state.target;
    if (!target || !state.loaded || state.busy || state.aiBusy || state.loading) return;
    if (!target.buildId) {
      state.aiStatus = {kind: "error", text: "当前索引缺少构建标识 build_id，无法采纳候选。"};
      render();
      return;
    }
    const candidate = state.candidates[index];
    if (!candidate || typeof candidate !== "object") return;
    const fields = candidate.fields && typeof candidate.fields === "object" && !Array.isArray(candidate.fields)
      ? candidate.fields : {};
    if (!Object.keys(fields).length) {
      state.aiStatus = {kind: "error", text: "该候选没有可采纳的字段。"};
      render();
      return;
    }
    if (candidate.confidence === null || candidate.confidence === undefined ||
        typeof candidate.confidence === "boolean" || !Number.isFinite(Number(candidate.confidence))) {
      state.aiStatus = {kind: "error", text: "候选缺少有效的置信度，无法采纳。"};
      render();
      return;
    }

    const expected = state.current ? state.current.revision : 0;
    let force = false;
    // Writing code-ai over an existing manual/imported annotation is protected.
    // Ask first with the record that will be replaced; the server still has
    // the final say (a 409 below goes through the same confirm-and-force path).
    if (state.current && (state.current.provenance === "manual" || state.current.provenance === "imported")) {
      const message = `AI 候选将覆盖现有的${provenanceText(state.current.provenance)}。\n\n` +
        `现有标注：${describeExisting(state.current)}\n\n` +
        "保存后来源为 code-ai（AI 推断），作者记为当前操作者；候选字段会按合并写入保存。\n\n" +
        `确定覆盖并采纳候选 ${index + 1} 吗？`;
      if (!window.confirm(message)) {
        state.aiStatus = {kind: "info", text: "已取消：未覆盖现有标注，候选未保存。"};
        render();
        return;
      }
      force = true;
    }
    if (state.target !== target) return;

    const body = {
      ...fields,
      provenance: "code-ai",
      confidence: candidate.confidence,
      expected_revision: expected,
    };
    if (force) body.force = true;
    state.busy = true;
    state.busyKind = "accept";
    state.aiStatus = {kind: "info", text: "正在保存候选…"};
    render();
    try {
      const result = await putWithProvenanceConfirm(target, body, "AI 候选覆盖受保护的现有标注。");
      if (state.target !== target || result.kind === "stale-target") return;
      if (result.kind === "ok") {
        const record = result.record;
        state.loaded = true;
        state.loadError = "";
        state.conflict = null;
        state.current = record;
        state.baseline = fillForm(record);
        state.candidates = [];
        state.candidatesMeta = null;
        state.status = {kind: "success", text: `已保存为 r${record.revision}，来源 ${provenanceText(record.provenance)}。`};
        state.aiStatus = {
          kind: "success",
          text: `已采纳候选并保存为 r${record.revision}（来源 code-ai，置信度 ${formatConfidence(record.confidence ?? candidate.confidence)}）。`,
        };
        notifyAnnotationChanged(target, record, {refresh: true});
        render();
        void refreshRevisions(target);
        return;
      }
      if (result.kind === "cancelled") {
        state.aiStatus = {kind: "info", text: "已取消覆盖：候选未保存。"};
        return;
      }
      if (result.kind === "stale") {
        await handleAcceptStale(target, result.response);
        return;
      }
      const res = result.response;
      if (res && res.status === 409 && res.json && res.data && res.data.code === "revision_mismatch") {
        await handleAcceptStale(target, res);
        return;
      }
      state.aiStatus = {kind: "error", text: `保存候选失败：${failureDetail(res, "保存候选失败")}`};
    } finally {
      endBusy(target);
    }
  }

  function endBusy(target) {
    if (state.target !== target) return;
    state.busy = false;
    state.busyKind = "";
    render();
  }

  // ---------------------------------------------------------------------
  // Bootstrap
  // ---------------------------------------------------------------------

  function cacheElements() {
    Object.assign(els, {
      panel: $("annotations-panel"),
      toggle: $("annotation-toggle"),
      content: $("annotation-content"),
      target: $("annotation-target"),
      build: $("annotation-build"),
      status: $("annotation-status"),
      loadError: $("annotation-load-error"),
      loadErrorText: $("annotation-load-error-text"),
      retry: $("annotation-retry"),
      body: $("annotation-body"),
      meta: $("annotation-meta"),
      dirty: $("annotation-dirty"),
      conflict: $("annotation-conflict"),
      conflictText: $("annotation-conflict-text"),
      conflictLoad: $("annotation-conflict-load"),
      conflictEdit: $("annotation-conflict-edit"),
      conflictCopy: $("annotation-conflict-copy"),
      form: $("annotation-form"),
      displayName: $("annotation-display-name"),
      description: $("annotation-description"),
      unit: $("annotation-unit"),
      rangeMin: $("annotation-range-min"),
      rangeMax: $("annotation-range-max"),
      tags: $("annotation-tags"),
      enumAdd: $("annotation-enum-add"),
      enumRows: $("annotation-enum-rows"),
      enumEmpty: $("annotation-enum-empty"),
      save: $("annotation-save"),
      saveHint: $("annotation-save-hint"),
      reload: $("annotation-reload"),
      delete: $("annotation-delete"),
      source: $("annotation-source"),
      suggest: $("annotation-suggest"),
      aiStatus: $("annotation-ai-status"),
      candidates: $("annotation-candidates"),
      historyCount: $("annotation-history-count"),
      history: $("annotation-history"),
    });
  }

  // Model jobs share only editor identity and protection state. Never expose
  // field contents or include text pasted into the local-rules editor.
  function reportEditing(event) {
    const detail = event.detail;
    if (detail?.owner !== owner) return;
    for (const draft of drafts.values()) {
      if (draft.identity !== owner?.identity || draft.buildId !== detail.buildId) continue;
      detail.keys?.add(draft.key);
      if (draft.digest === detail.digest) detail.drafts?.push({key:draft.key,name:draft.name});
    }
    if (!detail.keys || !state.target || detail.buildId !== state.target.buildId) return;
    if (isDirtyForSwitch() || state.busy || state.conflict) detail.keys.add(state.target.varKey);
  }

  function onBatchSaved(event) {
    const target = state.target;
    if (!target || event.detail?.owner !== owner || event.detail?.buildId !== target.buildId ||
        target.indexDigest !== event.detail.digest || !state.loaded || state.busy ||
        state.loading || isDirtyForSwitch() || state.conflict) return;
    const annotation = event.detail.lookup(target.varKey);
    if ((annotation?.revision ?? null) === (state.current?.revision ?? null)) return;
    // Keep a clean editor in sync without reading each variable individually.
    state.current = annotation;
    state.baseline = fillForm(annotation);
    state.candidates = [];
    state.candidatesMeta = null;
    state.aiStatus = {kind:"", text:""};
    state.status = {kind:"info", text:annotation ? "已同步最新标注。" : "此变量当前没有标注。"};
    render();
    void refreshRevisions(target);
  }

  function bindEvents() {
    window.addEventListener("beforeunload", (event) => {
      if (!isDirtyForSwitch() && !drafts.size) return;
      event.preventDefault();
      event.returnValue = true;
    });
    els.toggle.addEventListener("click", () => setExpanded(els.content.hidden));
    try { if (sessionStorage.getItem("smartcar.ui.annotationsCollapsed") === "true") setExpanded(false); } catch {}
    window.addEventListener("smartcar:annotation-editor-check", reportEditing);
    window.addEventListener("smartcar:annotation-context-changed", onContextChanged);
    window.addEventListener("smartcar:annotation-batch-updated", onBatchSaved);
    els.form.addEventListener("submit", onSave);
    els.form.addEventListener("input", renderDirty);
    els.form.addEventListener("change", renderDirty);
    els.reload.addEventListener("click", () => { void onReload(); });
    els.delete.addEventListener("click", () => { void onDelete(); });
    els.retry.addEventListener("click", retryLoad);
    els.suggest.addEventListener("click", () => { void onSuggest(); });
    els.conflictLoad.addEventListener("click", () => { void onConflictLoad(); });
    els.conflictEdit.addEventListener("click", onConflictEdit);
    els.conflictCopy.addEventListener("click", () => { void onConflictCopy(); });
    els.enumAdd.addEventListener("click", () => {
      const row = appendEnumRow("", "");
      syncEnumEmpty();
      renderDirty();
      const keyInput = row.querySelector(".enum-key");
      if (keyInput) keyInput.focus();
    });
  }

  function boot() {
    cacheElements();
    if (!els.panel || !els.form || !els.target || !els.status || !els.enumRows) return;
    bindEvents();
    window.addEventListener("smartcar:variable-selected", onVariableSelected);
    window.addEventListener("smartcar:variable-selection-cleared", onSelectionCleared);
    window.addEventListener("smartcar:variable-select-request", onVariableSelectRequest);
    window.addEventListener("smartcar:variable-selection-clear-request", onSelectionClearRequest);
    state.baseline = fillForm(null);
    render();
    // Probe quietly.  If the gateway has no annotation API, the panel simply
    // stays hidden; selecting a variable later re-probes and shows a friendly
    // status instead of breaking the workbench.
    void ensureAvailable().then((ok) => {
      if (!ok) return;
      els.panel.hidden = false;
      render();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, {once: true});
  } else {
    boot();
  }
})();
