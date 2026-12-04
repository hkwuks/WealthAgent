#!/bin/sh
set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$PROJECT_DIR/scripts/local_services.sh"

stop_services
check_ports
echo "本项目前后端已关闭。"
