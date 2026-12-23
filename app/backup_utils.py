"""Shared VPS migration backup & code-snapshot builders (decoupled from handlers)."""
from __future__ import annotations

import os
import re
import tarfile
import tempfile

from app.envcrypt import encrypt_bytes

_ENV_KEYS = (
    "BOT_TOKEN", "ADMIN_IDS", "STAFF_IDS", "STAFF_MAX_APPROVE_TZS", "BINANCE_API_KEY", "BINANCE_API_SECRET",
    "BINANCE_PAY_ID", "BINANCE_PAY_NICKNAME", "USDT_BEP20_ADDRESS",
    "SELCOM_LIPA_NUMBER", "USDT_TO_TZS_RATE", "SELCOM_ORDER_EXPIRE_MINUTES",
    "MAX_AWAITING_APPROVAL", "REDEEM_SECRET", "REDEEM_ENC_KEY", "REDEEM_VALID_DAYS",
    "MAX_UNPAID_ORDERS", "UNPAID_WINDOW_MINUTES",
    "STORE_NAME", "SUPPORT_CONTACT", "ORDER_EXPIRE_MINUTES", "LATE_PAYMENT_GRACE_MINUTES",
    "CHECK_INTERVAL_SECONDS", "LOW_STOCK_THRESHOLD", "LOG_LEVEL", "AUTO_BACKUP_HOUR_UTC",
    "BUTTON_STYLES", "BUTTON_BOLD", "DB_PATH", "DISPLAY_TIMEZONE",
    "SUPPORT_GROUP_ID", "BEP20_FEE_TOLERANCE_USDT",
    "SELCOM_SMS_WEBHOOK_SECRET", "SELCOM_SMS_WEBHOOK_HOST",
    "SELCOM_SMS_WEBHOOK_PORT", "ALLOW_LEGACY_QUERY_SECRET", "DB_SYNCHRONOUS",
    "ENABLE_BINANCE_PAY", "ENABLE_BEP20", "ENABLE_SELCOM",
    "XUI_URL", "XUI_USER", "XUI_PASS", "XUI_API_TOKEN",
    "XUI_INBOUND_ID", "XUI_HOST", "XUI_PORT", "XUI_PROTOCOL",
    "XUI_TRIAL_INBOUND_ID", "XUI_TRIAL_GB", "XUI_TRIAL_HOURS", "XUI_TRIAL_ENABLED",
    "WEBHOOK_DOMAIN", "WELCOME_MESSAGE",
    "ENABLE_DALIPAY", "DALIPAY_BASE_URL", "DALIPAY_PUBLIC_KEY", "DALIPAY_SECRET_KEY", "DALIPAY_CALLBACK_SECRET",
    "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET_KEY", "TRUST_CLOUDFLARE_PROXY",
)

_SAFE_ENV_RE = re.compile(r"^[A-Za-z0-9_./:@,+=\-]*$")


def _dotenv_quote(val: str) -> str:
    """Quote so that python-dotenv (interpolate=False) and docker compose both read the SAME value back."""
    if _SAFE_ENV_RE.match(val):
        return val
    if "'" not in val:
        return "'" + val + "'"
    return '"' + val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n") + '"'


def _env_text_from_environ() -> str:
    """Rebuild a .env from the running bot's environment."""
    lines = []
    for key in _ENV_KEYS:
        val = os.environ.get(key)
        if key == "ADMIN_IDS" and not (val or "").strip():
            val = os.environ.get("ADMIN_ID")
        if val is None:
            continue
        lines.append(f"{key}={_dotenv_quote(val)}")
    return "\n".join(lines) + "\n"


def _build_full_backup(
    db_snapshot_path: str | None,
    out_path: str,
    passphrase: str = "",
    include_data: bool = True,
) -> bool:
    """Build a VPS-ready DukaBot migration bundle (.tar.gz).
    Returns True if encrypted secrets (env.enc) were bundled, False otherwise."""
    host_src = "/app/host_src" if os.path.isdir("/app/host_src") else "/app"
    data_dir = os.path.dirname(os.path.abspath(db_snapshot_path)) if db_snapshot_path else ""
    skip_top = {
        "data", ".env", ".git", "__pycache__", ".venv", "venv",
        "backups", ".pytest_cache", ".mypy_cache", "node_modules",
    }
    clean_pass = (passphrase or "").strip()
    has_enc = False

    with tempfile.TemporaryDirectory() as td:
        with tarfile.open(out_path, "w:gz") as tar:
            for root, dirs, files in os.walk(host_src):
                rel_root = os.path.relpath(root, host_src)
                if rel_root == ".":
                    dirs[:] = sorted(
                        d for d in dirs
                        if d not in skip_top and not d.startswith(("data.old", "dukabot_"))
                    )
                else:
                    dirs[:] = sorted(d for d in dirs if d not in {"__pycache__", ".pytest_cache", ".mypy_cache"})
                for fn in sorted(files):
                    if fn == ".env" or (fn.startswith(".env.") and fn != ".env.example"):
                        continue
                    if fn.startswith(("redeem_codes_", ".redeem_secret")):
                        continue
                    if fn.endswith((".pyc", ".pyo", ".tar.gz", ".db", ".sqlite", ".sqlite3", ".enc", ".pickle")):
                        continue
                    full_p = os.path.join(root, fn)
                    if os.path.islink(full_p):
                        continue
                    arc_p = fn if rel_root == "." else os.path.join(rel_root, fn)
                    try:
                        tar.add(full_p, arcname=arc_p, recursive=False)
                    except PermissionError:
                        continue

            if include_data and db_snapshot_path:
                if clean_pass:
                    with open(db_snapshot_path, "rb") as dbf:
                        db_enc_path = os.path.join(td, "esim_bot.db.enc")
                        fd = os.open(db_enc_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "wb") as wf:
                            wf.write(encrypt_bytes(dbf.read(), clean_pass))
                    tar.add(db_enc_path, arcname="data/esim_bot.db.enc")
                else:
                    tar.add(db_snapshot_path, arcname="data/esim_bot.db")

                abs_snap = os.path.abspath(db_snapshot_path)
                abs_out = os.path.abspath(out_path)
                if os.path.isdir(data_dir):
                    for root, dirs, files in os.walk(data_dir):
                        rel_root = os.path.relpath(root, data_dir)
                        if rel_root == ".":
                            dirs[:] = sorted(d for d in dirs if d != "backups")
                        for fn in sorted(files):
                            full_p = os.path.join(root, fn)
                            if os.path.abspath(full_p) in (abs_snap, abs_out):
                                continue
                            if rel_root == "." and (
                                fn.startswith((
                                    "esim_bot.db", ".esim_backup_", ".esim_full_",
                                    ".dukabot_full_", ".dukabot_auto_", ".cli_snap",
                                    ".db_bak_", ".redeem_secret", "bot_persistence.pickle",
                                ))
                                or fn.endswith((
                                    ".tar.gz", ".db", ".db.enc", ".db-wal", ".db-shm",
                                    ".sqlite", ".sqlite3", ".pickle", ".pickle.tmp", ".tmp",
                                ))
                            ):
                                continue
                            if os.path.islink(full_p):
                                continue
                            arc_p = os.path.join("data", fn) if rel_root == "." else os.path.join("data", rel_root, fn)
                            try:
                                tar.add(full_p, arcname=arc_p, recursive=False)
                            except PermissionError:
                                continue

                if clean_pass:
                    env_bytes = _env_text_from_environ().encode("utf-8")
                    env_enc_path = os.path.join(td, "env.enc")
                    fd = os.open(env_enc_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(encrypt_bytes(env_bytes, clean_pass))
                    tar.add(env_enc_path, arcname="env.enc")
                    has_enc = True

                    redeem_sec_src = os.path.join(data_dir, ".redeem_secret") if data_dir else ""
                    if redeem_sec_src and os.path.isfile(redeem_sec_src):
                        with open(redeem_sec_src, "rb") as rf:
                            sec_raw = rf.read()
                        sec_enc_path = os.path.join(td, ".redeem_secret.enc")
                        fd2 = os.open(sec_enc_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd2, "wb") as wf:
                            wf.write(encrypt_bytes(sec_raw, clean_pass))
                        tar.add(sec_enc_path, arcname="data/.redeem_secret.enc")
    return has_enc


def _build_code_txt(out_path: str) -> tuple[int, int]:
    """Export the entire project codebase into a single UTF-8 .txt file (no secrets/DB)."""
    host_src = "/app/host_src" if os.path.isdir("/app/host_src") else "/app"
    skip_dirs = {"data", ".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache"}
    allowed_ext = {".py", ".sh", ".md", ".yml", ".yaml", ".json", ".toml", ".ini", ".cfg", ".txt", ".example"}
    allowed_names = {"Dockerfile", ".dockerignore", ".gitignore", "Makefile", "Procfile"}

    collected: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(host_src):
        rel_root = os.path.relpath(root, host_src)
        dirs[:] = sorted(
            d for d in dirs
            if d not in skip_dirs and d != "backups" and not d.startswith(("data.old", "dukabot_"))
        )
        for fn in sorted(files):
            if fn.startswith((".env", "redeem_codes_", ".redeem_secret")) and fn != ".env.example":
                continue
            if fn.endswith((".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".tar.gz", ".zip", ".enc", ".pickle")):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if fn not in allowed_names and ext not in allowed_ext:
                continue
            full_p = os.path.join(root, fn)
            if os.path.islink(full_p):
                continue
            rel_p = fn if rel_root == "." else os.path.join(rel_root, fn)
            collected.append((rel_p, full_p))

    priority = {"CONTEXT.md": 0, "README.md": 1, "docker-compose.yml": 2, "Dockerfile": 3, "install.sh": 4}
    collected.sort(key=lambda item: (priority.get(item[0], 50), item[0]))

    total_lines = 0
    with open(out_path, "w", encoding="utf-8") as out:
        out.write("# DUKABOT COMPLETE CODEBASE SNAPSHOT (SAFE — NO SECRETS / NO DATABASE)\n")
        out.write(f"# Total Files: {len(collected)}\n\n")
        out.write("=== FILE INDEX ===\n")
        for rel_p, _ in collected:
            out.write(f"- {rel_p}\n")
        out.write("\n")

        for rel_p, full_p in collected:
            try:
                with open(full_p, "r", encoding="utf-8", errors="replace") as rf:
                    content = rf.read()
            except OSError:
                continue
            total_lines += content.count("\n") + 1
            out.write("=" * 80 + "\n")
            out.write(f"FILE: {rel_p}\n")
            out.write("=" * 80 + "\n")
            out.write(content)
            if not content.endswith("\n"):
                out.write("\n")
            out.write("\n")

    return len(collected), total_lines
