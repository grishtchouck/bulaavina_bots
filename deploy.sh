#!/usr/bin/env bash
# Автообновление: подтягивает main с GitHub и перезапускает ботов, у которых что-то изменилось.
# Запускается systemd-таймером раз в минуту (см. install-autodeploy.sh), вручную тоже можно:
#   bash /opt/bulaavina_bots/deploy.sh
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRANCH="${DEPLOY_BRANCH:-main}"
cd "$REPO_DIR" || exit 1

log() { echo "[deploy $(date '+%F %T')] $*"; }

# не запускаться второй раз, если предыдущий прогон ещё идёт
exec 9>/run/bulaavina-deploy.lock
flock -n 9 || exit 0

if ! timeout 60 git fetch -q origin "$BRANCH"; then
  log "git fetch не удался (нет связи с GitHub?), попробую в следующий раз"
  exit 0
fi

OLD=$(git rev-parse HEAD)
NEW=$(git rev-parse "origin/$BRANCH")
[[ "$OLD" == "$NEW" ]] && exit 0

log "обновляюсь ${OLD:0:7} → ${NEW:0:7}"
CHANGED=$(git diff --name-only "$OLD" "$NEW")

# только fast-forward: если на сервере кто-то правил отслеживаемые файлы руками, молча не затираем
if ! git merge --ff-only -q "origin/$BRANCH"; then
  log "ОШИБКА: git merge --ff-only не прошёл. Скорее всего, на сервере вручную изменены файлы из репозитория (git status). Автообновление остановлено до исправления."
  exit 1
fi

for dir in */; do
  bot="${dir%/}"
  [[ -f "$bot/bot/main.py" ]] || continue
  grep -q "^$bot/" <<<"$CHANGED" || continue          # у этого бота ничего не менялось

  if ! systemctl cat "$bot.service" >/dev/null 2>&1; then
    log "$bot изменился, но сервис $bot не установлен — пропускаю"
    continue
  fi

  if grep -q "^$bot/requirements.txt$" <<<"$CHANGED"; then
    log "$bot: ставлю новые зависимости"
    "$bot/.venv/bin/pip" install -q -r "$bot/requirements.txt" || log "$bot: pip install завершился с ошибкой"
  fi

  log "$bot: перезапускаю"
  systemctl restart "$bot"
  sleep 3
  if systemctl is-active -q "$bot"; then
    log "$bot: работает"
  else
    log "ОШИБКА: $bot не запустился, смотри: journalctl -u $bot -n 50"
  fi
done

# если менялся сам скрипт установки/деплоя или сервисы — это ручное действие
if grep -qE '^(install\.sh|install-autodeploy\.sh)$' <<<"$CHANGED"; then
  log "внимание: изменился install.sh / install-autodeploy.sh — при необходимости запусти его вручную"
fi
log "готово"
