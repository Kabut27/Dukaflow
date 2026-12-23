#!/usr/bin/env bash
# Daily consistent backup of the SQLite database (safe while the bot is running).
# Writes to a .tmp file, verifies it, only THEN moves it into place and only THEN deletes old backups,
# so a failed run (0 bytes / corrupt) can never wipe your good backups. Keeps the last 14.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p backups
ts="$(date -u +%Y%m%d_%H%M%S)"
out="backups/esim_bot_${ts}.db"
tmp="${out}.tmp"
trap 'rm -f "$tmp"' EXIT

docker compose exec -T esim-bot python - <<'PY' > "$tmp"
import sqlite3, sys, tempfile, os
src = sqlite3.connect("/app/data/esim_bot.db")
fd, path = tempfile.mkstemp(suffix=".db", dir="/tmp"); os.close(fd)
dst = sqlite3.connect(path)
src.backup(dst)
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if ok != "ok":
    sys.exit("integrity_check failed: " + ok)
sys.stdout.buffer.write(open(path, "rb").read()); os.remove(path)
PY

[ -s "$tmp" ] || { echo "ERROR: backup is empty - old backups kept." >&2; exit 1; }
# SQLite files start with this 16-byte header
head -c 15 "$tmp" | grep -q "SQLite format 3" || { echo "ERROR: backup is not a SQLite file - old backups kept." >&2; exit 1; }
if command -v python3 >/dev/null 2>&1; then
  python3 - "$tmp" <<'PY' || { echo "ERROR: backup failed integrity_check - old backups kept." >&2; exit 1; }
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
sys.exit(0 if c.execute("PRAGMA integrity_check").fetchone()[0] == "ok" else 1)
PY
fi

chmod 600 "$tmp"
mv "$tmp" "$out"
trap - EXIT
ls -1t backups/esim_bot_*.db | tail -n +15 | xargs -r rm -f
echo "Backup saved: $out ($(du -h "$out" | cut -f1))"
