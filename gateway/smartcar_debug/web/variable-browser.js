// The browsed index can differ from the index driving live reads and writes.
// An unsaved annotation can veto a change of the browsed build.
export function createVariableBrowser({ui, workspace, devices, plans, annotations, renderWatch}) {
  const {$, button, element, run, notice, options} = ui;
  const {state, device, deviceSchemes, valuesFor, watchSession, temporaryWatch, mutate} = workspace;
  const {cachedIndex, renderBinding} = devices;
  const {setVariableWatch, renderPlans, hasGroups, editMembership, planMemberships} = plans;
  const {annotationForIndex, annotationSearchText, ensureAnnotations} = annotations;

  const fileLimits = new Map();
  const expandedFiles = new Set();
  const order = new Intl.Collator("zh-CN", {numeric: true, sensitivity: "base"});
  let initializedFiles = false;
  let selectedVariable = null;
  let selectedVariableDigest = "";
  async function viewIndex(key) {
    if (!key) return false;
    state.wantedIndex = key;
    const owner = annotations.owner;
    const index = await cachedIndex(key);
    if (state.wantedIndex !== key || owner !== annotations.owner) return false;
    const changing = state.index?.digest !== index.digest;
    // Switching build/index would discard unsaved annotation edits.  Ask the
    // annotation panel first (a cancelable event) and stay on the old index if
    // the user chooses to keep editing.
    if (changing && selectedVariable && selectedVariableDigest !== index.digest) {
      const request = new CustomEvent("smartcar:variable-selection-clear-request", {
        detail: {reason: "索引/构建已切换", build_id: state.index?.build_id || ""},
        cancelable: true,
      });
      if (!window.dispatchEvent(request)) {
        state.wantedIndex = state.index?.digest || "";
        if (state.index?.digest) $("indexes").value = state.index.digest;
        renderBinding();
        return false;
      }
    }
    if (changing) {
      expandedFiles.clear();
      fileLimits.clear();
      initializedFiles = false;
      $("symbol-file").value = "";
    }
    state.index = index;
    if (state.indexes.some((entry) => entry.digest === index.digest)) {
      $("indexes").value = index.digest;
    }
    if (selectedVariable && selectedVariableDigest !== index.digest) clearVariableSelection("索引已切换");
    renderSymbols();
    renderBinding();
    void ensureAnnotations(index.digest, index.build_id);
    if ($("file-manager").open) renderFileManager();
    return true;
  }
  function isSupportFile(file) {
    const parts = file.toLowerCase().replaceAll("\\", "/").split("/");
    const roots = /^(libraries|drivers?|vendor|sdk|middleware|freertos(?:-kernel)?|rtos|cmsis(?:[_-].*)?|hal|bsp|startup)$/;
    const supportSources = /^(agent(?:_.*)?|app_(?:dsp|usb|rtos)|isr|system_.*|zf_.*|fsl_.*|stm32.*_hal_.*)\.[ch]$/;
    return parts.slice(0, -1).some((part) => roots.test(part)) || supportSources.test(parts.at(-1));
  }

  function compareFiles(a, b) {
    const name = (file) => file.split("/").at(-1);
    const mainFirst = Number(!/^main\./i.test(name(a))) - Number(!/^main\./i.test(name(b)));
    return Number(isSupportFile(a)) - Number(isSupportFile(b)) ||
      mainFirst || order.compare(name(a), name(b)) || order.compare(a, b);
  }

  function filePreferenceKey() {
    return `smartcar.fileVisibility.v1.${state.snapshot?.workspace_id ?? "default"}`;
  }

  function readFilePreferences() {
    try {
      const entries = JSON.parse(localStorage.getItem(filePreferenceKey()) || "[]");
      return new Map(Array.isArray(entries) ? entries.filter((entry) =>
        Array.isArray(entry) && typeof entry[0] === "string" && typeof entry[1] === "boolean") : []);
    } catch {
      return new Map();
    }
  }

  function isListed(file, preferences) {
    return preferences.get(file) ?? !isSupportFile(file);
  }

  // Index arrays are immutable. Keep file membership when queries and live state change.
  const byFile = new WeakMap();
  function groupVariables(variables) {
    if (byFile.has(variables)) return byFile.get(variables);
    const groups = new Map();
    for (const item of variables) {
      const file = item.file || "未知文件";
      if (!groups.has(file)) groups.set(file, []);
      groups.get(file).push(item);
    }
    for (const items of groups.values()) {
      items.sort((a, b) => Number(!a.readable) - Number(!b.readable) || order.compare(a.name, b.name));
    }
    byFile.set(variables, groups);
    return groups;
  }

  function changeFilePreference(file, visible) {
    const preferences = readFilePreferences();
    if (visible === undefined) preferences.delete(file);
    else preferences.set(file, visible);
    localStorage.setItem(filePreferenceKey(), JSON.stringify([...preferences]));
    renderSymbols();
    return preferences;
  }

  function renderFileManager() {
    const query = $("file-query").value.trim().toLowerCase();
    const files = groupVariables(state.index?.variables || []);
    const names = [...files.keys()].filter((file) => file.toLowerCase().includes(query)).sort(compareFiles);
    const preferences = readFilePreferences();
    const target = $("managed-files");
    target.replaceChildren();
    if (!names.length) {
      const empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "没有匹配的文件。";
      target.append(empty);
      return;
    }
    for (const file of names) {
      const row = document.createElement("div");
      row.className = "managed-file";
      const label = document.createElement("label");
      const check = document.createElement("input");
      check.type = "checkbox";
      check.setAttribute("aria-label", `在我的列表中显示 ${file}`);
      const description = document.createElement("span");
      const name = document.createElement("strong");
      const status = document.createElement("small");
      name.textContent = file;
      description.append(name, status);
      label.append(check, description);
      const reset = button("恢复默认", () => update(undefined, true));
      const sync = (settings) => {
        check.checked = isListed(file, settings);
        reset.hidden = !settings.has(file);
        const mode = settings.has(file) ? "手动设置" : isSupportFile(file) ? "默认隐藏" : "默认显示";
        status.textContent = `${files.get(file).length} 个变量 · ${mode}`;
      };
      function update(visible, focusCheckbox = false) {
        try {
          sync(changeFilePreference(file, visible));
          if (focusCheckbox) check.focus();
        } catch (error) {
          sync(readFilePreferences());
          notice(error.message, true);
        }
      }
      check.onchange = () => update(check.checked);
      sync(preferences);
      row.append(label, reset);
      target.append(row);
    }
  }
  function renderSymbols() {
    renderDrafts();
    const target = $("symbols");
    target.replaceChildren();
    const variables = state.index?.variables || [];
    const favorites = valuesFor("favorites");
    const query = $("query").value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const preferences = readFilePreferences();
    const favoriteOnly = $("favorites-only").checked;
    const grouped = groupVariables(variables);
    const allFiles = $("symbol-scope").value === "all";
    const files = [...grouped.keys()].filter((file) => favoriteOnly
      ? grouped.get(file).some(item => favorites[item.key])
      : allFiles || isListed(file, preferences))
      .sort(compareFiles);
    $("manage-files").disabled = !variables.length;
    const previousFile = $("symbol-file").value;
    options($("symbol-file"), [["", "所有文件"], ...files.map((file) => [file, file])], previousFile);
    const selectedFile = $("symbol-file").value;
    const matches = [];
    for (const file of selectedFile ? [selectedFile] : files) {
      const entries = grouped.get(file).filter((item) => {
        if (favoriteOnly && !favorites[item.key]) return false;
        if (!query.length) return true;
        const annotation = annotationForIndex(state.index?.digest, item.key);
        const haystack = `${item.name} ${file} ${item.type_name || ""} ${annotationSearchText(annotation)}`.toLowerCase();
        return query.every((word) => haystack.includes(word));
      });
      if (entries.length) matches.push([file, entries]);
    }
    const fieldCount = matches.reduce((sum, [, entries]) => sum + entries.length, 0);
    $("symbol-count").value = state.index ? `${matches.length} 文件 · ${fieldCount} 变量` : "";
    if (!matches.length) {
      const message = document.createElement("p");
      message.className = "empty";
      message.textContent = !state.index ? "连接设备或导入 ELF / AXF 后可浏览变量。" :
        $("symbol-scope").value === "project" && !$("favorites-only").checked ?
          "我的列表没有匹配项。可管理文件或切换到全部变量。" : "没有匹配的变量。";
      target.append(message);
      return;
    }
    if (!initializedFiles && !query.length && !selectedFile) {
      expandedFiles.add(matches[0][0]);
      initializedFiles = true;
    }
    for (const [file, entries] of matches) {
      const group = document.createElement("details");
      group.className = "file-group";
      const summary = document.createElement("summary");
      summary.append(element("span", "", file), element("small", "", entries.length));
      const body = document.createElement("div");
      const forcedOpen = Boolean(selectedFile || query.length);
      group.open = forcedOpen || expandedFiles.has(file);
      const populate = () => {
        const limit = fileLimits.get(file) || 28;
        body.replaceChildren(...entries.slice(0, limit).map(renderSymbolRow));
        if (entries.length > limit) body.append(button("显示更多", () => {
          fileLimits.set(file, limit + 28);
          populate();
        }));
      };
      group.ontoggle = () => {
        if (!forcedOpen) {
          if (group.open) expandedFiles.add(file);
          else expandedFiles.delete(file);
        }
        if (group.open && !body.childNodes.length) populate();
      };
      if (group.open) populate();
      group.append(summary, body);
      target.append(group);
    }
  }

  // Keep the action name available to keyboard and screen reader users.
  const symbolIcons = new Map(Array.from($("symbol-icons").content.children, icon => [icon.dataset.icon, icon]));
  function symbolAction(icon, label, action, disabled) {
    const control = button(label, action, disabled);
    control.className = "symbol-action";
    control.title = label;
    control.setAttribute("aria-label", label);
    control.replaceChildren(symbolIcons.get(icon).cloneNode(true), document.createTextNode(label.replace(/^移除/, "")));
    return control;
  }

  function renderSymbolRow(variable) {
    const row = document.createElement("article");
    const selected = isVariableSelected(variable);
    row.className = "symbol-row";
    row.dataset.key = variable.key;
    if (selected) row.classList.add("selected");
    const annotation = annotationForIndex(state.index?.digest, variable.key);
    const title = document.createElement("div");
    title.className = "symbol-title";
    const name = document.createElement("strong");
    name.textContent = annotation?.display_name || variable.name;
    title.append(name);
    if (annotation?.display_name && annotation.display_name !== variable.name) {
      const original = document.createElement("span");
      original.className = "symbol-original";
      original.textContent = variable.name;
      original.title = "原始符号名";
      title.append(original);
    }
    if (annotation && typeof annotation.unit === "string" && annotation.unit) {
      const unit = document.createElement("span");
      unit.className = "symbol-unit";
      unit.textContent = `单位 ${annotation.unit}`;
      unit.title = "物理单位（来自变量标注；不使用索引的 unit 字段）";
      title.append(unit);
    }
    if (annotation && typeof annotation.description === "string" && annotation.description) {
      title.title = annotation.description;
    }
    const meta = document.createElement("small");
    const location = state.index?.arch === "EM_SMARTCAR" ? "注册编号 " + (variable.address / 4)
      : "0x" + variable.address.toString(16);
    meta.textContent = [variable.type_name, variable.line ? "行 " + variable.line : "", location].filter(Boolean).join(" · ");
    const tags = annotation && Array.isArray(annotation.tags)
      ? annotation.tags.filter((tag) => typeof tag === "string" && tag) : [];
    let tagRow = null;
    if (tags.length) {
      tagRow = document.createElement("div");
      tagRow.className = "symbol-tags";
      for (const tag of tags) {
        const chip = document.createElement("span");
        chip.className = "symbol-tag";
        chip.textContent = `#${tag}`;
        tagRow.append(chip);
      }
    }
    const actions = document.createElement("div");
    actions.className = "row";
    const blocked = !variable.readable || state.index?.digest !== device()?.active_index;
    const schemes = deviceSchemes();
    const groups = hasGroups(schemes) ? schemes.groups : [];
    const memberGroups = groups.filter(g => Object.hasOwn(g.variables || {}, variable.key));
    const watching = temporaryWatch.get(watchSession())?.[variable.key] != null;
    const watchLabel = element("label", "check symbol-watch");
    const watchBox = document.createElement("input");
    watchBox.type = "checkbox";
    watchBox.checked = watching;
    watchBox.disabled = blocked || !device()?.online;
    watchBox.setAttribute("aria-label", "监听 " + variable.name);
    watchBox.title = "手动临时监听，设备复位后清除，分组保持不变";
    watchBox.onchange = () => run(async () => {
      try {
        await setVariableWatch(variable.key, watchBox.checked);
      } finally {
        renderPlans();
        renderSymbols();
        renderWatch();
      }
    });
    watchLabel.append(watchBox);
    watchLabel.title = watchBox.title;
    row.append(watchLabel);
    if(schemes.active&&hasGroups(schemes)){
      const add=button(memberGroups.length?"分组 ("+memberGroups.length+")":"加入分组",
        ()=>editMembership(variable.key,variable.name),blocked||!device()?.online);
      add.title="管理分组（可多选）";
      actions.append(add);
    }
    const saved = planMemberships(variable.key);
    if (memberGroups.length) meta.append(element("span","saved-summary",
      "所属组 · "+memberGroups.map(g=>g.name+(g.enabled===false?"（停用）":"")).join("、")));
    const otherPlans = [...new Set(saved.filter(x=>x.plan.name!==schemes.active).map(x=>x.plan.name))];
    if (otherPlans.length) meta.append(element("span","saved-summary transient","其他方案 · "+otherPlans.join("、")));

    for (const [action, section, label] of [["plot", "plots", "波形"], ["favorite", "favorites", "收藏"]]) {
      const shown = valuesFor(section)[variable.key];
      actions.append(symbolAction(action === "plot" ? "wave" : "star", shown ? `移除${label}` : label,
        () => mutate(action, {key: variable.key, period: shown ? null : Math.max(20, device()?.min_period || 20)}),
        blocked || !device()?.online));
      actions.lastElementChild.classList.toggle("active", Boolean(shown));
      actions.lastElementChild.setAttribute("aria-pressed", String(Boolean(shown)));
    }
    const annotate = symbolAction("edit", "标注", () => selectVariable(variable));
    annotate.classList.add("annotation-select");
    annotate.title = "在下方变量标注面板中查看或编辑该变量的标注";
    annotate.setAttribute("aria-pressed", String(selected));
    actions.append(annotate);
    row.append(title, meta);
    if (tagRow) row.append(tagRow);
    row.append(actions);
    return row;
  }

  function isVariableSelected(variable) {
    return Boolean(selectedVariable && state.index && variable &&
      selectedVariable.key === variable.key && selectedVariableDigest === state.index.digest);
  }

  function updateSelectionHighlight() {
    for (const row of $("symbols").querySelectorAll("article[data-key]")) {
      const selected = Boolean(selectedVariable && state.index &&
        row.dataset.key === selectedVariable.key && selectedVariableDigest === state.index.digest);
      row.classList.toggle("selected", selected);
      const toggle = row.querySelector(".annotation-select");
      if (toggle) toggle.setAttribute("aria-pressed", String(selected));
    }
  }

  // Selection is intentionally narrow: clicking "标注" pins the variable and
  // hands a plain snapshot to annotations.js through a window event.  No
  // annotation state lives in the workbench core.
  function selectVariable(variable) {
    if (!variable || !state.index || !state.index.digest) return;
    const detail = {
      variable: {
        key: variable.key,
        name: variable.name,
        file: variable.file || "",
        type_name: variable.type_name || "",
        scope: variable.scope || null,
        unit: variable.unit || null,
        line: Number.isInteger(variable.line) ? variable.line : null,
      },
      build_id: state.index.build_id || "",
      index_digest: state.index.digest,
      owner: annotations.owner,
      reveal: true,
    };
    // The annotation panel may veto (user cancelled discarding unsaved edits).
    const request = new CustomEvent("smartcar:variable-select-request", {detail, cancelable: true});
    if (!window.dispatchEvent(request)) return;
    selectedVariable = variable;
    selectedVariableDigest = state.index.digest;
    updateSelectionHighlight();
    window.dispatchEvent(new CustomEvent("smartcar:variable-selected", {
      detail,
    }));
  }

  function clearVariableSelection(reason = "") {
    if (!selectedVariable) return;
    selectedVariable = null;
    selectedVariableDigest = "";
    updateSelectionHighlight();
    window.dispatchEvent(new CustomEvent("smartcar:variable-selection-cleared", {detail: {reason}}));
  }
  function changeTarget() {
    selectedVariable = null;
    selectedVariableDigest = "";
    updateSelectionHighlight();
    const detail = {owner:annotations.owner};
    window.dispatchEvent(new CustomEvent("smartcar:annotation-context-changed", {detail}));
    if (detail.savedDraft) notice(detail.savedDraft);
  }
  function renderDrafts() {
    const list = $("annotation-drafts");
    const detail = {owner:annotations.owner,buildId:state.index?.build_id,digest:state.index?.digest,drafts:[]};
    if (state.index) window.dispatchEvent(new CustomEvent("smartcar:annotation-editor-check", {detail}));
    list.replaceChildren();
    for (const draft of detail.drafts) {
      const variable = state.index.variables.find(v=>v.key === draft.key);
      if (variable) list.append(button("继续标注 " + draft.name,()=>selectVariable(variable)));
    }
    list.hidden = !list.childElementCount;
  }
  window.addEventListener("smartcar:annotation-drafts-updated",renderDrafts);
  $("query").oninput = renderSymbols;
  $("favorites-only").onchange = renderSymbols;
  $("symbol-scope").onchange = () => { $("symbol-file").value = ""; renderSymbols(); };
  $("symbol-file").onchange = renderSymbols;
  $("manage-files").onclick = () => {
    $("file-query").value = "";
    renderFileManager();
    $("file-manager").showModal();
    $("file-query").focus();
  };
  $("file-query").oninput = renderFileManager;
  addEventListener("storage", (event) => {
    if (event.key !== filePreferenceKey()) return;
    renderSymbols();
    if ($("file-manager").open) renderFileManager();
  });

  return {
    renderSymbols, viewIndex, changeTarget,
    get selectedVariable() {
      return selectedVariableDigest === state.index?.digest ? selectedVariable : null;
    },
  };
}
