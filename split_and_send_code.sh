#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

PARTS="${1:-6}"
if ! printf '%s' "$PARTS" | grep -Eq '^[2-9]$|^10$'; then
    echo "⚠️ Idadi ya sehemu iwe kati ya 2 na 10 (mfano: 6). Inatumia 6."
    PARTS=6
fi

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

CONTAINER_NAME="${CONTAINER_NAME:-dukabot}"
if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER_NAME"; then
    echo "❌ Container '$CONTAINER_NAME' haipo au haiwaki."
    exit 1
fi

TS="$(date -u +%Y%m%d_%H%M%S)"
CONTAINER_FILE="/app/data/.code_full_${TS}.txt"
HOST_FULL="$APP_DIR/data/.code_full_${TS}.txt"
WORK_DIR="$APP_DIR/data/.code_parts_${TS}"

cleanup() {
    rm -rf "$WORK_DIR" "$HOST_FULL" 2>/dev/null || true
}
trap cleanup EXIT

mkdir -p "$WORK_DIR"

echo "==> 1/3 Inazalisha Full Code Snapshot ndani ya container..."
docker exec -e SNAP_OUT="$CONTAINER_FILE" "$CONTAINER_NAME" python -c "
import os
from app.backup_utils import _build_code_txt
files_cnt, lines_cnt = _build_code_txt(os.environ['SNAP_OUT'])
print(f'{files_cnt}|{lines_cnt}')
"

if [ ! -s "$HOST_FULL" ]; then
    echo "❌ Full snapshot haikutengenezwa."
    exit 1
fi

echo "==> 2/3 Inagawa kwa Smart Way (kila faili linabaki zima bila kukatwa katikati)..."
python3 - <<PYEOF
import os, re, sys

full_path = ${HOST_FULL@Q}
out_dir = ${WORK_DIR@Q}
ts = ${TS@Q}
target_parts = int(${PARTS@Q})

with open(full_path, "r", encoding="utf-8", errors="replace") as f:
    raw = f.read()

# Split into header + per-file blocks starting with:
# ================================================================================
# FILE: <path>
# ================================================================================
pattern = re.compile(r"(?m)^={80}\nFILE: (.+?)\n={80}\n")
matches = list(pattern.finditer(raw))

if not matches:
    print("0|0|0", file=sys.stderr)
    sys.exit(1)

preamble = raw[:matches[0].start()].strip()
blocks = []
for i, m in enumerate(matches):
    start = m.start()
    end = matches[i + 1].start() if i + 1 < len(matches) else len(raw)
    fname = m.group(1).strip()
    btext = raw[start:end].strip()
    blocks.append((fname, btext, len(btext.encode("utf-8"))))

total_bytes = sum(b[2] for b in blocks)
ideal_chunk = max(1, total_bytes // target_parts)

buckets = []
cur_items = []
cur_bytes = 0

for idx_b, (fname, btext, bsize) in enumerate(blocks):
    remaining_blocks = len(blocks) - idx_b
    remaining_buckets = max(1, target_parts - len(buckets))
    # If adding this block pushes us past ideal_chunk AND we still have buckets left
    # and enough blocks for remaining buckets, start a new bucket
    if cur_items and (cur_bytes + bsize > ideal_chunk) and (len(buckets) + 1 < target_parts) and (remaining_blocks > remaining_buckets - 1):
        buckets.append(cur_items)
        cur_items = [(fname, btext, bsize)]
        cur_bytes = bsize
    else:
        cur_items.append((fname, btext, bsize))
        cur_bytes += bsize

if cur_items:
    buckets.append(cur_items)

actual_n = len(buckets)
for p_idx, b_list in enumerate(buckets, start=1):
    p_files = [x[0] for x in b_list]
    p_bytes = sum(x[2] for x in b_list)
    header_lines = [
        f"# DUKABOT SMART CODE SNAPSHOT — PART {p_idx}/{actual_n} ({ts} UTC)",
        f"# Total Codebase Files: {len(blocks)} | Files in this part: {len(p_files)} | Size: {p_bytes} bytes",
        "# FILES IN THIS PART:",
    ] + [f"# - {fn}" for fn in p_files] + ["", ""]
    if p_idx == 1 and preamble:
        body_out = preamble + "\n\n" + "\n\n".join(x[1] for x in b_list) + "\n"
    else:
        body_out = "\n\n".join(x[1] for x in b_list) + "\n"
    out_file = os.path.join(out_dir, f"dukabot_code_{ts}_part{p_idx}_of_{actual_n}.txt")
    with open(out_file, "w", encoding="utf-8") as wf:
        wf.write("\n".join(header_lines) + body_out)

print(f"{len(blocks)}|{actual_n}|{total_bytes}")
PYEOF

send_file() {
    local fpath="$1"
    local cap="$2"
    local sent_ok=0
    for raw_id in $(printf '%s' "$ADMIN_RAW" | tr ',' ' '); do
        admin_id="$(printf '%s' "$raw_id" | tr -d '[:space:]')"
        [ -z "$admin_id" ] && continue
        resp="$(curl -sS -X POST -K - \
            -F "chat_id=${admin_id}" \
            -F "document=@${fpath}" \
            -F "caption=${cap}" \
            <<< "url = \"https://api.telegram.org/bot${BOT_TOKEN}/sendDocument\"")"
        if printf '%s' "$resp" | grep -q '"ok"[[:space:]]*:[[:space:]]*true'; then
            sent_ok=1
        else
            echo "⚠️ Kosa kutuma kwenda chat_id=${admin_id}: $resp" >&2
        fi
    done
    [ "$sent_ok" -eq 1 ]
}

echo "==> 3/3 Inatuma sehemu zote zilizo kamili kwenda Telegram..."
for fpart in "$WORK_DIR"/dukabot_code_${TS}_part*_of_*.txt; do
    [ -f "$fpart" ] || continue
    base_name="$(basename "$fpart")"
    send_file "$fpart" "📦 Smart Code Snapshot (${TS} UTC) — ${base_name}"
    echo "   ✅ Imetumwa: ${base_name}"
done

echo "✅ Sehemu zote zimetumwa Telegram kwa Smart Way (hakuna faili lililokatwa katikati)!"
