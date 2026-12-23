#!/usr/bin/env python3
import os, re, subprocess, shutil, time
os.chdir(os.path.expanduser("~/dukabot"))
LIMIT = 300_000
OUT = "/tmp/dukaparts"

def env(k):
    try:
        for l in open(".env", encoding="utf-8", errors="ignore"):
            if l.startswith(k + "="):
                return l.split("=", 1)[1].strip().strip("\"'")
    except FileNotFoundError:
        pass
    return ""

TOKEN = env("BOT_TOKEN") or env("TELEGRAM_BOT_TOKEN") or env("TOKEN") or input("BOT TOKEN: ").strip()
ids = re.findall(r"\d+", env("ADMIN_IDS"))
CHAT = ids[0] if ids else input("CHAT ID: ").strip()

# ---- kusanya files ----
SKIP = {"__pycache__", "tests", "legacy", ".git", "venv", ".venv"}
files = []
for base in ("app", "tools"):
    for root, dirs, fs in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for f in sorted(fs):
            if f.endswith((".py", ".sh")):
                files.append(os.path.join(root, f))
for f in ("requirements.txt", "Dockerfile", "docker-compose.yml", "deploy_safe.sh", "dukabotbackup.sh"):
    if os.path.exists(f):
        files.append(f)

rx = re.compile(r"^ {0,4}(async def|def|class) ")

def split_big(text):
    lines = text.splitlines(keepends=True)
    n = len(lines)
    pre = [0]
    for l in lines:
        pre.append(pre[-1] + len(l.encode()))
    B = set()
    for i, l in enumerate(lines):
        if rx.match(l):
            j = i
            while j > 0 and lines[j-1].lstrip().startswith(("@", "#")):
                j -= 1
            if j > 0:
                B.add(j)
    B = sorted(B)
    pieces, s = [], 0
    while pre[n] - pre[s] > LIMIT:
        c = [b for b in B if b > s and pre[b] - pre[s] <= LIMIT]
        if c:
            e = max(c)
        else:
            e = s
            while e < n and pre[e+1] - pre[s] <= LIMIT:
                e += 1
            print("ONYO: kata la dharura (hakuna function boundary) kwenye kipande cha file")
        pieces.append("".join(lines[s:e]))
        s = e
    pieces.append("".join(lines[s:]))
    return pieces

units = []  # (label, text)
for f in files:
    with open(f, encoding="utf-8", errors="ignore") as _fh:
        t = _fh.read()
    t = re.sub(r"\b\d{6,12}:[A-Za-z0-9_-]{25,60}\b", "[REDACTED_TOKEN]", t)
    if len(t.encode()) <= LIMIT:
        units.append((f, f"\n===== FILE: {f} =====\n{t}\n===== END OF FILE: {f} =====\n"))
    else:
        ps = split_big(t)
        for k, p in enumerate(ps, 1):
            lab = f"{f} [PART {k}/{len(ps)}]"
            units.append((lab, f"\n===== FILE: {f} (PART {k} of {len(ps)}, cut at a function boundary) =====\n{p}\n===== END OF PART {k}/{len(ps)} OF: {f} =====\n"))

# ---- pakia vipande bila kukata unit ----
parts, cur, size = [], [], 0
for u in units:
    ub = len(u[1].encode())
    if cur and size + ub > LIMIT:
        parts.append(cur); cur, size = [], 0
    cur.append(u); size += ub
if cur:
    parts.append(cur)

import tempfile
if any(c in TOKEN for c in ("\r", "\n")):
    raise SystemExit("Invalid BOT_TOKEN")
N = len(parts)
with tempfile.TemporaryDirectory(prefix="dukaparts_") as out_dir:
    paths = []
    for i, p in enumerate(parts, 1):
        head = f"##### DUKABOT SOURCE - PART {i} OF {N} #####\nFILES IN THIS PART:\n" + "\n".join(" - " + l for l, _ in p) + "\n"
        path = f"{out_dir}/dukabot_part_{i:02d}_of_{N:02d}.txt"
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(head + "".join(t for _, t in p))
        paths.append(path)
        print(f"Part {i}/{N}: {len(p)} units, {os.path.getsize(path)//1024} KB")

    safe_tok = TOKEN.replace("\\", "\\\\").replace('"', '\\"')
    curl_cfg = f'url = "https://api.telegram.org/bot{safe_tok}/sendDocument"\n'
    for path in paths:
        r = subprocess.run(
            ["curl", "-s", "--max-time", "60", "-K", "-", "-F", f"chat_id={CHAT}", "-F", f"caption={os.path.basename(path)}", "-F", f"document=@{path}"],
            input=curl_cfg, capture_output=True, text=True, timeout=75,
        )
        ok = (r.returncode == 0) and ('"ok":true' in r.stdout)
        print(os.path.basename(path), "->", "OK" if ok else f"FAIL rc={r.returncode} {r.stdout[:200]}")
        time.sleep(1)
print("Imekamilika. Angalia Telegram.")
