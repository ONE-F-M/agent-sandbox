"""h.diff() in a spec: the pull request's added and removed lines, read from the two commits with real git and real node."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import dev_agent_server as srv

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t.test"]


def git(cwd, *args):
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("node") and shutil.which("git"), "needs node and git")
class TestSpecDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.run_dir = os.path.join(self.tmp, "app"), os.path.join(self.tmp, "run")
        os.makedirs(self.repo)
        os.makedirs(self.run_dir)
        git(self.repo, "init", "-q", "-b", "main")
        with open(os.path.join(self.repo, "a.py"), "w") as fh:
            fh.write("def f():\n    return 1\n")
        with open(os.path.join(self.repo, "patches.txt"), "w") as fh:
            fh.write("app.patches.old\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        with open(os.path.join(self.repo, "a.py"), "w") as fh:
            fh.write('def f():\n    """Returns one."""\n    return 1\n')
        with open(os.path.join(self.repo, "patches.txt"), "a") as fh:
            fh.write("app.patches.backfill_x\n")
        git(self.repo, "commit", "-q", "-am", "head")
        self.head = git(self.repo, "rev-parse", "HEAD")
        with open(os.path.join(self.run_dir, "frappe-helpers.js"), "w") as fh:
            fh.write(srv._FRAPPE_HELPERS)

    def diff(self, arg="", env=None):
        env = {**os.environ, "SPEC_APP_DIR": self.repo, "SPEC_BASE_SHA": self.base, "SPEC_HEAD_SHA": self.head, **(env or {})}
        run = subprocess.run(["node", "-e", f"console.log(JSON.stringify(require('./frappe-helpers').diff({arg})))"],
                             cwd=self.run_dir, env=env, capture_output=True, text=True)
        return run

    def test_it_lists_the_files_and_the_added_lines_without_the_plus(self):
        out = json.loads(self.diff().stdout)
        self.assertEqual(sorted(out["files"]), ["a.py", "patches.txt"])
        self.assertIn('    """Returns one."""', out["added"])
        self.assertIn("app.patches.backfill_x", out["added"])
        self.assertEqual(out["removed"], [])

    def test_a_path_limits_it_to_that_file(self):
        out = json.loads(self.diff("'patches.txt'").stdout)
        self.assertEqual(out["files"], ["patches.txt"])
        self.assertEqual(out["added"], ["app.patches.backfill_x"])

    def test_a_removed_line_is_listed_as_removed(self):
        with open(os.path.join(self.repo, "a.py"), "w") as fh:
            fh.write("def f():\n    return 2\n")
        git(self.repo, "commit", "-q", "-am", "change")
        head = git(self.repo, "rev-parse", "HEAD")
        out = json.loads(self.diff(env={"SPEC_HEAD_SHA": head}).stdout)
        self.assertIn("    return 1", out["removed"])
        self.assertIn("    return 2", out["added"])

    def test_a_path_that_looks_like_an_option_is_not_taken_as_one(self):
        run = self.diff("'--output=/tmp/should-not-exist'")
        self.assertFalse(os.path.exists("/tmp/should-not-exist"))
        self.assertEqual(json.loads(run.stdout)["files"], [])

    def test_without_a_prepared_run_it_says_what_to_do(self):
        run = self.diff(env={"SPEC_BASE_SHA": ""})
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("prepare_site and checkout_pr_head", run.stderr)


class TestSpecEnv(unittest.TestCase):
    def test_a_prepared_run_gives_the_spec_the_app_and_both_commits(self):
        marker = {"base_sha": "b" * 40, "head_sha": "h" * 40, "target_app": "myapp"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(srv, "_snapshot_paths", return_value=(os.path.join(tmp, "x.sql"),)), \
                patch.object(srv, "_load_prepared", return_value=marker):
            with open(os.path.join(tmp, "x.pw"), "w") as fh:
                fh.write("pw")
            env = srv._spec_env("run-1", tmp)
        self.assertEqual((env["SPEC_BASE_SHA"], env["SPEC_HEAD_SHA"]), ("b" * 40, "h" * 40))
        self.assertTrue(env["SPEC_APP_DIR"].endswith("/apps/myapp"))

    def test_a_run_not_yet_checked_out_gets_none_of_them(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(srv, "_snapshot_paths", return_value=(os.path.join(tmp, "x.sql"),)), \
                patch.object(srv, "_load_prepared", return_value={"base_sha": "b", "target_app": "myapp"}):
            with open(os.path.join(tmp, "x.pw"), "w") as fh:
                fh.write("pw")
            env = srv._spec_env("run-1", tmp)
        self.assertNotIn("SPEC_HEAD_SHA", env)


if __name__ == "__main__":
    unittest.main()
