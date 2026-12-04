#!/bin/sh
set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
. "$PROJECT_DIR/scripts/local_services.sh"

check_ports
start_services
wait
