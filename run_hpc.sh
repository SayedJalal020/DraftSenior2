#!/bin/bash
# Flask + Ollama on HPC1. Odin public_html proxies here.
# Starts our Ollama on GPUs 1-3 (not GPU 0), then gunicorn, and keeps both up:
# gunicorn is restarted if it crashes, Ollama if it stops answering.
#
#   ./run_hpc.sh         start (a copy that is already running is stopped first)
#   ./run_hpc.sh stop    stop gunicorn and this script; Ollama keeps running
#
# Runs in the foreground, so start it inside tmux. Restarts are written to
# run_hpc.log.
set -euo pipefail
cd "$(dirname "$0")"

PID_FILE=.run_hpc.pid
LOG_FILE=run_hpc.log

export CSUBOT_PREFIX=/ab-sayed
export CSUBOT_MODEL=qwen3.5:9b
# Our own Ollama from ollama_hpc.sh (GPUs 1-3). Set to :11434 to use the shared one.
export CSUBOT_OLLAMA="${CSUBOT_OLLAMA:-http://127.0.0.1:11435}"
# Only addresses at these email domains may request an account at /signup
# (comma-separated). Set CSUBOT_SIGNUP_DOMAINS before starting to use another
# list; set it to an empty value to accept any address. Accounts that already
# exist and accounts made with add_user.py are not checked.
export CSUBOT_SIGNUP_DOMAINS="${CSUBOT_SIGNUP_DOMAINS-csub.edu}"
# gunicorn listens on this machine only: NGINX on HPC1 is the one way in
# (location /ab-sayed -> http://127.0.0.1:5000), and it is the part that speaks
# HTTPS. gunicorn itself is plain HTTP, so it is never put on the network.
BIND_ADDRESS=127.0.0.1

note() {
  echo "$(date '+%F %T') $*" | tee -a "$LOG_FILE" >&2
}

own_ollama() {
  [[ "$CSUBOT_OLLAMA" == *":11435"* ]]
}

ollama_ok() {
  curl -fsS -m 5 "$CSUBOT_OLLAMA/" >/dev/null 2>&1
}

stop_running() {
  if [[ -f "$PID_FILE" ]]; then
    local old
    old="$(cat "$PID_FILE")"
    # Only signal it if that pid is still a run_hpc.sh, not a reused number.
    if [[ "$old" != "$$" ]] && ps -p "$old" -o args= 2>/dev/null | grep -q run_hpc; then
      kill "$old" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$old" 2>/dev/null || break
        sleep 0.5
      done
    fi
    rm -f "$PID_FILE"
  fi
  # A gunicorn left by an older run_hpc.sh, which had no pid file.
  if pkill -u "$(id -un)" -f 'gunicorn.*app:app' 2>/dev/null; then
    sleep 2
  fi
}

if [[ "${1:-start}" == "stop" ]]; then
  stop_running
  echo "Stopped."
  exit 0
fi

if [[ ! -x .venv/bin/gunicorn ]]; then
  echo "Create .venv and pip install -r requirements.txt first." >&2
  exit 1
fi

stop_running

if own_ollama; then
  chmod +x ollama_hpc.sh
  ./ollama_hpc.sh start
fi

if [[ -z "${CSUBOT_SECRET:-}" ]]; then
  if [[ ! -f .csubot_secret ]]; then
    python3 -c 'import secrets; print(secrets.token_hex(32))' > .csubot_secret
    chmod 600 .csubot_secret
    echo "Wrote a new CSUBOT_SECRET to .csubot_secret (gitignored)."
  fi
  CSUBOT_SECRET="$(cat .csubot_secret)"
  export CSUBOT_SECRET
fi

# Optional SMTP settings for password-reset emails (gitignored, mode 600).
if [[ -f .csubot_smtp ]]; then
  chmod 600 .csubot_smtp
  set -a
  # shellcheck disable=SC1091
  source .csubot_smtp
  set +a
fi

child=""
watcher=""
stopping=0

shutdown() {
  stopping=1
  if [[ -n "$child" ]]; then
    kill "$child" 2>/dev/null || true
  fi
}

cleanup() {
  if [[ -n "$watcher" ]]; then
    kill "$watcher" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
}

trap shutdown INT TERM
trap cleanup EXIT
echo $$ > "$PID_FILE"

# Once a minute, check that our Ollama still answers and start it again if not.
# This catches a dead Ollama process. It does not catch a model that is loaded
# but faulting on the GPU; ./ollama_hpc.sh log shows that.
watch_ollama() {
  while sleep 60; do
    ollama_ok && continue
    sleep 10
    ollama_ok && continue
    note "Ollama is not answering. Starting it again."
    if ./ollama_hpc.sh start >>"$LOG_FILE" 2>&1; then
      note "Ollama is back."
    else
      note "Ollama did not come back. See ./ollama_hpc.sh log."
    fi
  done
}

if own_ollama; then
  watch_ollama &
  watcher=$!
fi

quick_failures=0
while true; do
  started=$(date +%s)
  # --workers 1: the chat slot counter and rate limit in app.py live in one process.
  .venv/bin/gunicorn \
    --bind "$BIND_ADDRESS:5000" \
    --timeout 120 \
    --worker-class gthread \
    --workers 1 \
    --threads 8 \
    app:app &
  child=$!

  code=0
  wait "$child" || code=$?
  if (( stopping )); then
    # A signal to this script interrupts wait. Let gunicorn finish closing.
    wait "$child" 2>/dev/null || true
    break
  fi
  if (( code == 0 )); then
    note "gunicorn was stopped."
    break
  fi

  ran=$(( $(date +%s) - started ))
  if (( ran < 20 )); then
    quick_failures=$(( quick_failures + 1 ))
  else
    quick_failures=0
  fi
  if (( quick_failures >= 5 )); then
    note "gunicorn failed 5 times in a row right after starting (last exit code $code). Giving up."
    exit 1
  fi
  note "gunicorn exited with code $code after ${ran}s. Restarting in 3s."
  sleep 3
done
