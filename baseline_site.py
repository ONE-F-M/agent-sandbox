"""Baseline data for the sandbox site (WI-005122, WI-005137). Run once at bake time, inside the bench virtualenv:

    cd /home/frappe/frappe-bench/sites && ../env/bin/python /home/frappe/baseline_site.py [--verify | --expect-no-changes]

A fresh site only had `migrate` run on it, so seed_docs failed on missing Link targets, create_workflows lost workflows to missing roles
and email templates (it logs the error and moves on), and Server Scripts raised ServerScriptNotEnabled. This creates what the Testing
Agent needs: master data, the roles and email templates the workflows name, every workflow, the site settings and a test user + employee.

Every step is get-or-create, so a second run creates nothing. A step that fails is named on stderr and the exit code is 1; the other
steps still run so one bake shows every problem. --verify only checks. --expect-no-changes applies, and fails if anything was created
(the bake runs it as the second pass, which proves the first one is idempotent).
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import sys
import traceback

SITE = os.environ.get("SANDBOX_SITE", "sandbox")
COMPANY, ABBR = "One Facilities Management", "ONEFM"  # same company prepare_site makes, so it finds this one
TEST_EMAIL = "baseline.tester@sandbox.test"
TEST_PASSWORD = os.environ.get("BASELINE_TEST_PASSWORD", "Sandbox-Baseline-1")  # a sandbox-only test credential
TEST_ROLES = ["System Manager", "HR Manager", "HR User", "Employee"]
SETTINGS = {"mute_emails": 1, "allow_tests": True}  # site_config.json
# Frappe v15 reads server_script_enabled from common_site_config.json only (utils/safe_exec.py), so the site config does not enable it.
COMMON_SETTINGS = {"server_script_enabled": True}
WORKFLOW_APPS = [("one_fm", "one_fm.setup.workflow"), ("frappe_agile", "frappe_agile.setup.workflow")]
YEAR = datetime.date.today().year

# (doctype, name, other fields). The Company step runs first: Department and Employee point at it.
MASTER_DATA = (
    [("Gender", g, {}) for g in ("Male", "Female")]
    + [("Salutation", s, {}) for s in ("Mr", "Ms", "Mrs")]
    + [("Employment Type", "Full-time", {}), ("Designation", "Staff", {}), ("Branch", "Kuwait HQ", {}),
       ("Fiscal Year", str(YEAR), {"year_start_date": f"{YEAR}-01-01", "year_end_date": f"{YEAR}-12-31"}),
       ("Holiday List", f"Sandbox Holidays {YEAR}", {"from_date": f"{YEAR}-01-01", "to_date": f"{YEAR}-12-31"}),
       ("Department", f"Operations - {ABBR}", {"department_name": "Operations", "department_code": "OPS", "company": COMPANY})]
)
DEPARTMENT = f"Operations - {ABBR}"
# The field that holds each doctype's name; any other doctype is named through `name`.
NAME_FIELD = {"Fiscal Year": "year", "Holiday List": "holiday_list_name", "Role": "role_name", "Gender": "gender", "Salutation": "salutation",
              "Employment Type": "employee_type_name", "Designation": "designation_name", "Branch": "branch"}


def _ensure(frappe, doctype, name, fields=None):
    """Insert the document unless it exists. Returns 1 if created, else 0."""
    if frappe.db.exists(doctype, name):
        return 0
    doc = {"doctype": doctype, **(fields or {})}
    doc.setdefault(NAME_FIELD.get(doctype, "name"), name)
    frappe.get_doc(doc).insert(ignore_permissions=True)
    return 1


def _collect_workflows(frappe):
    """The workflow dicts each app's create_workflows() would create, without creating any: its create_workflow is swapped for a recorder."""
    found, installed = [], frappe.get_installed_apps()
    for app, module_name in WORKFLOW_APPS:
        if app not in installed:
            continue
        module = __import__(module_name, fromlist=["create_workflows"])
        original, module.create_workflow = module.create_workflow, found.append
        try:
            module.create_workflows()
        finally:
            module.create_workflow = original
    return [w for w in found if isinstance(w, dict) and w.get("workflow_name")]


def step_warehouse_type(frappe):
    return _ensure(frappe, "Warehouse Type", "Transit")  # Company creation fails without it (see one_fm's after_install)


def step_company(frappe):
    if frappe.db.exists("Company", COMPANY):
        return 0
    frappe.flags.ignore_chart_of_accounts = True  # skips default accounts/warehouses, which hit a known one_fm Warehouse bug
    frappe.get_doc({"doctype": "Company", "company_name": COMPANY, "abbr": ABBR, "default_currency": "KWD", "country": "Kuwait"}
                   ).insert(ignore_permissions=True)
    frappe.db.set_default("company", COMPANY)
    return 1


def _custom_fields(frappe):
    """(doctype, field dict) for every custom field one_fm defines; none if one_fm is not installed."""
    if "one_fm" not in frappe.get_installed_apps():
        return []
    from one_fm.setup.custom_field import get_custom_fields

    return [(dt, f) for dt, fs in get_custom_fields().items() for f in (fs if isinstance(fs, list) else [fs])]


def _has_custom_field(frappe, dt, field):
    return frappe.db.exists("Custom Field", {"dt": dt, "fieldname": field["fieldname"]})


def step_custom_fields(frappe):
    """one_fm creates its custom fields in one batch at install, and a conflict part-way through skips the rest: 101 of the 125 Employee
    fields were missing on a baked site (Employee.project among them), so seeding a Project failed with "Unknown column 'project'" from
    one_fm's own Project hook. Each missing field is created on its own, from one_fm's own definitions."""
    made, errors = 0, []
    for dt, field in _custom_fields(frappe):
        if _has_custom_field(frappe, dt, field):
            continue
        try:
            doc = frappe.get_doc({**field, "doctype": "Custom Field", "dt": dt})
            doc.flags.ignore_validate = True
            doc.insert(ignore_permissions=True)
            frappe.db.commit()  # one field at a time: a failure must not undo the ones before it
            made += 1
        except Exception as exc:  # noqa: BLE001 - reported with the field name below
            frappe.db.rollback()
            errors.append(f"{dt}.{field['fieldname']}: {type(exc).__name__}: {str(exc)[:120]}")
    if errors:
        raise RuntimeError(f"{len(errors)} custom fields could not be created: " + "; ".join(errors[:10]))
    return made


def step_master_data(frappe):
    return sum(_ensure(frappe, d, n, f) for d, n, f in MASTER_DATA)


def step_workflows(frappe):
    """Roles and email templates first, then the apps' own create_workflows(); then every workflow is checked and a missing one is
    re-inserted directly, so the real error is raised instead of being logged and lost."""
    workflows = _collect_workflows(frappe)
    roles = {r for w in workflows for r in [s.get("allow_edit") for s in w["states"]] + [t.get("allowed") for t in w["transitions"]] if r}
    templates = {s["next_action_email_template"] for w in workflows for s in w["states"] if s.get("next_action_email_template")}
    made = sum(_ensure(frappe, "Role", r, {"desk_access": 1}) for r in sorted(roles))
    made += sum(_ensure(frappe, "Email Template", t, {"subject": t, "response": "<p>Sandbox placeholder.</p>"}) for t in sorted(templates))
    before = {w["workflow_name"] for w in workflows if frappe.db.exists("Workflow", w["workflow_name"])}
    installed = frappe.get_installed_apps()
    for app, module_name in WORKFLOW_APPS:
        if app in installed:
            __import__(module_name, fromlist=["create_workflows"]).create_workflows()
    errors = []
    for w in workflows:
        if not frappe.db.exists("Workflow", w["workflow_name"]):
            try:
                frappe.get_doc(w).insert(ignore_permissions=True)
            except Exception as exc:  # noqa: BLE001 - reported with the workflow name below
                errors.append(f"{w['workflow_name']}: {type(exc).__name__}: {str(exc)[:200]}")
    if errors:
        raise RuntimeError(f"{len(errors)} of {len(workflows)} workflows could not be created: " + "; ".join(errors))
    return made + len({w["workflow_name"] for w in workflows} - before)


def step_settings(frappe):
    changed = 0
    for key, value in SETTINGS.items():
        if frappe.conf.get(key) != value:
            frappe.installer.update_site_config(key, value, validate=False)
            changed += 1
    for key, value in COMMON_SETTINGS.items():
        if frappe.get_common_site_config().get(key) != value:
            frappe.installer.update_site_config(key, value, validate=False,
                                                site_config_path=os.path.join(frappe.local.sites_path, "common_site_config.json"))
            changed += 1
    return changed


def step_test_user_and_employee(frappe):
    made = sum(_ensure(frappe, "Role", r, {"desk_access": 1}) for r in TEST_ROLES)
    if not frappe.db.exists("User", TEST_EMAIL):
        frappe.get_doc({"doctype": "User", "email": TEST_EMAIL, "first_name": "Baseline", "last_name": "Tester", "enabled": 1,
                        "send_welcome_email": 0, "user_type": "System User", "new_password": TEST_PASSWORD,
                        "roles": [{"role": r} for r in TEST_ROLES]}).insert(ignore_permissions=True)
        made += 1
    if not frappe.db.exists("Employee", {"user_id": TEST_EMAIL}):
        # Inserted as a row, not through the controller: one_fm's Employee hooks read fields such as one_fm_fourth_name_in_arabic that
        # exist only in production's database (the Custom Field fixtures are commented out in hooks.py), so insert() raises AttributeError.
        employee = frappe.get_doc({"doctype": "Employee", "naming_series": "HR-EMP-", "first_name": "Baseline", "last_name": "Tester",
                                   "gender": "Male", "salutation": "Mr", "date_of_birth": "1990-01-01",
                                   "date_of_joining": f"{YEAR - 1}-01-01", "status": "Active", "company": COMPANY,
                                   "department": DEPARTMENT, "designation": "Staff", "branch": "Kuwait HQ",
                                   "employment_type": "Full-time", "user_id": TEST_EMAIL})
        # On a baked site 9 Employee fields (custom_civil_id_assurance_level, ...) had no database column, so any Employee insert
        # failed with "Unknown column". updatedb adds the missing columns and does nothing when there are none.
        frappe.db.updatedb("Employee")
        employee.set_new_name()
        employee.db_insert()
        made += 1
    # After the Employee exists: on a baked site the Employee role was dropped from a user that had no Employee, and stays once it does.
    absent = [r for r in TEST_ROLES if not frappe.db.exists("Has Role", {"parent": TEST_EMAIL, "role": r})]
    if absent:
        frappe.get_doc("User", TEST_EMAIL).add_roles(*absent)
        made += 1
    return made


def _processa_baseline(frappe):
    """Processa's own sandbox baseline module (names, ensure, missing, revalidation_result), or None when processa is not installed."""
    if "processa" not in frappe.get_installed_apps():
        return None
    from processa.agents_sandbox import baseline

    return baseline


def step_processa_baseline(frappe):
    """WI-005137: a test Process, a switched-off AI Model and an AI Agent Configuration, made by Processa's own module (it knows its
    DocTypes' required fields). A refusal by a controller fails this step with the rule named; nothing is worked around. The agent is
    left in Draft, so saving it does not run the credential check that would park it in Needs Attention; the result is printed."""
    baseline = _processa_baseline(frappe)
    if baseline is None:
        return 0
    made = baseline.ensure(owner=TEST_EMAIL)
    print("BASELINE_NOTE agent credential check: " + json.dumps(baseline.revalidation_result()))
    return made


STEPS = [("warehouse_type", step_warehouse_type), ("company", step_company), ("custom_fields", step_custom_fields),
         ("master_data", step_master_data),
         ("workflows", step_workflows), ("settings", step_settings), ("test_user_and_employee", step_test_user_and_employee),
         ("processa_baseline", step_processa_baseline)]


def verify(frappe):
    """Everything the baseline makes, as a list of what is missing."""
    missing = [f"{d} {n}" for d, n, _ in MASTER_DATA if not frappe.db.exists(d, n)]
    missing += [] if frappe.db.exists("Company", COMPANY) else [f"Company {COMPANY}"]
    missing += [f"setting {k}" for k, v in SETTINGS.items() if frappe.conf.get(k) != v]
    missing += [f"common setting {k}" for k, v in COMMON_SETTINGS.items() if frappe.get_common_site_config().get(k) != v]
    absent = [f"{dt}.{f['fieldname']}" for dt, f in _custom_fields(frappe) if not _has_custom_field(frappe, dt, f)]
    missing += [f"{len(absent)} one_fm custom fields (first: {', '.join(absent[:3])})"] if absent else []
    missing += [] if frappe.db.exists("User", TEST_EMAIL) else [f"User {TEST_EMAIL}"]
    missing += [] if frappe.db.exists("Employee", {"user_id": TEST_EMAIL}) else ["Employee for the test user"]
    baseline = _processa_baseline(frappe)
    missing += baseline.missing() if baseline else []
    missing += [f"Workflow {w['workflow_name']}" for w in _collect_workflows(frappe) if not frappe.db.exists("Workflow", w["workflow_name"])]
    return missing


def apply(frappe):
    """Run every step; returns ({step: created count}, [(step, error)]). A failed step is rolled back and the rest still run."""
    created, failures = {}, []
    for name, step in STEPS:
        try:
            created[name] = step(frappe)
            frappe.db.commit()
        except Exception as exc:  # noqa: BLE001 - every failure is reported by step name
            with contextlib.suppress(Exception):
                frappe.db.rollback()
            failures.append((name, f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"))
    return created, failures


def run(frappe, argv):
    """The exit code for the mode in argv; reports on stdout (one BASELINE_JSON line) and stderr (one line per problem)."""
    if "--verify" in argv:
        missing = verify(frappe)
        for item in missing:
            print(f"BASELINE_MISSING {item}", file=sys.stderr)
        print("BASELINE_JSON=" + json.dumps({"verified": not missing, "missing": missing}))
        return 1 if missing else 0
    created, failures = apply(frappe)
    if "--expect-no-changes" in argv:
        failures += [(n, f"created {c} on a second run: not idempotent") for n, c in created.items() if c]
    for name, error in failures:
        print(f"BASELINE_STEP_FAILED {name}: {error}", file=sys.stderr)
    print("BASELINE_JSON=" + json.dumps({"created": created, "failed": [n for n, _ in failures]}))
    return 1 if failures else 0


def main(argv):
    import frappe  # only importable inside the bench virtualenv
    import frappe.installer  # not loaded by `import frappe`; step_settings uses update_site_config

    frappe.init(site=SITE, sites_path=".")
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        return run(frappe, argv)
    finally:
        frappe.destroy()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
