#!/usr/bin/env bash
# Backup kamili: SQLite snapshot (salama bot ikiwa hewani) + .env + code ya app/
# Matumizi: bash backup_all.sh
set -euo pipefail
cd "$(dirname "$0")"

die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }

mkdir -p backups && chmod 700 backups
ts="$(date -u +%Y%m%d_%H%M%S)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
snap="$work/esim_bot.db"

say "1/4 Kuchukua snapshot salama ya SQLite (live)"
if docker compose exec -T esim-bot python - > "$snap" 2>/dev/null <<'PY'
import os, sqlite3, sys, tempfile
src = sqlite3.connect("/app/data/esim_bot.db", timeout=30.0)
fd, path = tempfile.mkstemp(prefix=".snap_", suffix=".db", dir="/app/data")
os.close(fd)
try:
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    with open(path, "rb") as f:
        sys.stdout.buffer.write(f.read())
finally:
    if os.path.exists(path):
        os.remove(path)
PY
then
  :
else
  [ -f data/esim_bot.db ] || die "Database haipo (data/esim_bot.db)."
  python3 - "$snap" <<'PY'
import sqlite3, sys
src = sqlite3.connect("data/esim_bot.db", timeout=30.0)
dst = sqlite3.connect(sys.argv[1])
src.backup(dst)
dst.close()
src.close()
PY
fi
[ -s "$snap" ] || die "Snapshot ya database imeshindwa."

say "2/4 Kukagua afya ya database snapshot (PRAGMA integrity_check)"
python3 - "$snap" <<'PY' || die "Database snapshot imeharibika!"
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
chk = c.execute("PRAGMA integrity_check").fetchone()[0]
if chk != "ok":
    print("INTEGRITY FAILED:", chk)
    sys.exit(1)
u = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
p = c.execute("SELECT COUNT(*) FROM products WHERE is_deleted=0").fetchone()[0]
o = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
s = c.execute("SELECT COUNT(*) FROM qr_stock WHERE status='AVAILABLE' AND disabled=0").fetchone()[0]
c.close()
print(f"OK | Users: {u} | Products: {p} | Orders: {o} | Available eSIM Stock: {s}")
PY

say "3/4 Kujumuisha .env na code ya app/"
[ -f .env ] && cp .env "$work/.env" || echo "Onyo: .env haipo."
[ -d app ] && tar --exclude='__pycache__' --exclude='*.pyc' -cf - app | tar -xf - -C "$work"

say "4/4 Kufunga faili la backup (.tar.gz)"
out="backups/esim_complete_${ts}.tar.gz"
tar -czf "$out" -C "$work" .
chmod 600 "$out"

# Hifadhi backup 15 za mwisho tu ili isijaze disk
ls -1t backups/esim_complete_*.tar.gz 2>/dev/null | tail -n +16 | xargs -r rm -f

echo "✅ BACKUP KAMILI IMEHIFADHIWA: $out ($(du -h "$out" | cut -f1))"
echo "⚠️  ITUNZE KWA SIRI: ina .env (BOT_TOKEN & Binance API keys) + DB + Code."
