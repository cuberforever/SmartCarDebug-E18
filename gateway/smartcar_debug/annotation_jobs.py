"""Short-lived, operator-initiated model jobs. No MCU commands or file access."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
import time
from uuid import uuid4

from fastapi import HTTPException
import httpx

from .annotation_model import AnnotationModel, ModelError, model_variable
from .annotation_target import (
    AnnotationTarget, MAX_BATCH, MAX_ITEMS, SCOPE, current, keys_from, scope_from,
)
from .remote import RemoteTransport

MAX_SNIPPETS = 64
HISTORY_SIZE = 8
HISTORY_TTL = 3600
ACTIVE = {"running", "applying", "undoing"}


@dataclass
class Job:
    scope: dict
    epoch: int
    model: str
    mode: str
    rows: dict
    job_id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "running"
    message: str = ""
    finished: float = 0
    stopping: bool = False
    task: asyncio.Task | None = None
    inference: asyncio.Task | None = None

    def summary(self, offset=0, limit=0):
        counts = Counter(row["state"] for row in self.rows.values())
        total = len(self.rows)
        data = dict(self.scope, job_id=self.job_id, state=self.state, mode=self.mode, model=self.model,
                    message=self.message, total=total, processed=total - counts["pending"],
                    can_undo=bool(counts["saved"] and self.state not in ACTIVE))
        data.update({key: counts[key] for key in ("ready", "saved", "skipped", "failed", "undone")})
        if limit:
            data["items"] = list(self.rows.values())[offset:offset + limit]
        return data

    def stop(self):
        self.stopping = True
        if self.inference:
            self.inference.cancel()


class AnnotationJobs:
    """Mutated only on the ASGI loop. At most one billable job at a time."""

    def __init__(self, bench, store):
        self.bench = bench
        self.target = AnnotationTarget(bench, store)
        self.config = bench.settings.annotation_ai
        self.model = AnnotationModel(self.config)
        self.jobs = {}
        self.closed = False

    def status(self):
        cfg = self.config
        unit = self.bench.devices.get(self.bench.config.get("selected"))
        reason = cfg.unavailable()
        if self.bench.settings.mode == "edge":
            reason = "云端标注由电脑 Host 发起，请在电脑工作台选择本设备"
        return dict(configured=not reason, reason=reason, endpoint_host=cfg.endpoint_host,
                    model=cfg.model, local=cfg.local, batch_size=cfg.batch_size, max_items=MAX_ITEMS,
                    max_snippets=MAX_SNIPPETS, allow_source=cfg.allow_source,
                    remote=isinstance(getattr(unit, "backend", None), RemoteTransport))

    def _expire(self):
        until = time.monotonic() - HISTORY_TTL
        for job in list(self.jobs.values()):
            if job.state not in ACTIVE and job.finished < until:
                del self.jobs[job.job_id]

    def get(self, job_id):
        self._expire()
        if job_id not in self.jobs:
            raise HTTPException(404, "标注任务不存在或已过期，请刷新标注")
        return self.jobs[job_id]

    def recent(self, scope):
        self._expire()
        return {"jobs": [self.describe(j) for j in reversed(self.jobs.values()) if j.scope == scope]}

    def describe(self, job, offset=0, limit=0):
        result = job.summary(offset, limit)
        try:
            current(self.bench, job.scope, epoch=job.epoch)
        except HTTPException as exc:
            result.update(actionable=False, inactive_reason=exc.detail, can_undo=False)
        else:
            result.update(actionable=True, inactive_reason="")
        return result

    def _available(self):
        self._expire()
        if self.closed:
            raise HTTPException(503, "网关正在退出")
        if any(j.state in ACTIVE for j in self.jobs.values()):
            raise HTTPException(409, "已有标注任务进行中，请等待完成或先取消")

    def create(self, data):
        self._available()
        if self.bench.settings.mode != "host":
            raise HTTPException(403, "请通过电脑 Host 生成标注")
        cfg = self.config
        allowed = {*SCOPE, "var_keys", "mode", "model", "endpoint_host", "source_snippets"}
        mode = data.get("mode", "fill")
        if set(data) - allowed or mode not in ("fill", "preview"):
            raise HTTPException(422, "只支持补空白或预览，不接受其他模型参数和文件路径")
        if problem := cfg.unavailable():
            raise HTTPException(503, problem)
        if (data.get("model", cfg.model) != cfg.model
                or data.get("endpoint_host", cfg.endpoint_host) != cfg.endpoint_host):
            raise HTTPException(409, "模型配置已变化，请刷新后确认")
        scope = scope_from(data)
        unit = current(self.bench, scope)
        keys = keys_from(data.get("var_keys"))
        if any(key not in unit.variables for key in keys):
            raise HTTPException(422, "所选变量不在当前索引中")
        snippets = data.get("source_snippets", {})
        if not isinstance(snippets, dict) or len(snippets) > MAX_SNIPPETS or not snippets.keys() <= set(keys):
            raise HTTPException(422, "源码片段只能对应所选变量，每次至多 64 个")
        if snippets and not cfg.allow_source:
            raise HTTPException(403, "网关未允许发送源码片段")
        if any(not isinstance(s, str) or not s.strip() or len(s) > 1500 or
               any(c not in "\r\n\t" and not c.isprintable() for c in s) for s in snippets.values()):
            raise HTTPException(422, "每个源码片段需为 1 至 1500 个字符的有效文本")
        rows = {k: dict(var_key=k, name=unit.variables[k].name, state="pending", reason="") for k in keys}
        job = Job(scope, self.bench.selection_epoch, cfg.model, mode, rows)
        while len(self.jobs) >= HISTORY_SIZE:
            del self.jobs[next(iter(self.jobs))]
        self.jobs[job.job_id] = job
        job.task = asyncio.create_task(self._run(job, "generate", keys, snippets))
        return self.describe(job)

    def action(self, job_id, action, data):
        job = self.get(job_id)
        if action == "cancel":
            if data:
                raise HTTPException(422, "取消任务不接受额外参数")
            if job.state in ACTIVE:
                job.stop()
            return self.describe(job)
        self._available()
        current(self.bench, job.scope, epoch=job.epoch)
        if action == "apply":
            keys = [k for k, r in job.rows.items() if r["state"] == "ready"]
            if set(data) == {"var_keys"}:
                chosen = keys_from(data["var_keys"])
                if not set(chosen) <= set(keys):
                    raise HTTPException(409, "只能应用本次任务中待保存的标注")
                keys = chosen
            elif set(data) != {"all"} or data["all"] is not True:
                raise HTTPException(422, "请选择要应用的标注")
        elif action == "undo" and not data:
            keys = [k for k, r in job.rows.items() if r["state"] == "saved"]
        else:
            raise HTTPException(422, "标注任务操作无效")
        if not keys:
            raise HTTPException(409, "没有可操作的标注")
        job.state = "applying" if action == "apply" else "undoing"
        job.message = ""
        job.stopping = False
        job.task = asyncio.create_task(self._run(job, action, keys))
        return self.describe(job)

    def _check(self, job):
        if job.stopping:
            raise asyncio.CancelledError
        return current(self.bench, job.scope, epoch=job.epoch)

    async def _write(self, job, action, keys):
        for start in range(0, len(keys), MAX_BATCH):
            self._check(job)
            batch = keys[start:start + MAX_BATCH]
            fields = ("var_key", "revision") if action == "undo" else ("var_key", "fields", "confidence")
            items = [{k: job.rows[key][k] for k in fields} for key in batch]
            response = await self.target.request(job, action, job_id=job.job_id, items=items)
            for saved in response["results"]:
                job.rows[saved["var_key"]].update(saved)

    async def _generate(self, job, keys, snippets):
        cfg = self.config
        # Pre-filter all existing entries, then re-check each later batch.
        # Saving still uses an atomic expected_revision=0 for in-flight edits.
        async def empty(batch):
            self._check(job)
            response = await self.target.request(job, "existing", var_keys=batch)
            present = set(response["existing"])
            for key in present:
                job.rows[key].update(state="skipped", reason="已有标注，保留原内容")
            return [key for key in batch if key not in present]

        keys = await empty(keys)
        if not keys:
            return
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=cfg.timeout_seconds) as client:
            for start in range(0, len(keys), cfg.batch_size):
                batch = keys[start:start + cfg.batch_size]
                if start:
                    batch = await empty(batch)
                if not batch:
                    continue
                unit = self._check(job)
                variables = [model_variable(n, unit.variables[k], snippets.pop(k, ""))
                             for n, k in enumerate(batch, 1)]
                job.inference = asyncio.create_task(self.model.generate(client, variables))
                try:
                    answers = await job.inference
                finally:
                    job.inference = None
                self._check(job)
                ready = []
                for key, answer in zip(batch, answers, strict=True):
                    row = job.rows[key]
                    row["state"] = "ready"
                    row.update(answer)
                    if row["state"] == "ready":
                        ready.append(key)
                if job.mode == "fill":
                    await self._write(job, "apply", ready)

    async def _run(self, job, action, keys, snippets=None):
        try:
            if action == "generate":
                await self._generate(job, keys, snippets)
            else:
                await self._write(job, action, keys)
            job.state = "cancelled" if job.stopping else "done"
        except asyncio.CancelledError:
            job.state = "cancelled"
        except (HTTPException, ModelError) as exc:
            job.state = "failed"
            job.message = exc.detail if isinstance(exc, HTTPException) else str(exc)
        except Exception:
            # A provider's raw exception can include source, a URL or a key.
            job.state = "failed"
            job.message = "处理标注失败，请刷新后检查网关配置和标注数据库"
        finally:
            if snippets is not None:
                snippets.clear()
            if job.state == "cancelled":
                job.message = "已取消，已保存的标注仍可撤销"
            for row in job.rows.values():
                if row["state"] == "pending":
                    row.update(state="skipped" if job.state == "cancelled" else "failed",
                               reason=job.message or "未处理")
            if job.state == "done" and all(r["state"] == "failed" for r in job.rows.values()):
                job.state = "failed"
                job.message = next(iter(job.rows.values()))["reason"]
            job.finished = time.monotonic()
            job.task = None

    async def aclose(self):
        self.closed = True
        tasks = []
        for job in self.jobs.values():
            if job.task:
                job.stop()
                tasks.append(job.task)
        # Never cancel an in-flight database commit. Collect its revision first.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
