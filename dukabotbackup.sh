#!/usr/bin/env bash
set -euo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
trap 'rm -f "$APP_DIR/data/.esim_backup_cli.db" "$APP_DIR/data/.cli_full_bundle.tar.gz"' EXIT
cd "$APP_DIR"
TS="$(date -u +%Y%m%d_%H%M%S)"

echo "=========================================="
echo "   📦 Pack DukaBot Bundle for New VPS"
echo "=========================================="
echo "  1) 🆕 New Install Bundle (Code + Installer pekee — salama, haina siri)"
echo "  2) ♻️  Full Migration Bundle (Code + DB + .env + .redeem_secret ZIMESIMBWA)"
echo ""
read -rp "Chagua [1 au 2]: " PMODE

BKP_HOME="${HOME:-/root}"
if [ "$PMODE" = "1" ]; then
    OUT="${BKP_HOME}/dukabot_new_${TS}.tar.gz"
    LABEL="🆕 New Install Bundle (Code + install.sh)"
    tar \
        --exclude='./data' \
        --exclude='./data.old*' \
        --exclude='./dukabot_*' \
        --exclude='./backups' \
        --exclude='./.git' \
        --exclude='./.env' \
        --exclude='./.env.*' \
        --exclude='**/__pycache__' \
        --exclude='*.pyc' \
        --exclude='*.db' \
        --exclude='*.enc' \
        --exclude='*.pickle' \
        --exclude='redeem_codes_*' \
        --exclude='./.pytest_cache' \
        --exclude='*.log' \
        --exclude='*.bak' \
        --exclude='*.bak_*' \
        --exclude='*.zip' \
        --exclude='*.tgz' \
        --exclude='*.sqlite*' \
        --exclude='*.db-wal' \
        --exclude='*.db-shm' \
        --exclude='*.pickle*' \
        --exclude='./bundle_*.txt' \
        --exclude='./large_*.txt' \
        -czf "$OUT" .
    chmod 600 "$OUT"
elif [ "$PMODE" = "2" ]; then
    OUT="${BKP_HOME}/dukabot_full_${TS}.tar.gz"
    LABEL="♻️ Full Migration Bundle (AES-256-GCM Encrypted)"

    if ! docker compose ps --services --status running 2>/dev/null | grep -qx "esim-bot"; then
        echo "❌ Container 'esim-bot' haifanyi kazi. Iwashe kwanza: docker compose up -d"
        exit 1
    fi

    BKP_PASS="$(docker compose exec -T esim-bot printenv BACKUP_PASSPHRASE 2>/dev/null | tr -d '\r' || true)"
    if [ -z "$BKP_PASS" ]; then
        echo "⚠️ BACKUP_PASSPHRASE haipo kwenye .env."
        echo "   Kwa usalama (H4), weka nenosiri la kusimba .env, .redeem_secret, na database:"
        read -rsp "Weka Passphrase ya backup hii: " BKP_PASS
        echo ""
        if [ -z "$BKP_PASS" ]; then
            echo "❌ Passphrase haiwezi kuwa tupu kwa Full Backup."
            exit 1
        fi
    fi

    echo "==> Inatengeneza snapshot salama & kusimba ndani ya Docker..."
    export BKP_PASS
    docker compose exec -T -e BKP_PASS esim-bot python -c '
import os, sqlite3
from app.backup_utils import _build_full_backup
db_path = os.getenv("DB_PATH", "/app/data/esim_bot.db")
snap = "/app/data/.esim_backup_cli.db"
out = "/app/data/.cli_full_bundle.tar.gz"
src = sqlite3.connect(db_path, timeout=30.0)
dst = sqlite3.connect(snap)
try:
    src.backup(dst)
    chk = dst.execute("PRAGMA integrity_check").fetchone()[0]
    assert chk == "ok", f"Integrity check failed: {chk}"
finally:
    dst.close()
    src.close()
try:
    has_enc = _build_full_backup(snap, out, os.environ["BKP_PASS"], True)
    assert has_enc, "Encryption did not run"
finally:
    if os.path.exists(snap):
        os.remove(snap)
'
    unset BKP_PASS
    mv "$APP_DIR/data/.cli_full_bundle.tar.gz" "$OUT"
    chmod 600 "$OUT"
else
    echo "❌ Chaguo si sahihi."
    exit 1
fi

SIZE="$(du -h "$OUT" | cut -f1)"
echo "✅ Faili tayari: $OUT ($SIZE)"
if [ -n "${RCLONE_REMOTE:-}" ] && command -v rclone >/dev/null 2>&1; then
    echo "==> Inapakia off-site backup kwenda ${RCLONE_REMOTE}..."
    rclone copy "$OUT" "$RCLONE_REMOTE" && echo "✅ Off-site backup imepakiwa!" || echo "⚠️ Off-site upload failed."
fi

if [ -f "$APP_DIR/.env" ]; then
    read -rp "Ungependa nitume faili hili kwenye Telegram yako sasa? [Y/n]: " SEND_TG
    SEND_TG="${SEND_TG:-Y}"
    if [[ "$SEND_TG" =~ ^[Yy]$ ]]; then
        eval "$(python3 -c '
import os, shlex
p = os.path.join(os.getcwd(), ".env")
tok = aid = ""
for line in open(p, encoding="utf-8", errors="ignore"):
    s = line.strip()
    if s.startswith("BOT_TOKEN=") and not tok:
        tok = s.split("=", 1)[1].strip().strip("\"\x27")
    elif (s.startswith("ADMIN_IDS=") or s.startswith("ADMIN_ID=")) and not aid:
        aid = s.split("=", 1)[1].strip().strip("\"\x27").split(",")[0].strip()
print(f"TOKEN={shlex.quote(tok)}")
print(f"CHAT_ID={shlex.quote(aid)}")
')"
        OUT_BYTES="$(wc -c < "$OUT")"
        if [ "$OUT_BYTES" -gt 51380224 ]; then
            echo "⚠️ Faili linazidi 49 MB (kikomo cha Telegram). Lichukue moja kwa moja kwenye VPS: $OUT"
        elif [ -n "$TOKEN" ] && [ -n "$CHAT_ID" ]; then
            echo "==> Inatuma faili kwenda Telegram (ID: $CHAT_ID)..."
            RESP="$(curl -4 -sS -K - \
                -F "chat_id=${CHAT_ID}" \
                -F "document=@${OUT}" \
                -F "caption=${LABEL} (${SIZE}) — Restore kwenye VPS mpya: mkdir -p ~/dukabot && tar -xzf /root/$(basename "$OUT") -C ~/dukabot && cd ~/dukabot && bash install.sh" \
                <<< "url = \"https://api.telegram.org/bot${TOKEN}/sendDocument\"")"
            if echo "$RESP" | grep -q '"ok":true'; then
                echo "✅ Limetumwa kwenye Telegram yako!"
            else
                echo "⚠️ Imeshindwa kutuma Telegram: $RESP"
            fi
        else
            echo "⚠️ BOT_TOKEN au ADMIN_ID haikupatikana kwenye .env."
        fi
    fi
fi
