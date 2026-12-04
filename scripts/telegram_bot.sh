#!/usr/bin/env bash
# Run Othman's Telegram bot in the background.   scripts/telegram_bot.sh start|stop|status|restart
#
# Needs in the environment (names only; values are never printed or logged):
#   OTHMAN_TELEGRAM_BOT_TOKEN   the BotFather token (the whole pasted BotFather message is fine)
#   GROQ_API_KEY                for the language model
# State and logs live OUTSIDE git:  ~/.local/state/calibrated-assistant/  (pid, log, offset)
# The paired owner is stored in:    ~/.config/calibrated-assistant/telegram_owner.json  (mode 0600)
# To pair a different person: stop the bot, delete that file, start the bot, send /start from the new account.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="${HOME}/.local/state/calibrated-assistant"
PIDFILE="$STATE/telegram_bot.pid"
LOGFILE="$STATE/telegram_bot.log"
OWNER="${HOME}/.config/calibrated-assistant/telegram_owner.json"
PY="$ROOT/.venv/bin/python"

alive() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null && tr '\0' ' ' < "/proc/$(cat "$PIDFILE")/cmdline" 2>/dev/null | grep -q "calibrated_assistant.cli telegram"; }

case "${1:-status}" in
  start)
    if alive; then echo "already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    for v in OTHMAN_TELEGRAM_BOT_TOKEN GROQ_API_KEY; do
      [ -n "${!v:-}" ] || { echo "missing environment variable: $v" >&2; exit 2; }
    done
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
