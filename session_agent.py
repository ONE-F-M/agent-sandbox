"""Sandbox session agent.

Runs in a Cloud Run Job container, one per Work Item attempt. It never listens for requests: it
registers with Processa using a one-time token, then polls for numbered commands, carries each one
out on its own checkout of the Work Item's branch, and posts the result signed with the session key.
Processa decides everything; this only holds the workspace.

Environment: SESSION_ID, SESSION_TOKEN, PROCESSA_URL. ALLOWED_PROCESSA_HOST pins the host it may call.
"""

import hashlib
import hmac
import json
import os
import shlex
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import dev_agent_server as srv

API = "/api/method/processa.api.sandbox_session"
POLL_MIN_SECONDS = 0.3
POLL_MAX_SECONDS = 2.0
CHECKPOINT_SECONDS = 300
# The agent idles this long past Processa's idle timeout, so Processa's close command arrives before the agent exits.
IDLE_GRACE_SECONDS = 180
# About 90 seconds of retrying, so a Processa deploy or a dropped tunnel does not end a live session.
CALL_TRIES = 10
CALL_BACKOFF_MAX_SECONDS = 15
# A tunnel that is briefly offline answers 404; 408, 425 and 429 are also worth waiting out. So is 403: on 29 Nov nine live
# sessions got one at the same moment and each exited at once. A real refusal still ends the session, after the same wait.
RETRY_CLIENT_CODES = frozenset({403, 404, 408, 425, 429})
BODY_LOG_CHARS = 200
# The agent polls only between commands, and Processa marks a session lost after 300 seconds of silence. A migration or a frontend build
# can run longer than that (a Processa prepare_site was cut off at 416 s on 30 Nov), so while a command runs a thread tells Processa the
# session is alive this often, well inside the limit.
HEARTBEAT_SECONDS = 60


def _body_start(error):
    """The first characters of an error response, on one line. Never raises: a body that cannot be read is just not shown."""
    try:
        return error.read(BODY_LOG_CHARS).decode("utf-8", "replace").replace("\n", " ").strip()
    except Exception:  # noqa: BLE001 - a log line must not turn a retryable error into a crash
        return "(no body)"


class SessionRefused(Exception):
    """Processa no longer accepts this session: it was closed, lost or never registered."""


MODEL_PROXY_FILE_VAR = "SANDBOX_MODEL_PROXY_FILE"


def clear_model_proxy():
    """Remove the live-model settings file, if any: a session starts and ends on the stub."""
    try:
        os.remove(os.environ.get(MODEL_PROXY_FILE_VAR) or "")
    except OSError:
        pass


class Processa:
    def __init__(self, base_url, session_id):
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.key = ""

    def call(self, endpoint, body, tries=CALL_TRIES):
        raw = json.dumps({"session": self.session_id, "ts": time.time(), **body}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["X-Signature"] = hmac.new(self.key.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        request = urllib.request.Request(f"{self.base_url}{API}.{endpoint}", data=raw, headers=headers, method="POST")
        last = None
        for attempt in range(tries):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    data = json.loads(response.read() or b"{}")
                return data.get("message", data)
            except urllib.error.HTTPError as exc:
                # What Processa answered is the only way to tell a block at the edge from a refused session, so it is logged.
                print(f"[session_agent] {endpoint} answered {exc.code} (try {attempt + 1}): {_body_start(exc)}", flush=True)
                if exc.code < 500 and exc.code not in RETRY_CLIENT_CODES:
                    raise
                last = exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last = exc
            time.sleep(min(0.5 * 2**attempt, CALL_BACKOFF_MAX_SECONDS))
        raise last


class Heartbeat:
    """Tells Processa the session is alive every HEARTBEAT_SECONDS for as long as the with-block runs.

    Best effort and one try per beat: a failed beat is not retried (the next one is a minute away) and never stops the command. The first
    failure is printed, so a Processa without the heartbeat route (it answers 404) shows up in the logs instead of passing unseen."""

    def __init__(self, client):
        self.client = client
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._beat, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stop.set()
        self.thread.join(timeout=2)  # a beat still on the wire is a daemon thread: it never holds the agent up
        return False

    def _beat(self):
        failed = False
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                self.client.call("heartbeat", {}, tries=1)
            except Exception as exc:  # noqa: BLE001 - nothing a beat does may end the command it protects
                if not failed:
                    print(f"[session_agent] heartbeat failed: {exc}", flush=True)
                    failed = True


def check_processa_url(url):
    """The address must be https (http only for a local run) and on one of the pinned hosts when any are set."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and srv.SANDBOX_ENV != "local":
        raise ValueError("PROCESSA_URL must be https")
    pinned = [host.strip() for host in os.environ.get("ALLOWED_PROCESSA_HOST", "").split(",") if host.strip()]
    if pinned and parsed.hostname not in pinned:
        raise ValueError(f"PROCESSA_URL host must be one of {', '.join(pinned)}")


class Session:
    def __init__(self, client, settings):
        self.client = client
        # The Work Item names a GitHub repository; every later step needs the app folder it was cloned into.
        self.target_app = srv.app_dir_name(settings["target_app"])
        self.git_branch = settings["git_branch"]
        self.work_item = settings["work_item"]
        self.agent_name = (settings.get("agent_name") or "Dev Agent").strip() or "Dev Agent"
        self.github_token = settings.get("github_token") or ""
        self.idle_timeout = settings.get("idle_timeout_seconds", 600) + IDLE_GRACE_SECONDS
        self.app_dir = f"{srv.BENCH_DIR}/apps/{self.target_app}"
        self.head_branch = srv._head_branch_for(self.target_app, self.git_branch, "", self.work_item)
        # A session that only looks at pages, such as a manual's screenshots, changes no code and gets no branch.
        self.needs_branch = settings.get("needs_branch", True)
        self.unpushed = False
        self.last_push = time.monotonic()

    def prepare(self):
        """Check the branch out once. Every later command works on this checkout."""
        os.environ["GITHUB_TOKEN"] = self.github_token
        if not self.needs_branch:
            return
        ok, err = srv._checkout_or_create_head_branch(self.target_app, self.git_branch, self.head_branch)
        if not ok:
            raise RuntimeError(err)

    def run(self):
        """Serve commands until the session is closed or has been idle too long. Returns why it stopped."""
        idle_since = time.monotonic()
        delay = POLL_MIN_SECONDS
        while True:
            reply = self.client.call("next_command", {})
            if not reply.get("accepted"):
                raise SessionRefused("Processa refused the poll")
            command = reply.get("command")
            if command is None:
                if time.monotonic() - idle_since > self.idle_timeout:
                    self.checkpoint()
                    return "idle"
                if self.unpushed and time.monotonic() - self.last_push > CHECKPOINT_SECONDS:
                    self.checkpoint()
                time.sleep(delay)
                delay = min(delay * 1.5, POLL_MAX_SECONDS)
                continue
            delay, idle_since = POLL_MIN_SECONDS, time.monotonic()
            with Heartbeat(self.client):
                status, result = self.execute(command)
            self.client.call("post_result", {"seq": command["seq"], "status": status, "result": result})
            # idle counts from when the command finished: a spec run longer than the idle limit (780 s) otherwise
            # ended the session the moment it returned, and Processa lost it with "The container exited."
            idle_since = time.monotonic()
            if command["kind"] == "close":
                return "closed"

    def execute(self, command):
        """(status, result) for one command. An exception becomes an error result, so Processa always gets an answer."""
        timings = srv._Timings()
        try:
            handler = {
                "tool": self._tool, "run_tests": self._run_tests, "finalize": self._finalize, "close": self._close,
                "prepare_site": self._prepare_site, "checkout_pr_head": self._checkout_pr_head,
                "run_specs": self._run_specs, "run_specs_on_base": self._run_specs_on_base, "run_pr_tests": self._run_pr_tests,
                "upload_videos": self._upload_videos, "run_command": self._run_command,
            }[command["kind"]]
            status, result = handler(command, timings)
        except Exception as exc:  # noqa: BLE001 - reported to Processa as the command's result
            status, result = "error", {"error": f"{type(exc).__name__}: {str(exc)[:400]}"}
        return status, {**result, "timings_ms": timings.report()}

    def _model_mode(self, args):
        """live: write the file that points the site's model client at Processa's proxy (url, session, key; readable by this user only).
        stub: remove it. The file exists only while a run asked for a live model."""
        path, mode = os.environ.get(MODEL_PROXY_FILE_VAR, ""), args.get("mode")
        if not path:
            return "error", {"error": "This image has no model proxy file set up."}
        if mode == "stub":
            clear_model_proxy()
            return "ok", {"mode": "stub"}
        if mode != "live":
            return "error", {"error": "mode must be live or stub."}
        settings = {"url": f"{self.client.base_url}{API}.model_step", "session": self.client.session_id, "key": self.client.key}
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(settings, fh)
        return "ok", {"mode": "live"}

    def _tool(self, command, timings):
        args = command["payload"].get("args") or {}
        if command["action"] == "model_mode":  # needs the session key, which the tool functions do not hold
            return self._model_mode(args)
        if command["action"] in srv.SPEC_TOOLS:  # fast spec tools: never touch the checkout, so nothing is committed
            with timings.span("tool"):
                result = srv.SPEC_TOOLS[command["action"]](self.target_app, args)
            return ("error" if result.get("error") else "ok"), result
        with timings.span("tool"):
            result, changed = srv._apply_tool(self.app_dir, self.target_app, command["action"], args)
        if changed:
            with timings.span("git"):
                self._commit(changed, command["action"])
        return ("error" if result.get("error") else "ok"), result

    def _run_tests(self, command, timings):
        with timings.span("git"):
            self.checkpoint()
        if srv._needs_migrate(srv._changed_paths(self.target_app, self.git_branch)):
            with timings.span("migrate"):
                migrated, stdout, stderr = srv._migrate_site()
            if not migrated:
                return "ok", {"status": "failed", "error": stderr, "stdout_tail": stdout}
        with timings.span("tests"):
            passed, stdout, stderr, failing = srv._tests_for_tree(self.target_app, self.git_branch)
        return "ok", {
            "status": srv._tests_status(passed), "test_outcome": srv._test_outcome(passed),
            "stdout_tail": stdout, "stderr_tail": stderr, "failing_tests": failing,
            "commit": srv._head_commit(self.target_app),
        }

    def _run_command(self, command, timings):
        """An allowed command (yarn install) in the checkout. A rewritten yarn.lock is committed, and pushed at the next checkpoint."""
        with timings.span("command"):
            result = srv.run_command(self.target_app, self._args(command))
        if result.get("error"):
            return "error", result
        changed = result.get("changed")
        if changed:
            with timings.span("git"):
                self._commit(changed, "run_command")
        return "ok", {"status": "command_failed" if result["exit_code"] else "command_passed", **result}

    # Slow commands for the Testing Agent: the command is "ok" and the result's own status says how it went,
    # the same shape run_tests uses, so Processa's park/resume handles them like any other slow command.
    def _prepare_site(self, command, timings):
        with timings.span("prepare_site"):
            return "ok", srv.prepare_site(self.target_app, self._args(command))

    def _checkout_pr_head(self, command, timings):
        with timings.span("checkout_pr_head"):
            return "ok", srv.checkout_pr_head(self.target_app, self._args(command))

    def _run_specs(self, command, timings):
        with timings.span("run_specs"):
            return "ok", srv.run_specs(self.target_app, self._args(command))

    def _run_pr_tests(self, command, timings):
        with timings.span("run_pr_tests"):
            return "ok", srv.run_pr_tests(self.target_app, self._args(command))

    def _upload_videos(self, command, timings):
        with timings.span("upload_videos"):
            return "ok", srv.upload_videos(self.target_app, self._args(command))

    def _run_specs_on_base(self, command, timings):
        with timings.span("run_specs_on_base"):
            return "ok", srv.run_specs_on_base(self.target_app, self._args(command))

    @staticmethod
    def _args(command):
        """Processa puts a slow action's arguments under payload["args"]; a bare payload is accepted too."""
        payload = command["payload"]
        return payload.get("args") or payload

    def _finalize(self, command, timings):
        with timings.span("git"):
            self.checkpoint()
        payload = command["payload"]
        run_ctx = {
            "git_branch": self.git_branch, "work_item_description": payload.get("work_item_description", ""),
            "work_item_id": self.work_item, "github_token": self.github_token,
            "correlation_id": self.client.session_id, "agent_name": self.agent_name,
        }
        with timings.span("pr"):
            result = srv._tool_open_pull_request(self.target_app, payload.get("args") or {}, run_ctx)
        body = {"status": srv._tests_status(result["tests_passed"]) if result.get("pr_url") else "tests_failed"}
        if result.get("pr_url"):
            body["pr_url"] = result["pr_url"]
        if result.get("error"):
            body["pr_error"] = result["error"]
        if result.get("failing_tests"):
            body["failing_tests"] = result["failing_tests"]
        # status says whether the PR opened; this says whether the tests passed, as the PR body does.
        if "tests_passed" in result:
            body["tests_passed"] = result["tests_passed"]
            body["test_outcome"] = srv._test_outcome(result["tests_passed"])
        return "ok", body

    def _close(self, command, timings):
        with timings.span("git"):
            self.checkpoint()
        return "ok", {}

    def _commit(self, changed, action):
        """Commit what a command changed on the local branch. It is pushed at the next checkpoint."""
        name, email = srv._git_identity_for(self.agent_name)
        for path in [changed] if isinstance(changed, str) else changed:
            srv._run(f"cd {shlex.quote(self.app_dir)} && git add -- {shlex.quote(path)}")
        committed = srv._run(
            f"cd {shlex.quote(self.app_dir)} && git -c user.email={shlex.quote(email)} -c user.name={shlex.quote(name)} "
            f"commit -q -m {shlex.quote(f'{action} via {self.agent_name}')}"
        )
        if committed.returncode == 0:
            self.unpushed = True

    def checkpoint(self):
        """Push the branch so a lost container can be resumed from it."""
        if not self.unpushed:
            return
        with srv._authed_remote(self.app_dir, self.github_token):
            pushed = srv._run(f"cd {shlex.quote(self.app_dir)} && git push origin {shlex.quote(self.head_branch)}")
        if pushed.returncode != 0:
            raise RuntimeError(f"git push of {self.head_branch} failed: {pushed.stderr[-300:].replace(self.github_token, '***') if self.github_token else pushed.stderr[-300:]}")
        self.unpushed = False
        self.last_push = time.monotonic()


def reported_apps():
    """The apps this sandbox holds, sent to Processa when the session registers. A failure here must never stop a session."""
    try:
        return srv.installed_apps()
    except Exception:  # noqa: BLE001 - the report is a convenience; registering is not
        return []


def main():
    session_id, token, url = (os.environ.get(name, "").strip() for name in ("SESSION_ID", "SESSION_TOKEN", "PROCESSA_URL"))
    if not (session_id and token and url):
        print("[session_agent] SESSION_ID, SESSION_TOKEN and PROCESSA_URL are all required.")
        return 2
    check_processa_url(url)
    client = Processa(url, session_id)
    settings = client.call("register", {"token": token, "apps": reported_apps()})
    if not settings.get("accepted"):
        print("[session_agent] Processa refused the registration.")
        return 1
    client.key = settings["session_key"]
    session = Session(client, settings)
    clear_model_proxy()
    try:
        session.prepare()
        reason = session.run()
    except SessionRefused as exc:
        print(f"[session_agent] {exc}")
        return 1
    finally:
        clear_model_proxy()
    print(f"[session_agent] finished: {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
