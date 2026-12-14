#!/usr/bin/env bash
# Включает автообновление: раз в минуту сервер сам проверяет GitHub и обновляет ботов.
# Запускать один раз на сервере от root:
#   bash /opt/bulaavina_bots/install-autodeploy.sh
# Отключить:
#   systemctl disable --now bulaavina-deploy.timer
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[[ $EUID -eq 0 ]] || { echo "Запустите от root" >&2; exit 1; }
[[ -f "$REPO_DIR/deploy.sh" ]] || { echo "Не найден $REPO_DIR/deploy.sh" >&2; exit 1; }
command -v flock >/dev/null || { apt-get update -qq && apt-get install -y -qq util-linux >/dev/null; }

chmod +x "$REPO_DIR/deploy.sh"

cat > /etc/systemd/system/bulaavina-deploy.service <<EOF
[Unit]
Description=bulaavina_bots: подтянуть обновления из GitHub и перезапустить ботов
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=$REPO_DIR/deploy.sh
EOF

cat > /etc/systemd/system/bulaavina-deploy.timer <<EOF
[Unit]
Description=bulaavina_bots: автообновление раз в минуту

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now bulaavina-deploy.timer
echo -e "\033[32m✔\033[0m Автообновление включено."
echo "  Логи:   journalctl -u bulaavina-deploy -f"
echo "  Статус: systemctl list-timers bulaavina-deploy.timer"
