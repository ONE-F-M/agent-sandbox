"""model_mode: the Job session writes the live-model settings file for a run that asked for it, and removes it. No git, no network."""

import json
import os
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


import session_agent as agent  # noqa: E402


class Client:
    base_url, session_id, key = "https://processa.example", "SESS-1", "k" * 32


class TestModelMode(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "proxy.json")
        self.session = object.__new__(agent.Session)
        self.session.client = Client()
        patcher = patch.dict(os.environ, {agent.MODEL_PROXY_FILE_VAR: self.path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_live_writes_the_url_session_and_key_readable_by_this_user_only(self):
        status, result = self.session._model_mode({"mode": "live"})
        self.assertEqual((status, result), ("ok", {"mode": "live"}))
        with open(self.path) as fh:
            self.assertEqual(json.load(fh), {
                "url": "https://processa.example/api/method/processa.api.sandbox_session.model_step", "session": "SESS-1", "key": "k" * 32,
            })
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_stub_removes_the_file_and_is_fine_when_there_is_none(self):
        self.session._model_mode({"mode": "live"})
        self.assertEqual(self.session._model_mode({"mode": "stub"})[0], "ok")
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.session._model_mode({"mode": "stub"})[0], "ok")

    def test_another_mode_is_refused_and_writes_nothing(self):
        status, result = self.session._model_mode({"mode": "on"})
        self.assertEqual(status, "error")
        self.assertFalse(os.path.exists(self.path))

    def test_an_image_without_the_file_variable_is_refused(self):
        with patch.dict(os.environ, {agent.MODEL_PROXY_FILE_VAR: ""}):
            self.assertEqual(self.session._model_mode({"mode": "live"})[0], "error")

    def test_clear_model_proxy_removes_a_leftover_file_and_ignores_a_missing_one(self):
        self.session._model_mode({"mode": "live"})
        agent.clear_model_proxy()
        self.assertFalse(os.path.exists(self.path))
        agent.clear_model_proxy()

    def test_model_mode_is_handled_by_the_session_before_the_spec_tools(self):
        command = {"action": "model_mode", "payload": {"args": {"mode": "live"}}}
        self.assertEqual(self.session._tool(command, None), ("ok", {"mode": "live"}))

    def test_the_image_sets_the_file_variable_and_no_other_file_names_it(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "Dockerfile.frappe_runtime")) as fh:
            self.assertIn("ENV SANDBOX_MODEL_PROXY_FILE=", fh.read())
        for other in ("deploy.py", "entrypoint.sh", "dev_agent_server.py"):
            with open(os.path.join(here, other)) as fh:
                self.assertNotIn("SANDBOX_MODEL_PROXY_FILE", fh.read(), other)


if __name__ == "__main__":
    unittest.main()
