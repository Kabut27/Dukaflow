#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

DETECTED_IMG="$(docker compose config --images 2>/dev/null | head -n1 || true)"
IMAGE_NAME="${IMAGE_NAME:-${DETECTED_IMG:-dukabot-esim-bot}}"
if [ "$#" -eq 0 ]; then
  set -- -q
fi

docker run --rm -u root --entrypoint "" \
  -v "$PWD":/work:ro \
  -w /work \
  -e PYTHONPATH=/work \
  "$IMAGE_NAME" \
  sh -c 'pip install -q --root-user-action=ignore pytest pytest-asyncio && pytest -o cache_dir=/tmp/pytest_cache "$@"' -- "$@"
