#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_PATH="$APP_DIR/desklink"
CFG_PATH="$APP_DIR/config.json"

if [[ ! -f "$CFG_PATH" && -f "$APP_DIR/config.example.json" ]]; then
  cp "$APP_DIR/config.example.json" "$CFG_PATH"
  chmod 600 "$CFG_PATH"
  echo "Utworzono $CFG_PATH — uzupelnij dane brokera MQTT."
fi

UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/desklink.service" << EOF
[Unit]
Description=DeskLink Home Assistant Agent
PartOf=graphical-session.target
After=graphical-session.target network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStart=${BIN_PATH}
Restart=always
RestartSec=2

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now desklink.service

echo "DeskLink zainstalowany i uruchomiony jako systemd --user service!"
echo "Opcjonalnie (dla odczytu RAPL power_w bez roota): sudo chmod a+r /sys/class/powercap/intel-rapl*/energy_uj"
