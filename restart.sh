#!/bin/sh
set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$PROJECT_DIR/scripts/local_services.sh"

check_ports restart
stop_services
check_ports

LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"
start_services "$LOG_DIR"

attempts=0
while port_free 8000 || port_free 3000; do
  if [ "$attempts" -ge 15 ]; then
    echo "服务启动超时，检查 $LOG_DIR 下的后端和前端日志。" >&2
    exit 1
  fi
  attempts=$((attempts + 1))
  sleep 1
done
echo "前后端已监听 8000 和 3000。"
echo "后端日志 $LOG_DIR/backend.log"
echo "前端日志 $LOG_DIR/frontend.log"
