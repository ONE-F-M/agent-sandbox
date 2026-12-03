"""Tests for baseline_site.py with an in-memory stand-in for frappe (no bench, no Docker).
Run with: python3 -m unittest test_baseline_site -v

The check on a freshly baked site is the bake's own: bake_image.sh runs `baseline_site.py`, then `--expect-no-changes`, then `--verify`
inside the container, and fails the bake if any of them exits non-zero. TestBakeWiring pins that wiring.
"""

import contextlib
import io
import pathlib
import sys
import types
import unittest
from unittest.mock import patch

import baseline_site as bs

HERE = pathlib.Path(__file__).parent


class FakeDoc:
    def __init__(self, db, data):
        self.db, self.data, self.flags = db, data, types.SimpleNamespace()

    def set_new_name(self):
        pass

    def db_insert(self):  # a bare row, no hooks: how the test Employee is made
        self.insert()

    def insert(self, **_kw):
        doctype, name = self.data["doctype"], self.data.get("name") or self.data.get(bs.NAME_FIELD.get(self.data["doctype"], "name")) \
            or self.data.get("workflow_name") or self.data.get("email") or self.data.get("company_name") \
            or (f"{self.data['dt']}-{self.data['fieldname']}" if self.data["doctype"] == "Custom Field" else None)
        if doctype == "Workflow":  # like Frappe: every role and email template the workflow names must exist
            for role in [s["allow_edit"] for s in self.data["states"]] + [t["allowed"] for t in self.data["transitions"]]:
                if ("Role", role) not in self.db.docs:
                    raise LookupError(f"Could not find Role: {role}")
            for s in self.data["states"]:
                if s.get("next_action_email_template") and ("Email Template", s["next_action_email_template"]) not in self.db.docs:
                    raise LookupError(f"Could not find Email Template: {s['next_action_email_template']}")
            if self.data["document_type"] == "Broken":
                raise ValueError("document type has no such field")
        self.db.docs[(doctype, name)] = self.data
        for row in self.data.get("roles", []):  # a User's roles are stored as Has Role rows
            self.db.docs[("Has Role", f"{name}-{row['role']}")] = {"parent": name, "role": row["role"]}
        return self


class FakeUser:
    def __init__(self, db, email):
        self.db, self.email = db, email

    def add_roles(self, *roles):
        for role in roles:
            self.db.docs[("Has Role", f"{self.email}-{role}")] = {"parent": self.email, "role": role}


class FakeDB:
    def __init__(self):
        self.docs = {}

    def exists(self, doctype, name):
        if isinstance(name, dict):
            return any(d == doctype and all(v.get(k) == x for k, x in name.items()) for (d, _), v in self.docs.items())
        return (doctype, name) in self.docs

    def commit(self): pass
    def rollback(self): pass
    def set_default(self, *_a): pass
    def updatedb(self, *_a): pass


class FakeFrappe:
    def __init__(self):
        self.db, self.conf, self.flags = FakeDB(), {}, types.SimpleNamespace()
        self.common, self.local = {}, types.SimpleNamespace(sites_path=".")
        # a path means common_site_config.json, like Frappe's own update_site_config
        self.installer = types.SimpleNamespace(update_site_config=lambda k, v, validate=False, site_config_path=None: (
            self.common if site_config_path else self.conf).__setitem__(k, v))

    def get_common_site_config(self):
        return self.common

    def get_doc(self, data, name=None):
        if isinstance(data, str):  # get_doc("User", email)
            return FakeUser(self.db, name)
        return FakeDoc(self.db, data)

    def get_installed_apps(self):
        return ["frappe", "one_fm"]


def _workflow(name, role, template=None, document_type="Employee"):
    state = {"state": "Draft", "allow_edit": role, **({"next_action_email_template": template} if template else {})}
    return {"doctype": "Workflow", "workflow_name": name, "document_type": document_type, "states": [state],
            "transitions": [{"state": "Draft", "action": "Go", "next_state": "Draft", "allowed": role}]}


@contextlib.contextmanager
def fake_one_fm(frappe, workflows):
    """A one_fm whose create_workflow swallows errors the way the real one does (it logs and moves on)."""
    module = types.ModuleType("one_fm.setup.workflow")

    def create_workflow(wf):
        with contextlib.suppress(Exception):
            frappe.get_doc(wf).insert()

    module.create_workflow = create_workflow
    module.create_workflows = lambda: [module.create_workflow(w) for w in workflows]
    fields = types.ModuleType("one_fm.setup.custom_field")  # Employee.project is one of the fields one_fm defines but the install loses
    fields.get_custom_fields = lambda: {"Employee": [{"fieldname": "project", "fieldtype": "Link"}, {"fieldname": "iban", "fieldtype": "Data"}]}
    mods = {"one_fm": types.ModuleType("one_fm"), "one_fm.setup": types.ModuleType("one_fm.setup"), "one_fm.setup.workflow": module,
            "one_fm.setup.custom_field": fields}
    with patch.dict(sys.modules, mods):
        yield


class TestBaseline(unittest.TestCase):
    def setUp(self):
        self.frappe = FakeFrappe()
        self.workflows = [_workflow("WF A", "Fake Role A", "Fake Template"), _workflow("WF B", "Fake Role B")]

    def run_mode(self, *argv):
        err = io.StringIO()
        with fake_one_fm(self.frappe, self.workflows), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            return bs.run(self.frappe, list(argv)), err.getvalue()

    def test_creates_the_baseline_and_a_second_run_creates_nothing(self):
        self.assertEqual(self.run_mode()[0], 0)
        for key in [("Gender", "Male"), ("Salutation", "Mr"), ("Company", bs.COMPANY), ("Department", bs.DEPARTMENT),
                    ("Designation", "Staff"), ("Branch", "Kuwait HQ"), ("User", bs.TEST_EMAIL), ("Warehouse Type", "Transit")]:
            self.assertIn(key, self.frappe.db.docs)
        self.assertTrue(self.frappe.db.exists("Employee", {"user_id": bs.TEST_EMAIL}))
        # Frappe v15 reads this flag from common_site_config.json only: in the site config it is ignored (ServerScriptNotEnabled).
        self.assertEqual(self.frappe.common["server_script_enabled"], True)
        self.assertNotIn("server_script_enabled", self.frappe.conf)
        before = dict(self.frappe.db.docs)
        self.assertEqual(self.run_mode("--expect-no-changes")[0], 0)
        self.assertEqual(self.frappe.db.docs, before)

    def test_workflows_need_their_roles_and_email_templates_first(self):
        self.assertEqual(self.run_mode()[0], 0)
        self.assertIn(("Role", "Fake Role A"), self.frappe.db.docs)
        self.assertIn(("Email Template", "Fake Template"), self.frappe.db.docs)
        self.assertTrue(all(("Workflow", w["workflow_name"]) in self.frappe.db.docs for w in self.workflows))

    def test_a_failing_step_is_named_and_the_other_steps_still_run(self):
        self.workflows.append(_workflow("WF Broken", "Fake Role A", document_type="Broken"))
        code, err = self.run_mode()
        self.assertEqual(code, 1)
        self.assertIn("BASELINE_STEP_FAILED workflows:", err)
        self.assertIn("WF Broken: ValueError", err)
        self.assertEqual(self.frappe.common["server_script_enabled"], True)  # the steps after it ran
        self.assertIn(("User", bs.TEST_EMAIL), self.frappe.db.docs)

    def test_a_role_dropped_from_the_test_user_is_added_back(self):
        self.run_mode()
        del self.frappe.db.docs[("Has Role", f"{bs.TEST_EMAIL}-Employee")]  # what happened on a baked site
        self.assertEqual(self.run_mode()[0], 0)
        self.assertIn(("Has Role", f"{bs.TEST_EMAIL}-Employee"), self.frappe.db.docs)
        self.assertEqual(self.run_mode("--expect-no-changes")[0], 0)

    def test_missing_one_fm_custom_fields_are_created_and_checked(self):
        self.assertIn("2 one_fm custom fields", self.run_mode("--verify")[1])
        self.assertEqual(self.run_mode()[0], 0)
        self.assertIn(("Custom Field", "Employee-project"), self.frappe.db.docs)
        self.assertEqual(self.run_mode("--verify"), (0, ""))
        del self.frappe.db.docs[("Custom Field", "Employee-iban")]
        self.assertIn("1 one_fm custom fields (first: Employee.iban)", self.run_mode("--verify")[1])

    def test_expect_no_changes_fails_on_a_first_run(self):
        code, err = self.run_mode("--expect-no-changes")
        self.assertEqual(code, 1)
        self.assertIn("not idempotent", err)

    def test_verify_lists_what_is_missing_then_passes_after_apply(self):
        code, err = self.run_mode("--verify")
        self.assertEqual(code, 1)
        self.assertIn("BASELINE_MISSING Gender Male", err)
        self.assertIn("BASELINE_MISSING Workflow WF A", err)
        self.run_mode()
        self.assertEqual(self.run_mode("--verify"), (0, ""))


class TestEmailsStayMuted(unittest.TestCase):
    """The sandbox must never send a real email: mute_emails has to stay in the baseline, be applied, and be checked by --verify."""

    def test_mute_emails_is_a_baseline_setting_and_is_applied(self):
        self.assertTrue(bs.SETTINGS.get("mute_emails"))
        frappe = FakeFrappe()
        with fake_one_fm(frappe, []), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bs.run(frappe, [])
        self.assertEqual(frappe.conf["mute_emails"], 1)

    def test_verify_fails_when_mute_emails_is_off(self):
        frappe = FakeFrappe()
        with fake_one_fm(frappe, []), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bs.run(frappe, [])
            frappe.conf["mute_emails"] = 0
            self.assertIn("setting mute_emails", bs.verify(frappe))


class TestBakeWiring(unittest.TestCase):
    def test_bake_runs_apply_then_idempotency_then_verify_and_fails_the_bake(self):
        bake = (HERE / "bake_image.sh").read_text()
        for flag in ("baseline_site.py", "--expect-no-changes", "--verify"):
            self.assertIn(flag, bake)
        self.assertLess(bake.index("baseline_site.py"), bake.index("run_smoke.sh"))
        self.assertIn("baseline_site.py", (HERE / "Dockerfile.frappe_runtime").read_text())

    def test_code_only_bake_copies_and_applies_the_baseline_and_keeps_the_image_env(self):
        bake = (HERE / "bake_image.sh").read_text()
        code_only = bake[bake.index('if [ "${CODE_ONLY:-0}" = "1" ]'):bake.index("# ── Full Bake Flow")]
        for needed in ("docker cp baseline_site.py", "run_baseline", "SKIP_SETUP=1", "ENV SKIP_SETUP=${ORIG_SKIP_SETUP}"):
            self.assertIn(needed, code_only)
        self.assertLess(code_only.index("run_baseline"), code_only.index("docker commit --change"))  # a failed baseline never gets committed


if __name__ == "__main__":
    unittest.main()
