"""load_process_map: a process map fetched by Processa is loaded into the sandbox site. The checks before anything runs, the payload file for
a map too big for an environment variable, and the bench script (run against a stand-in for frappe and Processa's loader)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import dev_agent_server as srv
from test_server_method_tools import MARKER, FakeFrappe, ready

GOOD = {"run_id": "run-1", "xml": "<x/>", "config": {"server_scripts": []}, "title": "Leave"}


class TestChecks(unittest.TestCase):
    def test_a_bad_request_is_refused_before_anything_runs(self):
        cases = ({"run_id": "r", "xml": "", "config": {}}, {"run_id": "r", "xml": "<x/>"}, {"run_id": "r", "xml": "<x/>", "config": []},
                 {**GOOD, "title": 5}, {**GOOD, "xml": "x" * (srv.LOAD_MAX_BYTES + 1)})
        for bad in cases:
            with ready(), patch.object(srv, "_server_run") as run:
                self.assertIn("error", srv.load_process_map("myapp", bad), str(bad)[:30])
                run.assert_not_called()

    def test_an_unprepared_run_is_refused(self):
        with patch.object(srv, "_seed_ready", return_value=(None, {"error": "prepare_site first"})), patch.object(srv, "_server_run") as run:
            self.assertEqual(srv.load_process_map("myapp", GOOD), {"error": "prepare_site first"})
            run.assert_not_called()

    def test_a_good_request_runs_the_load_script_with_a_payload_file_and_returns_the_answer(self):
        answer = {"model": "MAP-1", "created": [{"name": "A"}], "failed": []}
        with ready(), patch.object(srv, "_server_run", return_value=(answer, None)) as run:
            self.assertEqual(srv.load_process_map("myapp", GOOD), answer)
        self.assertIs(run.call_args.args[0], srv._LOAD_SCRIPT)
        self.assertEqual(run.call_args.args[1], {"xml": "<x/>", "title": "Leave", "config": {"server_scripts": []}})
        self.assertTrue(run.call_args.kwargs["via_file"])

    def test_a_failure_to_run_is_an_error_and_a_raised_error_is_returned_as_is(self):
        with ready(), patch.object(srv, "_server_run", return_value=(None, "it did not finish within 55 seconds")):
            self.assertIn("did not finish", srv.load_process_map("myapp", GOOD)["error"])
        raised = {"raised": {"type": "ValidationError", "message": "x"}}
        with ready(), patch.object(srv, "_server_run", return_value=(raised, None)):
            self.assertEqual(srv.load_process_map("myapp", GOOD), raised)

    def test_a_long_created_list_is_cut_to_a_preview(self):
        big = {"model": "M", "created": [{"name": "n" * 50}] * 1000}
        with ready(), patch.object(srv, "_server_run", return_value=(big, None)):
            out = srv.load_process_map("myapp", GOOD)
        self.assertTrue(out["truncated"])
        self.assertNotIn("created", out)


class TestPayloadFile(unittest.TestCase):
    def test_a_big_payload_goes_in_a_file_that_is_removed_and_a_small_one_stays_in_the_environment(self):
        seen = {}

        def fake_run_script(script, env):
            seen["env"] = env
            if "CALL_PAYLOAD_FILE" in env:
                with open(env["CALL_PAYLOAD_FILE"]) as fh:
                    seen["file"] = json.load(fh)
            return {"ok": 1}, None

        with patch.object(srv, "_run_script", fake_run_script):
            srv._server_run("s", {"a": 1}, "myapp", via_file=True)
            path = seen["env"]["CALL_PAYLOAD_FILE"]
            self.assertEqual(seen["file"], {"a": 1})
            self.assertFalse(os.path.exists(path))
            srv._server_run("s", {"a": 2}, "myapp")
        self.assertEqual(json.loads(seen["env"]["CALL_PAYLOAD"]), {"a": 2})
        self.assertNotIn("CALL_PAYLOAD_FILE", seen["env"])


class TestLoadScript(unittest.TestCase):
    def run_script(self, loader, fake=None):
        fake = fake or FakeFrappe()
        module = types.ModuleType("processa.agents_sandbox.map_loader")
        module.load = loader
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"xml": "<x/>", "config": {}}, fh)
        self.addCleanup(os.remove, fh.name)
        env = {"CALL_PAYLOAD_FILE": fh.name, "SANDBOX_SITE": "sandbox", "CALL_APP": "myapp"}
        out = io.StringIO()
        modules = {"frappe": fake, "processa": types.ModuleType("processa"), "processa.agents_sandbox": types.ModuleType("a"),
                   "processa.agents_sandbox.map_loader": module}
        with patch.dict(sys.modules, modules), patch.dict("os.environ", env), redirect_stdout(out):
            exec(srv._LOAD_SCRIPT, {})
        line = next(l for l in out.getvalue().splitlines() if l.startswith("CALL_JSON="))
        return json.loads(line[len("CALL_JSON="):]), fake

    def test_it_loads_as_administrator_and_prints_what_the_loader_returned(self):
        seen = []
        answer, fake = self.run_script(lambda payload: seen.append(payload) or {"model": "M", "created": []})
        self.assertEqual(answer, {"model": "M", "created": []})
        self.assertEqual(seen, [{"xml": "<x/>", "config": {}}])
        self.assertIn("user:Administrator", fake.log)
        self.assertEqual(fake.log[-1], "destroy")

    def test_an_error_in_the_loader_is_rolled_back_and_returned_as_raised(self):
        def boom(payload):
            raise ValueError("bad xml")

        answer, fake = self.run_script(boom)
        self.assertEqual(answer["raised"], {"type": "ValueError", "message": "bad xml"})
        self.assertIn("rollback", fake.log)


if __name__ == "__main__":
    unittest.main()
