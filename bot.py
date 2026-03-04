import asyncio
import os
import time
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext

from dotenv import load_dotenv

import gspread
from google.oauth2.service_account import Credentials
from gspread.exceptions import WorksheetNotFound

# ================== ENV ==================
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0") or "0")
REF_BONUS_POINTS = int(os.getenv("REF_BONUS_POINTS", "50") or "50")
SERVICE_ACCOUNT_FILE = "service_account.json"

if not BOT_TOKEN or not SPREADSHEET_ID:
    raise RuntimeError("BOT_TOKEN yoki SPREADSHEET_ID .env da yo'q")

import base64

def ensure_service_account_file():
    """
    Render serverida service_account.json ENV orqali yaratiladi
    """
    path = "service_account.json"

    # agar localda mavjud bo'lsa hech narsa qilmaydi
    if os.path.exists(path):
        return

    b64 = os.getenv("GOOGLE_SA_B64", "").strip()

    if not b64:
        raise RuntimeError("GOOGLE_SA_B64 topilmadi")

    data = base64.b64decode(b64)

    with open(path, "wb") as f:
        f.write(data)

# Render ishga tushganda jsonni tiklaydi
ensure_service_account_file()

# ================== Async helpers ==================
async def to_thread(func, *args, **kwargs):
    return await asyncio.to_thread(lambda: func(*args, **kwargs))

async def safe_answer(cq: CallbackQuery, text: Optional[str] = None):
    try:
        if text is None:
            await cq.answer()
        else:
            await cq.answer(text)
    except Exception:
        pass

# ================== Google Sheets (async wrappers) ==================
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
_gc = gspread.authorize(_creds)

_sh = None  # Spreadsheet instance (lazy)
_ws_cache: Dict[str, object] = {}
_ws_cache_lock = asyncio.Lock()

async def aget_spreadsheet():
    global _sh
    if _sh is None:
        _sh = await to_thread(_gc.open_by_key, SPREADSHEET_ID)
    return _sh

async def aget_ws(name: str):
    """
    Worksheet ni topadi yoki yo'q bo'lsa yaratadi.
    'users already exists' race holatlariga ham chidamli.
    """
    sh = await aget_spreadsheet()
    key = name.strip().lower()

    async with _ws_cache_lock:
        if key in _ws_cache:
            return _ws_cache[key]

        # 1) direct
        try:
            ws = await to_thread(sh.worksheet, name)
            _ws_cache[key] = ws
            return ws
        except WorksheetNotFound:
            pass

        # 2) normalized search
        wss = await to_thread(sh.worksheets)
        for w in wss:
            if w.title.strip().lower() == key:
                _ws_cache[key] = w
                return w

        # 3) create
        try:
            ws = await to_thread(sh.add_worksheet, title=name, rows=2000, cols=40)
            _ws_cache[key] = ws
            return ws
        except Exception:
            # 4) already exists / race
            wss = await to_thread(sh.worksheets)
            for w in wss:
                if w.title.strip().lower() == key:
                    _ws_cache[key] = w
                    return w
            raise

# ================== Helpers ==================
def parse_int_price(v) -> int:
    s = str(v or "")
    digits = re.sub(r"[^\d]", "", s)
    return int(digits) if digits else 0

def parse_int_percent(v) -> int:
    s = str(v or "").strip()
    digits = re.sub(r"[^\d]", "", s)
    return int(digits) if digits else 0

def fmt_sum(n: int) -> str:
    return f"{int(n):,}"

def normalize_image_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""

    m = re.search(r"drive\.google\.com\/file\/d\/([a-zA-Z0-9_-]+)", url)
    if m:
        fid = m.group(1)
        return f"https://drive.google.com/uc?export=view&id={fid}"

    m = re.search(r"drive\.google\.com\/open\?id=([a-zA-Z0-9_-]+)", url)
    if m:
        fid = m.group(1)
        return f"https://drive.google.com/uc?export=view&id={fid}"

    return url

def safe_get(raw: dict, key: str, default: str = "-") -> str:
    v = raw.get(key, "")
    v = "" if v is None else str(v).strip()
    return v if v else default

def format_money_any(v) -> str:
    n = parse_int_price(v)
    return f"{fmt_sum(n)} so‘m" if n else "-"

def build_discount_text(raw: dict) -> str:
    price_val = (
        raw.get("Narx (so'm)") or raw.get("Narx (so‘m)") or raw.get("Narx") or raw.get("Цена") or 0
    )
    price = parse_int_price(price_val)
    final_price = parse_int_price(raw.get("Yakuniy narx")) or price
    pct = parse_int_percent(raw.get("Chegirma %", 0))

    if pct <= 0:
        return "mavjud emas"

    disc_amount = max(0, price - final_price) if price and final_price else 0
    if disc_amount > 0:
        return f"mavjud: {fmt_sum(disc_amount)} so‘m (-{pct}%)"
    return f"mavjud: (-{pct}%)"

# ================== Caption Template ==================
CAPTION_TEMPLATE = """
⭐ {Mahsulot nomi}

💰 Narxi: {Narx}
🔥 Chegirma: {Chegirma %}
💰 Yakuniy narx: {Yakuniy narx}
📦 O‘lchov birligi: {Variant (rang/hajm)}

📋 {Xususiyatlar}
""".strip()

def build_caption_by_template(raw: dict) -> str:
    ctx = dict(raw)

    price_val = (
        raw.get("Narx (so'm)")
        or raw.get("Narx (so‘m)")
        or raw.get("Narx (som)")
        or raw.get("Narx")
        or raw.get("Цена")
        or raw.get("Yakuniy narx")
    )
    ctx["Narx"] = format_money_any(price_val)
    ctx["Yakuniy narx"] = format_money_any(raw.get("Yakuniy narx") or price_val)
    ctx["Chegirma %"] = build_discount_text(raw)

    ctx["Mahsulot nomi"] = safe_get(raw, "Mahsulot nomi", "-")
    ctx["Variant (rang/hajm)"] = safe_get(raw, "Variant (rang/hajm)", "-")
    ctx["Xususiyatlar"] = safe_get(raw, "Xususiyatlar", "-")

    try:
        return CAPTION_TEMPLATE.format(**ctx).strip()
    except KeyError as e:
        missing = str(e).strip("'")
        return f"❗ Caption shablonida ustun topilmadi: {missing}"

# ================== Data model ==================
@dataclass
class Product:
    sku: str
    category: str
    name: str
    price: int
    final_price: int
    photo_url: str
    discount_pct: int
    raw: dict

# ================== Products cache (FAST) ==================
CACHE_TTL = 300  # 5 daqiqa (tezlik uchun juda yaxshi)
_cache_ts = 0.0
_cache_products: List[Product] = []
_cache_index: Dict[str, Product] = {}
_cache_lock = asyncio.Lock()

def categories(products: List[Product]) -> List[str]:
    return sorted(set(p.category for p in products))

def get_product_by_sku(sku: str) -> Optional[Product]:
    return _cache_index.get(sku)

async def aload_products(force: bool = False) -> List[Product]:
    global _cache_ts, _cache_products, _cache_index
    now = time.time()

    if (not force) and _cache_products and (now - _cache_ts < CACHE_TTL):
        return _cache_products

    async with _cache_lock:
        now = time.time()
        if (not force) and _cache_products and (now - _cache_ts < CACHE_TTL):
            return _cache_products

        ws = await aget_ws("products")
        values = await to_thread(ws.get_all_values)

        if len(values) < 2:
            _cache_products = []
            _cache_index = {}
            _cache_ts = now
            return []

        headers = values[0]

        sku_idx = None
        for i, h in enumerate(headers):
            if (h or "").strip() == "SKU":
                sku_idx = i
                break

        start_row = 1
        if sku_idx is not None and len(values) >= 2:
            v = (values[1][sku_idx] if sku_idx < len(values[1]) else "").strip()
            if re.fullmatch(r"\d+", v):
                start_row = 2

        data_rows = values[start_row:]
        products: List[Product] = []

        for row in data_rows:
            raw = {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}

            sku = str(raw.get("SKU", "")).strip()
            cat = str(raw.get("Kategoriya", "")).strip()
            name = str(raw.get("Mahsulot nomi", "")).strip()

            price = parse_int_price(raw.get("Narx (so'm)") or raw.get("Narx (so‘m)") or raw.get("Narx") or 0)
            final_price = parse_int_price(raw.get("Yakuniy narx")) or price
            discount_pct = parse_int_percent(raw.get("Chegirma %", 0))

            photo_url = normalize_image_url(str(raw.get("Foto URL", "")).strip())
            if not photo_url:
                photo_url = normalize_image_url(str(raw.get("Foto", "")).strip())

            if sku and cat and name and final_price > 0:
                products.append(Product(
                    sku=sku,
                    category=cat,
                    name=name,
                    price=price,
                    final_price=final_price,
                    photo_url=photo_url,
                    discount_pct=discount_pct,
                    raw=raw
                ))

        products.sort(key=lambda p: (p.category.lower(), p.name.lower(), p.sku))
        _cache_products = products
        _cache_index = {p.sku: p for p in products}
        _cache_ts = time.time()
        return _cache_products

# ================== Cart (memory) ==================
cart: Dict[int, Dict[str, int]] = {}
cart_edit_pos: Dict[int, int] = {}

def cart_add(user_id: int, sku: str, qty: int):
    cart.setdefault(user_id, {})
    cart[user_id][sku] = cart[user_id].get(sku, 0) + qty
    if cart[user_id][sku] <= 0:
        cart[user_id].pop(sku, None)

def cart_remove_item(user_id: int, sku: str):
    if user_id in cart:
        cart[user_id].pop(sku, None)

def cart_clear(user_id: int):
    cart.pop(user_id, None)

def cart_get(user_id: int) -> Dict[str, int]:
    return cart.get(user_id, {})

def get_cart_items_list(user_id: int) -> List[Tuple[str, int]]:
    return list(cart_get(user_id).items())

def cart_total_sum(user_id: int) -> int:
    total = 0
    for sku, qty in cart_get(user_id).items():
        p = get_product_by_sku(sku)
        if p:
            total += p.final_price * qty
    return total

def cart_summary_text(user_id: int) -> Tuple[int, str]:
    items = cart_get(user_id)
    if not items:
        return 0, "🧺 Savatcha bo‘sh."

    total = 0
    lines = ["🧺 Savatcha:\n"]
    for sku, qty in items.items():
        p = get_product_by_sku(sku)
        if not p:
            continue
        sub = p.final_price * qty
        total += sub
        lines.append(f"{p.name}:\n{qty} ta x {fmt_sum(p.final_price)} so‘m = {fmt_sum(sub)} so‘m\n")

    lines.append(f"\n💰 Savatcha jami: {fmt_sum(total)} so‘m")
    return total, "\n".join(lines)

def build_product_footer(p: Product, user_id: int) -> str:
    qty = cart_get(user_id).get(p.sku, 0)
    subtotal = max(0, qty) * p.final_price
    return f"\n\n🧺 Tanlangan: {qty} ta\n💳 Umumiy: {fmt_sum(subtotal)} so‘m"

# ================== Orders (async + cache) ==================
ORDERS_TTL = 20
_orders_cache_ts = 0.0
_orders_cache_rows: Optional[List[dict]] = None
_orders_cache_lock = asyncio.Lock()

async def ensure_orders_header():
    ws = await aget_ws("orders")
    row1 = await to_thread(ws.row_values, 1)
    if row1:
        return
    await to_thread(ws.append_row, [
        "created_at","order_id","user_id","fullname","phone","address",
        "items","subtotal","delivery_fee","total","payment_type","status"
    ], value_input_option="USER_ENTERED")

async def append_order(row: List):
    global _orders_cache_rows, _orders_cache_ts
    await ensure_orders_header()
    ws = await aget_ws("orders")
    await to_thread(ws.append_row, row, value_input_option="USER_ENTERED")
    # cache invalidation
    _orders_cache_rows = None
    _orders_cache_ts = 0.0

async def get_orders_cached() -> List[dict]:
    global _orders_cache_ts, _orders_cache_rows
    now = time.time()
    if _orders_cache_rows is not None and now - _orders_cache_ts < ORDERS_TTL:
        return _orders_cache_rows

    async with _orders_cache_lock:
        now = time.time()
        if _orders_cache_rows is not None and now - _orders_cache_ts < ORDERS_TTL:
            return _orders_cache_rows

        await ensure_orders_header()
        ws = await aget_ws("orders")
        rows = await to_thread(ws.get_all_records)
        _orders_cache_rows = rows
        _orders_cache_ts = time.time()
        return rows

async def get_orders_for_user(user_id: int) -> List[dict]:
    rows = await get_orders_cached()
    mine = [r for r in rows if str(r.get("user_id", "")) == str(user_id)]
    return mine[::-1]  # newest first

async def count_user_orders(user_id: int) -> int:
    mine = await get_orders_for_user(user_id)
    return len(mine)

# ================== Users / Points (async) ==================
async def ensure_users_header():
    ws = await aget_ws("users")
    row1 = await to_thread(ws.row_values, 1)
    if row1:
        return
    await to_thread(ws.append_row, ["user_id","first_name","username","joined_at","referrer_id","bonus_points"],
                    value_input_option="USER_ENTERED")

async def ensure_points_header():
    ws = await aget_ws("points_log")
    row1 = await to_thread(ws.row_values, 1)
    if row1:
        return
    await to_thread(ws.append_row, ["created_at","user_id","change","reason","order_id"],
                    value_input_option="USER_ENTERED")

async def find_user_row(user_id: int) -> Optional[int]:
    await ensure_users_header()
    ws = await aget_ws("users")
    col = await to_thread(ws.col_values, 1)
    for i, v in enumerate(col[1:], start=2):
        if str(v).strip() == str(user_id):
            return i
    return None

async def upsert_user(user_id: int, first_name: str, username: str, referrer_id: str = ""):
    await ensure_users_header()
    ws = await aget_ws("users")
    row = await find_user_row(user_id)
    now = datetime.now().isoformat(sep=" ", timespec="seconds")

    if referrer_id and str(referrer_id) == str(user_id):
        referrer_id = ""

    if row is None:
        await to_thread(ws.append_row, [str(user_id), first_name, username, now, referrer_id, 0],
                        value_input_option="USER_ENTERED")
    else:
        existing_ref = (await to_thread(ws.cell, row, 5)).value or ""
        existing_ref = str(existing_ref).strip()
        if not existing_ref and referrer_id:
            await to_thread(ws.update_cell, row, 5, str(referrer_id))
        await to_thread(ws.update_cell, row, 2, first_name)
        await to_thread(ws.update_cell, row, 3, username)

async def get_user_bonus(user_id: int) -> int:
    await ensure_users_header()
    ws = await aget_ws("users")
    row = await find_user_row(user_id)
    if row is None:
        return 0
    v = (await to_thread(ws.cell, row, 6)).value
    try:
        return int(str(v).strip())
    except Exception:
        return 0

async def get_user_referrer(user_id: int) -> str:
    await ensure_users_header()
    ws = await aget_ws("users")
    row = await find_user_row(user_id)
    if row is None:
        return ""
    v = (await to_thread(ws.cell, row, 5)).value
    return str(v or "").strip()

async def add_points(user_id: int, change: int, reason: str, order_id: str = ""):
    await ensure_users_header()
    await ensure_points_header()
    ws_u = await aget_ws("users")
    ws_p = await aget_ws("points_log")

    row = await find_user_row(user_id)
    if row is None:
        return

    cur = (await to_thread(ws_u.cell, row, 6)).value
    try:
        cur = int(str(cur).strip())
    except Exception:
        cur = 0

    new_val = cur + int(change)
    await to_thread(ws_u.update_cell, row, 6, new_val)

    await to_thread(ws_p.append_row, [
        datetime.now().isoformat(sep=" ", timespec="seconds"),
        str(user_id), int(change), reason, order_id
    ], value_input_option="USER_ENTERED")

# ================== UI ==================
def main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🛍 Mahsulotlar"), KeyboardButton(text="🔥 Chegirmalar")],
            [KeyboardButton(text="🔎 Qidirish"), KeyboardButton(text="🧺 Savatcha")],
            [KeyboardButton(text="📦 Buyurtma berish")],
            [KeyboardButton(text="📋 Buyurtmalarim")],
            [KeyboardButton(text="👤 Profil"), KeyboardButton(text="🔗 Referal havola")],
            [KeyboardButton(text="☎️ Aloqa")],
        ],
        resize_keyboard=True
    )

def cats_kb(cats: List[str]):
    rows = []
    row = []
    for i, c in enumerate(cats, start=1):
        row.append(InlineKeyboardButton(text=c, callback_data=f"cat:{c}"))
        if i % 2 == 0:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)

def prods_kb(products: List[Product], cat: str):
    rows = []
    for p in [x for x in products if x.category == cat]:
        rows.append([InlineKeyboardButton(
            text=f"{p.name} — {fmt_sum(p.final_price)} so‘m",
            callback_data=f"p:{p.sku}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Kategoriyalar", callback_data="back:cats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def prod_actions_kb(sku: str):
    # 1-qator: - x +
    row1 = [
        InlineKeyboardButton(text="➖", callback_data=f"dec:{sku}"),
        InlineKeyboardButton(text="✖️", callback_data=f"rm:{sku}"),
        InlineKeyboardButton(text="➕", callback_data=f"add:{sku}"),
    ]
    # 2-qator: savatcha / bekor
    row2 = [
        InlineKeyboardButton(text="🧺 Savatchani ko‘rish", callback_data="cart:view"),
        InlineKeyboardButton(text="❌ Bekor qilish", callback_data="msg:close"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row1, row2])

def cart_kb(total: int):
    row1 = [InlineKeyboardButton(text=f"✅ Buyurtma berish ({fmt_sum(total)} so‘m)", callback_data="order:start")]
    row2 = [
        InlineKeyboardButton(text="🧹 Savatchani tozalash", callback_data="cart:clear"),
        InlineKeyboardButton(text="✏️ Savatchani tahrirlash", callback_data="cart:edit"),
    ]
    row3 = [InlineKeyboardButton(text="📦 Katalogni ko‘rish", callback_data="back:cats")]
    return InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3])

def cart_edit_text(user_id: int, idx: int) -> str:
    items = get_cart_items_list(user_id)
    if not items:
        return "🧺 Savatcha bo‘sh."
    idx = max(0, min(idx, len(items) - 1))
    sku, _ = items[idx]
    p = get_product_by_sku(sku)
    name = p.name if p else sku
    total = cart_total_sum(user_id)
    return f"{name}\n\n💰 Savatcha jami: {fmt_sum(total)} so‘m"

def cart_edit_kb(user_id: int, idx: int):
    items = get_cart_items_list(user_id)
    if not items:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Katalogni ko‘rish", callback_data="back:cats")]
        ])

    idx = max(0, min(idx, len(items) - 1))
    _, qty = items[idx]

    # 1-qator: x kamayish son ko‘payish
    row1 = [
        InlineKeyboardButton(text="❌", callback_data=f"ced:rm:{idx}"),
        InlineKeyboardButton(text="🔻", callback_data=f"ced:dec:{idx}"),
        InlineKeyboardButton(text=str(qty), callback_data="noop"),
        InlineKeyboardButton(text="🔺", callback_data=f"ced:add:{idx}"),
    ]
    # 2-qator: oldingi / idx/len / keyingi
    row2 = [
        InlineKeyboardButton(text="⬅️", callback_data="ced:prev"),
        InlineKeyboardButton(text=f"{idx+1}/{len(items)}", callback_data="noop"),
        InlineKeyboardButton(text="➡️", callback_data="ced:next"),
    ]
    total = cart_total_sum(user_id)
    row3 = [InlineKeyboardButton(text=f"✅ Buyurtma berish ({fmt_sum(total)} so‘m)", callback_data="order:start")]
    row4 = [InlineKeyboardButton(text="🧺 Savatchani ko‘rish", callback_data="cart:view")]
    row5 = [InlineKeyboardButton(text="📦 Katalogni ko‘rish", callback_data="back:cats")]
    return InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3, row4, row5])

def pay_kb():
    row = [
        InlineKeyboardButton(text="💵 Naqd", callback_data="pay:naqd"),
        InlineKeyboardButton(text="💳 Karta", callback_data="pay:karta"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[row])

# ================== FSM ==================
class OrderFlow(StatesGroup):
    fullname = State()
    phone = State()
    address = State()
    payment = State()
    confirm = State()

class SearchFlow(StatesGroup):
    waiting_query = State()

# ================== Bot ==================
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
_last_cat: Dict[int, str] = {}

# ================== START ==================
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await aload_products()  # cache warmup
    await upsert_user(m.from_user.id, m.from_user.first_name or "", m.from_user.username or "")
    await m.answer("Assalomu alaykum! Kosmetika preyskurant bot.", reply_markup=main_menu())

# ================== Menyu ==================
@dp.message(F.text == "🛍 Mahsulotlar")
async def show_categories(m: Message, state: FSMContext):
    await state.clear()
    ps = await aload_products()
    await m.answer("Kategoriya tanlang:", reply_markup=cats_kb(categories(ps)))

@dp.message(F.text == "🔥 Chegirmalar")
async def show_discounts(m: Message, state: FSMContext):
    await state.clear()
    ps = await aload_products()
    discounted = [p for p in ps if p.discount_pct > 0]
    if not discounted:
        await m.answer("Hozircha chegirmalar yo‘q.", reply_markup=main_menu())
        return

    rows = []
    for p in discounted[:30]:
        rows.append([InlineKeyboardButton(
            text=f"{p.name} (-{p.discount_pct}%) — {fmt_sum(p.final_price)} so‘m",
            callback_data=f"p:{p.sku}"
        )])
    await m.answer("🔥 Chegirmadagi mahsulotlar:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@dp.message(F.text == "📋 Buyurtmalarim")
async def my_orders(m: Message, state: FSMContext):
    await state.clear()
    orders = await get_orders_for_user(m.from_user.id)
    if not orders:
        await m.answer("Sizda hozircha buyurtmalar yo‘q.", reply_markup=main_menu())
        return

    lines = ["📋 Buyurtmalar ro‘yxati (so‘nggilari):\n"]
    for r in orders[:15]:
        lines.append(f"• {r.get('order_id')} — {r.get('total')} so‘m — holat: {r.get('status')}")
    await m.answer("\n".join(lines), reply_markup=main_menu())

# ================== Category callbacks ==================
@dp.callback_query(F.data.startswith("cat:"))
async def open_cat(cq: CallbackQuery):
    await safe_answer(cq)
    cat = cq.data.split(":", 1)[1]
    _last_cat[cq.from_user.id] = cat
    ps = await aload_products()
    await cq.message.edit_text(f"Kategoriya: {cat}\nMahsulot tanlang:", reply_markup=prods_kb(ps, cat))

@dp.callback_query(F.data == "back:cats")
async def back_cats(cq: CallbackQuery):
    await safe_answer(cq)
    ps = await aload_products()
    await cq.message.edit_text("Kategoriya tanlang:", reply_markup=cats_kb(categories(ps)))

# ================== Product open ==================
async def refresh_product_message(cq: CallbackQuery, p: Product):
    caption = build_caption_by_template(p.raw) + build_product_footer(p, cq.from_user.id)
    if cq.message.photo:
        await cq.message.edit_caption(caption=caption, reply_markup=prod_actions_kb(p.sku))
    else:
        await cq.message.edit_text(text=caption, reply_markup=prod_actions_kb(p.sku))

@dp.callback_query(F.data.startswith("p:"))
async def open_product(cq: CallbackQuery):
    await safe_answer(cq)
    await aload_products()
    sku = cq.data.split(":", 1)[1]
    p = get_product_by_sku(sku)
    if not p:
        return

    caption = build_caption_by_template(p.raw) + build_product_footer(p, cq.from_user.id)

    try:
        await cq.message.delete()
    except Exception:
        pass

    if p.photo_url:
        await cq.message.answer_photo(photo=p.photo_url, caption=caption, reply_markup=prod_actions_kb(p.sku))
    else:
        await cq.message.answer(caption, reply_markup=prod_actions_kb(p.sku))

# ================== Product actions (- x +) ==================
@dp.callback_query(F.data.startswith("add:"))
async def add_cart_cb(cq: CallbackQuery):
    await safe_answer(cq)
    sku = cq.data.split(":", 1)[1]
    cart_add(cq.from_user.id, sku, 1)
    p = get_product_by_sku(sku)
    if p:
        await refresh_product_message(cq, p)

@dp.callback_query(F.data.startswith("dec:"))
async def dec_cart_cb(cq: CallbackQuery):
    await safe_answer(cq)
    sku = cq.data.split(":", 1)[1]
    cart_add(cq.from_user.id, sku, -1)
    p = get_product_by_sku(sku)
    if p:
        await refresh_product_message(cq, p)

@dp.callback_query(F.data.startswith("rm:"))
async def rm_cart_cb(cq: CallbackQuery):
    await safe_answer(cq)
    sku = cq.data.split(":", 1)[1]
    cart_remove_item(cq.from_user.id, sku)
    p = get_product_by_sku(sku)
    if p:
        await refresh_product_message(cq, p)

@dp.callback_query(F.data == "msg:close")
async def close_message(cq: CallbackQuery):
    await safe_answer(cq)
    try:
        await cq.message.delete()
    except Exception:
        pass

# ================== Cart ==================
@dp.message(F.text == "🧺 Savatcha")
async def show_cart(m: Message, state: FSMContext):
    await state.clear()
    await aload_products()
    total, text = cart_summary_text(m.from_user.id)
    await m.answer(text, reply_markup=cart_kb(total))

@dp.callback_query(F.data == "cart:view")
async def view_cart_cb(cq: CallbackQuery):
    await safe_answer(cq)
    await aload_products()
    total, text = cart_summary_text(cq.from_user.id)
    await cq.message.answer(text, reply_markup=cart_kb(total))

@dp.callback_query(F.data == "cart:clear")
async def clear_cart_cb(cq: CallbackQuery):
    await safe_answer(cq)
    cart_clear(cq.from_user.id)
    cart_edit_pos.pop(cq.from_user.id, None)
    await cq.message.edit_text("🧺 Savatcha tozalandi.")

# ================== Cart edit ==================
@dp.callback_query(F.data == "cart:edit")
async def cart_edit_open(cq: CallbackQuery):
    await safe_answer(cq)
    items = get_cart_items_list(cq.from_user.id)
    if not items:
        await cq.message.edit_text("🧺 Savatcha bo‘sh.")
        return

    idx = cart_edit_pos.get(cq.from_user.id, 0)
    idx = max(0, min(idx, len(items) - 1))
    cart_edit_pos[cq.from_user.id] = idx

    await cq.message.edit_text(cart_edit_text(cq.from_user.id, idx),
                              reply_markup=cart_edit_kb(cq.from_user.id, idx))

async def refresh_cart_edit(cq: CallbackQuery):
    items = get_cart_items_list(cq.from_user.id)
    if not items:
        cart_edit_pos.pop(cq.from_user.id, None)
        await cq.message.edit_text("🧺 Savatcha bo‘sh.")
        return

    idx = cart_edit_pos.get(cq.from_user.id, 0)
    idx = max(0, min(idx, len(items) - 1))
    cart_edit_pos[cq.from_user.id] = idx

    await cq.message.edit_text(cart_edit_text(cq.from_user.id, idx),
                              reply_markup=cart_edit_kb(cq.from_user.id, idx))

@dp.callback_query(F.data.startswith("ced:rm:"))
async def cart_edit_rm(cq: CallbackQuery):
    await safe_answer(cq)
    idx = int(cq.data.split(":")[-1])
    items = get_cart_items_list(cq.from_user.id)
    if items and 0 <= idx < len(items):
        sku, _ = items[idx]
        cart_remove_item(cq.from_user.id, sku)
    cart_edit_pos[cq.from_user.id] = max(0, idx - 1)
    await refresh_cart_edit(cq)

@dp.callback_query(F.data.startswith("ced:dec:"))
async def cart_edit_dec(cq: CallbackQuery):
    await safe_answer(cq)
    idx = int(cq.data.split(":")[-1])
    items = get_cart_items_list(cq.from_user.id)
    if items and 0 <= idx < len(items):
        sku, _ = items[idx]
        cart_add(cq.from_user.id, sku, -1)
    cart_edit_pos[cq.from_user.id] = idx
    await refresh_cart_edit(cq)

@dp.callback_query(F.data.startswith("ced:add:"))
async def cart_edit_add(cq: CallbackQuery):
    await safe_answer(cq)
    idx = int(cq.data.split(":")[-1])
    items = get_cart_items_list(cq.from_user.id)
    if items and 0 <= idx < len(items):
        sku, _ = items[idx]
        cart_add(cq.from_user.id, sku, 1)
    cart_edit_pos[cq.from_user.id] = idx
    await refresh_cart_edit(cq)

@dp.callback_query(F.data == "ced:prev")
async def cart_edit_prev(cq: CallbackQuery):
    await safe_answer(cq)
    items = get_cart_items_list(cq.from_user.id)
    if not items:
        return
    idx = cart_edit_pos.get(cq.from_user.id, 0)
    idx = (idx - 1) % len(items)
    cart_edit_pos[cq.from_user.id] = idx
    await refresh_cart_edit(cq)

@dp.callback_query(F.data == "ced:next")
async def cart_edit_next(cq: CallbackQuery):
    await safe_answer(cq)
    items = get_cart_items_list(cq.from_user.id)
    if not items:
        return
    idx = cart_edit_pos.get(cq.from_user.id, 0)
    idx = (idx + 1) % len(items)
    cart_edit_pos[cq.from_user.id] = idx
    await refresh_cart_edit(cq)

@dp.callback_query(F.data == "noop")
async def noop_cb(cq: CallbackQuery):
    await safe_answer(cq)

# ================== Search ==================
@dp.message(F.text == "🔎 Qidirish")
async def ask_search(m: Message, state: FSMContext):
    await state.set_state(SearchFlow.waiting_query)
    await m.answer("Qidirish uchun mahsulot nomidan yozing:", reply_markup=main_menu())

@dp.message(SearchFlow.waiting_query)
async def do_search(m: Message, state: FSMContext):
    query = (m.text or "").strip().lower()
    if not query:
        await m.answer("Iltimos qidiruv so‘zini yozing.")
        return

    ps = await aload_products()
    found = [p for p in ps if query in p.name.lower()]
    if not found:
        await m.answer("Hech narsa topilmadi. Boshqa so‘z bilan urinib ko‘ring.")
        return

    rows = []
    for p in found[:20]:
        rows.append([InlineKeyboardButton(
            text=f"{p.name} — {fmt_sum(p.final_price)} so‘m",
            callback_data=f"p:{p.sku}"
        )])
    await m.answer("Topilganlar:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await state.clear()

# ================== Contact/Profile/Referral ==================
@dp.message(F.text == "☎️ Aloqa")
async def contact(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Aloqa: +998906205556\nManzil: Navoiy shahri", reply_markup=main_menu())

@dp.message(F.text == "👤 Profil")
async def profile(m: Message, state: FSMContext):
    await state.clear()
    await upsert_user(m.from_user.id, m.from_user.first_name or "", m.from_user.username or "")
    bonus = await get_user_bonus(m.from_user.id)
    await m.answer(
        f"👤 Profil\n\nIsm: {m.from_user.first_name or ''}\nID: {m.from_user.id}\n⭐ Bonus ball: {bonus}",
        reply_markup=main_menu()
    )

@dp.message(F.text == "🔗 Referal havola")
async def referral_link(m: Message, state: FSMContext):
    await state.clear()
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start={m.from_user.id}"
    await m.answer(
        "Do‘stlaringizga shu havolani yuboring.\n"
        f"Ular botga kirib birinchi buyurtma qilsa sizga {REF_BONUS_POINTS} bonus ball qo‘shiladi:\n\n{link}",
        reply_markup=main_menu()
    )

# ================== Order flow ==================
@dp.message(F.text == "📦 Buyurtma berish")
async def order_start_msg(m: Message, state: FSMContext):
    await start_order_common(m, state, user_id=m.from_user.id)

@dp.callback_query(F.data == "order:start")
async def order_start_cb(cq: CallbackQuery, state: FSMContext):
    await safe_answer(cq)
    await start_order_common(cq.message, state, user_id=cq.from_user.id)

async def start_order_common(m: Message, state: FSMContext, user_id: int):
    await state.clear()
    await aload_products()
    total, lines = cart_summary_text(user_id)
    if total <= 0:
        await m.answer("Savatcha bo‘sh. Avval mahsulot tanlang.", reply_markup=main_menu())
        return
    await state.update_data(subtotal=total, items_text=lines)
    await m.answer("Ism familiyangizni kiriting:", reply_markup=main_menu())
    await state.set_state(OrderFlow.fullname)

@dp.message(OrderFlow.fullname)
async def order_fullname(m: Message, state: FSMContext):
    name = (m.text or "").strip()
    if len(name) < 2:
        await m.answer("Ism juda qisqa. Qayta kiriting:", reply_markup=main_menu())
        return
    await state.update_data(fullname=name)

    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Telefon raqamni yuborish", request_contact=True)]],
        resize_keyboard=True
    )
    await m.answer("Telefon raqamingizni yuboring (tugma orqali):", reply_markup=kb)
    await state.set_state(OrderFlow.phone)

@dp.message(OrderFlow.phone)
async def order_phone(m: Message, state: FSMContext):
    phone = None
    if m.contact and m.contact.phone_number:
        phone = m.contact.phone_number
    else:
        t = (m.text or "").strip()
        if re.fullmatch(r"[\d+ -]{7,20}", t):
            phone = t

    if not phone:
        kb = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="📱 Telefon raqamni yuborish", request_contact=True)]],
            resize_keyboard=True
        )
        await m.answer("Telefonni tugma orqali yuboring yoki +9989... formatda yozing.", reply_markup=kb)
        return

    await state.update_data(phone=phone)
    await m.answer("Manzilingizni kiriting (tuman/ko‘cha/uy):", reply_markup=main_menu())
    await state.set_state(OrderFlow.address)

@dp.message(OrderFlow.address)
async def order_address(m: Message, state: FSMContext):
    addr = (m.text or "").strip()
    if len(addr) < 5:
        await m.answer("Manzil juda qisqa. Qayta kiriting:", reply_markup=main_menu())
        return

    await state.update_data(address=addr)
    await m.answer("To‘lov turini tanlang:", reply_markup=pay_kb())
    await state.set_state(OrderFlow.payment)

@dp.callback_query(OrderFlow.payment, F.data.startswith("pay:"))
async def order_payment(cq: CallbackQuery, state: FSMContext):
    await safe_answer(cq)
    pay = cq.data.split(":", 1)[1]
    await state.update_data(payment_type=pay)

    data = await state.get_data()
    subtotal = int(data["subtotal"])
    total = subtotal

    confirm_text = (
        "✅ Buyurtmani tasdiqlaysizmi?\n\n"
        f"👤 {data['fullname']}\n"
        f"📞 {data['phone']}\n"
        f"📍 {data['address']}\n"
        f"💳 To‘lov: {pay}\n\n"
        f"{data['items_text']}\n\n"
        f"Jami: {fmt_sum(total)} so‘m"
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Tasdiqlash", callback_data="confirm:yes"),
         InlineKeyboardButton(text="❌ Bekor qilish", callback_data="confirm:no")]
    ])
    await cq.message.edit_text(confirm_text, reply_markup=kb)
    await state.set_state(OrderFlow.confirm)

@dp.callback_query(OrderFlow.confirm, F.data.startswith("confirm:"))
async def order_confirm(cq: CallbackQuery, state: FSMContext):
    # MUHIM: birinchi javob (timeout bo‘lmasin)
    await safe_answer(cq)

    decision = cq.data.split(":", 1)[1]
    if decision == "no":
        await state.clear()
        await cq.message.edit_text("Buyurtma bekor qilindi.")
        await cq.message.answer("Asosiy menyu:", reply_markup=main_menu())
        return

    data = await state.get_data()
    order_id = f"ORD-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{cq.from_user.id}"
    subtotal = int(data["subtotal"])
    total = subtotal

    await append_order([
        datetime.now().isoformat(sep=" ", timespec="seconds"),
        order_id,
        str(cq.from_user.id),
        data["fullname"],
        data["phone"],
        data["address"],
        data["items_text"],
        subtotal,
        0,
        total,
        data["payment_type"],
        "yangi"
    ])

    await upsert_user(cq.from_user.id, cq.from_user.first_name or "", cq.from_user.username or "")
    referrer = await get_user_referrer(cq.from_user.id)
    if referrer and referrer.isdigit() and await count_user_orders(cq.from_user.id) == 1:
        await add_points(int(referrer), REF_BONUS_POINTS, "Referal bonus (birinchi buyurtma)", order_id)

    if ADMIN_CHAT_ID:
        admin_text = (
            f"🆕 Yangi buyurtma: {order_id}\n"
            f"👤 {data['fullname']}\n"
            f"📞 {data['phone']}\n"
            f"📍 {data['address']}\n"
            f"💳 {data['payment_type']}\n\n"
            f"{data['items_text']}\n\n"
            f"Jami: {fmt_sum(total)} so‘m"
        )
        try:
            await bot.send_message(ADMIN_CHAT_ID, admin_text)
        except Exception:
            pass

    cart_clear(cq.from_user.id)
    cart_edit_pos.pop(cq.from_user.id, None)
    await state.clear()

    await cq.message.edit_text("✅ Buyurtma qabul qilindi! Tez orada bog‘lanamiz.")
    await cq.message.answer("Asosiy menyu:", reply_markup=main_menu())

# ================== Main ==================
async def main():
    # startdan oldin bir marta warmup
    await aload_products(force=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())