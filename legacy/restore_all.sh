#!/usr/bin/env bash
# Kurestore backup ya esim_complete_*.tar.gz, esim_full_*.tar.gz, au *.db
# Matumizi:
#   bash restore_all.sh backups/esim_complete_XXXX.tar.gz          (DB + .env pekee)
#   bash restore_all.sh backups/esim_complete_XXXX.tar.gz --code   (DB + .env + code ya app/)
set -euo pipefail
cd "$(dirname "$0")"

die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }

src="${1:-}"
restore_code="${2:-}"
[ -n "$src" ] && [ -f "$src" ] || die "Tumia: bash restore_all.sh <faili.tar.gz au .db> [--code]"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

case "$src" in
  *.tar.gz|*.tgz) tar -xzf "$src" -C "$work" ;;
  *.db) cp "$src" "$work/esim_bot.db" ;;
  *) die "Faili lazima liwe .tar.gz au .db" ;;
esac

[ -f "$work/esim_bot.db" ] || die "esim_bot.db haipo ndani ya faili la backup."

if [ -f "$work/env.enc" ] && [ ! -f "$work/.env" ]; then
  say "Kufungua env.enc (utaulizwa BACKUP_PASSPHRASE)"
  python3 tools/decrypt_env.py "$work/env.enc" > "$work/.env" || die "Imeshindwa kufungua env.enc"
fi

say "Kukagua uadilifu wa database kabla ya kurestore"
python3 - "$work/esim_bot.db" <<'PY' || die "Database ya backup imeharibika!"
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
c.execute("SELECT COUNT(*) FROM orders")
c.close()
sys.exit(0 if ok else 1)
PY

ts="$(date -u +%Y%m%d_%H%M%S)"
say "Kusimamisha container ya bot hii pekee"
docker compose down >/dev/null 2>&1 || true

say "Kurudisha database (na kuhifadhi nakala ya iliyokuwepo)"
mkdir -p data backups
[ -f data/esim_bot.db ] && mv data/esim_bot.db "backups/pre_restore_${ts}.db"
[ -f data/esim_bot.db-wal ] && mv data/esim_bot.db-wal "backups/pre_restore_${ts}.db-wal"
[ -f data/esim_bot.db-shm ] && mv data/esim_bot.db-shm "backups/pre_restore_${ts}.db-shm"
[ -f data/bot_persistence.pickle ] && mv data/bot_persistence.pickle "backups/pre_restore_${ts}.pickle"
cp "$work/esim_bot.db" data/esim_bot.db
chown -R 10001:10001 data
chmod 700 data backups

if [ -f "$work/.env" ]; then
  [ -f .env ] && cp .env "backups/pre_restore_${ts}.env"
  cp "$work/.env" .env
  chmod 600 .env
fi

if [ "$restore_code" = "--code" ] && [ -d "$work/app" ]; then
  say "Kurudisha code ya app/ kutoka kwenye backup"
  [ -d app ] && mv app "backups/pre_restore_app_${ts}"
  cp -a "$work/app" app
fi

say "Kuanzisha upya bot"
docker compose up -d --build
sleep 5
docker compose ps
docker compose logs --tail=15
echo "✅ RESTORE IMEKAMILIKA!"
