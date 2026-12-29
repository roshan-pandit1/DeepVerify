#!/usr/bin/env bash
# One-command local launcher for DeepVerify (FastAPI API + Worker + Next.js UI).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="prod"
FORCE_BUILD=0

usage() {
  cat <<'EOF'
Usage: ./scripts/start-local.sh [OPTIONS]

Start the local DeepVerify multimodal workspace (FastAPI API, background
retrieval worker, and Next.js frontend) with coordinated shutdown.

Options:
  --dev       Start Next.js in development mode (npm run dev) instead of production.
  --build     Force a fresh Next.js production build (npm run build) before starting.
  -h, --help  Show this help message and exit.

Examples:
  ./scripts/start-local.sh           # Production mode (auto-builds frontend if needed)
  ./scripts/start-local.sh --build   # Rebuild frontend, then start production stack
  ./scripts/start-local.sh --dev     # Hot-reload frontend dev server + API + worker
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dev)
      MODE="dev"
      shift
      ;;
    --build)
      FORCE_BUILD=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[error] Unknown option: $1" >&2
      echo >&2
      usage >&2
      exit 1
      ;;
  esac
done

PYTHON="$ROOT/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "[error] Missing Python virtual environment at .venv/bin/python." >&2
  echo "        Create it with:" >&2
  echo "          python3 -m venv .venv && .venv/bin/pip install -r backend/requirements-investigation.txt" >&2
  exit 1
fi

for bin_name in node npm ffmpeg ffprobe; do
  if ! command -v "$bin_name" >/dev/null 2>&1; then
    echo "[error] Required binary '$bin_name' was not found on PATH." >&2
    case "$bin_name" in
      node|npm)
        echo "        Install Node.js 22 LTS (https://nodejs.org/) and run 'cd frontend && npm ci'." >&2
        ;;
      ffmpeg|ffprobe)
        echo "        Install ffmpeg (macOS: 'brew install ffmpeg' | Ubuntu/Debian: 'sudo apt-get install -y ffmpeg')." >&2
        ;;
    esac
    exit 1
  fi
done

if [[ ! -d "$ROOT/frontend/node_modules" ]]; then
  echo "[error] Missing frontend/node_modules." >&2
  echo "        Install frontend dependencies first: cd frontend && npm ci" >&2
  exit 1
fi

# Safely load backend/.env without printing any values to stdout.
if [[ -f "$ROOT/backend/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/backend/.env"
  set +a
  echo "[info] Loaded configuration from backend/.env"
else
  echo "[warn] backend/.env not found — continuing with safe keyless defaults (duckduckgo, CPU-only)."
fi

API_HOST="${INVESTIGATION_HOST:-127.0.0.1}"
API_PORT="${PORT:-8000}"
UI_PORT="${FRONTEND_PORT:-3000}"

check_port_free() {
  local port="$1"
  local label="$2"
  if command -v lsof >/dev/null 2>&1; then
    local pids
    pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | tr '\n' ' ' | sed 's/[[:space:]]*$//')" || true
    if [[ -n "$pids" ]]; then
      echo "[error] Port $port ($label) is already in use by PID(s): $pids" >&2
      echo "        Stop the conflicting process first: kill $pids" >&2
      exit 1
    fi
  fi
}

check_port_free "$API_PORT" "FastAPI Investigation API"
check_port_free "$UI_PORT" "Next.js Frontend"

if [[ "$MODE" == "prod" ]]; then
  if [[ "$FORCE_BUILD" -eq 1 || ! -f "$ROOT/frontend/.next/BUILD_ID" ]]; then
    echo "[info] Building production Next.js frontend..."
    (cd "$ROOT/frontend" && npm run build)
  fi
elif [[ "$FORCE_BUILD" -eq 1 ]]; then
  echo "[info] Running Next.js build check before starting dev mode..."
  (cd "$ROOT/frontend" && npm run build)
fi

echo "[info] Applying idempotent SQLite migrations..."
(cd "$ROOT/backend" && "$PYTHON" -m investigation.store >/dev/null)

API_PID=""
WORKER_PID=""
FRONTEND_PID=""
CLEANED_UP=0

terminate_tree() {
  local pid="$1"
  local sig="$2"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    if command -v pkill >/dev/null 2>&1; then
      pkill "-$sig" -P "$pid" 2>/dev/null || true
    fi
    kill "-$sig" "$pid" 2>/dev/null || true
  fi
}

cleanup() {
  if [[ "$CLEANED_UP" -eq 1 ]]; then
    return
  fi
  CLEANED_UP=1
  trap - INT TERM EXIT
  echo ""
  echo "[info] Shutting down DeepVerify services..."

  for pid in "$FRONTEND_PID" "$WORKER_PID" "$API_PID"; do
    terminate_tree "$pid" TERM
  done

  local waited=0
  while [[ "$waited" -lt 30 ]]; do
    local alive=0
    for pid in "$FRONTEND_PID" "$WORKER_PID" "$API_PID"; do
      if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        alive=1
      fi
    done
    if [[ "$alive" -eq 0 ]]; then
      break
    fi
    sleep 0.1
    waited=$((waited + 1))
  done

  for pid in "$FRONTEND_PID" "$WORKER_PID" "$API_PID"; do
    terminate_tree "$pid" KILL
    if [[ -n "$pid" ]]; then
      wait "$pid" 2>/dev/null || true
    fi
  done
  echo "[info] All DeepVerify processes stopped."
}

trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM
trap 'cleanup' EXIT

echo "[info] Starting FastAPI Investigation API on http://${API_HOST}:${API_PORT} ..."
(
  cd "$ROOT/backend"
  exec "$PYTHON" -m uvicorn investigation.api:app \
    --host "$API_HOST" \
    --port "$API_PORT" \
    --no-access-log \
    --no-proxy-headers
) > >(awk '{ print "[api]      " $0; fflush(); }') 2>&1 &
API_PID=$!

echo "[info] Starting background investigation worker ..."
(
  cd "$ROOT/backend"
  exec "$PYTHON" -m investigation.worker
) > >(awk '{ print "[worker]   " $0; fflush(); }') 2>&1 &
WORKER_PID=$!

if [[ "$MODE" == "dev" ]]; then
  echo "[info] Starting Next.js frontend (dev mode) on http://localhost:${UI_PORT} ..."
  (
    cd "$ROOT/frontend"
    exec npm run dev -- --port "$UI_PORT"
  ) > >(awk '{ print "[frontend] " $0; fflush(); }') 2>&1 &
else
  echo "[info] Starting Next.js frontend (production mode) on http://localhost:${UI_PORT} ..."
  (
    cd "$ROOT/frontend"
    exec npm run start -- --port "$UI_PORT"
  ) > >(awk '{ print "[frontend] " $0; fflush(); }') 2>&1 &
fi
FRONTEND_PID=$!

wait_http_ok() {
  local url="$1"
  local max_attempts="$2"
  local attempt=0
  while [[ "$attempt" -lt "$max_attempts" ]]; do
    for pid_pair in "API:$API_PID" "Worker:$WORKER_PID" "Frontend:$FRONTEND_PID"; do
      local svc_name="${pid_pair%%:*}"
      local svc_pid="${pid_pair##*:}"
      if ! kill -0 "$svc_pid" 2>/dev/null; then
        echo "[error] $svc_name (PID $svc_pid) exited unexpectedly during startup." >&2
        return 1
      fi
    done
    if "$PYTHON" -c "import sys, urllib.request; r = urllib.request.urlopen(sys.argv[1], timeout=1.5); sys.exit(0 if r.status == 200 else 1)" "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.25
    attempt=$((attempt + 1))
  done
  echo "[error] Timed out waiting for $url to become ready." >&2
  return 1
}

wait_http_ok "http://127.0.0.1:${API_PORT}/api/learning" 60
wait_http_ok "http://127.0.0.1:${UI_PORT}/" 80

cat <<EOF

============================================================
 DeepVerify Local Workspace Ready ($MODE mode)
------------------------------------------------------------
 Frontend UI : http://localhost:${UI_PORT}
 API Base    : http://${API_HOST}:${API_PORT}
 API Docs    : http://${API_HOST}:${API_PORT}/docs
 PIDs        : api=${API_PID}, worker=${WORKER_PID}, frontend=${FRONTEND_PID}
------------------------------------------------------------
 Press Ctrl+C to stop all services cleanly.
============================================================

EOF

# Portable supervision loop (compatible with macOS Bash 3.2 and Linux Bash 4/5).
while true; do
  for pid_pair in "API:$API_PID" "Worker:$WORKER_PID" "Frontend:$FRONTEND_PID"; do
    svc_name="${pid_pair%%:*}"
    svc_pid="${pid_pair##*:}"
    if ! kill -0 "$svc_pid" 2>/dev/null; then
      exit_code=0
      wait "$svc_pid" || exit_code=$?
      echo "[error] $svc_name process (PID $svc_pid) exited unexpectedly (code $exit_code). Stopping remaining services..." >&2
      exit "${exit_code:-1}"
    fi
  done
  sleep 1
done
