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
        kb = InlineKeyboardMarkup([
            [styled_btn(f"1 Movie ပြင်ရန် ({fmt_ks(p['1movie'])})", callback_data="adm:edit_price:1movie", style="primary")],
            [styled_btn(f"အထူးကား ပြင်ရန် ({fmt_ks(p['special'])})", callback_data="adm:edit_price:special", style="primary")],
            [styled_btn(f"10 Movies ပြင်ရန် ({fmt_ks(p['10movies'])})", callback_data="adm:edit_price:10movies", style="primary")],
            [styled_btn(f"20 Movies ပြင်ရန် ({fmt_ks(p['20movies'])})", callback_data="adm:edit_price:20movies", style="primary")],
            [styled_btn(f"30 Movies ပြင်ရန် ({fmt_ks(p['30movies'])})", callback_data="adm:edit_price:30movies", style="primary")],
            [styled_btn("🔙 Admin Menu", callback_data="adm:main", style="danger")],
        ])
        await query.edit_message_text("💰 <b>Member ဈေးနှုန်း ပြင်ဆင်ရန် ရွေးချယ်ပါ</b>", parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # --- 2. Upgrade Prices ---
    if data == "adm:menu_upgrades":
        await query.answer()
        p = st["prices"]
        kb = InlineKeyboardMarkup([
            [styled_btn(f"10 → 20 Movies ပြင်ရန် ({fmt_ks(p['up10to20'])})", callback_data="adm:edit_price:up10to20", style="primary")],
            [styled_btn(f"10 → 30 Movies ပြင်ရန် ({fmt_ks(p['up10to30'])})", callback_data="adm:edit_price:up10to30", style="primary")],
            [styled_btn("🔙 Admin Menu", callback_data="adm:main", style="danger")],
        ])
        await query.edit_message_text("♻️ <b>သက်တမ်းတိုး / Upgrade ဈေးနှုန်း ပြင်ဆင်ရန် ရွေးချယ်ပါ</b>", parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    if data.startswith("adm:edit_price:"):
        key = data.split(":")[2]
        admin_states[user.id] = {"action": "set_price", "key": key}
        await query.answer()
        await query.edit_message_text(
            f"✏️ <b>{PRICE_LABELS[key]}</b> အတွက် ဈေးနှုန်းအသစ်ကို <b>ဂဏန်းသီးသန့်</b> ရိုက်ထည့်ပေးပါ။\n\n"
            f"ဥပမာ – <code>5000</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )
        return

    # --- 3. Channel Links ---
    if data == "adm:menu_links":
        await query.answer()
        links = st["links"]
        rows = []
        for k in ("1movie", "10movies", "20movies", "30movies", "contact"):
            status = "✅" if links.get(k) else "❌"
            rows.append([styled_btn(f"{status} {LINK_LABELS[k]} ပြင်ရန်", callback_data=f"adm:edit_link:{k}", style="primary")])
        rows.append([styled_btn("🔙 Admin Menu", callback_data="adm:main", style="danger")])
        await query.edit_message_text("🔗 <b>Channel Link နှင့် Contact Link ပြင်ဆင်ရန် ရွေးချယ်ပါ</b>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("adm:edit_link:"):
        key = data.split(":")[2]
        admin_states[user.id] = {"action": "set_link", "key": key}
        cur = html.escape(st["links"].get(key) or "မထည့်ရသေးပါ")
        await query.answer()
        await query.edit_message_text(
            f"🔗 <b>{LINK_LABELS[key]}</b>\n"
            f"လက်ရှိ Link: <code>{cur}</code>\n\n"
            f"Link အသစ်ကို Paste ချပြီး ပေးပို့ပါ (ဥပမာ – <code>https://t.me/+xxxx</code>)",
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )
        return

    # --- 4. Payment Accounts ---
    if data == "adm:menu_pays":
        await query.answer()
        pay_block = build_payments_text(st)
        kb = InlineKeyboardMarkup([
            [styled_btn("➕ ငွေလွှဲအကောင့် အသစ်ထည့်ရန်", callback_data="adm:add_pay", style="success")],
            [styled_btn("🗑️ ရှိပြီးသားအကောင့် ဖျက်ရန်", callback_data="adm:del_pay_list", style="danger")],
            [styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")],
        ])
        await query.edit_message_text(
            f"💳 <b>လက်ရှိ ငွေလွှဲအကောင့်များ</b>\n\n<blockquote>{pay_block}</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    if data == "adm:add_pay":
        admin_states[user.id] = {"action": "add_pay"}
        await query.answer()
        await query.edit_message_text(
            "➕ <b>ငွေလွှဲအကောင့် အသစ်ထည့်ရန်</b>\n\n"
            "အောက်ပါပုံစံအတိုင်း <code>|</code> ခံပြီး တစ်ကြောင်းတည်း ပို့ပေးပါ-\n"
            "<code>Payအမျိုးအစား | ဖုန်းနံပါတ် | အကောင့်နာမည်</code>\n\n"
            "ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )
        return

    if data == "adm:del_pay_list":
        await query.answer()
        pays = st.get("payments", [])
        rows = []
        for p in pays:
            rows.append([
                styled_btn(
                    f"🗑️ {p['method']} – {p['number']} ({p['name']})",
                    callback_data=f"adm:del_pay:{p['id']}",
                    style="danger",
                )
            ])
        rows.append([styled_btn("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_pays", style="primary")])
        await query.edit_message_text(
            "🗑️ <b>ဖျက်လိုသော ငွေလွှဲအကောင့်ကို နှိပ်ပါ</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("adm:del_pay:"):
        pid = data.split(":", 2)[2]
        settings_col.update_one({"_id": "main"}, {"$pull": {"payments": {"id": pid}}})
        await query.answer("✅ ငွေလွှဲအကောင့် ဖျက်ပြီးပါပြီ။", show_alert=True)
        st = get_settings()
        pay_block = build_payments_text(st)
        kb = InlineKeyboardMarkup([
            [styled_btn("➕ ငွေလွှဲအကောင့် အသစ်ထည့်ရန်", callback_data="adm:add_pay", style="success")],
            [styled_btn("🗑️ ရှိပြီးသားအကောင့် ဖျက်ရန်", callback_data="adm:del_pay_list", style="danger")],
            [styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")],
        ])
        await query.edit_message_text(
            f"💳 <b>လက်ရှိ ငွေလွှဲအကောင့်များ</b>\n\n<blockquote>{pay_block}</blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return

    # --- 5. Toggles (Bot & Packages) ---
    if data == "adm:menu_toggles":
        await query.answer()
        await render_toggles_menu(query, st)
        return

    if data.startswith("adm:toggle:"):
        tkey = data.split(":")[2]
        cur_val = st["toggles"].get(tkey, True)
        settings_col.update_one({"_id": "main"}, {"$set": {f"toggles.{tkey}": not cur_val}})
        st = get_settings()
        await query.answer("✅ အခြေအနေ ပြောင်းလဲပြီးပါပြီ။")
        await render_toggles_menu(query, st)
        return

    # --- 6. Posters ---
    if data == "adm:menu_posters":
        await query.answer()
        await render_posters_admin_menu(query)
        return

    if data.startswith("adm:del_poster:"):
        msg_id = int(data.split(":")[2])
        posters_col.delete_one({"message_id": msg_id})
        if POSTER_CHANNEL_ID:
            try:
                await context.bot.delete_message(chat_id=POSTER_CHANNEL_ID, message_id=msg_id)
            except Exception:
                pass
        await query.answer("✅ Poster ဖျက်ပြီးပါပြီ။", show_alert=True)
        await render_posters_admin_menu(query)
        return

    # --- 7. Admin IDs Management ---
    if data == "adm:menu_admins":
        await query.answer()
        await render_admins_menu(query, st)
        return

    if data == "adm:add_admin":
        admin_states[user.id] = {"action": "add_admin"}
        await query.answer()
        await query.edit_message_text(
            "👑 <b>Admin အသစ်ထည့်ရန်</b>\n\n"
            "ထည့်လိုသူ၏ <b>Telegram User ID</b> (ဂဏန်း) ကို ရိုက်ထည့်ပေးပါ။\n"
            "<i>(ထိုသူက Bot တွင် /myid ရိုက်၍ မိမိ ID ကို ကြည့်နိုင်သည်)</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )
        return

    if data.startswith("adm:del_admin:"):
        target_id = int(data.split(":")[2])
        if target_id in ENV_ADMIN_IDS:
            await query.answer("⚠️ Env မှ သတ်မှတ်ထားသော Main Admin ကို ဖျက်၍မရပါ။", show_alert=True)
            return
        settings_col.update_one({"_id": "main"}, {"$pull": {"admins": target_id}})
        st = get_settings()
        await query.answer("✅ Admin ID ဖျက်ပြီးပါပြီ။", show_alert=True)
        await render_admins_menu(query, st)
        return

    # --- 8. Status ---
    if data == "adm:status":
        await query.answer()
        p = st["prices"]
        t = st["toggles"]
        l = st["links"]
        poster_count = posters_col.count_documents({})
        order_count = orders_col.count_documents({})
        text = (
            "📊 <b>လက်ရှိ Bot Setting အခြေအနေ</b>\n\n"
            f"🤖 <b>Bot Status:</b> {'🟢 ဖွင့်ထားသည်' if t['bot_open'] else '🔴 ပိတ်ထားသည်'}\n"
            f"⚡ <b>Keep-Awake:</b> 🟢 ဖွင့်ထားသည် ({KEEP_AWAKE_INTERVAL // 60} မိနစ်တစ်ခါ)\n"
            f"🎬 <b>Poster အရေအတွက်:</b> {poster_count} ခု\n"
            f"🧾 <b>စုစုပေါင်း Order:</b> {order_count} ခု\n\n"
            f"💰 <b>ဈေးနှုန်းများ:</b>\n"
            f"• 1 Movie: {fmt_ks(p['1movie'])} (Special: {fmt_ks(p['special'])}) [{'🟢' if t['1movie'] else '🔴'}]\n"
            f"• 10 Movies: {fmt_ks(p['10movies'])} [{'🟢' if t['10movies'] else '🔴'}]\n"
            f"• 20 Movies: {fmt_ks(p['20movies'])} [{'🟢' if t['20movies'] else '🔴'}]\n"
            f"• 30 Movies: {fmt_ks(p['30movies'])} [{'🟢' if t['30movies'] else '🔴'}]\n"
            f"• Upgrade 10→20: {fmt_ks(p['up10to20'])} | 10→30: {fmt_ks(p['up10to30'])}\n\n"
            f"🔗 <b>Links:</b>\n"
            f"• 1 Movie: {'✅ ရှိ' if l['1movie'] else '❌ မရှိ'}\n"
            f"• 10 Movies: {'✅ ရှိ' if l['10movies'] else '❌ မရှိ'}\n"
            f"• 20 Movies: {'✅ ရှိ' if l['20movies'] else '❌ မရှိ'}\n"
            f"• 30 Movies: {'✅ ရှိ' if l['30movies'] else '❌ မရှိ'}\n"
            f"• Contact: {html.escape(l['contact'])}"
        )
        kb = InlineKeyboardMarkup([[styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")]])
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)


async def render_toggles_menu(query, st: dict):
    t = st["toggles"]
    items = [
        ("bot_open", "🤖 Bot တစ်ခုလုံး"),
        ("1movie", "🎥 1 Movie"),
        ("10movies", "🎥 10 Movies"),
        ("20movies", "🎥 20 Movies"),
        ("30movies", "🎥 30 Movies"),
    ]
    rows = []
    for k, label in items:
        is_on = t.get(k, True)
        status_str = "🟢 ဖွင့်ထားသည်" if is_on else "🔴 ပိတ်ထားသည်"
        style = "success" if is_on else "danger"
        rows.append([styled_btn(f"{label} : {status_str}", callback_data=f"adm:toggle:{k}", style=style)])
    rows.append([styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")])
    await query.edit_message_text(
        "🔌 <b>အဖွင့် / အပိတ် စီမံခန်း</b>\n<i>(နှိပ်လိုက်ရုံဖြင့် ချက်ချင်းပြောင်းလဲမည်)</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def render_posters_admin_menu(query):
    posters = list(posters_col.find().sort("message_id", -1).limit(15))
    rows = []
    for p in posters:
        title = (p.get("caption") or f"Poster #{p['message_id']}").splitlines()[0][:28]
        rows.append([styled_btn(f"🗑️ {title}", callback_data=f"adm:del_poster:{p['message_id']}", style="danger")])
    rows.append([styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")])
    note = (
        "🎬 <b>Poster စီမံရန်</b>\n\n"
        "• Poster အသစ်ထည့်ရန် → <b>Poster Channel</b> ထဲသို့ ပုံနှင့်စာသား တိုက်ရိုက်တင်ပါ။\n"
        "• ဖျက်ရန် → အောက်မှ Poster ခလုတ်ကို နှိပ်ပါ (နောက်ဆုံး ၁၅ ပုံပြထားသည်)။"
    )
    await query.edit_message_text(note, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))


async def render_admins_menu(query, st: dict):
    db_admins = st.get("admins", [])
    env_list = ", ".join(f"<code>{x}</code>" for x in sorted(ENV_ADMIN_IDS)) or "မရှိ"
    db_list = ", ".join(f"<code>{x}</code>" for x in db_admins) or "မရှိ"

    rows = [[styled_btn("➕ Admin ID အသစ်ထည့်ရန်", callback_data="adm:add_admin", style="success")]]
    for aid in db_admins:
        rows.append([styled_btn(f"🗑️ Admin ဖျက်ရန် – {aid}", callback_data=f"adm:del_admin:{aid}", style="danger")])
    rows.append([styled_btn("🔙 Admin Menu", callback_data="adm:main", style="primary")])

    await query.edit_message_text(
        "👑 <b>Admin ID စီမံခန်း</b>\n\n"
        f"• <b>Main Admin (Render Env):</b> {env_list}\n"
        f"• <b>Bot မှ ထည့်ထားသော Admins:</b> {db_list}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


# =========================
# 9. ORDER ACCEPT / REJECT / REPLY
# =========================
async def handle_order_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not is_admin(user.id):
        await query.answer("⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
        return

    parts = query.data.split(":")
    action = parts[1]
    order_id = parts[2]
    order = orders_col.find_one({"order_id": order_id})
    if not order:
        await query.answer("❌ Order မှတ်တမ်း မတွေ့ပါ။", show_alert=True)
        return

    # --- ACCEPT ---
    if action == "acc":
        if order.get("status") != "pending":
            await query.answer(f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
            return

        st = get_settings()
        pkg_key = order["package_key"]
        meta = PACKAGE_META.get(pkg_key, PACKAGE_META["1movie"])
        vip_link = st["links"].get(meta["link_key"], "").strip()

        orders_col.update_one(
            {"order_id": order_id},
            {"$set": {"status": "accepted", "handled_by": user.id, "handled_at": now_mm_str()}},
        )

        cust_msg = (
            f"🎉 <b>ငွေလွှဲအတည်ပြုပြီးပါပြီ!</b>\n\n"
            f"<blockquote>"
            f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(order['package_label'])}\n"
            f"💰 <b>ပမာဏ:</b> {fmt_ks(order['amount'])}"
            f"</blockquote>\n\n"
        )
        cust_kb = None
        if vip_link:
            cust_msg += "👇 အောက်ပါခလုတ်ကို နှိပ်၍ VIP Channel သို့ Join Request တင်ပေးပါ။ Admin မှ ချက်ချင်းလက်ခံပေးပါမည် 🙏"
            cust_kb = InlineKeyboardMarkup([[styled_btn("🎬 VIP Channel သို့ ဝင်ရန်", url=vip_link, style="success")]])
        else:
            cust_msg += "🙏 ကျေးဇူးတင်ပါသည်၊ Admin မှ ဇာတ်ကား Link ကို မကြာမီ ပေးပို့ပေးပါမည်။"

        try:
            await context.bot.send_message(
                chat_id=order["user_id"],
                text=cust_msg,
                parse_mode=ParseMode.HTML,
                reply_markup=cust_kb,
            )
        except Exception as e:
            logger.error("Failed to notify customer %s: %s", order["user_id"], e)

        await update_archive_caption(context.bot, order, "✅ ACCEPTED", user.full_name)

        await query.answer("✅ အတည်ပြုပြီး Customer ထံ Link ပို့လိုက်ပါပြီ!", show_alert=True)
        new_cap = (query.message.caption_html or "") + f"\n\n✅ <b>ACCEPTED</b> by {html.escape(user.full_name)} ({now_mm_str()})"
        try:
            await query.edit_message_caption(
                caption=new_cap,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[styled_btn("💬 Customer ထံ စာပြန်မည်", callback_data=f"ord:rep:{order_id}", style="primary")]]),
            )
        except Exception:
            pass
        return

    # --- REJECT MENU ---
    if action == "rej":
        if order.get("status") != "pending":
            await query.answer(f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
            return
        await query.answer()
        kb = InlineKeyboardMarkup([
            [styled_btn("ငွေမဝင်သေးပါ", callback_data=f"ord:rejr:{order_id}:1", style="danger")],
            [styled_btn("ပြေစာပုံ မရှင်းပါ", callback_data=f"ord:rejr:{order_id}:2", style="danger")],
            [styled_btn("ပြေစာမှား / ၂ ခါပြန်သုံးထားပါသည်", callback_data=f"ord:rejr:{order_id}:3", style="danger")],
            [styled_btn("✍️ အကြောင်းရင်း ကိုယ်တိုင်ရိုက်မည်", callback_data=f"ord:rejc:{order_id}", style="primary")],
            [styled_btn("🔙 မငြင်းတော့ပါ", callback_data=f"ord:rejb:{order_id}", style="success")],
        ])
        await query.edit_message_reply_markup(reply_markup=kb)
        return

    if action == "rejb":
        await query.answer()
        kb = InlineKeyboardMarkup([
            [
                styled_btn("✅ Accept", callback_data=f"ord:acc:{order_id}", style="success"),
                styled_btn("❌ Reject", callback_data=f"ord:rej:{order_id}", style="danger"),
            ],
            [styled_btn("💬 Reply ပြန်မည်", callback_data=f"ord:rep:{order_id}", style="primary")],
        ])
        await query.edit_message_reply_markup(reply_markup=kb)
        return

    if action == "rejr":
        reason_map = {
            "1": "ငွေလွှဲစာရင်း မဝင်သေးပါသဖြင့် ပြန်လည်စစ်ဆေးပေးပါ",
            "2": "ငွေလွှဲပြေစာပုံ မရှင်းလင်းပါသဖြင့် ပြန်လည်ပေးပို့ပေးပါ",
            "3": "ငွေလွှဲပြေစာ မှားယွင်းနေပါသည် (သို့မဟုတ်) အသုံးပြုပြီးသား ပြေစာဖြစ်နေပါသည်",
        }
        reason = reason_map.get(parts[3], "ငွေလွှဲပြေစာ အတည်မပြုနိုင်ပါ")
        await finalize_reject(context.bot, order, reason, user, query)
        return

    if action == "rejc":
        admin_states[user.id] = {"action": "reject_custom", "order_id": order_id}
        await query.answer()
        await context.bot.send_message(
            chat_id=user.id,
            text=f"✍️ Order <code>{order_id}</code> ကို ငြင်းပယ်ရသည့် အကြောင်းရင်း ရိုက်ထည့်ပေးပါ။",
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )
        return

    # --- REPLY TO CUSTOMER ---
    if action == "rep":
        admin_states[user.id] = {
            "action": "reply_customer",
            "order_id": order_id,
            "customer_id": order["user_id"],
            "customer_name": order.get("user_name", "Customer"),
        }
        await query.answer()
        await context.bot.send_message(
            chat_id=user.id,
            text=(
                f"💬 <b>Customer ထံ စာပြန်ရန်</b>\n"
                f"👤 Customer: <b>{html.escape(order.get('user_name', 'Customer'))}</b> (<code>{order['user_id']}</code>)\n"
                f"🧾 Order: <code>{order_id}</code>\n\n"
                f"ပို့လိုသည့် စာသား (သို့မဟုတ် ပုံ) ကို ရိုက်ထည့်ပေးပို့ပါ။"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=build_cancel_input_kb(),
        )


async def finalize_reject(bot, order: dict, reason: str, admin_user, query=None):
    order_id = order["order_id"]
    orders_col.update_one(
        {"order_id": order_id},
        {"$set": {"status": "rejected", "reject_reason": reason, "handled_by": admin_user.id, "handled_at": now_mm_str()}},
    )
    try:
        await bot.send_message(
            chat_id=order["user_id"],
            text=(
                f"❌ <b>ငွေလွှဲပြေစာ ငြင်းပယ်ခံရပါသည်</b>\n\n"
                f"<blockquote>"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
                f"📌 <b>အကြောင်းရင်း:</b> {html.escape(reason)}"
                f"</blockquote>\n\n"
                f"လိုအပ်ပါက ပြေစာအမှန်ကို ပြန်လည်ပေးပို့ပေးပါ 🙏"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.error("Failed to send reject msg: %s", e)

    await update_archive_caption(bot, order, f"❌ REJECTED ({reason})", admin_user.full_name)

    if query:
        await query.answer("❌ ငြင်းပယ်ပြီး Customer ထံ အကြောင်းကြားပြီးပါပြီ။", show_alert=True)
        new_cap = (query.message.caption_html or "") + f"\n\n❌ <b>REJECTED:</b> {html.escape(reason)}\nby {html.escape(admin_user.full_name)}"
        try:
            await query.edit_message_caption(
                caption=new_cap,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[styled_btn("💬 Customer ထံ စာပြန်မည်", callback_data=f"ord:rep:{order_id}", style="primary")]]),
            )
        except Exception:
            pass


async def update_archive_caption(bot, order: dict, status_label: str, admin_name: str):
    if not ARCHIVE_CHANNEL_ID or not order.get("archive_msg_id"):
        return
    dup_line = "\n⚠️ <b>DUPLICATE SLIP ALERT</b>" if order.get("is_duplicate") else ""
    caption = (
        f"🧾 <b>Order Archive – #{order['order_id']}</b>{dup_line}\n\n"
        f"👤 <b>Customer:</b> {html.escape(order.get('user_name', ''))} (<code>{order['user_id']}</code>)\n"
        f"🎬 <b>Package:</b> {html.escape(order['package_label'])}\n"
        f"💰 <b>ပမာဏ:</b> {fmt_ks(order['amount'])}\n"
        f"📝 <b>မှတ်ချက်:</b> {html.escape(order.get('note') or '-')}\n"
        f"🕒 <b>အချိန်:</b> {order.get('created_at_str', '')}\n"
        f"📌 <b>Status:</b> {html.escape(status_label)} (by {html.escape(admin_name)})"
    )
    try:
        await bot.edit_message_caption(
            chat_id=ARCHIVE_CHANNEL_ID,
            message_id=order["archive_msg_id"],
            caption=caption,
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning("Archive caption edit failed: %s", e)


# =========================
# 10. ADMIN INPUT MESSAGE HANDLER
# =========================
async def handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not is_admin(user.id):
        return
    state = admin_states.get(user.id)
    if not state:
        return

    action = state["action"]

    if action == "reply_customer":
        cust_id = state["customer_id"]
        order_id = state["order_id"]
        admin_states.pop(user.id, None)
        try:
            if update.message.photo:
                cap = update.message.caption or ""
                await context.bot.send_photo(
                    chat_id=cust_id,
                    photo=update.message.photo[-1].file_id,
                    caption=f"📩 <b>Admin မှ အကြောင်းပြန်စာ (Order #{order_id})</b>\n\n{html.escape(cap)}",
                    parse_mode=ParseMode.HTML,
                )
            else:
                txt = update.message.text or ""
                await context.bot.send_message(
                    chat_id=cust_id,
                    text=f"📩 <b>Admin မှ အကြောင်းပြန်စာ (Order #{order_id})</b>\n\n<blockquote>{html.escape(txt)}</blockquote>",
                    parse_mode=ParseMode.HTML,
                )
            await update.message.reply_text("✅ Customer ထံ စာပြန်ပို့ပြီးပါပြီ။")
        except Exception as e:
            await update.message.reply_text(f"❌ ပို့မရပါ: {e}")
        return

    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text("⚠️ စာသားရိုက်ထည့်ပေးပါ။")
        return

    if action == "set_price":
        digits = text.replace(",", "").replace("Ks", "").replace("ks", "").strip()
        if not digits.isdigit():
            await update.message.reply_text("⚠️ ဂဏန်းသီးသန့်သာ ရိုက်ထည့်ပေးပါ (ဥပမာ – 5000)။")
            return
        key = state["key"]
        settings_col.update_one({"_id": "main"}, {"$set": {f"prices.{key}": int(digits)}})
        admin_states.pop(user.id, None)
        await update.message.reply_text(
            f"✅ <b>{PRICE_LABELS[key]}</b> ဈေးနှုန်းကို <b>{fmt_ks(int(digits))}</b> သို့ ပြောင်းလဲပြီးပါပြီ။",
            parse_mode=ParseMode.HTML,
            reply_markup=build_admin_main_kb(),
        )
        return

    if action == "set_link":
        key = state["key"]
        settings_col.update_one({"_id": "main"}, {"$set": {f"links.{key}": text}})
        admin_states.pop(user.id, None)
        await update.message.reply_text(
            f"✅ <b>{LINK_LABELS[key]}</b> ကို အသစ်ပြောင်းလဲပြီးပါပြီ။",
            parse_mode=ParseMode.HTML,
            reply_markup=build_admin_main_kb(),
        )
        return

    if action == "add_pay":
        parts = [x.strip() for x in text.split("|")]
        if len(parts) < 3:
            await update.message.reply_text("⚠️ ပုံစံမှားနေပါသည်။ ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>", parse_mode=ParseMode.HTML)
            return
        new_pay = {
            "id": f"pay_{secrets.token_hex(4)}",
            "method": parts[0],
            "number": parts[1],
            "name": parts[2],
        }
        settings_col.update_one({"_id": "main"}, {"$push": {"payments": new_pay}})
        admin_states.pop(user.id, None)
        await update.message.reply_text(
            f"✅ ငွေလွှဲအကောင့် အသစ်ထည့်ပြီးပါပြီ:\n📱 <b>{html.escape(parts[0])}</b> – <code>{html.escape(parts[1])}</code> ({html.escape(parts[2])})",
            parse_mode=ParseMode.HTML,
            reply_markup=build_admin_main_kb(),
        )
        return

    if action == "add_admin":
        if not text.lstrip("-").isdigit():
            await update.message.reply_text("⚠️ Telegram User ID ဂဏန်းသီးသန့် ရိုက်ထည့်ပါ။")
            return
        new_aid = int(text)
        settings_col.update_one({"_id": "main"}, {"$addToSet": {"admins": new_aid}})
        admin_states.pop(user.id, None)
        await update.message.reply_text(
            f"✅ Admin ID <code>{new_aid}</code> ကို ထည့်သွင်းပြီးပါပြီ။",
            parse_mode=ParseMode.HTML,
            reply_markup=build_admin_main_kb(),
        )
        return

    if action == "reject_custom":
        order = orders_col.find_one({"order_id": state["order_id"]})
        admin_states.pop(user.id, None)
        if order:
            await finalize_reject(context.bot, order, text, user)
            await update.message.reply_text("✅ ငြင်းပယ်ပြီး Customer ထံ အကြောင်းကြားပြီးပါပြီ။")


# =========================
# 11. POSTER CHANNEL AUTO-SYNC
# =========================
async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post or update.edited_channel_post
    if not msg or not POSTER_CHANNEL_ID or msg.chat_id != POSTER_CHANNEL_ID:
        return

    caption = (msg.caption or "").strip()
    if update.edited_channel_post and caption.lower() == "delete":
        posters_col.delete_one({"message_id": msg.message_id})
        try:
            await context.bot.delete_message(chat_id=POSTER_CHANNEL_ID, message_id=msg.message_id)
        except Exception:
            pass
        return

    if msg.photo:
        file_id = msg.photo[-1].file_id
        posters_col.update_one(
            {"message_id": msg.message_id},
            {
                "$set": {
                    "message_id": msg.message_id,
                    "file_id": file_id,
                    "caption": caption or "VIP Movie",
                    "updated_at": now_mm_str(),
                }
            },
            upsert=True,
        )
        logger.info("Synced poster message_id=%s", msg.message_id)


# =========================
# 12. CHANNEL JOIN REQUEST HANDLER
# =========================
async def handle_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return
    user = req.from_user
    chat = req.chat

    paid = orders_col.find_one({"user_id": user.id, "status": "accepted"}, sort=[("_id", -1)])
    if paid:
        vip_info = f"✅ <b>VIP ငွေလွှဲအတည်ပြုပြီး:</b> {html.escape(paid['package_label'])} (Order #{paid['order_id']})"
    else:
        vip_info = "⚠️ <b>Bot တွင် VIP ငွေလွှဲမှတ်တမ်း မတွေ့ပါ</b>"

    uname = f"@{user.username}" if user.username else "မရှိ"
    text = (
        f"🔔 <b>Channel ဝင်ခွင့်တောင်းဆိုမှု (Join Request)</b>\n\n"
        f"<blockquote>"
        f"📢 <b>Channel:</b> {html.escape(chat.title or str(chat.id))}\n"
        f"👤 <b>Customer:</b> {html.escape(user.full_name)} ({html.escape(uname)})\n"
        f"🆔 <b>User ID:</b> <code>{user.id}</code>\n"
        f"📌 {vip_info}"
        f"</blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [
            styled_btn("✅ လက်ခံမည်", callback_data=f"jr:acc:{chat.id}:{user.id}", style="success"),
            styled_btn("❌ ငြင်းမည်", callback_data=f"jr:dec:{chat.id}:{user.id}", style="danger"),
        ]
    ])

    for aid in get_all_admin_ids():
        try:
            await context.bot.send_message(chat_id=aid, text=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception as e:
            logger.warning("Failed sending join request alert to admin %s: %s", aid, e)


async def handle_join_request_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    if not is_admin(user.id):
        await query.answer("⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
        return

    _, action, chat_id_str, target_uid_str = query.data.split(":")
    chat_id = int(chat_id_str)
    target_uid = int(target_uid_str)

    try:
        if action == "acc":
            await context.bot.approve_chat_join_request(chat_id=chat_id, user_id=target_uid)
            status_txt = f"\n\n✅ <b>လက်ခံပြီး</b> (by {html.escape(user.full_name)})"
            await query.answer("✅ Channel ဝင်ခွင့် လက်ခံပြီးပါပြီ!", show_alert=True)
        else:
            await context.bot.decline_chat_join_request(chat_id=chat_id, user_id=target_uid)
            status_txt = f"\n\n❌ <b>ငြင်းပယ်ပြီး</b> (by {html.escape(user.full_name)})"
            await query.answer("❌ Channel ဝင်ခွင့် ငြင်းပယ်ပြီးပါပြီ။", show_alert=True)
        await query.edit_message_text((query.message.text_html or "") + status_txt, parse_mode=ParseMode.HTML)
    except Exception as e:
        await query.answer(f"⚠️ လုပ်ဆောင်မရပါ (လက်ခံ/ငြင်းပြီးသား ဖြစ်နိုင်သည်): {e}", show_alert=True)


# =========================
# 13. AIOHTTP WEB & MINI APP API
# =========================
def create_web_app(ptb_app: Application) -> web.Application:
    app = web.Application(client_max_size=15 * 1024 * 1024)

    async def health(request):
        return web.Response(text="KenBS1 Bot is alive!")

    async def serve_posters_html(request):
        return web.FileResponse(BASE_DIR / "miniapp_posters.html")

    async def serve_upload_html(request):
        return web.FileResponse(BASE_DIR / "miniapp_upload.html")

    async def api_posters(request):
        docs = list(posters_col.find().sort("message_id", -1).limit(100))
        items = [
            {
                "id": d["message_id"],
                "caption": d.get("caption", ""),
                "image_url": f"/api/tg-file/{d['file_id']}",
                "updated_at": d.get("updated_at", ""),
            }
            for d in docs
        ]
        return web.json_response({"posters": items})

    async def api_packages(request):
        st = get_settings()
        p = st["prices"]
        t = st["toggles"]
        pkgs = [
            {"key": "1movie", "label": f"1 Movie – {fmt_ks(p['1movie'])}", "enabled": t.get("1movie", True)},
            {"key": "special", "label": f"1 Movie (အထူးကား) – {fmt_ks(p['special'])}", "enabled": t.get("1movie", True)},
            {"key": "10movies", "label": f"10 Movies – {fmt_ks(p['10movies'])}", "enabled": t.get("10movies", True)},
            {"key": "20movies", "label": f"20 Movies – {fmt_ks(p['20movies'])}", "enabled": t.get("20movies", True)},
            {"key": "30movies", "label": f"30 Movies – {fmt_ks(p['30movies'])}", "enabled": t.get("30movies", True)},
            {"key": "up10to20", "label": f"Upgrade: 10 → 20 Movies – {fmt_ks(p['up10to20'])}", "enabled": t.get("20movies", True)},
            {"key": "up10to30", "label": f"Upgrade: 10 → 30 Movies – {fmt_ks(p['up10to30'])}", "enabled": t.get("30movies", True)},
        ]
        return web.json_response({"bot_open": t.get("bot_open", True), "packages": pkgs})

    async def api_tg_file(request):
        file_id = request.match_info["file_id"]
        try:
            tg_file = await ptb_app.bot.get_file(file_id)
            img_bytes = await tg_file.download_as_bytearray()
            return web.Response(
                body=bytes(img_bytes),
                content_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=86400"},
            )
        except Exception as e:
            logger.error("Proxy file error: %s", e)
            return web.Response(status=404, text="Not found")

    async def api_upload_slip(request):
        st = get_settings()
        if not st["toggles"].get("bot_open", True):
            return web.json_response(
                {"ok": False, "error": "Server ပြုပြင်နေခြင်းကြောင့် Bot ကို ယာယီပိတ်ထားပါသည်။"},
                status=503,
            )

        reader = await request.multipart()
        fields = {}
        image_bytes = None

        async for part in reader:
            if part.name == "slip":
                image_bytes = await part.read(decode=False)
            else:
                fields[part.name] = (await part.text()).strip()

        if not image_bytes:
            return web.json_response({"ok": False, "error": "ငွေလွှဲပြေစာပုံ ရွေးချယ်ပေးပါ။"}, status=400)

        try:
            user_id = int(fields.get("user_id", "0"))
        except ValueError:
            user_id = 0
        if user_id <= 0:
            return web.json_response({"ok": False, "error": "Telegram User ID မရရှိပါ။ Bot မှတစ်ဆင့် ပြန်ဖွင့်ပေးပါ။"}, status=400)

        pkg_key = fields.get("package", "1movie")
        if pkg_key not in PACKAGE_META:
            pkg_key = "1movie"

        meta = PACKAGE_META[pkg_key]
        if not st["toggles"].get(meta["toggle_key"], True):
            return web.json_response({"ok": False, "error": "ရွေးချယ်ထားသော Package ကို ယာယီပိတ်ထားပါသည်။"}, status=400)

        user_name = fields.get("user_name") or "Customer"
        username = fields.get("username") or ""
        note = fields.get("note") or ""
        amount = st["prices"].get(pkg_key, 0)

        sha, dhash = compute_image_hashes(image_bytes)
        dup_doc, dup_reason = find_duplicate_slip(sha, dhash)
        is_dup = dup_doc is not None

        order_id = f"ORD-{datetime.now(MM_TZ).strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        created_str = now_mm_str()

        dup_banner = ""
        if is_dup:
            dup_banner = (
                f"🚨 <b>သတိပေးချက်: ဤငွေလွှဲပြေစာကို ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည်!</b>\n"
                f"• အရင် Order: <code>{dup_doc.get('order_id')}</code>\n"
                f"• အရင် Customer: {html.escape(dup_doc.get('user_name', ''))} (<code>{dup_doc.get('user_id')}</code>)\n"
                f"• ရက်စွဲ: {dup_doc.get('created_at_str', '')}\n"
                f"• စစ်ဆေးချက်: {html.escape(dup_reason)}\n\n"
            )

        uname_txt = f" (@{html.escape(username)})" if username else ""
        admin_caption = (
            f"{dup_banner}"
            f"🧾 <b>ငွေလွှဲပြေစာ အသစ် – #{order_id}</b>\n\n"
            f"<blockquote>"
            f"👤 <b>Customer:</b> {html.escape(user_name)}{uname_txt}\n"
            f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(meta['label'])}\n"
            f"💰 <b>ပမာဏ:</b> <b>{fmt_ks(amount)}</b>\n"
            f"📝 <b>မှတ်ချက်:</b> {html.escape(note or '-')}\n"
            f"🕒 <b>အချိန်:</b> {created_str}"
            f"</blockquote>"
        )

        # 1. Save to Archive Channel first
        file_id = None
        archive_msg_id = None
        if ARCHIVE_CHANNEL_ID:
            try:
                arch_msg = await ptb_app.bot.send_photo(
                    chat_id=ARCHIVE_CHANNEL_ID,
                    photo=io.BytesIO(image_bytes),
                    caption=(
                        f"🧾 <b>Order Archive – #{order_id}</b>\n\n"
                        f"👤 <b>Customer:</b> {html.escape(user_name)} (<code>{user_id}</code>)\n"
                        f"🎬 <b>Package:</b> {html.escape(meta['label'])}\n"
                        f"💰 <b>ပမာဏ:</b> {fmt_ks(amount)}\n"
                        f"📝 <b>မှတ်ချက်:</b> {html.escape(note or '-')}\n"
                        f"🕒 <b>အချိန်:</b> {created_str}\n"
                        f"📌 <b>Status:</b> ⏳ PENDING"
                    ),
                    parse_mode=ParseMode.HTML,
                )
                file_id = arch_msg.photo[-1].file_id
                archive_msg_id = arch_msg.message_id
            except Exception as e:
                logger.error("Archive channel send failed: %s", e)

        # 2. Save Order to MongoDB
        orders_col.insert_one({
            "order_id": order_id,
            "user_id": user_id,
            "user_name": user_name,
            "username": username,
            "package_key": pkg_key,
            "package_label": meta["label"],
            "amount": amount,
            "note": note,
            "status": "pending",
            "sha256": sha,
            "dhash": dhash,
            "is_duplicate": is_dup,
            "file_id": file_id,
            "archive_msg_id": archive_msg_id,
            "created_at_str": created_str,
        })

        # 3. Send to all Admins
        admin_kb = InlineKeyboardMarkup([
            [
                styled_btn("✅ Accept", callback_data=f"ord:acc:{order_id}", style="success"),
                styled_btn("❌ Reject", callback_data=f"ord:rej:{order_id}", style="danger"),
            ],
            [styled_btn("💬 Reply ပြန်မည်", callback_data=f"ord:rep:{order_id}", style="primary")],
        ])

        for aid in get_all_admin_ids():
            try:
                photo_payload = file_id if file_id else io.BytesIO(image_bytes)
                sent = await ptb_app.bot.send_photo(
                    chat_id=aid,
                    photo=photo_payload,
                    caption=admin_caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=admin_kb,
                )
                if not file_id:
                    file_id = sent.photo[-1].file_id
                    orders_col.update_one({"order_id": order_id}, {"$set": {"file_id": file_id}})
            except Exception as e:
                logger.error("Failed sending order to admin %s: %s", aid, e)

        # 4. Confirm to Customer
        try:
            await ptb_app.bot.send_message(
                chat_id=user_id,
                text=(
                    f"✅ <b>ငွေလွှဲပြေစာ လက်ခံရရှိပါပြီ!</b>\n\n"
                    f"<blockquote>"
                    f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
                    f"🎬 <b>Package:</b> {html.escape(meta['label'])}\n"
                    f"💰 <b>ပမာဏ:</b> {fmt_ks(amount)}"
                    f"</blockquote>\n\n"
                    f"Admin စစ်ဆေးပြီး အမြန်ဆုံး အကြောင်းပြန်ပေးပါမည် 🙏"
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass

        return web.json_response({"ok": True, "order_id": order_id})

    async def telegram_webhook(request):
        if request.match_info.get("secret") != WEBHOOK_SECRET:
            return web.Response(status=403, text="Forbidden")
        data = await request.json()
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.update_queue.put(update)
        return web.Response(text="OK")

    # Health endpoints (GET + HEAD for Keep-Awake & external pingers)
    app.router.add_get("/", health)
    app.router.add_head("/", health)
    app.router.add_get("/health", health)
    app.router.add_head("/health", health)

    # Mini App & API routes
    app.router.add_get("/miniapp/posters", serve_posters_html)
    app.router.add_get("/miniapp/upload", serve_upload_html)
    app.router.add_get("/api/posters", api_posters)
    app.router.add_get("/api/packages", api_packages)
    app.router.add_get("/api/tg-file/{file_id}", api_tg_file)
    app.router.add_post("/api/upload-slip", api_upload_slip)
    app.router.add_post("/webhook/{secret}", telegram_webhook)
    return app


# =========================
# 14. MAIN RUNNER
# =========================
async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required.")

    get_settings()  # Initialize default MongoDB settings

    ptb_app = Application.builder().token(BOT_TOKEN).build()

    # Commands
    ptb_app.add_handler(CommandHandler("start", cmd_start))
    ptb_app.add_handler(CommandHandler("myid", cmd_myid))
    ptb_app.add_handler(CommandHandler("admin", cmd_admin))
    ptb_app.add_handler(CommandHandler("cancel", cmd_cancel))

    # Callbacks
    ptb_app.add_handler(CallbackQueryHandler(handle_customer_callback, pattern=r"^pkg:"))
    ptb_app.add_handler(CallbackQueryHandler(handle_admin_callback, pattern=r"^adm:"))
    ptb_app.add_handler(CallbackQueryHandler(handle_order_callback, pattern=r"^ord:"))
    ptb_app.add_handler(CallbackQueryHandler(handle_join_request_callback, pattern=r"^jr:"))

    # Channel Posts (Poster Auto-Sync)
    ptb_app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POSTS, handle_channel_post))

    # Join Requests
    ptb_app.add_handler(ChatJoinRequestHandler(handle_join_request))

    # Admin Text / Photo input when inside Admin Panel or Replying
    ptb_app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.PHOTO) & filters.ChatType.PRIVATE & ~filters.COMMAND,
            handle_admin_input,
        )
    )

    await ptb_app.initialize()
    await ptb_app.bot.set_my_commands([
        BotCommand("start", "ဈေးနှုန်းစာရင်းနှင့် မီနူးကြည့်ရန်"),
        BotCommand("myid", "မိမိ Telegram ID ကြည့်ရန်"),
        BotCommand("admin", "Admin ထိန်းချုပ်ခန်း"),
    ])
    await ptb_app.start()

    # Start Web Server (Mini Apps + Health Check + Webhook)
    web_app = create_web_app(ptb_app)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("Web server running on port %s", PORT)

    if BASE_URL.startswith("https://"):
        webhook_url = f"{BASE_URL}/webhook/{WEBHOOK_SECRET}"
        await ptb_app.bot.set_webhook(
            url=webhook_url,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )
        logger.info("Webhook set to %s", webhook_url)
        # Start Auto Keep-Awake background task
        asyncio.create_task(keep_awake_loop(BASE_URL, KEEP_AWAKE_INTERVAL))
    else:
        await ptb_app.bot.delete_webhook(drop_pending_updates=True)
        await ptb_app.updater.start_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )
        logger.info("Running in Polling mode (local)")

    stop_event = asyncio.Event()
    await stop_event.wait()


if __name__ == "__main__":
    asyncio.run(main())
