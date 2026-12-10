# agent-sandbox

A disposable Cloud Run sandbox for the "Dev Agent" feature in `processa`
(Processa). It **is** the coding agent: given a work order, a model, a live
API key, and a GitHub token — all supplied fresh in the request that
dispatches it — it checks out the target app's branch, runs its own bounded
read/write/test tool-calling loop against that model, and, on a passing
test run, opens the pull request itself, directly against GitHub. It carries
no system prompt, model choice, or credential of its own; everything arrives
per-dispatch from Processa's `dev_agent_sandbox_ops` connector.

This document is the full runbook: GitHub PAT → local bake → Cloud Run
deploy → IAM wiring → Processa Settings, in the order you actually run them.

Forked from `~/Desktop/onefm-ai-agent`'s infrastructure pattern (same
single-container bench-in-a-box mechanism, same build/deploy scripting
style) — but a completely separate project: separate service, separate
Artifact Registry repo, separate secrets, separate GCP service account.
Nothing here reads or writes anything belonging to `onefm-ai-agent`.

## How a dispatch actually works

1. Processa's `dispatch_to_sandbox` connector resolves `agent_config`
   (`system_prompt`, `model`, a live `api_key` — from the "Dev Agent" AI
   Agent Configuration and its linked AI Provider) and `github_token` (from
   Processa Settings), and POSTs all of it, plus `target_app` / `git_branch`
   / `work_item_description`, to `/run`.
2. `/run` validates the payload, returns `202` immediately, and does the
   actual work in a background thread:
   - `git fetch` + checkout the target branch, `bench migrate`.
   - Run the coding loop (`_run_coding_loop` in `dev_agent_server.py`): a
     bounded (30-turn) tool-calling loop against the given model, with four
     tools scoped to the checked-out working tree — `read_file`,
     `write_file`, `list_files`, `run_tests`. The model decides what to
     read, what to change, and when to test; nothing here plans on its
     behalf.
   - A final, mandatory `bench run-tests` pass — independent of whatever the
     loop did internally — is what actually decides pass/fail.
   - On a pass with real changes, `_open_pr` commits every changed file via
     GitHub's Contents API and opens a PR directly (see "Two GitHub tokens"
     below) — no push credentials or local git state needed for this part.
3. The sandbox POSTs an HMAC-signed callback back to Processa with the
   outcome (`tests_passed` / `tests_failed` / `tests_passed_no_changes`),
   the agent's own final report, and `pr_url` on success.

The sandbox never plans a change in advance and never sees the "shape" of a
work order beyond its own text — every decision (what to read, what to
write, when it's done) is the model's, made live, inside the loop.

## Two GitHub tokens — don't confuse them

- **`dev-agent-github-token`** (Secret Manager, wired at deploy time,
  injected as `GITHUB_TOKEN`) — used to clone the private `ONE-F-M` repos
  when the image is baked, and by the running container's own `git fetch`
  against those same repos on each dispatch. Needs **read-only** access.
- **`github_token`** (sent fresh in every dispatch payload, from `Processa
  Settings.github_token`) — used only by `_open_pr` to commit files and open
  a pull request via the GitHub REST API. Needs **read + write** (`repo`
  scope, or fine-grained Contents + Pull requests).

These are deliberately separate credentials with separate scopes — the
build/runtime clone identity should never be able to open a PR, and vice
versa.

## 0. Prerequisites

- `gcloud` CLI installed and authenticated:
  ```bash
  gcloud auth login
  ```
  ```bash
  gcloud config set project <PROJECT_ID>
  ```
  If `gcloud` isn't installed yet:
  ```bash
  brew install --cask google-cloud-sdk
  ```
- Docker installed and running locally (used for the bake — never for the actual deploy target, which is Cloud Run).
- A GCP project already hosting `onefm-agent`/`onefm-agent-v2` (or any project) — same project is fine, since every resource below uses names that never collide with those services.

## 1. Create a dedicated GitHub PAT (clone token)

Don't reuse `onefm-ai-agent`'s token or any personal PAT used elsewhere — a
compromised sandbox should only ever expose what it strictly needs.

1. GitHub → **Settings → Developer settings → Fine-grained tokens → Generate new token**.
2. **Resource owner**: `ONE-F-M`.
3. **Repository access**: select only the private repos the 02a-02d clone stages
   actually clone: `one_fm`, `onefm_sso`, `one_fm_password_management` (repo name
   `password_management`), `processa`, `onefm_mcp`, `frappe_agile`, `one_lms`,
   `mobile_app_ionic`.
4. **Permissions → Repository permissions → Contents: Read-only.** Nothing else. This
   token only ever clones/fetches — it is never the one used to open a PR (see
   "Two GitHub tokens" above; that's a separate credential, configured in
   Processa Settings, not here).
5. Copy the token now — GitHub won't show it again. Don't paste it into any chat or commit it anywhere.

## 2. Local `.env` for the bake

```bash
cd ~/Desktop/agent-sandbox && cp .env.example .env
```
Open `.env` and set `GITHUB_TOKEN=` to the PAT from step 1. This copy is only
ever used locally to clone the private repos during the bake — it's separate
from the copy that ends up in Secret Manager in step 3. **Never commit this
file** — it's already in `.gitignore`.

## 3. Create the two Secret Manager secrets

```bash
gcloud secrets create dev-agent-github-token --data-file=- --project=<PROJECT_ID>
```
Paste the same PAT, then **Ctrl+D** (not Enter — this ends input without a trailing newline).

```bash
openssl rand -hex 32 | gcloud secrets create dev-agent-callback-secret --data-file=- --project=<PROJECT_ID>
```

If either command says the secret already exists (e.g. from a prior attempt), use `versions add` instead of `create` — you can't `create` a secret name twice, but you can always add a new version to update its value:
```bash
gcloud secrets versions add dev-agent-github-token --data-file=- --project=<PROJECT_ID>
```

**Note on `openssl rand -hex 32`:** it prints a trailing newline, which gets
stored as part of the secret's bytes if you pipe it straight in. Both sides
of the HMAC check (`dev_agent_server.py` and `dev_agent_callback.py` in
Processa) `.strip()` defensively, so this is no longer a live footgun — but
if you ever need to update the value from a shell one-liner, strip it
yourself to be safe: `printf '%s' "$SECRET" | gcloud secrets versions add ...`.

## 4. Grant the Cloud Run runtime identity access to both secrets

```bash
gcloud projects describe <PROJECT_ID> --format='value(projectNumber)'
```

```bash
gcloud secrets add-iam-policy-binding dev-agent-github-token --member="serviceAccount:<PROJECT_NUMBER>-compute@developer.gserviceaccount.com" --role="roles/secretmanager.secretAccessor" --project=<PROJECT_ID>
```
```bash
gcloud secrets add-iam-policy-binding dev-agent-callback-secret --member="serviceAccount:<PROJECT_NUMBER>-compute@developer.gserviceaccount.com" --role="roles/secretmanager.secretAccessor" --project=<PROJECT_ID>
```

## 5. Bake the image

```bash
cd ~/Desktop/agent-sandbox && ENV=production ./bake_image.sh
```

Expect 40–75 minutes on a clean run (Docker layer caching makes every rebake
after the first noticeably faster, as long as only late layers like
`dev_agent_server.py`/`entrypoint.sh` changed) — this clones and pins all 18
apps, installs dependencies, and boots a throwaway site to prove the whole
thing works before committing the image. The build is split into six
separate Docker layers (`01_init_bench.sh` → `02a_clone_public_apps.sh` →
`02b_clone_onefm_apps_1.sh` → `02c_clone_onefm_apps_2.sh` →
`02d_clone_lms_and_mobile.sh` → `03_install_requirements.sh`) — the four
clone stages specifically so a dropped connection while pushing the built
image only costs re-uploading whichever one stage's layer failed, not a
single ~6.4GB all-apps layer starting over from zero.

Use `ENV=beta` instead everywhere in this doc for a beta deploy — see
"Beta vs. production" below.

Once it succeeds, it prints:
```
Golden Image created: dev-agent-sandbox:baked-production
Deploy with: python3 deploy.py --env production --use-baked
```

## 6. Deploy to Cloud Run

```bash
cd ~/Desktop/agent-sandbox && python3 deploy.py --env production --project <PROJECT_ID> --use-baked
```

This pushes the baked image to Artifact Registry and runs `gcloud run deploy
dev-agent-sandbox` — the single command that both creates the service (first
run) and updates it (every run after). No prior "create the service" step in
the Console is needed; this command is what brings it into existence. It's
deployed **without** `--allow-unauthenticated`, so Cloud Run's own IAM layer
gates every call — nothing reaches `/run` without a valid identity token.

It also deploys with `--min-instances=1` — one instance is kept warm at all
times (a small standing cost), rather than scaling to zero. This is required,
not optional: `/run` returns `202` immediately and keeps doing the actual
work (checkout/migrate/coding-loop/run-tests, often 10+ minutes) in a
background thread Cloud Run can't see. With `min-instances=0` the autoscaler
reclaims the "idle" instance mid-job — this is exactly what killed an early
real run (dispatched, then the instance was torn down ~15 minutes later,
every subsequent `/status` check 404'ing against a fresh cold instance with
no memory of the job). See the comment above `CLOUD_RUN_MIN_INST` in
`deploy.py` for the full trace. If you ever redeploy an older revision or
hand-edit the Cloud Run service outside this script, make sure
min-instances stays at 1.

Note the printed **Service URL** — you'll need it in step 10.

To deploy without sending traffic to the new revision (`--no-traffic --tag candidate`), to pin the hosts
the sandbox may call back (`--callback-host`), or to roll back, see "Shipping a change" below.

## 7. Create the service account the connector authenticates as

This is a separate, non-human identity from your own GCP login and from the
service's own runtime identity — code running unattended (Processa's
background job) needs something to authenticate *as*.

```bash
gcloud iam service-accounts create dev-agent-caller --project=<PROJECT_ID> --display-name="Dev Agent connector caller"
```

## 8. Grant it permission to invoke the sandbox

```bash
gcloud run services add-iam-policy-binding dev-agent-sandbox --region=us-central1 --project=<PROJECT_ID> --member="serviceAccount:dev-agent-caller@<PROJECT_ID>.iam.gserviceaccount.com" --role="roles/run.invoker"
```

(Optional, for your own manual testing via the Console's TESTING tab or `curl`:)
```bash
gcloud run services add-iam-policy-binding dev-agent-sandbox --region=us-central1 --project=<PROJECT_ID> --member="user:<your-gcp-email>" --role="roles/run.invoker"
```

## 9. Download the service account's key

A real credential — never commit it, and keep it outside any git-tracked folder.

```bash
gcloud iam service-accounts keys create ~/dev-agent-caller-key.json --iam-account=dev-agent-caller@<PROJECT_ID>.iam.gserviceaccount.com
```

## 10. Point the bench at the key and the sandbox

```bash
bench --site <your-site> set-config dev_agent_gcp_service_account_key_path ~/dev-agent-caller-key.json
```

Then, in the desk UI, open **Processa Settings**:

- **Dev Agent Sandbox → Sandbox URL**: the Service URL printed in step 6 (e.g. `https://dev-agent-sandbox-<hash>.<region>.run.app`)
- **Dev Agent Sandbox → Callback Secret**: run this and paste the output:
  ```bash
  gcloud secrets versions access latest --secret=dev-agent-callback-secret --project=<PROJECT_ID>
  ```
  Must be the *exact* value from Secret Manager — the sandbox signs callbacks with this same secret, and a mismatch means every callback gets silently rejected.
- **GitHub Integration → GitHub Access Token**: a *separate* PAT with `repo`
  (read + write) scope — this is the one `_open_pr` uses to actually commit
  files and open the PR. Sent fresh with every dispatch; the sandbox never
  stores it. This field is hidden by default behind the **Connect to
  Production** checkbox on Processa Settings — check that first if you don't
  see the GitHub Integration section (note: that checkbox also gates whether
  process-map changes require an Active Production Process Implementation —
  know what else you're turning on before you flip it).
- The "Dev Agent" **AI Agent Configuration**'s `ai_model` field decides which
  model the coding loop runs — the credential for it is resolved
  automatically from that model's linked **AI Provider**, the same
  credential store every other in-Processa agent already uses. Nothing
  sandbox-specific to configure here beyond picking the right model.

## 11. Verify

Console → **Cloud Run → dev-agent-sandbox → TESTING** → send `GET /health` →
expect `{"status": "ok"}`.

## 12. (Local testing only) Expose Processa for the callback

The sandbox's callback needs an `https://` URL reachable from Google's
network — not `localhost`. For local dev testing:

```bash
ngrok http <webserver_port>
```
(check `common_site_config.json`'s `webserver_port` — do not assume 8000/80 without checking)

```bash
bench --site <your-site> set-maintenance-mode off
```
```bash
bench --site <your-site> set-config host_name https://<your-ngrok-subdomain>.ngrok-free.dev
```

`host_name` is what `frappe.utils.get_url()` resolves against outside of a
live web request (i.e. from a background job) — without it, the callback URL
the connector builds won't point anywhere reachable. Note ngrok's free tier
issues a new random subdomain every time it restarts — update `host_name`
again whenever that happens, or the callback will silently fail to reach you.

While you test through ngrok, deploy the sandbox without `--callback-host`. A pinned service rejects the
ngrok hostname, and every `run_tests` and `open_pull_request` then fails to report back.

## Beta vs. production

Every step above has a beta equivalent — swap `production` for `beta` and the
`-production` names for `-beta` ones (`dev-agent-github-token-beta`,
`dev-agent-callback-secret-beta`, `dev-agent-sandbox-beta`,
`dev-agent-sandbox:baked-beta`). They're fully independent: separate image
tag, separate secrets, separate service — a beta deploy can never overwrite
production or vice versa. `deploy.py` and `bake_image.sh` both default to
`beta` specifically as a guard against an accidental production push, so
production always has to be requested explicitly with `--env production` /
`ENV=production`.

### Trying a beta copy against a staging site

Everything below uses the `-beta` names, so production's service, Job, secrets and image are never touched.

1. **Secrets.** The GitHub token is the same PAT, copied without printing it. The callback secret is a new random value,
   so beta and production never share a signing key:
   ```bash
   gcloud secrets versions access latest --secret=dev-agent-github-token --project=<PROJECT_ID> | gcloud secrets create dev-agent-github-token-beta --data-file=- --project=<PROJECT_ID>
   printf '%s' "$(openssl rand -hex 32)" | gcloud secrets create dev-agent-callback-secret-beta --data-file=- --project=<PROJECT_ID>
   ```
2. **Let Cloud Run read them** (step 4, with the `-beta` secret names).
3. **Bake and deploy.** Pin the hosts to the staging Processa only:
   ```bash
   ENV=beta ./bake_image.sh
   python3 deploy.py --env beta --project <PROJECT_ID> --use-baked --callback-host <staging-host>
   python3 deploy.py --env beta --project <PROJECT_ID> --use-baked --job --processa-host <staging-host>
   ```
   Leave `--callback-host` off while you test through ngrok (see "Callback host pin").
4. **Grant the caller account** `roles/run.invoker` on `dev-agent-sandbox-beta` and `roles/run.developer` on
   `dev-agent-sandbox-job-beta` (the same two roles production's service and Job grant it).
5. **Point the staging site at it**, never production's. Set the beta Sandbox URL and the beta callback secret
   (`gcloud secrets versions access latest --secret=dev-agent-callback-secret-beta --project=<PROJECT_ID>`) in Processa
   Settings. Only the callback secret has to match in Processa: the GitHub token lives only in Secret Manager, and the Job
   holds no secret at all.

The beta service keeps one warm instance (`--min-instances=1`), a small standing cost. Delete it when the test is over:
`gcloud run services delete dev-agent-sandbox-beta --region=us-central1 --project=<PROJECT_ID>`.

## Browser testing in the image

The image carries what a Testing Agent needs to serve the Desk to a browser, record video and upload it.
The layers sit after the clone and requirements layers, so changing them never re-clones the apps.

| What | Detail |
|---|---|
| Playwright | `@playwright/test`, exact version `PLAYWRIGHT_VERSION` in `Dockerfile.frappe_runtime`, installed globally and outside every app checkout, so no app's `package.json` is touched |
| Chromium | installed by that same Playwright CLI into `/opt/pw-browsers`, readable by `frappe`. Launch it with `--no-sandbox --disable-dev-shm-usage` |
| GitHub CLI | from GitHub's apt repo. The build fails if `gh` is older than 2.103 |
| Fonts | `fonts-noto-core` and `fonts-noto-ui-core` (Noto Naskh, Kufi and Sans Arabic) |
| Desk assets | `bench build --apps "${DESK_BUILD_APPS}"`, set by the `DESK_BUILD_APPS` build ARG. Helpdesk is deliberately not built (its build breaks, see `03_install_requirements.sh`) |

`DESK_BUILD_APPS` is `frappe,erpnext,hrms,processa,one_fm`. To upgrade Playwright, change `PLAYWRIGHT_VERSION`; the Chromium build comes from the
same CLI, so the two cannot drift apart.

**Checks.** `browser_smoke/verify_browser_env.sh` runs during the build and fails it if `gh`, the pinned Playwright, the
Noto Arabic font families (via `fc-list`) or a Chromium launch is wrong. A full bake then runs `browser_smoke/run_smoke.sh`
(stage 3b): it serves the `sandbox` site with `bench serve`, opens `/login`, checks the login form is visible, and records a
WebM to `/home/frappe/pw-output/video`. Traces are never recorded. To re-run the build checks on a baked image:
```bash
docker run --rm --platform linux/amd64 --entrypoint bash -u frappe dev-agent-sandbox:baked-beta -c "npx playwright --version && gh --version && /opt/playwright-smoke/verify_browser_env.sh"
```

All of this needs a **full bake**. The code-only rebake copies only `dev_agent_server.py`, `session_agent.py` and
`entrypoint.sh`, so it neither rebuilds assets nor changes the browser tools.

## Shipping a change (rebake, test, go live, roll back)

Which rebake a change needs:

| What changed | What to run |
|---|---|
| `dev_agent_server.py`, `session_agent.py`, `entrypoint.sh` | the code-only rebake below (about a minute) |
| apps, dependencies, `Dockerfile.frappe_runtime`, the clone scripts | a full bake (step 5) |
| only `deploy.py` options, such as the callback host | no bake, deploy again |

Nothing in the running container watches these files, so a change takes effect only after a rebake and a deploy.
The bake copies the files from your working directory: check `git status` first so nothing stray goes into the image.

### 1. Rebake the code into the existing image

```bash
cd ~/Desktop/agent-sandbox && ENV=production CODE_ONLY=1 ./bake_image.sh
```

This needs the baked image on this machine (`docker image inspect dev-agent-sandbox:baked-production`).
If it is missing, run the full bake from step 5 first. `CODE_ONLY=1` copies `dev_agent_server.py`,
`session_agent.py` and `entrypoint.sh` into that image and commits it, with `GITHUB_TOKEN` cleared from the image environment.

### 2. Deploy it as a revision that gets no traffic

```bash
python3 deploy.py --env production --use-baked --no-traffic --tag candidate
```

Live traffic stays on the current revision. The deploy prints a tagged URL for the new one,
`https://candidate---dev-agent-sandbox-<hash>-uc.a.run.app`. `--no-traffic` needs `--tag`.
Leave `--callback-host` off while you test through ngrok (see "Callback host pin" below).

### 3. Test the candidate

Check it is healthy with your own gcloud login (this needs the Cloud Run Invoker role on your account):

```bash
curl -s -H "Authorization: Bearer $(gcloud auth print-identity-token)" https://<tagged-url>/health
```

The Console works too: Cloud Run, dev-agent-sandbox, TESTING, `GET /health`. Expect `{"status": "ok"}`.

Processa authenticates differently. It mints a token for the caller service account, with an audience, and uses one setting,
**Agent Sandbox URL**, both as the address it calls and as that audience. Cloud Run accepts the token only when the audience
is the **service** URL and answers 401 when it is the tagged URL, so you cannot put the tagged URL in that setting.
To test with a real Work Item, send the service's traffic to the candidate.
Do this only when nothing else uses the sandbox, because everything on the service URL then runs on the candidate:

```bash
gcloud run services update-traffic dev-agent-sandbox --region us-central1 --project ai-agents-10 --to-tags candidate=100
```

Confirm which revision holds the traffic:

```bash
gcloud run services describe dev-agent-sandbox --region us-central1 --project ai-agents-10 --format="value(status.traffic)"
```

Keep `bench start` and the ngrok tunnel running during the test: the sandbox posts its results back through ngrok (step 12).

### 4. Go live

Deploy again with the callback host pin and without `--no-traffic`. No new bake is needed:
it reuses the same baked image and only changes the environment variable.

```bash
python3 deploy.py --env production --use-baked --callback-host one-fm.com,staging.one-fm.com,business-analyst.one-fm.com
```

### 5. Roll back

```bash
gcloud run revisions list --service dev-agent-sandbox --region us-central1 --project ai-agents-10
```

```bash
gcloud run services update-traffic dev-agent-sandbox --region us-central1 --project ai-agents-10 --to-revisions=<previous-revision>=100
```

### Callback host pin

`--callback-host` sets `ALLOWED_CALLBACK_HOST` on the service. The sandbox then refuses a `callback_url`
that is not `https` or whose hostname is not exactly one of the pinned hosts, so the results of a run
(test output and the pull request link) can only be sent to your own Processa benches.

- Give the hostname only, with no `https://` and no path. Several hosts go in one comma-separated list, as in step 4.
- It must match what Processa sends. Processa builds the callback address from the site's `host_name`, forced to `https`.
  A host that only ends with a pinned host (for example `evil-one-fm.com`) is refused.
- Without the flag the sandbox accepts any `https` callback and the deploy prints a warning.
- The pin is set per revision, so a candidate deployed without it stays unpinned until you deploy again with it.
- `deploy.py` passes the variables to `gcloud` with the `^@^` delimiter so the commas in a list survive.
- All the Processa benches that share one service must hold the same callback signing secret
  (`dev-agent-callback-secret`) and a key for the caller service account that has the Invoker role.

### Session Job (optional, off by default)

One Cloud Run Job execution per Work Item instead of one request per tool call. It is deployed separately
and an agent uses it only when **Sandbox Use Job** (`sandbox_use_job`) is ticked on its AI Agent Configuration.

**If the box is not ticked, nothing changes.** The agent sends every tool call to the shared Cloud Run service exactly as it
did before the Job existed. The Job, its settings and its IAM grants are not touched. This is the default for every agent.

| | Shared service (default) | Session Job (opt-in) |
|---|---|---|
| Used when | Sandbox Use Job is unticked | Sandbox Use Job is ticked on the agent |
| Unit of work | one HTTP request per tool call | one Job execution per Work Item |
| Deployed with | `deploy.py` | `deploy.py --job --processa-host <host>` |
| Caller needs | `roles/run.invoker` on the service | `roles/run.developer` on the Job (start with overrides, read, cancel) |
| Callback pin | `--callback-host` (comma list) | `--processa-host` (one hostname or a comma list) |

**To enable it:**

1. Deploy the Job, pinned to the Processa hostname the container must call back:

   ```bash
   python3 deploy.py --env production --use-baked --job --processa-host <processa-hostname>
   ```

   `--processa-host` pins `ALLOWED_PROCESSA_HOST`, so the container can call only those Processa hosts. It takes one hostname or a comma
   list (for example `staging.example.com,ba.example.com,prod.example.com`), so one Job can serve several sites. Each site's
   **Sandbox Job Processa URL** says which one a session calls, and the container refuses any host not in the list.
   The Job has its own name per environment, so a Job deployed for testing is never the production one.
2. Grant the caller service account (the one whose key Processa uses) `roles/run.developer` on the Job. Processa starts
   each session with overrides, which needs `run.jobs.runWithOverrides`; `run.invoker` does not include it. The grant is
   per resource, so access to the service does not cover the Job.
3. In Processa Settings, fill the Sandbox Job fields: project, region, job name, **Sandbox Job Processa URL**, and
   **Max Parallel Sessions**.
4. Tick **Sandbox Use Job** on the agents that should use it (the **Sandbox** section of the AI Agent Configuration form,
   or the **Sandbox** block of the agent task dialog in the Process UI). Start with one agent.

**To go back:** untick **Sandbox Use Job** on the agent. The next run uses the shared service again. Sessions already
running finish on the Job.

**It is not an automatic fallback.** If the box is ticked and the Job cannot start or does not answer, the call fails
instead of retrying on the shared service (see the end of "Testing the session Job" for the messages and timeouts).

### Going live on Staging, BA and production

The sites are `staging.one-fm.com`, `business-analyst.one-fm.com` and `one-fm.com`. One service and one Job serve all three.
Replacing a local ngrok deploy with these is the same two commands; the new pin overwrites the ngrok one.

1. Merge the sandbox change, then rebake the code into the existing image:

   ```bash
   cd ~/Desktop/agent-sandbox && ENV=production CODE_ONLY=1 ./bake_image.sh
   ```

2. Redeploy the session Job pinned to all three Processa hosts (a Job has no traffic to shift; the next execution uses it):

   ```bash
   python3 deploy.py --env production --use-baked --job --processa-host one-fm.com,staging.one-fm.com,business-analyst.one-fm.com
   ```

3. Redeploy the shared service pinned to the same three callback hosts, test the tagged URL, then shift traffic to it:

   ```bash
   python3 deploy.py --env production --use-baked --no-traffic --tag candidate --callback-host one-fm.com,staging.one-fm.com,business-analyst.one-fm.com
   ```

4. Grant the caller service account `roles/run.developer` on the Job and `roles/run.invoker` on the service. One grant covers
   every site only when they all use the same caller service account; a site with its own needs its own grant on the Job.
5. On each site in turn, starting with Staging, open Processa Settings and fill the Sandbox Job fields: project, region, job
   name, **Sandbox Job Processa URL** (that site's own `https` address) and **Max Parallel Sessions**. The cap is counted per
   site, so three sites together can exceed one site's cap; Cloud Run quota is shared.
6. Tick **Sandbox Use Job** on the Dev Agent only, run one small Work Item, and check: the session ends `closed`, a pull
   request opens, no session is `lost`, and `gcloud run jobs executions list --job dev-agent-sandbox-job --region us-central1
   --project ai-agents-10` shows nothing still running. Then add one agent at a time. To go back, untick the box.

The hostnames are an exact match. A typo refuses every session from that site.

### Testing the session Job

**1. Locally, with no cloud (about 10 seconds).** With `bench start` running, from the bench's `sites` folder:

```bash
cd ~/Desktop/frappe-bench/sites && ../env/bin/python ~/Desktop/agent-sandbox/dev/local_session_check.py
```

It creates a test session through your local Processa, launches the real `session_agent.py` as a separate process with the
session id and one-time token, and checks nine things: the agent registers, answers commands over HTTP, applies an edit
(committed locally and not yet pushed), searches, numbers the commands, and on close pushes the work and exits.
It uses throwaway git repositories and removes its test records. Only the Cloud Run start is replaced.
It proves the protocol and the code. It does not prove cold starts, IAM, networking or cost.

**2. A real Cloud Run Job, driven from your local Processa through ngrok.**

1. Deploy the Job pinned to your current ngrok hostname (a restart of ngrok changes it, so redeploy then):

```bash
python3 deploy.py --env production --use-baked --job --processa-host <your-ngrok-hostname>
```

2. Grant the caller service account `roles/run.developer` on the Job (see "Session Job" above).
   Check it before the first run with `testIamPermissions` on the Job using the caller's key.
3. In Processa Settings, fill the Sandbox Job fields: project, region, job name (`dev-agent-sandbox-job` for production),
   and **Sandbox Job Processa URL** with the ngrok `https` address.
4. On one agent's AI Agent Configuration, tick **Sandbox Use Job** (the **Sandbox** section of the form, or the **Sandbox**
   block of the agent task dialog in the Process UI), then run a small Work Item.
5. Watch the **Agent Sandbox Session** record: queued, starting, registered, active, closed. Each call is an
   **Agent Sandbox Session Command**, and the whole run is on its **Agent Sandbox Trace**.

Helpers for a local bench (run from `<bench>/sites` with `../env/bin/python`):

- `dev/local_job_test.py status|on|off` shows the state, fills the Sandbox Job fields in Processa Settings and ticks
  **Sandbox Use Job** on one agent (`on [--settings-only] [--agent "Dev Agent"] [--max-parallel 3]`), or unticks every agent (`off`).
  With `--settings-only` no agent is ticked, which is the safe state until the Job is deployed.
- `dev/local_ticks.py [rounds]` runs the scheduler jobs a bench with its scheduler off needs, every 20 seconds, including the
  session reaper. A queued session only starts, and an idle one only closes, while it runs.
- For several Work Items at once, add AI workers, one per terminal, because a local bench has a single one: `bench worker --queue bpmn_ai_agent`.

**Start time.** A session takes 1 to 2.5 minutes from the start request to registering. One measured run (85 seconds)
split as: about 19 seconds for Cloud Run to schedule the execution, about 45 seconds for the container to start (before its
first log line), about 8 seconds for MariaDB, and about 13 seconds for Python to start and register. Cloud Run imports
the image in about a second, so the image pull is not the cause. A session waits up to 180 seconds for its first call while
it starts, so the margin is thin on a slow start.

There is no automatic fallback. With the box unticked (the default) every call is its own request to the shared service.
With it ticked, a Job that cannot start or does not answer makes the call fail ("The sandbox session failed", or "gave no answer in time":
180 seconds while the container starts, 60 once it runs). To go back, untick the box.

## Known gaps

- **Tests need `allow_tests` on the sandboxed site.** Without it, `bench
  run-tests` prints "Testing is disabled for the site!" and exits `0`
  without running anything — every dispatch would silently report
  `tests_passed` regardless of what changed. This is set during site
  creation in `entrypoint.sh`'s `create_and_install_site()` — confirm it's
  still there if you ever touch that function.
- **`erpnext`'s global `before_tests` hook** creates a default Company (and,
  via ERPNext core, default Warehouses) the first time any test suite runs
  on a fresh site — for *any* target app, not just the one being tested.
  If any installed app's own Warehouse customization depends on a field
  that isn't packaged as a fixture, this crashes before a single real test
  runs. Confirmed live via a missing `one_fm` custom field; fix belongs in
  that app's own repo (export the field as a fixture), not here.
- **`mobile_app_ionic` unit tests are scoped to the change and run once.** `yarn test:unit` is plain `vitest`,
  which watches for changes and never exits, so the sandbox runs `yarn test:unit --run --passWithNoTests --changed origin/<base>`.
  Only the tests that import a changed file (and any changed spec) run, so a failing test elsewhere in the repo does not
  decide the result, and a change no test covers passes with "No test files found". Before that, `yarn check --integrity`
  decides whether a `yarn install` is needed, and `yarn.lock` is restored afterwards so the install never reaches the pull request.
- **`processa` Vue tests run with plain Node, for the files a change affects.** A change under `frontend/src/` runs
  `node --test` in `frontend/` on: a changed `*.test.mjs`, the `.test.mjs` beside a changed source file, and any test that names
  the changed file's path. These tests read source text, so they need no installed packages. Only those files run, because the
  whole directory has a test that fails on its own, and a change no test covers still reports "no tests ran".
- **`lms` is installed at its pinned commit, not the branch tip.** `clone_app` normally installs the branch tip and pins
  afterwards. `frappe/lms` `develop` now requires Python 3.14 and this image is 3.11, so that order aborted the clone stage.
  `clone_app_pinned_first` (in `lib_clone_functions.sh`) clones, pins, then installs. If another app's tip stops installing the
  same way, use it for that app too.
- **`run_tests` lints the changed files, and only those.** The tool result has a `lint` section (`passed`, `findings` as
  file, line, rule and message, `not_run` reasons, and a `summary` line). Python files go through `ruff check` with the repo's own
  `pyproject.toml` or `ruff.toml`; `.js`, `.mjs`, `.cjs` and `.vue` files go through the `node_modules/.bin/eslint` of the folder that
  holds their ESLint config. A missing linter, config or `node_modules` gives "Lint: not run" with the reason, and the tests run as before.
  Lint is advisory: the pull request body shows `Lint: passed` or `Lint: failed` under the test result and the PR opens either way.
  There is no coverage step.
- **Retry-on-failure is available but unproven end-to-end.** The coding
  loop's tools let the model call `run_tests`, see a failure, revise a
  file, and retry — all within one dispatch — but every real failure seen
  in testing so far has been a pre-existing, unrelated environment issue
  the model correctly declined to "fix." The fail → revise → pass cycle is
  architecturally sound but hasn't been observed completing for real yet.
