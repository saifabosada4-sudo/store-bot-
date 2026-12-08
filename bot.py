# AI Store Bot V2 — ملف واحد
# قاعدة البيانات SQLite + المتجر + النقاط + Telegram Stars + لوحة الإدارة

import sqlite3
import json
import time
from pathlib import Path
from contextlib import contextmanager

DB_PATH = Path("store_bot.sqlite3")

def configure(path=None):
    global DB_PATH
    if path:
        DB_PATH = Path(path)

@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

def init_db():
    with connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            first_name TEXT NOT NULL DEFAULT '',
            points INTEGER NOT NULL DEFAULT 0 CHECK(points >= 0),
            banned INTEGER NOT NULL DEFAULT 0,
            joined_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS products(
            product_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            price_points INTEGER NOT NULL CHECK(price_points > 0),
            stock INTEGER NOT NULL DEFAULT -1,
            file_type TEXT,
            file_id TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS orders(
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            total_points INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS payments(
            charge_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            payload TEXT NOT NULL,
            currency TEXT NOT NULL,
            total_amount INTEGER NOT NULL,
            points_added INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pending_invoices(
            payload TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            points INTEGER NOT NULL,
            stars INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS ledger(
            ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            change_amount INTEGER NOT NULL,
            reason TEXT NOT NULL,
            reference TEXT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS coupons(
            code TEXT PRIMARY KEY,
            discount_percent INTEGER NOT NULL CHECK(discount_percent BETWEEN 1 AND 90),
            max_uses INTEGER NOT NULL DEFAULT -1,
            used_count INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            expires_at INTEGER,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS coupon_redemptions(
            redemption_id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            order_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(code,user_id),
            FOREIGN KEY(code) REFERENCES coupons(code),
            FOREIGN KEY(user_id) REFERENCES users(user_id),
            FOREIGN KEY(order_id) REFERENCES orders(order_id)
        );
        CREATE TABLE IF NOT EXISTS reviews(
            review_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
            created_at INTEGER NOT NULL,
            FOREIGN KEY(order_id) REFERENCES orders(order_id),
            FOREIGN KEY(user_id) REFERENCES users(user_id),
            FOREIGN KEY(product_id) REFERENCES products(product_id)
        );
        """)
        order_cols = {r['name'] for r in c.execute("PRAGMA table_info(orders)").fetchall()}
        if 'coupon_code' not in order_cols:
            c.execute("ALTER TABLE orders ADD COLUMN coupon_code TEXT")
        if 'discount_points' not in order_cols:
            c.execute("ALTER TABLE orders ADD COLUMN discount_points INTEGER NOT NULL DEFAULT 0")
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('daily_gift','20')")
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('stars_per_100_points','90')")

def upsert_user(user_id, first_name):
    now = int(time.time())
    with connect() as c:
        c.execute("""INSERT INTO users(user_id,first_name,joined_at) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name""",
        (user_id, first_name or "مستخدم", now))

def get_user(user_id):
    with connect() as c:
        row = c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else None

def list_products(active_only=True):
    with connect() as c:
        q = "SELECT * FROM products" + (" WHERE active=1" if active_only else "") + " ORDER BY product_id DESC"
        return [dict(r) for r in c.execute(q).fetchall()]

def get_product(product_id):
    with connect() as c:
        row = c.execute("SELECT * FROM products WHERE product_id=?", (product_id,)).fetchone()
        return dict(row) if row else None

def add_product(name, description, price, stock, file_type=None, file_id=None):
    with connect() as c:
        cur = c.execute("""INSERT INTO products(name,description,price_points,stock,file_type,file_id,created_at)
        VALUES(?,?,?,?,?,?,?)""", (name, description, price, stock, file_type, file_id, int(time.time())))
        return cur.lastrowid

def update_product(product_id, name, description, price, stock, active, file_type, file_id):
    with connect() as c:
        cur = c.execute("""UPDATE products SET name=?,description=?,price_points=?,stock=?,active=?,file_type=?,file_id=?
        WHERE product_id=?""", (name, description, price, stock, active, file_type, file_id, product_id))
        return cur.rowcount > 0

def delete_product(product_id):
    with connect() as c:
        cur = c.execute("UPDATE products SET active=0 WHERE product_id=?", (product_id,))
        return cur.rowcount > 0

def change_points(user_id, amount, reason, reference=None):
    with connect() as c:
        c.execute("UPDATE users SET points=points+? WHERE user_id=? AND points+?>=0",
                  (amount, user_id, amount))
        if c.total_changes == 0:
            return False
        c.execute("INSERT INTO ledger(user_id,change_amount,reason,reference,created_at) VALUES(?,?,?,?,?)",
                  (user_id, amount, reason, reference, int(time.time())))
        return True

def create_coupon(code, percent, max_uses=-1, expires_at=None):
    code = str(code).strip().upper()
    if not code or len(code) > 24 or not code.replace("-", "").isalnum():
        raise ValueError("كود الخصم غير صالح")
    if not 1 <= int(percent) <= 90:
        raise ValueError("نسبة الخصم يجب أن تكون بين 1 و90")
    if int(max_uses) == 0 or int(max_uses) < -1:
        raise ValueError("عدد الاستخدامات يجب أن يكون -1 أو رقمًا موجبًا")
    with connect() as c:
        c.execute("INSERT INTO coupons(code,discount_percent,max_uses,expires_at,created_at) VALUES(?,?,?,?,?)",
                  (code, int(percent), int(max_uses), expires_at, int(time.time())))
    return code

def get_coupon(code):
    with connect() as c:
        row = c.execute("SELECT * FROM coupons WHERE code=?", (str(code).strip().upper(),)).fetchone()
        return dict(row) if row else None

def review_order(user_id, order_id, rating):
    if int(rating) < 1 or int(rating) > 5:
        return False
    with connect() as c:
        order = c.execute("SELECT product_id FROM orders WHERE order_id=? AND user_id=?", (order_id, user_id)).fetchone()
        if not order:
            return False
        c.execute("INSERT INTO reviews(order_id,user_id,product_id,rating,created_at) VALUES(?,?,?,?,?) "
                  "ON CONFLICT(order_id) DO UPDATE SET rating=excluded.rating,created_at=excluded.created_at",
                  (order_id, user_id, order['product_id'], int(rating), int(time.time())))
        return True

def product_rating(product_id):
    with connect() as c:
        row = c.execute("SELECT COUNT(*) n, AVG(rating) avg FROM reviews WHERE product_id=?", (product_id,)).fetchone()
        return int(row['n']), (float(row['avg']) if row['avg'] is not None else None)

def purchase_product(user_id, product_id, coupon_code=None):
    """Atomic purchase: deduct points, decrement stock, write order and ledger."""
    now = int(time.time())
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        user = c.execute("SELECT points,banned FROM users WHERE user_id=?", (user_id,)).fetchone()
        product = c.execute("SELECT * FROM products WHERE product_id=? AND active=1", (product_id,)).fetchone()
        if not user:
            return (False, "المستخدم غير مسجل")
        if user["banned"]:
            return (False, "الحساب محظور")
        if not product:
            return (False, "المنتج غير متاح")
        if product["stock"] == 0:
            return (False, "المنتج نفد من المخزون")
        original_price = int(product["price_points"])
        coupon = None
        discount = 0
        if coupon_code:
            code = str(coupon_code).strip().upper()
            coupon = c.execute("SELECT * FROM coupons WHERE code=? AND active=1", (code,)).fetchone()
            if not coupon:
                return (False, "كود الخصم غير موجود أو غير نشط")
            if coupon["expires_at"] and coupon["expires_at"] < now:
                return (False, "انتهت صلاحية كود الخصم")
            if coupon["max_uses"] != -1 and coupon["used_count"] >= coupon["max_uses"]:
                return (False, "انتهت مرات استخدام هذا الكود")
            if c.execute("SELECT 1 FROM coupon_redemptions WHERE code=? AND user_id=?", (code, user_id)).fetchone():
                return (False, "استخدمت هذا الكود من قبل")
            discount = (original_price * int(coupon["discount_percent"])) // 100
        price = max(1, original_price - discount)
        discount = original_price - price
        if user["points"] < price:
            return (False, "رصيد النقاط غير كافٍ حتى بعد الخصم")
        cur = c.execute("UPDATE users SET points=points-? WHERE user_id=? AND points>=?",
                        (price, user_id, price))
        if cur.rowcount != 1:
            return (False, "تعذر خصم الرصيد، حاول مرة أخرى")
        if product["stock"] > 0:
            cur = c.execute("UPDATE products SET stock=stock-1 WHERE product_id=? AND stock>0",
                            (product_id,))
            if cur.rowcount != 1:
                raise RuntimeError("Stock changed during purchase")
        cur = c.execute("""INSERT INTO orders(user_id,product_id,product_name,quantity,total_points,status,created_at,coupon_code,discount_points)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (user_id, product_id, product["name"], 1, price, "paid", now,
                         coupon["code"] if coupon else None, discount))
        order_id = cur.lastrowid
        if coupon:
            c.execute("UPDATE coupons SET used_count=used_count+1 WHERE code=?", (coupon["code"],))
            c.execute("INSERT INTO coupon_redemptions(code,user_id,order_id,created_at) VALUES(?,?,?,?)",
                      (coupon["code"], user_id, order_id, now))
        c.execute("INSERT INTO ledger(user_id,change_amount,reason,reference,created_at) VALUES(?,?,?,?,?)",
                  (user_id, -price, "شراء منتج", f"order:{order_id}", now))
        balance = c.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()["points"]
        return (True, {"order_id": order_id, "product": dict(product), "balance": balance,
                       "paid_points": price, "discount_points": discount,
                       "coupon_code": coupon["code"] if coupon else None})

def create_invoice(user_id, points, stars, payload):
    with connect() as c:
        c.execute("INSERT INTO pending_invoices(payload,user_id,points,stars,created_at) VALUES(?,?,?,?,?)",
                  (payload, user_id, points, stars, int(time.time())))

def validate_invoice(user_id, payload, currency, total_amount):
    with connect() as c:
        pending = c.execute("SELECT * FROM pending_invoices WHERE payload=?", (payload,)).fetchone()
        return bool(pending and pending["user_id"] == user_id
                    and currency == "XTR" and total_amount == pending["stars"])

def complete_star_payment(user_id, payload, charge_id, currency, total_amount):
    """Validates pending invoice and atomically credits exactly once."""
    now = int(time.time())
    with connect() as c:
        c.execute("BEGIN IMMEDIATE")
        if c.execute("SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)).fetchone():
            return (False, "duplicate")
        pending = c.execute("SELECT * FROM pending_invoices WHERE payload=?", (payload,)).fetchone()
        if not pending or pending["user_id"] != user_id:
            return (False, "invalid_invoice")
        if currency != "XTR" or total_amount != pending["stars"]:
            return (False, "invalid_amount")
        c.execute("INSERT INTO payments VALUES(?,?,?,?,?,?,?)",
                  (charge_id, user_id, payload, currency, total_amount, pending["points"], now))
        c.execute("UPDATE users SET points=points+? WHERE user_id=?",
                  (pending["points"], user_id))
        c.execute("INSERT INTO ledger(user_id,change_amount,reason,reference,created_at) VALUES(?,?,?,?,?)",
                  (user_id, pending["points"], "شراء نقاط عبر Telegram Stars", charge_id, now))
        c.execute("DELETE FROM pending_invoices WHERE payload=?", (payload,))
        balance = c.execute("SELECT points FROM users WHERE user_id=?", (user_id,)).fetchone()["points"]
        return (True, balance)

def set_banned(user_id, banned):
    with connect() as c:
        return c.execute("UPDATE users SET banned=? WHERE user_id=?", (1 if banned else 0, user_id)).rowcount > 0

def set_setting(key, value):
    with connect() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, str(value)))

def get_setting(key, default=None):
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

def daily_report(start_ts, end_ts):
    with connect() as c:
        sales = c.execute("""SELECT COUNT(*) count, COALESCE(SUM(total_points),0) points
                             FROM orders WHERE created_at>=? AND created_at<?""",
                          (start_ts, end_ts)).fetchone()
        new_users = c.execute("SELECT COUNT(*) n FROM users WHERE joined_at>=? AND joined_at<?",
                              (start_ts, end_ts)).fetchone()["n"]
        top = c.execute("""SELECT product_name,COUNT(*) qty FROM orders
                           WHERE created_at>=? AND created_at<? GROUP BY product_name
                           ORDER BY qty DESC LIMIT 5""", (start_ts, end_ts)).fetchall()
        return {"orders": sales["count"], "points": sales["points"],
                "new_users": new_users, "top": [dict(x) for x in top]}

def user_orders(user_id, limit=10, offset=0):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY order_id DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset)).fetchall()]

def user_order_count(user_id):
    with connect() as c:
        return int(c.execute("SELECT COUNT(*) n FROM orders WHERE user_id=?", (user_id,)).fetchone()["n"])

def all_user_ids():
    with connect() as c:
        return [r["user_id"] for r in c.execute("SELECT user_id FROM users WHERE banned=0")]

def counts():
    with connect() as c:
        return {
            "users": c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"],
            "products": c.execute("SELECT COUNT(*) n FROM products WHERE active=1").fetchone()["n"],
            "orders": c.execute("SELECT COUNT(*) n FROM orders").fetchone()["n"],
            "points": c.execute("SELECT COALESCE(SUM(points),0) n FROM users").fetchone()["n"]
        }

def export_sales_csv():
    import csv, io
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["order_id","user_id","product_id","product_name","quantity","total_points","status","created_at","coupon_code","discount_points"])
    with connect() as c:
        for row in c.execute("SELECT * FROM orders ORDER BY order_id DESC"):
            w.writerow(list(row))
    return out.getvalue()


# اسم مستعار للوحدة الحالية حتى تستخدم بقية الدوال db.function كما كانت.
import sys
db = sys.modules[__name__]

import os
import logging
import secrets
import asyncio
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError, RetryAfter
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    PreCheckoutQueryHandler, ContextTypes, ConversationHandler, filters
)

# تحميل الإعدادات اختياريًا من ملف .env بجانب bot.py، دون مكتبات إضافية.
def load_local_env():
    env_file = Path(__file__).with_name(".env")
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value

load_local_env()

TOKEN = "8960795505:AAGlSXmmPbRFX09BQxDvuATY4PidrOnnt6g"  # ضع توكن البوت بين علامتي الاقتباس
ADMIN_ID = 7112513322  # ضع رقم حسابك الرقمي بدل الصفر
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
DB_PATH = os.getenv("DB_PATH", "store_bot.sqlite3")
REPORT_HOUR = int(os.getenv("REPORT_HOUR", "21"))
REPORT_MINUTE = int(os.getenv("REPORT_MINUTE", "0"))
TZ_NAME = os.getenv("TIMEZONE", "Africa/Cairo")
TZ = ZoneInfo(TZ_NAME)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("store-bot")

ADD_NAME, ADD_DESC, ADD_PRICE, ADD_STOCK, ADD_FILE = range(5)
EDIT_FIELD, EDIT_VALUE = range(5, 7)

def admin(uid: int) -> bool:
    return ADMIN_ID != 0 and uid == ADMIN_ID

def user_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍️ المتجر", callback_data="shop", style="primary"),
         InlineKeyboardButton("💰 رصيدي", callback_data="balance", style="success")],
        [InlineKeyboardButton("⭐ شراء نقاط", callback_data="points", style="primary"),
         InlineKeyboardButton("📦 مشترياتي", callback_data="orders", style="primary")],
        [InlineKeyboardButton("ℹ️ المساعدة", callback_data="help_user", style="primary")],
    ])

def admin_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ إضافة منتج", callback_data="adm_add", style="success"),
         InlineKeyboardButton("📝 تعديل منتج", callback_data="adm_edit", style="primary")],
        [InlineKeyboardButton("📦 المخزون", callback_data="adm_stock"),
         InlineKeyboardButton("🗑 تعطيل منتج", callback_data="adm_delete", style="danger")],
        [InlineKeyboardButton("📊 تقرير اليوم", callback_data="adm_report", style="success"),
         InlineKeyboardButton("📈 إحصائيات", callback_data="adm_stats")],
        [InlineKeyboardButton("📄 تصدير المبيعات", callback_data="adm_csv")],
    ])

async def ensure_user(update: Update):
    u = update.effective_user
    db.upsert_user(u.id, u.first_name or "مستخدم")
    return db.get_user(u.id)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await ensure_user(update)
    if u["banned"]:
        await update.effective_message.reply_text("🚫 حسابك غير متاح حاليًا.")
        return
    await update.effective_message.reply_text(
        f"أهلًا {u['first_name']} 👋\nمرحبًا بك في متجرنا.\nرصيدك الحالي: {u['points']} نقطة",
        reply_markup=user_kb()
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "الأوامر المتاحة:\n/start - القائمة الرئيسية\n/help - المساعدة\n/coupon CODE - تفعيل كوبون\n/cancel - إلغاء العملية"
    )

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("تم الإلغاء.", reply_markup=user_kb())
    return ConversationHandler.END

async def shop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = db.get_user(q.from_user.id)
    if not u or u["banned"]:
        await q.message.reply_text("الحساب غير متاح.")
        return
    products = db.list_products()
    if not products:
        await q.message.edit_text("المتجر فارغ حاليًا.", reply_markup=user_kb())
        return
    rows = []
    for p in products:
        stock = "غير محدود" if p["stock"] < 0 else str(p["stock"])
        rows.append([InlineKeyboardButton(
            f"{p['name'][:32]} — {p['price_points']} نقطة | المتاح: {stock}",
            callback_data=f"product:{p['product_id']}"
        )])
    rows.append([InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")])
    await q.message.edit_text("🛍️ اختر منتجًا:", reply_markup=InlineKeyboardMarkup(rows))

async def product_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        pid = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return
    p = db.get_product(pid)
    if not p or not p["active"] or p["stock"] == 0:
        await q.message.edit_text("هذا المنتج غير متاح حاليًا.", reply_markup=user_kb())
        return
    stock = "غير محدود" if p["stock"] < 0 else str(p["stock"])
    rating_count, rating_avg = db.product_rating(pid)
    rating_text = f"\nالتقييم: ⭐ {rating_avg:.1f}/5 ({rating_count})" if rating_avg is not None else "\nالتقييم: لا توجد تقييمات بعد"
    text = (f"<b>{escape_html(p['name'])}</b>\n{escape_html(p['description'])}\n\n"
            f"السعر: <b>{p['price_points']} نقطة</b>\nالمخزون: {stock}{rating_text}\n\n"
            f"لتفعيل كوبون استخدم: /coupon CODE")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ شراء بالنقاط", callback_data=f"buy:{pid}", style="success")],
        [InlineKeyboardButton("⬅️ رجوع للمتجر", callback_data="shop", style="primary")]
    ])
    await q.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

def escape_html(value):
    import html
    return html.escape(str(value))

async def perform_purchase(q, context, pid):
    coupon_code = context.user_data.get("coupon_code")
    ok, result = db.purchase_product(q.from_user.id, pid, coupon_code=coupon_code)
    if not ok:
        await q.message.reply_text(f"❌ {result}")
        return
    product = result["product"]
    context.user_data.pop("coupon_code", None)
    discount_line = f"\n🎟️ خصم الكوبون: {result['discount_points']} نقطة" if result["discount_points"] else ""
    rate_kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"⭐ {n}", callback_data=f"rate:{result['order_id']}:{n}", style="success" if n >= 4 else "primary") for n in range(1, 6)]])
    await q.message.reply_text(
        f"✅ تم تأكيد الطلب رقم #{result['order_id']}.\n"
        f"المنتج: {escape_html(product['name'])}\nالمبلغ المدفوع: {result['paid_points']} نقطة{discount_line}\n"
        f"رصيدك المتبقي: {result['balance']} نقطة\n\nقيّم المنتج:",
        parse_mode=ParseMode.HTML, reply_markup=rate_kb
    )
    try:
        if product["file_type"] == "document" and product["file_id"]:
            await context.bot.send_document(q.from_user.id, product["file_id"], caption=f"📦 طلبك #{result['order_id']}")
        elif product["file_type"] == "photo" and product["file_id"]:
            await context.bot.send_photo(q.from_user.id, product["file_id"], caption=f"📦 طلبك #{result['order_id']}")
        elif product["file_type"] == "video" and product["file_id"]:
            await context.bot.send_video(q.from_user.id, product["file_id"], caption=f"📦 طلبك #{result['order_id']}")
        else:
            await context.bot.send_message(q.from_user.id, "📩 تم تسجيل الطلب. لا يوجد ملف مرفق لهذا المنتج؛ تواصل مع الدعم.")
    except TelegramError:
        log.exception("Delivery failed for order %s", result["order_id"])
        if ADMIN_ID:
            await context.bot.send_message(ADMIN_ID, f"⚠️ فشل تسليم الطلب #{result['order_id']} للمستخدم {q.from_user.id}. راجع الطلب يدويًا.")
        await context.bot.send_message(q.from_user.id, "⚠️ تم تسجيل طلبك، لكن تعذر إرسال الملف تلقائيًا. تم إبلاغ الإدارة.")

async def buy_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        pid = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        return
    await perform_purchase(q, context, pid)

async def reorder_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        pid = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    await perform_purchase(q, context, pid)

async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = db.get_user(q.from_user.id)
    await q.message.edit_text(f"💰 رصيدك: {u['points']} نقطة", reply_markup=user_kb())

async def show_orders_page(q, user_id, page=0):
    page = max(0, int(page))
    total = db.user_order_count(user_id)
    pages = max(1, (total + 9) // 10)
    page = min(page, pages - 1)
    items = db.user_orders(user_id, limit=10, offset=page * 10)
    if not items:
        text = "📦 لا توجد طلبات حتى الآن."
    else:
        lines = []
        for x in items:
            date_text = datetime.fromtimestamp(x['created_at'], TZ).strftime('%Y-%m-%d %H:%M')
            coupon_text = f" | كوبون: {escape_html(x['coupon_code'])}" if x.get('coupon_code') else ""
            lines.append(f"🧾 <b>#{x['order_id']}</b> — {escape_html(x['product_name'])}\n"
                         f"💰 {x['total_points']} نقطة{coupon_text}\n📅 {date_text}\n📌 الحالة: {'مكتمل' if x['status'] == 'paid' else escape_html(x['status'])}")
        text = f"📦 <b>سجل طلباتك</b> — صفحة {page + 1}/{pages}\n\n" + "\n\n".join(lines)
    rows = []
    for item in items:
        rows.append([InlineKeyboardButton(f"🔁 إعادة شراء #{item['order_id']}", callback_data=f"reorder:{item['product_id']}", style="success")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ السابق", callback_data=f"orders_page:{page-1}", style="primary"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton("التالي ➡️", callback_data=f"orders_page:{page+1}", style="primary"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🏠 الرئيسية", callback_data="home", style="primary")])
    await q.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows))

async def orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await show_orders_page(q, q.from_user.id, 0)

async def orders_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        page = int(q.data.split(":", 1)[1])
    except (ValueError, IndexError):
        page = 0
    await show_orders_page(q, q.from_user.id, page)

async def points_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("100 نقطة — 90 ⭐", callback_data="stars:100:90")],
        [InlineKeyboardButton("500 نقطة — 400 ⭐", callback_data="stars:500:400")],
        [InlineKeyboardButton("1000 نقطة — 700 ⭐", callback_data="stars:1000:700")],
        [InlineKeyboardButton("⬅️ الرئيسية", callback_data="home")]
    ])
    await q.message.edit_text("⭐ اختر باقة النقاط للدفع عبر Telegram Stars:", reply_markup=kb)

async def stars_invoice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    try:
        _, pts_s, stars_s = q.data.split(":")
        points, stars = int(pts_s), int(stars_s)
        if points <= 0 or stars <= 0:
            raise ValueError
    except ValueError:
        await q.message.reply_text("تعذر إنشاء الفاتورة.")
        return
    payload = f"pts:{q.from_user.id}:{points}:{secrets.token_urlsafe(8)}"
    db.create_invoice(q.from_user.id, points, stars, payload)
    await context.bot.send_invoice(
        chat_id=q.from_user.id,
        title=f"{points} نقطة",
        description=f"إضافة {points} نقطة إلى رصيدك",
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label=f"{points} نقطة", amount=stars)]
    )

async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    u = db.get_user(q.from_user.id)
    if not u or u["banned"]:
        await q.answer(ok=False, error_message="الحساب غير متاح للدفع.")
        return
    if not db.validate_invoice(q.from_user.id, q.invoice_payload, q.currency, q.total_amount):
        await q.answer(ok=False, error_message="الفاتورة غير صالحة أو انتهت صلاحيتها.")
        return
    await q.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pay = update.effective_message.successful_payment
    ok, result = db.complete_star_payment(
        update.effective_user.id, pay.invoice_payload,
        pay.telegram_payment_charge_id, pay.currency, pay.total_amount
    )
    if not ok:
        if result == "duplicate":
            return
        log.error("Rejected payment user=%s payload=%s reason=%s",
                  update.effective_user.id, pay.invoice_payload, result)
        await update.effective_message.reply_text(
            "⚠️ لم نتمكن من اعتماد عملية الدفع تلقائيًا. احتفظ بإيصال الدفع وتواصل مع الدعم."
        )
        await context.bot.send_message(ADMIN_ID, f"⚠️ تعذر اعتماد دفع للمستخدم {update.effective_user.id}: {result}")
        return
    await update.effective_message.reply_text(
        f"✅ تم الدفع بنجاح!\nأضيف إلى رصيدك {db.get_user(update.effective_user.id)['points']} نقطة إجمالًا."
    )


async def coupon_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("استخدم: /coupon CODE\nمثال: /coupon SAVE10")
        return
    code = " ".join(context.args).strip().upper()
    coupon = db.get_coupon(code)
    if not coupon or not coupon["active"]:
        await update.effective_message.reply_text("❌ كود الخصم غير صحيح أو غير نشط.")
        return
    if coupon["expires_at"] and coupon["expires_at"] < int(time.time()):
        await update.effective_message.reply_text("⌛ انتهت صلاحية الكوبون.")
        return
    if coupon["max_uses"] != -1 and coupon["used_count"] >= coupon["max_uses"]:
        await update.effective_message.reply_text("❌ انتهت مرات استخدام الكوبون.")
        return
    with db.connect() as c:
        used = c.execute("SELECT 1 FROM coupon_redemptions WHERE code=? AND user_id=?", (code, update.effective_user.id)).fetchone()
    if used:
        await update.effective_message.reply_text("استخدمت هذا الكوبون من قبل.")
        return
    context.user_data["coupon_code"] = code
    await update.effective_message.reply_text(f"🎟️ تم تفعيل {code} بخصم {coupon['discount_percent']}%. سيُطبّق على عملية الشراء التالية فقط.")

async def create_coupon_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin(update.effective_user.id):
        await update.effective_message.reply_text("غير مصرح.")
        return
    if len(context.args) != 3:
        await update.effective_message.reply_text("صيغة إنشاء كوبون: /newcoupon CODE PERCENT USES\nاستخدم -1 لعدد غير محدود.")
        return
    code, percent_s, uses_s = context.args
    try:
        code = db.create_coupon(code, int(percent_s), int(uses_s))
    except (ValueError, sqlite3.IntegrityError) as exc:
        await update.effective_message.reply_text(f"تعذر إنشاء الكوبون: {exc}")
        return
    await update.effective_message.reply_text(f"✅ تم إنشاء {code} بخصم {percent_s}% وعدد استخدامات {uses_s}.")

async def rate_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, order_s, rating_s = q.data.split(":")
        order_id, rating = int(order_s), int(rating_s)
    except (ValueError, IndexError):
        await q.answer("طلب غير صالح.", show_alert=True)
        return
    if not db.review_order(q.from_user.id, order_id, rating):
        await q.answer("لا يمكن تقييم هذا الطلب.", show_alert=True)
        return
    await q.answer("شكرًا لتقييمك!")
    try:
        await q.message.edit_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    await q.message.reply_text(f"تم تسجيل تقييمك: {'⭐' * rating}")

async def notify_new_product(context: ContextTypes.DEFAULT_TYPE, product_id: int):
    product = db.get_product(product_id)
    if not product:
        return
    text = (f"🆕 <b>منتج جديد في المتجر!</b>\n\n<b>{escape_html(product['name'])}</b>\n"
            f"{escape_html(product['description'])}\n\n💰 السعر: {product['price_points']} نقطة")
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ مشاهدة المنتج", callback_data=f"product:{product_id}", style="success")]])
    for uid in db.all_user_ids():
        try:
            await context.bot.send_message(uid, text, parse_mode=ParseMode.HTML, reply_markup=markup)
            await asyncio.sleep(0.04)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after))
        except TelegramError:
            log.info("Could not notify user %s about product %s", uid, product_id)

async def user_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await q.message.edit_text(
        "للمساعدة في الطلبات أو مشكلة التسليم، تواصل مع مدير المتجر من خلال بيانات الدعم التي يوفرها المتجر.",
        reply_markup=user_kb()
    )

async def home_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    u = db.get_user(q.from_user.id)
    if not u or u["banned"]:
        await q.message.edit_text("الحساب غير متاح.")
        return
    await q.message.edit_text(
        f"أهلًا بعودتك 👋\\nرصيدك الحالي: {u['points']} نقطة",
        reply_markup=user_kb()
    )

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin(update.effective_user.id):
        if update.callback_query:
            await update.callback_query.answer("غير مصرح.", show_alert=True)
        else:
            await update.effective_message.reply_text("غير مصرح.")
        return
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.edit_text("🔧 لوحة المدير", reply_markup=admin_kb())
    else:
        await update.effective_message.reply_text("🔧 لوحة المدير", reply_markup=admin_kb())

async def add_product_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    context.user_data["new_product"] = {}
    await q.message.reply_text("اكتب اسم المنتج:")
    return ADD_NAME

async def add_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name or len(name) > 80:
        await update.message.reply_text("الاسم مطلوب وبحد أقصى 80 حرفًا.")
        return ADD_NAME
    context.user_data["new_product"]["name"] = name
    await update.message.reply_text("اكتب وصف المنتج:")
    return ADD_DESC

async def add_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["new_product"]["description"] = update.message.text.strip()[:700]
    await update.message.reply_text("اكتب السعر بالنقاط (رقم موجب):")
    return ADD_PRICE

async def add_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        price = int(update.message.text.strip())
        if price <= 0: raise ValueError
    except ValueError:
        await update.message.reply_text("أدخل رقمًا صحيحًا أكبر من صفر.")
        return ADD_PRICE
    context.user_data["new_product"]["price"] = price
    await update.message.reply_text("اكتب الكمية. استخدم -1 لكمية غير محدودة:")
    return ADD_STOCK

async def add_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        stock = int(update.message.text.strip())
        if stock < -1: raise ValueError
    except ValueError:
        await update.message.reply_text("أدخل -1 أو صفرًا أو رقمًا موجبًا.")
        return ADD_STOCK
    context.user_data["new_product"]["stock"] = stock
    await update.message.reply_text("أرسل ملف المنتج أو صورة أو فيديو للتسليم التلقائي، أو اكتب (بدون) للمنتج النصي:")
    return ADD_FILE

async def add_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    file_type, file_id = None, None
    if msg.document:
        file_type, file_id = "document", msg.document.file_id
    elif msg.photo:
        file_type, file_id = "photo", msg.photo[-1].file_id
    elif msg.video:
        file_type, file_id = "video", msg.video.file_id
    elif msg.text and msg.text.strip() == "بدون":
        pass
    else:
        await msg.reply_text("أرسل ملفًا أو صورة أو فيديو، أو اكتب بدون.")
        return ADD_FILE
    p = context.user_data["new_product"]
    pid = db.add_product(p["name"], p["description"], p["price"], p["stock"], file_type, file_id)
    context.user_data.clear()
    await msg.reply_text(f"✅ تمت إضافة المنتج رقم #{pid}.\nسيتم إرسال إشعار للمستخدمين.", reply_markup=admin_kb())
    await notify_new_product(context, pid)
    return ConversationHandler.END

async def admin_products_list(update: Update, context: ContextTypes.DEFAULT_TYPE, mode="edit"):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    mode = "delete" if q.data == "adm_delete" else "edit"
    items = db.list_products(active_only=False)
    if not items:
        await q.message.edit_text("لا توجد منتجات.", reply_markup=admin_kb()); return
    buttons = []
    for p in items[:40]:
        label = f"#{p['product_id']} {p['name'][:24]} ({'نشط' if p['active'] else 'متوقف'})"
        buttons.append([InlineKeyboardButton(label, callback_data=f"{mode}:{p['product_id']}")])
    buttons.append([InlineKeyboardButton("⬅️ لوحة المدير", callback_data="admin")])
    await q.message.edit_text("اختر المنتج:", reply_markup=InlineKeyboardMarkup(buttons))

async def edit_product_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    pid = int(q.data.split(":")[1])
    p = db.get_product(pid)
    if not p:
        await q.message.reply_text("المنتج غير موجود."); return
    context.user_data["edit_pid"] = pid
    context.user_data["edit_product"] = p
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("الاسم", callback_data="field:name"),
         InlineKeyboardButton("الوصف", callback_data="field:description")],
        [InlineKeyboardButton("السعر", callback_data="field:price_points"),
         InlineKeyboardButton("المخزون", callback_data="field:stock")],
        [InlineKeyboardButton("تفعيل/إيقاف", callback_data="field:active"),
         InlineKeyboardButton("ملف التسليم", callback_data="field:file")],
        [InlineKeyboardButton("⬅️ رجوع", callback_data="adm_edit")]
    ])
    await q.message.edit_text(f"تعديل المنتج #{pid}: {p['name']}", reply_markup=kb)

async def edit_field_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return ConversationHandler.END
    await q.answer()
    field = q.data.split(":")[1]
    context.user_data["edit_field"] = field
    if field == "active":
        p = context.user_data["edit_product"]
        new_active = 0 if p["active"] else 1
        db.update_product(p["product_id"], p["name"], p["description"], p["price_points"],
                          p["stock"], new_active, p["file_type"], p["file_id"])
        await q.message.reply_text("تم تحديث حالة المنتج.")
        return ConversationHandler.END
    if field == "file":
        await q.message.reply_text("أرسل الملف أو الصورة أو الفيديو الجديد، أو اكتب (بدون) لإزالة المرفق:")
    else:
        await q.message.reply_text("أرسل القيمة الجديدة:")
    return EDIT_VALUE

async def edit_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    p = context.user_data.get("edit_product")
    field = context.user_data.get("edit_field")
    if not p or not field:
        await update.message.reply_text("انتهت جلسة التعديل.")
        return ConversationHandler.END
    name, desc, price, stock = p["name"], p["description"], p["price_points"], p["stock"]
    file_type, file_id, active = p["file_type"], p["file_id"], p["active"]
    msg = update.message
    if field == "name":
        name = msg.text.strip()
        if not name or len(name) > 80:
            await msg.reply_text("اسم غير صالح."); return EDIT_VALUE
    elif field == "description":
        desc = msg.text.strip()[:700]
    elif field == "price_points":
        try:
            price = int(msg.text.strip())
            if price <= 0: raise ValueError
        except ValueError:
            await msg.reply_text("السعر يجب أن يكون رقمًا موجبًا."); return EDIT_VALUE
    elif field == "stock":
        try:
            stock = int(msg.text.strip())
            if stock < -1: raise ValueError
        except ValueError:
            await msg.reply_text("أدخل -1 أو صفرًا أو رقمًا موجبًا."); return EDIT_VALUE
    elif field == "file":
        if msg.document: file_type, file_id = "document", msg.document.file_id
        elif msg.photo: file_type, file_id = "photo", msg.photo[-1].file_id
        elif msg.video: file_type, file_id = "video", msg.video.file_id
        elif msg.text and msg.text.strip() == "بدون": file_type, file_id = None, None
        else:
            await msg.reply_text("أرسل ملفًا أو صورة أو فيديو أو اكتب بدون."); return EDIT_VALUE
    db.update_product(p["product_id"], name, desc, price, stock, active, file_type, file_id)
    context.user_data.clear()
    await msg.reply_text("✅ تم تعديل المنتج.", reply_markup=admin_kb())
    return ConversationHandler.END

async def delete_product_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    pid = int(q.data.split(":")[1])
    db.delete_product(pid)
    await q.message.reply_text(f"تم إيقاف المنتج #{pid}.", reply_markup=admin_kb())

async def report_text():
    now = datetime.now(TZ)
    start = datetime.combine(now.date(), dtime.min, tzinfo=TZ)
    end = start + timedelta(days=1)
    r = db.daily_report(int(start.timestamp()), int(end.timestamp()))
    lines = [
        f"📊 التقرير اليومي — {now:%Y-%m-%d}",
        f"🛒 عدد الطلبات: {r['orders']}",
        f"💰 إجمالي النقاط المصروفة في المبيعات: {r['points']}",
        f"👥 مستخدمون جدد: {r['new_users']}",
        "", "🏆 الأكثر مبيعًا:"
    ]
    lines += [f"• {x['product_name']} — {x['qty']} طلب" for x in r["top"]] or ["• لا توجد مبيعات اليوم."]
    return "\n".join(lines)

async def send_daily_report(context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID:
        try:
            await context.bot.send_message(ADMIN_ID, await report_text())
        except TelegramError:
            log.exception("Daily report send failed")

async def admin_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    await q.message.reply_text(await report_text())

async def admin_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    s = db.counts()
    await q.message.reply_text(
        f"📈 الإحصائيات\nالمستخدمون: {s['users']}\nالمنتجات النشطة: {s['products']}\n"
        f"الطلبات: {s['orders']}\nإجمالي أرصدة النقاط: {s['points']}"
    )

async def admin_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    rows = db.list_products(active_only=False)
    text = "📦 المخزون:\n\n" + "\n".join(
        f"#{p['product_id']} {p['name']}: {'غير محدود' if p['stock'] < 0 else p['stock']} — {'نشط' if p['active'] else 'متوقف'}"
        for p in rows
    )
    await q.message.reply_text(text or "لا توجد منتجات.")

async def admin_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import io
    q = update.callback_query
    if not admin(q.from_user.id):
        await q.answer("غير مصرح.", show_alert=True); return
    await q.answer()
    data = db.export_sales_csv().encode("utf-8-sig")
    await q.message.reply_document(document=io.BytesIO(data), filename="sales.csv", caption="سجل المبيعات")

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await admin_panel(update, context)

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("Unhandled exception", exc_info=context.error)
    if ADMIN_ID:
        try:
            await context.bot.send_message(ADMIN_ID, f"⚠️ حدث خطأ غير متوقع: {str(context.error)[:700]}")
        except TelegramError:
            pass

async def post_init(app: Application):
    db.init_db()
    app.job_queue.run_daily(
        send_daily_report,
        time=dtime(hour=REPORT_HOUR, minute=REPORT_MINUTE, tzinfo=TZ),
        name="daily-sales-report"
    )
    from telegram import BotCommand
    await app.bot.set_my_commands([
        BotCommand("start", "القائمة الرئيسية"),
        BotCommand("help", "المساعدة"),
        BotCommand("coupon", "تفعيل كود خصم"),
        BotCommand("cancel", "إلغاء العملية"),
    ])
    if ADMIN_ID:
        from telegram import BotCommand, BotCommandScopeChat
        await app.bot.set_my_commands(
            [BotCommand("start", "القائمة الرئيسية"),
             BotCommand("help", "المساعدة"),
             BotCommand("admin", "لوحة المدير"),
             BotCommand("newcoupon", "إنشاء كوبون خصم"),
             BotCommand("coupon", "تفعيل كود خصم"),
             BotCommand("cancel", "إلغاء العملية")],
            scope=BotCommandScopeChat(chat_id=ADMIN_ID)
        )

def build_app():
    if not TOKEN or TOKEN in ("PUT_YOUR_BOT_TOKEN_HERE", "PUT_BOT_TOKEN_HERE"):
        raise RuntimeError("ضع توكن البوت داخل متغير TOKEN في ملف bot.py")
    if ADMIN_ID <= 0:
        raise RuntimeError("ضع رقم حساب المدير داخل متغير ADMIN_ID في ملف bot.py")
    db.configure(DB_PATH)
    app = Application.builder().token(TOKEN).post_init(post_init).build()

    add_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_product_start, pattern="^adm_add$")],
        states={
            ADD_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_name)],
            ADD_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_desc)],
            ADD_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_price)],
            ADD_STOCK: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_stock)],
            ADD_FILE: [MessageHandler(filters.Document.ALL | filters.PHOTO | filters.VIDEO | (filters.TEXT & ~filters.COMMAND), add_file)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_chat=True, per_user=True
    )
    edit_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(edit_field_pick, pattern="^field:")],
        states={EDIT_VALUE: [MessageHandler(filters.Document.ALL | filters.PHOTO | filters.VIDEO | (filters.TEXT & ~filters.COMMAND), edit_value)]},
        fallbacks=[CommandHandler("cancel", cancel)],
        per_chat=True, per_user=True
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("coupon", coupon_command))
    app.add_handler(CommandHandler("newcoupon", create_coupon_command))
    app.add_handler(add_conv)
    app.add_handler(edit_conv)
    app.add_handler(CallbackQueryHandler(shop, pattern="^shop$"))
    app.add_handler(CallbackQueryHandler(product_view, pattern="^product:"))
    app.add_handler(CallbackQueryHandler(buy_product, pattern="^buy:"))
    app.add_handler(CallbackQueryHandler(reorder_product, pattern="^reorder:"))
    app.add_handler(CallbackQueryHandler(balance, pattern="^balance$"))
    app.add_handler(CallbackQueryHandler(orders, pattern="^orders$"))
    app.add_handler(CallbackQueryHandler(orders_page, pattern="^orders_page:"))
    app.add_handler(CallbackQueryHandler(points_menu, pattern="^points$"))
    app.add_handler(CallbackQueryHandler(stars_invoice, pattern="^stars:"))
    app.add_handler(CallbackQueryHandler(admin_panel, pattern="^admin$"))
    app.add_handler(CallbackQueryHandler(admin_products_list, pattern="^adm_edit$"))
    app.add_handler(CallbackQueryHandler(admin_products_list, pattern="^adm_delete$"))
    app.add_handler(CallbackQueryHandler(edit_product_pick, pattern="^edit:"))
    app.add_handler(CallbackQueryHandler(delete_product_pick, pattern="^delete:"))
    app.add_handler(CallbackQueryHandler(admin_stock, pattern="^adm_stock$"))
    app.add_handler(CallbackQueryHandler(admin_report, pattern="^adm_report$"))
    app.add_handler(CallbackQueryHandler(admin_stats, pattern="^adm_stats$"))
    app.add_handler(CallbackQueryHandler(admin_csv, pattern="^adm_csv$"))
    app.add_handler(CallbackQueryHandler(home_callback, pattern="^home$"))
    app.add_handler(CallbackQueryHandler(user_help, pattern="^help_user$"))
    app.add_handler(CallbackQueryHandler(rate_callback, pattern="^rate:"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_error_handler(error_handler)
    return app

def main():
    app = build_app()
    print("Store Bot V2 is running...")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
