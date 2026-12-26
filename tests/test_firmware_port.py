"""Exercise the published polling port and generator without a board or an AXF."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

E18 = Path(__file__).resolve().parents[1] / "E18"
CODE = E18 / "code"
CC = shutil.which(os.environ.get("CC", "gcc")) or shutil.which("clang") or shutil.which("cc")


class PollingPortTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.tool = self.root / "tools/new_port.py"
        self.tool.parent.mkdir()
        shutil.copyfile(E18 / "tools/new_port.py", self.tool)
        self.ports = self.root / "code/port"
        shutil.copytree(CODE / "port/template", self.ports / "template")

    def generate(self, name, success=True):
        proc = subprocess.run([sys.executable, "-B", self.tool, name], timeout=15,
                              cwd=self.root, text=True, capture_output=True)
        self.assertEqual(proc.returncode == 0, success, proc.stderr)
        return self.ports / name

    def test_new_port_preserves_existing_boards_and_rejects_unsafe_names(self):
        board = self.generate("sample_board")
        self.assertTrue((board / "board.c").is_file())
        self.assertFalse((board / "board.c.example").exists())
        self.assertIn('CMAKE_CURRENT_LIST_DIR}/board.c"', (board / "port.cmake").read_text(encoding="utf8"))
        (board / "board.c").write_text("/* user code */", encoding="utf8")
        for rejected in ("sample_board", "template", "../escape", "a/b", "a-b", "2bad"):
            self.generate(rejected, success=False)
        self.assertEqual((board / "board.c").read_text(encoding="utf8"), "/* user code */")
        self.assertEqual(sorted(x.name for x in self.ports.iterdir()), ["sample_board", "template"])
        self.assertFalse((self.ports.parent / "escape").exists())

    @unittest.skipUnless(CC, "a native C compiler is required to run the port")
    def test_published_template_handshake_and_generated_fail_closed_defaults(self):
        stub = self.root / "stub.c"
        stub.write_text(
            '#include "agent_port.h"\n'
            '#if AGENT_ENABLE_PARAM_FLASH || AGENT_ENABLE_TRIGGER\n'
            '#error No storage or application handler was supplied\n'
            '#endif\n'
            'int main(void) {\n'
            '    return Agent_PortStart() || Agent_PortMemoryAllowed(4, 4, false) ||\n'
            '           Agent_PortMemoryAllowed(4, 4, true);\n'
            '}\n', encoding="utf8")
        for port, sources in [
            (self.ports / "template", [CODE / "tests/port_smoke.c"]),
            (self.generate("demo_chip"), [stub, self.ports / "demo_chip/board.c"]),
        ]:
            with self.subTest(board=port.name):
                exe = self.root / (port.name + ".exe")
                # Confirm the legacy flash disable overrides a global enable.
                subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror",
                                "-DAGENT_ENABLE_PARAM_FLASH=1", "-DSMARTCAR_ENABLE_FLASH=0",
                                "-I", CODE / "core", "-I", port, CODE / "core/agent.c",
                                port / "agent_port.c", *sources, "-o", exe],
                               cwd=self.root, timeout=60, check=True)
                subprocess.run([exe], cwd=self.root, timeout=5, check=True)


if __name__ == "__main__":
    unittest.main()
