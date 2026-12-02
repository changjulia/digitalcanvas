#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
root="$PWD"
mkdir -p .runtime .local/n8n .runtime/bin
export PATH="$root/.runtime/node:$root/.runtime/bin:$PATH"
if [[ -f .runtime/local.env ]]; then
  set -a
  source .runtime/local.env
  set +a
fi
export N8N_USER_FOLDER="$root/.local/n8n"
export N8N_HOST=127.0.0.1 N8N_LISTEN_ADDRESS=127.0.0.1 N8N_PORT=5679 N8N_PROTOCOL=http
export N8N_RUNNERS_BROKER_PORT=5689
export N8N_WEBHOOK_URL="http://127.0.0.1:5679/" N8N_EDITOR_BASE_URL="http://127.0.0.1:5679/"
export GENERIC_TIMEZONE=Asia/Shanghai N8N_DIAGNOSTICS_ENABLED=false N8N_VERSION_NOTIFICATIONS_ENABLED=false
export N8N_PERSONALIZATION_ENABLED=false N8N_SECURE_COOKIE=false N8N_COMMUNITY_PACKAGES_ENABLED=false
export N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS=true N8N_PUBLIC_API_DISABLED=true
python_bin="${LAB_PYTHON:-python3}"
n8n_bin="$root/.runtime/n8n/node_modules/.bin/n8n"

npm_run() {
  if [[ -f .runtime/npm/bin/npm-cli.js ]]; then
    node .runtime/npm/bin/npm-cli.js "$@"
  else
    npm "$@"
  fi
}

service_health() {
  local port=8786 path=health
  if [[ "$1" == n8n ]]; then
    port=5679 path="${2:-healthz/readiness}"
  fi
  curl -fsS --max-time 1 "http://127.0.0.1:$port/$path" >/dev/null 2>&1
}

start_service() {
  local service="$1"
  if service_health "$service" healthz; then
    return
  fi
  "$python_bin" - "$root" "$service" <<'PY'
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1])
service = sys.argv[2]
runtime = root / ".runtime"
with (runtime / f"{service}.log").open("ab") as log:
    process = subprocess.Popen([root / "scripts/local.sh", service], stdin=subprocess.DEVNULL,
                               stdout=log, stderr=log, start_new_session=True)
(runtime / f"{service}.pid").write_text(str(process.pid))
PY
}

stop_service() {
  local service="$1" pid command attempt status
  [[ -f ".runtime/$service.pid" ]] || return 0
  pid="$(cat ".runtime/$service.pid")"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  command="$(ps -p "$pid" -o command= || true)"
  if [[ "$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | tail -1)" == "n$root" ]] &&
     { [[ "$service" == n8n && "$command" == *"n8n start"* ]] ||
       [[ "$service" == portal && "$command" == *" -m lab.server"* ]]; }; then
    kill "$pid"
    for ((attempt = 0; attempt < 60; attempt++)); do
      status="$(ps -p "$pid" -o stat= | tr -d ' ' || true)"
      if [[ -z "$status" || "$status" == Z* ]]; then
        rm -f ".runtime/$service.pid"
        return
      fi
      sleep 0.25
    done
    printf '%s is still stopping. See .runtime/%s.log.\n' "$service" "$service" >&2
    return 1
  fi
  rm -f ".runtime/$service.pid"
}

case "${1:-}" in
  install)
    npm_run install --prefix "$root/.runtime/n8n" --no-audit --no-fund --save-exact n8n@2.49.9
    npm_run ci --no-audit --no-fund
    "$python_bin" -c 'from PIL import Image'
    ;;
  build)
    npm_run run build
    ;;
  demo)
    "$python_bin" -m lab.demo
    ;;
  import)
    "$n8n_bin" import:workflow --input=workflows/video-sop.json
    "$n8n_bin" import:workflow --input=workflows/video-review.json
    "$n8n_bin" publish:workflow --id=LingshuVideoSop1
    "$n8n_bin" publish:workflow --id=LingshuVideoReview
    "$n8n_bin" import:workflow --input=workflows/creative-analyze.json
    "$n8n_bin" import:workflow --input=workflows/creative-produce.json
    "$n8n_bin" import:workflow --input=workflows/creative-review.json
    "$n8n_bin" publish:workflow --id=LingshuCreativeAnalyze
    "$n8n_bin" publish:workflow --id=LingshuCreativeProduce
    "$n8n_bin" publish:workflow --id=LingshuCreativeReview
    ;;
  portal)
    exec "$python_bin" -m lab.server
    ;;
  n8n)
    exec "$n8n_bin" start
    ;;
  up)
    start_service portal
    start_service n8n
    for ((attempt = 0; attempt < 60; attempt++)); do
      if service_health portal && service_health n8n; then
        printf '%s\n' 'Portal  http://127.0.0.1:8786/' 'n8n     http://127.0.0.1:5679/'
        exit 0
      fi
      sleep 0.25
    done
    printf '%s\n' 'Local runtime did not become ready. See .runtime/portal.log and .runtime/n8n.log.' >&2
    exit 1
    ;;
  down)
    stop_service n8n
    stop_service portal
    ;;
  *)
    printf '%s\n' "Usage: scripts/local.sh [install|build|demo|import|up|down|portal|n8n]"
    exit 2
    ;;
esac
