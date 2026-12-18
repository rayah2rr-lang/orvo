#!/bin/sh
# Orvo installer. One script, any Linux host.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/orvo/main/install.sh | sh
#
# or from a checkout:   sudo sh install.sh
#
# It installs python3 if the host lacks it, copies the code to /opt/orvo,
# writes /etc/orvo/env (0600) from the values you pass in the environment, and
# starts the bot as a service (systemd, OpenRC, or a plain nohup fallback).

set -eu

APP_DIR="${ORVO_DIR:-/opt/orvo}"
ENV_DIR="${ORVO_ENV_DIR:-/etc/orvo}"
ENV_FILE="$ENV_DIR/env"
SERVICE=orvo

say() { printf '%s\n' "$*"; }

need_root() {
  if [ "$(id -u)" != "0" ]; then
    say "run me as root (sudo sh install.sh)"; exit 1
  fi
}

install_python() {
  if command -v python3 >/dev/null 2>&1; then return; fi
  say "installing python3"
  if command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq && apt-get install -y -qq python3 ca-certificates
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache python3 ca-certificates
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y python3 ca-certificates
  elif command -v yum >/dev/null 2>&1; then
    yum install -y python3 ca-certificates
  else
    say "no known package manager; install python3 yourself"; exit 1
  fi
}

write_env() {
  mkdir -p "$ENV_DIR"
  umask 077
  : > "$ENV_FILE"
  for key in TELEGRAM_BOT_TOKEN OWNER_CHAT_ID OPENROUTER_API_KEY OPENAI_API_KEY \
             GEMINI_API_KEY GROQ_API_KEY DEEPSEEK_API_KEY MISTRAL_API_KEY \
             ORVO_MODEL STATE_DIR MODE PORT PUBLIC_URL WEBHOOK_SECRET; do
    eval "value=\${$key:-}"
    if [ -n "$value" ]; then printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"; fi
  done
  chmod 600 "$ENV_FILE"
}

install_files() {
  mkdir -p "$APP_DIR"
  if [ -f "$(dirname "$0")/orvo.py" ]; then
    cp "$(dirname "$0")/orvo.py" "$APP_DIR/orvo.py"
  elif [ -f ./orvo.py ]; then
    cp ./orvo.py "$APP_DIR/orvo.py"
  else
    say "orvo.py not found next to install.sh"; exit 1
  fi
  chmod 755 "$APP_DIR/orvo.py"
  mkdir -p "$APP_DIR/data"
}

start_systemd() {
  cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Orvo agent bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/env python3 $APP_DIR/orvo.py
WorkingDirectory=$APP_DIR
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable $SERVICE >/dev/null 2>&1 || true
  systemctl restart $SERVICE
  say "systemd service '$SERVICE' started"
}

start_openrc() {
  cat > /etc/init.d/$SERVICE <<EOF
#!/sbin/openrc-run
name="orvo"
command="/usr/bin/env"
command_args="python3 $APP_DIR/orvo.py"
directory="$APP_DIR"
command_background=true
pidfile="/run/$SERVICE.pid"
set -a
. $ENV_FILE
set +a
EOF
  chmod 755 /etc/init.d/$SERVICE
  rc-update add $SERVICE default >/dev/null 2>&1 || true
  rc-service $SERVICE restart
  say "openrc service '$SERVICE' started"
}

start_nohup() {
  set -a; . "$ENV_FILE"; set +a
  pkill -f "$APP_DIR/orvo.py" 2>/dev/null || true
  ( cd "$APP_DIR" && nohup python3 "$APP_DIR/orvo.py" >> "$APP_DIR/orvo.log" 2>&1 & )
  say "started with nohup, log at $APP_DIR/orvo.log"
}

need_root
install_python
install_files
write_env
if [ ! -s "$ENV_FILE" ]; then
  say "warning: $ENV_FILE is empty. Fill in TELEGRAM_BOT_TOKEN and OWNER_CHAT_ID, then restart."
fi
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  start_systemd
elif command -v rc-service >/dev/null 2>&1; then
  start_openrc
else
  start_nohup
fi
say "done. logs: journalctl -u $SERVICE -f  (or $APP_DIR/orvo.log)"
