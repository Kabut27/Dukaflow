#!/usr/bin/env bash
# Full backup = database snapshot + .env  ->  backups/esim_full_<time>.tar.gz
# Safe while the bot is running. Keep the file PRIVATE (it contains your secrets).
# Usage: bash backup_full.sh
set -euo pipefail
cd "$(dirname "$0")"
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

mkdir -p backups && chmod 700 backups
ts="$(date -u +%Y%m%d_%H%M%S)"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
snap="$work/esim_bot.db"

# 1) consistent snapshot: through the running container, else straight from data/
if docker compose exec -T esim-bot python - > "$snap" 2>/dev/null <<'PY'
import sqlite3, sys, tempfile, os
src = sqlite3.connect("/app/data/esim_bot.db")
fd, path = tempfile.mkstemp(suffix=".db", dir="/tmp"); os.close(fd)
dst = sqlite3.connect(path)
src.backup(dst); dst.close(); src.close()
sys.stdout.buffer.write(open(path, "rb").read()); os.remove(path)
PY
then
  :
else
  [ -f data/esim_bot.db ] || die "Database haipo (data/esim_bot.db)."
  command -v python3 >/dev/null 2>&1 || die "Container haiko hewani na python3 haipo kwenye VPS."
  python3 - "$snap" <<'PY'
import sqlite3, sys
src = sqlite3.connect("data/esim_bot.db")
dst = sqlite3.connect(sys.argv[1])
src.backup(dst); dst.close(); src.close()
PY
fi
[ -s "$snap" ] || die "Snapshot ya database imeshindwa."

# 2) bundle with .env
[ -f .env ] && cp .env "$work/.env" || echo "Onyo: .env haipo, backup itakuwa na database pekee."
out="backups/esim_full_${ts}.tar.gz"
tar -czf "$out" -C "$work" $(cd "$work" && ls -A)
chmod 600 "$out"
ls -1t backups/esim_full_*.tar.gz | tail -n +15 | xargs -r rm -f
echo "Backup kamili imehifadhiwa: $out ($(du -h "$out" | cut -f1))"
echo "Itunze kwa siri: ina BOT_TOKEN na Binance API secret."
