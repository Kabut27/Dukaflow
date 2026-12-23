#!/usr/bin/env bash
# Restore on a NEW (or the same) VPS and start the bot.
# Usage:  bash restore.sh esim_full_XXXX.tar.gz      (database + .env)
#         bash restore.sh esim_bot_backup_XXXX.db    (database only; .env must already exist)
set -euo pipefail
cd "$(dirname "$0")"
say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

src="${1:-}"
[ -n "$src" ] && [ -f "$src" ] || die "Tumia: bash restore.sh <faili la backup (.tar.gz au .db)>"

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
case "$src" in
  *.tar.gz|*.tgz) tar -xzf "$src" -C "$work" ;;
  *.db)           cp "$src" "$work/esim_bot.db" ;;
  *)              die "Aina ya faili haitambuliki (inapaswa kuwa .tar.gz au .db)" ;;
esac
[ -f "$work/esim_bot.db" ] || die "Faili halina esim_bot.db ndani yake."

# Telegram full backup with BACKUP_PASSPHRASE: the .env is encrypted (env.enc)
if [ -f "$work/env.enc" ] && [ ! -f "$work/.env" ]; then
  command -v python3 >/dev/null 2>&1 || die "python3 inahitajika kufungua env.enc (pip install cryptography)."
  say "Kufungua env.enc (utaulizwa BACKUP_PASSPHRASE)"
  python3 tools/decrypt_env.py "$work/env.enc" > "$work/.env" || die "Imeshindwa kufungua env.enc (nenosiri baya au 'pip install cryptography')."
fi

if command -v python3 >/dev/null 2>&1; then
  python3 - "$work/esim_bot.db" <<'PY' || die "Database imeharibika (integrity check imeshindwa)."
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
c.execute("SELECT COUNT(*) FROM orders"); c.close()
sys.exit(0 if ok else 1)
PY
else
  echo "Onyo: python3 haipo, nimeruka ukaguzi wa database."
fi

command -v docker >/dev/null 2>&1 || { say "Kusakinisha Docker"; curl -fsSL https://get.docker.com | sh; }

if [ -f "$work/.env" ]; then
  if [ -f .env ]; then cp .env ".env.before_restore.$(date -u +%s)"; fi
  cp "$work/.env" .env
fi
[ -f .env ] || die ".env haipo. Tumia faili la .tar.gz, au tengeneza .env (cp .env.example .env) kisha run tena."
chmod 600 .env

# never run two copies of the bot at once (same token = Telegram conflict + double processing)
docker compose down >/dev/null 2>&1 || true

say "Kurudisha database"
mkdir -p data backups
ts_r="$(date -u +%s)"
[ -f data/esim_bot.db ] && mv data/esim_bot.db "data/esim_bot.db.before_restore.${ts_r}"
[ -f data/esim_bot.db-wal ] && mv data/esim_bot.db-wal "data/esim_bot.db.before_restore.${ts_r}-wal"
[ -f data/esim_bot.db-shm ] && mv data/esim_bot.db-shm "data/esim_bot.db.before_restore.${ts_r}-shm"
[ -f data/bot_persistence.pickle ] && mv data/bot_persistence.pickle "data/bot_persistence.pickle.before_restore.${ts_r}"
cp "$work/esim_bot.db" data/esim_bot.db
chown -R 10001:10001 data
chmod 700 data backups

say "Kuanzisha bot"
bash deploy.sh

cat <<MSG

Imekamilika. Mambo ya mwisho (muhimu):
 1) Binance → API Management → weka IP MPYA ya VPS hii kwenye "trusted IPs"
    (IP yako: run  curl ifconfig.me ).
 2) Hakikisha bot ya VPS ya zamani IMEZIMWA:  docker compose down
 3) Fungua /admin kwenye Telegram na uhakiki stock na oda.
MSG
