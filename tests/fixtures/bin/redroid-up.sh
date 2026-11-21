#!/bin/bash
# Test stub for redroid-cloud-phone's scripts/redroid-up.sh. Starts nothing.
# Speaks the same --json contract: the last stdout line is one JSON object
# with name, image and adb_connect. --down prints nothing and succeeds.
set -euo pipefail
NAME="redroid"; PORT=5555; DOWN=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --name) NAME="$2"; shift 2 ;;
        --adb-port) PORT="$2"; shift 2 ;;
        --data-dir) shift 2 ;;
        --down) DOWN=1; shift ;;
        *) shift ;;
    esac
done
[[ $DOWN -eq 1 ]] && exit 0
printf '{"name":"%s","image":"stub/redroid:test","adb_connect":"127.0.0.1:%s"}\n' "$NAME" "$PORT"
