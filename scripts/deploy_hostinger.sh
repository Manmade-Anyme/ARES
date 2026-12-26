#!/usr/bin/env bash
set -euo pipefail

: "${VPS_HOST:?VPS_HOST secret must be set}"
: "${VPS_USER:?VPS_USER secret must be set}"
: "${VPS_SSH_KEY:?VPS_SSH_KEY secret must be set}"
: "${VPS_HOST_KEY:?VPS_HOST_KEY secret must be set}"

umask 077
TMP_DIR="${RUNNER_TEMP:-/tmp}"
KEY_PATH="$(mktemp "${TMP_DIR}/vps_key.XXXXXX")"
KNOWN_HOSTS_PATH="$(mktemp "${TMP_DIR}/vps_known_hosts.XXXXXX")"
trap 'rm -f "$KEY_PATH" "$KNOWN_HOSTS_PATH"' EXIT

printf '%s\n' "$VPS_SSH_KEY" > "$KEY_PATH"
printf '%s\n' "$VPS_HOST_KEY" > "$KNOWN_HOSTS_PATH"

SSH_OPTS=(
  -i "$KEY_PATH"
  -o BatchMode=yes
  -o StrictHostKeyChecking=yes
  -o "UserKnownHostsFile=${KNOWN_HOSTS_PATH}"
  -o GlobalKnownHostsFile=/dev/null
)

# Step 1: stream repository archive separately so the remote script heredoc never collides with stdin.
git archive HEAD | ssh "${SSH_OPTS[@]}" "${VPS_USER}@${VPS_HOST}" \
  'rm -rf /opt/apps/src/ares.next && mkdir -p /opt/apps/src/ares.next && tar -x -C /opt/apps/src/ares.next'

# Step 2: atomically swap source, rebuild image, conditionally restart, and roll back on any error.
ssh "${SSH_OPTS[@]}" "${VPS_USER}@${VPS_HOST}" 'bash -s' <<'REMOTE'
set -Eeuo pipefail
APP_DIR="/opt/apps/src/ares"
NEXT_DIR="${APP_DIR}.next"
PREV_DIR="${APP_DIR}.prev"
STARTED=0

rm -rf "$PREV_DIR"

rollback() {
  local status=$?
  trap - ERR
  set +e
  if [ -d "$PREV_DIR" ]; then
    echo "[deploy] Build or restart failed; restoring previous source directory..." >&2
    rm -rf "$APP_DIR"
    mv "$PREV_DIR" "$APP_DIR"
    if [ "$STARTED" -eq 1 ]; then
      echo "[deploy] Rebuilding and restarting previous ares-xzy-gq container..." >&2
      if cd /opt/apps && docker compose build ares-xzy-gq </dev/null; then
        docker compose up -d ares-xzy-gq </dev/null
      else
        echo "[deploy] Rollback rebuild failed; skipping container restart." >&2
      fi
    fi
  fi
  exit "$status"
}
trap rollback ERR

if [ -d "$APP_DIR" ]; then
  mv "$APP_DIR" "$PREV_DIR"
fi
mv "$NEXT_DIR" "$APP_DIR"

cd /opt/apps
docker compose build ares-xzy-gq </dev/null

IS_RUNNING="$(docker inspect -f '{{.State.Running}}' ares-xzy-gq </dev/null 2>/dev/null || true)"
if [ "$IS_RUNNING" = "true" ]; then
  STARTED=1
  docker compose up -d ares-xzy-gq </dev/null
else
  echo "[deploy] ares-xzy-gq is not currently running; image rebuilt without waking off-hours container."
fi

trap - ERR
rm -rf "$PREV_DIR"
REMOTE
