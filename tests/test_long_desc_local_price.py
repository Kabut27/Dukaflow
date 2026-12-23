"""Tests for long product descriptions (up to 2500 chars) and Local Price Only (TZS) mode."""
from __future__ import annotations

import asyncio
from dataclasses import replace as _dc_replace
from types import SimpleNamespace

from app.database import Database
from app.handlers.admin import MAX_DESC_LEN, admin_callback
from app.handlers.customer import render_product_view
from app.keyboards import products_kb
from app.redeem import RedeemCrypto
from tests.helpers import FakeBot, make_settings


def test_long_description_and_local_tzs_only_in_english(tmp_path):
    async def go():
        assert MAX_DESC_LEN >= 2500
        db = Database(str(tmp_path / "loc.db"), RedeemCrypto("f" * 48))
        await db.upsert_user(1, "admin", "Admin")
        await db.upsert_user(22, "buyer", "Buyer")
        settings = make_settings(admin_ids=(1,))
        for fld, val in (("selcom_lipa_number", "60222222"), ("selcom_lipa_name", "Global eSIM")):
            if hasattr(settings, fld) and not getattr(settings, fld):
                settings = _dc_replace(settings, **{fld: val})
        bot = FakeBot()

        long_desc = (
            "MUHIMU - KABLA HUJANUNUA\n"
            "Hakikisha unatumia simu ya Android pekee, na simu yako inafanya vizuri na app ya HTTP Custom.\n"
            "Kumbuka:\n"
            "- Link itadumu ndani ya dakika 30 pekee.\n"
            "- Ukipata link, iweke hapo hapo mara moja.\n"
            "- Hakuna refund itakayotolewa kwa uzembe au makosa ya mteja.\n"
            "- Config haitatumwa tena ukibadilisha simu, ukipoteza simu, au faili likipotea kwa namna yoyote.\n\n"
            "Jinsi ya kutumia link yako kwenye HTTP Custom:\n"
            "1. Copy link uliyotumiwa.\n"
            "2. Fungua app ya HTTP Custom. Kama huna, idownload kupitia Play Store: "
            "https://play.google.com/store/apps/details?id=xyz.easypro.httpcustom\n"
            "3. Bonyeza mistari mitatu (☰) juu kulia kwenye app.\n"
            "4. Bonyeza Open Cloud.\n"
            "5. Paste link uliyocopy.\n"
            "6. Bonyeza Submit.\n"
            "7. Bonyeza Connect. Simu ikikuomba ruhusa ya VPN, bonyeza OK/Allow.\n"
            "8. Ikishaunganisha, enjoy!"
        )
        assert len(long_desc) > 700

        pid = await db.add_product("Voda Tz HTTP custom 30 Days", "Voda Tz HTTP custom 30 Days", long_desc, long_desc, "11.00")
        await db.set_product_tzs_price(pid, 30000)
        await db.add_qr_file(pid, "DOC_LOC_1", "voda_tz.hc", "", added_by=1, unique_id="loc1")

        edits: list[str] = []
        ctx_a = SimpleNamespace(user_data={}, bot=bot, application=SimpleNamespace(bot_data={"db": db, "settings": settings, "verifier": None}))
        adm_u = SimpleNamespace(id=1, username="admin", full_name="Admin")
        chat_a = SimpleNamespace(id=1, type="private")
        q_loc = SimpleNamespace(
            data=f"a:p:loc:{pid}",
            message=SimpleNamespace(chat_id=1, message_id=9, chat=chat_a, edit_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text))),
            answer=lambda *a, **k: asyncio.sleep(0),
            edit_message_text=lambda text="", **k: asyncio.sleep(0, result=edits.append(text)),
        )
        await admin_callback(SimpleNamespace(callback_query=q_loc, effective_user=adm_u, effective_chat=chat_a), ctx_a)

        prod = await db.get_product(pid)
        assert prod is not None
        assert int(prod["local_price_only"]) == 1
        assert prod["effective_tzs"] == 30000
        assert "Ikishaunganisha, enjoy!" in prod["desc_en"]

        prods = await db.list_products(include_inactive=False)
        kb_shop = products_kb(prods, "en")
        first_btn_text = next(b.text for row in kb_shop.inline_keyboard for b in row if "Voda Tz" in b.text)
        assert "30,000 TZS" in first_btn_text and "USDT" not in first_btn_text

        txt_en, kb_pay = await render_product_view(db, settings, prod, "en", user_id=22)
        assert "Ikishaunganisha, enjoy!" in txt_en
        assert "30,000 TZS" in txt_en and "USDT" not in txt_en
        if "SELCOM_LIPA" in settings.enabled_payment_methods():
            pay_cbs = [btn.callback_data for row in kb_pay.inline_keyboard for btn in row if btn.callback_data]
            assert any("SELCOM_LIPA" in cb for cb in pay_cbs)
            assert not any("BINANCE_PAY" in cb or "BEP20" in cb for cb in pay_cbs)

        db.close()

    asyncio.run(go())
