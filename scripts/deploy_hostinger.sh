#!/usr/bin/env bash
set -euo pipefail

: "${VPS_HOST:?VPS_HOST secret must be set}"
: "${VPS_USER:?VPS_USER secret must be set}"
: "${VPS_SSH_KEY:?VPS_SSH_KEY secret must be set}"
: "${VPS_HOST_KEY:?VPS_HOST_KEY secret must be set}"

KEY_PATH="${RUNNER_TEMP:-/tmp}/vps_key"
trap 'rm -f "$KEY_PATH"' EXIT

printf '%s\n' "$VPS_SSH_KEY" > "$KEY_PATH"
chmod 600 "$KEY_PATH"
mkdir -p ~/.ssh && chmod 700 ~/.ssh
printf '%s\n' "$VPS_HOST_KEY" > ~/.ssh/known_hosts
chmod 600 ~/.ssh/known_hosts

git archive HEAD | ssh -i "$KEY_PATH" -o BatchMode=yes -o StrictHostKeyChecking=yes "${VPS_USER}@${VPS_HOST}" 'bash -s' <<'REMOTE'
set -Eeuo pipefail
APP_DIR="/opt/apps/src/ares"
NEXT_DIR="${APP_DIR}.next"
PREV_DIR="${APP_DIR}.prev"

rm -rf "$NEXT_DIR" && mkdir -p "$NEXT_DIR"
tar -x -C "$NEXT_DIR"

rm -rf "$PREV_DIR"
if [ -d "$APP_DIR" ]; then
  mv "$APP_DIR" "$PREV_DIR"
fi
mv "$NEXT_DIR" "$APP_DIR"

rollback() {
  if [ -d "$PREV_DIR" ]; then
    echo "[deploy] Build failed; restoring previous source directory..." >&2
    rm -rf "$APP_DIR"
    mv "$PREV_DIR" "$APP_DIR"
  fi
}
trap rollback ERR

cd /opt/apps && docker compose build ares-xzy-gq
if docker ps --format '{{.Names}}' | grep -qx ares-xzy-gq; then
  docker compose up -d ares-xzy-gq
else
  echo "[deploy] ares-xzy-gq is not currently running; image rebuilt without waking off-hours container."
fi

trap - ERR
rm -rf "$PREV_DIR"
REMOTE
