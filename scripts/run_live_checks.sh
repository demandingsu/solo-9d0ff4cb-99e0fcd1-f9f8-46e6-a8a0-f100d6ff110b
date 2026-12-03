#!/usr/bin/env bash
# 真实 uvicorn 进程下的领区自测编排：
#   阶段一（独立数据目录 + 端口）：启动服务跑 scripts/claim_smoke.py
#       （全流程 + 16/24 线程并发抢领 + 全局像素互斥核验）；
#   阶段二（另一数据目录 + 端口）：claim_restart_check.py seed 造工单 ->
#       杀掉进程 -> 用同一 DATA_DIR/DB_PATH 重启 -> verify 核验持久化、结单与再领。
# 用法：bash scripts/run_live_checks.sh
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
if [ ! -x "$PY" ]; then PY="$(command -v python3)"; fi
cd "$ROOT"

SMOKE_PORT=8011
RESTART_PORT=8012
SMOKE_DATA="$(mktemp -d /tmp/guji-live-smoke-XXXXXX)"
RESTART_DATA="$(mktemp -d /tmp/guji-live-restart-XXXXXX)"

echo "== 仓库根: $ROOT"
echo "== Python: $PY"
echo "== smoke 数据: $SMOKE_DATA"
echo "== restart 数据: $RESTART_DATA"

UV_PID=""
UVICORN_LOG=""

wait_up() {
  local base="$1"
  for _ in $(seq 1 80); do
    if curl -fsS "$base/" >/dev/null 2>&1; then return 0; fi
    sleep 0.25
  done
  echo "服务未能在预期时间内启动，日志：" >&2
  tail -50 "$UVICORN_LOG" >&2 || true
  return 1
}

start_server() {
  local data_dir="$1" port="$2"
  export DATA_DIR="$data_dir"
  export DB_PATH="$data_dir/citations.db"
  UVICORN_LOG="$data_dir/uvicorn.log"
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$port" \
      >"$UVICORN_LOG" 2>&1 &
  UV_PID=$!
  wait_up "http://127.0.0.1:${port}"
  echo "uvicorn pid=$UV_PID port=$port 日志=$UVICORN_LOG"
}

stop_server() {
  if [ -n "${UV_PID:-}" ] && kill -0 "$UV_PID" 2>/dev/null; then
    kill "$UV_PID" 2>/dev/null || true
    for _ in $(seq 1 40); do kill -0 "$UV_PID" 2>/dev/null || break; sleep 0.25; done
    kill -9 "$UV_PID" 2>/dev/null || true
    wait "$UV_PID" 2>/dev/null || true
  fi
  UV_PID=""
}
trap stop_server EXIT

SMOKE_RC=0
RESTART_RC=0

# ---- 阶段一：全流程 + 并发 ----
start_server "$SMOKE_DATA" "$SMOKE_PORT"
"$PY" -I "$ROOT/scripts/claim_smoke.py" --base-url "http://127.0.0.1:${SMOKE_PORT}" || SMOKE_RC=$?
stop_server

# ---- 阶段二：重启持久性（seed -> 停服 -> 同库重启 -> verify）----
start_server "$RESTART_DATA" "$RESTART_PORT"
"$PY" -I "$ROOT/scripts/claim_restart_check.py" --base-url "http://127.0.0.1:${RESTART_PORT}" --phase seed || RESTART_RC=$?
stop_server
echo "== 服务已停止，使用同一 DATA_DIR/DB_PATH 重启 =="
start_server "$RESTART_DATA" "$RESTART_PORT"
"$PY" -I "$ROOT/scripts/claim_restart_check.py" --base-url "http://127.0.0.1:${RESTART_PORT}" --phase verify || RESTART_RC=$?
stop_server

echo
echo "== 实测产物 =="
echo "SMOKE_DATA=$SMOKE_DATA (log: $SMOKE_DATA/uvicorn.log)"
echo "RESTART_DATA=$RESTART_DATA (log: $RESTART_DATA/uvicorn.log)"
echo "SMOKE_RC=$SMOKE_RC RESTART_RC=$RESTART_RC"

if [ "$SMOKE_RC" -ne 0 ] || [ "$RESTART_RC" -ne 0 ]; then
  echo "== smoke uvicorn 日志末尾 =="; tail -40 "$SMOKE_DATA/uvicorn.log" || true
  echo "== restart uvicorn 日志末尾 =="; tail -40 "$RESTART_DATA/uvicorn.log" || true
  exit 1
fi
echo "LIVE CHECKS: ALL PASS"
