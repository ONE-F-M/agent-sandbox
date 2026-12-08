"""The bake says whether the Process Designer is served (WI-000330): designer_status.sh on temporary bench folders, and the wiring of
run_smoke.sh and the designer spec. No container, no browser."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SMOKE = HERE / "browser_smoke"


def status(bench, out=None):
    args = ["bash", str(SMOKE / "designer_status.sh"), str(bench), *([str(out)] if out else [])]
    return subprocess.run(args, capture_output=True, text=True)


class TestDesignerStatus(unittest.TestCase):
    def setUp(self):
        self.bench = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.bench, ignore_errors=True)
        self.app = self.bench / "apps" / "processa" / "processa"

    def build(self, html=True, assets=True):
        (self.app / "www").mkdir(parents=True)
        (self.app / "public" / "frontend").mkdir(parents=True)
        if html:
            (self.app / "www" / "processa.html").write_text("<div id=app></div>")
        if assets:
            (self.app / "public" / "frontend" / "app.js").write_text("x")

    def test_a_bench_with_the_built_frontend_is_built(self):
        self.build()
        self.assertEqual(status(self.bench).stdout.strip(), "built")

    def test_processa_without_its_frontend_build_is_not_built(self):
        self.app.mkdir(parents=True)
        self.assertEqual(status(self.bench).stdout.strip(), "not_built")

    def test_a_half_built_frontend_is_not_built(self):
        self.build(html=False)
        self.assertEqual(status(self.bench).stdout.strip(), "not_built")
        shutil.rmtree(self.app)
        self.build(assets=False)
        self.assertEqual(status(self.bench).stdout.strip(), "not_built")

    def test_a_bench_without_processa_is_absent(self):
        self.assertEqual(status(self.bench).stdout.strip(), "absent")

    def test_the_status_is_written_as_json_when_a_file_is_given(self):
        out = self.bench / "designer_status.json"
        self.app.mkdir(parents=True)
        status(self.bench, out)
        self.assertEqual(json.loads(out.read_text()), {"status": "not_built"})

    def test_it_needs_a_bench_folder(self):
        self.assertNotEqual(subprocess.run(["bash", str(SMOKE / "designer_status.sh")], capture_output=True).returncode, 0)


class TestWiring(unittest.TestCase):
    def test_run_smoke_checks_the_designer_before_the_browser_runs_and_does_not_fail_the_bake_when_it_is_not_built(self):
        text = (SMOKE / "run_smoke.sh").read_text()
        self.assertLess(text.index("designer_status.sh"), text.index("npx playwright test"))
        note = text[text.index('if [ "$DESIGNER" = "built" ]'):text.index("npx playwright test")]
        self.assertIn("NOT built", note)
        self.assertIn("export DESIGNER_BUILT=1", note)
        self.assertNotIn("exit", note)

    def test_the_designer_spec_is_skipped_unless_built_and_opens_a_map_through_the_login(self):
        text = (SMOKE / "designer.spec.js").read_text()
        self.assertIn("DESIGNER_BUILT !== '1'", text)
        self.assertIn("/processa/process/", text)
        self.assertIn(".djs-container", text)
        self.assertIn("/api/method/login", text)

    def test_the_spec_is_valid_javascript(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed here")
        self.assertEqual(subprocess.run([node, "--check", str(SMOKE / "designer.spec.js")], capture_output=True).returncode, 0)

    def test_the_whole_smoke_folder_is_copied_into_the_image_so_the_new_files_ship(self):
        self.assertIn("COPY --chown=frappe:frappe browser_smoke/ /opt/playwright-smoke/", (HERE / "Dockerfile.frappe_runtime").read_text())

    def test_the_bash_scripts_are_valid_bash(self):
        for name in ("run_smoke.sh", "designer_status.sh"):
            self.assertEqual(subprocess.run(["bash", "-n", str(SMOKE / name)], capture_output=True).returncode, 0, name)


if __name__ == "__main__":
    unittest.main()


class TestDesignerSpecScope(unittest.TestCase):
    def test_the_spec_never_declares_a_variable_called_process(self):
        """`const { process } = ...` inside the test hides Node's process, so process.env above it throws before the test starts."""
        import re

        source = open(os.path.join(os.path.dirname(__file__), "browser_smoke", "designer.spec.js")).read()
        self.assertIsNone(re.search(r"\b(const|let|var)\s*\{[^}]*\bprocess\b[^}:]*[,}]", source))
        self.assertIsNone(re.search(r"\b(const|let|var)\s+process\b", source))
