#!/usr/bin/env bash
# Ежедневный бэкап базы (в ней заявки, пожелания и пары).
# Установка в cron:
#   crontab -e
#   15 3 * * * /home/user/backup.sh >> /home/user/backup.log 2>&1
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DB="${DB_PATH:-$APP_DIR/santa.db}"
KEEP=14   # сколько последних копий хранить

[[ -f "$DB" ]] || { echo "База не найдена: $DB"; exit 1; }

mkdir -p "$APP_DIR/backups"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT="$APP_DIR/backups/santa-$STAMP.db"
[[ -e "$OUT" ]] && OUT="$APP_DIR/backups/santa-$STAMP-$$.db"   # два запуска в одну секунду

# .backup — безопасно копирует даже при работающем боте (WAL)
sqlite3 "$DB" ".backup '$OUT'" 2>/dev/null || cp "$DB" "$OUT"

ls -1t "$APP_DIR"/backups/santa-*.db | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "$(date '+%F %T') бэкап готов: $(basename "$OUT") ($(du -h "$OUT" | cut -f1))"
