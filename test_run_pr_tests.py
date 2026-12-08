"""run_pr_tests: the tests that cover a pull request's changed files, run on the prepared head site. No bench, no git: the calls are faked."""

from __future__ import annotations

import subprocess
import unittest
import unittest.mock
from unittest.mock import patch

import dev_agent_server as srv

PREPARED = {"head_sha": "h" * 40, "base_sha": "b" * 40}
ARGS = {"run_id": "run-1"}


def done(out="", code=0, err=""):
    return subprocess.CompletedProcess("x", code, out, err)


def diff_of(*paths):
    return done("\n".join(paths) + "\n")


class TestRunPrTests(unittest.TestCase):
    def run_it(self, paths, runs=(), prepared=PREPARED, ping=True, modules=None, app="myapp"):
        found = srv._test_modules_for if modules is None else (lambda _d, _p: modules)
        with patch.object(srv, "_load_prepared", return_value=prepared), patch.object(srv, "_ping", return_value=ping), \
                patch.object(srv, "_exec", return_value=diff_of(*paths)), patch.object(srv, "_test_modules_for", found), \
                patch.object(srv, "_run", side_effect=list(runs)) as run:
            return srv.run_pr_tests(app, ARGS), run

    def test_a_run_that_was_not_prepared_or_whose_head_site_is_down_is_refused(self):
        for prepared, ping in ((None, True), ({"base_sha": "b"}, True), (PREPARED, False)):
            out, run = self.run_it([], prepared=prepared, ping=ping)
            self.assertEqual((out["status"], out["step"]), ("failed", "not_prepared"))
            run.assert_not_called()

    def test_a_bad_run_id_or_app_is_refused(self):
        self.assertEqual(srv.run_pr_tests("myapp", {"run_id": "../x"})["step"], "validate")

    def test_passing_tests_report_the_modules_and_whether_the_pr_changed_a_test(self):
        paths = ["myapp/a.py", "myapp/tests/test_a.py", "frontend/src/x.test.mjs"]
        out, run = self.run_it(paths, [done("ok")], modules=["myapp.tests.test_a"])
        self.assertEqual((out["status"], out["outcome"], out["modules"]), ("pr_tests_run", "passed", ["myapp.tests.test_a"]))
        self.assertEqual(out["tests_changed"], ["myapp/tests/test_a.py", "frontend/src/x.test.mjs"])
        self.assertEqual(out["pr_head_sha"], PREPARED["head_sha"])
        self.assertIn("--module myapp.tests.test_a", run.call_args.args[0])
        self.assertIn("--skip-before-tests", run.call_args.args[0])

    def test_a_non_zero_exit_or_a_named_failing_test_fails_the_run(self):
        out, _r = self.run_it(["myapp/a.py"], [done("", 1, "boom")], modules=["myapp.tests.test_a"])
        self.assertEqual(out["outcome"], "failed")
        out, _r = self.run_it(["myapp/a.py"], [done("FAIL: test_x (myapp.tests.test_a.T)\n", 0)], modules=["myapp.tests.test_a"])
        self.assertEqual((out["outcome"], out["failing"]), ("failed", ["test_x (myapp.tests.test_a.T)"]))

    def test_one_failing_module_fails_the_run_even_when_the_others_pass(self):
        out, run = self.run_it(["myapp/a.py"], [done("ok"), done("", 1), done("ok")], modules=["m.a", "m.b", "m.c"])
        self.assertEqual((out["outcome"], run.call_count), ("failed", 3))

    def test_no_matching_test_file_answers_no_tests_and_runs_nothing(self):
        out, run = self.run_it(["myapp/a.py"], modules=[])
        self.assertEqual((out["outcome"], out["modules"]), ("no_tests", []))
        run.assert_not_called()

    def test_a_mobile_or_python_only_app_answers_no_tests_without_selecting_modules(self):
        for app in (srv.MOBILE_APP, "agent_sandbox"):
            out, run = self.run_it(["x.py"], app=app, modules=["m.a"])
            self.assertEqual(out["outcome"], "no_tests", app)
            run.assert_not_called()

    def test_a_failed_diff_is_reported_and_no_more_than_ten_modules_run(self):
        with patch.object(srv, "_load_prepared", return_value=PREPARED), patch.object(srv, "_ping", return_value=True), \
                patch.object(srv, "_exec", return_value=done("", 128, "bad")):
            self.assertEqual(srv.run_pr_tests("myapp", ARGS)["step"], "diff")
        mods = [f"m.t{i}" for i in range(15)]
        out, run = self.run_it(["a.py"], [done("ok")] * 15, modules=mods)
        self.assertEqual((len(out["modules"]), run.call_count), (10, 10))

    def test_the_test_file_pattern(self):
        for path in ("a/tests/test_x.py", "test_y.py", "f/x.test.mjs", "f/x.test.ts"):
            self.assertTrue(srv._TEST_FILE.search(path), path)
        for path in ("a/x.py", "a/contest.py", "a/testing.md"):
            self.assertFalse(srv._TEST_FILE.search(path), path)


class TestSessionKind(unittest.TestCase):
    def test_the_job_session_runs_the_run_pr_tests_kind_with_the_args_under_payload(self):
        import session_agent as agent

        session = object.__new__(agent.Session)
        session.target_app = "myapp"
        timings = unittest.mock.MagicMock()
        command = {"seq": 1, "kind": "run_pr_tests", "action": "run_pr_tests", "payload": {"args": ARGS}}
        with patch.object(srv, "run_pr_tests", return_value={"status": "pr_tests_run"}) as run:
            self.assertEqual(session.execute(command)[0], "ok")
        run.assert_called_once_with("myapp", ARGS)


if __name__ == "__main__":
    unittest.main()
