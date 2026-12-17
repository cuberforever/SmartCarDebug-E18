"""Regression tests for ``tools/sync_history_to_pc.py`` (PC history archive CLI).

The tests never contact a real Edge, the Orange Pi, a serial port or the user's
Host service.  Most tests inject a small fake ``HistorySync`` and inspect the
calls/summary; a loopback ``http.server`` replica of the read-only Edge routes
is used for a few end-to-end checks against the *real* ``HistorySync`` (plain
HTTP on 127.0.0.1 without a token is the only loopback test path).  All archive
writes go to temporary directories.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "gateway", ROOT / "tools"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import sync_history_to_pc as cli  # noqa: E402
from smartcar_debug.history_sync import (  # noqa: E402
    HistorySyncConfigError,
    HistorySyncError,
    HistorySyncHTTPError,
    HistorySyncPathError,
    HistorySyncProtocolError,
    HistorySyncTransportError,
    SegmentResult,
    SessionReport,
    SyncReport,
)

_REAL_HISTORYSYNC = cli.HistorySync

TOKEN = "e18-sync-cli-secret-token-7f3a"
DEVICE = "serial-0123456789abcdef"
SID_A = "a" * 32
SID_B = "b" * 32
EDGE = "https://edge.invalid:8765"
UPDATED = 1_700_000_000_000
STOPPED = 1_700_000_000_000


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _jsonl(items: list[dict]) -> bytes:
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items).encode("utf-8")


def _session(sid: str = SID_A, *, updated_at=UPDATED, stopped_at=STOPPED,
             active: bool = False, unfinished: bool = False, status: str = "completed") -> dict:
    return {
        "session_id": sid,
        "status": status,
        "stopped_at": stopped_at,
        "updated_at": updated_at,
        "active": active,
        "unfinished": unfinished,
        "device_id": DEVICE,
    }


def _segment_listing(name: str, size: int, **extra) -> dict:
    item = {"name": name, "size_bytes": size, "complete": True, "incomplete": False,
            "corrupt": False}
    item.update(extra)
    return item


def prepare_archive(dest: Path, *, sid: str = SID_A, device_id: str = DEVICE,
                    segments: dict[str, bytes] | None = None,
                    events: list[dict] | None = None,
                    samples: list[dict] | None = None,
                    write_manifest: bool = True,
                    manifest_segments="auto", manifest_events="auto",
                    manifest_samples="auto", manifest_session_id="auto",
                    manifest_device_id="auto", updated_at=UPDATED):
    """Create a realistic archive directory plus manifest; returns its manifest."""

    session_dir = Path(dest) / device_id / "sessions" / sid
    recordings = session_dir / "recordings"
    recordings.mkdir(parents=True, exist_ok=True)

    segment_entries = []
    for name, data in (segments or {}).items():
        (recordings / name).write_bytes(data)
        segment_entries.append({
            "name": name, "size": len(data), "sha256": _sha(data),
            "complete": True, "incomplete": False, "corrupt": False,
            "hash_verified": False, "hash_source": "none", "downloaded_at": UPDATED,
        })

    def snapshot(items, key):
        if items is None:
            return None
        raw = _jsonl(items)
        (session_dir / f"{key}.jsonl").write_bytes(raw)
        return {
            "status": "archived", "complete": True, "count": len(items), "total": len(items),
            "sha256": _sha(raw), "file": f"{key}.jsonl", "updated_at": UPDATED,
            "hash_verified": False, "hash_source": "none",
        }

    events_info = snapshot(events, "events")
    samples_info = snapshot(samples, "samples")
    manifest = {
        "schema": 1,
        "device_id": device_id if manifest_device_id == "auto" else manifest_device_id,
        "session_id": sid if manifest_session_id == "auto" else manifest_session_id,
        "session_updated_at": updated_at,
        "session_status": "completed",
        "session_stopped_at": STOPPED,
        "stable": True,
        "updated_at": "2026-01-01T00:00:01Z",
        "complete": True,
        "segments": segment_entries if manifest_segments == "auto" else manifest_segments,
        "events": events_info if manifest_events == "auto" else manifest_events,
        "samples": samples_info if manifest_samples == "auto" else manifest_samples,
    }
    if write_manifest:
        (session_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def _snapshot_tree(root: Path) -> dict[str, tuple[int, bytes]]:
    if not root.exists():
        return {}
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            result[str(path.relative_to(root))] = (stat.st_mtime_ns, path.read_bytes())
    return result


def make_report(destination: Path, *, device_id: str = DEVICE, session_id: str = SID_A,
                segment_name: str | None = None, segment_status: str = "downloaded",
                segment_size: int = 128, segment_sha: str = "a" * 64,
                events: bool = True, samples: bool = False,
                event_status: str = "archived", errors: list[dict] | None = None):
    """Build a real SyncReport for the fake HistorySync to return."""

    session_dir = Path(destination) / device_id / "sessions" / session_id
    name = segment_name or f"{session_id}-0000.mcap"
    if segment_status == "failed":
        segment = SegmentResult(session_id=session_id, name=name, status="failed",
                                error="segment failed", error_type="HistorySyncTransportError")
    else:
        skipped = segment_status == "skipped"
        segment = SegmentResult(
            session_id=session_id, name=name, status=segment_status,
            path=str(session_dir / "recordings" / name), size=segment_size,
            sha256=segment_sha, hash_verified=False,
            manifest_hash_verified=skipped, hash_source="manifest" if skipped else "none")
    error_list = list(errors or [])
    if segment_status == "failed" and not error_list:
        error_list.append({
            "scope": "segment", "session_id": session_id, "segment": name,
            "type": "HistorySyncTransportError", "message": "segment failed",
        })
    events_info = None
    if events:
        events_info = {
            "status": event_status, "count": 2, "total": 2, "sha256": "b" * 64,
            "hash_source": "manifest" if event_status == "skipped" else "none",
            "hash_verified": False, "manifest_hash_verified": event_status == "skipped",
        }
    samples_info = None
    if samples:
        samples_info = {
            "status": "archived", "count": 3, "total": 3, "sha256": "c" * 64,
            "hash_source": "none", "hash_verified": False, "manifest_hash_verified": False,
        }
    sreport = SessionReport(
        session_id=session_id, directory=str(session_dir),
        status="complete" if not error_list else "partial", segments=[segment],
        events=events_info, samples=samples_info, errors=error_list)
    return SyncReport(
        device_id=device_id, base_url=EDGE, destination=str(destination),
        started_at="2026-01-01T00:00:00Z", finished_at="2026-01-01T00:00:01Z",
        sessions=[sreport], errors=error_list)


class FakeHistorySync:
    """Small in-process stand-in that records how the CLI uses HistorySync."""

    instances: list["FakeHistorySync"] = []

    def __init__(self, base_url, *, device_id, destination, ca_file=None, token="",
                 include_samples=False, include_events=True, **kwargs):
        self.base_url = str(base_url).rstrip("/")
        self.device_id = device_id
        self.destination = Path(destination)
        self.ca_file = ca_file
        self.token = token
        self.include_samples = include_samples
        self.include_events = include_events
        self.extra_kwargs = kwargs
        self.sessions: list[dict] = []
        self.segments: dict[str, list[dict]] = {}
        self.segment_exceptions: dict[str, BaseException] = {}
        self.sessions_exception: BaseException | None = None
        self.sync_exception: BaseException | None = None
        self.report = None
        self.on_sync = None
        self.sync_called = False
        self.sync_kwargs = None
        self.iter_sessions_kwargs = None
        self.iter_segments_calls: list[dict] = []
        FakeHistorySync.instances.append(self)
        FakeHistorySync.last = self

    @property
    def device_root(self) -> Path:
        return self.destination / self.device_id

    def session_dir(self, session_id) -> Path:
        if (not isinstance(session_id, str) or not session_id or session_id in {".", ".."}
                or "/" in session_id or "\\" in session_id):
            raise HistorySyncPathError("session_id 不是安全目录名")
        return self.device_root / "sessions" / session_id

    def iter_sessions(self, **kwargs):
        self.iter_sessions_kwargs = dict(kwargs)
        if self.sessions_exception is not None:
            raise self.sessions_exception
        return iter([dict(item) for item in self.sessions])

    def iter_segments(self, **kwargs):
        self.iter_segments_calls.append(dict(kwargs))
        sid = kwargs.get("session_id")
        exc = self.segment_exceptions.get(sid)
        if exc is not None:
            raise exc
        return iter([dict(item) for item in self.segments.get(sid, [])])

    def sync(self, **kwargs):
        self.sync_called = True
        self.sync_kwargs = dict(kwargs)
        if self.sync_exception is not None:
            raise self.sync_exception
        if self.on_sync is not None:
            return self.on_sync(self, kwargs)
        if self.report is not None:
            return self.report
        return SyncReport(device_id=self.device_id, base_url=self.base_url,
                          destination=str(self.destination),
                          started_at="2026-01-01T00:00:00Z",
                          finished_at="2026-01-01T00:00:01Z", sessions=[], errors=[])


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sync-cli-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name).resolve()
        self.token_file = self.tmp_path / "edge.token"
        self.token_file.write_text(TOKEN + "\n", encoding="utf-8")
        self.dest = self.tmp_path / "archive"
        self.edge = EDGE
        FakeHistorySync.instances.clear()
        FakeHistorySync.last = None

    # -- invocation helpers -------------------------------------------------
    def argv(self, *extra, device_id=DEVICE, token_file=None, dest=None, edge=None):
        args = ["--edge", edge or self.edge, "--dest", str(dest or self.dest)]
        if token_file is None:
            args += ["--token-file", str(self.token_file)]
        elif token_file is not False:
            args += ["--token-file", str(token_file)]
        if device_id is not None:
            args += ["--device-id", device_id]
        args += [str(item) for item in extra]
        return args

    def run_cli(self, argv, *, patch_sync=True, resolver=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            if patch_sync:
                # Tests may already have patched HistorySync with a configured
                # fake instance; in that case keep their patch.
                if cli.HistorySync is _REAL_HISTORYSYNC:
                    stack.enter_context(mock.patch.object(cli, "HistorySync", FakeHistorySync))
                if resolver is None:
                    resolver = mock.Mock(
                        side_effect=AssertionError("resolve_device_id should not be called"))
                stack.enter_context(mock.patch.object(cli, "resolve_device_id", resolver))
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(argv)
        raw_out, raw_err = stdout.getvalue(), stderr.getvalue()
        summary = json.loads(raw_out)  # exactly one JSON document on stdout
        return SimpleNamespace(code=code, summary=summary, stdout=raw_out, stderr=raw_err)

    def fake(self) -> FakeHistorySync:
        return FakeHistorySync.last

    def write_token(self, content: str, name: str = "custom.token") -> Path:
        path = self.tmp_path / name
        path.write_text(content, encoding="utf-8")
        return path


# ---------------------------------------------------------------------------
# Argument validation / help
# ---------------------------------------------------------------------------


class ArgumentValidationTests(CliTestBase):
    def test_help_lists_all_documented_options_and_host_edge_note(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--help"])
        text = out.getvalue()
        self.assertEqual(code, 0)
        for flag in ("--edge", "--ca", "--token-file", "--device-id", "--dest",
                     "--sessions", "--recordings", "--events", "--no-events",
                     "--samples", "--verify", "--dry-run"):
            self.assertIn(flag, text, flag)
        self.assertIn("Host", text)
        self.assertIn("不代理", text)
        self.assertIn("退出码", text)
        self.assertEqual(err.getvalue(), "")

    def test_version_exits_zero(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("sync_history_to_pc", out.getvalue())

    def test_missing_required_arguments_exit_2_with_json_summary(self):
        result = self.run_cli(["--dest", str(self.dest)])
        self.assertEqual(result.code, 2)
        self.assertEqual(result.summary["exit_code"], 2)
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["error"]["type"], "arguments")
        self.assertEqual(result.summary["error"]["phase"], "arguments")
        self.assertIn("--edge", result.summary["error"]["message"])
        self.assertIn("usage:", result.stderr)
        self.assertEqual(FakeHistorySync.instances, [])

    def test_missing_dest_exits_2(self):
        result = self.run_cli(["--edge", self.edge])
        self.assertEqual(result.code, 2)
        self.assertFalse(result.summary["ok"])
        self.assertIn("--dest", result.summary["error"]["message"])

    def test_unknown_option_and_fake_off_switches_exit_2(self):
        for bad in ("--no-recordings", "--no-sessions", "--bogus-option"):
            with self.subTest(option=bad):
                result = self.run_cli(self.argv(bad))
                self.assertEqual(result.code, 2)
                self.assertIn(bad, result.summary["error"]["message"])
                self.assertEqual(FakeHistorySync.instances, [])

    def test_device_id_and_device_name_are_mutually_exclusive(self):
        result = self.run_cli(self.argv("--device-name", "car-01"))
        self.assertEqual(result.code, 2)
        self.assertIn("--device-name", result.summary["error"]["message"])
        self.assertEqual(FakeHistorySync.instances, [])

    def test_empty_token_file_exit_2(self):
        path = self.write_token(" \n\t\n")
        result = self.run_cli(self.argv(token_file=path))
        self.assertEqual(result.code, 2)
        self.assertIn("token 文件为空", result.summary["error"]["message"])
        self.assertEqual(FakeHistorySync.instances, [])

    def test_missing_token_file_exit_2(self):
        path = self.tmp_path / "does-not-exist.token"
        result = self.run_cli(self.argv(token_file=path))
        self.assertEqual(result.code, 2)
        self.assertIn("token 文件不存在", result.summary["error"]["message"])
        self.assertEqual(FakeHistorySync.instances, [])

    def test_multiline_token_rejected_without_echoing_content(self):
        path = self.write_token("first-secret-part\nsecond-secret-part\n")
        result = self.run_cli(self.argv(token_file=path))
        self.assertEqual(result.code, 2)
        self.assertIn("多行", result.summary["error"]["message"])
        for text in (result.stdout, result.stderr):
            self.assertNotIn("first-secret-part", text)
            self.assertNotIn("second-secret-part", text)

    def test_destination_that_is_a_file_exit_2_without_network(self):
        dest_file = self.tmp_path / "not-a-dir.txt"
        dest_file.write_text("x", encoding="utf-8")
        result = self.run_cli(self.argv(dest=dest_file), patch_sync=False)
        self.assertEqual(result.code, 2)
        self.assertIn("不是目录", result.summary["error"]["message"])

    def test_plain_http_token_to_remote_rejected_exit_2(self):
        self.dest.mkdir()
        result = self.run_cli(
            self.argv(edge="http://192.168.1.50:8765"), patch_sync=False)
        self.assertEqual(result.code, 2)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncConfigError")
        self.assertIn("HTTP", result.summary["error"]["message"])
        self.assertFalse(self.dest.exists() and any(self.dest.iterdir()))

    def test_invalid_edge_url_and_unsafe_device_id_exit_2(self):
        self.dest.mkdir()
        cases = [
            (self.argv(edge="not-a-url"), "base_url"),
            (self.argv(edge="https://127.0.0.1:8765/api/v1"), "base_url"),
            (self.argv(device_id="../escape"), "device_id"),
        ]
        for argv, needle in cases:
            with self.subTest(argv=argv):
                result = self.run_cli(argv, patch_sync=False)
                self.assertEqual(result.code, 2)
                self.assertFalse(result.summary["ok"])
                self.assertIn(needle, result.summary["error"]["message"])

    def test_empty_edge_and_dest_values_exit_2(self):
        for argv in (["--edge", "   ", "--dest", str(self.dest)],
                     ["--edge", self.edge, "--dest", "   "]):
            with self.subTest(argv=argv):
                result = self.run_cli(argv)
                self.assertEqual(result.code, 2)
                self.assertEqual(result.summary["error"]["type"], "arguments")


# ---------------------------------------------------------------------------
# Device resolution / Host-vs-Edge hint / options passed to HistorySync
# ---------------------------------------------------------------------------


class ResolutionAndWarningTests(CliTestBase):
    def test_resolves_device_id_with_resolve_device_id_and_passes_options(self):
        resolver = mock.Mock(return_value="serial-resolved-1")
        ca_path = self.tmp_path / "ca.pem"
        ca_path.write_text("-----BEGIN CERTIFICATE-----\nnot-used-by-fake\n", encoding="utf-8")
        result = self.run_cli(
            self.argv("--dry-run", "--device-name", "car-01", "--ca", str(ca_path),
                      device_id=None),
            resolver=resolver,
        )
        self.assertEqual(result.code, 0)
        resolver.assert_called_once()
        kwargs = resolver.call_args.kwargs
        self.assertEqual(kwargs["name"], "car-01")
        self.assertEqual(kwargs["ca_file"], str(ca_path))
        self.assertEqual(kwargs["token"], TOKEN)
        self.assertEqual(result.summary["edge"]["device_id"], "serial-resolved-1")
        self.assertEqual(result.summary["edge"]["device_id_source"], "resolved")
        fake = self.fake()
        self.assertEqual(fake.device_id, "serial-resolved-1")
        self.assertEqual(fake.ca_file, str(ca_path))
        self.assertEqual(fake.token, TOKEN)  # trailing newline stripped
        self.assertFalse(fake.include_samples)
        self.assertTrue(fake.include_events)
        self.assertFalse(fake.sync_called)

    def test_explicit_device_id_skips_resolution(self):
        result = self.run_cli(self.argv("--dry-run"))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.summary["edge"]["device_id"], DEVICE)
        self.assertEqual(result.summary["edge"]["device_id_source"], "explicit")

    def test_resolver_config_error_is_exit_2(self):
        resolver = mock.Mock(side_effect=HistorySyncConfigError(
            "workspace 中有 2 台设备（a, b），无法唯一确定 device_id"))
        result = self.run_cli(self.argv("--dry-run", device_id=None), resolver=resolver)
        self.assertEqual(result.code, 2)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncConfigError")
        self.assertEqual(result.summary["error"]["phase"], "resolve")
        self.assertEqual(FakeHistorySync.instances, [])

    def test_resolver_http_error_is_exit_1(self):
        resolver = mock.Mock(side_effect=HistorySyncHTTPError(
            401, "GET", "/api/v1/workspace", detail="bad token"))
        result = self.run_cli(self.argv("--dry-run", device_id=None), resolver=resolver)
        self.assertEqual(result.code, 1)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncHTTPError")
        self.assertEqual(result.summary["error"]["phase"], "resolve")
        self.assertFalse(result.summary["ok"])

    def test_host_alias_device_id_produces_host_edge_warning(self):
        resolver = mock.Mock(return_value="edge-deadbeef")
        result = self.run_cli(self.argv("--dry-run", device_id=None), resolver=resolver)
        self.assertEqual(result.code, 0)
        joined = " ".join(result.summary["warnings"])
        self.assertIn("edge-", joined)
        self.assertIn("Host", joined)
        self.assertIn("不代理", joined)
        self.assertIn("警告", result.stderr)
        # The note is also always present in the summary.
        self.assertIn("不代理", " ".join(result.summary["edge"]["notes"]))

    def test_explicit_edge_prefixed_device_id_also_warns(self):
        result = self.run_cli(self.argv("--dry-run", device_id="edge-0123"))
        self.assertEqual(result.code, 0)
        self.assertIn("Host", " ".join(result.summary["warnings"]))

    def test_missing_token_file_warns_but_does_not_block(self):
        result = self.run_cli(self.argv("--dry-run", token_file=False))
        self.assertEqual(result.code, 0)
        self.assertIn("未提供 --token-file", " ".join(result.summary["warnings"]))
        self.assertEqual(result.summary["auth"], {"mode": "none", "token_present": False,
                                                  "token_file": None})
        self.assertEqual(self.fake().token, "")

    def test_sessions_recordings_flags_are_accepted_but_always_on(self):
        for extra in ((), ("--sessions", "--recordings")):
            with self.subTest(extra=extra):
                result = self.run_cli(self.argv("--dry-run", *extra))
                self.assertEqual(result.code, 0)
                self.assertTrue(result.summary["options"]["sessions"])
                self.assertTrue(result.summary["options"]["recordings"])


# ---------------------------------------------------------------------------
# Dry-run planning
# ---------------------------------------------------------------------------


class DryRunTests(CliTestBase):
    def _prime_two_sessions(self, fake: FakeHistorySync):
        data_a = b"MCAP-segment-A" * 10
        data_b = b"MCAP-segment-B" * 5
        fake.sessions = [_session(SID_A), _session(SID_B)]
        fake.segments = {
            SID_A: [
                _segment_listing(SID_A + "-0000.mcap", len(data_a)),
                _segment_listing(SID_A + "-0001.mcap", 7),
            ],
            SID_B: [_segment_listing(SID_B + "-0000.mcap", len(data_b))],
        }
        return data_a, data_b

    def test_fresh_dry_run_plans_without_writing_or_downloading(self):
        resolver = mock.Mock(return_value=DEVICE)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        self._prime_two_sessions(fake)
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", device_id=None), resolver=resolver)
        code, summary = result.code, result.summary
        self.assertEqual(code, 0)
        fake = self.fake()
        self.assertFalse(fake.sync_called)
        self.assertFalse(fake.include_samples)
        self.assertTrue(fake.include_events)
        self.assertEqual(fake.iter_sessions_kwargs.get("order"), "asc")
        self.assertEqual(len(fake.iter_segments_calls), 2)
        for call in fake.iter_segments_calls:
            self.assertIs(call.get("include_incomplete"), False)
            self.assertIs(call.get("include_corrupt"), True)

        # No directory, report, manifest, recording or .part was created.
        self.assertFalse(self.dest.exists())
        self.assertEqual(sorted(p.name for p in self.tmp_path.iterdir()), ["edge.token"])

        self.assertEqual(summary["mode"], "dry-run")
        self.assertTrue(summary["ok"])
        self.assertIsNone(summary["report_path"])
        self.assertFalse(summary["report_written"])
        self.assertIsNone(summary["verification"])
        plan = summary["plan"]
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["counts"]["sessions"], {"total": 2, "planned": 2, "failed": 0})
        self.assertEqual(plan["counts"]["segments"]["total"], 3)
        self.assertEqual(plan["counts"]["segments"]["would_download"], 3)
        self.assertEqual(plan["counts"]["segments"]["would_skip"], 0)
        self.assertEqual(plan["counts"]["segments"]["bytes_to_download"], 140 + 7 + 70)
        self.assertEqual(plan["counts"]["events"], {"would_archive": 2, "would_skip": 0})
        self.assertEqual(plan["counts"]["samples"], {"would_archive": 0, "would_skip": 0})
        self.assertEqual(len(plan["would_download"]), 3)
        self.assertEqual(plan["would_skip"], [])
        self.assertEqual({item["name"] for item in plan["would_download"]},
                         {SID_A + "-0000.mcap", SID_A + "-0001.mcap", SID_B + "-0000.mcap"})
        for entry in plan["sessions"]:
            self.assertEqual(entry["action"], "archive")
            self.assertEqual(entry["events"]["action"], "archive")
            self.assertEqual(entry["samples"]["action"], "disabled")
        self.assertEqual(summary["counts"], plan["counts"])
        self.assertEqual(summary["sessions"], plan["sessions"])

    def test_existing_complete_archive_is_listed_as_skip_and_nothing_changes(self):
        seg_a = b"existing-segment-A" * 8
        seg_new = b"new-segment-data"
        prepare_archive(self.dest, segments={SID_A + "-0000.mcap": seg_a},
                        events=[{"seq": 1, "kind": "note"}])
        before = _snapshot_tree(self.dest)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: [
            _segment_listing(SID_A + "-0000.mcap", len(seg_a)),
            _segment_listing(SID_A + "-0001.mcap", len(seg_new)),
        ]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet"))

        self.assertEqual(result.code, 0)
        plan = result.summary["plan"]
        self.assertEqual(plan["counts"]["segments"]["would_skip"], 1)
        self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
        self.assertEqual([item["name"] for item in plan["would_skip"]], [SID_A + "-0000.mcap"])
        self.assertEqual(plan["would_skip"][0]["hash_source"], "manifest")
        self.assertIn("manifest", plan["would_skip"][0]["reason"])
        self.assertEqual([item["name"] for item in plan["would_download"]],
                         [SID_A + "-0001.mcap"])
        self.assertIn("本地不存在", plan["would_download"][0]["reason"])
        self.assertEqual(plan["counts"]["events"], {"would_archive": 0, "would_skip": 1})
        self.assertEqual(plan["sessions"][0]["events"]["action"], "skip")
        self.assertEqual(plan["sessions"][0]["events"]["hash_source"], "manifest")
        self.assertFalse(fake.sync_called)
        self.assertEqual(_snapshot_tree(self.dest), before)
        self.assertFalse((self.dest / "sync-report.json").exists())

    def test_same_size_tampered_segment_would_be_redownloaded_not_skipped(self):
        seg_name = SID_A + "-0000.mcap"
        original = b"AAAAAAAAAAAAAAAA"
        prepare_archive(self.dest, segments={seg_name: original},
                        events=[{"seq": 1}])
        (self.dest / DEVICE / "sessions" / SID_A / "recordings" / seg_name).write_bytes(
            b"BBBBBBBBBBBBBBBB")  # same length, different bytes
        before = _snapshot_tree(self.dest)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: [_segment_listing(seg_name, len(original))]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet"))
        self.assertEqual(result.code, 0)
        plan = result.summary["plan"]
        self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
        self.assertEqual(plan["counts"]["segments"]["would_skip"], 0)
        self.assertIn("manifest", plan["would_download"][0]["reason"])
        self.assertEqual(len(plan["sessions"][0]["segments"]), 1)
        self.assertEqual(plan["sessions"][0]["segments"][0]["local_size"], len(original))
        # Dry-run neither repairs nor alters the tampered file.
        self.assertEqual(_snapshot_tree(self.dest), before)

    def test_missing_manifest_digest_or_missing_manifest_is_never_a_size_only_skip(self):
        seg_name = SID_A + "-0000.mcap"
        data = b"same-size-content"
        for label, use_manifest in (("manifest-entry-without-sha", True),
                                    ("no-manifest-file", False)):
            with self.subTest(case=label):
                archive = self.tmp_path / ("case-" + label)
                prepare_archive(
                    archive, segments={seg_name: data}, events=[{"seq": 1}],
                    write_manifest=use_manifest,
                    manifest_segments=([{"name": seg_name, "size": len(data),
                                         "complete": True}] if use_manifest else "auto"))
                fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=archive)
                fake.sessions = [_session(SID_A)]
                fake.segments = {SID_A: [_segment_listing(seg_name, len(data))]}
                with mock.patch.object(cli, "HistorySync", return_value=fake):
                    result = self.run_cli(self.argv("--dry-run", "--quiet", dest=archive))
                self.assertEqual(result.code, 0)
                plan = result.summary["plan"]
                self.assertEqual(plan["counts"]["segments"]["would_skip"], 0)
                self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
                self.assertIn("摘要基准", plan["would_download"][0]["reason"])
                self.assertEqual(plan["sessions"][0]["segments"][0]["action"], "download")

    def test_server_supplied_sha256_is_a_valid_skip_anchor_even_without_manifest(self):
        seg_name = SID_A + "-0000.mcap"
        data = b"server-hashed-segment"
        archive = self.tmp_path / "server-hash-archive"
        prepare_archive(archive, segments={seg_name: data}, write_manifest=False,
                        manifest_segments=None)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=archive)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: [_segment_listing(seg_name, len(data), sha256=_sha(data))]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet", dest=archive))
        self.assertEqual(result.code, 0)
        plan = result.summary["plan"]
        self.assertEqual(plan["counts"]["segments"]["would_skip"], 1)
        self.assertEqual(plan["would_skip"][0]["hash_source"], "server")
        # A mismatching server digest must fall back to download.
        fake.segments = {SID_A: [_segment_listing(seg_name, len(data), sha256="0" * 64)]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet", dest=archive))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.summary["plan"]["counts"]["segments"]["would_download"], 1)
        self.assertIn("服务端摘要", result.summary["plan"]["would_download"][0]["reason"])

    def test_snapshot_skip_requires_stable_session_updated_at_and_matching_hash(self):
        data = b"snapshot-data"
        seg_name = SID_A + "-0000.mcap"
        good_events = [{"seq": 1}]
        base = self.tmp_path / "snapshot-cases"

        def make_case(name, *, session=None, manifest_events="auto", tamper=False):
            archive = base / name
            prepare_archive(archive, segments={seg_name: data}, events=good_events,
                            manifest_events=manifest_events)
            if tamper:
                (archive / DEVICE / "sessions" / SID_A / "events.jsonl").write_bytes(
                    b'{"seq": 2}\n')
            return archive, session or _session(SID_A)

        cases = {
            "valid": {},
            "active-session": {"session": _session(SID_A, active=True)},
            "unfinished-session": {"session": _session(SID_A, unfinished=True)},
            "missing-stopped-at": {"session": _session(SID_A, stopped_at=None)},
            "updated-at-changed": {"session": _session(SID_A, updated_at=UPDATED + 1)},
            "tampered-events": {"tamper": True},
            "incomplete-manifest": {"manifest_events": {
                "status": "archived", "complete": False, "count": 1, "sha256": "0" * 64,
                "file": "events.jsonl"}},
        }
        for label, options in cases.items():
            with self.subTest(case=label):
                archive, session = make_case(label, **options)
                fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=archive)
                fake.sessions = [session]
                fake.segments = {SID_A: [_segment_listing(seg_name, len(data))]}
                with mock.patch.object(cli, "HistorySync", return_value=fake):
                    result = self.run_cli(self.argv("--dry-run", "--quiet", dest=archive))
                self.assertEqual(result.code, 0)
                events_plan = result.summary["plan"]["sessions"][0]["events"]
                self.assertEqual(events_plan["action"], "skip" if label == "valid" else "archive",
                                 f"{label}: {events_plan}")

    def test_samples_opt_in_and_no_events_switch(self):
        data = b"sample-snapshot-existing"
        seg_name = SID_A + "-0000.mcap"
        archive = self.tmp_path / "samples-archive"
        prepare_archive(archive, segments={seg_name: data},
                        events=[{"seq": 1}], samples=[{"seq": 1, "v": 1}])
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=archive)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: [_segment_listing(seg_name, len(data))]}
        with mock.patch.object(cli, "HistorySync", return_value=fake) as ctor:
            result = self.run_cli(self.argv("--dry-run", "--quiet", "--samples",
                                            "--no-events", dest=archive))
        self.assertEqual(result.code, 0)
        self.assertFalse(result.summary["options"]["events"])
        self.assertTrue(result.summary["options"]["samples"])
        self.assertIn("--samples", " ".join(result.summary["warnings"]))
        entry = result.summary["plan"]["sessions"][0]
        self.assertEqual(entry["events"]["action"], "disabled")
        self.assertEqual(entry["samples"]["action"], "skip")
        self.assertEqual(result.summary["plan"]["counts"]["samples"],
                         {"would_archive": 0, "would_skip": 1})
        ctor_kwargs = ctor.call_args.kwargs
        self.assertIs(ctor_kwargs["include_samples"], True)
        self.assertIs(ctor_kwargs["include_events"], False)
        self.assertFalse(fake.sync_called)
        # Planning never issues /history/samples or /history/events requests.
        self.assertFalse(hasattr(fake, "iter_samples"))

    def test_dry_run_with_samples_marks_snapshot_archive_when_missing(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: []}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet", "--samples"))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.summary["plan"]["counts"]["samples"],
                         {"would_archive": 1, "would_skip": 0})
        self.assertEqual(result.summary["plan"]["sessions"][0]["samples"]["action"], "archive")
        self.assertFalse(self.dest.exists())

    def test_per_session_segment_listing_failure_gives_exit_3_and_keeps_other_sessions(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A), _session(SID_B)]
        fake.segment_exceptions[SID_A] = HistorySyncHTTPError(
            500, "GET", "/api/v1/history/segments", detail="edge down")
        data_b = b"B" * 10
        fake.segments = {SID_B: [_segment_listing(SID_B + "-0000.mcap", len(data_b))]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet"))
        self.assertEqual(result.code, 3)
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["error"]["type"], "plan_incomplete")
        plan = result.summary["plan"]
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["counts"]["sessions"], {"total": 2, "planned": 1, "failed": 1})
        self.assertEqual(plan["sessions"][0]["action"], "failed")
        self.assertEqual(plan["sessions"][0]["error"]["scope"], "segments")
        self.assertEqual(plan["sessions"][1]["action"], "archive")
        self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
        self.assertEqual(len(plan["errors"]), 1)
        self.assertFalse(self.dest.exists())

    def test_sessions_listing_failure_is_runtime_exit_1(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions_exception = HistorySyncHTTPError(
            401, "GET", "/api/v1/history/sessions", detail="missing bearer")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet"))
        self.assertEqual(result.code, 1)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncHTTPError")
        self.assertEqual(result.summary["error"]["phase"], "plan")
        self.assertIsNone(result.summary["plan"])
        self.assertFalse(self.dest.exists())

    def test_unsafe_server_session_and_segment_names_fail_closed_in_plan(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session("../escape"), _session(SID_A)]
        fake.segments = {SID_A: [
            _segment_listing("../escape.mcap", 1),
            _segment_listing("ok-0000.mcap", 2),
        ]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--quiet"))
        self.assertEqual(result.code, 3)
        plan = result.summary["plan"]
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["sessions"][0]["action"], "failed")
        self.assertIn("error", plan["sessions"][0])
        seg_entries = plan["sessions"][1]["segments"]
        self.assertEqual([item["action"] for item in seg_entries], ["failed", "download"])
        self.assertEqual(plan["counts"]["segments"]["invalid"], 1)
        self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
        self.assertFalse(self.dest.exists())


# ---------------------------------------------------------------------------
# Real sync flow, exit codes and summary
# ---------------------------------------------------------------------------


class SyncExecutionTests(CliTestBase):
    def test_default_sync_uses_samples_false_and_events_true_and_emits_summary(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest,
                               token=TOKEN, include_samples=False, include_events=True)
        fake.report = make_report(self.dest)
        with mock.patch.object(cli, "HistorySync", return_value=fake) as ctor:
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 0)
        summary = result.summary
        fake = self.fake()
        ctor_kwargs = ctor.call_args.kwargs
        self.assertIs(ctor_kwargs["include_samples"], False)
        self.assertIs(ctor_kwargs["include_events"], True)
        self.assertEqual(ctor_kwargs["token"], TOKEN)
        self.assertIsNone(ctor_kwargs["ca_file"])
        self.assertEqual(ctor_kwargs["device_id"], DEVICE)
        self.assertEqual(ctor.call_args.args, (self.edge,))
        self.assertEqual(fake.sync_kwargs,
                         {"include_samples": False, "include_events": True,
                          "save_report": True})
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["mode"], "sync")
        self.assertTrue(summary["report_written"])
        self.assertEqual(summary["report_path"], str(self.dest / "sync-report.json"))
        self.assertTrue(summary["report_ok"])
        self.assertIsNone(summary["error"])
        self.assertEqual(summary["errors"], [])
        report = fake.report
        self.assertEqual(summary["counts"], report.counts())
        self.assertEqual(summary["integrity"], report.integrity)
        self.assertEqual(summary["integrity"]["unverified_segments"], 1)
        self.assertFalse(summary["integrity"]["all_server_hash_verified"])
        self.assertEqual(len(summary["sessions"]), 1)
        compact = summary["sessions"][0]
        self.assertEqual(compact["session_id"], SID_A)
        self.assertEqual(compact["status"], "complete")
        self.assertEqual(compact["segments"], {"downloaded": 1, "skipped": 0, "failed": 0})
        self.assertEqual(compact["events"]["status"], "archived")
        self.assertIsNone(compact["samples"])
        self.assertTrue(summary["auth"]["token_present"])
        self.assertNotIn(TOKEN, result.stdout)
        self.assertNotIn(TOKEN, result.stderr)
        self.assertFalse((self.dest / "sync-report.json").exists())  # fake did not write it

    def test_samples_opt_in_no_events_and_ca_forwarded(self):
        ca_path = self.tmp_path / "edge-ca.pem"
        ca_path.write_text("not-a-real-ca-fake-does-not-validate", encoding="utf-8")
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.report = make_report(self.dest, samples=True, events=False)
        with mock.patch.object(cli, "HistorySync", return_value=fake) as ctor:
            result = self.run_cli(self.argv("--quiet", "--samples", "--no-events",
                                            "--ca", str(ca_path)))
        self.assertEqual(result.code, 0)
        fake = self.fake()
        ctor_kwargs = ctor.call_args.kwargs
        self.assertEqual(ctor_kwargs["ca_file"], str(ca_path))
        self.assertIs(ctor_kwargs["include_samples"], True)
        self.assertIs(ctor_kwargs["include_events"], False)
        self.assertEqual(fake.sync_kwargs,
                         {"include_samples": True, "include_events": False,
                          "save_report": True})
        self.assertTrue(result.summary["options"]["samples"])
        self.assertFalse(result.summary["options"]["events"])
        self.assertIn("--samples", " ".join(result.summary["warnings"]))
        compact = result.summary["sessions"][0]
        self.assertIsNone(compact["events"])
        self.assertEqual(compact["samples"]["status"], "archived")
        self.assertEqual(result.summary["counts"]["samples"]["items"], 3)

    def test_sync_partial_report_returns_3_keeps_report_and_host_hint(self):
        sentinel = self.tmp_path / "keep-me.txt"
        sentinel.write_text("do not delete", encoding="utf-8")
        self.dest.mkdir()
        (self.dest / "keep-in-archive.txt").write_text("keep", encoding="utf-8")
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.report = make_report(self.dest, segment_status="failed")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 3)
        summary = result.summary
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["exit_code"], 3)
        self.assertFalse(summary["report_ok"])
        self.assertTrue(summary["report_written"])
        self.assertEqual(summary["error"]["type"], "report_incomplete")
        self.assertEqual(summary["error"]["phase"], "sync")
        self.assertEqual(len(summary["errors"]), 1)
        self.assertEqual(summary["counts"]["segments"]["failed"], 1)
        self.assertIn("Host", " ".join(summary["warnings"]))
        self.assertIn("/recordings", " ".join(summary["warnings"]))
        self.assertTrue(sentinel.exists())
        self.assertTrue((self.dest / "keep-in-archive.txt").exists())

    def test_sync_exception_returns_1_with_error_summary(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncHTTPError(
            401, "GET", "/api/v1/history/sessions", detail="missing bearer")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 1)
        summary = result.summary
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["error"]["type"], "HistorySyncHTTPError")
        self.assertEqual(summary["error"]["phase"], "sync")
        self.assertIn("401", summary["error"]["message"])
        self.assertIsNone(summary["report_path"])
        self.assertFalse(summary["report_written"])
        self.assertIsNone(summary["report_ok"])
        self.assertIn("错误", result.stderr)

    def test_sync_transport_exception_returns_1(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncTransportError(
            "无法访问 https://edge.invalid:8765：ConnectionRefusedError", retryable=False)
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 1)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncTransportError")
        self.assertFalse(result.summary["ok"])

    def test_sync_recordings_failure_adds_host_edge_hint(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncHTTPError(
            404, "GET", "/api/v1/recordings/abc-0000.mcap", detail="not found")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 1)
        self.assertIn("Host", " ".join(result.summary["warnings"]))
        self.assertIn("不代理", " ".join(result.summary["warnings"]))

    def test_keyboard_interrupt_returns_130_and_emits_summary(self):
        self.dest.mkdir()
        keep = self.dest / "sentinel.bin"
        keep.write_bytes(b"keep")
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = KeyboardInterrupt()
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 130)
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["exit_code"], 130)
        self.assertEqual(result.summary["error"]["type"], "KeyboardInterrupt")
        self.assertIn("中断", result.stderr)
        self.assertEqual(keep.read_bytes(), b"keep")

    def test_unexpected_exception_still_returns_1_and_valid_json(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = RuntimeError("boom")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 1)
        self.assertEqual(result.summary["error"]["type"], "RuntimeError")
        self.assertIn("boom", result.summary["error"]["message"])


# ---------------------------------------------------------------------------
# Token hygiene
# ---------------------------------------------------------------------------


class TokenHygieneTests(CliTestBase):
    def test_token_is_not_printed_on_success_or_failure(self):
        # Success path.
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.report = make_report(self.dest)
        with mock.patch.object(cli, "HistorySync", return_value=fake) as ctor:
            ok = self.run_cli(self.argv("--quiet"))
        self.assertEqual(ok.code, 0)
        self.assertNotIn(TOKEN, ok.stdout)
        self.assertNotIn(TOKEN, ok.stderr)
        self.assertEqual(ctor.call_args.kwargs["token"], TOKEN)
        self.assertNotIn(TOKEN, json.dumps(ok.summary, ensure_ascii=False))
        self.assertEqual(ok.summary["auth"]["token_file"], str(self.token_file))

        # Failure path with a raw token echoed by an untrusted server/exception.
        fake2 = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake2.sync_exception = HistorySyncError(
            f"server echoed {TOKEN} and Bearer {TOKEN}; token={TOKEN}")
        with mock.patch.object(cli, "HistorySync", return_value=fake2):
            bad = self.run_cli(self.argv("--quiet"))
        self.assertEqual(bad.code, 1)
        for text in (bad.stdout, bad.stderr, json.dumps(bad.summary, ensure_ascii=False)):
            self.assertNotIn(TOKEN, text)
        self.assertIn("***", bad.summary["error"]["message"])
        self.assertNotIn("Bearer " + TOKEN, bad.stdout)

    def test_token_with_json_special_characters_is_redacted_even_when_escaped(self):
        quoted = 'tok"en-with-quote-XYZ-987'
        token_path = self.write_token(quoted + "\n", "quoted.token")
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncError(f"echo={quoted} Bearer {quoted}")
        with mock.patch.object(cli, "HistorySync", return_value=fake) as ctor:
            result = self.run_cli(self.argv("--quiet", token_file=token_path))
        self.assertEqual(result.code, 1)
        self.assertEqual(ctor.call_args.kwargs["token"], quoted)
        for text in (result.stdout, result.stderr):
            self.assertNotIn(quoted, text)
            self.assertNotIn(json.dumps(quoted)[1:-1], text)
        self.assertIn("***", result.summary["error"]["message"])

    def test_token_in_report_errors_is_redacted_in_summary(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        report = make_report(self.dest, segment_status="failed")
        report.errors[0]["message"] = f"echoed {TOKEN} via Bearer {TOKEN}"
        report.sessions[0].errors[0]["message"] = f"echoed {TOKEN}"
        fake.report = report
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 3)
        self.assertNotIn(TOKEN, result.stdout)
        self.assertNotIn(TOKEN, result.stderr)
        self.assertIn("***", result.summary["errors"][0]["message"])

    def test_token_file_path_is_kept_but_content_is_not_in_summary(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.report = make_report(self.dest)
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.summary["auth"]["mode"], "token-file")
        self.assertIs(result.summary["auth"]["token_present"], True)
        self.assertEqual(result.summary["auth"]["token_file"], str(self.token_file))
        self.assertNotIn(TOKEN, result.stdout)

    def test_short_token_that_looks_like_json_syntax_does_not_corrupt_summary(self):
        # A blanket text replacement on the serialized JSON would turn JSON
        # booleans/keys into garbage; known tokens must be redacted per value.
        token_path = self.write_token("true\n", "short-token.token")
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncError("echo true and Bearer true")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet", token_file=token_path))
        self.assertEqual(result.code, 1)
        self.assertIs(result.summary["ok"], False)       # parsed fine as JSON
        self.assertIs(result.summary["options"]["samples"], False)
        self.assertIs(result.summary["edge"]["direct_required"], True)
        self.assertIn("***", result.summary["error"]["message"])
        self.assertNotIn("Bearer true", result.stdout)

    def test_generic_bearer_credential_is_redacted_without_eating_prose(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sync_exception = HistorySyncError(
            "授权失败：Bearer abcdef123456；请检查 Bearer 配置")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--quiet"))
        self.assertEqual(result.code, 1)
        message = result.summary["error"]["message"]
        self.assertNotIn("abcdef123456", result.stdout)
        self.assertNotIn("abcdef123456", result.stderr)
        self.assertIn("Bearer ***", message)
        self.assertIn("请检查 Bearer 配置", message)


# ---------------------------------------------------------------------------
# --verify: existing archive audit
# ---------------------------------------------------------------------------


class VerifyExistingArchiveTests(CliTestBase):
    def test_valid_archive_passes_with_expected_counts(self):
        data = b"verify-me-segment"
        prepare_archive(self.dest, segments={SID_A + "-0000.mcap": data},
                        events=[{"seq": 1}], samples=[{"seq": 1, "v": 2}])
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "existing-archive")
        self.assertEqual(result["manifests"], 1)
        self.assertEqual(result["segments_checked"], 1)
        self.assertEqual(result["snapshots_checked"], 2)
        self.assertEqual(result["total_issues"], 0)
        self.assertEqual(result["issues"], [])

    def test_missing_archive_dir_is_ok_and_read_only(self):
        missing = self.tmp_path / "never-created"
        result = cli.verify_existing_archive(missing, DEVICE)
        self.assertTrue(result["ok"])
        self.assertFalse(missing.exists())

    def test_detects_size_hash_missing_digest_and_missing_file(self):
        seg_a = SID_A + "-0000.mcap"
        seg_b = SID_A + "-0001.mcap"
        seg_c = SID_A + "-0002.mcap"
        data = b"0123456789abcdef"
        prepare_archive(
            self.dest, segments={seg_a: data, seg_b: data, seg_c: data},
            events=[{"seq": 1}], samples=[{"seq": 1}],
            manifest_segments=[
                {"name": seg_a, "size": len(data) + 5, "sha256": "0" * 64, "complete": True},
                {"name": seg_b, "size": len(data) + 5, "sha256": _sha(data), "complete": True},
                {"name": seg_c, "size": len(data), "complete": True},
            ])
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        (session_dir / "recordings" / seg_a).write_bytes(b"X" * len(data))
        (session_dir / "recordings" / seg_b).unlink()
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertFalse(result["ok"])
        kinds = [issue["kind"] for issue in result["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        self.assertIn("size_mismatch", kinds)
        self.assertIn("missing", kinds)
        self.assertIn("manifest_digest_missing", kinds)
        self.assertEqual(result["total_issues"], len(result["issues"]))
        # No file is repaired or deleted by verification.
        self.assertEqual((session_dir / "recordings" / seg_a).read_bytes(), b"X" * len(data))

    def test_detects_tampered_snapshot_hash_and_count(self):
        data = b"segment"
        prepare_archive(self.dest, segments={SID_A + "-0000.mcap": data},
                        events=[{"seq": 1}, {"seq": 2}])
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        (session_dir / "events.jsonl").write_bytes(b'{"seq": 1}\n')
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertFalse(result["ok"])
        kinds = [issue["kind"] for issue in result["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        self.assertIn("count_mismatch", kinds)
        self.assertEqual(result["snapshots_checked"], 1)

    def test_invalid_manifest_json_is_reported_not_raised(self):
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        session_dir.mkdir(parents=True)
        (session_dir / "manifest.json").write_text("{not json", encoding="utf-8")
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertFalse(result["ok"])
        self.assertEqual([issue["kind"] for issue in result["issues"]], ["manifest_invalid"])

    def test_manifest_that_is_not_a_regular_file_is_reported_not_read(self):
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        session_dir.mkdir(parents=True)
        (session_dir / "manifest.json").mkdir()
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertFalse(result["ok"])
        self.assertEqual([issue["kind"] for issue in result["issues"]], ["not_regular_file"])

    def test_issue_list_is_capped_but_total_is_reported(self):
        names = [SID_A + f"-000{i}.mcap" for i in range(3)]
        prepare_archive(self.dest, segments={name: b"x" for name in names})
        for name in names:
            (self.dest / DEVICE / "sessions" / SID_A / "recordings" / name).unlink()
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE, max_issues=1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["total_issues"], 3)
        self.assertEqual(len(result["issues"]), 1)
        self.assertTrue(result["issues_truncated"])

    def test_segment_path_traversal_in_manifest_is_rejected(self):
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        session_dir.mkdir(parents=True)
        manifest = {
            "schema": 1, "device_id": DEVICE, "session_id": SID_A,
            "segments": [{"name": "../../escape.mcap", "size": 1, "sha256": "0" * 64}],
            "events": None, "samples": None,
        }
        (session_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        self.assertFalse(result["ok"])
        self.assertEqual(result["issues"][0]["kind"], "unsafe_segment_name")

    def test_manifest_device_mismatch_is_reported(self):
        prepare_archive(self.dest, segments={SID_A + "-0000.mcap": b"x"},
                        manifest_device_id="other-device")
        result = cli.verify_existing_archive(self.dest / DEVICE, DEVICE)
        kinds = [issue["kind"] for issue in result["issues"]]
        self.assertIn("manifest_device_mismatch", kinds)


class VerifyReportOutputsTests(CliTestBase):
    def test_verifies_segments_and_snapshots_written_for_report(self):
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        recordings = session_dir / "recordings"
        recordings.mkdir(parents=True)
        seg_data = b"downloaded-segment"
        (recordings / "seg-0000.mcap").write_bytes(seg_data)
        events_raw = _jsonl([{"seq": 1}, {"seq": 2}])
        (session_dir / "events.jsonl").write_bytes(events_raw)
        segment = SegmentResult(session_id=SID_A, name="seg-0000.mcap", status="downloaded",
                                path=str(recordings / "seg-0000.mcap"), size=len(seg_data),
                                sha256=_sha(seg_data), hash_source="none")
        events_info = {"status": "archived", "count": 2, "total": 2,
                       "sha256": _sha(events_raw), "hash_source": "none"}
        sreport = SessionReport(session_id=SID_A, directory=str(session_dir), status="complete",
                                segments=[segment], events=events_info, samples=None)
        report = SyncReport(device_id=DEVICE, base_url=EDGE, destination=str(self.dest),
                            started_at="t0", finished_at="t1", sessions=[sreport], errors=[])
        result = cli.verify_report_outputs(report, self.dest / DEVICE)
        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "sync-outputs")
        self.assertEqual(result["segments_checked"], 1)
        self.assertEqual(result["snapshots_checked"], 1)
        self.assertEqual(result["total_issues"], 0)

    def test_detects_missing_wrong_hash_wrong_count_and_ignores_failed_entries(self):
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        recordings = session_dir / "recordings"
        recordings.mkdir(parents=True)
        seg_data = b"segment"
        (recordings / "seg-0000.mcap").write_bytes(b"SEGMENT")  # same length, wrong bytes
        (session_dir / "events.jsonl").write_bytes(b'{"seq": 1}\n')
        segment = SegmentResult(session_id=SID_A, name="seg-0000.mcap", status="downloaded",
                                path=str(recordings / "seg-0000.mcap"), size=len(seg_data),
                                sha256=_sha(seg_data), hash_source="none")
        events_info = {"status": "archived", "count": 2, "total": 2,
                       "sha256": _sha(b'{"seq": 1}\n{"seq": 2}\n'), "hash_source": "none"}
        failed = SegmentResult(session_id=SID_A, name="seg-0001.mcap", status="failed",
                               error="boom", error_type="HistorySyncTransportError")
        sreport = SessionReport(session_id=SID_A, directory=str(session_dir), status="partial",
                                segments=[segment, failed], events=events_info, samples=None)
        report = SyncReport(device_id=DEVICE, base_url=EDGE, destination=str(self.dest),
                            started_at="t0", finished_at="t1", sessions=[sreport], errors=[])
        result = cli.verify_report_outputs(report, self.dest / DEVICE)
        self.assertFalse(result["ok"])
        kinds = [issue["kind"] for issue in result["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        self.assertIn("count_mismatch", kinds)
        self.assertEqual(result["segments_checked"], 1)  # failed segment not checked
        self.assertEqual(result["snapshots_checked"], 1)

    def test_missing_output_and_outside_archive_are_reported(self):
        outside = self.tmp_path / "outside.mcap"
        outside.write_bytes(b"x")
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        session_dir.mkdir(parents=True)
        segment = SegmentResult(session_id=SID_A, name="seg-0000.mcap", status="downloaded",
                                path=str(outside), size=1, sha256=_sha(b"x"))
        segment2 = SegmentResult(session_id=SID_A, name="seg-0001.mcap", status="downloaded",
                                 path=str(session_dir / "recordings" / "seg-0001.mcap"),
                                 size=1, sha256=_sha(b"x"))
        sreport = SessionReport(session_id=SID_A, directory=str(session_dir), status="complete",
                                segments=[segment, segment2], events=None, samples=None)
        report = SyncReport(device_id=DEVICE, base_url=EDGE, destination=str(self.dest),
                            started_at="t0", finished_at="t1", sessions=[sreport], errors=[])
        result = cli.verify_report_outputs(report, self.dest / DEVICE)
        kinds = [issue["kind"] for issue in result["issues"]]
        self.assertIn("outside_archive", kinds)
        self.assertIn("missing", kinds)


# ---------------------------------------------------------------------------
# --verify wired into the CLI
# ---------------------------------------------------------------------------


class VerifyCliTests(CliTestBase):
    def _write_new_session_output(self, fake: FakeHistorySync, kwargs):
        """on_sync hook: write a real session-B archive and return its report."""

        session_dir = fake.device_root / "sessions" / SID_B
        recordings = session_dir / "recordings"
        recordings.mkdir(parents=True, exist_ok=True)
        seg_name = SID_B + "-0000.mcap"
        seg_data = b"fresh-session-B-mcap-bytes"
        (recordings / seg_name).write_bytes(seg_data)
        events_raw = _jsonl([{"seq": 1}, {"seq": 2}])
        (session_dir / "events.jsonl").write_bytes(events_raw)
        segment = SegmentResult(
            session_id=SID_B, name=seg_name, status="downloaded",
            path=str(recordings / seg_name), size=len(seg_data), sha256=_sha(seg_data),
            hash_source="none")
        events_info = {"status": "archived", "count": 2, "total": 2,
                       "sha256": _sha(events_raw), "hash_source": "none",
                       "hash_verified": False, "manifest_hash_verified": False}
        sreport = SessionReport(session_id=SID_B, directory=str(session_dir), status="complete",
                                segments=[segment], events=events_info, samples=None)
        return SyncReport(device_id=DEVICE, base_url=fake.base_url,
                          destination=str(fake.destination),
                          started_at="2026-01-01T00:00:00Z",
                          finished_at="2026-01-01T00:00:01Z",
                          sessions=[sreport], errors=[])

    def test_verify_clean_archive_then_sync_passes_before_and_after(self):
        existing_seg = SID_A + "-0000.mcap"
        prepare_archive(self.dest, segments={existing_seg: b"existing-A"},
                        events=[{"seq": 1}])
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.on_sync = self._write_new_session_output
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--verify", "--quiet"))
        self.assertEqual(result.code, 0)
        summary = result.summary
        self.assertTrue(summary["ok"])
        verification = summary["verification"]
        self.assertTrue(verification["enabled"])
        self.assertTrue(verification["ok"])
        self.assertTrue(verification["before"]["ok"])
        self.assertEqual(verification["before"]["manifests"], 1)
        self.assertEqual(verification["before"]["segments_checked"], 1)
        self.assertEqual(verification["before"]["snapshots_checked"], 1)
        self.assertTrue(verification["after"]["ok"])
        self.assertEqual(verification["after"]["segments_checked"], 1)
        self.assertEqual(verification["after"]["snapshots_checked"], 1)
        self.assertTrue(fake.sync_called)
        self.assertIsNone(summary["error"])

    def test_verify_pre_existing_mismatch_aborts_without_sync_or_repair(self):
        seg_name = SID_A + "-0000.mcap"
        prepare_archive(self.dest, segments={seg_name: b"original-segment"},
                        events=[{"seq": 1}])
        seg_path = self.dest / DEVICE / "sessions" / SID_A / "recordings" / seg_name
        seg_path.write_bytes(b"tampered-segment")  # same length, different bytes
        part = seg_path.with_name(seg_name + ".part")
        part.write_bytes(b"partial-data-must-survive")
        before = _snapshot_tree(self.dest)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.on_sync = lambda *a, **k: self.fail("sync must not run when --verify fails")
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--verify", "--quiet"))
        self.assertEqual(result.code, 3)
        summary = result.summary
        self.assertFalse(summary["ok"])
        self.assertFalse(fake.sync_called)
        self.assertEqual(summary["error"]["type"], "verification_failed")
        self.assertEqual(summary["error"]["phase"], "verify_before")
        self.assertIsNone(summary["report_path"])
        self.assertFalse(summary["report_written"])
        verification = summary["verification"]
        self.assertFalse(verification["ok"])
        self.assertFalse(verification["before"]["ok"])
        self.assertIsNone(verification["after"])
        kinds = [issue["kind"] for issue in verification["before"]["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        self.assertEqual(_snapshot_tree(self.dest), before)
        self.assertFalse((self.dest / "sync-report.json").exists())
        self.assertEqual(part.read_bytes(), b"partial-data-must-survive")
        self.assertEqual(seg_path.read_bytes(), b"tampered-segment")

    def test_verify_post_output_mismatch_returns_3_without_deleting_or_repairing(self):
        def on_sync(fake, kwargs):
            session_dir = fake.device_root / "sessions" / SID_B
            recordings = session_dir / "recordings"
            recordings.mkdir(parents=True, exist_ok=True)
            seg_name = SID_B + "-0000.mcap"
            (recordings / seg_name).write_bytes(b"actual-file-bytes")  # differs from claim
            claimed = b"claimed-bytes"
            segment = SegmentResult(
                session_id=SID_B, name=seg_name, status="downloaded",
                path=str(recordings / seg_name), size=len(claimed), sha256=_sha(claimed),
                hash_source="none")
            sreport = SessionReport(session_id=SID_B, directory=str(session_dir),
                                    status="complete", segments=[segment], events=None,
                                    samples=None)
            return SyncReport(device_id=DEVICE, base_url=fake.base_url,
                              destination=str(fake.destination),
                              started_at="t0", finished_at="t1", sessions=[sreport], errors=[])

        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = []
        fake.on_sync = on_sync
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--verify", "--quiet"))
        self.assertEqual(result.code, 3)
        summary = result.summary
        self.assertFalse(summary["ok"])
        self.assertTrue(summary["report_ok"])
        self.assertEqual(summary["error"]["type"], "verification_failed")
        self.assertEqual(summary["error"]["phase"], "verify_after")
        verification = summary["verification"]
        self.assertTrue(verification["before"]["ok"])
        self.assertFalse(verification["after"]["ok"])
        kinds = [issue["kind"] for issue in verification["after"]["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        out_file = (self.dest / DEVICE / "sessions" / SID_B / "recordings"
                    / (SID_B + "-0000.mcap"))
        self.assertTrue(out_file.exists())
        self.assertEqual(out_file.read_bytes(), b"actual-file-bytes")

    def test_dry_run_with_verify_reports_mismatch_but_still_returns_plan(self):
        seg_name = SID_A + "-0000.mcap"
        prepare_archive(self.dest, segments={seg_name: b"original-segment"},
                        events=[{"seq": 1}])
        (self.dest / DEVICE / "sessions" / SID_A / "recordings" / seg_name).write_bytes(
            b"tampered-segment")
        before = _snapshot_tree(self.dest)
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = [_session(SID_A)]
        fake.segments = {SID_A: [_segment_listing(seg_name, len(b"original-segment"))]}
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--verify", "--quiet"))
        self.assertEqual(result.code, 3)
        self.assertFalse(result.summary["ok"])
        self.assertEqual(result.summary["error"]["type"], "verification_failed")
        self.assertEqual(result.summary["error"]["phase"], "verify_before")
        self.assertIsNotNone(result.summary["plan"])
        self.assertEqual(result.summary["plan"]["counts"]["segments"]["would_download"], 1)
        self.assertFalse(result.summary["verification"]["ok"])
        self.assertFalse(fake.sync_called)
        self.assertEqual(_snapshot_tree(self.dest), before)

    def test_dry_run_with_verify_on_absent_destination_is_clean_and_writes_nothing(self):
        fake = FakeHistorySync(self.edge, device_id=DEVICE, destination=self.dest)
        fake.sessions = []
        with mock.patch.object(cli, "HistorySync", return_value=fake):
            result = self.run_cli(self.argv("--dry-run", "--verify", "--quiet"))
        self.assertEqual(result.code, 0)
        self.assertTrue(result.summary["verification"]["ok"])
        self.assertEqual(result.summary["verification"]["before"]["manifests"], 0)
        self.assertFalse(self.dest.exists())


# ---------------------------------------------------------------------------
# Loopback replica of the read-only Edge routes (real HistorySync, no board)
# ---------------------------------------------------------------------------


class _LoopbackEdge:
    """Minimal read-only replica of /workspace, /history/* and /recordings/*."""

    def __init__(self, *, sessions: list[dict], segments: dict[str, list[dict]],
                 events: dict[str, list[dict]], samples: dict[str, list[dict]] | None = None,
                 recordings: dict[str, bytes] | None = None,
                 workspace_devices: list[dict] | None = None, device_id: str = DEVICE):
        self.sessions = list(sessions)
        self.segments = segments
        self.events = events
        self.samples = samples or {}
        self.recordings = recordings or {}
        self.workspace_devices = workspace_devices if workspace_devices is not None else [
            {"device_id": device_id, "name": "car-01", "alias": "car-01"}]
        self.device_id = device_id
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        edge = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                edge._handle(self)

            def log_message(self, fmt, *args):  # silence test output
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()
            self.thread.join(timeout=5)

    def _send(self, handler, status: int, body: bytes = b"", content_type: str = "application/json"):
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if body:
            try:
                handler.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(self, handler, status: int, payload: dict):
        self._send(handler, status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json")

    def _handle(self, handler) -> None:
        parsed = urlsplit(handler.path)
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        path = parsed.path
        with self.lock:
            self.requests.append({"method": "GET", "path": path, "query": dict(query)})

        def envelope(key: str, items: list[dict]):
            page = int(query.get("page", "1"))
            page_size = int(query.get("page_size", "100"))
            return self._json(handler, 200, {
                key: items, "total": len(items), "page": page,
                "page_size": page_size, "has_more": False,
            })

        if path == "/api/v1/workspace":
            return self._json(handler, 200, {"devices": self.workspace_devices})
        if path == "/api/v1/history/sessions":
            if query.get("device_id") != self.device_id:
                return envelope("sessions", [])
            return envelope("sessions", self.sessions)
        if path == "/api/v1/history/segments":
            if query.get("device_id") != self.device_id:
                return envelope("segments", [])
            return envelope("segments", list(self.segments.get(query.get("session_id", ""), [])))
        if path == "/api/v1/history/events":
            if query.get("device_id") != self.device_id:
                return envelope("events", [])
            return envelope("events", list(self.events.get(query.get("session_id", ""), [])))
        if path == "/api/v1/history/samples":
            if query.get("device_id") != self.device_id:
                return envelope("samples", [])
            return envelope("samples", list(self.samples.get(query.get("session_id", ""), [])))
        if path.startswith("/api/v1/recordings/"):
            name = unquote(path[len("/api/v1/recordings/"):])
            data = self.recordings.get(name)
            if data is None:
                return self._send(handler, 404,
                                  b'{"detail":"recording not found"}', "application/json")
            return self._send(handler, 200, data, "application/mcap")
        return self._send(handler, 404, b'{"detail":"not found"}', "application/json")

    def count(self, path: str) -> int:
        with self.lock:
            return sum(1 for item in self.requests if item["path"] == path)


class LoopbackIntegrationTests(CliTestBase):
    def _build_edge(self, *, workspace_devices=None):
        seg_a = SID_A + "-0000.mcap"
        seg_b = SID_A + "-0001.mcap"
        data_a = b"MCAP0\r\n" + b"A" * 600
        data_b = b"MCAP0\r\n" + b"B" * 200
        events = [{"seq": 1, "kind": "note", "text": "one"},
                  {"seq": 2, "kind": "note", "text": "two"}]
        samples = [{"seq": 1, "var_key": "v.x", "value": 1.5},
                   {"seq": 2, "var_key": "v.x", "value": 2.5}]
        edge = _LoopbackEdge(
            sessions=[_session(SID_A)],
            segments={SID_A: [_segment_listing(seg_a, len(data_a)),
                              _segment_listing(seg_b, len(data_b))]},
            events={SID_A: events},
            samples={SID_A: samples},
            recordings={seg_a: data_a, seg_b: data_b},
            workspace_devices=workspace_devices,
        )
        self.addCleanup(edge.close)
        return edge, {seg_a: data_a, seg_b: data_b}

    def _real_argv(self, edge_url: str, *extra, device_id=None, token_file=False,
                   dest=None):
        args = ["--edge", edge_url, "--dest", str(dest or self.dest)]
        if token_file:
            args += ["--token-file", str(token_file)]
        if device_id is not None:
            args += ["--device-id", device_id]
        args += [str(item) for item in extra]
        return args

    def test_real_historysync_dry_run_sync_skip_verify_roundtrip(self):
        edge, payloads = self._build_edge()
        seg_files = list(payloads)
        seg_a, seg_b = seg_files

        # 1) Fresh dry-run: read-only plan via the real API, no destination.
        dry = self.run_cli(self._real_argv(edge.url, "--dry-run", "--quiet"),
                           patch_sync=False)
        self.assertEqual(dry.code, 0)
        self.assertEqual(dry.summary["edge"]["device_id"], DEVICE)
        self.assertEqual(dry.summary["edge"]["device_id_source"], "resolved")
        self.assertEqual(dry.summary["plan"]["counts"]["segments"]["would_download"], 2)
        self.assertEqual(dry.summary["plan"]["counts"]["segments"]["would_skip"], 0)
        self.assertEqual(dry.summary["plan"]["counts"]["events"],
                         {"would_archive": 1, "would_skip": 0})
        self.assertFalse(self.dest.exists())
        self.assertEqual(edge.count("/api/v1/recordings/" + seg_a), 0)
        self.assertEqual(edge.count("/api/v1/history/samples"), 0)
        self.assertEqual(edge.count("/api/v1/history/events"), 0)

        # 2) First real sync: MCAP + sessions metadata + events, no samples.
        first = self.run_cli(self._real_argv(edge.url, "--quiet"), patch_sync=False)
        self.assertEqual(first.code, 0)
        self.assertTrue(first.summary["ok"])
        self.assertTrue(first.summary["report_written"])
        self.assertTrue((self.dest / "sync-report.json").is_file())
        report_disk = json.loads((self.dest / "sync-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report_disk["counts"], first.summary["counts"])
        self.assertEqual(report_disk["integrity"], first.summary["integrity"])
        counts = first.summary["counts"]
        self.assertEqual(counts["segments"]["downloaded"], 2)
        self.assertEqual(counts["segments"]["skipped"], 0)
        self.assertEqual(counts["events"]["sessions_archived"], 1)
        self.assertEqual(counts["events"]["items"], 2)
        self.assertEqual(counts["samples"]["sessions_archived"], 0)
        integrity = first.summary["integrity"]
        self.assertEqual(integrity["unverified_segments"], 2)
        self.assertEqual(integrity["server_hash_verified"], 0)
        self.assertEqual(integrity["manifest_hash_verified"], 0)
        self.assertFalse(integrity["all_server_hash_verified"])
        self.assertFalse(integrity["all_digest_verified"])
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        for name, data in payloads.items():
            self.assertEqual((session_dir / "recordings" / name).read_bytes(), data)
        self.assertEqual(len((session_dir / "events.jsonl").read_text(
            encoding="utf-8").splitlines()), 2)
        self.assertFalse((session_dir / "samples.jsonl").exists())
        self.assertTrue((session_dir / "session.json").is_file())
        self.assertTrue((session_dir / "segments.json").is_file())
        self.assertTrue((session_dir / "manifest.json").is_file())
        self.assertEqual(edge.count("/api/v1/history/samples"), 0)
        self.assertGreaterEqual(edge.count("/api/v1/recordings/" + seg_a), 1)
        self.assertGreaterEqual(edge.count("/api/v1/recordings/" + seg_b), 1)

        # 3) Dry-run against the real archive: everything would be skipped.
        dry2 = self.run_cli(self._real_argv(edge.url, "--dry-run", "--quiet"),
                            patch_sync=False)
        self.assertEqual(dry2.code, 0)
        plan2 = dry2.summary["plan"]
        self.assertEqual(plan2["counts"]["segments"]["would_download"], 0)
        self.assertEqual(plan2["counts"]["segments"]["would_skip"], 2)
        self.assertEqual(plan2["counts"]["events"], {"would_archive": 0, "would_skip": 1})
        self.assertEqual({item["name"] for item in plan2["would_skip"]}, set(payloads))
        self.assertTrue(all(item["hash_source"] == "manifest"
                            for item in plan2["would_skip"]))
        self.assertEqual(plan2["sessions"][0]["events"]["action"], "skip")

        # 4) Second real sync: manifest-baseline skips, no recording requests.
        recording_requests_before = (edge.count("/api/v1/recordings/" + seg_a)
                                     + edge.count("/api/v1/recordings/" + seg_b))
        second = self.run_cli(self._real_argv(edge.url, "--quiet"), patch_sync=False)
        self.assertEqual(second.code, 0)
        counts2 = second.summary["counts"]
        self.assertEqual(counts2["segments"]["downloaded"], 0)
        self.assertEqual(counts2["segments"]["skipped"], 2)
        integrity2 = second.summary["integrity"]
        self.assertEqual(integrity2["manifest_hash_verified"], 2)
        self.assertEqual(integrity2["server_hash_verified"], 0)
        self.assertEqual(integrity2["unverified_segments"], 0)
        self.assertTrue(integrity2["all_digest_verified"])
        self.assertFalse(integrity2["all_server_hash_verified"])
        self.assertEqual(second.summary["sessions"][0]["events"]["status"], "skipped")
        recording_requests_after = (edge.count("/api/v1/recordings/" + seg_a)
                                    + edge.count("/api/v1/recordings/" + seg_b))
        self.assertEqual(recording_requests_after, recording_requests_before)

        # 5) --verify against the real archive: before + after both pass, still skip.
        verified = self.run_cli(self._real_argv(edge.url, "--verify", "--quiet"),
                                patch_sync=False)
        self.assertEqual(verified.code, 0)
        verification = verified.summary["verification"]
        self.assertTrue(verification["ok"])
        self.assertTrue(verification["before"]["ok"])
        self.assertEqual(verification["before"]["manifests"], 1)
        self.assertEqual(verification["before"]["segments_checked"], 2)
        self.assertEqual(verification["before"]["snapshots_checked"], 1)
        self.assertTrue(verification["after"]["ok"])
        self.assertEqual(verification["after"]["segments_checked"], 2)
        self.assertEqual(verification["after"]["snapshots_checked"], 1)
        self.assertEqual(verified.summary["counts"]["segments"]["skipped"], 2)

    def test_real_historysync_same_length_tamper_is_planned_and_redownloaded(self):
        edge, payloads = self._build_edge()
        seg_a, seg_b = list(payloads)
        first = self.run_cli(self._real_argv(edge.url, "--quiet"), patch_sync=False)
        self.assertEqual(first.code, 0)
        seg_path = self.dest / DEVICE / "sessions" / SID_A / "recordings" / seg_a
        tampered = b"X" * len(payloads[seg_a])
        seg_path.write_bytes(tampered)

        dry = self.run_cli(self._real_argv(edge.url, "--dry-run", "--quiet"),
                           patch_sync=False)
        self.assertEqual(dry.code, 0)
        plan = dry.summary["plan"]
        self.assertEqual(plan["counts"]["segments"]["would_download"], 1)
        self.assertEqual(plan["counts"]["segments"]["would_skip"], 1)
        self.assertEqual(plan["would_download"][0]["name"], seg_a)
        self.assertIn("manifest", plan["would_download"][0]["reason"])
        self.assertEqual(seg_path.read_bytes(), tampered)  # dry-run does not repair

        repaired = self.run_cli(self._real_argv(edge.url, "--quiet"), patch_sync=False)
        self.assertEqual(repaired.code, 0)
        counts = repaired.summary["counts"]
        self.assertEqual(counts["segments"]["downloaded"], 1)
        self.assertEqual(counts["segments"]["skipped"], 1)
        integrity = repaired.summary["integrity"]
        self.assertEqual(integrity["unverified_segments"], 0)
        self.assertEqual(integrity["manifest_hash_verified"], 2)
        self.assertTrue(integrity["all_digest_verified"])
        self.assertEqual(seg_path.read_bytes(), payloads[seg_a])
        self.assertEqual((self.dest / DEVICE / "sessions" / SID_A / "recordings"
                          / seg_b).read_bytes(), payloads[seg_b])

    def test_real_historysync_verify_aborts_on_tamper_without_any_request(self):
        edge, payloads = self._build_edge()
        seg_a = list(payloads)[0]
        first = self.run_cli(self._real_argv(edge.url, "--quiet", device_id=DEVICE),
                             patch_sync=False)
        self.assertEqual(first.code, 0)
        seg_path = self.dest / DEVICE / "sessions" / SID_A / "recordings" / seg_a
        seg_path.write_bytes(b"Z" * len(payloads[seg_a]))
        report_before = (self.dest / "sync-report.json").read_bytes()
        request_count_before = len(edge.requests)

        result = self.run_cli(self._real_argv(edge.url, "--verify", "--quiet",
                                              device_id=DEVICE), patch_sync=False)
        self.assertEqual(result.code, 3)
        self.assertEqual(result.summary["error"]["type"], "verification_failed")
        self.assertEqual(result.summary["error"]["phase"], "verify_before")
        self.assertFalse(result.summary["verification"]["ok"])
        kinds = [issue["kind"] for issue in result.summary["verification"]["before"]["issues"]]
        self.assertIn("sha256_mismatch", kinds)
        # No network request was made and no file/report was changed or removed.
        self.assertEqual(len(edge.requests), request_count_before)
        self.assertEqual((self.dest / "sync-report.json").read_bytes(), report_before)
        self.assertEqual(seg_path.read_bytes(), b"Z" * len(payloads[seg_a]))

    def test_real_resolution_with_multiple_devices_exits_2(self):
        edge, _ = self._build_edge(workspace_devices=[
            {"device_id": "serial-aaa", "name": "car-01", "alias": "car-01"},
            {"device_id": "serial-bbb", "name": "car-02", "alias": "car-02"},
        ])
        result = self.run_cli(self._real_argv(edge.url, "--dry-run", "--quiet"),
                              patch_sync=False)
        self.assertEqual(result.code, 2)
        self.assertEqual(result.summary["error"]["type"], "HistorySyncConfigError")
        self.assertEqual(result.summary["error"]["phase"], "resolve")
        self.assertEqual(edge.count("/api/v1/history/sessions"), 0)
        self.assertIn("2 台设备", result.summary["error"]["message"])

    def test_real_samples_opt_in_and_no_events(self):
        edge, payloads = self._build_edge()
        result = self.run_cli(self._real_argv(edge.url, "--samples", "--no-events",
                                              "--quiet"), patch_sync=False)
        self.assertEqual(result.code, 0)
        session_dir = self.dest / DEVICE / "sessions" / SID_A
        self.assertTrue((session_dir / "samples.jsonl").is_file())
        self.assertEqual(len((session_dir / "samples.jsonl").read_text(
            encoding="utf-8").splitlines()), 2)
        self.assertFalse((session_dir / "events.jsonl").exists())
        self.assertGreaterEqual(edge.count("/api/v1/history/samples"), 1)
        self.assertEqual(edge.count("/api/v1/history/events"), 0)
        self.assertEqual(result.summary["counts"]["samples"]["items"], 2)
        self.assertEqual(result.summary["counts"]["events"]["sessions_archived"], 0)
        self.assertTrue(result.summary["options"]["samples"])
        self.assertFalse(result.summary["options"]["events"])

    def test_real_host_alias_trap_yields_no_sessions_and_a_warning(self):
        edge, _ = self._build_edge(workspace_devices=[
            {"device_id": "edge-deadbeef", "name": "remote-edge", "alias": "remote-edge"}])
        result = self.run_cli(self._real_argv(edge.url, "--dry-run", "--quiet"),
                              patch_sync=False)
        self.assertEqual(result.code, 0)
        self.assertEqual(result.summary["plan"]["counts"]["sessions"]["total"], 0)
        self.assertIn("Host", " ".join(result.summary["warnings"]))
        self.assertIn("不代理", " ".join(result.summary["warnings"]))
        self.assertEqual(edge.count("/api/v1/history/sessions"), 1)


if __name__ == "__main__":
    unittest.main()
