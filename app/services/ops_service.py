"""Channel-agnostic operations, health posture, and backup readiness service."""
from __future__ import annotations

import os
from typing import Any

from app.config import Settings
from app.database import Database


class OpsService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    async def get_system_posture(self) -> dict[str, Any]:
        locked = (await self.db.get_setting("locked", "0")) == "1"
        auto_backup = (await self.db.get_setting("auto_backup", "1")) == "1"
        daily_digest = (await self.db.get_setting("daily_digest", "1")) == "1"
        sms_auto = (await self.db.get_setting("selcom_sms_auto_enabled", "1")) == "1"
        sms_strict = (await self.db.get_setting("selcom_require_customer_sms", "1")) == "1"
        has_backup_pass = bool((self.settings.backup_passphrase or "").strip())
        db_path = str(getattr(self.db, "db_path", "") or self.settings.db_path or "")
        db_present = db_path == ":memory:" or bool(db_path and os.path.exists(db_path))
        return {
            "store_name": self.settings.store_name,
            "store_locked": locked,
            "auto_backup": auto_backup,
            "daily_digest": daily_digest,
            "selcom_sms_auto": sms_auto,
            "selcom_sms_strict": sms_strict,
            "backup_encrypted": has_backup_pass,
            "db_present": db_present,
            "enabled_payment_methods": list(self.settings.enabled_payment_methods()),
        }
