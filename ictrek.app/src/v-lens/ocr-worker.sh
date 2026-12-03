#!/usr/bin/env bash
set -euo pipefail
export OLLAMA_HOST=127.0.0.1:11434
export OCR_OLLAMA_API_URL=http://127.0.0.1:11434

ollama serve &
ollama_pid=$!
uvicorn app.worker:app --host 0.0.0.0 --port 18080 --no-access-log &
worker_pid=$!

stop() {
  kill -TERM "$worker_pid" "$ollama_pid" 2>/dev/null || true
  wait "$worker_pid" "$ollama_pid" 2>/dev/null || true
}
trap 'stop; exit 0' TERM INT
result=0
wait -n "$worker_pid" "$ollama_pid" || result=$?
stop
exit "$result"
