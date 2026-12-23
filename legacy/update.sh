#!/usr/bin/env bash
# Usage:  bash update.sh [path/to/esim_binance_bot_v3.zip]
# Sasisha bot kutoka zip mpya: backup -> unzip -> build -> logs.
# .env, data/ na backups/ HAVIGUSIWI (hazimo ndani ya zip).
set -euo pipefail

say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

BOT_DIR="${BOT_DIR:-$HOME/esim_binance_bot}"
ZIP="${1:-$HOME/esim_binance_bot_v3.zip}"
TMP="/tmp/esim_update_$$"

[ -f "$ZIP" ] || die "Zip haipo: $ZIP  (tumia: bash update.sh /njia/ya/faili.zip)"
[ -d "$BOT_DIR" ] || die "Folda ya bot haipo: $BOT_DIR"
command -v unzip >/dev/null 2>&1 || die "unzip haipo. Run: apt-get install -y unzip"
command -v docker >/dev/null 2>&1 || die "Docker haijasakinishwa."

trap 'rm -rf "$TMP"' EXIT
rm -rf "$TMP" && mkdir -p "$TMP"
unzip -q -o "$ZIP" -d "$TMP"
SRC="$TMP/esim_binance_bot"
[ -f "$SRC/app/main.py" ] || die "Zip si sahihi: app/main.py haipo ndani yake."

if [ -f "$BOT_DIR/backup_full.sh" ]; then
  say "Backup salama kwanza"
  (cd "$BOT_DIR" && bash backup_full.sh) || echo "Onyo: backup imeshindwa, naendelea."
fi

say "Kunakili faili mpya (.env na data/ vinabaki kama vilivyo)"
cp -a "$SRC/." "$BOT_DIR/"
chmod +x "$BOT_DIR"/*.sh 2>/dev/null || true

say "Kujenga na kuanzisha bot"
cd "$BOT_DIR"
docker compose up -d --build

say "Logs za mwisho"
sleep 6
docker compose ps
docker compose logs --tail=15
