#!/usr/bin/env bash
# Re-create the A12 container so it picks up config.env, then prove it did.
#
# `docker restart` / `docker compose restart` keep the environment the container was
# created with and do NOT re-read env_file, so an edited TELEGRAM_CHAT_ID (or any other
# env_file key) silently stays at its old value. This script recreates the container
# and compares every KEY in the env file with the running container; only key NAMES are
# printed, never values (they include tokens and passwords).
#
#   a12-recreate.sh                 recreate, then verify
#   a12-recreate.sh --check         only compare file vs. running container
#   a12-recreate.sh -c DIR -n NAME -e FILE   non-default compose dir / container / env file
set -euo pipefail

compose_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
container="a12-system-v2"
env_file=""
check_only=0

while [ $# -gt 0 ]; do
    case "$1" in
        -c) compose_dir="$2"; shift 2 ;;
        -n) container="$2"; shift 2 ;;
        -e) env_file="$2"; shift 2 ;;
        --check) check_only=1; shift ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "unknown option: $1" >&2; exit 2 ;;
    esac
done
env_file="${env_file:-$compose_dir/data/config.env}"

[ -r "$env_file" ] || { echo "cannot read env file: $env_file" >&2; exit 1; }

check() {
    local drift=0 line key want got
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in ''|'#'*) continue ;; esac
        key="${line%%=*}"
        want="${line#*=}"
        want="${want%\"}"; want="${want#\"}"
        got="$(docker exec "$container" printenv "$key" 2>/dev/null || true)"
        if [ "$got" != "$want" ]; then
            echo "DIFFERS: $key (file and running container disagree)"
            drift=1
        fi
    done < "$env_file"
    return "$drift"
}

if [ "$check_only" -eq 0 ]; then
    (cd "$compose_dir" && docker compose up -d --force-recreate)
    sleep 5
fi

if check; then
    echo "OK: running container matches $env_file"
else
    echo "Container is running with a stale environment; run without --check to recreate." >&2
    exit 1
fi
