#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> [1/5] Syntax check (AST, no root __pycache__)..."
if command -v python3 >/dev/null 2>&1; then
  python3 -B -c "import ast, pathlib; [ast.parse(p.read_text(encoding='utf-8'), filename=str(p)) for base in ('app', 'tools', 'tests') if pathlib.Path(base).exists() for p in pathlib.Path(base).rglob('*.py')]"
fi

PREV_IMG="$(docker inspect -f '{{.Image}}' dukabot 2>/dev/null || true)"
PREV_ST="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' dukabot 2>/dev/null || echo 'missing')"
IMG_NAME="$(docker compose config --images 2>/dev/null | head -n1 || echo dukabot-esim-bot)"
if [ -n "$PREV_IMG" ] && [ "$PREV_ST" = "healthy" ]; then
  docker tag "$PREV_IMG" dukabot:rollback 2>/dev/null || true
  echo "🧷 Saved rollback image tag: dukabot:rollback (from healthy container)"
elif [ -n "$PREV_IMG" ]; then
  echo "ℹ️ Current container status is '${PREV_ST}' — keeping existing dukabot:rollback untouched"
fi

if [ -f data/esim_bot.db ] && command -v sqlite3 >/dev/null 2>&1; then
  mkdir -p data/backups 2>/dev/null || true
  SNAP="data/backups/pre_deploy_$(date -u +%Y%m%d_%H%M%S).db"
  sqlite3 data/esim_bot.db ".backup '${SNAP}'" 2>/dev/null && chmod 600 "$SNAP" 2>/dev/null && echo "💾 Pre-deploy DB backup: $SNAP" || true
fi

echo "==> [2/5] Building new Docker image (live bot unaffected)..."
docker compose build

echo "==> [3/5] Automated tests (run_tests.sh)..."
bash run_tests.sh

echo "==> [4/5] Starting updated live container..."
docker compose up -d --no-build

echo "==> [5/5] Waiting for container healthcheck (max 66s)..."
for i in $(seq 1 22); do
  ST="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' dukabot 2>/dev/null || echo 'missing')"
  if [ "$ST" = "healthy" ]; then
    echo "✅ dukabot is HEALTHY!"
    docker compose ps
    docker compose logs --tail=12
    exit 0
  fi
  sleep 3
done
echo "⚠️ Container status after 66s: ${ST:-unknown}"
docker compose ps
docker compose logs --tail=25
if [ -n "${PREV_IMG:-}" ] && docker image inspect dukabot:rollback >/dev/null 2>&1; then
  echo "↩️ Auto-rolling back to dukabot:rollback..."
  docker tag dukabot:rollback "${IMG_NAME}"
  docker compose up -d --no-build
  echo "↩️ Rollback started — verify container health with 'docker compose ps'."
fi
exit 1
