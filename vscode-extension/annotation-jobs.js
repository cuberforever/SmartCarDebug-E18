"use strict";

const ROOT = "annotation-ai";
const JOBS = ROOT + "/jobs";
const ID = /^[a-f0-9]{32}$/;
const ACTIVE = new Set(["running", "applying", "undoing"]);
const STATES = {running: "生成中", applying: "写入中", undoing: "撤销中",
  done: "已完成", failed: "失败", cancelled: "已取消"};

function inactiveReason(job) {
  return job.actionable === false ?
    (String(job.inactive_reason || "").trim() || "设备会话或索引已变化，任务已失效") : "";
}

function summary(job) {
  return [STATES[job.state], "已写入 " + job.saved, job.ready && (job.actionable === false ? "未写入 " : "待选 ") + job.ready,
    job.skipped && "跳过 " + job.skipped, job.failed && "失败 " + job.failed,
    job.undone && "已撤销 " + job.undone].filter(Boolean).join(" · ");
}

// Pin every request to the same local Host and session, including GETs for
// pagination. No provider URL, API key or writeable device handle is needed.
class AnnotationJobs {
  constructor(host, runtime) {
    const device = host.selected();
    const context = host.annotationContext();
    if (!device?.online || !context || (device.build_id && device.build_id !== context.build_id))
      throw new Error("请先连接设备并绑定索引，或等待 Linux 程序注册变量。");
    if (!host.annotationAvailable || !host.health?.capabilities?.includes("annotation_ai"))
      throw new Error("当前网关没有 AI 标注能力。请升级并重启网关。");
    this.host = host;
    this.runtime = runtime;
    this.url = runtime.endpoint();
    this.instance = host.snapshot.instance_id;
    this.scope = {device_id: device.device_id, session_id: device.session_id, ...context};
  }

  check() {
    const d = this.host.selected();
    const c = this.host.annotationContext();
    const s = this.scope;
    if (this.url !== this.runtime.endpoint() || this.host.snapshot?.instance_id !== this.instance ||
        !d?.online || d.device_id !== s.device_id || d.session_id !== s.session_id ||
        c?.build_id !== s.build_id || c?.index_digest !== s.index_digest ||
        (d.build_id && d.build_id !== s.build_id))
      throw new Error("网关、设备会话或固件已切换。请在原会话的「AI 标注任务」中查看进度。");
  }

  async call(route, body) {
    this.check();
    const options = {url: this.url};
    if (body !== undefined) Object.assign(options, {method: "POST", body});
    try {
      const result = await this.runtime.request(route, options);
      this.check();
      return result;
    } catch (error) {
      if (error.status === 404 && route.startsWith(JOBS + "/"))
        throw new Error("标注任务已过期或网关已重启。已保存的标注仍保留，请刷新列表核对。");
      throw error;
    }
  }

  valid(job, expectedId) {
    if (typeof job?.job_id !== "string" || !ID.test(job.job_id) || (expectedId && job.job_id !== expectedId) ||
        !Object.hasOwn(STATES, job.state) || !Number.isSafeInteger(job.total) || job.total < 0 ||
        Object.keys(this.scope).some(key => job[key] !== this.scope[key]))
      throw new Error("AI 标注任务与当前设备或固件不匹配，请刷新后重试。");
    return job;
  }

  async config() {
    try { return await this.call(ROOT); }
    catch (error) {
      if (error.status === 404) throw new Error("当前网关没有 AI 标注接口，请升级并重启网关。");
      throw error;
    }
  }

  async recent() {
    const data = await this.call(JOBS + "?" + new URLSearchParams(this.scope));
    if (!Array.isArray(data?.jobs)) throw new Error("网关返回的任务列表无效。");
    return data.jobs.map(job => this.valid(job));
  }

  async create(variables, input) {
    return this.valid(await this.call(JOBS, {...this.scope, var_keys: variables.map(v => v.key), ...input}));
  }

  async action(job, verb, body = {}) {
    const id = this.valid(job).job_id;
    if (verb !== "cancel" && inactiveReason(job)) throw new Error(inactiveReason(job));
    return this.valid(await this.call(JOBS + "/" + id + "/" + verb, body), id);
  }

  async status(job, offset = 0, limit = 0) {
    const id = this.valid(job).job_id;
    return this.valid(await this.call(JOBS + "/" + id + "?offset=" + offset + "&limit=" + limit), id);
  }

  async results(job, token, progress) {
    const results = [];
    while (results.length < job.total) {
      if (token.isCancellationRequested) return;
      const page = await this.status(job, results.length, 500);
      if (inactiveReason(page)) throw new Error(inactiveReason(page));
      if (!Array.isArray(page.items) || !page.items.length || results.length + page.items.length > job.total)
        throw new Error("AI 标注结果分页不完整，请从任务列表重新查看。");
      results.push(...page.items);
      progress.report({message: "读取候选 " + results.length + " / " + job.total});
    }
    return token.isCancellationRequested ? undefined : results;
  }

  async follow(job, token, progress, delay) {
    let cancelled = false;
    while (ACTIVE.has(job.state)) {
      const message = cancelled ? "正在取消，已保存的标注可从任务列表撤销…" :
        STATES[job.state] + " · " + job.processed + " / " + job.total + " · 已写入 " + job.saved;
      progress.report({message});
      if (token.isCancellationRequested && !cancelled) {
        cancelled = true;
        try { job = await this.action(job, "cancel"); }
        catch (error) {
          // Completion can win the race with the cancel click.
          if (error.status !== 409) throw error;
          job = await this.status(job);
          if (ACTIVE.has(job.state)) throw error;
        }
        continue;
      }
      await delay(700);
      job = await this.status(job);
    }
    return job;
  }
}

module.exports = {AnnotationJobs, summary, inactiveReason};
