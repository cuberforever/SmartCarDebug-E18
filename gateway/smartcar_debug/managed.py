"""Background device supervision and stable firmware-file discovery."""

import asyncio
from pathlib import Path

from .index import MAX_ARTIFACT


async def maintain_connection(bench):
    delay = 1
    while True:
        if not bench.managed["configured"]:
            if bench.set_managed("disabled"):
                bench.publish()
            await asyncio.sleep(2)
            continue
        if bench.config.get("stop_managed_serial"):
            if bench.set_managed("paused", attempts=0):
                bench.publish()
            bench.managed_wake.clear()
            try:
                await asyncio.wait_for(bench.managed_wake.wait(), timeout=2)
            except TimeoutError:
                pass
            continue
        if any(device.backend.online for device in bench.devices.values()):
            if bench.set_managed("online", attempts=0, error=""):
                bench.publish()
            delay = 1
            await asyncio.sleep(1)
            continue
        attempts = bench.managed["attempts"] + 1
        if bench.set_managed("connecting", attempts=attempts):
            bench.publish()
        try:
            await bench.connect_managed()
        except (OSError, ValueError, TimeoutError) as exc:
            message = str(exc) or type(exc).__name__
            if bench.set_managed("retrying", attempts=attempts, error=message, retry_ms=delay * 1000):
                bench.publish()
            bench.managed_wake.clear()
            try:
                await asyncio.wait_for(bench.managed_wake.wait(), timeout=delay)
            except TimeoutError:
                delay = min(30, delay * 2)
            else:
                delay = 1
            continue
        delay = 1
        if bench.set_managed("online", attempts=0, error=""):
            bench.publish()
        await asyncio.sleep(1)


async def watch_firmware(settings, parse_index):
    artifact = Path(settings.watch_elf)
    previous = None
    handled = None
    while True:
        await asyncio.sleep(1)
        try:
            before = artifact.stat()
            fingerprint = (before.st_size, before.st_mtime_ns)
            if fingerprint == previous and fingerprint != handled and before.st_size <= MAX_ARTIFACT:
                data = await asyncio.to_thread(artifact.read_bytes)
                after = artifact.stat()
                if fingerprint == (after.st_size, after.st_mtime_ns):
                    handled = fingerprint
                    await parse_index(data, "host-build")
            previous = fingerprint
        except (OSError, ValueError, TypeError):
            continue
        except Exception:
            # An interrupted or invalid build must not replace the active index.
            continue
