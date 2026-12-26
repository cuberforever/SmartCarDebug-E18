"use strict";

const {AnnotationJobs, summary, inactiveReason} = require("./annotation-jobs");
const {sourceDocument, inputChoices, modelLabel, confirmInput} = require("./annotation-input");

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const RECENT = "AI 标注任务";
const HISTORY = "网关最多保留最近 8 个任务，完成后保留 1 小时，重启后清空";
const UNDO = "撤销本次写入";
const REVIEW = "选择待写入标注";

function text(value) {
  return String(value ?? "").replace(/[\u0000-\u001f\u007f]/g, " ").replaceAll("$(", "$ (").trim();
}

function candidate(item) {
  const fields = item.fields;
  const tags = Array.isArray(fields.tags) ? fields.tags.map(t => "#" + text(t)) : [];
  const confidence = Number.isFinite(item.confidence) && item.confidence >= 0 && item.confidence <= 1 ?
    "置信度 " + Math.round(item.confidence * 100) + "%" : "";
  return {
    label: text(fields.display_name) || text(item.name),
    description: [text(item.name), text(fields.unit), ...tags, confidence]
      .filter(Boolean).join(" · "),
    detail: text(fields.description), key: item.var_key,
  };
}

class AnnotationAI {
  constructor(host, runtime, vscode, delay = wait) {
    this.host = host;
    this.runtime = runtime;
    this.vscode = vscode;
    this.ui = vscode.window;
    this.delay = delay;
    this.busy = false;
  }

  get available() {
    return !!(this.host.annotationAvailable && this.host.health?.capabilities?.includes("annotation_ai"));
  }

  trusted() {
    if (!this.vscode.workspace.isTrusted) throw new Error("请先信任工作区，才能使用 AI 标注。");
  }

  progress(title, work) {
    return this.ui.withProgress({
      title: "SmartCar · " + title, location: this.vscode.ProgressLocation.Notification, cancellable: true,
    }, work);
  }

  async run(action, target) {
    this.trusted();
    if (this.busy) throw new Error("已有 AI 标注任务正在操作。可在进度通知中取消。");
    this.busy = true;
    this.host.changed.fire();
    try {
      // A palette command may activate the extension before its first
      // workspace response arrives. Pin an existing selection before refresh.
      const selected = this.host.selected();
      if (!selected) await this.host.refresh(true);
      const jobs = new AnnotationJobs(this.host, this.runtime);
      if (selected) await this.host.refresh(true);
      jobs.check();
      if (action === "recent") return await this.recent(jobs);
      if (action === "single") {
        if (!target?.var_key || target.index_digest !== jobs.scope.index_digest || target.build_id !== jobs.scope.build_id ||
            !this.host.index.variables.some(v => v.key === target.var_key))
          throw new Error("标注目标已切换，请重新选择变量。");
      } else if (action !== "batch") throw new Error("未知 AI 标注操作。");
      return await this.generate(jobs, target);
    } finally {
      this.busy = false;
      this.host.changed.fire();
    }
  }

  async configure(config) {
    await this.ui.showWarningMessage("AI 标注尚未配置。" + text(config.reason), {
      modal: true, detail: "使用 OpenAI 兼容的云端模型时，请在本机网关的启动环境中设置以下变量并重启网关。\n\n" +
        "SMARTCAR_AI_BASE_URL  云服务 API 根地址（通常以 /v1 结尾）\n" +
        "SMARTCAR_AI_MODEL  模型名称\nSMARTCAR_AI_API_KEY  服务商密钥\n\n" +
        "也可以在网关 TOML 的 [annotation_ai] 中配置 enabled、base_url、model，" +
        "再用 api_key_env 指向密钥环境变量。不要把密钥放在工作区、源码或 VS Code 设置中。",
    });
  }

  async reload(jobs) {
    jobs.check();
    // A refresh begun before this job completed may observe an older revision.
    // Wait for it, then request a fresh complete list before trusting any gap.
    if (this.host.annotationCache?.loading) await this.host.annotationCache.loading;
    jobs.check();
    const result = await this.host.refreshAnnotations();
    jobs.check();
    if (!result?.available || result.stale || result.index_digest !== jobs.scope.index_digest ||
        result.build_id !== jobs.scope.build_id)
      throw new Error("未能完整读取当前固件的标注，请刷新后重试。");
    this.host.view.annotations?.refreshClean?.(jobs.scope);
  }

  blank(jobs, key) {
    return !this.host.annotationSummary(key) && !this.host.view.annotations?.hasDraft?.(jobs.scope, key);
  }

  async generate(jobs, target) {
    const config = await jobs.config();
    if (!config?.configured) return this.configure(config || {});
    if (!config.model || !config.endpoint_host || !Number.isSafeInteger(config.max_items) || config.max_items < 1)
      throw new Error("网关没有返回完整的模型或服务信息，未发送变量。");
    await this.reload(jobs);
    const document = sourceDocument(this.vscode);
    const variables = this.host.index.variables.filter(v => (!target || v.key === target.var_key) && this.blank(jobs, v.key));
    if (!variables.length) {
      void this.ui.showInformationMessage(target ?
        "此变量已有标注或本地草稿，已跳过。" : "所有变量均已有标注或草稿，无需补全。");
      return;
    }
    const choice = target ? {label: variables[0].name, variables} :
      await this.ui.showQuickPick(inputChoices(this.host, document, variables), {
        title: "AI 批量标注 · 选择范围", placeHolder: "只补全空白，跳过已有标注和本地草稿",
      });
    if (!choice) return;
    if (choice.variables.length > config.max_items)
      throw new Error("本次最多可生成 " + config.max_items + " 项，请改选当前文件或监听变量。");
    const input = await confirmInput(this.vscode, document, choice.variables, config, choice.label);
    if (!input) return;
    this.trusted();
    await this.host.refresh(true);
    const current = await jobs.config();
    if (!current?.configured || modelLabel(current) !== modelLabel(config) || current.batch_size !== config.batch_size ||
        (input.source_snippets && !current.allow_source))
      throw new Error("模型配置已更改，请重新核对发送目标。");
    if (choice.variables.some(v => !this.blank(jobs, v.key)))
      throw new Error("标注或本地草稿已更改，请重新选择范围。");
    let job = await this.track(jobs, "生成变量标注", () => jobs.create(choice.variables,
      {...input, model: config.model, endpoint_host: config.endpoint_host}));
    if (!inactiveReason(job) && input.mode === "preview" && job.state === "done" && job.ready)
      job = await this.preview(jobs, job);
    this.report(job);
    return job;
  }

  async track(jobs, title, start) {
    const job = await this.progress(title, async (progress, token) => {
      const started = await start();
      return jobs.follow(started, token, progress, this.delay);
    });
    await this.reload(jobs);
    return job;
  }

  async preview(jobs, job) {
    const results = await this.progress("加载标注预览", (progress, token) => jobs.results(job, token, progress));
    if (!results) return job;
    const valid = new Set(this.host.index.variables.map(v => v.key));
    const candidates = results.filter(item => item.state === "ready" && item.fields && valid.has(item.var_key) &&
      this.blank(jobs, item.var_key)).map(candidate);
    if (!candidates.length) {
      void this.ui.showInformationMessage("没有可写入的空白项，已跳过现有标注和本地草稿。");
      return job;
    }
    const choices = await this.ui.showQuickPick(candidates, {
      canPickMany: true, matchOnDetail: true, matchOnDescription: true, ignoreFocusOut: true,
      title: "核对 AI 标注 · 仅写入勾选项", placeHolder: "Enter 写入，Esc 稍后处理。" + HISTORY,
    });
    if (!choices?.length) return job;
    this.trusted();
    await this.reload(jobs);
    const keys = choices.map(choice => choice.key).filter(key => this.blank(jobs, key));
    if (!keys.length) {
      void this.ui.showWarningMessage("所选变量已有标注或本地草稿，已跳过。");
      return job;
    }
    return this.track(jobs, "写入所选标注", () => jobs.action(job, "apply", {var_keys: keys}));
  }

  async recent(jobs) {
    const recent = await jobs.recent();
    if (!recent.length) {
      void this.ui.showInformationMessage("当前设备会话暂无 AI 标注任务。" + HISTORY + "。");
      return;
    }
    const pick = await this.ui.showQuickPick(recent.map(job => ({
      label: (job.mode === "fill" ? "自动补全" : "选择写入") + " · " + job.total + " 项",
      description: text(job.model) + " · " + job.job_id.slice(0, 8),
      detail: [summary(job), text(inactiveReason(job))].filter(Boolean).join(" · "), job,
    })), {title: "AI 标注任务 · 当前设备会话", placeHolder: HISTORY});
    if (!pick) return;
    let job = await this.track(jobs, "查看标注任务", () => jobs.status(pick.job));
    if (inactiveReason(job)) {
      this.report(job);
      return job;
    }
    const choices = [];
    if (job.ready && job.mode === "preview") choices.push({label: REVIEW});
    if (job.can_undo) choices.push({label: UNDO, detail: "保留后来编辑过的标注"});
    if (choices.length) {
      const next = await this.ui.showQuickPick(choices, {title: summary(job), placeHolder: "选择操作"});
      if (!next) return;
      if (next.label === REVIEW) job = await this.preview(jobs, job);
      else if (next.label === UNDO) {
        const answer = await this.ui.showWarningMessage("撤销此任务写入的 AI 标注？", {modal: true,
          detail: "只撤销任务保存后未再修改的标注，保留人工修改。"}, UNDO);
        if (answer !== UNDO) return;
        this.trusted();
        job = await this.track(jobs, "撤销 AI 标注", () => jobs.action(job, "undo"));
      }
    }
    this.report(job);
    return job;
  }

  report(job) {
    if (inactiveReason(job)) {
      void this.ui.showWarningMessage("此任务只可查看，无法继续写入或撤销。" + text(inactiveReason(job)) +
        "。已保存的标注仍保留。");
      return;
    }
    const issue = job.state === "failed" || job.failed > 0;
    const detail = issue && job.message ? " · " + text(job.message) : "";
    const message = "AI 标注" + summary(job) + detail;
    const show = issue ? "showWarningMessage" : "showInformationMessage";
    // The notification may remain open. It must never block device controls,
    // other commands, or a later annotation task.
    void Promise.resolve(this.ui[show](message, RECENT)).then(choice => {
      if (choice === RECENT) return this.vscode.commands.executeCommand("rt1064Agent.gateway.annotationJobs");
    }).catch(error => this.ui.showErrorMessage(error.message));
  }
}

module.exports = {AnnotationAI};
