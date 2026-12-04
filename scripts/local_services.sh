# Shared by start.sh, restart.sh and stop.sh.
RUN_DIR="$PROJECT_DIR/data/runtime"
VITE="$PROJECT_DIR/frontend/node_modules/vite/bin/vite.js"

port_free() {
  python - "$1" <<'PY'
import socket
import sys

with socket.socket() as listener:
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind(("0.0.0.0", int(sys.argv[1])))
        listener.listen(1)
    except OSError:
        sys.exit(1)
PY
}

service_pid() {
  pid=$(cat "$RUN_DIR/$1.pid" 2>/dev/null) || return 1
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ "$pid" -gt 1 ] || return 1
  args=$(ps -ww -p "$pid" -o args= 2>/dev/null) || return 1
  case "$1:$args" in
    backend:*" -m uvicorn backend.main:app --app-dir $PROJECT_DIR --reload --host 0.0.0.0 --port 8000") ;;
    frontend:*" $VITE --host 0.0.0.0 --port 3000 --strictPort") ;;
    *) return 1 ;;
  esac
  printf '%s\n' "$pid"
}

check_port() {
  if port_free "$2"; then
    return 0
  fi
  if [ "${3:-}" = restart ] && service_pid "$1" >/dev/null; then
    return 0
  fi
  printf '端口 %s 已被占用，请先释放该端口。\n' "$2" >&2
  return 1
}

check_ports() {
  check_port backend 8000 "${1:-}" && check_port frontend 3000 "${1:-}"
}

launch_service() {
  service=$1
  shift
  if [ -n "$log_dir" ]; then
    nohup "$@" > "$log_dir/$service.log" 2>&1 < /dev/null &
  else
    "$@" &
  fi
  printf '%s\n' "$!" > "$RUN_DIR/$service.pid"
}

start_services() {
  log_dir=${1:-}
  mkdir -p "$RUN_DIR"
  cd "$PROJECT_DIR"
  launch_service backend python -m uvicorn backend.main:app --app-dir "$PROJECT_DIR" --reload --host 0.0.0.0 --port 8000
  cd "$PROJECT_DIR/frontend"
  launch_service frontend node "$VITE" --host 0.0.0.0 --port 3000 --strictPort
}

stop_services() {
  for service in backend frontend; do
    if pid=$(service_pid "$service"); then
      kill "$pid"
    fi
  done
  attempts=0
  while service_pid backend >/dev/null || service_pid frontend >/dev/null; do
    if [ "$attempts" -ge 10 ]; then
      echo "等待本项目服务退出超时。" >&2
      return 1
    fi
    attempts=$((attempts + 1))
    sleep 1
  done
}
