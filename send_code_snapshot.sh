#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

if [ ! -f .env ]; then
    echo "❌ .env haikupatikana kwenye $APP_DIR"
    exit 1
fi

while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
        ""|\#*) continue ;;
    esac
    if [[ "$line" == *=* ]]; then
        key="${line%%=*}"
        val="${line#*=}"
        key="$(printf '%s' "$key" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
        if [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            if [[ "$val" =~ ^\'(.*)\'$ ]]; then
                val="${BASH_REMATCH[1]}"
            elif [[ "$val" =~ ^\"(.*)\"$ ]]; then
                val="${BASH_REMATCH[1]}"
            fi
            export "$key=$val"
        fi
    fi
done < .env

BOT_TOKEN="${BOT_TOKEN:-}"
ADMIN_RAW="${ADMIN_IDS:-${ADMIN_ID:-}}"

if [ -z "$BOT_TOKEN" ] || [ -z "$ADMIN_RAW" ]; then
    echo "❌ BOT_TOKEN au ADMIN_IDS haipo kwenye .env"
    exit 1
fi

TS="$(date -u +%Y%m%d_%H%M%S)"
CONTAINER_FILE="/app/data/.code_snap_${TS}.txt"
HOST_OUT="$APP_DIR/data/.code_snap_${TS}.txt"

cleanup() {
    rm -f "$HOST_OUT" "${HOST_OUT}".part_* "${HOST_OUT}.meta" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> Inatengeneza Code Snapshot kamili..."
docker exec dukabot python -c "
from app.backup_utils import _build_code_txt
files_cnt, lines_cnt = _build_code_txt('${CONTAINER_FILE}')
print(f'{files_cnt}|{lines_cnt}')
" > "${HOST_OUT}.meta"

if [ ! -s "$HOST_OUT" ]; then
    echo "❌ Faili la snapshot halikutengenezwa kwenye $HOST_OUT"
    exit 1
fi

IFS='|' read -r FILES_CNT LINES_CNT < "${HOST_OUT}.meta"
rm -f "${HOST_OUT}.meta"

SIZE_BYTES="$(wc -c < "$HOST_OUT")"
MAX_BYTES=$((48 * 1024 * 1024))

send_doc() {
    local file_path="$1"
    local caption_txt="$2"
    for raw_id in $(printf '%s' "$ADMIN_RAW" | tr ',' ' '); do
        admin_id="$(printf '%s' "$raw_id" | tr -d '[:space:]')"
        [ -z "$admin_id" ] && continue
        curl -sS -X POST -K - \
            -F "chat_id=${admin_id}" \
            -F "document=@${file_path}" \
            -F "caption=${caption_txt}" \
            <<< "url = \"https://api.telegram.org/bot${BOT_TOKEN}/sendDocument\"" >/dev/null
    done
}

if [ "$SIZE_BYTES" -le "$MAX_BYTES" ]; then
    echo "==> Inatuma Telegram (Faili ${FILES_CNT}, Mistari ${LINES_CNT}, Bytes ${SIZE_BYTES})..."
    send_doc "$HOST_OUT" "📦 DukaBot Full Code Snapshot (${TS} UTC) — Files: ${FILES_CNT}, Lines: ${LINES_CNT}"
    echo "✅ Imetumwa kikamilifu kwenye Telegram!"
else
    echo "==> Faili ni kubwa (${SIZE_BYTES} bytes); linagawanywa..."
    split -b "$MAX_BYTES" -d -a 2 "$HOST_OUT" "${HOST_OUT}.part_"
    idx=1
    for part in "${HOST_OUT}".part_*; do
        [ -f "$part" ] || continue
        part_out="${APP_DIR}/data/dukabot_code_${TS}_part${idx}.txt"
        mv "$part" "$part_out"
        send_doc "$part_out" "📦 DukaBot Code Snapshot Part ${idx} (${TS} UTC)"
        rm -f "$part_out"
        idx=$((idx + 1))
    done
    echo "✅ Sehemu zote zimetumwa Telegram!"
fi
