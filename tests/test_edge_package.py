"""The deployment packager only publishes complete, whitelisted artifacts."""

from pathlib import Path
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy/linux"))
import package_edge as packaging


class EdgePackagingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_bundle_includes_both_ports_and_every_gateway_asset(self):
        files = packaging.source_files()
        self.assertIn("smartcar_debug/agent_transport.py", files)
        self.assertIn("smartcar_debug/local_device.py", files)
        self.assertIn("smartcar_debug/web/triggers.js", files)
        for name in packaging.BUNDLE_FILES:
            self.assertTrue((ROOT / name).is_file(), name)
            self.assertFalse(name.endswith((".toml", ".db", ".key", ".crt", ".pem", ".mcap")))
        same = tomllib.loads((ROOT / "deploy/linux/local.toml.example").read_text("utf-8"))
        serial = tomllib.loads((ROOT / "deploy/linux/edge.toml.example").read_text("utf-8"))
        self.assertIn("local_socket", same)
        self.assertNotIn("serial_port", same)
        self.assertIn("serial_port", serial)
        for config in (same, serial):
            self.assertIs(config["trigger_enabled"], False)
            self.assertEqual(config["trigger_actions"], {"1": "发车"})

    def test_wheel_must_match_original_source_and_must_not_contain_extra_files(self):
        original = self.root / "gateway.py"
        original.write_bytes(b"test")
        path = self.root / "test.whl"
        expected = {"smartcar_debug/a.py": original}
        for extra in ("", "../secret", "smartcar_debug/web/.env", "smartcar_debug-1.0.0.dist-info/backup.db"):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("smartcar_debug/a.py", b"test")
                for name in ("RECORD", "WHEEL", "METADATA"):
                    archive.writestr("smartcar_debug-1.0.0.dist-info/" + name, b"")
                if extra:
                    archive.writestr(extra, b"private")
            if extra:
                with self.assertRaises(ValueError):
                    packaging.verify_wheel(path, "1.0.0", expected)
            else:
                packaging.verify_wheel(path, "1.0.0", expected)
                original.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    packaging.verify_wheel(path, "1.0.0", expected)
                original.write_bytes(b"test")

    def test_archive_determinism_and_whitelist(self):
        folder = self.root / "bundle"
        folder.mkdir()
        (folder / "include").write_bytes(b"data")
        (folder / "secret.key").write_bytes(b"private")
        a, b = self.root / "out1", self.root / "out2"
        for target in (a, b):
            packaging.create_archive(folder, target, ["include"])
        self.assertEqual(a.read_bytes(), b.read_bytes())
        with tarfile.open(a, "r:gz") as archive:
            self.assertEqual(archive.getnames(), ["bundle/include"])

    def test_existing_outputs_survive_partial_publication_failure(self):
        work = self.root / "stage"
        work.mkdir()
        original = self.root / "bundle"
        original.mkdir()
        (original / "SHA256SUMS.txt").write_bytes(b"old")
        (self.root / "release.tar.gz").write_bytes(b"old")
        rebuilt = work / "bundle"
        rebuilt.mkdir()
        (rebuilt / "SHA256SUMS.txt").write_bytes(b"new")
        missing = work / "release.tar.gz"
        with self.assertRaises(FileExistsError):
            packaging.publish(work, [rebuilt], overwrite=False)
        with self.assertRaises(FileNotFoundError):
            packaging.publish(work, [rebuilt, missing], overwrite=True)
        self.assertEqual((original / "SHA256SUMS.txt").read_bytes(), b"old")
        self.assertEqual((self.root / "release.tar.gz").read_bytes(), b"old")
        self.assertEqual((rebuilt / "SHA256SUMS.txt").read_bytes(), b"new")


if __name__ == "__main__":
    unittest.main()
