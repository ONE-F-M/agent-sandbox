#!/bin/bash
# designer_status.sh <bench-dir> [out-json] -- is the Process Designer (processa's Vue app) built on this bench?
# `bench build` does not compile processa's own frontend, so a site only serves /processa once `yarn build:spa` has produced
# processa/www/processa.html and processa/public/frontend. Prints built, not_built (processa is installed but not built) or absent
# (no processa app), and writes {"status": ...} to out-json when given.
set -e
BENCH="${1:?usage: designer_status.sh <bench-dir> [out-json]}"
APP="$BENCH/apps/processa/processa"

if [ ! -d "$APP" ]; then
    STATUS=absent
elif [ -f "$APP/www/processa.html" ] && [ -n "$(ls -A "$APP/public/frontend" 2>/dev/null)" ]; then
    STATUS=built
else
    STATUS=not_built
fi

[ -z "${2:-}" ] || printf '{"status": "%s"}\n' "$STATUS" > "$2"
echo "$STATUS"
