#!/usr/bin/env bash
# Disk-usage alert for the A12 host (LXC). Sends a Telegram message through the
# bot already configured for A12 (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in
# config.env). Levels: warn >= WARN %, crit >= CRIT %. Escalation is sent at
# once, a repeat of the same level at most once per REPEAT_HOURS, and a
# recovery message when usage drops below WARN - HYST.
# Test knobs: WARN=50, DRY_RUN=1 (print instead of sending), STATE_DIR=...
set -euo pipefail

ENV_FILE=${ENV_FILE:-/opt/a12-system/data/config.env}
FS_PATH=${FS_PATH:-/}
WARN=${WARN:-80}
CRIT=${CRIT:-90}
HYST=${HYST:-3}
REPEAT_HOURS=${REPEAT_HOURS:-24}
STATE_DIR=${STATE_DIR:-/var/lib/a12-disk-alert}
DRY_RUN=${DRY_RUN:-0}

mkdir -p "$STATE_DIR"
state_file="$STATE_DIR/state"
level_prev=0; sent_prev=0
[ -r "$state_file" ] && read -r level_prev sent_prev < "$state_file" || true

used=$(df --output=pcent "$FS_PATH" | tail -1 | tr -dc '0-9')
avail=$(df -h --output=avail "$FS_PATH" | tail -1 | tr -d ' ')
host=$(hostname)

level=0
if   [ "$used" -ge "$CRIT" ]; then level=2
elif [ "$used" -ge "$WARN" ]; then level=1
elif [ "$used" -ge $((WARN - HYST)) ]; then
  level=$level_prev   # hysteresis band: keep the previous state
  [ "$level" -gt 1 ] && level=1
fi

now=$(date +%s)
msg=""
if [ "$level" -gt 0 ]; then
  age=$(( now - sent_prev ))
  if [ "$level" -gt "$level_prev" ] || [ "$age" -ge $((REPEAT_HOURS * 3600)) ]; then
    [ "$level" -eq 2 ] && tag="KRITICKE" || tag="Varovani"
    msg="$tag: disk na $host je zaplnen na ${used} % (volno $avail, prah ${WARN}/${CRIT} %)."
  fi
elif [ "$level_prev" -gt 0 ]; then
  msg="OK: disk na $host je zpet na ${used} % (volno $avail)."
fi

if [ -n "$msg" ]; then
  if [ "$DRY_RUN" = 1 ]; then
    echo "DRY-RUN odeslal bych: $msg"
  else
    tok=$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d "\"' \r")
    chat=$(grep -m1 '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d "\"' \r")
    [ -n "$tok" ] && [ -n "$chat" ] || { echo "chybi Telegram token/chat v $ENV_FILE" >&2; exit 1; }
    curl -fsS --max-time 20 "https://api.telegram.org/bot${tok}/sendMessage" \
      --data-urlencode "chat_id=${chat}" --data-urlencode "text=${msg}" -o /dev/null
    echo "odeslano: $msg"
  fi
  echo "$level $now" > "$state_file"
else
  echo "ticho: ${used} % (level $level, predtim $level_prev)"
  if [ "$level" -ne "$level_prev" ]; then echo "$level $sent_prev" > "$state_file"; fi
fi
