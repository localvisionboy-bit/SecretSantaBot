#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  🎄 Тайный Санта — установщик на Ubuntu / Debian
#
#  Что делает:
#    1. ставит python3-venv, если его нет
#    2. создаёт venv и ставит зависимости
#    3. спрашивает BOT_TOKEN и ADMIN_IDS, пишет .env (права 600)
#    4. генерирует и включает systemd-юнит с автозапуском
#    5. запускает бота и показывает статус
#
#  Запуск (из папки с santa_bot.py):
#      chmod +x deploy.sh && ./deploy.sh
#
#  Повторный запуск безопасен: обновит код, перезапустит сервис, .env не тронет.
# ═══════════════════════════════════════════════════════════════════
set -euo pipefail

APP_NAME="santa-bot"
SERVICE="/etc/systemd/system/${APP_NAME}.service"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="python3"

blue()  { printf "\033[1;36m%s\033[0m\n" "$*"; }
green() { printf "\033[1;32m%s\033[0m\n" "$*"; }
red()   { printf "\033[1;31m%s\033[0m\n" "$*"; }
die()   { red "✖ $*"; exit 1; }

[[ -f "$APP_DIR/santa_bot.py" ]] || die "Рядом со скриптом нет santa_bot.py. Положи файлы в одну папку."
[[ -f "$APP_DIR/requirements.txt" ]] || die "Не найден requirements.txt"

blue "▸ 1/5 Проверяю Python"
command -v "$PY" >/dev/null || die "Python 3 не найден: sudo apt install -y python3 python3-venv"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Нужен Python 3.9+, установлен $("$PY" -V 2>&1)"
green "  $("$PY" -V 2>&1)"

blue "▸ 2/5 Готовлю виртуальное окружение"
if [[ ! -d "$APP_DIR/venv" ]]; then
  "$PY" -m venv "$APP_DIR/venv" 2>/dev/null || {
    red "  нет модуля venv, ставлю..."
    sudo apt update -qq && sudo apt install -y python3-venv
    "$PY" -m venv "$APP_DIR/venv"
  }
fi
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
green "  зависимости установлены"

blue "▸ 3/5 Настройки"
if [[ -f "$APP_DIR/.env" ]]; then
  green "  .env уже есть — оставляю как есть"
  # shellcheck disable=SC1091
  set -a; source "$APP_DIR/.env"; set +a
else
  read -rp "  Токен от @BotFather: " TOKEN_IN
  [[ "$TOKEN_IN" == *:* ]] || die "Токен выглядит странно (ожидается вида 123456:AAH...)"
  read -rp "  Твой Telegram ID (узнать у @userinfobot): " ADMIN_IN
  cat > "$APP_DIR/.env" <<EOF
BOT_TOKEN=$TOKEN_IN
ADMIN_IDS=$ADMIN_IN
REQUIRE_APPROVAL=1
DB_PATH=$APP_DIR/santa.db
SHOW_RECIPIENT_NAME=1
EOF
  chmod 600 "$APP_DIR/.env"
  green "  .env создан"
fi

blue "▸ 4/5 Служба systemd"
RUN_USER="$(id -un)"
SUDO=""
[[ "$(id -u)" -eq 0 ]] || SUDO="sudo"

$SUDO tee "$SERVICE" >/dev/null <<EOF
[Unit]
Description=Secret Santa Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/santa_bot.py
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

$SUDO systemctl daemon-reload
$SUDO systemctl enable "$APP_NAME" >/dev/null 2>&1 || true
$SUDO systemctl restart "$APP_NAME"

blue "▸ 5/5 Проверка"
sleep 4
if $SUDO systemctl is-active --quiet "$APP_NAME"; then
  green "✔ Бот запущен и добавлен в автозагрузку"
  echo
  echo "  логи:    journalctl -u $APP_NAME -f"
  echo "  рестарт: sudo systemctl restart $APP_NAME"
  echo "  стоп:    sudo systemctl stop $APP_NAME"
  echo "  база:    $APP_DIR/santa.db"
  echo
  echo "  Дальше: открой бота в Telegram → должна появиться панель организатора."
else
  red "✖ Служба не поднялась. Вот что она говорит:"
  $SUDO journalctl -u "$APP_NAME" -n 25 --no-pager || true
  exit 1
fi
