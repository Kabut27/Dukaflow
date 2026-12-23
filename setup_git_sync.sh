#!/usr/bin/env bash
set -euo pipefail

# Installs the two-way GitHub auto-sync systemd timer (every 2 minutes) outside the repo.
# Run once on a new VPS after cloning and deploying:
#   sudo bash setup_git_sync.sh

if [ "$(id -u)" -ne 0 ]; then
  echo "❌ Run as root: sudo bash setup_git_sync.sh"
  exit 1
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="dukabot"
SCRIPT="/usr/local/bin/${NAME}-git-sync.sh"
SVC="/etc/systemd/system/${NAME}-git-sync.service"
TMR="/etc/systemd/system/${NAME}-git-sync.timer"
STATE_DIR="/var/lib/${NAME}-git-sync"

if [ ! -d "${REPO}/.git" ]; then
  echo "❌ ${REPO} is not a git repo."
  exit 1
fi

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
git -C "$REPO" rev-parse HEAD > "${STATE_DIR}/last_deployed"

cat > "$SCRIPT" <<EOF
#!/usr/bin/env bash
set -euo pipefail

REPO="${REPO}"
BRANCH="main"
STATE_DIR="${STATE_DIR}"
LOCK_FILE="/var/lock/${NAME}_git_sync.lock"
DEPLOY_SCRIPT="\${REPO}/deploy_safe.sh"
MIN_QUIET_SEC=30

mkdir -p "\$STATE_DIR"
chmod 700 "\$STATE_DIR"

exec 9>"\$LOCK_FILE"
flock -n 9 || exit 0
cd "\$REPO"

log() { echo "[\$(date -u +'%Y-%m-%d %H:%M:%S UTC')] \$*"; }

[ -d .git ] || { log "ERROR: not a git repo"; exit 1; }
if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ] || [ -f .git/MERGE_HEAD ] || [ -f .git/CHERRY_PICK_HEAD ]; then
  log "ERROR: merge/rebase in progress — resolve manually."
  exit 1
fi
CUR_BRANCH="\$(git symbolic-ref --short -q HEAD || true)"
[ "\$CUR_BRANCH" = "\$BRANCH" ] || { log "ERROR: on branch '\${CUR_BRANCH}', expected '\${BRANCH}'."; exit 1; }

check_staged_safe() {
  python3 - <<'PY'
import re, subprocess, sys
names = subprocess.check_output(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"]).decode("utf-8", "replace").splitlines()
bad = [f for f in names if f == ".env" or (f.startswith(".env.") and f != ".env.example") or f.startswith(("data/", "backups/")) or re.search(r"(\.db(-wal|-shm)?|\.sqlite3?|\.enc|\.pickle(\..*)?|\.tar\.gz|\.tgz|\.zip|\.bak(_.*)?|redeem_codes_.*|\.redeem_secret|\.log)$", f)]
if bad:
    print("BLOCKED forbidden files:", bad, file=sys.stderr); sys.exit(2)
diff_out = subprocess.check_output(["git", "diff", "--cached", "-U0", "--", "."]).decode("utf-8", "replace")
cur = ""
tg_re = re.compile(r"\b[0-9]{8,10}:[A-Za-z0-9_-]{35}\b")
sec_re = re.compile(r"(AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|BEGIN (?:RSA|OPENSSH|EC|PRIVATE) KEY|\bsk-[A-Za-z0-9]{30,}|xoxb-)")
for line in diff_out.splitlines():
    if line.startswith("+++ b/"): cur = line[6:]; continue
    if not line.startswith("+") or line.startswith("+++"): continue
    c = line[1:]
    if sec_re.search(c) or (not cur.startswith("tests/") and tg_re.search(c)):
        print(f"BLOCKED secret pattern in {cur}", file=sys.stderr); sys.exit(3)
PY
}

files_are_quiet() {
  python3 - "\$MIN_QUIET_SEC" <<'PY'
import os, subprocess, sys, time
min_q, now = int(sys.argv[1]), time.time()
entries = subprocess.check_output(["git", "status", "--porcelain", "-z", "-uall"]).split(b"\x00")
i = 0
while i < len(entries):
    e = entries[i]
    if not e: i += 1; continue
    st, path = e[:2].decode("ascii", "replace"), e[3:].decode("utf-8", "surrogateescape")
    if "R" in st or "C" in st: i += 1
    if os.path.isfile(path) and (now - os.path.getmtime(path)) < min_q:
        sys.exit(1)
    i += 1
PY
}

maybe_deploy() {
  local head_sha last_deployed last_failed need_deploy="1"
  head_sha="\$(git rev-parse HEAD)"
  last_deployed="\$(cat "\${STATE_DIR}/last_deployed" 2>/dev/null || true)"
  last_failed="\$(cat "\${STATE_DIR}/last_failed" 2>/dev/null || true)"
  [ "\$head_sha" = "\$last_deployed" ] || [ "\$head_sha" = "\$last_failed" ] && return 0
  if [ -n "\$last_deployed" ] && git cat-file -e "\${last_deployed}^{commit}" 2>/dev/null; then
    git diff --name-only "\$last_deployed" "\$head_sha" | grep -qE '^(app/|Dockerfile\$|docker-compose\.yml\$|requirements\.txt\$|requirements\.lock\$)' || need_deploy="0"
  fi
  if [ "\$need_deploy" = "0" ]; then
    log "Only docs/non-runtime changed (\${head_sha:0:7}); skipping rebuild."
    printf '%s\n' "\$head_sha" > "\${STATE_DIR}/last_deployed"
    rm -f "\${STATE_DIR}/last_failed"
    return 0
  fi
  log "Deploying \${head_sha:0:7} via deploy_safe.sh..."
  if bash "\$DEPLOY_SCRIPT"; then
    printf '%s\n' "\$head_sha" > "\${STATE_DIR}/last_deployed"
    rm -f "\${STATE_DIR}/last_failed"
  else
    log "ERROR: deploy_safe.sh failed for \${head_sha:0:7}"
    printf '%s\n' "\$head_sha" > "\${STATE_DIR}/last_failed"
    return 1
  fi
}

if [ -n "\$(git status --porcelain)" ]; then
  files_are_quiet || { log "Waiting — local edit <\${MIN_QUIET_SEC}s old."; exit 0; }
  git add -A
  check_staged_safe || { log "ERROR: secret guard blocked commit."; git reset -q; exit 1; }
  if ! git diff --cached --quiet; then
    git commit -q -m "Auto-sync from VPS (\$(date -u +'%Y-%m-%d %H:%M:%S UTC'))"
    log "Committed local edit: \$(git rev-parse --short HEAD)"
  fi
fi

git fetch -q origin "\$BRANCH" || { log "ERROR: git fetch failed."; exit 1; }
LOCAL_SHA="\$(git rev-parse HEAD)"
REMOTE_SHA="\$(git rev-parse "origin/\${BRANCH}")"
BASE_SHA="\$(git merge-base HEAD "origin/\${BRANCH}")"
[ "\$LOCAL_SHA" = "\$REMOTE_SHA" ] && exit 0

if [ "\$REMOTE_SHA" = "\$BASE_SHA" ]; then
  git push -q origin "\$BRANCH" && printf '%s\n' "\$LOCAL_SHA" > "\${STATE_DIR}/last_deployed" && rm -f "\${STATE_DIR}/last_failed"
elif [ "\$LOCAL_SHA" = "\$BASE_SHA" ]; then
  git merge -q --ff-only "origin/\${BRANCH}"
  maybe_deploy
else
  if git rebase -q "origin/\${BRANCH}"; then
    git push -q origin "\$BRANCH"
    if git diff --name-only "\$BASE_SHA" "\$REMOTE_SHA" | grep -qE '^(app/|Dockerfile\$|docker-compose\.yml\$|requirements\.txt\$|requirements\.lock\$)'; then
      maybe_deploy
    else
      git rev-parse HEAD > "\${STATE_DIR}/last_deployed"
      rm -f "\${STATE_DIR}/last_failed"
    fi
  else
    git rebase --abort >/dev/null 2>&1 || true
    log "ERROR: Rebase conflict — aborted safely."
    exit 1
  fi
fi
EOF
chmod 700 "$SCRIPT"

cat > "$SVC" <<EOF
[Unit]
Description=DukaBot two-way GitHub sync and safe deploy
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=${SCRIPT}
TimeoutStartSec=480
Nice=10
IOSchedulingClass=idle
EOF

cat > "$TMR" <<EOF
[Unit]
Description=Run DukaBot two-way GitHub sync every 2 minutes

[Timer]
OnBootSec=60s
OnUnitActiveSec=2min
Unit=${NAME}-git-sync.service

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now "${NAME}-git-sync.timer"
systemctl start "${NAME}-git-sync.service"
echo "✅ Auto-sync active! Logs: journalctl -u ${NAME}-git-sync.service -n 20 --no-pager"
