#!/usr/bin/env bash
# Run Othman's Telegram bot in the background.   scripts/telegram_bot.sh start|stop|status|restart
#
# Needs in the environment (names only; values are never printed or logged):
#   OTHMAN_TELEGRAM_BOT_TOKEN   the BotFather token (the whole pasted BotFather message is fine)
#   GROQ_API_KEY                for the language model
# State and logs live OUTSIDE git:  ~/.local/state/calibrated-assistant/  (pid, log, offset)
# The paired owner is stored in:    ~/.config/calibrated-assistant/telegram_owner.json  (mode 0600)
# Optional sync settings (no secrets) live in: ~/.config/calibrated-assistant/sync.env
#   e.g. OTHMAN_SYNC=github, OTHMAN_SYNC_REPO=owner/name, OTHMAN_SYNC_DEVICE=box
# The token itself stays in the environment as OTHMAN_SYNC_TOKEN and is never written to that file.
# To pair a different person: stop the bot, delete the owner file, start the bot, send /start from the new account.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${HOME}/.local/state/calibrated-assistant"
CONFIG="${HOME}/.config/calibrated-assistant"
PIDFILE="$STATE/telegram_bot.pid"
LOGFILE="$STATE/telegram_bot.log"
OWNER="$CONFIG/telegram_owner.json"
SYNCENV="$CONFIG/sync.env"
PY="$ROOT/.venv/bin/python"

# Load non-secret sync settings if present. Only KEY=VALUE lines for known keys; the token is refused.
load_sync_env() {
  [ -f "$SYNCENV" ] || return 0
  local line key val
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%%#*}"
    line="${line%"${line##*[![:space:]]}"}"
    [ -n "$line" ] || continue
    key="${line%%=*}"
    val="${line#*=}"
    key="${key// /}"
    case "$key" in
      OTHMAN_SYNC|OTHMAN_SYNC_REPO|OTHMAN_SYNC_DEVICE|OTHMAN_SYNC_BRANCH|OTHMAN_SYNC_INTERVAL|OTHMAN_SYNC_DIR|OTHMAN_SYNC_STATE_DIR)
        # do not override a value already in the environment (the caller wins)
        if [ -z "${!key:-}" ]; then
          export "$key=$val"
        fi
        ;;
      OTHMAN_SYNC_TOKEN|OTHMAN_TELEGRAM_BOT_TOKEN|GROQ_API_KEY)
        echo "refusing to load a secret from $SYNCENV; set $key in the environment" >&2
        ;;
    esac
  done < "$SYNCENV"
}

alive() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null && tr '\0' ' ' < "/proc/$(cat "$PIDFILE")/cmdline" 2>/dev/null | grep -q "calibrated_assistant.cli telegram"; }

case "${1:-status}" in
  start)
    if alive; then echo "already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    load_sync_env
    for v in OTHMAN_TELEGRAM_BOT_TOKEN GROQ_API_KEY; do
      [ -n "${!v:-}" ] || { echo "missing environment variable: $v" >&2; exit 2; }
    done
    if [ "${OTHMAN_SYNC:-}" = "github" ] && [ -z "${OTHMAN_SYNC_TOKEN:-}" ]; then
      echo "OTHMAN_SYNC=github but OTHMAN_SYNC_TOKEN is not set; starting local-only" >&2
    fi
    mkdir -p "$STATE" && chmod 700 "$STATE"
    [ -f "$LOGFILE" ] && [ "$(stat -c %s "$LOGFILE")" -gt 5000000 ] && mv -f "$LOGFILE" "$LOGFILE.1"
    cd "$ROOT" || exit 1
    nohup "$PY" -m calibrated_assistant.cli telegram >> "$LOGFILE" 2>&1 < /dev/null &
    echo $! > "$PIDFILE"
    sleep 3
    if alive; then echo "started (pid $(cat "$PIDFILE")); log: $LOGFILE"; else echo "failed to start; last log lines:" >&2; tail -n 5 "$LOGFILE" >&2; rm -f "$PIDFILE"; exit 1; fi
    ;;
  stop)
    if alive; then
      pid="$(cat "$PIDFILE")"; kill "$pid"
      for _ in $(seq 1 15); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
      kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
      rm -f "$PIDFILE"; echo "stopped"
    else rm -f "$PIDFILE"; echo "not running"; fi
    ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if alive; then
      pid="$(cat "$PIDFILE")"
      echo "running: pid $pid, up $(ps -o etime= -p "$pid" | tr -d ' ')"
    else echo "not running"; fi
    [ -f "$OWNER" ] && echo "owner: paired" || echo "owner: not paired yet (the first private /start will pair)"
    echo "log: $LOGFILE"
    ;;
  *) echo "usage: $0 start|stop|status|restart" >&2; exit 2 ;;
esac
