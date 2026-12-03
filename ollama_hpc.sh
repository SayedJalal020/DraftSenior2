#!/bin/bash
# Our own Ollama on HPC1, limited to GPUs 1-3 because GPU 0 keeps faulting.
# Runs beside the shared Ollama (11434) on port 11435 and survives SSH logout.
#
#   ./ollama_hpc.sh start    start it and pull the model if missing
#   ./ollama_hpc.sh stop
#   ./ollama_hpc.sh status
#   ./ollama_hpc.sh log
set -euo pipefail
cd "$(dirname "$0")"

PORT=11435
MODEL="${CSUBOT_MODEL:-qwen3.5:9b}"
PID_FILE=.ollama_hpc.pid
LOG_FILE=ollama_hpc.log

export OLLAMA_VULKAN=false
export CUDA_DEVICE_ORDER=PCI_BUS_ID
export OLLAMA_HOST="127.0.0.1:$PORT"
export OLLAMA_MODELS="${OLLAMA_MODELS:-$HOME/.ollama/models}"
export OLLAMA_KEEP_ALIVE=2h
# Answers generated at the same time. 1 is what this server has always run
# with; a higher value (CSUBOT_PARALLEL=2 ./ollama_hpc.sh start) has not been
# tried on HPC1 yet.
export OLLAMA_NUM_PARALLEL="${CSUBOT_PARALLEL:-1}"

# Pin real GPU UUIDs on start so index numbers cannot land on GPU 0.
resolve_gpus() {
  local uuids=""
  if command -v nvidia-smi >/dev/null 2>&1; then
    uuids="$(nvidia-smi --query-gpu=index,uuid --format=csv,noheader 2>/dev/null | awk -F', ' -v spec="${CSUBOT_GPUS:-1,2,3}" '
      BEGIN { n = split(spec, want, ","); for (i = 1; i <= n; i++) keep[want[i]] = 1 }
      keep[$1] { printf "%s%s", sep, $2; sep = "," }
    ')"
  fi
  if [[ -z "$uuids" ]]; then
    echo "Could not find UUIDs for GPUs ${CSUBOT_GPUS:-1,2,3}." >&2
    return 1
  fi
  export CUDA_VISIBLE_DEVICES="$uuids"
}

running() {
  [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null
}

healthy() {
  curl -fsS -m 3 "http://$OLLAMA_HOST/" >/dev/null 2>&1
}

case "${1:-status}" in
  start)
    resolve_gpus
    if running && healthy; then
      echo "Already running (pid $(cat "$PID_FILE")) on $OLLAMA_HOST, GPUs $CUDA_VISIBLE_DEVICES"
      exit 0
    fi
    if [[ -f "$PID_FILE" ]]; then
      kill "$(cat "$PID_FILE")" 2>/dev/null || true
      rm -f "$PID_FILE"
    fi
    pkill -u "$(id -un)" -f 'ollama serve' 2>/dev/null || true
    pkill -u "$(id -un)" -f llama-server 2>/dev/null || true
    sleep 2
    mkdir -p "$OLLAMA_MODELS"
    nohup ollama serve >>"$LOG_FILE" 2>&1 &
    echo $! >"$PID_FILE"
    for _ in $(seq 1 30); do
      healthy && break
      sleep 1
    done
    if ! healthy; then
      echo "Ollama did not start. Last log lines:" >&2
      tail -n 20 "$LOG_FILE" >&2
      exit 1
    fi
    echo "Ollama running (pid $(cat "$PID_FILE")) on $OLLAMA_HOST, GPUs $CUDA_VISIBLE_DEVICES"
    if ! ollama list | awk 'NR>1 {print $1}' | grep -qx "$MODEL"; then
      echo "Pulling $MODEL into $OLLAMA_MODELS (one time, several GB) ..."
      ollama pull "$MODEL"
    fi
    echo "Loading $MODEL onto the GPU ..."
    ollama run "$MODEL" "Reply with OK." >/dev/null
    ollama ps
    ;;
  stop)
    if running; then
      kill "$(cat "$PID_FILE")"
      echo "Stopped Ollama (pid $(cat "$PID_FILE"))"
    else
      echo "Not running"
    fi
    rm -f "$PID_FILE"
    ;;
  status)
    if running && healthy; then
      resolve_gpus 2>/dev/null || true
      echo "Running (pid $(cat "$PID_FILE")) on $OLLAMA_HOST${CUDA_VISIBLE_DEVICES:+, GPUs $CUDA_VISIBLE_DEVICES}"
      ollama ps
    else
      echo "Not running"
      exit 1
    fi
    ;;
  log)
    tail -n 50 "$LOG_FILE"
    ;;
  *)
    echo "Usage: $0 {start|stop|status|log}" >&2
    exit 2
    ;;
esac
