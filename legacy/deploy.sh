#!/usr/bin/env bash
# Usage:  bash deploy.sh
# Prepares folders/permissions, checks .env, then builds and starts the bot.
set -euo pipefail

cd "$(dirname "$0")"

say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

command -v docker >/dev/null 2>&1 || die "Docker haijasakinishwa. Run: curl -fsSL https://get.docker.com | sh"
docker compose version >/dev/null 2>&1 || die "Docker Compose plugin haipo. Run: apt-get install -y docker-compose-plugin"

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  die ".env imeundwa. Ihariri kwa: nano .env  (jaza thamani zote) kisha run 'bash deploy.sh' tena."
fi

chmod 600 .env

# Required variables must be filled in
missing=()
for var in BOT_TOKEN ADMIN_IDS BINANCE_API_KEY BINANCE_API_SECRET REDEEM_SECRET; do
  val="$(grep -E "^${var}=" .env | head -n1 | cut -d= -f2- | tr -d '[:space:]')"
  [ -n "$val" ] || missing+=("$var")
done
if [ "${#missing[@]}" -gt 0 ]; then
  die "Jaza hizi kwenye .env kwanza: ${missing[*]}"
fi

pay="$(grep -E '^BINANCE_PAY_ID=' .env | cut -d= -f2- | tr -d '[:space:]' || true)"
bep="$(grep -E '^USDT_BEP20_ADDRESS=' .env | cut -d= -f2- | tr -d '[:space:]' || true)"
if [ -z "$pay$bep" ]; then
  die "Weka angalau njia moja ya malipo (BINANCE_PAY_ID / USDT_BEP20_ADDRESS)."
fi

say "Kuandaa folda ya data (owner uid 10001)"
mkdir -p data backups
chown -R 10001:10001 data
chmod 700 data
chmod 700 backups

say "Kujenga na kuanzisha bot"
docker compose up -d --build

say "Subiri sekunde chache..."
sleep 8
docker compose ps
echo
docker compose logs --tail=25
echo
say "Imekamilika. Fungua Telegram, tuma /start kisha /admin kwenye bot yako."
