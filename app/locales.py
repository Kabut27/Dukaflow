from __future__ import annotations

import html
from typing import Any

METHOD_LABELS = {
    "BINANCE_PAY": {"en": "Binance Pay (0 Fee)", "sw": "Binance Pay (Bila Makato)"},
    "BEP20": {"en": "USDT — BEP20 (BSC)", "sw": "USDT — BEP20 (BSC)"},
    "TRC20": {"en": "USDT — TRC20 (TRON) [legacy]", "sw": "USDT — TRC20 (TRON) [zamani]"},
    "REDEEM": {"en": "Redeem Code", "sw": "Redeem Code"},
    "WALLET": {"en": "Bot Wallet (1-Click)", "sw": "Wallet ya Bot (1-Click)"},
    "SELCOM_LIPA": {
        "en": "Lipa Namba (Tanzania Only)",
        "sw": "Lipa kwa Lipa Namba (Tanzania Pekee)",
    },
    "DALIPAY": {
        "en": "Mobile Money TZ (M-Pesa / Mixx / Airtel — Instant)",
        "sw": "Lipa kwa Simu TZ (M-Pesa / Mixx / Airtel — Papo Hapo)",
    },
}

STATUS_LABELS = {
    "PENDING": {"en": "⏳ Pending Payment", "sw": "⏳ Inasubiri Malipo"},
    "PAID": {"en": "✅ Paid & Delivered", "sw": "✅ Imelipwa & Imetumwa"},
    "PAID_NO_STOCK": {"en": "⚠️ Paid (Manual Delivery)", "sw": "⚠️ Imelipwa (Inashughulikiwa)"},
    "EXPIRED": {"en": "⌛ Expired", "sw": "⌛ Muda Umeisha"},
    "CANCELLED": {"en": "❌ Cancelled", "sw": "❌ Imeghairiwa"},
    "AWAITING_APPROVAL": {"en": "🕵️ Awaiting Admin Approval", "sw": "🕵️ Inasubiri Idhini ya Admin"},
    "REJECTED": {"en": "🚫 Payment Rejected", "sw": "🚫 Malipo Yamekataliwa"},
    "REFUNDED": {"en": "💸 Refunded", "sw": "💸 Imerudishwa (Refunded)"},
}

STRINGS: dict[str, dict[str, str]] = {
    # Buttons
    "btn_buy": {"en": "🛒 Browse Store", "sw": "🛒 Fungua Duka"},
    "btn_wallet": {"en": "👛 Wallet", "sw": "👛 Wallet"},
    "btn_support_write": {"en": "✉️ Write to Live Support", "sw": "✉️ Andika Tatizo (Live Support)"},
    "btn_support_reply": {"en": "💬 Reply to Support", "sw": "💬 Jibu Msaada"},
    "btn_support_end": {"en": "✅ End Support Chat", "sw": "✅ Maliza Mazungumzo"},
    "support_ask_msg": {
        "en": (
            "✉️ <b>Live Support</b>\n\n"
            "<blockquote>Send your message or screenshot below. Our team will reply directly right here.</blockquote>"
        ),
        "sw": (
            "✉️ <b>Msaada wa Moja kwa Moja</b>\n\n"
            "<blockquote>Andika tatizo lako au tuma picha (screenshot) hapa chini. Timu yetu itakujibu hapa hapa.</blockquote>"
        ),
    },
    "support_msg_sent": {
        "en": "✅ Message sent to support! You can send more details or tap below when finished.",
        "sw": "✅ Ujumbe wako umetumwa! Unaweza kuongeza maelezo au bonyeza kumaliza hapo chini.",
    },
    "support_chat_ended": {
        "en": "✅ Live support chat closed. You can open it anytime from Support.",
        "sw": "✅ Mazungumzo ya msaada yamefungwa. Unaweza kurudi muda wowote kupitia Msaada.",
    },
    "support_reply_header": {"en": "Support Reply", "sw": "Jibu la Msaada"},
    "support_ticket_closed": {
        "en": "🔒 Your support ticket has been marked as resolved. Feel free to reach out anytime!",
        "sw": "🔒 Ombi lako la msaada limefungwa. Karibu tena muda wowote!",
    },
    "support_bridge_error": {
        "en": "⚠️ Live support is temporarily unavailable. Please contact {support} directly.",
        "sw": "⚠️ Mfumo wa msaada una hitilafu kidogo. Tafadhali wasiliana na {support} moja kwa moja.",
    },

    "btn_pay_wallet": {
        "en": "⚡ 1-Click Pay with Wallet ({bal} USDT)",
        "sw": "⚡ Lipa kwa Wallet ({bal} USDT)",
    },
    "btn_wallet_buy": {"en": "🛒 Spend Wallet (Shop Now)", "sw": "🛒 Tumia Wallet (Nunua Sasa)"},
    "wallet_page": {
        "en": (
            "👛 <b>My Wallet</b>\n\n"
            "💰 <b>Balance:</b> <code>{balance} USDT</code>{tzs_est}\n"
            "🤝 <b>Referral Earnings:</b> <code>{earned} USDT</code>\n\n"
            "<blockquote>⚡ Use your Wallet balance for <b>1-Click instant checkout</b> with zero waiting.\n"
            "• Referral bonuses &amp; Binance overpayment change go here automatically.\n"
            "• Tap <b>➕ Top-Up Wallet</b> below to add funds automatically via Mobile Money or Binance (ID: <code>{uid}</code> · Help: {support}).</blockquote>\n\n"
            "<b>📜 Recent Activity</b>\n{history}"
        ),
        "sw": (
            "👛 <b>Wallet Yangu</b>\n\n"
            "💰 <b>Salio:</b> <code>{balance} USDT</code>{tzs_est}\n"
            "🤝 <b>Mapato ya Mialiko:</b> <code>{earned} USDT</code>\n\n"
            "<blockquote>⚡ Tumia salio la Wallet kununua kwa <b>bonyezo 1 tu</b> papo hapo.\n"
            "• Kamisheni za mialiko na chenji ya malipo ya ziada huingia hapa moja kwa moja.\n"
            "• Bonyeza <b>➕ Ongeza Salio (Top-Up Wallet)</b> hapa chini kuongeza salio kiotomatiki kupitia Simu au Binance (ID: <code>{uid}</code> · Msaada: {support}).</blockquote>\n\n"
            "<b>📜 Miamala ya Hivi Karibuni</b>\n{history}"
        ),
    },
    "wallet_no_tx": {
        "en": "<i>No wallet transactions yet.</i>",
        "sw": "<i>Bado huna miamala ya wallet.</i>",
    },
    "wallet_insufficient": {
        "en": "⚠️ Wallet balance ({bal} USDT) is short by {short} USDT (need {need} USDT).",
        "sw": "⚠️ Salio la Wallet ({bal} USDT) linapungua {short} USDT (inahitajika {need} USDT).",
    },
    "wallet_paid_ok": {
        "en": "✅ <b>Paid with Wallet!</b> Order <code>#{order_code}</code> — remaining balance: <b>{balance} USDT</b>.",
        "sw": "✅ <b>Imelipwa kwa Wallet!</b> Oda <code>#{order_code}</code> — salio lililobaki: <b>{balance} USDT</b>.",
    },
    "wallet_overpay_notice": {
        "en": (
            "💰 <b>Overpayment Credited to Wallet!</b>\n\n"
            "Order <code>#{order_code}</code> received <b>{paid} USDT</b> (expected {expected} USDT).\n"
            "Your extra <b>+{excess} USDT</b> has been added to your Wallet (New balance: <b>{balance} USDT</b>)."
        ),
        "sw": (
            "💰 <b>Chenji Imeingizwa Kwenye Wallet!</b>\n\n"
            "Oda <code>#{order_code}</code> imepokea <b>{paid} USDT</b> (bei ilikuwa {expected} USDT).\n"
            "Ziada ya <b>+{excess} USDT</b> imewekwa kwenye Wallet yako (Salio jipya: <b>{balance} USDT</b>)."
        ),
    },
    "wallet_underpay_notice": {
        "en": (
            "👛 <b>Underpayment Saved to Your Wallet</b>\n\n"
            "Order <code>#{order_code}</code> received <b>{received} USDT</b> instead of <b>{expected} USDT</b>.\n"
            "Don't worry — we automatically credited <b>+{received} USDT</b> into your Bot Wallet "
            "(New balance: <b>{balance} USDT</b>).\n\n"
            "Top up the remaining <b>{short} USDT</b> or buy any plan using your Wallet!"
        ),
        "sw": (
            "👛 <b>Malipo Pungufu Yamehifadhiwa Kwenye Wallet</b>\n\n"
            "Oda <code>#{order_code}</code> imepokea <b>{received} USDT</b> badala ya <b>{expected} USDT</b>.\n"
            "Usijali — tumeingiza <b>+{received} USDT</b> moja kwa moja kwenye Wallet yako "
            "(Salio jipya: <b>{balance} USDT</b>).\n\n"
            "Ongeza kiasi kilichobaki (<b>{short} USDT</b>) au tumia Wallet yako kununua kifurushi!"
        ),
    },

    "btn_orders": {"en": "📦 My Orders", "sw": "📦 Oda Zangu"},
    "btn_support": {"en": "💬 Support", "sw": "💬 Msaada"},
    "btn_lang": {"en": "🇹🇿 Kiswahili", "sw": "🇬🇧 English"},
    "btn_admin": {"en": "⚙️ Admin Panel", "sw": "⚙️ Admin Panel"},
    "btn_back": {"en": "⬅️ Back", "sw": "⬅️ Rudi Nyuma"},
    "btn_home": {"en": "🏠 Main Menu", "sw": "🏠 Menu Kuu"},
    "btn_verify": {"en": "🔄 Verify Payment", "sw": "🔄 Hakiki Malipo"},
    "btn_pay_qr": {"en": "📷 Payment QR Code", "sw": "📷 Picha ya QR ya Malipo"},
    "btn_cancel_order": {"en": "❌ Cancel Order", "sw": "❌ Ghairi Oda"},
    "btn_resend_qr": {"en": "📦 View / Resend Item", "sw": "📦 Tuma Tena Bidhaa"},

    # Main Menu
    "lang_switched": {
        "en": "✅ Language switched to English.",
        "sw": "✅ Lugha imebadilishwa kwenda Kiswahili.",
    },

    # Shop / Products
    "shop_title": {
        "en": (
            "🛒 <b>Select a Plan</b>\n\n"
            "<blockquote>"
            "Instant delivery right here immediately after payment confirmation."
            "</blockquote>"
        ),
        "sw": (
            "🛒 <b>Chagua Kifurushi</b>\n\n"
            "<blockquote>"
            "Oda yako inatumwa hapa papo hapo mara tu malipo yakithibitika."
            "</blockquote>"
        ),
    },
    "no_products": {
        "en": "😔 No plans are available right now. Please check back shortly.",
        "sw": "😔 Hakuna vifurushi vinavyopatikana kwa sasa. Tafadhali jaribu tena baadaye.",
    },
    "out_of_stock_alert": {
        "en": "❌ This package is currently out of stock. Please pick another plan or contact support.",
        "sw": "❌ Kifurushi hiki kimeisha stoo kwa sasa. Tafadhali chagua kingine au wasiliana na msaada.",
    },
    "product_detail": {
        "en": (
            "🌐 <b>{name}</b>\n\n"
            "<blockquote>"
            "{desc}\n\n"
            "💵 <b>Price:</b> {price}\n"
            "📦 <b>Available Stock:</b> {stock} ready"
            "</blockquote>\n\n"
            "💳 <b>Choose your payment method:</b>"
        ),
        "sw": (
            "🌐 <b>{name}</b>\n\n"
            "<blockquote>"
            "{desc}\n\n"
            "💵 <b>Bei:</b> {price}\n"
            "📦 <b>Stoo Iliyopo:</b> {stock} tayari"
            "</blockquote>\n\n"
            "💳 <b>Chagua njia ya malipo:</b>"
        ),
    },

    # Payment Instructions
    "pay_qr_caption": {
        "en": (
            "📷 <b>Payment QR — {method}</b>\n"
            "💰 Amount: <code>{amount}</code> USDT\n"
            "📍 Target: <code>{target}</code>"
        ),
        "sw": (
            "📷 <b>QR ya Malipo — {method}</b>\n"
            "💰 Kiasi: <code>{amount}</code> USDT\n"
            "📍 Anwani/ID: <code>{target}</code>"
        ),
    },

    # Verification Feedback
    "verify_cooldown": {
        "en": "⏳ Please wait a few seconds before checking again.",
        "sw": "⏳ Tafadhali subiri sekunde chache kabla ya kuhakiki tena.",
    },
    "verify_checking": {
        "en": "🔍 Checking your payment status...",
        "sw": "🔍 Inahakiki hali ya malipo yako...",
    },
    "verify_already_done": {
        "en": "✅ This order is already completed or closed.",
        "sw": "✅ Oda hii tayari imekamilika au imefungwa.",
    },
    "verify_api_error": {
        "en": "⚠️ Temporary connection issue with Binance. Automatic verification will retry in a few seconds.",
        "sw": "⚠️ Kuna changamoto ya muda ya kuwasiliana na Binance. Bot itajaribu tena baada ya sekunde chache.",
    },
    "order_cancelled": {
        "en": "❌ Order <b>#{order_code}</b> has been cancelled.",
        "sw": "❌ Oda <b>#{order_code}</b> imeghairiwa.",
    },
    "order_expired": {
        "en": (
            "⌛ <b>Order #{order_code} expired</b>\n\n"
            "<blockquote>"
            "We did not receive <code>{amount}</code> USDT within {minutes} minutes.\n\n"
            "💡 <b>Already paid?</b> Don't worry — payments that arrive within {grace} minutes after expiry "
            "are still accepted automatically and your order will be sent here.\n"
            "Otherwise, please place a new order."
            "</blockquote>"
        ),
        "sw": (
            "⌛ <b>Oda #{order_code} imeisha muda</b>\n\n"
            "<blockquote>"
            "Hatujapokea <code>{amount}</code> USDT ndani ya dakika {minutes}.\n\n"
            "💡 <b>Umeshalipa?</b> Usijali — malipo yanayofika ndani ya dakika {grace} baada ya muda kuisha "
            "bado yanakubaliwa kiotomatiki na bidhaa yako itatumwa hapa.\n"
            "Vinginevyo, tafadhali fungua oda mpya."
            "</blockquote>"
        ),
    },
    "method_unavailable": {
        "en": "This payment method is not available.",
        "sw": "Njia hii ya malipo haipatikani.",
    },
    "order_not_found": {
        "en": "Order not found.",
        "sw": "Oda haikupatikana.",
    },
    "qr_unavailable": {
        "en": "Item not available for this order yet.",
        "sw": "Bidhaa ya oda hii bado haipatikani.",
    },
    "sending_qr": {
        "en": "📦 Sending your item...",
        "sw": "📦 Inatuma bidhaa yako...",
    },
    "generic_error": {
        "en": "⚠️ Something went wrong. Please try again or contact support.",
        "sw": "⚠️ Kuna tatizo limetokea. Tafadhali jaribu tena au wasiliana na msaada.",
    },

    # Delivery Receipt
    "delivery_receipt": {
        "en": (
            "🎉 <b>Payment Confirmed! Here is Your eSIM</b>\n\n"
            "<blockquote>"
            "🧾 <b>Order:</b> #{order_code}\n"
            "📦 <b>Plan:</b> {product_name}\n"
            "💰 <b>Paid:</b> {amount} USDT ({method})\n"
            "🔑 <b>TX ID:</b> <code>{tx_id}</code>\n"
            "📅 <b>Date:</b> {paid_at} UTC"
            "</blockquote>\n"
            "{extra_code}"
            "\n📱 <i>Scan the QR code above in Settings → Mobile Data / Cellular → Add eSIM.</i>"
        ),
        "sw": (
            "🎉 <b>Malipo Yamethibitishwa! Hii hapa eSIM Yako</b>\n\n"
            "<blockquote>"
            "🧾 <b>Oda:</b> #{order_code}\n"
            "📦 <b>Kifurushi:</b> {product_name}\n"
            "💰 <b>Imelipwa:</b> {amount} USDT ({method})\n"
            "🔑 <b>TX ID:</b> <code>{tx_id}</code>\n"
            "📅 <b>Tarehe:</b> {paid_at} UTC"
            "</blockquote>\n"
            "{extra_code}"
            "\n📱 <i>Scan QR code hapo juu kwenye Settings → Mobile Data / Cellular → Add eSIM.</i>"
        ),
    },
    "paid_no_stock_notice": {
        "en": (
            "✅ <b>Payment Confirmed — Order #{order_code}</b>\n\n"
            "<blockquote>"
            "We received your <b>{amount} USDT</b> payment (TX: <code>{tx_id}</code>).\n"
            "Our instant stock just ran out at the last second. The administrator has been alerted "
            "and will send your order shortly!"
            "</blockquote>\n"
            "💬 Support: {support}"
        ),
        "sw": (
            "✅ <b>Malipo Yamethibitishwa — Oda #{order_code}</b>\n\n"
            "<blockquote>"
            "Tumepokea malipo yako ya <b>{amount} USDT</b> (TX: <code>{tx_id}</code>).\n"
            "Stoo ya papo hapo imeisha sekunde za mwisho. Admin amepokea taarifa "
            "na atakutumia bidhaa yako muda mfupi ujao!"
            "</blockquote>\n"
            "💬 Msaada: {support}"
        ),
    },

    # Orders History
    "orders_title": {
        "en": "📦 <b>Your Recent Orders</b>\n\n<blockquote>Tap any paid order below to view or resend your item.</blockquote>",
        "sw": "📦 <b>Historia ya Oda Zako</b>\n\n<blockquote>Bonyeza oda iliyolipwa hapa chini ili kuona au kutumiwa tena bidhaa yako.</blockquote>",
    },
    "orders_empty": {
        "en": "📦 <b>Your Orders</b>\n\n<blockquote>You haven't placed any orders yet. Tap Buy Now to get started!</blockquote>",
        "sw": "📦 <b>Oda Zako</b>\n\n<blockquote>Bado hujafanya manunuzi yoyote. Bonyeza Nunua Sasa ili kuanza!</blockquote>",
    },

    # Support
}


STRINGS.update(
    {
        "btn_redeem": {"en": "🎟️ Redeem Code", "sw": "🎟️ Redeem"},
        "btn_cancel": {"en": "❌ Cancel", "sw": "❌ Ghairi"},
        "btn_use_id": {"en": "✅ Use this ID", "sw": "✅ Tumia ID hii"},
        "btn_change_id": {"en": "✏️ Change ID", "sw": "✏️ Badilisha ID"},
        "btn_other_payer": {
            "en": "🧾 Submit Pay Order / Tx ID",
            "sw": "🧾 Wasilisha Order ID / Tx ID",
        },
        "btn_submit_txid": {"en": "🧾 Submit TxID", "sw": "🧾 Wasilisha TxID"},
        "welcome": {
            "en": (
                "🌍 <b>{store_name}</b>\n\n"
                "<blockquote>"
                "⚡ <b>Instant Automated Delivery</b>\n"
                "Selcom Lipa · Binance Pay · USDT (BEP20) · Wallet · Redeem Code\n"
                "Your order arrives right here automatically once confirmed!"
                "</blockquote>\n\n"
                "👇 Choose an option below to get started:"
            ),
            "sw": (
                "🌍 <b>{store_name}</b>\n\n"
                "<blockquote>"
                "⚡ <b>Huduma ya Haraka Kiotomatiki</b>\n"
                "Lipa kupitia <b>Lipa kwa Simu (Selcom)</b>, <b>Binance Pay</b>, <b>USDT (BEP20)</b>, <b>Wallet</b>, au <b>Redeem Code</b>.\n"
                "Oda yako inatumwa hapa moja kwa moja mara tu malipo yakithibitika!"
                "</blockquote>\n\n"
                "👇 Chagua huduma hapa chini ili kuanza:"
            ),
        },
        # ---------------- Binance Pay (sender-ID matching) ----------------
        "ask_binance_id": {
            "en": (
                "🆔 <b>Your Binance ID</b>\n\n"
                "<blockquote>Enter your Binance ID so our system can detect your payment automatically and "
                "deliver your order instantly. Safe — used only to match your transfer. "
                "It is not a password and gives no access to your account.</blockquote>\n"
                "Send your Binance ID (numbers only):"
            ),
            "sw": (
                "🆔 <b>Binance ID Yako</b>\n\n"
                "<blockquote>Weka Binance ID yako ili mfumo utambue malipo yako kiotomatiki na kukutumia bidhaa yako papo hapo. "
                "Ni salama — inatumika kutambua muamala wako tu. Si nenosiri na haifungui akaunti yako.</blockquote>\n"
                "Tuma Binance ID yako (namba tu):"
            ),
        },
        "confirm_binance_id": {
            "en": (
                "🆔 Saved Binance ID: <code>{binance_id}</code>\n\n"
                "Use it for this order? Choose <b>Change ID</b> if someone else is paying for you."
            ),
            "sw": (
                "🆔 Binance ID uliyohifadhi: <code>{binance_id}</code>\n\n"
                "Tumia ID hii kwa oda hii? Chagua <b>Badilisha ID</b> kama analipiwa na mtu mwingine."
            ),
        },
        "binance_id_invalid": {
            "en": "⚠️ That does not look like a Binance ID (numbers only, 5–20 digits). Please try again.",
            "sw": "⚠️ Hiyo haionekani kuwa Binance ID (namba tu, tarakimu 5–20). Jaribu tena.",
        },
        "pay_binance_pay": {
            "en": (
                "🧾 <b>Order #{order_code}</b>\n"
                "📦 <b>Plan:</b> {product_name}\n\n"
                "<blockquote>"
                "💰 <b>Send:</b> <code>{amount}</code> <b>USDT</b>\n\n"
                "🆔 <b>Binance Pay ID (receiver):</b> <code>{pay_id}</code>\n"
                "👤 <b>Name:</b> {nickname}\n"
                "🔎 <b>Your Binance ID (sender):</b> <code>{payer_id}</code>\n"
                "⏳ <b>Pay before:</b> {expires_utc} UTC ({minutes} min)"
                "</blockquote>\n\n"
                "<b>How to pay:</b>\n"
                "1️⃣ Open Binance → Pay → Send.\n"
                "2️⃣ Enter the Pay ID above and <code>{amount}</code> USDT, from the account with the ID shown.\n"
                "3️⃣ Come back here. Your order arrives automatically (checked every {interval}s), "
                "or tap <b>Verify Payment</b>.\n\n"
                "👥 Someone else is paying from another account? Tap the Order ID button below and paste the "
                "<b>Order ID</b> of the transfer."
            ),
            "sw": (
                "🧾 <b>Oda #{order_code}</b>\n"
                "📦 <b>Kifurushi:</b> {product_name}\n\n"
                "<blockquote>"
                "💰 <b>Tuma:</b> <code>{amount}</code> <b>USDT</b>\n\n"
                "🆔 <b>Binance Pay ID (mpokeaji):</b> <code>{pay_id}</code>\n"
                "👤 <b>Jina:</b> {nickname}\n"
                "🔎 <b>Binance ID yako (mtumaji):</b> <code>{payer_id}</code>\n"
                "⏳ <b>Lipa kabla ya:</b> {expires_utc} UTC (dakika {minutes})"
                "</blockquote>\n\n"
                "<b>Jinsi ya kulipa:</b>\n"
                "1️⃣ Fungua Binance → Pay → Send.\n"
                "2️⃣ Weka Pay ID hapo juu na <code>{amount}</code> USDT, kutoka akaunti yenye ID iliyoonyeshwa.\n"
                "3️⃣ Rudi hapa. Bidhaa yako itafika yenyewe (inahakikiwa kila sekunde {interval}), "
                "au bonyeza <b>Hakiki Malipo</b>.\n\n"
                "👥 Analipiwa na mtu mwingine kutoka akaunti tofauti? Bonyeza kitufe cha Order ID hapa chini na "
                "bandika <b>Order ID</b> ya muamala."
            ),
        },
        "ask_pay_order_id": {
            "en": (
                "🧾 <b>Submit Binance Pay Order / Transaction ID</b>\n\n"
                "<blockquote>Open your Binance Pay transfer (Pay → History → the payment) and copy its "
                "<b>Order ID</b> or <b>Transaction ID</b>, then paste it here.</blockquote>"
            ),
            "sw": (
                "🧾 <b>Wasilisha Order ID / Transaction ID ya Binance Pay</b>\n\n"
                "<blockquote>Fungua muamala wako wa Binance Pay (Pay → History → muamala huo) kisha unakili "
                "<b>Order ID</b> au <b>Transaction ID</b> na uibandike hapa.</blockquote>"
            ),
        },
        "pay_order_id_invalid": {
            "en": "⚠️ That does not look like an Order ID. Copy it from the transfer details and try again.",
            "sw": "⚠️ Hiyo haionekani kuwa Order ID. Inakili kwenye maelezo ya muamala kisha jaribu tena.",
        },
        # ---------------- BEP20 (TxID submission) ----------------
        "pay_onchain": {
            "en": (
                "🧾 <b>Order #{order_code}</b>\n"
                "📦 <b>Plan:</b> {product_name}\n\n"
                "<blockquote>"
                "💰 <b>Exact Price:</b> <code>{amount}</code> <b>USDT</b>\n\n"
                "🌐 <b>Network:</b> {network}\n"
                "🏦 <b>Address:</b>\n<code>{address}</code>\n\n"
                "⏳ <b>Order valid for:</b> {minutes} min (until {expires_utc} UTC)"
                "</blockquote>\n\n"
                "<b>Before you send:</b>\n"
                "• Use ONLY <b>USDT</b> on <b>BEP20 (BSC)</b>. Another network = lost funds.\n"
                "• Send <code>{amount}</code> USDT as shown above.\n"
                "• Using Binance? <b>Binance Pay</b> is free and instant.\n\n"
                "<b>After sending</b> tap <b>Submit TxID</b> and paste your TxID (or BscScan link). "
                "Your order arrives automatically once the network confirms (checked every {interval}s)."
            ),
            "sw": (
                "🧾 <b>Oda #{order_code}</b>\n"
                "📦 <b>Kifurushi:</b> {product_name}\n\n"
                "<blockquote>"
                "💰 <b>Bei Kamili:</b> <code>{amount}</code> <b>USDT</b>\n\n"
                "🌐 <b>Mtandao:</b> {network}\n"
                "🏦 <b>Anwani:</b>\n<code>{address}</code>\n\n"
                "⏳ <b>Oda ni halali kwa:</b> dakika {minutes} (hadi {expires_utc} UTC)"
                "</blockquote>\n\n"
                "<b>Kabla ya kutuma:</b>\n"
                "• Tumia <b>USDT</b> pekee kwenye <b>BEP20 (BSC)</b>. Mtandao mwingine = pesa zinapotea.\n"
                "• Tuma kiasi husika cha <code>{amount}</code> USDT kama kinavyoonekana hapo juu.\n"
                "• Unatumia Binance? <b>Binance Pay</b> ni bure na ya papo hapo.\n\n"
                "<b>Baada ya kutuma</b> bonyeza <b>Wasilisha TxID</b> na ubandike TxID yako (au link ya BscScan). "
                "Bidhaa yako itafika yenyewe mtandao ukishathibitisha (inahakikiwa kila sekunde {interval})."
            ),
        },
        "ask_txid": {
            "en": (
                "🧾 <b>Submit your TxID</b>\n\n"
                "<blockquote>Paste the transaction hash (<code>0x…</code>) or the BscScan link.\n"
                "Sent from Binance to our Binance address? Paste the <b>Internal transfer</b> number "
                "from your withdrawal details.</blockquote>"
            ),
            "sw": (
                "🧾 <b>Wasilisha TxID yako</b>\n\n"
                "<blockquote>Bandika hash ya muamala (<code>0x…</code>) au link ya BscScan.\n"
                "Ulituma kutoka Binance kwenda anwani yetu ya Binance? Bandika namba ya <b>Internal transfer</b> "
                "kwenye maelezo ya muamala.</blockquote>"
            ),
        },
        "pay_order_id_received": {
            "en": "✅ Order ID received. Your order arrives automatically as soon as the payment is matched.",
            "sw": "✅ Order ID imepokelewa. Bidhaa yako itafika yenyewe mara tu malipo yakilinganishwa.",
        },
        "redeem_admin_label": {"en": "Redeem Code", "sw": "Redeem Code"},
        "cancel_blocked": {
            "en": "A TxID is attached to this order, so it cannot be cancelled. It completes automatically, or contact support.",
            "sw": "TxID imeshaunganishwa na oda hii, hivyo haiwezi kughairiwa. Itakamilika yenyewe, au wasiliana na msaada.",
        },
        "txid_invalid": {
            "en": "⚠️ I could not find a valid TxID in your message. Paste the 0x… hash, a BscScan link, or the internal transfer number.",
            "sw": "⚠️ Sikuona TxID sahihi kwenye ujumbe wako. Bandika hash ya 0x…, link ya BscScan, au namba ya internal transfer.",
        },
        "txid_duplicate": {
            "en": "⚠️ This TxID is already linked to another order or was already used. If this is your payment, contact {support}.",
            "sw": "⚠️ TxID hii tayari imeunganishwa na oda nyingine au imeshatumika. Kama ni malipo yako, wasiliana na {support}.",
        },
        "txid_closed": {
            "en": "⚠️ This order is no longer open for payment.",
            "sw": "⚠️ Oda hii haipokei malipo tena.",
        },
        "txid_received": {
            "en": "✅ Your TxID was received, we are waiting for network confirmation — you will get your order automatically once it completes.",
            "sw": "✅ TxID yako imepokelewa, tunasubiri uthibitisho wa mtandao — utapokea bidhaa yako kiotomatiki ikishakamilika.",
        },
        "txid_underpaid": {
            "en": (
                "⚠️ <b>Order #{order_code}: payment too low</b>\n\n"
                "<blockquote>Received: <code>{received}</code> USDT\nRequired: <code>{amount}</code> USDT</blockquote>\n"
                "The network fee may have been deducted. Contact {support} with your TxID."
            ),
            "sw": (
                "⚠️ <b>Oda #{order_code}: malipo ni pungufu</b>\n\n"
                "<blockquote>Kilichofika: <code>{received}</code> USDT\nKinachohitajika: <code>{amount}</code> USDT</blockquote>\n"
                "Huenda makato ya network yamepunguzwa. Wasiliana na {support} ukitaja TxID yako."
            ),
        },
        "txid_old": {
            "en": "⚠️ Order #{order_code}: that transfer was made BEFORE this order was created, so it cannot be used. Contact {support}.",
            "sw": "⚠️ Oda #{order_code}: muamala huo ulifanyika KABLA oda hii haijaundwa, hivyo haukubaliki. Wasiliana na {support}.",
        },
        "txid_wrong_address": {
            "en": "⚠️ Order #{order_code}: that transfer did not arrive at our address. Contact {support}.",
            "sw": "⚠️ Oda #{order_code}: muamala huo haukufika kwenye anwani yetu. Wasiliana na {support}.",
        },
        "txid_problem": {
            "en": "⚠️ Order #{order_code}: there is a problem with this payment. Please contact {support} with your TxID.",
            "sw": "⚠️ Oda #{order_code}: kuna tatizo na malipo haya. Tafadhali wasiliana na {support} ukitaja TxID yako.",
        },
        "txid_abandoned": {
            "en": "⌛ Order #{order_code}: we never saw your TxID arrive on our side. If you paid, contact {support} with the TxID.",
            "sw": "⌛ Oda #{order_code}: hatukuona TxID yako ikifika kwetu. Kama ulilipa, wasiliana na {support} ukitaja TxID.",
        },
        "verify_need_txid": {
            "en": "Tap Submit TxID after you send the payment.",
            "sw": "Bonyeza Wasilisha TxID baada ya kutuma malipo.",
        },
        "verify_not_found": {
            "en": (
                "⏳ Payment for Order #{order_code} not found yet.\n"
                "If you just sent <code>{amount}</code> USDT, wait 1–2 minutes and tap Verify again. "
                "No action needed if you already paid — it is detected automatically."
            ),
            "sw": (
                "⏳ Malipo ya Oda #{order_code} bado hayajaonekana.\n"
                "Kama umetuma <code>{amount}</code> USDT, subiri dakika 1–2 kisha bonyeza Hakiki tena. "
                "Kama tayari umelipa, huhitaji kufanya kitu — inagunduliwa yenyewe."
            ),
        },
        # ---------------- closing a payment message ----------------
        "order_paid_closed": {
            "en": "✅ <b>Order #{order_code} — paid.</b>\nThis payment request is closed. Your order was sent below.",
            "sw": "✅ <b>Oda #{order_code} — imelipwa.</b>\nOmbi hili la malipo limefungwa. Bidhaa yako imetumwa hapa chini.",
        },
        "order_expired_closed": {
            "en": (
                "⌛ <b>Order #{order_code} expired.</b>\n"
                "Do NOT send funds to this request. Already paid? It is still detected for {grace} min."
            ),
            "sw": (
                "⌛ <b>Oda #{order_code} imeisha muda.</b>\n"
                "USITUME pesa kwa ombi hili. Umeshalipa? Bado inagunduliwa kwa dakika {grace}."
            ),
        },
        "order_superseded_closed": {
            "en": "❌ <b>Order #{order_code} was replaced by a newer order.</b> Do not pay this one.",
            "sw": "❌ <b>Oda #{order_code} imebadilishwa na oda mpya.</b> Usilipe hii.",
        },
        "order_limit": {
            "en": "⏳ You have too many unpaid orders. Pay or cancel one, or wait a few minutes.",
            "sw": "⏳ Una oda nyingi ambazo hazijalipwa. Lipia au ghairi moja, au subiri dakika chache.",
        },
        # ---------------- Redeem ----------------
        "ask_redeem": {
            "en": (
                "🎟️ <b>Redeem Code</b>\n\n"
                "<blockquote>Send your code now, e.g. <code>ESIM-XXXX-XXXX-XXXX-XXXX-XXXX</code>.\n"
                "Your message is deleted right away to keep the code private.</blockquote>"
            ),
            "sw": (
                "🎟️ <b>Redeem Code</b>\n\n"
                "<blockquote>Tuma code yako sasa, mfano <code>ESIM-XXXX-XXXX-XXXX-XXXX-XXXX</code>.\n"
                "Ujumbe wako unafutwa mara moja ili code ibaki siri.</blockquote>"
            ),
        },
        "redeem_bad": {
            "en": "❌ The code is incorrect or has already been used.",
            "sw": "❌ Code si sahihi au imeshatumika.",
        },
        "redeem_locked": {
            "en": "🔒 Too many failed attempts. Try again in {minutes} min.",
            "sw": "🔒 Majaribio mengi yameshindwa. Jaribu tena baada ya dakika {minutes}.",
        },
        "redeem_ok": {
            "en": "✅ Code accepted! Your item is on its way. You can find it later in My Orders.",
            "sw": "✅ Code imekubaliwa! Bidhaa yako inatumwa. Utaipata baadaye kwenye Oda Zangu.",
        },
        "delivery_receipt_redeem": {
            "en": (
                "🎉 <b>Code Redeemed! Here is Your eSIM</b>\n\n"
                "<blockquote>"
                "🧾 <b>Order:</b> #{order_code}\n"
                "📦 <b>Plan:</b> {product_name}\n"
                "🎟️ <b>Method:</b> Redeem Code\n"
                "📅 <b>Date:</b> {paid_at} UTC"
                "</blockquote>\n"
                "{extra_code}"
                "\n📱 <i>Scan the QR code above in Settings → Mobile Data / Cellular → Add eSIM.</i>"
            ),
            "sw": (
                "🎉 <b>Code Imekubaliwa! Hii hapa eSIM Yako</b>\n\n"
                "<blockquote>"
                "🧾 <b>Oda:</b> #{order_code}\n"
                "📦 <b>Kifurushi:</b> {product_name}\n"
                "🎟️ <b>Njia:</b> Redeem Code\n"
                "📅 <b>Tarehe:</b> {paid_at} UTC"
                "</blockquote>\n"
                "{extra_code}"
                "\n📱 <i>Scan QR code hapo juu kwenye Settings → Mobile Data / Cellular → Add eSIM.</i>"
            ),
        },
        "support_text": {
            "en": (
                "💬 <b>Help &amp; Support</b>\n\n"
                "<blockquote>"
                "💳 <b>Payment problem?</b>\n"
                "• <b>Mobile Money (Selcom Lipa):</b> pay the exact TZS amount shown, then tap Send Selcom SMS and paste ONLY the SMS from Selcom.\n"
                "• <b>Binance Pay:</b> put your Order Code in the Note for auto-verify, or paste the Order/Tx ID (free, instant).\n"
                "• <b>USDT BEP20:</b> make sure the amount that <b>arrives</b> is at least the price, then tap Submit TxID.\n"
                "• Paid but nothing arrived? Wait 2 minutes, then tap <b>My Orders</b> → your order → Verify.\n\n"
                "🙋 <b>Still stuck?</b> Tap <b>✉️ Write to Live Support</b> below ({support}) and send your Order number — we help you right here in the bot."
                "</blockquote>"
            ),
            "sw": (
                "💬 <b>Msaada &amp; Mwongozo</b>\n\n"
                "<blockquote>"
                "💳 <b>Tatizo la malipo?</b>\n"
                "• <b>Lipa kwa Simu (Selcom):</b> lipa kiasi kamili cha TZS, kisha bonyeza Tuma SMS ya Selcom na upaste meseji iliyotoka Selcom pekee.\n"
                "• <b>Binance Pay:</b> weka namba ya Oda kwenye Note kuthibitisha kiotomatiki, au bandika Order/Tx ID (bure, papo hapo).\n"
                "• <b>USDT BEP20:</b> hakikisha kiasi kinachofika ni angalau bei, kisha bonyeza Wasilisha TxID.\n"
                "• Umelipa lakini hakuna kilichofika? Subiri dakika 2, kisha bonyeza <b>Oda Zangu</b> → oda yako → Hakiki.\n\n"
                "🙋 <b>Bado umekwama?</b> Bonyeza <b>✉️ Andika Tatizo (Live Support)</b> hapa chini ({support}) ukitaja namba ya Oda — utahudumiwa hapa hapa ndani ya bot."
                "</blockquote>"
            ),
        },
    }
)


# ---------------- Selcom Lipa Namba (manual TZS payment) ----------------
STRINGS.update(
    {
        "btn_send_proof": {
            "en": '📩 Send Selcom SMS',
            "sw": '📩 Tuma SMS ya Selcom',
        },
        "pay_selcom": {
            "en": '🧾 <b>Order #{order_code}</b>\n📦 <b>Plan:</b> {product_name}\n\n<blockquote>💰 <b>Amount to pay:</b> <code>{amount_tzs}</code> <b>TZS</b>\n🏪 <b>Lipa Namba (TZ Only):</b> <code>{lipa_number}</code>\n⏳ <b>Pay before:</b> {expires_utc} UTC ({minutes} min)</blockquote>\n\n⚠️ <b>Mobile Money ONLY</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). <b>Do NOT pay via Bank.</b>\n👇 <b>Tap your mobile network below first</b> to view payment steps and unlock the <b>Send Selcom SMS</b> button.',
            "sw": '🧾 <b>Oda #{order_code}</b>\n📦 <b>Kifurushi:</b> {product_name}\n\n<blockquote>💰 <b>Kiasi cha kulipa:</b> <code>{amount_tzs}</code> <b>TZS</b>\n🏪 <b>Lipa Namba (Tanzania Pekee):</b> <code>{lipa_number}</code>\n⏳ <b>Lipa kabla ya:</b> {expires_utc} UTC (dakika {minutes})</blockquote>\n\n⚠️ <b>Tumia Mobile Money PEKEE</b> (M-Pesa, Mixx by Yas, Airtel Money, Halopesa). <b>USILIPIE kupitia Benki.</b>\n👇 <b>Chagua mtandao wako wa simu hapa chini kwanza</b> kuona hatua za kulipa na kitufe cha <b>Tuma SMS ya Selcom</b>.',
        },
        "ask_payment_proof": {
            "en": '📩 <b>Paste the SMS from Selcom now</b>\n\n<blockquote>After paying <code>{amount_tzs}</code> TZS for order <b>#{order_code}</b>, you will receive <b>2 SMS</b> — one from your mobile network (M-Pesa/Mixx/Airtel/Halopesa) and another from <b>Selcom</b>.\n\n✅ Copy and paste <b>ONLY the SMS from Selcom</b> here.\n🚫 Do NOT send your mobile network SMS and do NOT send a screenshot.</blockquote>',
            "sw": '📩 <b>Tuma meseji (SMS) kutoka Selcom sasa hivi</b>\n\n<blockquote>Ukishalipa <code>{amount_tzs}</code> TZS kwa oda <b>#{order_code}</b>, utaingiziwa <b>meseji 2</b> — moja ya mtandao wako wa simu (M-Pesa, Mixx, Airtel au Halopesa) na nyingine kutoka <b>Selcom</b>.\n\n✅ Nakili (copy) na upaste hapa <b>meseji iliyotoka Selcom PEKEE</b>.\n🚫 USITUME meseji ya mtandao wako wala picha/screenshot.</blockquote>',
        },
        "proof_need_photo": {
            "en": '⚠️ Please copy and paste the <b>SMS from Selcom</b> as text — do NOT send a screenshot/photo. Or tap Cancel.',
            "sw": '⚠️ Tafadhali nakili (copy) na upaste <b>meseji iliyotoka Selcom</b> kama maandishi — USITUME picha/screenshot. Au bonyeza Ghairi.',
        },
        "proof_duplicate": {
            "en": '🚫 <b>Duplicate payment SMS blocked</b>\n\n<blockquote>This payment SMS was already used on another order. Please paste the SMS of your NEW payment, or contact {support}.</blockquote>',
            "sw": '🚫 <b>Meseji hii ya malipo imeshatumika</b>\n\n<blockquote>Meseji hii ya malipo tayari imetumika kwenye oda nyingine. Tafadhali tuma meseji ya malipo yako MAPYA, au wasiliana na {support}.</blockquote>',
        },
        "manual_rejected_reason": {
            "en": (
                "🚫 <b>Payment not confirmed — order #{order_code}</b>\n\n"
                "<blockquote><b>Reason:</b> {reason}\n\n"
                "Please contact support ({support}) or place a new order.</blockquote>"
            ),
            "sw": (
                "🚫 <b>Malipo hayajathibitishwa — oda #{order_code}</b>\n\n"
                "<blockquote><b>Sababu:</b> {reason}\n\n"
                "Tafadhali wasiliana na msaada ({support}) au weka oda mpya.</blockquote>"
            ),
        },
        "manual_request_new_proof_note": {
            "en": '💬 <b>Message from Admin — order #{order_code}</b>\n\n<blockquote>{note}\n\nYour order is still open (expected: <code>{amount_tzs}</code> TZS). Tap <b>Send Selcom SMS</b> below and paste the SMS from <b>Selcom</b> once ready.</blockquote>',
            "sw": '💬 <b>Ujumbe kutoka kwa Admin — oda #{order_code}</b>\n\n<blockquote>{note}\n\nOda yako bado iko wazi (kiasi kamili: <code>{amount_tzs}</code> TZS). Bonyeza <b>Tuma SMS ya Selcom</b> hapa chini na upaste meseji kutoka <b>Selcom</b> ukiwa tayari.</blockquote>',
        },
        "manual_request_new_proof": {
            "en": '📩 <b>Selcom SMS needed — order #{order_code}</b>\n\n<blockquote>We could not verify the previous message. Your order is still open (no need to create a new one).\n\nTap <b>Send Selcom SMS</b> below and paste ONLY the confirmation SMS from <b>Selcom</b> (amount: <code>{amount_tzs}</code> TZS).</blockquote>',
            "sw": '📩 <b>Tuma tena meseji ya Selcom — oda #{order_code}</b>\n\n<blockquote>Hatukuweza kuhakiki meseji ya awali. Oda yako bado iko wazi (huhitaji kuunda oda mpya).\n\nBonyeza <b>Tuma SMS ya Selcom</b> hapa chini kisha paste meseji iliyotoka <b>Selcom pekee</b> (kiasi: <code>{amount_tzs}</code> TZS).</blockquote>',
        },
        "proof_received": {
            "en": '✅ <b>Payment SMS received — order #{order_code}</b>\n\n<blockquote>We are confirming your payment. Your order will be delivered here automatically as soon as confirmation completes.</blockquote>',
            "sw": '✅ <b>Meseji ya malipo imepokelewa — oda #{order_code}</b>\n\n<blockquote>Tunathibitisha malipo yako. Bidhaa yako itatumwa hapa kiotomatiki mara tu uthibitisho utakapokamilika.</blockquote>',
        },
        "proof_closed": {
            "en": "ℹ️ A receipt was already sent for this order, or the order is closed.",
            "sw": "ℹ️ Risiti ya oda hii tayari ilishatumwa, au oda imefungwa.",
        },
        "proof_limit": {
            "en": "⏳ You already have {max} orders waiting for admin approval. Please wait until they are checked.",
            "sw": "⏳ Tayari una oda {max} zinazosubiri idhini ya admin. Tafadhali subiri zihakikiwe kwanza.",
        },
        "selcom_limit": {
            "en": "⏳ You already have orders waiting for admin approval. Please wait until they are checked.",
            "sw": "⏳ Tayari una oda zinazosubiri idhini ya admin. Tafadhali subiri zihakikiwe kwanza.",
        },
        "selcom_qr_missing": {
            "en": "ℹ️ No payment QR is available right now. Please pay with the Lipa Namba above.",
            "sw": "ℹ️ Hakuna picha ya QR kwa sasa. Tafadhali lipa kwa Lipa Namba iliyo hapo juu.",
        },
        "selcom_qr_caption": {
            "en": "🇹🇿 <b>Selcom Lipa QR</b>\nAmount: <code>{amount_tzs}</code> TZS\nLipa Namba: <code>{lipa_number}</code>",
            "sw": "🇹🇿 <b>Selcom Lipa QR</b>\nKiasi: <code>{amount_tzs}</code> TZS\nLipa Namba: <code>{lipa_number}</code>",
        },
        "selcom_verify_manual": {
            "en": 'ℹ️ Tap Send Selcom SMS and paste ONLY the SMS from Selcom.',
            "sw": 'ℹ️ Bonyeza Tuma SMS ya Selcom kisha paste meseji iliyotoka Selcom pekee.',
        },
        "selcom_order_expired": {
            "en": '⌛ <b>Order #{order_code} expired</b>\n\n<blockquote>No payment SMS was received within {minutes} minutes.\nAlready paid? Contact support: {support}. Otherwise please place a new order.</blockquote>',
            "sw": '⌛ <b>Oda #{order_code} imeisha muda</b>\n\n<blockquote>Hakuna meseji ya malipo iliyopokelewa ndani ya dakika {minutes}.\nUmeshalipa? Wasiliana na msaada: {support}. Vinginevyo weka oda mpya.</blockquote>',
        },
        "dalipay_order_expired": {
            "en": '⌛ <b>Order #{order_code} expired</b>\n\n<blockquote>Mobile Money payment of <code>{amount_tzs}</code> TZS was not completed within {minutes} minutes.\nAlready paid? It is still detected automatically for {grace} min, or contact support: {support}.</blockquote>',
            "sw": '⌛ <b>Oda #{order_code} imeisha muda</b>\n\n<blockquote>Malipo ya simu ya <code>{amount_tzs}</code> TZS hayakukamilika ndani ya dakika {minutes}.\nUmeshalipa? Bado yanagunduliwa kiotomatiki kwa dakika {grace}, au wasiliana na msaada: {support}.</blockquote>',
        },
        "selcom_expired_closed": {
            "en": "⌛ <b>Order #{order_code} expired.</b>\nDo NOT pay for this order. Already paid? Contact support.",
            "sw": "⌛ <b>Oda #{order_code} imeisha muda.</b>\nUSILIPE oda hii. Umeshalipa? Wasiliana na msaada.",
        },
        "manual_rejected": {
            "en": '🚫 <b>Payment not confirmed — order #{order_code}</b>\n\n<blockquote>We could not confirm your payment from the SMS provided.\nPlease contact support ({support}) or place a new order.</blockquote>',
            "sw": '🚫 <b>Malipo hayajathibitishwa — oda #{order_code}</b>\n\n<blockquote>Hatukuweza kuthibitisha malipo yako kupitia meseji uliyotuma.\nTafadhali wasiliana na msaada ({support}) au weka oda mpya.</blockquote>',
        },
        "manual_paid_no_stock": {
            "en": (
                "✅ <b>Payment Confirmed — Order #{order_code}</b>\n\n"
                "<blockquote>We received your <b>{amount_tzs} TZS</b> payment. Our instant stock just ran out. "
                "The administrator has been alerted and will send your order shortly!</blockquote>\n"
                "💬 Support: {support}"
            ),
            "sw": (
                "✅ <b>Malipo Yamethibitishwa — Oda #{order_code}</b>\n\n"
                "<blockquote>Tumepokea malipo yako ya <b>TZS {amount_tzs}</b>. Stoo ya papo hapo imeisha sasa hivi. "
                "Admin ameshaarifiwa na atakutumia bidhaa yako hivi punde!</blockquote>\n"
                "💬 Msaada: {support}"
            ),
        },
        "delivery_receipt_tzs": {
            "en": (
                "🎉 <b>Payment Confirmed! Here is Your eSIM</b>\n\n"
                "<blockquote>"
                "🧾 <b>Order:</b> #{order_code}\n"
                "📦 <b>Plan:</b> {product_name}\n"
                "💰 <b>Paid:</b> {amount_tzs} TZS ({method})\n"
                "📅 <b>Date:</b> {paid_at} UTC"
                "</blockquote>\n"
                "{extra_code}"
                "\n📱 <i>Scan the QR code above in Settings → Mobile Data / Cellular → Add eSIM.</i>"
            ),
            "sw": (
                "🎉 <b>Malipo Yamethibitishwa! Hii hapa eSIM Yako</b>\n\n"
                "<blockquote>"
                "🧾 <b>Oda:</b> #{order_code}\n"
                "📦 <b>Kifurushi:</b> {product_name}\n"
                "💰 <b>Imelipwa:</b> TZS {amount_tzs} ({method})\n"
                "📅 <b>Tarehe:</b> {paid_at} UTC"
                "</blockquote>\n"
                "{extra_code}"
                "\n📱 <i>Scan QR code hapo juu kwenye Settings → Mobile Data / Cellular → Add eSIM.</i>"
            ),
        },
    }
)


STRINGS.update(
    {
        "btn_ios_install": {
            "en": "🍎 1-Tap Install eSIM (iPhone iOS 17.4+)",
            "sw": "🍎 Weka eSIM Kwa Bonyezo 1 (iPhone iOS 17.4+)",
        },
        "btn_waitlist_join": {
            "en": "🔔 Notify Me When Back in Stock",
            "sw": "🔔 Nijulishe Ikirudi",
        },
        "btn_buy_now": {
            "en": "🛒 Buy Now",
            "sw": "🛒 Nunua Sasa",
        },
        "out_of_stock_detail": {
            "en": (
                "🌐 <b>{name}</b>\n\n"
                "<blockquote>"
                "{desc}\n\n"
                "💵 <b>Price:</b> {price}\n"
                "📦 <b>Stock:</b> ⛔ Out of stock right now"
                "</blockquote>\n\n"
                "🔔 Tap <b>Notify Me When Back in Stock</b> below and we will alert you automatically "
                "the moment fresh stock is added!"
            ),
            "sw": (
                "🌐 <b>{name}</b>\n\n"
                "<blockquote>"
                "{desc}\n\n"
                "💵 <b>Bei:</b> {price}\n"
                "📦 <b>Stoo:</b> ⛔ Imeisha kwa sasa"
                "</blockquote>\n\n"
                "🔔 Bonyeza <b>Nijulishe Ikirudi</b> hapa chini na bot itakutumia ujumbe papo hapo "
                "stoo mpya ikipakiwa!"
            ),
        },
        "waitlist_joined": {
            "en": (
                "🔔 <b>You're on the waitlist!</b>\n\n"
                "<blockquote>We will message you right here as soon as <b>{name}</b> is back in stock.</blockquote>"
            ),
            "sw": (
                "🔔 <b>Umeingizwa kwenye orodha ya kusubiri!</b>\n\n"
                "<blockquote>Tutakutumia ujumbe hapa mara tu <b>{name}</b> itakaporudi stoo.</blockquote>"
            ),
        },
        "waitlist_already": {
            "en": (
                "🔔 <b>Already subscribed</b>\n\n"
                "<blockquote>You are already on the waitlist for <b>{name}</b>. We'll notify you as soon as it's back!</blockquote>"
            ),
            "sw": (
                "🔔 <b>Tayari umesajiliwa</b>\n\n"
                "<blockquote>Tayari uko kwenye orodha ya kusubiri <b>{name}</b>. Tutakujulisha mara tu ikirudi!</blockquote>"
            ),
        },
        "waitlist_restocked": {
            "en": (
                "🎉 <b>Back in Stock — {name}!</b>\n\n"
                "<blockquote>Fresh stock has just arrived (<b>{stock}</b> ready).\n"
                "Tap <b>Buy Now</b> below to get yours before it sells out!</blockquote>"
            ),
            "sw": (
                "🎉 <b>Stoo Imerudi — {name}!</b>\n\n"
                "<blockquote>Stoo mpya imepakiwa sasa hivi (<b>{stock}</b> tayari).\n"
                "Bonyeza <b>Nunua Sasa</b> hapa chini uipate kabla haijaisha!</blockquote>"
            ),
        },
    }
)


STRINGS.update(
    {
        "btn_referral": {
            "en": "🤝 Invite & Earn",
            "sw": "🤝 Alika & Pata",
        },
        "btn_share_ref": {
            "en": "📤 Share My Link",
            "sw": "📤 Sambaza Link Yangu",
        },
        "btn_apply_coupon": {
            "en": "🏷️ Enter Promo Code",
            "sw": "🏷️ Weka Kodi ya Punguzo (Promo)",
        },
        "btn_remove_coupon": {
            "en": "❌ Remove Promo ({code})",
            "sw": "❌ Ondoa Kuponi ({code})",
        },
        "referral_page": {
            "en": (
                "🤝 <b>Referral & Affiliate Program</b>\n\n"
                "<blockquote>"
                "Invite friends with your personal link below. Every time someone you invite completes an order, "
                "you automatically earn <b>{pct}%</b> commission straight into your Bot Wallet!\n\n"
                "👥 <b>Friends invited:</b> {count}\n"
                "💸 <b>Total earned:</b> {earned} USDT\n"
                "👛 <b>Wallet balance:</b> <b>{wallet} USDT</b>"
                "</blockquote>\n\n"
                "🔗 <b>Your Referral Link (tap to copy):</b>\n<code>{link}</code>"
            ),
            "sw": (
                "🤝 <b>Mfumo wa Kualika Marafiki (Referral)</b>\n\n"
                "<blockquote>"
                "Alika marafiki kwa kutumia link yako hapa chini. Kila rafiki uliyemwalika akinunua kifurushi au bidhaa, "
                "unapata kamisheni ya <b>{pct}%</b> moja kwa moja kwenye salio lako la Wallet!\n\n"
                "👥 <b>Marafiki ulioalika:</b> {count}\n"
                "💸 <b>Jumla ya kamisheni:</b> {earned} USDT\n"
                "👛 <b>Salio la Wallet:</b> <b>{wallet} USDT</b>"
                "</blockquote>\n\n"
                "🔗 <b>Link yako ya mwaliko (gusa kunakili):</b>\n<code>{link}</code>"
            ),
        },
        "referral_earned_notice": {
            "en": (
                "🎉 <b>You earned a referral commission!</b>\n\n"
                "<blockquote>"
                "Someone you invited just completed order <code>#{order_code}</code>.\n"
                "💸 <b>Earned ({pct}%):</b> +{comm} USDT\n"
                "👛 <b>New Wallet Balance:</b> <b>{balance} USDT</b>"
                "</blockquote>"
            ),
            "sw": (
                "🎉 <b>Umepata kamisheni ya mwaliko!</b>\n\n"
                "<blockquote>"
                "Rafiki uliyemwalika amekamilisha malipo ya oda <code>#{order_code}</code>.\n"
                "💸 <b>Kamisheni ({pct}%):</b> +{comm} USDT\n"
                "👛 <b>Salio jipya la Wallet:</b> <b>{balance} USDT</b>"
                "</blockquote>"
            ),
        },
        "ask_coupon": {
            "en": (
                "🏷️ <b>Enter Promo Code</b>\n\n"
                "<blockquote>Type and send your discount code now (e.g. <code>KARIBU10</code>).</blockquote>"
            ),
            "sw": (
                "🏷️ <b>Weka Kodi ya Punguzo</b>\n\n"
                "<blockquote>Andika na utume kodi yako ya punguzo sasa (mfano <code>KARIBU10</code>).</blockquote>"
            ),
        },
        "coupon_invalid": {
            "en": "❌ Promo code not found or inactive. Try another code or tap Cancel.",
            "sw": "❌ Kodi ya punguzo haikupatikana au imezimwa. Jaribu nyingine au bonyeza Ghairi.",
        },
        "coupon_expired": {
            "en": "⌛ This promo code has expired.",
            "sw": "⌛ Muda wa kodi hii ya punguzo umekwisha.",
        },
        "coupon_exhausted": {
            "en": "⛔ This promo code has reached its usage limit.",
            "sw": "⛔ Kodi hii ya punguzo imeshafikia kikomo cha matumizi.",
        },
        "coupon_applied_banner": {
            "en": "✅ Promo <b>{code}</b> applied (-{discount} USDT)!",
            "sw": "✅ Kuponi <b>{code}</b> imekubaliwa (-{discount} USDT)!",
        },
    }
)


STRINGS.update(
    {
        "shop_categories_title": {
            "en": (
                "🌍 <b>Choose Region / Country Category</b>\n\n"
                "<blockquote>Select a category below to browse available plans &amp; products.</blockquote>"
            ),
            "sw": (
                "🌍 <b>Chagua Kategoria ya Nchi / Kanda</b>\n\n"
                "<blockquote>Chagua kategoria hapa chini kuona vifurushi na bidhaa zinazopatikana.</blockquote>"
            ),
        },
        "btn_all_plans": {
            "en": "📦 View All Plans",
            "sw": "📦 Ona Vifurushi Vyote",
        },
        "btn_categories": {
            "en": "⬅️ Categories",
            "sw": "⬅️ Kategoria",
        },
    }
)


REJECT_REASONS: dict[str, dict[str, str]] = {
    "blurry": {"en": "Payment SMS is incomplete or unreadable", "sw": "Meseji ya malipo haijakamilika au haionekani vizuri"},
    "underpaid": {"en": "Amount paid is less than required", "sw": "Kiasi kilicholipwa ni pungufu"},
    "not_received": {"en": "Transaction has not been received", "sw": "Muamala haujafika"},
}


def reject_reason_label(code: str, lang: str = "en") -> str:
    lg = "sw" if lang == "sw" else "en"
    entry = REJECT_REASONS.get(code)
    return entry[lg] if entry else ""


def t(key: str, lang: str = "en", **kwargs: Any) -> str:
    lang = "sw" if lang == "sw" else "en"
    template = STRINGS[key][lang]
    return template.format(**kwargs) if kwargs else template


def method_label(method: str, lang: str = "en") -> str:
    lang = "sw" if lang == "sw" else "en"
    return METHOD_LABELS.get(method, {}).get(lang, method)


def status_label(status: str, lang: str = "en") -> str:
    lang = "sw" if lang == "sw" else "en"
    return STATUS_LABELS.get(status, {}).get(lang, status)


def esc(text: Any) -> str:
    if text is None:
        return ""
    return html.escape(str(text))
