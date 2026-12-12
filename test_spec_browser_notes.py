"""A spec that fails says what the browser said, and the base run is only for specs that passed on the head."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

import dev_agent_server as srv

# A stand-in for @playwright/test that keeps the hooks frappe-helpers.js registers, so a test can run them by hand.
_STUB = """const hooks = { before: [], after: [] };
let current = null;
module.exports = {
  test: { beforeEach: (f) => hooks.before.push(f), afterEach: (f) => hooks.after.push(f), info: () => current },
  hooks, setInfo: (i) => { current = i; },
};
"""

_DRIVER = """
const { EventEmitter } = require('events');
const pw = require('@playwright/test');
const h = require('./frappe-helpers');
const out = process.argv[2], status = process.argv[3];
const page = Object.assign(new EventEmitter(), { url: () => 'http://site.test/app/ai-agent-configuration/x?secret=1',
  evaluate: async () => {}, waitForTimeout: async () => {} });
const info = { outputDir: out, status, expectedStatus: 'passed' };
(async () => {
  await pw.hooks.before.at(-1)({ page }, info);
  pw.setInfo(info);
  page.emit('pageerror', new Error('boom'));
  page.emit('console', { type: () => 'error', text: () => 'Failed to load resource' });
  page.emit('console', { type: () => 'log', text: () => 'not an error' });
  page.emit('requestfailed', { method: () => 'GET', url: () => 'http://site.test/assets/a.js?v=1', failure: () => ({ errorText: 'net::ERR_ABORTED' }) });
  page.emit('response', { status: () => 404, url: () => 'http://site.test/assets/processa/one_ai/one-ai.css?v=9', request: () => ({ method: () => 'GET' }) });
  page.emit('response', { status: () => 200, url: () => 'http://site.test/fine', request: () => ({ method: () => 'GET' }) });
  await h.assertStep(page, 'AC2.1', 'the chat shows a reply');
  await pw.hooks.after.at(-1)({ page }, info);
})();
"""


@unittest.skipUnless(shutil.which("node"), "needs node")
class TestBrowserNotesInTheHelpers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "node_modules", "@playwright", "test"))
        with open(os.path.join(self.tmp, "node_modules", "@playwright", "test", "index.js"), "w") as fh:
            fh.write(_STUB)
        with open(os.path.join(self.tmp, "frappe-helpers.js"), "w") as fh:
            fh.write(srv._FRAPPE_HELPERS)
        with open(os.path.join(self.tmp, "driver.js"), "w") as fh:
            fh.write(_DRIVER)
        self.out = os.path.join(self.tmp, "artifacts", "ac2-desktop")

    def run_driver(self, status):
        run = subprocess.run(["node", "driver.js", self.out, status], cwd=self.tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_a_test_that_did_not_pass_leaves_what_the_browser_said(self):
        self.run_driver("timedOut")
        with open(os.path.join(self.out, "diagnostics.json")) as fh:
            d = json.load(fh)
        self.assertEqual(d["page_errors"], ["boom"])
        self.assertEqual(d["console_errors"], ["Failed to load resource"])
        self.assertEqual(d["failed_requests"], ["GET http://site.test/assets/a.js net::ERR_ABORTED"])
        self.assertEqual(d["http_errors"], ["404 GET http://site.test/assets/processa/one_ai/one-ai.css"])
        self.assertTrue(d["last_step"].startswith("AC2.1: the chat shows a reply"))
        self.assertEqual(d["page"], "http://site.test/app/ai-agent-configuration/x")

    def test_a_query_string_is_never_kept(self):
        self.run_driver("failed")
        with open(os.path.join(self.out, "diagnostics.json")) as fh:
            self.assertNotIn("?", fh.read())

    def test_a_test_that_passed_leaves_nothing(self):
        self.run_driver("passed")
        self.assertFalse(os.path.exists(os.path.join(self.out, "diagnostics.json")))


class TestBrowserNotesInTheReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def report(self, error, folder=None, status="unexpected", run_status="failed"):
        run = {"status": run_status, "duration": 100}
        if error:
            run["error"] = {"message": error}
        if folder:
            run["attachments"] = [{"name": "video", "path": os.path.join(folder, "video.webm")}]
        return {"suites": [{"file": "ac2.spec.js", "specs": [{"title": "AC2 x", "file": "ac2.spec.js", "tests": [
            {"projectName": "desktop", "status": status, "results": [run]}]}]}]}

    def notes(self, **d):
        with open(os.path.join(self.tmp, "diagnostics.json"), "w") as fh:
            json.dump(d, fh)

    def test_the_failing_assertion_ends_with_what_the_browser_said(self):
        self.notes(last_step="AC2.1: the chat shows a reply", http_errors=["404 GET http://site.test/one-ai.css"], page="http://site.test/app")
        (entry,) = srv._parse_report(self.report("Timed out waiting for the dialog", self.tmp))
        text = entry["failing_assertion"]
        self.assertTrue(text.startswith("Timed out waiting for the dialog"))
        self.assertIn("Browser: last step reached: AC2.1: the chat shows a reply; HTTP errors: 404 GET http://site.test/one-ai.css", text)

    def test_a_step_that_was_never_reached_says_so(self):
        self.notes(page_errors=["x is not defined"])
        (entry,) = srv._parse_report(self.report("Timed out", self.tmp))
        self.assertIn("no assertion step was reached; page errors: x is not defined", entry["failing_assertion"])

    def test_a_long_message_gives_way_to_the_notes_and_the_whole_stays_within_the_limit(self):
        self.notes(console_errors=["c" * 190] * 5, http_errors=["404 GET " + "u" * 180] * 5, page_errors=["e" * 190] * 5)
        (entry,) = srv._parse_report(self.report("m" * 4000, self.tmp))
        text = entry["failing_assertion"]
        self.assertLessEqual(len(text), srv._FAILING_ASSERTION_MAX)
        self.assertIn("\nBrowser: ", text)
        self.assertTrue(text.startswith("mmmm"))

    def test_without_a_notes_file_the_failing_assertion_is_as_before(self):
        (entry,) = srv._parse_report(self.report("Timed out", self.tmp))
        self.assertEqual(entry["failing_assertion"], "Timed out")

    def test_a_notes_file_that_is_not_json_is_ignored(self):
        with open(os.path.join(self.tmp, "diagnostics.json"), "w") as fh:
            fh.write("{not json")
        (entry,) = srv._parse_report(self.report("Timed out", self.tmp))
        self.assertEqual(entry["failing_assertion"], "Timed out")

    def test_a_test_the_run_limit_cut_off_says_so(self):
        (entry,) = srv._parse_report(self.report(None, status="unexpected", run_status="interrupted"))
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["failing_assertion"], srv._RUN_LIMIT_NOTE)

    def test_the_spec_run_has_a_time_limit(self):
        self.assertIn("globalTimeout: 900000", srv._SPEC_CONFIG)


class TestWhichSpecsRunOnTheBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def head(self, *rows):
        with open(os.path.join(self.tmp, "results-head.json"), "w") as fh:
            json.dump([{"file": f, "title": t, "status": s, "viewport": "desktop"} for f, t, s in rows], fh)

    def test_only_a_changed_behavior_spec_that_passed_on_the_head_is_run(self):
        self.head(("ac1.spec.js", "AC1 a @changed-behavior", "passed"), ("ac2.spec.js", "AC2 b @changed-behavior", "failed"),
                  ("ac4.spec.js", "AC4 c", "passed"))
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), (["ac1.spec.js"], ["ac2.spec.js"]))

    def test_a_spec_that_passed_on_one_viewport_and_failed_on_another_is_still_run(self):
        self.head(("ac1.spec.js", "AC1 a @changed-behavior", "passed"), ("ac1.spec.js", "AC1 a @changed-behavior", "failed"))
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), (["ac1.spec.js"], []))

    def test_a_flaky_spec_is_not_run_on_the_base(self):
        self.head(("ac1.spec.js", "AC1 a @changed-behavior", "flaky"))
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), ([], ["ac1.spec.js"]))

    def test_when_nothing_passed_nothing_is_run(self):
        self.head(("ac2.spec.js", "AC2 b @changed-behavior", "failed"))
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), ([], ["ac2.spec.js"]))

    def test_a_head_with_no_changed_behavior_spec_runs_the_base_as_before(self):
        self.head(("ac4.spec.js", "AC4 c", "passed"))
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), (None, []))

    def test_without_the_head_results_every_changed_behavior_spec_is_run_as_before(self):
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), (None, []))
        with open(os.path.join(self.tmp, "results-head.json"), "w") as fh:
            fh.write("not json")
        self.assertEqual(srv._specs_worth_running_on_base(self.tmp), (None, []))


if __name__ == "__main__":
    unittest.main()
