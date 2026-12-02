import asyncio
import hashlib
import html
import io
import logging
import os
import secrets
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
import certifi
from aiohttp import web
from PIL import Image
from pymongo import MongoClient
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("KenBS1Bot")

# =========================
# 1. ENVIRONMENT CONFIG
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "kenbs1_secret_hook").strip()
KEEP_AWAKE_INTERVAL = int(os.getenv("KEEP_AWAKE_INTERVAL", "540"))  # 9 minutes


def parse_int_env(name: str):
    val = os.getenv(name, "").strip()
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_admin_ids():
    raw = os.getenv("ADMIN_IDS", "") or os.getenv("ADMIN_ID", "")
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


ENV_ADMIN_IDS = parse_admin_ids()
POSTER_CHANNEL_ID = parse_int_env("POSTER_CHANNEL_ID")
ARCHIVE_CHANNEL_ID = parse_int_env("ARCHIVE_CHANNEL_ID")

MM_TZ = timezone(timedelta(hours=6, minutes=30))
BASE_DIR = Path(__file__).resolve().parent

# =========================
# 2. MONGODB SETUP
# =========================
if not MONGO_URI:
    raise RuntimeError("MONGO_URI environment variable is required.")

mongo_client = MongoClient(MONGO_URI, tlsCAFile=certifi.where())
db = mongo_client[os.getenv("MONGO_DB_NAME", "kenbs1_vip_bot")]
settings_col = db["settings"]
orders_col = db["orders"]
posters_col = db["posters"]

DEFAULT_SETTINGS = {
    "_id": "main",
    "prices": {
        "1movie": 1000,
        "special": 2000,
        "10movies": 5000,
        "20movies": 6000,
        "30movies": 8000,
        "up10to20": 2000,
        "up10to30": 4000,
    },
    "links": {
        "1movie": "",
        "10movies": "",
        "20movies": "",
        "30movies": "",
        "contact": "https://t.me/KenBS1_bot",
    },
    "payments": [
        {
            "id": "pay_default_1",
            "method": "KPay",
            "number": "09764199664",
            "name": "Min Zayar Oo",
        }
    ],
    "toggles": {
        "bot_open": True,
        "1movie": True,
        "10movies": True,
        "20movies": True,
        "30movies": True,
    },
    "admins": [],  # Bot ထဲကနေ ထပ်ထည့်ထားသော Admin ID များ
}

PACKAGE_META = {
    "1movie": {"label": "1 Movie", "link_key": "1movie", "toggle_key": "1movie"},
    "special": {"label": "1 Movie (အထူးကား)", "link_key": "1movie", "toggle_key": "1movie"},
    "10movies": {"label": "10 Movies", "link_key": "10movies", "toggle_key": "10movies"},
    "20movies": {"label": "20 Movies", "link_key": "20movies", "toggle_key": "20movies"},
    "30movies": {"label": "30 Movies", "link_key": "30movies", "toggle_key": "30movies"},
    "up10to20": {"label": "Upgrade (10 → 20 Movies)", "link_key": "20movies", "toggle_key": "20movies"},
    "up10to30": {"label": "Upgrade (10 → 30 Movies)", "link_key": "30movies", "toggle_key": "30movies"},
}

PRICE_LABELS = {
    "1movie": "1 Movie",
    "special": "အထူးကား (Special)",
    "10movies": "10 Movies",
    "20movies": "20 Movies",
    "30movies": "30 Movies",
    "up10to20": "10 → 20 Movies (+10 ကား)",
    "up10to30": "10 → 30 Movies (+20 ကား)",
}

LINK_LABELS = {
    "1movie": "1 Movie Channel Link",
    "10movies": "10 Movies Channel Link",
    "20movies": "20 Movies Channel Link",
    "30movies": "30 Movies Channel Link",
    "contact": "ဆက်သွယ်ရန် Bot Link",
}

# Admin interactive input states: {admin_id: {"action": ..., ...}}
admin_states = {}


def get_settings() -> dict:
    doc = settings_col.find_one({"_id": "main"})
    if not doc:
        settings_col.insert_one(DEFAULT_SETTINGS.copy())
        return DEFAULT_SETTINGS.copy()
    changed = False
    for k in ("prices", "links", "toggles"):
        if k not in doc:
            doc[k] = DEFAULT_SETTINGS[k].copy()
            changed = True
        else:
            for sub_k, sub_v in DEFAULT_SETTINGS[k].items():
                if sub_k not in doc[k]:
                    doc[k][sub_k] = sub_v
                    changed = True
    if "payments" not in doc:
        doc["payments"] = DEFAULT_SETTINGS["payments"].copy()
        changed = True
    if "admins" not in doc:
        doc["admins"] = []
        changed = True
    if changed:
        settings_col.replace_one({"_id": "main"}, doc, upsert=True)
    return doc


def get_all_admin_ids() -> set:
    st = get_settings()
    db_admins = {int(x) for x in st.get("admins", []) if str(x).lstrip("-").isdigit()}
    return ENV_ADMIN_IDS | db_admins


def is_admin(user_id: int) -> bool:
    return user_id in get_all_admin_ids()


def fmt_ks(amount: int) -> str:
    return f"{int(amount):,} Ks"


def now_mm_str() -> str:
    return datetime.now(MM_TZ).strftime("%Y-%m-%d %I:%M %p")


# =========================
# 3. AUTO KEEP-AWAKE LOOP
# =========================
async def keep_awake_loop(base_url: str, interval_seconds: int = 540):
    ping_url = f"{base_url}/health"
    logger.info("Auto Keep-Awake enabled: pinging %s every %s seconds", ping_url, interval_seconds)
    timeout = aiohttp.ClientTimeout(total=15)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(ping_url) as resp:
                    logger.info("Keep-awake ping %s -> HTTP %s", ping_url, resp.status)
        except Exception as e:
            logger.warning("Keep-awake ping failed: %s", e)


# =========================
# 4. COLORED BUTTON HELPER
# =========================
def styled_btn(
    text: str,
    callback_data: str = None,
    url: str = None,
    web_app: WebAppInfo = None,
    style: str = None,
) -> InlineKeyboardButton:
    """
    style:
      - 'primary' = အပြာရောင်
      - 'success' = အစိမ်းရောင်
      - 'danger'  = အနီရောင်
    """
    kwargs = {}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if web_app is not None:
        kwargs["web_app"] = web_app
    if style in ("primary", "success", "danger"):
        kwargs["api_kwargs"] = {"style": style}
    return InlineKeyboardButton(text, **kwargs)


# =========================
# 5. DUPLICATE SLIP HASHING
# =========================
def compute_image_hashes(image_bytes: bytes):
    sha = hashlib.sha256(image_bytes).hexdigest()
    dhash_hex = ""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(gray.getdata())
            bits = 0
            for row in range(8):
                offset = row * 9
                for col in range(8):
                    bits <<= 1
                    if pixels[offset + col] > pixels[offset + col + 1]:
                        bits |= 1
            dhash_hex = f"{bits:016x}"
    except Exception as e:
        logger.warning("dHash compute failed: %s", e)
    return sha, dhash_hex


def hamming_distance_hex(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 999
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def find_duplicate_slip(sha: str, dhash: str):
    exact = orders_col.find_one({"sha256": sha})
    if exact:
        return exact, "ပုံအတိအကျ တူညီနေပါသည် (Exact Match)"
    if dhash:
        recent = (
            orders_col.find(
                {"dhash": {"$ne": ""}},
                {"order_id": 1, "user_id": 1, "user_name": 1, "created_at_str": 1, "dhash": 1},
            )
            .sort("_id", -1)
            .limit(500)
        )
        for doc in recent:
            dist = hamming_distance_hex(dhash, doc.get("dhash", ""))
            if dist <= 5:
                return doc, f"ပုံဆင်တူ/Screenshot ပြန်ရိုက်ထားပုံ တွေ့ရှိရသည် (Similarity: {64 - dist}/64)"
    return None, ""


# =========================
# 6. CUSTOMER UI BUILDERS
# =========================
def build_payments_text(st: dict) -> str:
    pays = st.get("payments", [])
    if not pays:
        return "• လက်ရှိ ငွေလွှဲအကောင့် မထည့်သွင်းရသေးပါ"
    lines = []
    for p in pays:
        method = html.escape(p.get("method", ""))
        number = html.escape(p.get("number", ""))
        name = html.escape(p.get("name", ""))
        lines.append(f"📱 <b>{method}</b> – <code>{number}</code> ({name})")
    return "\n".join(lines)


def build_start_text(customer_name: str, st: dict) -> str:
    p = st["prices"]
    contact_link = html.escape(st["links"].get("contact") or "https://t.me/KenBS1_bot")
    safe_name = html.escape(customer_name or "Customer")
    pay_block = build_payments_text(st)

    return (
        f"မင်္ဂလာပါ <b>{safe_name}</b> ခင်ဗျာ 🙏\n\n"
        f"🎬 <b>VIP MEMBER PRICE LIST</b> 🎬\n\n"
        f"<blockquote>"
        f"📌 <b>VIP ဇာတ်ကားဈေးနှုန်းများ</b>\n"
        f"🎥 1 Movie – <b>{fmt_ks(p['1movie'])}</b> (အထူးကား {fmt_ks(p['special'])})\n"
        f"🎥 10 Movies – <b>{fmt_ks(p['10movies'])}</b>\n"
        f"🎥 20 Movies – <b>{fmt_ks(p['20movies'])}</b>\n"
        f"🎥 30 Movies – <b>{fmt_ks(p['30movies'])}</b>"
        f"</blockquote>\n\n"
        f"<blockquote>"
        f"♻️ <b>သက်တမ်းတိုး / Upgrade နှုန်းထားများ</b>\n"
        f"⚡ 10 မှ 20 Movies တိုး (+10 ကား) – <b>{fmt_ks(p['up10to20'])}</b>\n"
        f"⚡ 10 မှ 30 Movies တိုး (+20 ကား) – <b>{fmt_ks(p['up10to30'])}</b>"
        f"</blockquote>\n\n"
        f"<blockquote>"
        f"💳 <b>ငွေလွှဲရန် အကောင့်များ</b> <i>(နံပါတ်ကို နှိပ်၍ Copy ကူးနိုင်သည်)</i>\n"
        f"{pay_block}"
        f"</blockquote>\n\n"
        f"📩 <b>ဆက်သွယ်ရန်</b>\n"
        f"🔗 {contact_link}\n\n"
        f"⚠️ <b>သတိပေးချက်</b>\n"
        f"1️⃣ ကျေးဇူးပြု၍ မန်ဘာဝင်လိုသူများအနေဖြင့် အပေါ်ပါ ဈေးနှုန်းများကို သေချာဖတ်ရှုပြီး Admin စစ်ဆေးပေးချိန်ကို ခေတ္တစောင့်ဆိုင်းပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏\n"
        f"2️⃣ ငွေလွှဲပြေစာ (Payment Slip) ကို <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> နေရာတွင်သာ ပေးပို့ပေးရန် အရေးကြီးပါသည်။"
    )


def make_upload_url(user_id: int, user_name: str, pkg: str = "") -> str:
    params = {"uid": str(user_id), "name": user_name or "Customer"}
    if pkg:
        params["pkg"] = pkg
    return f"{BASE_URL}/miniapp/upload?{urlencode(params)}"


def build_start_keyboard(user_id: int, user_name: str, st: dict) -> InlineKeyboardMarkup:
    p = st["prices"]
    t = st["toggles"]
    rows = []

    pkg_buttons = [
        ("1movie", f"🎥 1 Movie – {fmt_ks(p['1movie'])}"),
        ("10movies", f"🎥 10 Movies – {fmt_ks(p['10movies'])}"),
        ("20movies", f"🎥 20 Movies – {fmt_ks(p['20movies'])}"),
        ("30movies", f"🎥 30 Movies – {fmt_ks(p['30movies'])}"),
    ]
    for key, label in pkg_buttons:
        if t.get(key, True):
            rows.append([styled_btn(label, callback_data=f"pkg:{key}", style="primary")])
        else:
            rows.append([styled_btn(f"🔴 {label} (ယာယီပိတ်)", callback_data=f"pkg:{key}", style="danger")])

    rows.append([
        styled_btn(
            "♻️ သက်တမ်းတိုး / Upgrade (10→20 / 10→30)",
            callback_data="pkg:upgrade",
            style="primary",
        )
    ])

    if BASE_URL.startswith("https://"):
        rows.append([
            styled_btn(
                "🎬 ဝယ်ယူကြည့်ရှုနိုင်သော ဇာတ်လမ်း Poster များ",
                web_app=WebAppInfo(url=f"{BASE_URL}/miniapp/posters"),
                style="primary",
            )
        ])
        rows.append([
            styled_btn(
                "🧾 ငွေလွှဲပြေစာ ပို့ရန်",
                web_app=WebAppInfo(url=make_upload_url(user_id, user_name)),
                style="success",
            )
        ])
    else:
        rows.append([
            styled_btn(
                "🧾 ငွေလွှဲပြေစာ ပို့ရန် (BASE_URL မသတ်မှတ်ရသေး)",
                callback_data="noop",
                style="success",
            )
        ])

    return InlineKeyboardMarkup(rows)


MAINTENANCE_TEXT = (
    "⚠️ <b>ယာယီပိတ်ထားပါသည်</b>\n\n"
    "<blockquote>"
    "ယာယီအဆင်မပြေမှုများနှင့် Server ကျနေခြင်းကြောင့် Bot ကို ခေတ္တပိတ်ထားပါသည်။\n"
    "ပြန်လည်ဖွင့်လှစ်ချိန်တွင် အကြောင်းကြားပေးပါမည် 🙏"
    "</blockquote>"
)


# =========================
# 7. CUSTOMER HANDLERS
# =========================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    st = get_settings()
    if not st["toggles"].get("bot_open", True) and not is_admin(user.id):
        await update.message.reply_text(MAINTENANCE_TEXT, parse_mode=ParseMode.HTML)
        return

    text = build_start_text(user.full_name, st)
    kb = build_start_keyboard(user.id, user.full_name, st)
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        disable_web_page_preview=True,
    )


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    role = "👑 Admin" if is_admin(user.id) else "👤 Customer"
    await update.message.reply_text(
        f"🆔 <b>သင့် Telegram ID:</b> <code>{user.id}</code>\n"
        f"📌 <b>အဆင့်:</b> {role}",
        parse_mode=ParseMode.HTML,
    )


async def handle_customer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    data = query.data
    st = get_settings()

    if not st["toggles"].get("bot_open", True) and not is_admin(user.id):
        await query.answer("Bot ကို ယာယီပိတ်ထားပါသည်။", show_alert=True)
        await query.edit_message_text(MAINTENANCE_TEXT, parse_mode=ParseMode.HTML)
        return

    if data == "pkg:back_main":
        await query.answer()
        await query.edit_message_text(
            build_start_text(user.full_name, st),
            parse_mode=ParseMode.HTML,
            reply_markup=build_start_keyboard(user.id, user.full_name, st),
            disable_web_page_preview=True,
        )
        return

    if data == "pkg:upgrade":
        await query.answer()
        p = st["prices"]
        kb = InlineKeyboardMarkup([
            [styled_btn(f"⚡ 10 → 20 Movies (+10 ကား) – {fmt_ks(p['up10to20'])}", callback_data="pkg:up10to20", style="primary")],
            [styled_btn(f"⚡ 10 → 30 Movies (+20 ကား) – {fmt_ks(p['up10to30'])}", callback_data="pkg:up10to30", style="primary")],
            [styled_btn("🔙 နောက်ပြန်သွားမည်", callback_data="pkg:back_main", style="danger")],
        ])
        await query.edit_message_text(
            "♻️ <b>သက်တမ်းတိုး / Upgrade ရွေးချယ်ပါ</b>\n\n"
            "<blockquote>မိမိတိုးလိုသည့် Package ကို အောက်တွင် ရွေးချယ်ပေးပါ။</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if data.startswith("pkg:"):
        pkg_key = data.split(":", 1)[1]
        meta = PACKAGE_META.get(pkg_key)
        if not meta:
            await query.answer()
            return

        toggle_key = meta["toggle_key"]
        if not st["toggles"].get(toggle_key, True):
            await query.answer("🔴 ဤ Package ကို ယာယီပိတ်ထားပါသည်။", show_alert=True)
            return

        await query.answer()
        p = st["prices"]
        price_line = fmt_ks(p[pkg_key])
        if pkg_key == "1movie":
            price_line = f"{fmt_ks(p['1movie'])} (အထူးကား – {fmt_ks(p['special'])})"

        pay_block = build_payments_text(st)
        text = (
            f"🎬 <b>ရွေးချယ်ထားသော Package:</b> {meta['label']}\n\n"
            f"<blockquote>"
            f"💰 <b>ကျသင့်ငွေ:</b> <b>{price_line}</b>\n\n"
            f"💳 <b>ငွေလွှဲရန် အကောင့်များ</b> <i>(နှိပ်၍ Copy ကူးပါ)</i>\n"
            f"{pay_block}"
            f"</blockquote>\n\n"
            f"👇 ငွေလွှဲပြီးပါက အောက်ပါ <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်ကို နှိပ်၍ ပြေစာပုံ တင်ပေးပါ။"
        )

        rows = []
        if BASE_URL.startswith("https://"):
            rows.append([
                styled_btn(
                    "🧾 ငွေလွှဲပြေစာ ပို့ရန်",
                    web_app=WebAppInfo(url=make_upload_url(user.id, user.full_name, pkg_key)),
                    style="success",
                )
            ])
        rows.append([styled_btn("🔙 နောက်ပြန်သွားမည်", callback_data="pkg:back_main", style="danger")])
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


# =========================
# 8. ADMIN PANEL UI & LOGIC
# =========================
def build_admin_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_btn("💰 Member Price ပြင်ရန်", callback_data="adm:menu_prices", style="primary")],
        [styled_btn("♻️ သက်တမ်းတိုးဈေး ပြင်ရန်", callback_data="adm:menu_upgrades", style="primary")],
        [styled_btn("🔗 Channel Link ပြင်ရန်", callback_data="adm:menu_links", style="primary")],
        [styled_btn("💳 Pay အကောင့် စီမံရန်", callback_data="adm:menu_pays", style="primary")],
        [styled_btn("🔌 အဖွင့် / အပိတ် စီမံရန်", callback_data="adm:menu_toggles", style="success")],
        [styled_btn("🎬 Poster စီမံရန် (ဖျက်ရန်)", callback_data="adm:menu_posters", style="primary")],
        [styled_btn("👑 Admin ID စီမံရန်", callback_data="adm:menu_admins", style="primary")],
        [styled_btn("📊 လက်ရှိ Setting အားလုံးကြည့်ရန်", callback_data="adm:status", style="success")],
    ])


def build_cancel_input_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_btn("❌ ပယ်ဖျက်မည်", callback_data="adm:cancel", style="danger")]
    ])


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("⛔ ဤနေရာသည် Admin သီးသန့်ဖြစ်ပါသည်။")
        return
    admin_states.pop(user.id, None)
    await update.message.reply_text(
        "🛠️ <b>KenBS1 Bot – Admin ထိန်းချုပ်ခန်း</b>\n\n"
        "<blockquote>ပြင်ဆင်လိုသည့် ခလုတ်ကို အောက်တွင် ရွေးချယ်နှိပ်ပါ။</blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=build_admin_main_kb(),
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user.id in admin_states:
        admin_states.pop(user.id, None)
        await update.message.reply_text("✅ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())


async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not is_admin(user.id):
        await query.answer("⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
        return

    data = query.data
    st = get_settings()

    if data in ("adm:main", "adm:cancel"):
        admin_states.pop(user.id, None)
        await query.answer()
        await query.edit_message_text(
            "🛠️ <b>KenBS1 Bot – Admin ထိန်းချုပ်ခန်း</b>\n\n"
            "<blockquote>ပြင်ဆင်လိုသည့် ခလုတ်ကို အောက်တွင် ရွေးချယ်နှိပ်ပါ။</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_admin_main_kb(),
        )
        return

    # --- 1. Member Prices ---
    if data == "adm:menu_prices":
        await query.answer()
        p = st["prices"]
        kb = InlineKeyboardMarkup(
