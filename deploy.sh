#!/usr/bin/env bash
set -euo pipefail

# DukaFlow (DukaBot) — One-command VPS Installer & Safe Updater
#   sudo bash deploy.sh              # Fresh install (if .env missing) OR pull + safe deploy (if .env exists)
#   sudo bash deploy.sh --fresh      # Run interactive fresh install / restore backup wizard (install.sh)
#   sudo bash deploy.sh --no-pull    # Skip git pull, just run deploy_safe.sh
#   sudo bash deploy.sh --backup     # Pack backup bundle (dukabotbackup.sh)

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

MODE="auto"
DO_PULL=1
for arg in "$@"; do
  case "$arg" in
    --fresh|--install|--restore) MODE="install" ;;
    --no-pull) DO_PULL=0 ;;
    --backup) MODE="backup" ;;
    -h|--help)
      sed -n '3,7p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "❌ Chaguo lisilojulikana: $arg (tumia --help)"
      exit 1
      ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  if command -v sudo >/dev/null 2>&1; then
    exec sudo -E bash "${BASH_SOURCE[0]}" "$@"
  fi
  echo "❌ Endesha kama root (sudo bash deploy.sh)"
  exit 1
fi

if [ "$MODE" = "backup" ]; then
  exec bash "$APP_DIR/dukabotbackup.sh"
fi

# Fresh install or backup restore when .env is missing (or --fresh passed)
if [ "$MODE" = "install" ] || [ ! -f "$APP_DIR/.env" ]; then
  echo "==> Hakuna .env (au --fresh imechaguliwa) — inafungua install.sh..."
  exec bash "$APP_DIR/install.sh"
fi

# Ensure Docker & Compose exist on VPS
if ! command -v docker >/dev/null 2>&1; then
  echo "==> Docker haipo — inasakinisha Docker..."
  curl -fsSL https://get.docker.com | sh
fi
if ! docker info >/dev/null 2>&1; then
  systemctl enable --now docker 2>/dev/null || service docker start
  sleep 2
fi
if ! docker compose version >/dev/null 2>&1; then
  apt-get update -y && apt-get install -y docker-compose-plugin
fi

# Pull latest code from GitHub if this folder is a git repo
if [ "$DO_PULL" -eq 1 ] && [ -d "$APP_DIR/.git" ] && git remote get-url origin >/dev/null 2>&1; then
  echo "==> Inavuta mabadiliko ya mwisho kutoka GitHub (git pull --ff-only)..."
  git pull --ff-only || {
    echo "⚠️ git pull imeshindwa (labda kuna mabadiliko ya local). Tumia 'bash deploy.sh --no-pull' kama unataka kuendelea na code ya sasa."
    exit 1
  }
fi

mkdir -p "$APP_DIR/data"
chown -R 10001:10001 "$APP_DIR/data" 2>/dev/null || true
chmod 700 "$APP_DIR/data" 2>/dev/null || true

exec bash "$APP_DIR/deploy_safe.sh"
