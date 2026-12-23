"""Daily automatic full VPS migration backup, sent to every admin on Telegram (+ 7 local DB copies)."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from datetime import datetime, timezone

from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.backup_utils import _build_full_backup
from app.config import Settings
from app.database import Database
from app.envcrypt import encrypt_bytes
from app.guards import send_with_retry

logger = logging.getLogger(__name__)

KEEP_LOCAL_COPIES = 7
TELEGRAM_MAX_BYTES = 49 * 1024 * 1024


def _rotate_local(snapshot: str, settings: Settings, ts: str) -> None:
    folder = os.path.join(os.path.dirname(settings.db_path) or ".", "backups")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    clean_pass = (settings.backup_passphrase or "").strip()
    if not clean_pass:
        logger.warning("BACKUP_PASSPHRASE is not set: local and Telegram DB backups are UNENCRYPTED!")
    dst = os.path.join(folder, f"esim_bot_{ts}.db.enc" if clean_pass else f"esim_bot_{ts}.db")
    tmp = dst + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as wf:
            with open(snapshot, "rb") as rf:
                if clean_pass:
                    wf.write(encrypt_bytes(rf.read(), clean_pass))
                else:
                    shutil.copyfileobj(rf, wf)
        os.replace(tmp, dst)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise
    old = sorted(
        f for f in os.listdir(folder)
        if f.startswith("esim_bot_") and f.endswith((".db", ".db.enc"))
    )
    for name in old[:-KEEP_LOCAL_COPIES]:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass


async def auto_backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    db: Database = context.application.bot_data["db"]
    settings: Settings = context.application.bot_data["settings"]
    if (await db.get_setting("auto_backup", "1")) != "1":
        return

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_lock = context.application.bot_data.setdefault("_backup_lock", asyncio.Lock())
    snapshot = None
    bundle_path = None
    try:
        async with backup_lock:
            snapshot = await db.create_online_backup()
            try:
                await asyncio.to_thread(_rotate_local, snapshot, settings, ts)
            except OSError as exc:
                logger.warning("Local backup copy failed: %s", exc)

            # Build inside data/ instead of 64MB /tmp tmpfs so large backups never hit ENOSPC
            tmp_dir = os.path.dirname(os.path.abspath(settings.db_path))
            fd, bundle_path = tempfile.mkstemp(prefix=".dukabot_auto_", suffix=".tar.gz", dir=tmp_dir)
            os.close(fd)
            has_enc = await asyncio.to_thread(
                _build_full_backup,
                snapshot,
                bundle_path,
                settings.backup_passphrase,
                True,
            )

        size = await asyncio.to_thread(os.path.getsize, bundle_path)
        fname = f"dukabot_full_{ts}.tar.gz"
        sec_note = (
            "🔐 <b>Imesimbwa (AES-256-GCM):</b> <code>env.enc</code> + <code>.redeem_secret.enc</code> + <code>esim_bot.db.enc</code>"
            if has_enc
            else "⚠️ <b>Secrets HAZIKUJUMUISHWA &amp; DB haijasimbwa</b> (weka <code>BACKUP_PASSPHRASE</code> kwenye <code>.env</code>)"
        )
        caption = (
            f"⏰ <b>Auto Full Backup (Daily)</b>\n"
            f"{sec_note}\n"
            f"📅 {ts} UTC\n\n"
            f"🚀 <b>Restore kwenye VPS mpya:</b>\n"
            f"<code>mkdir -p ~/dukabot &amp;&amp; tar -xzf /root/{fname} -C ~/dukabot &amp;&amp; cd ~/dukabot &amp;&amp; bash install.sh</code>"
        )
        sent_to = 0
        cached_file_id: str | None = None
        for admin_id in settings.admin_ids:
            try:
                if size > TELEGRAM_MAX_BYTES:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text="⚠️ Auto full backup inazidi 49 MB (kikomo cha Telegram). Database imehifadhiwa kwenye VPS (data/backups/).",
                    )
                elif cached_file_id:
                    await send_with_retry(
                        context.bot.send_document,
                        chat_id=admin_id,
                        document=cached_file_id,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                    )
                    sent_to += 1
                else:
                    async def _upload_once():
                        with open(bundle_path, "rb") as f:
                            return await context.bot.send_document(
                                chat_id=admin_id,
                                document=f,
                                filename=fname,
                                caption=caption,
                                parse_mode=ParseMode.HTML,
                            )
                    sent_msg = await send_with_retry(_upload_once)
                    if sent_msg and sent_msg.document:
                        cached_file_id = sent_msg.document.file_id
                    sent_to += 1
            except TelegramError as exc:
                logger.warning("Auto full backup could not be sent to %s: %s", admin_id, exc)
        await db.set_setting("last_local_backup", ts)
        if sent_to > 0:
            await db.set_setting("last_auto_backup", ts)
        logger.info("Auto full backup done (%s bytes, encrypted=%s, sent to %s admin(s)).", size, has_enc, sent_to)
    except Exception:  # noqa: BLE001
        logger.exception("Auto full backup failed")
        for admin_id in settings.admin_ids:
            try:
                await context.bot.send_message(chat_id=admin_id, text="🚨 Auto full backup FAILED. Check the logs.")
            except TelegramError:
                pass
    finally:
        for pth in (snapshot, bundle_path):
            if pth and os.path.exists(pth):
                try:
                    os.remove(pth)
                except OSError:
                    pass
