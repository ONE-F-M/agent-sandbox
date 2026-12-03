#!/bin/bash
# bake_image.sh
# ==============================================================================
# Forked from onefm-ai-agent's bake_image.sh — same "Golden Image" mechanism,
# minus the ChromaDB/RAG indexing stages (this sandbox has no knowledge base
# of its own; it's config-free — everything comes from Processa per request).
#
# Without this, entrypoint.sh redoes the full site-creation + 15-app-install +
# migrate sequence on EVERY container start, because each Cloud Run instance
# is a fresh, disposable filesystem — there's nothing to persist between
# triggers unless it's baked into the image itself.
#
# 1. Runs the sandbox container locally with full setup (SKIP_SETUP=0).
# 2. Waits for MariaDB, the 'sandbox' site, and dev_agent_server.py to be up.
# 3. Commits the container state (site + DB data included) to:
#    dev-agent-sandbox:baked-<ENV>
#
# ENV selects which environment this bake is for — beta or production —
# matching deploy.py's --env. Defaults to beta so a bare `./bake_image.sh`
# can never accidentally produce something deploy.py would push as
# production. Run `ENV=production ./bake_image.sh` explicitly when that's
# actually intended.
# ==============================================================================

set -e

ENV="${ENV:-beta}"
if [ "$ENV" != "beta" ] && [ "$ENV" != "production" ]; then
    echo "[ERROR] ENV must be 'beta' or 'production', got '$ENV'."
    exit 1
fi

if [ -f .env ]; then
    export $(grep -v '^#' .env | xargs)
else
    echo "Error: .env file not found. Please create one from .env.example."
    exit 1
fi

IMAGE_NAME="dev-agent-sandbox"
BAKED_IMAGE_NAME="dev-agent-sandbox:baked-${ENV}"
CONTAINER_NAME="dev-agent-sandbox-bake-temp-${ENV}"

echo "--- [BAKE] Starting Golden Image creation for '${ENV}' ---"

# Baseline data (WI-005122): master data, workflows (with their roles and email templates), site settings, a test user and employee.
# Run three times on purpose: apply, apply again (must create nothing: proves it is idempotent), verify. Any non-zero exit names the
# failed step on stderr, and the caller fails the bake before committing, so a baseline that is missing something is never saved.
run_baseline() {
    local mode
    for mode in "" "--expect-no-changes" "--verify"; do
        if ! docker exec -u frappe -w /home/frappe/frappe-bench/sites $CONTAINER_NAME \
            /home/frappe/frappe-bench/env/bin/python /home/frappe/baseline_site.py $mode; then
            echo "Error: baseline_site.py ${mode:-apply} failed (step names are above)."
            return 1
        fi
    done
}

# ---------------------------------------------------------------------------
# Fast path: CODE_ONLY=1 — update dev_agent_server.py / entrypoint.sh in an
# existing baked image without re-running MariaDB setup, site creation, or
# bench migrate. Use when ONLY the driver code changed, not the app list.
# ---------------------------------------------------------------------------
if [ "${CODE_ONLY:-0}" = "1" ]; then
    echo "--- [BAKE] CODE_ONLY=1 — fast code-only re-bake ---"

    if ! docker image inspect $BAKED_IMAGE_NAME > /dev/null 2>&1; then
        echo "[ERROR] No existing baked image '$BAKED_IMAGE_NAME' found."
        echo "        Run a full bake first: ENV=${ENV} ./bake_image.sh"
        exit 1
    fi

    # The container boots with SKIP_SETUP=1 (fast: the site already exists) so the baseline can run on it. docker commit would
    # keep that value, so the image's own SKIP_SETUP is read now and put back on commit.
    ORIG_SKIP_SETUP=$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $BAKED_IMAGE_NAME | sed -n 's/^SKIP_SETUP=//p')

    docker rm -f $CONTAINER_NAME > /dev/null 2>&1 || true
    docker create --name $CONTAINER_NAME -e SKIP_SETUP=1 $BAKED_IMAGE_NAME

    echo "  Copying dev_agent_server.py ..."
    docker cp dev_agent_server.py $CONTAINER_NAME:/home/frappe/dev_agent_server.py
    docker cp session_agent.py $CONTAINER_NAME:/home/frappe/session_agent.py
    echo "  Copying baseline_site.py ..."
    docker cp baseline_site.py $CONTAINER_NAME:/home/frappe/baseline_site.py
    echo "  Copying entrypoint.sh ..."
    docker cp entrypoint.sh $CONTAINER_NAME:/entrypoint.sh

    docker start $CONTAINER_NAME
    sleep 2
    docker exec $CONTAINER_NAME bash -c "
        chown frappe:frappe /home/frappe/dev_agent_server.py /home/frappe/session_agent.py /home/frappe/baseline_site.py
        sed -i 's/\r\$//' /entrypoint.sh
        chmod +x /entrypoint.sh
    "

    # The baseline needs the database and the site up: wait for the driver's health endpoint (about 20 seconds on a baked site).
    echo "  Waiting for the site (SKIP_SETUP=1) ..."
    COUNT=0
    until docker exec $CONTAINER_NAME bash -c "curl -s -f http://localhost:8080/health > /dev/null 2>&1"; do
        if [ $COUNT -ge 30 ]; then
            echo "[ERROR] The baked site did not come up within 5 minutes."
            docker logs --tail 40 $CONTAINER_NAME
            docker stop $CONTAINER_NAME
            exit 1
        fi
        sleep 10
        COUNT=$((COUNT + 1))
    done

    echo "  Applying the baseline data ..."
    if ! run_baseline; then
        docker stop $CONTAINER_NAME
        exit 1
    fi
    docker stop $CONTAINER_NAME

    echo "  Committing updated image..."
    docker commit --change 'ENTRYPOINT ["/entrypoint.sh"]' --change 'ENV GITHUB_TOKEN=' --change "ENV SKIP_SETUP=${ORIG_SKIP_SETUP}" $CONTAINER_NAME $BAKED_IMAGE_NAME
    docker rm $CONTAINER_NAME

    echo "--- [BAKE] Code-only re-bake complete: $BAKED_IMAGE_NAME ---"
    echo "Deploy with: python3 deploy.py --env ${ENV} --use-baked"
    exit 0
fi

# ── Full Bake Flow ────────────────────────────────────────────────────────────
BAKE_START=$SECONDS
BUILD_TAG="${IMAGE_NAME}:${ENV}"

if [ "${SKIP_BUILD:-0}" = "1" ]; then
    echo "Stage 1 — Docker build: skipped (SKIP_BUILD=1)"
else
    T=$SECONDS
    DOCKER_BUILDKIT=1 docker build --platform linux/amd64 -t $BUILD_TAG \
        --secret id=github_token,env=GITHUB_TOKEN \
        -f Dockerfile.frappe_runtime .
    echo "Stage 1 — Image build: $((SECONDS - T))s"
fi

docker rm -f $CONTAINER_NAME > /dev/null 2>&1 || true

echo "Launching container from $BUILD_TAG (SKIP_SETUP=0)..."
T=$SECONDS
docker run -d --name $CONTAINER_NAME \
    --platform linux/amd64 \
    -e SKIP_SETUP=0 \
    -e GITHUB_TOKEN=$GITHUB_TOKEN \
    -p 8080:8080 \
    $BUILD_TAG
echo "Stage 2 — Container launched: $((SECONDS - T))s"

# Poll until: (1) site_config.json exists, (2) the driver's health endpoint
# is up. This is the one-time expensive setup we're baking so future runs
# skip it entirely.
MAX_RETRIES=120
COUNT=0
T=$SECONDS
echo "Waiting for site 'sandbox' and dev_agent_server.py to be ready..."
until docker exec $CONTAINER_NAME bash -c "[[ -f /home/frappe/frappe-bench/sites/sandbox/site_config.json ]] && curl -s -f http://localhost:8080/health > /dev/null 2>&1"; do
    if [ $COUNT -ge $MAX_RETRIES ]; then
        echo ""
        echo "Error: Initialization timed out after 30 minutes."
        docker logs $CONTAINER_NAME
        docker stop $CONTAINER_NAME
        exit 1
    fi
    printf "."
    sleep 15
    COUNT=$((COUNT + 1))
done
echo ""
echo "Stage 3 — Site initialization: $((SECONDS - T))s"

# Stage 3a — baseline data (WI-005122): see run_baseline above. A failure fails the bake, so nothing is committed.
T=$SECONDS
if ! run_baseline; then
    docker stop $CONTAINER_NAME
    exit 1
fi
echo "Stage 3a — Baseline data: $((SECONDS - T))s"

# Stage 3b — browser smoke (WI-004006 AC4): serve the just-created site with
# `bench serve`, open /login in Chromium, record a WebM. Fails the bake on error.
T=$SECONDS
if ! docker exec -u frappe $CONTAINER_NAME /opt/playwright-smoke/run_smoke.sh; then
    echo "Error: browser smoke test failed."
    docker stop $CONTAINER_NAME
    exit 1
fi
echo "Stage 3b — Browser smoke: $((SECONDS - T))s"

T=$SECONDS
docker stop $CONTAINER_NAME
echo "Stage 4a — Container stop: $((SECONDS - T))s"

T=$SECONDS
docker commit --change 'ENV GITHUB_TOKEN=' $CONTAINER_NAME $BAKED_IMAGE_NAME
echo "Stage 4b — Docker commit: $((SECONDS - T))s"

docker rm $CONTAINER_NAME

echo "════════════════════════════════════════════════════════════"
echo "Golden Image created: $BAKED_IMAGE_NAME"
echo "TOTAL BAKE TIME: $((SECONDS - BAKE_START))s"
echo "════════════════════════════════════════════════════════════"
echo "Deploy with: python3 deploy.py --env ${ENV} --use-baked"
