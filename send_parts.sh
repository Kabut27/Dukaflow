#!/bin/bash
set -u
umask 077
cd ~/dukabot || exit 1
get(){ grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d "\"' \r"; }
TOKEN=$(get BOT_TOKEN); [ -z "$TOKEN" ] && TOKEN=$(get TELEGRAM_BOT_TOKEN); [ -z "$TOKEN" ] && TOKEN=$(get TOKEN)
CHAT=$(get ADMIN_IDS | cut -d, -f1 | tr -d '[] ')
[ -z "$TOKEN" ] && read -p "BOT TOKEN: " TOKEN
[ -z "$CHAT" ] && read -p "CHAT ID: " CHAT

OUT=/tmp/dukaparts
trap 'rm -rf "$OUT"' EXIT
rm -rf "$OUT"; mkdir -p -m 700 "$OUT"

FILES=$( (find app tools -type f \( -name '*.py' -o -name '*.sh' \) -not -path '*/__pycache__/*' | sort; \
  ls requirements.txt Dockerfile docker-compose.yml deploy_safe.sh dukabotbackup.sh 2>/dev/null) )

for f in $FILES; do
  echo "" >> $OUT/all.txt
  echo "===== FILE: $f =====" >> $OUT/all.txt
  cat "$f" >> $OUT/all.txt
  echo "" >> $OUT/all.txt
  echo "===== END OF FILE: $f =====" >> $OUT/all.txt
done

# ficha tokens za Telegram kama zipo kwenye code
sed -i -E 's/[0-9]{8,10}:[A-Za-z0-9_-]{35}/[REDACTED_TOKEN]/g' $OUT/all.txt

split -C 300k -d -a 2 $OUT/all.txt $OUT/part_
rm $OUT/all.txt
N=$(ls $OUT/part_* | wc -l)
i=1
for p in $OUT/part_*; do
  new=$(printf "$OUT/dukabot_part_%02d_of_%02d.txt" $i $N)
  mv "$p" "$new"; i=$((i+1))
done

ls -lh $OUT
for p in $OUT/dukabot_part_*.txt; do
  echo "Natuma $(basename $p)"
  curl -s -K - -F chat_id="$CHAT" -F caption="$(basename "$p")" -F document=@"$p" \
    <<< "url = \"https://api.telegram.org/bot${TOKEN}/sendDocument\"" | grep -o '"ok":[a-z]*'
  sleep 1
done
rm -rf $OUT
echo "Imekamilika. Angalia Telegram."
