"""Product Country Lock (All Countries — Allow-Only & Except/Blocklist)."""
from __future__ import annotations

import re
from telegram import KeyboardButton, ReplyKeyboardMarkup

# (code, flag, name, iso_aliases)
REGION_LABELS: dict[str, str] = {
    "af1": "🌍 East & Central Africa",
    "af2": "🌍 West & North Africa",
    "af3": "🌍 Southern Africa",
    "me": "🕌 Middle East",
    "eu": "🇪🇺 Europe",
    "as": "🌏 Asia",
    "am": "🌎 Americas",
    "oc": "🌊 Oceania",
}

REGION_COUNTRIES: dict[str, list[tuple[str, str, str, str]]] = {
    "af1": [
        ("+255", "🇹🇿", "Tanzania", "tz"), ("+254", "🇰🇪", "Kenya", "ke"),
        ("+256", "🇺🇬", "Uganda", "ug"), ("+250", "🇷🇼", "Rwanda", "rw"),
        ("+257", "🇧🇮", "Burundi", "bi"), ("+251", "🇪🇹", "Ethiopia", "et"),
        ("+252", "🇸🇴", "Somalia", "so"), ("+253", "🇩🇯", "Djibouti", "dj"),
        ("+291", "🇪🇷", "Eritrea", "er"), ("+211", "🇸🇸", "South Sudan", "ss"),
        ("+249", "🇸🇩", "Sudan", "sd"), ("+243", "🇨🇩", "DR Congo", "cd,drc"),
        ("+242", "🇨🇬", "Congo", "cg"), ("+237", "🇨🇲", "Cameroon", "cm"),
        ("+235", "🇹🇩", "Chad", "td"), ("+236", "🇨🇫", "Central African Rep", "cf,car"),
        ("+241", "🇬🇦", "Gabon", "ga"), ("+240", "🇬🇶", "Equatorial Guinea", "gq"),
        ("+239", "🇸🇹", "Sao Tome", "st"), ("+269", "🇰🇲", "Comoros", "km"),
        ("+248", "🇸🇨", "Seychelles", "sc"), ("+261", "🇲🇬", "Madagascar", "mg"),
        ("+230", "🇲🇺", "Mauritius", "mu"),
    ],
    "af2": [
        ("+234", "🇳🇬", "Nigeria", "ng"), ("+233", "🇬🇭", "Ghana", "gh"),
        ("+221", "🇸🇳", "Senegal", "sn"), ("+225", "🇨🇮", "Ivory Coast", "ci,cotedivoire"),
        ("+223", "🇲🇱", "Mali", "ml"), ("+226", "🇧🇫", "Burkina Faso", "bf"),
        ("+227", "🇳🇪", "Niger", "ne"), ("+228", "🇹🇬", "Togo", "tg"),
        ("+229", "🇧🇯", "Benin", "bj"), ("+224", "🇬🇳", "Guinea", "gn"),
        ("+245", "🇬🇼", "Guinea-Bissau", "gw"), ("+232", "🇸🇱", "Sierra Leone", "sl"),
        ("+231", "🇱🇷", "Liberia", "lr"), ("+220", "🇬🇲", "Gambia", "gm"),
        ("+238", "🇨🇻", "Cape Verde", "cv"), ("+222", "🇲🇷", "Mauritania", "mr"),
        ("+20", "🇪🇬", "Egypt", "eg"), ("+212", "🇲🇦", "Morocco", "ma"),
        ("+213", "🇩🇿", "Algeria", "dz"), ("+216", "🇹🇳", "Tunisia", "tn"),
        ("+218", "🇱🇾", "Libya", "ly"),
    ],
    "af3": [
        ("+27", "🇿🇦", "South Africa", "za,rsa"), ("+260", "🇿🇲", "Zambia", "zm"),
        ("+265", "🇲🇼", "Malawi", "mw"), ("+258", "🇲🇿", "Mozambique", "mz"),
        ("+263", "🇿🇼", "Zimbabwe", "zw"), ("+267", "🇧🇼", "Botswana", "bw"),
        ("+264", "🇳🇦", "Namibia", "na"), ("+244", "🇦🇴", "Angola", "ao"),
        ("+266", "🇱🇸", "Lesotho", "ls"), ("+268", "🇸🇿", "Eswatini", "sz,swaziland"),
    ],
    "me": [
        ("+971", "🇦🇪", "UAE", "ae,dubai,emirates"), ("+966", "🇸🇦", "Saudi Arabia", "sa,ksa"),
        ("+974", "🇶🇦", "Qatar", "qa"), ("+968", "🇴🇲", "Oman", "om"),
        ("+965", "🇰🇼", "Kuwait", "kw"), ("+973", "🇧🇭", "Bahrain", "bh"),
        ("+962", "🇯🇴", "Jordan", "jo"), ("+961", "🇱🇧", "Lebanon", "lb"),
        ("+964", "🇮🇶", "Iraq", "iq"), ("+98", "🇮🇷", "Iran", "ir"),
        ("+972", "🇮🇱", "Israel", "il"), ("+970", "🇵🇸", "Palestine", "ps"),
        ("+963", "🇸🇾", "Syria", "sy"), ("+967", "🇾🇪", "Yemen", "ye"),
        ("+90", "🇹🇷", "Turkey", "tr,turkiye"), ("+357", "🇨🇾", "Cyprus", "cy"),
    ],
    "eu": [
        ("+44", "🇬🇧", "UK", "gb,uk,britain,england,unitedkingdom"),
        ("+49", "🇩🇪", "Germany", "de"), ("+33", "🇫🇷", "France", "fr"),
        ("+39", "🇮🇹", "Italy", "it"), ("+34", "🇪🇸", "Spain", "es"),
        ("+31", "🇳🇱", "Netherlands", "nl,holland"), ("+32", "🇧🇪", "Belgium", "be"),
        ("+41", "🇨🇭", "Switzerland", "ch"), ("+43", "🇦🇹", "Austria", "at"),
        ("+46", "🇸🇪", "Sweden", "se"), ("+47", "🇳🇴", "Norway", "no"),
        ("+45", "🇩🇰", "Denmark", "dk"), ("+358", "🇫🇮", "Finland", "fi"),
        ("+353", "🇮🇪", "Ireland", "ie"), ("+351", "🇵🇹", "Portugal", "pt"),
        ("+48", "🇵🇱", "Poland", "pl"), ("+420", "🇨🇿", "Czechia", "cz,czech"),
        ("+421", "🇸🇰", "Slovakia", "sk"), ("+36", "🇭🇺", "Hungary", "hu"),
        ("+40", "🇷🇴", "Romania", "ro"), ("+359", "🇧🇬", "Bulgaria", "bg"),
        ("+30", "🇬🇷", "Greece", "gr"), ("+385", "🇭🇷", "Croatia", "hr"),
        ("+381", "🇷🇸", "Serbia", "rs"), ("+386", "🇸🇮", "Slovenia", "si"),
        ("+387", "🇧🇦", "Bosnia", "ba"), ("+382", "🇲🇪", "Montenegro", "me"),
        ("+389", "🇲🇰", "North Macedonia", "mk"), ("+355", "🇦🇱", "Albania", "al"),
        ("+383", "🇽🇰", "Kosovo", "xk"), ("+380", "🇺🇦", "Ukraine", "ua"),
        ("+375", "🇧🇾", "Belarus", "by"), ("+373", "🇲🇩", "Moldova", "md"),
        ("+370", "🇱🇹", "Lithuania", "lt"), ("+371", "🇱🇻", "Latvia", "lv"),
        ("+372", "🇪🇪", "Estonia", "ee"), ("+354", "🇮🇸", "Iceland", "is"),
        ("+352", "🇱🇺", "Luxembourg", "lu"), ("+356", "🇲🇹", "Malta", "mt"),
        ("+376", "🇦🇩", "Andorra", "ad"), ("+377", "🇲🇨", "Monaco", "mc"),
        ("+378", "🇸🇲", "San Marino", "sm"), ("+423", "🇱🇮", "Liechtenstein", "li"),
        ("+7", "🇷🇺", "Russia / KZ", "ru,russia,kz,kazakhstan"),
        ("+995", "🇬🇪", "Georgia", "ge"), ("+374", "🇦🇲", "Armenia", "am"),
        ("+994", "🇦🇿", "Azerbaijan", "az"),
    ],
    "as": [
        ("+91", "🇮🇳", "India", "in"), ("+86", "🇨🇳", "China", "cn"),
        ("+92", "🇵🇰", "Pakistan", "pk"), ("+880", "🇧🇩", "Bangladesh", "bd"),
        ("+62", "🇮🇩", "Indonesia", "id"), ("+63", "🇵🇭", "Philippines", "ph"),
        ("+84", "🇻🇳", "Vietnam", "vn"), ("+66", "🇹🇭", "Thailand", "th"),
        ("+60", "🇲🇾", "Malaysia", "my"), ("+65", "🇸🇬", "Singapore", "sg"),
        ("+81", "🇯🇵", "Japan", "jp"), ("+82", "🇰🇷", "South Korea", "kr,korea"),
        ("+850", "🇰🇵", "North Korea", "kp"), ("+852", "🇭🇰", "Hong Kong", "hk"),
        ("+853", "🇲🇴", "Macau", "mo"), ("+886", "🇹🇼", "Taiwan", "tw"),
        ("+94", "🇱🇰", "Sri Lanka", "lk"), ("+977", "🇳🇵", "Nepal", "np"),
        ("+975", "🇧🇹", "Bhutan", "bt"), ("+960", "🇲🇻", "Maldives", "mv"),
        ("+95", "🇲🇲", "Myanmar", "mm"), ("+855", "🇰🇭", "Cambodia", "kh"),
        ("+856", "🇱🇦", "Laos", "la"), ("+673", "🇧🇳", "Brunei", "bn"),
        ("+670", "🇹🇱", "Timor-Leste", "tl"), ("+976", "🇲🇳", "Mongolia", "mn"),
        ("+93", "🇦🇫", "Afghanistan", "af"), ("+998", "🇺🇿", "Uzbekistan", "uz"),
        ("+996", "🇰🇬", "Kyrgyzstan", "kg"), ("+992", "🇹🇯", "Tajikistan", "tj"),
        ("+993", "🇹🇲", "Turkmenistan", "tm"),
    ],
    "am": [
        ("+1", "🇺🇸", "USA / Canada", "us,usa,ca,canada,america"),
        ("+52", "🇲🇽", "Mexico", "mx"), ("+55", "🇧🇷", "Brazil", "br"),
        ("+54", "🇦🇷", "Argentina", "ar"), ("+57", "🇨🇴", "Colombia", "co"),
        ("+56", "🇨🇱", "Chile", "cl"), ("+51", "🇵🇪", "Peru", "pe"),
        ("+58", "🇻🇪", "Venezuela", "ve"), ("+593", "🇪🇨", "Ecuador", "ec"),
        ("+591", "🇧🇴", "Bolivia", "bo"), ("+595", "🇵🇾", "Paraguay", "py"),
        ("+598", "🇺🇾", "Uruguay", "uy"), ("+592", "🇬🇾", "Guyana", "gy"),
        ("+597", "🇸🇷", "Suriname", "sr"), ("+502", "🇬🇹", "Guatemala", "gt"),
        ("+504", "🇭🇳", "Honduras", "hn"), ("+503", "🇸🇻", "El Salvador", "sv"),
        ("+505", "🇳🇮", "Nicaragua", "ni"), ("+506", "🇨🇷", "Costa Rica", "cr"),
        ("+507", "🇵🇦", "Panama", "pa"), ("+501", "🇧🇿", "Belize", "bz"),
        ("+53", "🇨🇺", "Cuba", "cu"), ("+509", "🇭🇹", "Haiti", "ht"),
        ("+1876", "🇯🇲", "Jamaica", "jm"), ("+1809", "🇩🇴", "Dominican Rep", "do"),
        ("+1868", "🇹🇹", "Trinidad & Tobago", "tt"), ("+1242", "🇧🇸", "Bahamas", "bs"),
        ("+1246", "🇧🇧", "Barbados", "bb"),
    ],
    "oc": [
        ("+61", "🇦🇺", "Australia", "au"), ("+64", "🇳🇿", "New Zealand", "nz"),
        ("+675", "🇵🇬", "Papua New Guinea", "pg,png"), ("+679", "🇫🇯", "Fiji", "fj"),
        ("+677", "🇸🇧", "Solomon Islands", "sb"), ("+678", "🇻🇺", "Vanuatu", "vu"),
        ("+685", "🇼🇸", "Samoa", "ws"), ("+676", "🇹🇴", "Tonga", "to"),
        ("+686", "🇰🇮", "Kiribati", "ki"), ("+691", "🇫🇲", "Micronesia", "fm"),
        ("+692", "🇲🇭", "Marshall Islands", "mh"), ("+680", "🇵🇼", "Palau", "pw"),
        ("+674", "🇳🇷", "Nauru", "nr"), ("+688", "🇹🇻", "Tuvalu", "tv"),
    ],
}

COUNTRY_NAMES: dict[str, tuple[str, str]] = {}
ALIASES: dict[str, str] = {"ea": "+255,+254,+256", "eastafrica": "+255,+254,+256"}
for _rows in REGION_COUNTRIES.values():
    for _code, _flag, _name, _al in _rows:
        COUNTRY_NAMES[_code] = (_flag, _name)
        _key = re.sub(r"[^a-z0-9]", "", _name.lower())
        if _key:
            ALIASES[_key] = _code
        for _a in _al.split(","):
            _a = _a.strip().lower()
            if _a:
                ALIASES[_a] = _code

UNLOCK_TOKENS = {"", "0", "-", "none", "off", "all", "global", "wote", "unlock", "clear"}
CANCEL_CONTACT_LABELS = {"❌ Ghairi", "❌ Cancel"}
_BLOCK_RE = re.compile(r"^(?:!+|(?:except|block|exclude|not|bila|isipokuwa|zuia)\b[:\s]*)", re.I)


def normalize_phone(raw: str | None) -> str:
    if not raw:
        return ""
    s = re.sub(r"[\s\-().]", "", str(raw).strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    digits = re.sub(r"\D", "", s)
    return f"+{digits}" if 7 <= len(digits) <= 16 else ""


def _resolve_one_token(tok: str) -> list[str] | None:
    low = re.sub(r"[^a-z0-9]", "", tok.lower())
    if low in ALIASES:
        return ALIASES[low].split(",")
    cleaned = tok.lstrip("+")
    if cleaned.startswith("00"):
        cleaned = cleaned[2:]
    if cleaned.isdigit() and 1 <= len(cleaned) <= 4 and not cleaned.startswith("0"):
        return [f"+{cleaned}"]
    return None


def normalize_prefixes(raw: str | None, *, force_block: bool = False) -> str | None:
    txt = (raw or "").strip()
    if txt.lower() in UNLOCK_TOKENS:
        return ""
    is_block = force_block
    m = _BLOCK_RE.match(txt)
    if m:
        is_block = True
        txt = txt[m.end():].strip()
    if not txt:
        return None
    out, seen = [], set()
    for chunk in (c.strip() for c in re.split(r"[,;]+", txt) if c.strip()):
        if chunk.startswith("!"):
            is_block = True
            chunk = chunk.lstrip("!").strip()
        if not chunk:
            continue
        resolved = _resolve_one_token(chunk)
        if resolved is None:
            # Try space-separated tokens (e.g. "+255 +254" or "tz ke")
            sub_codes: list[str] = []
            for part in chunk.split():
                if part.startswith("!"):
                    is_block = True
                    part = part.lstrip("!").strip()
                r2 = _resolve_one_token(part)
                if r2 is None:
                    return None
                sub_codes.extend(r2)
            resolved = sub_codes
        for c in resolved:
            if c not in seen:
                seen.add(c); out.append(c)
    if not out:
        return None
    joined = ",".join(out)
    return f"!{joined}" if is_block else joined


def parse_country_lock(raw: str | None) -> tuple[str, list[str]]:
    s = (raw or "").strip()
    if not s:
        return "global", []
    mode = "block" if s.startswith("!") else "allow"
    if mode == "block":
        s = s[1:].strip()
    prefs = [p.strip().lstrip("!") for p in s.split(",") if p.strip().lstrip("!").startswith("+")]
    return (mode, prefs) if prefs else ("global", [])


def parse_prefixes(raw: str | None) -> list[str]:
    return parse_country_lock(raw)[1]


def toggle_country_code(current_rule: str | None, code: str, mode: str) -> str:
    """Add or remove a country code in allow ('allow'/'a') or block ('block'/'b') mode."""
    target = "block" if mode in ("block", "b") else "allow"
    cur_mode, cur_list = parse_country_lock(current_rule)
    new_list = list(cur_list) if cur_mode == target else []
    if code in new_list:
        new_list.remove(code)
    else:
        new_list.append(code)
    if not new_list:
        return ""
    joined = ",".join(new_list)
    return f"!{joined}" if target == "block" else joined


_SORTED_KNOWN_CODES: tuple[str, ...] = tuple(sorted(COUNTRY_NAMES.keys(), key=len, reverse=True))


def _extract_country_prefix(norm_phone: str) -> str:
    for code in _SORTED_KNOWN_CODES:
        if norm_phone.startswith(code):
            return code
    return ""


def phone_matches_prefixes(phone: str | None, rule_str: str | None) -> bool:
    mode, prefs = parse_country_lock(rule_str)
    if mode == "global" or not prefs:
        return True
    norm = normalize_phone(phone)
    if not norm:
        return False
    matched_known = _extract_country_prefix(norm)
    hit = any(
        (matched_known == p) if (matched_known and p in COUNTRY_NAMES) else norm.startswith(p)
        for p in prefs
    )
    return (not hit) if mode == "block" else hit


def _fmt_list(prefs: list[str]) -> str:
    if len(prefs) == 1:
        c = prefs[0]
        return f"{COUNTRY_NAMES[c][0]} {COUNTRY_NAMES[c][1]} ({c})" if c in COUNTRY_NAMES else c
    if set(prefs) == {"+255", "+254", "+256"}:
        return "🌍 East Africa (+255, +254, +256)"
    parts = [f"{COUNTRY_NAMES[c][0]} {c}" if c in COUNTRY_NAMES else c for c in prefs[:5]]
    return ", ".join(parts) + (f" +{len(prefs)-5}" if len(prefs) > 5 else "")


def format_country_lock_label(rule_str: str | None, lang: str = "en") -> str:
    mode, prefs = parse_country_lock(rule_str)
    if mode == "global" or not prefs:
        return "🌍 Wote (Global)" if lang == "sw" else "🌍 Global (All)"
    cl = _fmt_list(prefs)
    if mode == "block":
        return f"🚫 Isipokuwa {cl}" if lang == "sw" else f"🚫 Except {cl}"
    return f"🔒 {cl}" if len(prefs) > 1 or prefs[0] not in COUNTRY_NAMES else cl


def short_country_lock_badge(rule_str: str | None) -> str:
    mode, prefs = parse_country_lock(rule_str)
    if mode == "global" or not prefs:
        return "🌍 Global"
    icon = "🚫 Except " if mode == "block" else "🔒 "
    if len(prefs) == 1:
        c = prefs[0]
        f = COUNTRY_NAMES[c][0] + " " if c in COUNTRY_NAMES else ""
        return f"{icon}{f}{c}"
    return f"{icon}{len(prefs)} nchi"


def verify_contact_kb(lang: str) -> ReplyKeyboardMarkup:
    sw = lang == "sw"
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("✅ Done", request_contact=True)],
            [KeyboardButton("❌ Ghairi" if sw else "❌ Cancel")],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder="Bonyeza Done kushiriki namba yako ya Telegram 👇" if sw else "Tap Done to share your Telegram phone number 👇",
    )


def is_cancel_contact_text(text: str | None) -> bool:
    return (text or "").strip() in CANCEL_CONTACT_LABELS
