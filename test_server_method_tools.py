"""call_method and get_value: the Testing Agent calls a whitelisted server method and reads values on the test site.

The checks before anything runs are tested directly. The two scripts that run in the bench are run here against a stand-in for frappe,
so their refusals and answers are tested without a bench."""

from __future__ import annotations

import io
import json
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import dev_agent_server as srv

MARKER = {"head_sha": "abc", "users": [{"email": "hr@test.local", "role": "HR User"}, {"email": "sm@test.local", "role": "System Manager"}]}
BRIEF = {"run_id": "run-1"}


def ready(marker=MARKER):
    return patch.object(srv, "_seed_ready", return_value=(marker, None))


class FakeFrappe(types.ModuleType):
    """Just enough of frappe for the two scripts; records what they do."""

    class PermissionError(Exception):
        pass

    def __init__(self, functions=None, whitelisted=(), rows=None, rows_error=None):
        super().__init__("frappe")
        self.functions, self.whitelisted, self.rows, self.rows_error = functions or {}, list(whitelisted), rows, rows_error
        self.log = []
        self.db = types.SimpleNamespace(commit=lambda: self.log.append("commit"), rollback=lambda: self.log.append("rollback"))

    def init(self, **kwargs):
        self.log.append("init")

    def connect(self):
        self.log.append("connect")

    def destroy(self):
        self.log.append("destroy")

    def set_user(self, user):
        self.log.append(f"user:{user}")

    def get_attr(self, path):
        return self.functions[path]

    def is_whitelisted(self, fn):
        if fn not in self.whitelisted:
            raise self.PermissionError("not whitelisted")

    def get_all(self, doctype, **kwargs):
        self.log.append(("get_all", doctype, kwargs))
        if self.rows_error:
            raise self.rows_error
        return self.rows


def run_script(script, payload, fake, app="myapp"):
    """Run a bench script with the fake frappe; returns the parsed CALL_JSON answer."""
    env = {"CALL_PAYLOAD": json.dumps(payload), "SANDBOX_SITE": "sandbox", "CALL_APP": app}
    out = io.StringIO()
    with patch.dict(sys.modules, {"frappe": fake}), patch.dict("os.environ", env), redirect_stdout(out):
        exec(script, {})
    line = next(l for l in out.getvalue().splitlines() if l.startswith("CALL_JSON="))
    return json.loads(line[len("CALL_JSON="):])


class TestCallMethodChecks(unittest.TestCase):
    def call(self, **args):
        return srv.call_method("myapp", {**BRIEF, **args})

    def test_a_bad_app_name_is_refused(self):
        self.assertIn("not a valid app name", srv.call_method("my app", {"method": "myapp.a.b"})["error"])

    def test_a_method_outside_the_app_is_refused_before_anything_runs(self):
        with patch.object(srv, "_server_run") as run:
            self.assertIn("inside myapp", self.call(method="frappe.client.insert")["error"])
            self.assertIn("inside myapp", self.call(method="myapp")["error"])
            self.assertIn("inside myapp", self.call(method=None)["error"])
            run.assert_not_called()

    def test_bad_arguments_are_refused(self):
        for bad in ([1], {"a b": 1}, {"__class__; x": 1}):
            self.assertIn("kwargs", self.call(method="myapp.api.f", kwargs=bad)["error"])
        self.assertIn("plain JSON", self.call(method="myapp.api.f", kwargs={"a": {1, 2}})["error"])
        self.assertIn("over", self.call(method="myapp.api.f", kwargs={"a": "x" * (srv.CALL_MAX_BYTES + 1)})["error"])
        self.assertIn("role must be", self.call(method="myapp.api.f", role=5)["error"])

    def test_a_run_that_is_not_prepared_is_refused(self):
        self.assertEqual(self.call(method="myapp.api.f")["error"], srv._NOT_PREPARED)

    def test_the_call_runs_as_the_roles_test_user_or_administrator(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"result": 1}, None)) as run:
            self.assertEqual(self.call(method="myapp.api.f", kwargs={"a": 1}), {"result": 1})
            self.assertEqual(run.call_args.args[1], {"method": "myapp.api.f", "kwargs": {"a": 1}, "user": "Administrator"})
            self.call(method="myapp.api.f", role="HR User")
            self.assertEqual(run.call_args.args[1]["user"], "hr@test.local")

    def test_a_role_with_no_test_user_is_refused(self):
        with ready(), patch.object(srv, "_server_run") as run:
            self.assertIn("no test user", self.call(method="myapp.api.f", role="Accounts User")["error"])
            run.assert_not_called()

    def test_a_refusal_is_an_error_and_a_raised_error_is_an_answer(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"refused": "x is not whitelisted"}, None)):
            self.assertEqual(self.call(method="myapp.api.f"), {"error": "x is not whitelisted"})
        raised = {"raised": {"type": "ValidationError", "message": "Country Code must start with +"}}
        with ready(), patch.object(srv, "_server_run", return_value=(raised, None)):
            self.assertEqual(self.call(method="myapp.api.f"), raised)

    def test_a_run_that_could_not_start_is_an_error(self):
        with ready(), patch.object(srv, "_server_run", return_value=(None, "it did not finish within 55 seconds")):
            self.assertEqual(self.call(method="myapp.api.f"), {"error": "call_method: it did not finish within 55 seconds"})

    def test_a_long_result_is_cut_and_says_so(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"result": "x" * (srv.CALL_ANSWER_BYTES + 10)}, None)):
            answer = self.call(method="myapp.api.f")
        self.assertTrue(answer["truncated"])
        self.assertNotIn("result", answer)
        self.assertLessEqual(len(answer["result_preview"]), srv.CALL_ANSWER_BYTES)


class TestGetValueChecks(unittest.TestCase):
    def read(self, **args):
        return srv.get_value("myapp", {**BRIEF, "doctype": "ToDo", "fields": ["name", "status"], **args})

    def test_refusals_come_before_anything_runs(self):
        bad = [
            {"doctype": "__Auth"}, {"doctype": "OAuth Client"}, {"doctype": "bad;name"}, {"doctype": 5},
            {"fields": []}, {"fields": "name"}, {"fields": ["name; drop table tabToDo"]}, {"fields": ["a"] * 31},
            {"limit": 0}, {"limit": 51}, {"limit": True}, {"limit": "5"},
            {"filters": [1]}, {"filters": {"a b": 1}}, {"filters": {"status": {"x": 1}}}, {"filters": {"status": ["drop", "x"]}},
            {"filters": {"status": ["in", [{"x": 1}]]}}, {"filters": {"status": ["=", 1, 2]}},
        ]
        with ready(), patch.object(srv, "_server_run") as run:
            for args in bad:
                self.assertIn("error", self.read(**args), args)
            run.assert_not_called()

    def test_a_bad_app_name_is_refused(self):
        self.assertIn("not a valid app name", srv.get_value("my app", {"doctype": "ToDo", "fields": ["name"]})["error"])

    def test_a_run_that_is_not_prepared_is_refused(self):
        self.assertEqual(self.read()["error"], srv._NOT_PREPARED)

    def test_plain_filters_reach_the_query_as_given(self):
        filters = {"status": "Open", "priority": ["in", ["High", "Medium"]], "name": ["like", "T%"], "owner": None}
        with ready(), patch.object(srv, "_server_run", return_value=({"rows": [{"name": "T1"}]}, None)) as run:
            self.assertEqual(self.read(filters=filters, limit=5), {"rows": [{"name": "T1"}]})
        self.assertEqual(run.call_args.args[1], {"doctype": "ToDo", "fields": ["name", "status"], "filters": filters, "limit": 5})

    def test_the_default_is_twenty_rows(self):
        with ready(), patch.object(srv, "_server_run", return_value=({"rows": []}, None)) as run:
            self.read()
        self.assertEqual(run.call_args.args[1]["limit"], 20)

    def test_many_rows_are_cut_and_say_so(self):
        rows = [{"name": "x" * 100}] * 400
        with ready(), patch.object(srv, "_server_run", return_value=({"rows": rows}, None)):
            answer = self.read()
        self.assertTrue(answer["truncated"])
        self.assertNotIn("rows", answer)

    def test_a_query_that_raised_is_an_answer(self):
        raised = {"raised": {"type": "OperationalError", "message": "Unknown column"}}
        with ready(), patch.object(srv, "_server_run", return_value=(raised, None)):
            self.assertEqual(self.read(), raised)


class TestCallScript(unittest.TestCase):
    def payload(self, method="myapp.api.f", kwargs=None, user="Administrator"):
        return {"method": method, "kwargs": kwargs or {}, "user": user}

    def test_a_method_of_another_app_is_refused_and_never_looked_up(self):
        fake = FakeFrappe()
        out = run_script(srv._CALL_SCRIPT, self.payload("frappe.client.insert"), fake)
        self.assertIn("not a method of the app under test", out["refused"])
        self.assertNotIn("user:Administrator", fake.log)

    def test_a_method_that_does_not_exist_is_refused(self):
        out = run_script(srv._CALL_SCRIPT, self.payload(), FakeFrappe())
        self.assertIn("was not found", out["refused"])

    def test_a_method_that_is_not_whitelisted_is_refused_and_not_called(self):
        called = []
        fake = FakeFrappe(functions={"myapp.api.f": lambda **kw: called.append(kw)})
        out = run_script(srv._CALL_SCRIPT, self.payload(), fake)
        self.assertIn("not whitelisted", out["refused"])
        self.assertEqual(called, [])

    def test_a_whitelisted_method_is_called_as_the_user_and_committed(self):
        def f(a, b=2):
            return {"sum": a + b}

        fake = FakeFrappe(functions={"myapp.api.f": f}, whitelisted=[f])
        out = run_script(srv._CALL_SCRIPT, self.payload(kwargs={"a": 1}, user="hr@test.local"), fake)
        self.assertEqual(out, {"result": {"sum": 3}})
        self.assertIn("user:hr@test.local", fake.log)
        self.assertEqual(fake.log[-2:], ["commit", "destroy"])

    def test_a_result_that_is_not_plain_json_is_made_a_string(self):
        import datetime

        def f():
            return {"on": datetime.date(2026, 12, 7)}

        out = run_script(srv._CALL_SCRIPT, self.payload(), FakeFrappe(functions={"myapp.api.f": f}, whitelisted=[f]))
        self.assertEqual(out, {"result": {"on": "2026-12-07"}})

    def test_a_call_that_raises_is_rolled_back_and_answers_its_type_and_message(self):
        def f():
            raise ValueError("Country Code must start with +")

        fake = FakeFrappe(functions={"myapp.api.f": f}, whitelisted=[f])
        out = run_script(srv._CALL_SCRIPT, self.payload(), fake)
        self.assertEqual(out, {"raised": {"type": "ValueError", "message": "Country Code must start with +"}})
        self.assertIn("rollback", fake.log)
        self.assertNotIn("commit", fake.log)
        self.assertEqual(fake.log[-1], "destroy")

    def test_a_wrong_argument_name_is_a_raised_error_not_a_crash(self):
        def f(a):
            return a

        out = run_script(srv._CALL_SCRIPT, self.payload(kwargs={"nope": 1}), FakeFrappe(functions={"myapp.api.f": f}, whitelisted=[f]))
        self.assertEqual(out["raised"]["type"], "TypeError")


class TestValueScript(unittest.TestCase):
    def payload(self):
        return {"doctype": "ToDo", "fields": ["name"], "filters": {"status": "Open"}, "limit": 5}

    def test_it_reads_as_administrator_and_answers_the_rows(self):
        fake = FakeFrappe(rows=[{"name": "T1"}])
        self.assertEqual(run_script(srv._VALUE_SCRIPT, self.payload(), fake), {"rows": [{"name": "T1"}]})
        self.assertIn("user:Administrator", fake.log)
        self.assertEqual(fake.log[-2], ("get_all", "ToDo", {"filters": {"status": "Open"}, "fields": ["name"], "limit_page_length": 5, "order_by": "creation desc"}))
        self.assertNotIn("commit", fake.log)

    def test_a_query_that_fails_is_an_answer(self):
        out = run_script(srv._VALUE_SCRIPT, self.payload(), FakeFrappe(rows_error=RuntimeError("no such table")))
        self.assertEqual(out, {"raised": {"type": "RuntimeError", "message": "no such table"}})

    def test_the_tools_are_in_the_table_the_session_agent_uses(self):
        self.assertIs(srv.SPEC_TOOLS["call_method"], srv.call_method)
        self.assertIs(srv.SPEC_TOOLS["get_value"], srv.get_value)


if __name__ == "__main__":
    unittest.main()
