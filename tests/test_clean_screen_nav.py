"""Tests for Clean Single-Screen Bottom-Keyboard Navigation (preserves bottom keyboard & active invoices)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.database import Database
from app.handlers.customer import customer_callback, menu_text_handler, start_cmd
from app.redeem import RedeemCrypto
from app.verifier import PaymentVerifier
from tests.helpers import FakeBinance, make_settings, seed


class _NavBot:
    def __init__(self) -> None:
        self._mid = 0
        self.sent: list[dict] = []
        self.edited: list[dict] = []
        self.deleted: list[tuple[int, int]] = []

    async def send_message(self, **kw):
        self._mid += 1
        mid = self._mid
        self.sent.append({"message_id": mid, **kw})
        bot_ref = self

        class _M:
            message_id = mid
            async def edit_text(self, *a, **k): pass
            async def delete(self): bot_ref.deleted.append((kw["chat_id"], mid))

        return _M()

    async def edit_message_text(self, **kw):
        self.edited.append(kw)

    async def delete_message(self, chat_id: int, message_id: int):
        self.deleted.append((chat_id, message_id))


def _msg(text: str, chat_id: int = 10):
    deleted_flag = {"v": False}
    async def _del():
        deleted_flag["v"] = True
    return SimpleNamespace(
        text=text,
        chat_id=chat_id,
        chat=SimpleNamespace(id=chat_id, type="private"),
        delete=_del,
        _deleted=deleted_flag,
    )


def test_bottom_menu_deletes_old_screen_but_keeps_welcome_and_active_invoice(tmp_path):
    async def go():
        db = Database(str(tmp_path / "nav.db"), RedeemCrypto("n" * 48))
        pid = await seed(db, 3, price="5.00")
        settings = make_settings(admin_ids=(1,), selcom_lipa_number="70001264")
        bot = _NavBot()
        ver = PaymentVerifier(db, FakeBinance(), settings)
        ctx = SimpleNamespace(
            user_data={},
            args=[],
            bot=bot,
            application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": ver}),
        )
        user = SimpleNamespace(id=10, username="u10", full_name="Buyer")
        chat = SimpleNamespace(id=10, type="private")

        # 1) /start sends welcome (with ReplyKeyboardMarkup)
        await start_cmd(SimpleNamespace(effective_user=user, effective_message=_msg("/start"), effective_chat=chat), ctx)
        welcome_mid = bot.sent[-1]["message_id"]

        # 2) Tap "🛒 Buy Now" -> sends Shop screen (welcome stays alive so bottom keyboard never vanishes!)
        ctx.user_data.pop("_cooldowns", None)
        m1 = _msg("🛒 Buy Now")
        await menu_text_handler(SimpleNamespace(effective_user=user, effective_message=m1, effective_chat=chat), ctx)
        shop_mid = bot.sent[-1]["message_id"]
        assert m1._deleted["v"] is True
        assert (10, welcome_mid) not in bot.deleted

        # 3) Tap "👤 My Info" -> old Shop screen IS deleted, Welcome stays alive
        ctx.user_data.pop("_cooldowns", None)
        await menu_text_handler(SimpleNamespace(effective_user=user, effective_message=_msg("👤 My Info"), effective_chat=chat), ctx)
        info_mid = bot.sent[-1]["message_id"]
        assert (10, shop_mid) in bot.deleted
        assert (10, welcome_mid) not in bot.deleted

        # 4) Tap "📦 My Orders" -> old My Info screen IS deleted
        ctx.user_data.pop("_cooldowns", None)
        await menu_text_handler(SimpleNamespace(effective_user=user, effective_message=_msg("📦 My Orders"), effective_chat=chat), ctx)
        orders_mid = bot.sent[-1]["message_id"]
        assert (10, info_mid) in bot.deleted

        # 5) Turn current screen into an active Payment Invoice via inline button -> MUST be protected from deletion!
        q = SimpleNamespace(
            data=f"o:new:{pid}:SELCOM_LIPA",
            message=SimpleNamespace(chat_id=10, message_id=orders_mid, chat=chat),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda *a, **k: asyncio.sleep(0),
        )
        await customer_callback(SimpleNamespace(callback_query=q, effective_user=user, effective_chat=chat), ctx)

        # Now user taps "👤 My Info" -> active payment invoice (orders_mid) MUST NOT be deleted!
        ctx.user_data.pop("_cooldowns", None)
        await menu_text_handler(SimpleNamespace(effective_user=user, effective_message=_msg("👤 My Info"), effective_chat=chat), ctx)
        assert (10, orders_mid) not in bot.deleted, "Active payment invoice was deleted!"
        db.close()

    asyncio.run(go())
