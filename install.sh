#!/usr/bin/env bash
set -euo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

echo "=============================================="
echo "   🚀 Global Digital Store — Docker Installer"
echo "=============================================="

# 1) Hakikisha ni root
if [ "$(id -u)" -ne 0 ]; then
    echo "❌ Endesha kama root (mfano: sudo bash install.sh)"
    exit 1
fi

# 2) Kagua zana za msingi
for pkg in curl tar ca-certificates; do
    if ! command -v "$pkg" >/dev/null 2>&1; then
        echo "==> Inasakinisha zana za msingi (curl, tar, ca-certificates)..."
        apt-get update -y
        apt-get install -y ca-certificates curl gnupg tar
        break
    fi
done

# 3) Kagua na kusakinisha Docker kiotomatiki kama haipo
if ! command -v docker >/dev/null 2>&1; then
    echo "==> Docker haipo. Inasakinisha Docker kiotomatiki..."
    curl -fsSL https://get.docker.com | sh
fi

# 4) Hakikisha Docker daemon inafanya kazi
if ! docker info >/dev/null 2>&1; then
    echo "==> Inawasha Docker service..."
    systemctl enable --now docker 2>/dev/null || service docker start
    sleep 2
fi
echo "✅ Docker iko sawa: $(docker --version)"

# 5) Kagua na kusakinisha Docker Compose plugin kama haipo
if ! docker compose version >/dev/null 2>&1; then
    echo "==> Inasakinisha docker-compose-plugin..."
    apt-get update -y && apt-get install -y docker-compose-plugin
fi
echo "✅ Docker Compose iko sawa: $(docker compose version)"

# 6) Hakikisha mafaili ya Docker yapo
if [ ! -f "$APP_DIR/Dockerfile" ] || [ ! -f "$APP_DIR/docker-compose.yml" ]; then
    echo "❌ Dockerfile au docker-compose.yml haikupatikana kwenye $APP_DIR"
    exit 1
fi

echo ""
echo "Chagua aina ya usakinishaji:"
echo "  1) 🆕 New Install (VPS mpya — BOT_TOKEN & ADMIN_IDS tu)"
echo "  2) ♻️  Restore Backup (Tumia data/ & env.enc/.env zilizopo au fungua backup .tar.gz)"
echo ""
read -rp "Chagua [1 au 2]: " MODE

mkdir -p "$APP_DIR/data"

if [ "$MODE" = "1" ]; then
    echo ""
    echo "==> 🆕 NEW INSTALL"
    read -rp "Weka BOT_TOKEN (kutoka @BotFather): " BOT_TOKEN
    read -rp "Weka ADMIN_IDS (Telegram User ID yako): " ADMIN_IDS
    read -rsp "Weka BACKUP_PASSPHRASE (>=12 herufi; bonyeza Enter itengeneze nenosiri imara kiotomatiki): " BKP_PASS
    echo ""

    if [ -z "$BOT_TOKEN" ] || [ -z "$ADMIN_IDS" ]; then
        echo "❌ BOT_TOKEN na ADMIN_IDS haziwezi kuwa tupu."
        exit 1
    fi

    AUTO_GEN_PASS=0
    if [ -z "$BKP_PASS" ]; then
        BKP_PASS="$(tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32 || true)"
        AUTO_GEN_PASS=1
    elif [ "${#BKP_PASS}" -lt 12 ]; then
        echo "⚠️ ONYO: Passphrase fupi (<12 herufi). Inashauriwa kutumia angalau herufi 12+."
    fi

    cat <<ENVEOF > "$APP_DIR/.env"
BOT_TOKEN=${BOT_TOKEN}
ADMIN_IDS=${ADMIN_IDS}
ENVEOF
    if [ -n "$BKP_PASS" ]; then
        if printf '%s' "$BKP_PASS" | grep -q "'"; then
            ESCAPED_PASS="$(printf '%s' "$BKP_PASS" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\$/\\$/g')"
            printf 'BACKUP_PASSPHRASE="%s"\n' "$ESCAPED_PASS" >> "$APP_DIR/.env"
        else
            printf "BACKUP_PASSPHRASE='%s'\n" "$BKP_PASS" >> "$APP_DIR/.env"
        fi
    fi
    if [ "$AUTO_GEN_PASS" -eq 1 ]; then
        echo "🔐 BACKUP_PASSPHRASE imara imetengenezwa kiotomatiki (IHIFADHI SEHEMU SALAMA):"
        echo "    $BKP_PASS"
    fi
    chmod 600 "$APP_DIR/.env"
    echo "✅ .env imeundwa. Mipangilio mingine yote weka ndani ya Telegram (/admin -> Setup)."

elif [ "$MODE" = "2" ]; then
    echo ""
    echo "==> ♻️  RESTORE BACKUP INSTALL"
    read -rp "Njia ya faili la backup (.tar.gz) [Bonyeza Enter kama data/ & env.enc/.env tayari zipo hapa]: " BKP_PATH

    if [ -n "$BKP_PATH" ]; then
        if [ ! -f "$BKP_PATH" ]; then
            echo "❌ Faili halijapatikana: $BKP_PATH"
            exit 1
        fi
        # Kinga dhidi ya path traversal na symlink/hardlink hasidi kwenye tar archive
        if tar -tzf "$BKP_PATH" | grep -Eq '(^/|^\.\./|/\.\./|/\.\.$)'; then
            echo "❌ Backup archive ina njia zisizo salama. Imesimamishwa."
            exit 1
        fi
        if tar -tvzf "$BKP_PATH" | grep -Eq '^[^-d]'; then
            echo "❌ Backup archive ina symlink/hardlink zisizoruhusiwa. Imesimamishwa."
            exit 1
        fi
        # Simamisha bot kama ipo live & hifadhi data ya zamani NJE ya $APP_DIR isivuje kwenye backups
        docker compose down 2>/dev/null || true
        if [ -f "$APP_DIR/data/esim_bot.db" ]; then
            OLD_DATA="$(dirname "$APP_DIR")/dukabot_data_old_$(date +%Y%m%d_%H%M%S)"
            mv "$APP_DIR/data" "$OLD_DATA"
            mkdir -p "$APP_DIR/data"
            echo "📦 Data ya zamani imehifadhiwa NJE ya folda ya bot: $OLD_DATA"
        fi
        echo "==> Inafungua backup: $BKP_PATH"
        tar --no-same-owner --no-same-permissions -xzf "$BKP_PATH" -C "$APP_DIR"
    fi

    # Simamisha bot & safisha WAL/SHM na pickle ya zamani hata kama mtumiaji alifungua tar kabla ya install.sh
    docker compose down 2>/dev/null || true
    rm -f "$APP_DIR/data/esim_bot.db-wal" "$APP_DIR/data/esim_bot.db-shm"
    if [ -f "$APP_DIR/data/bot_persistence.pickle" ]; then
        mv "$APP_DIR/data/bot_persistence.pickle" "$(dirname "$APP_DIR")/dukabot_pickle_old_$(date +%Y%m%d_%H%M%S).pickle"
    fi

    # Fungua faili zilizosimbwa (env.enc / .redeem_secret.enc / esim_bot.db.enc) kwa pamoja (atomic)
    if [ -f "$APP_DIR/env.enc" ] || [ -f "$APP_DIR/data/.redeem_secret.enc" ] || [ -f "$APP_DIR/data/esim_bot.db.enc" ]; then
        echo ""
        echo "🔐 Backup hii imesimbwa (env.enc / .redeem_secret.enc / esim_bot.db.enc)."
        echo "==> Inaandaa zana ya kufungua siri..."
        docker build -q -t dukabot-decrypt "$APP_DIR" >/dev/null
        DECRYPT_OK=0
        for attempt in 1 2 3; do
            read -rsp "Weka BACKUP_PASSPHRASE yako (jaribio $attempt/3): " BKP_PASS
            echo ""
            if [ -z "$BKP_PASS" ]; then
                echo "⚠️ Passphrase haiwezi kuwa tupu."
                continue
            fi
            export BKP_PASS
            STEP_OK=1
            rm -f "$APP_DIR/.env.tmp" "$APP_DIR/data/.redeem_secret.tmp" "$APP_DIR/data/esim_bot.db.tmp"
            if [ -f "$APP_DIR/env.enc" ]; then
                if ! docker run --rm -i -e BKP_PASS dukabot-decrypt python -c \
                    "import os,sys; from app.envcrypt import decrypt_bytes; from app.backup_utils import _dotenv_quote; raw=decrypt_bytes(sys.stdin.buffer.read(), os.environ['BKP_PASS']).decode('utf-8'); lines=[l for l in raw.splitlines() if not l.strip().startswith('BACKUP_PASSPHRASE=')]; lines.append('BACKUP_PASSPHRASE='+_dotenv_quote(os.environ['BKP_PASS'])); sys.stdout.buffer.write(('\\n'.join(lines)+'\\n').encode('utf-8'))" \
                    < "$APP_DIR/env.enc" > "$APP_DIR/.env.tmp" 2>/dev/null; then
                    STEP_OK=0
                fi
            fi
            if [ "$STEP_OK" -eq 1 ] && [ -f "$APP_DIR/data/.redeem_secret.enc" ]; then
                if ! docker run --rm -i -e BKP_PASS dukabot-decrypt python -c \
                    "import os,sys; from app.envcrypt import decrypt_bytes; sys.stdout.buffer.write(decrypt_bytes(sys.stdin.buffer.read(), os.environ['BKP_PASS']))" \
                    < "$APP_DIR/data/.redeem_secret.enc" > "$APP_DIR/data/.redeem_secret.tmp" 2>/dev/null; then
                    STEP_OK=0
                fi
            fi
            if [ "$STEP_OK" -eq 1 ] && [ -f "$APP_DIR/data/esim_bot.db.enc" ]; then
                if ! docker run --rm -i -e BKP_PASS dukabot-decrypt python -c \
                    "import os,sys; from app.envcrypt import decrypt_bytes; sys.stdout.buffer.write(decrypt_bytes(sys.stdin.buffer.read(), os.environ['BKP_PASS']))" \
                    < "$APP_DIR/data/esim_bot.db.enc" > "$APP_DIR/data/esim_bot.db.tmp" 2>/dev/null; then
                    STEP_OK=0
                elif ! docker run --rm -i dukabot-decrypt python -c \
                    "import sqlite3,sys,tempfile,os; data=sys.stdin.buffer.read(); fd,p=tempfile.mkstemp(suffix='.db',dir='/tmp'); os.close(fd); open(p,'wb').write(data); c=sqlite3.connect(p); ok=c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'; c.close(); os.remove(p); sys.exit(0 if ok else 1)" \
                    < "$APP_DIR/data/esim_bot.db.tmp" 2>/dev/null; then
                    echo "❌ Database iliyofunguliwa imeharibika (PRAGMA integrity_check imeshindwa)."
                    STEP_OK=0
                fi
            fi
            unset BKP_PASS
            if [ "$STEP_OK" -eq 1 ]; then
                if [ -f "$APP_DIR/.env.tmp" ]; then
                    mv "$APP_DIR/.env.tmp" "$APP_DIR/.env"
                    chmod 600 "$APP_DIR/.env"
                    rm -f "$APP_DIR/env.enc"
                fi
                if [ -f "$APP_DIR/data/.redeem_secret.tmp" ]; then
                    mv "$APP_DIR/data/.redeem_secret.tmp" "$APP_DIR/data/.redeem_secret"
                    chmod 600 "$APP_DIR/data/.redeem_secret"
                    rm -f "$APP_DIR/data/.redeem_secret.enc"
                fi
                if [ -f "$APP_DIR/data/esim_bot.db.tmp" ]; then
                    if [ -f "$APP_DIR/data/esim_bot.db" ]; then
                        cp "$APP_DIR/data/esim_bot.db" "$(dirname "$APP_DIR")/dukabot_db_before_restore_$(date +%Y%m%d_%H%M%S).db"
                    fi
                    rm -f "$APP_DIR/data/esim_bot.db-wal" "$APP_DIR/data/esim_bot.db-shm"
                    mv "$APP_DIR/data/esim_bot.db.tmp" "$APP_DIR/data/esim_bot.db"
                    chmod 600 "$APP_DIR/data/esim_bot.db"
                    rm -f "$APP_DIR/data/esim_bot.db.enc"
                fi
                DECRYPT_OK=1
                echo "✅ Siri na database zimefunguliwa kwa usalama!"
                break
            else
                rm -f "$APP_DIR/.env.tmp" "$APP_DIR/data/.redeem_secret.tmp" "$APP_DIR/data/esim_bot.db.tmp"
                echo "❌ Passphrase si sahihi. Jaribu tena."
            fi
        done
        docker rmi dukabot-decrypt >/dev/null 2>&1 || true
        if [ "$DECRYPT_OK" -ne 1 ]; then
            echo "❌ Imeshindwa kufungua backup iliyosimbwa baada ya majaribio 3."
            exit 1
        fi
    fi

    if [ -f "$APP_DIR/data/esim_bot.db" ] && [ ! -f "$APP_DIR/data/.redeem_secret" ]; then
        if ! grep -Eq '^REDEEM_SECRET=.{32,}' "$APP_DIR/.env" 2>/dev/null; then
            echo "⚠️ ONYO MUHIMU: data/.redeem_secret na REDEEM_SECRET hazikupatikana!"
            echo "   Redeem codes za zamani na Binance API keys zilizosimbwa zinaweza zisifunguke."
        fi
    fi

    if [ ! -f "$APP_DIR/.env" ]; then
        echo "⚠️ .env haikupatikana. Ingiza BOT_TOKEN na ADMIN_IDS:"
        read -rp "BOT_TOKEN: " BOT_TOKEN
        read -rp "ADMIN_IDS: " ADMIN_IDS
        cat <<ENVEOF > "$APP_DIR/.env"
BOT_TOKEN=${BOT_TOKEN}
ADMIN_IDS=${ADMIN_IDS}
ENVEOF
    fi
    chmod 600 "$APP_DIR/.env"
    echo "✅ Backup imerudishwa."
else
    echo "❌ Chaguo si sahihi. Endesha tena: bash install.sh"
    exit 1
fi

# 7) Rekebisha ownership kwa ajili ya Docker non-root user (10001:10001)
chown -R 10001:10001 "$APP_DIR/data"
chmod 700 "$APP_DIR/data"

# 8) Jenga na washa Container
echo ""
echo "==> Inajenga na kuwasha Bot ndani ya Docker..."
docker compose up -d --build
sleep 5

echo ""
echo "==> Hali ya Container:"
docker compose ps
echo ""
echo "==> Logs za mwisho:"
docker compose logs --tail=12
echo ""
echo "✅ TAYARI! Bot inafanya kazi ndani ya Docker. Fungua Telegram tuma /start au /admin."
