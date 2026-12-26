"""Own a gateway's persistent store, device sessions and background tasks."""

import asyncio
from contextlib import asynccontextmanager, closing
from uuid import uuid4

from .annotations import VariableAnnotations
from .managed import maintain_connection, watch_firmware
from .mock import MockTransport, demo_index
from .recording_storage import recover_deletions
from .retention_service import RetentionService
from .store import Store
from .triggers import TriggerService
from .annotation_jobs import AnnotationJobs
from .workbench import Workbench


def _edge_id(settings, store):
    value = settings.edge_id or store.get("edge_id")
    if settings.mode == "edge" and not value:
        value = uuid4().hex
        store.put("edge_id", value)
    return value


def _retention(bench):
    recover_deletions(bench.history, bench.recorder)
    service = RetentionService(bench.history, bench.recorder, bench.settings)
    saved = bench.store.get("retention/policy", {})
    if isinstance(saved, dict) and saved:
        try:
            service.update_policy(saved)
        except ValueError:
            pass  # Invalid persisted values must not displace the configured policy.
    return service


async def _shutdown(state, workers):
    bench = state.bench
    await state.annotation_jobs.aclose()
    # Prevent a managed reconnect or new writes while storage is being closed.
    for task in workers:
        task.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    if state.history_queries is not None:
        await state.history_queries.aclose()
    if state.retention_task is not None:
        state.retention.request_stop()
        task = state.retention_task
        if not task.done():
            _, pending = await asyncio.wait({task}, timeout=15)
            if pending:
                task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    try:
        if bench.recorder.active:
            bench.recorder.stop("网关停止")
        if bench.recorder.thread:
            await asyncio.to_thread(bench.recorder.thread.join, 3)
    finally:
        await asyncio.gather(*(unit.close() for unit in bench.devices.values()), return_exceptions=True)
        bench.streams.close()
        bench.vofa.close()
        bench.history.close()
        state.annotations.close()


@asynccontextmanager
async def gateway_runtime(app, settings, instance_id, logs_enabled, parse_index):
    """Make startup failures and normal shutdown release the same resources."""
    state = app.state
    state.store = store = Store(settings.data_dir)
    with closing(store.db):
        state.annotations = VariableAnnotations(store)
        state.bench = bench = Workbench(settings, store, instance_id)
        state.annotation_jobs = AnnotationJobs(bench, state.annotations)
        workers = []
        state.retention_task = None
        state.history_queries = None
        try:
            state.triggers = TriggerService(bench)
            edge_id = _edge_id(settings, store)
            if settings.demo:
                names = ("demo-a", "demo-b") if settings.mode == "host" else (f"{edge_id}-mcu",)
                for name in names:
                    index = store.insert(demo_index(name), "demo")
                    bench.add_device(name, name, MockTransport(index), index)
            state.retention = _retention(bench)
            state.retention_task = asyncio.create_task(state.retention.run(), name="retention")
            workers.append(asyncio.create_task(bench.collect(), name="samples"))
            if logs_enabled:
                from .log_service import LogService

                state.log_service = bench.log_service = LogService(bench)
                workers.append(asyncio.create_task(bench.log_service.run(), name="logs"))
            if settings.managed_device:
                workers.append(asyncio.create_task(maintain_connection(bench), name="managed device"))
            if settings.mode == "host" and settings.watch_elf:
                workers.append(asyncio.create_task(watch_firmware(settings, parse_index), name="ELF watcher"))
            yield store, bench, edge_id
        finally:
            await _shutdown(state, workers)
