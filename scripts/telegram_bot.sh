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

SVFILE="$STATE/telegram_bot.supervisor.pid"

# The process we supervise is `python -m calibrated_assistant.cli telegram`.
# The supervisor is a tiny bash loop that restarts it if it exits (watchdog, crash, or a hung poll that chose to exit).
bot_alive() {
  local pid
  [ -f "$PIDFILE" ] || return 1
  pid="$(cat "$PIDFILE")"
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "calibrated_assistant.cli telegram"
}
supervisor_alive() {
  local pid
  [ -f "$SVFILE" ] || return 1
  pid="$(cat "$SVFILE")"
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q "telegram_bot.sh _supervise"
}
alive() { bot_alive || supervisor_alive; }

stop_tree() {
  # Stop the supervisor first so it does not bring the bot back, then the bot.
  if supervisor_alive; then
    local spid; spid="$(cat "$SVFILE")"
    kill "$spid" 2>/dev/null || true
    for _ in $(seq 1 10); do kill -0 "$spid" 2>/dev/null || break; sleep 1; done
    kill -0 "$spid" 2>/dev/null && kill -9 "$spid" 2>/dev/null || true
  fi
  rm -f "$SVFILE"
  if [ -f "$PIDFILE" ]; then
    local pid; pid="$(cat "$PIDFILE")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 15); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
      kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
    fi
  fi
  rm -f "$PIDFILE"
}

case "${1:-status}" in
  _supervise)
    # Internal: not for humans. Inherits env (including OTHMAN_SYNC_TOKEN) from `start`.
    cd "$ROOT" || exit 1
    fail=0
    delay=2
    while :; do
      echo "$(date '+%H:%M:%S') supervisor: starting the bot" >> "$LOGFILE"
      "$PY" -m calibrated_assistant.cli telegram >> "$LOGFILE" 2>&1 < /dev/null &
      echo $! > "$PIDFILE"
      wait $! || true
      rc=$?
      rm -f "$PIDFILE"
      echo "$(date '+%H:%M:%S') supervisor: bot exited rc=$rc; restarting in ${delay}s" >> "$LOGFILE"
      fail=$((fail + 1))
      # If it never stays up, back off, but keep trying (a hung poll must not stay dead).
      [ "$delay" -lt 30 ] && delay=$((delay * 2))
      sleep "$delay"
    done
    ;;
  start)
    if supervisor_alive && bot_alive; then echo "already running (pid $(cat "$PIDFILE"), supervisor $(cat "$SVFILE"))"; exit 0; fi
    if supervisor_alive && ! bot_alive; then
      echo "supervisor is up but the bot is not; leaving the supervisor to restart it"; exit 0
    fi
    # A leftover bot without a supervisor: take it over cleanly.
    if bot_alive && ! supervisor_alive; then stop_tree; fi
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
    # The supervisor is started in the background and inherits this environment (sync token included, never written to disk).
    nohup bash "$0" _supervise >> "$LOGFILE" 2>&1 < /dev/null &
    echo $! > "$SVFILE"
    sleep 3
    if bot_alive; then
      echo "started (pid $(cat "$PIDFILE"), supervisor $(cat "$SVFILE")); log: $LOGFILE"
    else
      echo "failed to start; last log lines:" >&2
      tail -n 8 "$LOGFILE" >&2
      stop_tree
      exit 1
    fi
    ;;
  stop)
    if supervisor_alive || bot_alive || [ -f "$PIDFILE" ] || [ -f "$SVFILE" ]; then
      stop_tree
      echo "stopped"
    else
      echo "not running"
    fi
    ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if bot_alive; then
      pid="$(cat "$PIDFILE")"
      echo "running: pid $pid, up $(ps -o etime= -p "$pid" | tr -d ' ')"
    else echo "not running"; fi
    if supervisor_alive; then
      echo "supervisor: pid $(cat "$SVFILE"), up $(ps -o etime= -p "$(cat "$SVFILE")" | tr -d ' ')"
    else
      echo "supervisor: not running"
    fi
    [ -f "$OWNER" ] && echo "owner: paired" || echo "owner: not paired yet (the first private /start will pair)"
    echo "log: $LOGFILE"
    ;;
  *) echo "usage: $0 start|stop|status|restart" >&2; exit 2 ;;
esac
