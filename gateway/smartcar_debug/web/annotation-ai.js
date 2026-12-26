import {
  annotationTarget, sameTarget, protectedReason, makeAnnotationClient,
  describeSubmission, buildAnnotationJob, jobRunning, modelUsage,
} from "./annotation-ai-model.js?v=2";

const PAGE = 40;
const JOB_STATES = {
  running: "正在生成", applying: "正在保存", undoing: "正在撤销",
  done: "任务完成", cancelled: "已取消", failed: "任务未完成",
};
const ITEM_STATES = {pending:"等待生成",ready:"待审核",saved:"已保存",skipped:"已跳过",failed:"失败",undone:"已撤销"};
const jobPath = job => "/jobs/" + job.job_id;
const validJob = (job, target) => sameTarget(job, target) &&
  /^[a-f0-9]{32}$/.test(job?.job_id || "") && Object.hasOwn(JOB_STATES,job.state);

function editorKeys(buildId, owner) {
  const detail = {buildId,owner,keys:new Set()};
  window.dispatchEvent(new CustomEvent("smartcar:annotation-editor-check", {detail}));
  return detail.keys;
}

export function createAnnotationJobs({ui, workspace, browser, annotations, role}) {
  const {element} = ui;
  const {device, state} = workspace;
  const $ = id => ui.$("ai-" + id);
  const dialog = $("dialog");
  const request = makeAnnotationClient();
  const current = () => annotationTarget(device(), state.index);
  const known = new Map();
  const selected = new Set(), choices = new Set(), snippets = new Map();
  let config, target, job, variables = [], matching = [], resultItems = [];
  let editing = new Set(), pinned, timer, generation = 0, start = 0, resultStart = 0;
  let busy = false, screen = "setup", catalogueReady = false;
  let synced = "", cancellingId = "", awaitingCreation = null;
  const reason = key => protectedReason(annotations.annotationForIndex(target?.index_digest, key), editing.has(key));

  function put(id, value) {
    const node = $(id);
    if (node.textContent !== String(value)) node.textContent = value;
  }

  function showError(message = "") {
    put("error", message);
    $("error").hidden = !message;
    if (message && dialog.open) $("error").scrollIntoView({block:"nearest"});
  }

  function supersede() {
    clearTimeout(timer);
    return ++generation;
  }

  function show(name) {
    screen = name;
    for (const id of ["setup","compose","job"]) $(id).hidden = id !== name;
    put("close","关闭");
    if (name === "setup") $("recent").hidden = true;
    $("options").hidden = name !== "compose";
    $("retention").hidden = name === "setup";
    for (const id of ["start","cancel","refresh","apply","apply-all","undo","new"]) $(id).hidden = true;
    put("status","");
    showError();
    $("body").scrollTop = 0;
  }

  function setup(title, message, guide = false, checking = false) {
    show("setup");
    put("setup-title", title);
    put("setup-message", message);
    $("config-guide").hidden = !guide;
    $("recheck").hidden = checking;
  }

  function updateJobList() {
    const jobs = [...known.values()];
    const recent = $("recent");
    recent.replaceChildren(new Option("新建标注任务", ""));
    jobs.forEach((item,i) => {
      const text = (i ? "任务 " + (i+1) : "最近任务") + " · " + (item.actionable === false ? "仅查看" : JOB_STATES[item.state]) + " · " + item.total + " 项";
      recent.append(new Option(text, item.job_id));
    });
    recent.value = job?.job_id || "";
    recent.hidden = !jobs.length;
  }

  function header() {
    put("context", [device()?.name || device()?.device_id || "未选择设备",
      target?.build_id && "构建 " + target.build_id.slice(0,12),
      device()?.source === "remote" && "远程设备"].filter(Boolean).join(" · "));
  }

  function busyState(locked) {
    busy = locked;
    $("recent").disabled = locked;
    for (const id of ["start","cancel","refresh","apply","apply-all","undo","new"]) $(id).disabled = locked;
    if (screen === "compose") {
      for (const input of $("compose").querySelectorAll("select,input,textarea,button")) {
        if (locked) {
          if (!input.disabled) { input.dataset.busy = "true"; input.disabled = true; }
        } else if (input.dataset.busy) {
          input.disabled = false;
          delete input.dataset.busy;
        }
      }
      $("fill").disabled = locked;
      updateCount();
    }
  }

  function unavailable() {
    return !device()?.online ? "请在工作台连接并选择在线设备。" :
      !device()?.active_index ? "请先绑定与设备匹配的固件索引，或等待车控程序注册变量。" :
      "请切回当前设备的活动索引，再为此构建生成标注。";
  }

  function targetChanged(force = false) {
    if (!target || (!force && sameTarget(target,current()))) return;
    supersede();
    busyState(false);
    $("source-text").value = "";
    target = job = null;
    known.clear(); snippets.clear(); choices.clear();
    awaitingCreation = null;
    cancellingId = "";
    variables = matching = resultItems = [];
    put("open-label","AI 标注");
    if (dialog.open) {
      header();
      setup("设备或构建已变化","已停止显示原任务。切回原设备和构建后，可通过最近任务核对结果。");
    }
  }

  async function open(single = false, newTask = false) {
    if (busy) {
      if (!dialog.open) dialog.showModal();
      return;
    }
    const token = supersede();
    const resume = !newTask && !single && sameTarget(target,current()) ? job?.job_id : "";
    target = current();
    pinned = browser.selectedVariable;
    job = null;
    known.clear(); choices.clear(); snippets.clear();
    header();
    setup("正在检查模型与标注…","",false,true);
    if (!dialog.open) dialog.showModal();
    if (role() === "edge") {
      return setup("请从电脑 Host 使用 AI 标注","车端 Edge 不启用模型。请在电脑上配置 Host，通过「远程连接」接入车端，再选择要标注的设备。");
    }
    try {
      const status = await request();
      if (token !== generation) return;
      config = status;
      if (!config.configured) return setup("尚未配置模型",config.reason || "网关未启用模型服务。",true);
      if (!config.model || !config.endpoint_host) return setup("无法核对模型","网关没有提供完整的模型名称和服务地址。");
      if (!target) return setup("暂时无法标注", unavailable());
      if (single && !pinned) return setup("请重新选择变量","在变量列表点按「标注」，再生成当前变量。");
      const [catalog, history] = await Promise.all([
        annotations.ensureAnnotations(target.index_digest, target.build_id, {force:true}),
        request("/jobs?" + new URLSearchParams(target)).catch(() => null),
      ]);
      if (token !== generation || !sameTarget(target,current())) return;
      if (!Array.isArray(history?.jobs)) {
        return setup("无法读取最近任务", "请检查连接并重新核对任务状态，避免重复生成。");
      }
      catalogueReady = Boolean(catalog?.loaded && !catalog.error);
      variables = state.index.variables || [];
      editing = editorKeys(target.build_id,annotations.owner);
      for (const item of history?.jobs || []) if (validJob(item,target)) known.set(item.job_id,item);
      const running = [...known.values()].find(jobRunning);
      // A POST may have reached the gateway even if its reply was lost.
      // Recover a new task on this exact target, including already finished jobs.
      const recovered = awaitingCreation && [...known.values()].find(item=>!awaitingCreation.has(item.job_id));
      awaitingCreation = null;
      const previous = running || recovered || known.get(resume);
      updateJobList();
      if (previous && (!newTask || running)) {
        job = previous;
        updateJobList();
        await loadJob(0);
      } else {
        compose(single);
      }
    } catch (error) {
      if (token !== generation) return;
      if (error.status === 404) setup("网关版本不支持 AI 标注","请更新网关。人工标注和本地规则候选仍可使用。");
      else setup("无法检查模型", error.status ? error.message : "请检查网关连接后重试。");
    }
  }

  function compose(single = false) {
    if (!catalogueReady) return setup("无法核对已有标注","重新加载标注后再生成，避免覆盖已有内容。");
    if (!sameTarget(current(),target)) return targetChanged();
    job = null;
    put("open-label","AI 标注");
    updateJobList();
    show("compose");
    selected.clear(); choices.clear(); snippets.clear();
    editing = editorKeys(target.build_id,annotations.owner);
    put("kind", config.local ? "本地模型" : "云端模型");
    put("model",config.model);
    put("destination",config.endpoint_host);
    const files = [...new Set(variables.map(v=>v.file).filter(Boolean))].sort((a,b)=>a.localeCompare(b,"zh-CN",{numeric:true}));
    const currentFile = ui.$("symbol-file").value || pinned?.file;
    $("file").replaceChildren(...files.map(file=>new Option(file,file)));
    if (files.includes(currentFile)) $("file").value = currentFile;
    const scope = $("scope");
    scope.querySelector('[value="single"]').disabled = !pinned;
    scope.querySelector('[value="file"]').disabled = !files.length;
    scope.value = single ? "single" : ui.$("symbol-file").value ? "file" : "manual";
    $("search").value = single ? "" : ui.$("query").value.trim();
    $("fill").checked = true;
    $("start").hidden = false;
    $("source-text").value = "";
    $("source").querySelector("details").open = false;
    changeScope();
  }

  function changeScope() {
    const scope = $("scope").value;
    $("file-field").hidden = scope !== "file";
    $("search").closest("label").hidden = scope === "single";
    if (scope !== "manual") $("search").value = "";
    selected.clear();
    snippets.clear();
    refreshMatches();
    if (scope !== "manual") for (const v of matching) if (!reason(v.key)) selected.add(v.key);
    if (scope === "manual" && pinned && !reason(pinned.key) && matching.includes(pinned)) selected.add(pinned.key);
    renderVariables();
    $("body").scrollTop = 0;
  }

  function refreshMatches() {
    start = 0;
    const scope = $("scope").value, file = $("file").value;
    const words = $("search").value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    matching = variables.filter(v=>{
      if (scope === "single" && v.key !== pinned?.key) return false;
      if (scope === "file" && v.file !== file) return false;
      if (scope === "empty" && reason(v.key)) return false;
      if (!words.length) return true;
      const text = [v.name,v.type_name,v.file].join(" ").toLowerCase();
      return words.every(word=>text.includes(word));
    });
  }

  function pager(id, total, offset, go) {
    const root = $(id);
    root.replaceChildren();
    if (total <= PAGE) return;
    for (const [label,next] of [["上一页",offset-PAGE],["下一页",offset+PAGE]]) {
      const button = element("button","",label);
      button.disabled = next < 0 || next >= total;
      button.onclick = () => go(next);
      root.append(button);
      if (next < offset) root.append(element("span","",Math.floor(offset/PAGE)+1+" / "+Math.ceil(total/PAGE)));
    }
  }

  function sourceCount() {
    const count = [...snippets.keys()].filter(key=>selected.has(key)).length;
    put("source-count","已附 " + count + " 段，最多 " + Math.min(config.max_snippets ?? 64,64) + " 段");
  }

  function updateCount() {
    const eligible = matching.filter(v=>!reason(v.key));
    const localCount = eligible.filter(v=>selected.has(v.key)).length;
    const count = selected.size, max = Math.min(8192,config.max_items || 8192);
    $("select").disabled = busy || !eligible.length;
    $("select").checked = Boolean(localCount && localCount === eligible.length);
    $("select").indeterminate = Boolean(localCount && localCount !== eligible.length);
    $("clear").disabled = busy || !count;
    put("selected","已选 " + count + " · 可选 " + eligible.length);
    put("usage",modelUsage(count,config));
    $("selected").title = "共选中 " + count + " 项，当前筛选中可选 " + eligible.length + " 项";
    const fill = $("fill").checked;
    put("start",(fill ? "生成并保存" : "生成预览") + (count ? " " + count + " 项" : ""));
    put("policy",fill ? "仅补空白，已有标注和编辑中的变量会跳过。" : "生成后先审核，再勾选要保存的候选。");
    const excessive = count > max;
    $("start").disabled = busy || !count || excessive;
    put("status",busy ? "正在提交…" : excessive ? "每次最多 " + max + " 项，请缩小范围。" : "");
    $("source").hidden = !config.allow_source || !count;
    if ($("source").hidden) $("source-text").value = "";
    else {
      const input = $("source-key"), previous = input.value;
      // Keep optional snippets out of the DOM until explicitly requested.
      if ($("source").querySelector("details").open) {
        input.replaceChildren(...variables.filter(v=>selected.has(v.key)).map(v=>new Option(v.name+" · "+(v.file||v.key),v.key)));
        if (selected.has(previous)) input.value = previous;
        $("source-text").value = snippets.get(input.value) || "";
      }
      sourceCount();
    }
  }

  function renderVariables() {
    const list = $("variables");
    list.replaceChildren();
    if (!matching.length) list.append(element("p","empty","没有匹配的变量，请更改范围或筛选条件。"));
    for (const v of matching.slice(start,start+PAGE)) {
      const row = element("label","ai-item"), box = element("input","");
      box.type = "checkbox";
      box.value = v.key;
      box.checked = selected.has(v.key);
      const why = reason(v.key);
      box.disabled = Boolean(why);
      box.setAttribute("aria-label","标注 "+v.name);
      box.onchange = () => {
        if (box.checked) selected.add(v.key);
        else { selected.delete(v.key); snippets.delete(v.key); }
        updateCount();
      };
      const text = element("span","");
      text.append(element("strong","",v.name),element("small","",
        [v.type_name,v.file,v.line && "行 "+v.line].filter(Boolean).join(" · ")));
      row.append(box,text);
      if (why) row.append(element("span","ai-outcome",why));
      list.append(row);
    }
    pager("list-pager",matching.length,start,next=>{
      start = next; renderVariables();
      $("variables").scrollIntoView({block:"start"});
    });
    updateCount();
  }

  function showSummary() {
    $("close").textContent = jobRunning(job) ? "后台运行" : "关闭";
    put("open-label", jobRunning(job) ? "AI " + job.processed + "/" + job.total : dialog.open ? "AI 标注" : "AI 结果");
    put("job-state", JOB_STATES[job.state]);
    put("progress-text", job.processed + " / " + job.total + " 项");
    $("progress").max = Math.max(1,job.total);
    $("progress").value = job.processed;
    const totals = $("counts");
    totals.replaceChildren();
    for (const [key,label] of [["ready","待审核"],["saved","已保存"],["skipped","已跳过"],["failed","失败"],["undone","已撤销"]]) {
      const entry = element("span",key==="failed" && job[key] ? "error" : "");
      entry.append(label+" ",element("strong","",job[key] ?? 0));
      totals.append(entry);
    }
    const inactive = job.actionable === false;
    put("inactive",inactive ? job.inactive_reason || "此任务已失效，仅可查看结果。" : "");
    $("inactive").hidden = !inactive;
    put("message",[job.model, job.mode === "fill" ? "自动补空白" : "先预览",job.message].filter(Boolean).join(" · "));
    if (!jobRunning(job)) cancellingId = "";
    $("cancel").hidden = !jobRunning(job);
    $("cancel").disabled = busy || cancellingId === job.job_id;
    put("cancel",cancellingId === job.job_id ? "正在取消…" : "取消任务");
    $("review").hidden = busy || jobRunning(job);
    $("new").hidden = jobRunning(job);
    $("refresh").hidden = true;
    $("undo").hidden = jobRunning(job) || !job.can_undo;
    $("undo").disabled = busy || inactive;
    $("apply").hidden = $("apply-all").hidden = true;
    $("recent").disabled = busy || jobRunning(job);
    put("status", jobRunning(job) ? "关闭面板后任务仍会继续。" : inactive ? "此任务仅可查看。" : job.can_undo ? "可撤销本任务写入的标注。" : "");
  }

  function ready(item) {
    return job.actionable !== false && item.state === "ready" && item.fields && !reason(item.var_key);
  }

  function updateChoices() {
    const eligible = resultItems.filter(ready);
    const selectedHere = eligible.filter(item=>choices.has(item.var_key)).length;
    $("page-select").checked = Boolean(eligible.length && selectedHere === eligible.length);
    $("page-select").indeterminate = Boolean(selectedHere && selectedHere !== eligible.length);
    $("page-select").disabled = busy || !eligible.length;
    $("review-select").hidden = !job.ready;
    $("apply").hidden = !job.ready;
    $("apply").disabled = busy || !choices.size || job.actionable === false;
    $("apply-all").disabled = busy || job.actionable === false;
    put("apply","保存已选 " + choices.size + " 项");
    // "All" is explicit and never includes an editor with unsaved changes.
    $("apply-all").hidden = !job.ready || Boolean(editing.size) || job.total <= PAGE;
    put("apply-all","保存全部 " + job.ready + " 项");
    put("result-title",job.total ? "第 "+(resultStart+1)+"–"+(resultStart+resultItems.length)+" 项" : "没有结果");
  }

  function renderResults() {
    const list = $("results");
    list.replaceChildren();
    for (const item of resultItems) {
      const row = element("div","ai-result");
      const box = element("input","");
      box.type = "checkbox";
      box.value = item.var_key;
      box.setAttribute("aria-label","保存 "+(item.name || item.var_key));
      box.disabled = !ready(item);
      box.checked = !box.disabled && choices.has(item.var_key);
      box.onchange = () => {
        if (box.checked) choices.add(item.var_key); else choices.delete(item.var_key);
        updateChoices();
      };
      const body = element("div","");
      const title = element("label","ai-proposal");
      title.append(element("code","",item.name || item.var_key));
      const fields = item.fields || {};
      if (fields.display_name) title.append(element("strong","",fields.display_name));
      if (fields.unit) title.append(element("span","","单位 "+fields.unit));
      title.onclick = () => { if (!box.disabled) box.click(); };
      body.append(title);
      if (fields.description) body.append(element("p","",fields.description));
      const tags = Array.isArray(fields.tags) ? fields.tags.map(tag=>"#"+tag) : [];
      if (Number.isFinite(item.confidence)) tags.push("置信度 "+Math.round(item.confidence*100)+"%");
      if (item.revision) tags.push("修订 r"+item.revision);
      if (tags.length) body.append(element("small","",tags.join(" · ")));
      const note = item.state === "ready" ? reason(item.var_key) : item.reason;
      if (note) body.append(element("small",item.state==="failed"?"error":"",note));
      const status = element("span","ai-outcome", ITEM_STATES[item.state] || item.state);
      status.dataset.state = item.state;
      row.append(box,body,status);
      list.append(row);
    }
    pager("result-pager",job.total,resultStart,next=>void loadJob(next));
    updateChoices();
  }

  async function syncAnnotations(token) {
    const stamp = [job.job_id,job.saved,job.undone].join("/");
    if (job.actionable === false || synced === stamp || (!job.saved && !job.undone)) return;
    const catalog = await annotations.ensureAnnotations(target.index_digest,target.build_id,{force:true});
    if (token !== generation) return;
    if (!catalog?.loaded || catalog.error) {
      catalogueReady = false;
      throw Error("任务已结束，标注列表暂时无法刷新。请刷新任务核对。");
    }
    synced = stamp;
    catalogueReady = true;
    window.dispatchEvent(new CustomEvent("smartcar:annotation-batch-updated", {
      detail: {
        owner:annotations.owner, buildId:target.build_id, digest:target.index_digest,
        lookup:key=>annotations.annotationForIndex(catalog.digest,key),
      },
    }));
  }

  function jobError(error) {
    busyState(false);
    cancellingId = "";
    for (const id of ["undo","apply","apply-all","review","new"]) $(id).hidden = true;
    $("refresh").hidden = false;
    if (job) $("cancel").hidden = !jobRunning(job);
    if (error.status === 404 && job) $("new").hidden = false;
    put("status","状态待核对");
    showError(error.status === 404 ? "任务已过期或网关已重启。请核对已保存的标注。" :
      error.status ? error.message : "任务状态未确认。请刷新核对，避免重复提交。");
  }

  function track(summary) {
    if (!validJob(summary,target) || (job && job.job_id !== summary.job_id)) throw Error("任务目标不匹配。");
    job = summary;
    if (!known.has(job.job_id)) {
      const older = [...known];
      known.clear(); known.set(job.job_id,job);
      for (const [key,value] of older) known.set(key,value);
    } else known.set(job.job_id,job);
    updateJobList();
  }

  async function receive(summary, token, offset, withItems) {
    if (token !== generation || !sameTarget(current(),target)) return;
    track(summary);
    busyState(false);
    if (screen !== "job") show("job");
    if (job.actionable === false) choices.clear();
    // A previous page must never be actionable while a different task's
    // result or its annotation catalogue is still being fetched.
    if (!jobRunning(job)) busyState(true);
    showSummary();
    if (jobRunning(job)) {
      $("results").replaceChildren();
      timer = setTimeout(()=>void loadJob(0,true),dialog.open?850:2400);
      return;
    }
    await syncAnnotations(token);
    if (token !== generation) return;
    if (!withItems || !Array.isArray(summary.items)) {
      if (withItems) throw Error("没有收到任务明细。");
      await loadJob(offset);
      return;
    }
    editing = editorKeys(target.build_id,annotations.owner);
    resultStart = offset;
    resultItems = summary.items;
    busyState(false);
    showSummary();
    for (const item of resultItems) if (!ready(item)) choices.delete(item.var_key);
    renderResults();
    $("body").scrollTop = 0;
  }

  async function loadJob(offset = 0, summaryOnly = false) {
    if (!job || !sameTarget(current(),target)) return targetChanged();
    const token = supersede();
    if (screen !== "job") show("job");
    showError();
    if (!summaryOnly) {
      busyState(true);
      showSummary();
      put("status","正在读取结果…");
    }
    const limit = summaryOnly ? 0 : PAGE;
    try {
      const data = await request(jobPath(job)+"?"+new URLSearchParams({offset,limit}));
      await receive(data,token,offset,!summaryOnly);
    } catch (error) {
      if (token === generation) jobError(error);
    }
  }

  async function mutate(action, payload) {
    if (busy || !sameTarget(current(),target)) return targetChanged();
    if (job?.actionable === false && ["apply","undo"].includes(action)) return;
    const token = supersede();
    busyState(true);
    showError();
    const endpoint = action ? jobPath(job)+"/"+action : "/jobs";
    try {
      if (action === "cancel") cancellingId = job.job_id;
      if (!action) awaitingCreation = new Set(known.keys());
      const response = await request(endpoint, payload);
      if (token !== generation) return;
      awaitingCreation = null;
      choices.clear();
      snippets.clear();
      $("source-text").value = "";
      await receive(response,token,0,false);
    } catch (error) {
      if (token !== generation) return;
      if (!action && error.status && error.status < 500 && error.status !== 408) {
        awaitingCreation = null;
        busyState(false); showError(error.message);
      } else {
        if (!job) {
          busyState(false);
          show("job");
          $("review").hidden = true;
          $("message").textContent = "";
          $("inactive").hidden = true;
          $("counts").replaceChildren();
          put("progress-text","");
          put("job-state","请核对提交结果");
          $("progress").removeAttribute("value");
        }
        jobError(error);
      }
    }
  }

  function submit() {
    if (busy || !sameTarget(current(),target)) return targetChanged();
    editing = editorKeys(target.build_id,annotations.owner);
    try {
      const body = buildAnnotationJob({target,variables,selected,config,fill:$("fill").checked,snippets,reason});
      if (!confirm(describeSubmission(body,config,device()?.name || target.device_id))) return;
      void mutate("",body);
    } catch (error) { showError(error.message); }
  }

  function apply(all) {
    if (!job?.ready || busy || jobRunning(job) || job.actionable === false) return;
    editing = editorKeys(target.build_id,annotations.owner);
    if (all && editing.size) return showError("当前编辑器有未保存内容，请改为勾选要保存的候选。");
    const keys = [...choices].filter(key=>!reason(key));
    if (!all && !keys.length) return showError("请选择未标注并且未在编辑中的候选。");
    if (!confirm("保存"+(all?"全部 ":"已选 ")+(all?job.ready:keys.length)+" 项候选？已有标注将跳过。")) return;
    void mutate("apply",all?{all:true}:{var_keys:keys});
  }

  $("open").onclick = () => void open();
  $("single").onclick = () => void open(true);
  $("close").onclick = () => dialog.close();
  $("recheck").onclick = () => void open();
  $("new").onclick = () => void open(false,true);
  $("recent").onchange = () => {
    const item = known.get($("recent").value);
    choices.clear();
    if (!item) return compose();
    job = item;
    void loadJob(0);
  };
  $("scope").onchange = $("file").onchange = changeScope;
  $("search").oninput = () => { refreshMatches(); renderVariables(); };
  $("select").onchange = () => {
    for (const v of matching) if (!reason(v.key)) {
      if ($("select").checked) selected.add(v.key);
      else { selected.delete(v.key); snippets.delete(v.key); }
    }
    renderVariables();
  };
  $("clear").onclick = () => { selected.clear(); snippets.clear(); renderVariables(); };
  $("fill").onchange = updateCount;
  $("source").querySelector("details").ontoggle = () => { if (screen==="compose") updateCount(); };
  $("source-key").onchange = () => { $("source-text").value = snippets.get($("source-key").value) || ""; };
  $("source-text").oninput = () => {
    const key = $("source-key").value, value = $("source-text").value;
    if (value.trim()) snippets.set(key,value); else snippets.delete(key);
    sourceCount();
  };
  $("start").onclick = submit;
  $("page-select").onchange = () => {
    for (const item of resultItems.filter(ready)) {
      if ($("page-select").checked) choices.add(item.var_key); else choices.delete(item.var_key);
    }
    renderResults();
  };
  $("apply").onclick = () => apply(false);
  $("apply-all").onclick = () => apply(true);
  $("undo").onclick = () => {
    if (!job?.can_undo || jobRunning(job) || job.actionable === false) return;
    if (confirm("撤销本任务写入的标注？此后被人工修改的项目将保留。")) void mutate("undo",{});
  };
  $("cancel").onclick = () => {
    if (jobRunning(job) && confirm("停止本次任务？已生成和已保存的结果会保留，可在任务结束后撤销本次写入。")) void mutate("cancel",{});
  };
  $("refresh").onclick = () => { if (job) void loadJob(resultStart); else void open(); };

  return {targetChanged};
}
