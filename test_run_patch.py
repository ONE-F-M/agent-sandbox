"""run_patch: a patch the app lists in patches.txt runs once per run on the test site; any other name is refused."""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import dev_agent_server as srv
from test_server_method_tools import MARKER, FakeFrappe, ready, run_script

PATCHES = "# a comment\n[pre_model_sync]\nmyapp.patches.old\n\n[post_model_sync]\nmyapp.patches.backfill_x  # why\nexecute:frappe.db.sql('x')\n"


class PatchFrappe(FakeFrappe):
    def __init__(self, path, fails=None):
        super().__init__()
        self.path, self.fails, self.ran = path, fails, []

    def get_app_path(self, app, name):
        return self.path


def run_patch_script(patch_name, fails=None):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write(PATCHES)
    fake = PatchFrappe(fh.name, fails)

    def run_single(patchmodule=None, force=False):
        fake.ran.append((patchmodule, force))
        if fails:
            raise fails

    handler = types.ModuleType("frappe.modules.patch_handler")
    handler.run_single = run_single
    modules = types.ModuleType("frappe.modules")
    try:
        with patch.dict(sys.modules, {"frappe.modules": modules, "frappe.modules.patch_handler": handler}):
            return run_script(srv._PATCH_SCRIPT, {"patch": patch_name}, fake), fake
    finally:
        os.remove(fh.name)


class TestRunPatchChecks(unittest.TestCase):
    def call(self, **args):
        return srv.run_patch("myapp", {"run_id": "run-1", **args})

    def setUp(self):
        srv._PATCHES_RUN.clear()

    def test_a_bad_name_is_refused_before_anything_runs(self):
        with ready(), patch.object(srv, "_server_run") as run:
            for bad in (None, 5, "no_dots", "other.patches.x", "myapp.patches.x; rm", "frappe.patches.x"):
                self.assertIn("dotted module path", self.call(patch=bad)["error"])
            run.assert_not_called()

    def test_a_run_that_is_not_prepared_is_refused(self):
        self.assertEqual(self.call(patch="myapp.patches.backfill_x")["error"], srv._NOT_PREPARED)

    def test_a_listed_patch_runs_once_and_a_second_call_is_refused(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"ran": "myapp.patches.backfill_x"}, None)) as run:
            self.assertEqual(self.call(patch="myapp.patches.backfill_x"), {"ran": "myapp.patches.backfill_x"})
            self.assertIn("runs once", self.call(patch="myapp.patches.backfill_x")["error"])
            self.assertEqual(run.call_count, 1)

    def test_another_run_may_run_the_same_patch(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"ran": "myapp.patches.a"}, None)) as run:
            self.call(patch="myapp.patches.a")
            srv.run_patch("myapp", {"run_id": "run-2", "patch": "myapp.patches.a"})
            self.assertEqual(run.call_count, 2)

    def test_an_unlisted_patch_is_an_error_and_is_not_counted_as_run(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"refused": "x is not listed in myapp's patches.txt"}, None)):
            self.assertIn("not listed", self.call(patch="myapp.patches.nope")["error"])
            self.assertEqual(srv._PATCHES_RUN["run-1"], set())

    def test_a_patch_that_raised_is_an_answer_and_still_counts_as_run(self):
        raised = {"raised": {"type": "ValueError", "message": "bad row"}}
        with ready(), patch.object(srv, "_server_run", return_value=(raised, None)):
            self.assertEqual(self.call(patch="myapp.patches.a"), raised)
            self.assertIn("runs once", self.call(patch="myapp.patches.a")["error"])

    def test_a_run_that_could_not_start_is_an_error_and_may_be_retried(self):
        with ready(), patch.object(srv, "_server_run", return_value=(None, "it did not finish within 55 seconds")):
            self.assertEqual(self.call(patch="myapp.patches.a"), {"error": "run_patch: it did not finish within 55 seconds"})
            self.assertEqual(srv._PATCHES_RUN["run-1"], set())

    def test_the_tool_is_in_the_table_the_session_agent_uses(self):
        self.assertIs(srv.SPEC_TOOLS["run_patch"], srv.run_patch)


class TestPatchScript(unittest.TestCase):
    def test_a_listed_patch_runs_as_administrator_and_is_committed(self):
        out, fake = run_patch_script("myapp.patches.backfill_x")
        self.assertEqual(out, {"ran": "myapp.patches.backfill_x"})
        self.assertEqual(fake.ran, [("myapp.patches.backfill_x", True)])
        self.assertIn("user:Administrator", fake.log)
        self.assertIn("commit", fake.log)

    def test_a_patch_in_a_section_with_a_comment_is_listed(self):
        self.assertEqual(run_patch_script("myapp.patches.old")[0], {"ran": "myapp.patches.old"})

    def test_an_unlisted_patch_is_refused_and_never_run(self):
        for name in ("myapp.patches.nope", "myapp.patches", "frappe.patches.v1.x", "execute:frappe.db.sql('x')"):
            out, fake = run_patch_script(name)
            self.assertIn("not listed", out["refused"])
            self.assertEqual(fake.ran, [])
            self.assertNotIn("user:Administrator", fake.log)

    def test_a_patch_that_raises_is_rolled_back_and_answers_its_type_and_message(self):
        out, fake = run_patch_script("myapp.patches.backfill_x", fails=ValueError("bad row"))
        self.assertEqual(out, {"raised": {"type": "ValueError", "message": "bad row"}})
        self.assertIn("rollback", fake.log)
        self.assertNotIn("commit", fake.log)


if __name__ == "__main__":
    unittest.main()
