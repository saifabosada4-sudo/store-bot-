# -*- coding: utf-8 -*-
# بوت متجر — النسخة النهائية (بالألوان) + قاعدة بيانات Supabase الدائمة
#
# الأسرار تُقرأ من متغيرات البيئة فقط (GitHub Secrets):
#   BOT_TOKEN, SUPABASE_URL, SUPABASE_KEY, OPENROUTER_API_KEY
# اختيارية: ADMIN_ID, BOT_USERNAME, OPENROUTER_MODEL, ALLOW_LOCAL_STORAGE
import json, time, asyncio, csv, io, html, logging, uuid, os, re, sys, base64, inspect, random
import httpx
from datetime import datetime, timezone
from pathlib import Path
from telegram import (Update, InlineKeyboardButton as _PTBInlineKeyboardButton, InlineKeyboardMarkup,
                      LabeledPrice, BotCommand, BotCommandScopeChat)
from telegram.error import BadRequest, RetryAfter, Forbidden
from telegram.ext import (Application, ContextTypes, ConversationHandler,
    MessageHandler, CallbackQueryHandler, CommandHandler,
    PreCheckoutQueryHandler, filters)

# ============ الإعدادات ============
# ضع القيم الحقيقية في GitHub Actions Secrets (لا تكتبها في الكود أبدًا):
# BOT_TOKEN و SUPABASE_URL و SUPABASE_KEY و OPENROUTER_API_KEY
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = (os.getenv("OPENROUTER_MODEL") or "openai/gpt-oss-120b").strip()
ADMIN_ID = int((os.getenv("ADMIN_ID") or "7112513322").strip())
BOT_USERNAME = (os.getenv("BOT_USERNAME") or "store54381bot").strip()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
# التخزين المحلي (ملفات JSON) للتجارب فقط. على GitHub Actions يضيع عند انتهاء التشغيل.
ALLOW_LOCAL_STORAGE = os.getenv("ALLOW_LOCAL_STORAGE", "").strip() == "1"

# ---------- إخفاء الأسرار من السجلات ورسائل الأخطاء ----------
_BOT_URL_TOKEN_RE = re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}")

def redact(text):
    text = str(text)
    for secret in (TOKEN, SUPABASE_KEY, OPENROUTER_API_KEY):
        if secret and len(secret) >= 8:
            text = text.replace(secret, "***")
    return _BOT_URL_TOKEN_RE.sub("bot***", text)

class RedactingFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))

_log_handler = logging.StreamHandler()
_log_handler.setFormatter(RedactingFormatter("%(asctime)s - %(levelname)s - %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
# httpx يطبع رابط الطلب كاملًا (وفيه توكن البوت) عند مستوى INFO — نخفضه حتى لا يظهر التوكن في سجل GitHub.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
recent_errors = []

# ---------- توافق أزرار الألوان (style) مع إصدارات المكتبة ----------
try:
    _BTN_HAS_STYLE = "style" in inspect.signature(_PTBInlineKeyboardButton.__init__).parameters
except (TypeError, ValueError):
    _BTN_HAS_STYLE = False

def InlineKeyboardButton(text, *args, style=None, **kwargs):
    """نفس زر المكتبة مع دعم style. لو الإصدار قديم يُرسل style عبر api_kwargs بدل أن ينهار البوت."""
    if style is not None:
        if _BTN_HAS_STYLE:
            kwargs["style"] = style
        else:
            api = dict(kwargs.pop("api_kwargs", None) or {})
            api["style"] = style
            kwargs["api_kwargs"] = api
    return _PTBInlineKeyboardButton(text, *args, **kwargs)

# ============ التخزين ============
DATA = Path("store_data"); DATA.mkdir(exist_ok=True)
def F(n): return DATA / f"{n}.json"
UNSETTLED_FILE = DATA / "unsettled_payments.json"

_locks = {}
def get_lock(name):
    if name not in _locks:
        _locks[name] = asyncio.Lock()
    return _locks[name]

def load(p, d):
    """يقرأ ملف JSON محلي. لو الملف موجود لكنه تالف نوقف التشغيل بدل أن نبدأ فارغين ونمسح البيانات."""
    if not p.is_file():
        return d
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise RuntimeError(f"تعذر قراءة الملف {p}: {e}. تم إيقاف التشغيل حتى لا تُستبدل بياناتك ببيانات فارغة.") from e

products = {}
users = {}
ratings = {}
coupons = {}
tickets = {}
purchases = {}
payments = {}
pending_payments = {}
config = {}
unsettled_payments = {}   # مدفوعات وصلت من تيليجرام لكن لم تُسجَّل بعد في Supabase (تُعاد محاولتها تلقائيًا)

STORES = {"products": products, "users": users, "ratings": ratings, "coupons": coupons,
          "tickets": tickets, "purchases": purchases, "payments": payments,
          "pending_payments": pending_payments, "config": config}
TABLES = {"products": "products", "users": "users", "ratings": "ratings", "coupons": "coupons",
          "tickets": "tickets", "purchases": "purchases", "payments": "payments",
          "pending_payments": "pending_payments", "config": "bot_config"}
NO_DELETE = {"users", "payments", "purchases"}   # لا نحذف هذه الصفوف من القاعدة أبدًا من داخل البوت
APPEND_ONLY = {"payments"}                      # سجل المدفوعات لا يُعدَّل بعد كتابته


class StorageError(Exception):
    """فشل قراءة/حفظ البيانات في Supabase بعد كل المحاولات."""


RETRY_ATTEMPTS = 5
RETRY_BASE_DELAY = 0.5


def key_role(key):
    if key.startswith("sb_secret_"): return "service_role"
    if key.startswith("sb_publishable_"): return "anon"
    parts = key.split(".")
    if len(parts) == 3:
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            return json.loads(base64.urlsafe_b64decode(payload)).get("role", "unknown")
        except Exception:
            return "unknown"
    return "unknown"

def check_supabase_key(key):
    if key_role(key) in ("anon", "authenticated"):
        raise RuntimeError("SUPABASE_KEY مفتاح عام (anon/publishable). البوت يحتاج المفتاح السري للخادم "
                           "(sb_secret_... أو service_role) محفوظًا في GitHub Secrets فقط.")


class SupabaseStore:
    """اتصال مباشر بـ PostgREST الخاص بـ Supabase عبر httpx مع إعادة محاولة تلقائية."""
    PAGE = 1000
    UPSERT_BATCH = 200

    def __init__(self, url, key):
        self.base = url.rstrip("/") + "/rest/v1"
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.count(".") == 2:                      # المفاتيح القديمة (JWT) تحتاج Authorization أيضًا
            self.headers["Authorization"] = f"Bearer {key}"
        self._client = None

    def _get_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))
        return self._client

    async def aclose(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method, path, *, params=None, body=None, prefer=None):
        headers = dict(self.headers)
        if prefer: headers["Prefer"] = prefer
        last = "unknown"
        for attempt in range(RETRY_ATTEMPTS):
            try:
                r = await self._get_client().request(method, self.base + path, params=params, json=body, headers=headers)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                last = type(e).__name__
            else:
                if r.status_code < 400:
                    return r
                last = f"HTTP {r.status_code}: {r.text[:300]}"
                if r.status_code not in (408, 425, 429) and r.status_code < 500:
                    raise StorageError(f"{method} {path} رُفض ({last})")   # خطأ دائم: لا فائدة من الإعادة
            if attempt < RETRY_ATTEMPTS - 1:
                await asyncio.sleep(min(RETRY_BASE_DELAY * (2 ** attempt), 10) * (0.75 + random.random() / 2))
        raise StorageError(f"{method} {path} فشل بعد {RETRY_ATTEMPTS} محاولات ({last})")

    async def fetch_all(self, table):
        out, offset = {}, 0
        while True:
            r = await self._request("GET", f"/{table}", params={"select": "id,data", "order": "id.asc",
                                                                 "limit": self.PAGE, "offset": offset})
            try:
                rows = r.json()
            except ValueError as e:
                raise StorageError(f"رد غير صالح عند قراءة {table}") from e
            if not rows:
                return out
            for row in rows:
                out[row["id"]] = row["data"]
            offset += len(rows)      # لا نفترض حجم صفحة ثابتًا (قد يكون max-rows أقل)

    async def upsert(self, table, rows, ignore_duplicates=False):
        prefer = ("resolution=ignore-duplicates" if ignore_duplicates else "resolution=merge-duplicates") + ",return=minimal"
        await self._request("POST", f"/{table}", params={"on_conflict": "id"}, body=rows, prefer=prefer)

    async def delete(self, table, ids):
        quoted = ",".join('"' + i.replace("\\", "\\\\").replace('"', '\\"') + '"' for i in ids)
        await self._request("DELETE", f"/{table}", params={"id": f"in.({quoted})"}, prefer="return=minimal")

    async def rpc(self, fn, args):
        r = await self._request("POST", f"/rpc/{fn}", body=args)
        try:
            return r.json() if r.content else None
        except ValueError:
            return None


store = None          # يصبح SupabaseStore بعد init_storage عند ضبط المتغيرات
snapshots = {}        # آخر نسخة نجح حفظها لكل صف: {اسم_الجدول: {id: json}}
dirty = set()         # جداول فشل حفظها وتنتظر إعادة المحاولة التلقائية


def _dumps(v): return json.dumps(v, ensure_ascii=False, sort_keys=True)

def _write_local(name, data):
    # وضع التجارب المحلي: كتابة في ملف مؤقت أولًا ثم استبدال الملف الأصلي.
    target = F(name)
    temp = target.with_name(target.name + ".tmp")
    try:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, target)
    except OSError as e:
        raise StorageError(f"تعذر الكتابة على {target}: {e}") from e

async def _persist(name, data):
    """يرفع إلى Supabase الصفوف التي تغيّرت فقط (ويحذف المحذوف). يحدّث اللقطة بعد نجاح كل دفعة."""
    table = TABLES[name]
    snap = snapshots.setdefault(name, {})
    current = {str(k): _dumps(v) for k, v in data.items()}
    changed = [k for k, s in current.items() if snap.get(k) != s]
    removed = [k for k in snap if k not in current]
    for i in range(0, len(changed), SupabaseStore.UPSERT_BATCH):
        chunk = changed[i:i + SupabaseStore.UPSERT_BATCH]
        rows = [{"id": k, "data": json.loads(current[k])} for k in chunk]
        await store.upsert(table, rows, ignore_duplicates=name in APPEND_ONLY)
        for k in chunk: snap[k] = current[k]
    if removed:
        if name in NO_DELETE:
            logger.warning("تجاهل حذف %d صف من %s (محمي من الحذف)", len(removed), name)
            for k in removed: snap.pop(k, None)
        else:
            for i in range(0, len(removed), 100):
                chunk = removed[i:i + 100]
                await store.delete(table, chunk)
                for k in chunk: snap.pop(k, None)

async def save_async(name, data):
    """يحفظ الجدول. يرفع StorageError عند الفشل (لا يعتبر الفشل نجاحًا) ويبقى الجدول في قائمة إعادة المحاولة."""
    async with get_lock(name):
        if store is None:
            _write_local(name, data)
            return
        dirty.add(name)
        await _persist(name, data)
        dirty.discard(name)

async def safe_save(name):
    """حفظ بعد حدث تم بالفعل (مثل دفعة مكتملة): لو فشل نسجّل الخطأ ويعيد الخلفية المحاولة. يرجع True/False."""
    try:
        await save_async(name, STORES[name])
        return True
    except StorageError as e:
        logger.error("فشل حفظ %s وستتم إعادة المحاولة تلقائيًا: %s", name, e)
        return False

async def flush_dirty():
    for name in list(dirty):
        await safe_save(name)

def apply_config_defaults():
    config.setdefault("star_per_point", 1)
    config.setdefault("daily_gift", 20)
    config.setdefault("weekly_bonus", 100)
    config.setdefault("streak_bonus", 50)
    config.setdefault("referral_reward", 50)
    config.setdefault("referred_bonus", 25)
    config.setdefault("offers", [{"min":100,"discount":10},{"min":500,"discount":20},{"min":1000,"discount":30}])
    config.setdefault("bundles", [{"points":100,"stars":90},{"points":500,"stars":400},{"points":1000,"stars":700},{"points":5000,"stars":3000}])
    config.setdefault("levels", {"bronze":{"name":"🥉 برونزي","min":0,"discount":0},"silver":{"name":"🥈 فضي","min":500,"discount":5},"gold":{"name":"🥇 ذهبي","min":2000,"discount":10},"diamond":{"name":"💎 ماسي","min":5000,"discount":15}})
    config.setdefault("flash_sale", {"active": False, "discount": 0, "ends": 0})
    config.setdefault("weekly_loyalty_reward", 35)
    config.setdefault("daily_quests", [{"id":"buy","text":"اشتري منتج","reward":20},{"id":"rate","text":"قيّم منتج","reward":10},{"id":"daily","text":"خد هديتك","reward":5}])

async def init_storage():
    """تحميل كل البيانات من Supabase عند بدء التشغيل. لو فشل التحميل لا يبدأ البوت (حتى لا يكتب فوق بياناتك)."""
    global store
    _locks.clear()
    if SUPABASE_URL and SUPABASE_KEY:
        check_supabase_key(SUPABASE_KEY)
        store = SupabaseStore(SUPABASE_URL, SUPABASE_KEY)
        for name, table in TABLES.items():
            remote = await store.fetch_all(table)
            STORES[name].clear(); STORES[name].update(remote)
            snapshots[name] = {str(k): _dumps(v) for k, v in remote.items()}
        logger.info("تم تحميل البيانات من Supabase: " + ", ".join(f"{n}={len(STORES[n])}" for n in TABLES))
    else:
        if not ALLOW_LOCAL_STORAGE:
            raise RuntimeError("SUPABASE_URL و SUPABASE_KEY غير موجودين. أضفهما في GitHub Secrets "
                               "(أو اضبط ALLOW_LOCAL_STORAGE=1 للتجربة المحلية فقط).")
        store = None
        for name in TABLES:
            STORES[name].clear(); STORES[name].update(load(F(name), {}))
        logger.warning("وضع التخزين المحلي مفعّل: البيانات ستضيع إذا كان التشغيل على GitHub Actions.")
    unsettled_payments.clear(); unsettled_payments.update(load(UNSETTLED_FILE, {}))
    apply_config_defaults()
    await save_async("config", config)

async def close_storage():
    if store is not None:
        await store.aclose()

async def migrate_local_to_supabase():
    """python bot.py --migrate : ينسخ ملفات store_data/*.json القديمة إلى Supabase دون الكتابة فوق أي صف موجود."""
    if not (SUPABASE_URL and SUPABASE_KEY):
        print("❌ اضبط SUPABASE_URL و SUPABASE_KEY أولًا."); return 2
    check_supabase_key(SUPABASE_KEY)
    st = SupabaseStore(SUPABASE_URL, SUPABASE_KEY)
    try:
        for name, table in TABLES.items():
            if not F(name).is_file():
                print(f"- {name}: لا يوجد ملف محلي، تخطي"); continue
            local = load(F(name), {})
            if not isinstance(local, dict):
                print(f"- {name}: الملف ليس بالشكل المتوقع، تخطي"); continue
            remote = await st.fetch_all(table)
            rows = [{"id": str(k), "data": v} for k, v in local.items() if str(k) not in remote]
            for i in range(0, len(rows), SupabaseStore.UPSERT_BATCH):
                await st.upsert(table, rows[i:i + SupabaseStore.UPSERT_BATCH], ignore_duplicates=True)
            print(f"✅ {name}: محلي={len(local)} | موجود قبل النقل={len(remote)} | تم رفع={len(rows)}")
    except StorageError as e:
        print("❌ فشل النقل:", redact(e)); return 1
    finally:
        await st.aclose()
    print("انتهى النقل. لم يُحذف ولم يُستبدل أي صف موجود في Supabase.")
    return 0

# ---------- مدفوعات لم تُسجَّل بعد (انقطاع Supabase أثناء الدفع) ----------
def _save_unsettled_local():
    try:
        temp = UNSETTLED_FILE.with_name(UNSETTLED_FILE.name + ".tmp")
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(unsettled_payments, f, ensure_ascii=False, indent=2)
        os.replace(temp, UNSETTLED_FILE)
    except OSError:
        logger.exception("تعذر حفظ نسخة المدفوعات غير المسجلة محليًا")

async def settle_payment(uid, charge_id, amount, stars, payload):
    """يضيف نقاط الدفع مرة واحدة فقط لكل charge_id.
    يرجع True لو أُضيفت الآن و False لو كانت مضافة من قبل. يرفع StorageError لو تعذر التسجيل في القاعدة."""
    async with get_lock("settle_payment"):
        u = get_user(uid)
        if charge_id in payments or charge_id in u.get("credited_payments", []):
            return False
        now = int(time.time())
        if store is not None:
            # دالة في القاعدة تسجل الدفعة (مفتاح فريد = charge_id) وتضيف النقاط في عملية واحدة ذرية
            await store.rpc("credit_payment", {"p_charge_id": charge_id, "p_user_id": int(uid), "p_points": int(amount),
                                               "p_stars": int(stars), "p_payload": payload, "p_date": now})
        u["points"] += int(amount)
        u.setdefault("credited_payments", []).append(charge_id)
        payments[charge_id] = {"user_id": uid, "points": int(amount), "stars": int(stars), "payload": payload, "date": now}
        if store is not None:
            snapshots.setdefault("payments", {})[charge_id] = _dumps(payments[charge_id])
            dirty.add("users")          # نسخة المستخدم في الذاكرة تُرفع في أقرب حفظ/مزامنة
        else:
            await save_async("users", users)
            await save_async("payments", payments)
        return True

async def finalize_payment(payload, coupon_code, charge_id):
    if coupon_code and coupon_code in coupons:
        coupon = coupons[coupon_code]
        coupon.setdefault("charge_ids", [])
        if charge_id not in coupon["charge_ids"]:
            coupon["charge_ids"].append(charge_id)
            coupon["used"] = int(coupon.get("used", 0)) + 1
            await safe_save("coupons")
    pending_payments.pop(payload, None)
    await safe_save("pending_payments")

async def retry_unsettled(bot):
    for charge_id, rec in list(unsettled_payments.items()):
        try:
            await settle_payment(rec["user_id"], charge_id, rec["points"], rec["stars"], rec["payload"])
        except StorageError as e:
            rec["attempts"] = int(rec.get("attempts", 0)) + 1
            logger.warning("إعادة تسجيل الدفعة %s فشلت (محاولة %s): %s", charge_id, rec["attempts"], e)
            continue
        unsettled_payments.pop(charge_id, None)
        _save_unsettled_local()
        await finalize_payment(rec["payload"], rec.get("coupon", ""), charge_id)
        try:
            await bot.send_message(int(rec["user_id"]), f"✅ تمت إضافة {rec['points']} نقطة لحسابك بعد تأخر مؤقت. شكرًا لصبرك!")
        except Exception:
            logger.warning("تعذر إشعار المستخدم بإتمام الدفعة %s", charge_id)

def cleanup_pending():
    cutoff = int(time.time()) - 24 * 3600
    keep = {r.get("payload") for r in unsettled_payments.values()}
    stale = [k for k, v in pending_payments.items() if int(v.get("created_at", 0)) < cutoff and k not in keep]
    for k in stale: pending_payments.pop(k, None)
    return bool(stale)

async def background_loop(bot):
    """كل 30 ثانية: يعيد حفظ الجداول الفاشلة، ويعيد تسجيل المدفوعات المعلقة، وينظف الفواتير القديمة."""
    while True:
        await asyncio.sleep(30)
        try:
            await flush_dirty()
            if unsettled_payments: await retry_unsettled(bot)
            if cleanup_pending(): await safe_save("pending_payments")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("خطأ في المهمة الخلفية")

# ============ منطق المتجر ============
def is_admin(uid): return uid == ADMIN_ID

def get_user(uid):
    uid = str(uid)
    if uid not in users:
        users[uid] = {"points":0,"last_daily":0,"streak":0,"last_streak":0,
            "referred_by":None,"banned":False,"joined":int(time.time()),
            "purchases":[],"last_loyalty_reward":0,"credited_payments":[],"quests":{},
            "birthday":None,"lang":"ar","first_name":""}
    u = users[uid]
    if "joined" not in u: u["joined"] = int(time.time())
    defaults = {"points":0,"last_daily":0,"streak":0,"last_streak":0,"referred_by":None,
        "banned":False,"purchases":[],"last_loyalty_reward":0,"credited_payments":[],"quests":{},
        "birthday":None,"lang":"ar","first_name":""}
    for k,v in defaults.items(): u.setdefault(k,v)
    return u

def get_level(uid):
    u = get_user(uid); best = config["levels"]["bronze"]
    for lv in config["levels"].values():
        if u["points"] >= lv["min"] and lv["min"] >= best["min"]: best = lv
    return best

def get_offer(amount):
    return max([o["discount"] for o in config["offers"] if amount >= o["min"]] or [0])

def calc_stars(amount, uid=None):
    disc = get_offer(amount)
    if uid: disc += get_level(uid)["discount"]
    fs = config["flash_sale"]
    if fs["active"] and time.time() < fs["ends"]: disc += fs["discount"]
    disc = min(90, max(0, int(disc)))
    return max(1, int(amount * config["star_per_point"] * (100-disc) / 100)), disc

def avg(pid):
    r = ratings.get(pid, []); return sum(r)/len(r) if r else 0

def esc(t): return html.escape(str(t))
def today_utc(): return datetime.now(timezone.utc).strftime("%Y-%m-%d")
def check_banned(uid): return get_user(uid)["banned"]

async def safe_edit(msg, text, kb=None, parse_mode=None):
    try: await msg.edit_text(text, reply_markup=kb, parse_mode=parse_mode)
    except BadRequest:
        try: await msg.edit_caption(caption=text, reply_markup=kb, parse_mode=parse_mode)
        except BadRequest: pass

def short_name(name, price):
    txt = f"{name} - {price}"
    return txt[:64] if len(txt) > 64 else txt

def _retry_secs(e):
    ra = getattr(e, "retry_after", 1)
    return (ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1

def main_kb(uid):
    u = get_user(uid); lvl = get_level(uid)
    b = [
        [InlineKeyboardButton(f"💰 نقاطي: {u['points']} ({lvl['name']})", callback_data="my_points", style="success")],
        [InlineKeyboardButton("🛍️ المتجر", callback_data="shop", style="primary"),
         InlineKeyboardButton("🎁 هدية", callback_data="daily", style="success")],
        [InlineKeyboardButton("🎁 مكافأة أسبوعية", callback_data="loyalty_reward", style="success"),
         InlineKeyboardButton("🎯 مهامي", callback_data="quests", style="primary")],
        [InlineKeyboardButton("🏆 متصدرين", callback_data="leaderboard", style="primary"),
         InlineKeyboardButton("🎁 عروض", callback_data="show_offers", style="primary")],
        [InlineKeyboardButton("⭐ اشتري نقاط", callback_data="buy_points", style="success"),
         InlineKeyboardButton("📜 مشترياتي", callback_data="my_purchases", style="primary")],
        [InlineKeyboardButton("👥 إحالة", callback_data="referral", style="primary"),
         InlineKeyboardButton("🎂 عيد ميلادي", callback_data="birthday", style="primary")],
        [InlineKeyboardButton("🔍 بحث", callback_data="search", style="primary"),
         InlineKeyboardButton("📞 دعم", callback_data="support", style="primary")],
    ]
    if is_admin(uid):
        b.append([InlineKeyboardButton("🔧 لوحة المدير", callback_data="admin_panel", style="danger")])
    return InlineKeyboardMarkup(b)

BUY_PICK, BUY_AMOUNT, BUY_COUPON, BUY_CONFIRM = 100, 101, 102, 103
ADD_NAME, ADD_PRICE, ADD_DESC, ADD_CATEGORY, ADD_FILE = 200, 201, 202, 203, 204
BROADCAST_MSG = 300
SUPPORT_MSG = 400
ADMIN_REPLY = 500
BIRTHDAY_INPUT = 600
SEARCH_INPUT = 700
COUPON_NAME, COUPON_DISC, COUPON_USES = 800, 801, 802
BAN_INPUT, UNBAN_INPUT = 900, 901
AI_CHAT = 1000

# ================== المستخدم ==================
async def start(update, context):
    uid = update.effective_user.id
    is_new = str(uid) not in users          # الإحالة تُحتسب للمستخدم الجديد فقط (منع تبادل المكافآت بين حسابات قديمة)
    u = get_user(uid)
    if u["banned"]:
        await update.message.reply_text("🚫 انت محظور من استخدام البوت")
        return

    u["first_name"] = update.effective_user.first_name or "مستخدم"
    await save_async("users", users)

    args = context.args
    if args and args[0].startswith("ref_"):
        ref_id = args[0][4:]
        if is_new and ref_id != str(uid) and ref_id in users:
            uu = get_user(uid)
            if not uu["referred_by"]:
                uu["referred_by"] = ref_id
                ru = get_user(ref_id); ru["points"] += config["referral_reward"]
                uu["points"] += config["referred_bonus"]
                await save_async("users", users)
                try: await context.bot.send_message(int(ref_id), f"🎉 حد دخل من لينكك! +{config['referral_reward']}")
                except Exception: pass
    u = get_user(uid)
    txt = (f"👋 أهلاً {esc(u.get('first_name',''))}!\n💰 نقاطك: {u['points']}\n"
           f"🏅 مستواك: {get_level(uid)['name']}\n🔥 streak: {u['streak']} يوم")
    await update.message.reply_text(txt, reply_markup=main_kb(uid), parse_mode="HTML")

async def admin_cmd(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ أنت غير مصرح لك باستخدام هذا الأمر")
        return
    await admin_panel_q(update, context, from_cmd=True)

async def back_main_q(update, context):
    q = update.callback_query; await q.answer()
    context.user_data.clear()
    u = get_user(q.from_user.id)
    txt = (f"👋 القائمة الرئيسية\n💰 نقاطك: {u['points']}\n"
           f"🏅 مستواك: {get_level(q.from_user.id)['name']}\n🔥 streak: {u['streak']}")
    await safe_edit(q.message, txt, main_kb(q.from_user.id))
    return ConversationHandler.END

async def my_points_q(update, context):
    q = update.callback_query; await q.answer()
    u = get_user(q.from_user.id); lvl = get_level(q.from_user.id)
    txt = (f"💰 رصيدك: {u['points']}\n🏅 مستواك: {lvl['name']} (خصم {lvl['discount']}%)\n"
           f"🔥 streak: {u['streak']} يوم")
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def show_offers_q(update, context):
    q = update.callback_query; await q.answer()
    txt = "🎁 العروض:\n\n"
    for o in config["offers"]: txt += f"• {o['min']}+ = خصم {o['discount']}%\n"
    fs = config["flash_sale"]
    if fs["active"] and time.time() < fs["ends"]:
        txt += f"\n⚡ flash sale! خصم {fs['discount']}% إضافي\n"
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def daily_q(update, context):
    q = update.callback_query
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return
    await q.answer()
    u = get_user(q.from_user.id); now = int(time.time())
    if now - u["last_daily"] < 86400:
        left = 86400 - (now - u["last_daily"])
        await safe_edit(q.message, f"⏳ ارجع بعد {left//3600}س {(left%3600)//60}د", main_kb(q.from_user.id)); return
    u["streak"] = u["streak"]+1 if (now - u["last_streak"] < 172800 and u["last_streak"]) else 1
    u["last_streak"] = now; u["last_daily"] = now
    bonus = config["weekly_bonus"] if u["streak"] % 7 == 0 else 0
    bonus += config["streak_bonus"] * (u["streak"] // 30)
    u["points"] += config["daily_gift"] + bonus
    await save_async("users", users)
    r = await quest_bonus(q.from_user.id, "daily")
    txt = f"🎁 +{config['daily_gift']}\n🔥 streak: {u['streak']} يوم"
    if bonus: txt += f"\n🎉 بونص +{bonus}!"
    if r: txt += f"\n🎯 +{r} مهمة"
    txt += f"\n💰 رصيدك: {u['points']}"
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def loyalty_reward_q(update, context):
    q = update.callback_query
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return
    await q.answer()
    u = get_user(q.from_user.id)
    now = int(time.time())
    cooldown = 7 * 86400
    left = cooldown - (now - int(u.get("last_loyalty_reward", 0)))
    if left > 0:
        days, rem = divmod(left, 86400)
        hours = rem // 3600
        await safe_edit(q.message, f"⏳ المكافأة الأسبوعية متاحة بعد {days} يوم و{hours} ساعة", main_kb(q.from_user.id))
        return
    reward = int(config.get("weekly_loyalty_reward", 35))
    u["points"] += reward
    u["last_loyalty_reward"] = now
    await save_async("users", users)
    await safe_edit(q.message, f"🎉 استلمت مكافأتك الأسبوعية المضمونة: +{reward} نقطة\n💰 رصيدك: {u['points']}", main_kb(q.from_user.id))

async def leaderboard_q(update, context):
    q = update.callback_query; await q.answer()
    top = sorted(users.items(), key=lambda x: x[1].get("points",0), reverse=True)[:10]
    txt = "🏆 أفضل 10:\n\n"; medals = ["🥇","🥈","🥉"]+["▪️"]*7
    for i,(uid,u) in enumerate(top):
        name = u.get("first_name") or f"مستخدم {uid[:4]}"
        txt += f"{medals[i]} {esc(name)} — {u.get('points',0)}\n"
    await safe_edit(q.message, txt, main_kb(q.from_user.id), parse_mode="HTML")

async def quests_q(update, context):
    q = update.callback_query; await q.answer()
    uid = str(q.from_user.id); u = get_user(uid)
    today_q = u.setdefault("quests", {}).setdefault(today_utc(), {})
    txt = "🎯 مهام النهاردة:\n\n"
    for quest in config["daily_quests"]:
        done = today_q.get(quest["id"], False)
        txt += f"{'✅' if done else '⬜'} {quest['text']} (+{quest['reward']})\n"
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def complete_quest(uid, qid):
    uid = str(uid); u = get_user(uid)
    tq = u.setdefault("quests", {}).setdefault(today_utc(), {})
    if tq.get(qid): return 0
    for quest in config["daily_quests"]:
        if quest["id"] == qid:
            tq[qid] = True; u["points"] += quest["reward"]
            await save_async("users", users); return quest["reward"]
    return 0

async def quest_bonus(uid, qid):
    """مكافأة المهمة تأتي بعد عملية أساسية نجحت؛ فشل حفظها لا يجب أن يُفشل العملية الأساسية (تُعاد محاولة الحفظ تلقائيًا)."""
    try:
        return await complete_quest(uid, qid)
    except StorageError as e:
        logger.error("تعذر حفظ مكافأة المهمة %s وستتم إعادة المحاولة: %s", qid, e)
        return 0

async def referral_q(update, context):
    q = update.callback_query; await q.answer()
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{q.from_user.id}"
    txt = (f"👥 لينك الإحالة:\n{link}\n\n"
           f"🎁 كل صاحب يجي = +{config['referral_reward']} ليك، +{config['referred_bonus']} ليه")
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def my_purchases_q(update, context):
    q = update.callback_query; await q.answer()
    uid = str(q.from_user.id)
    plist = purchases.get(uid, [])
    if not plist:
        await safe_edit(q.message, "📜 مفيش مشتريات", main_kb(q.from_user.id)); return
    txt = "📜 آخر مشترياتك:\n\n"
    for p in plist[-10:]:
        d = datetime.fromtimestamp(p["date"]).strftime("%Y-%m-%d")
        txt += f"• #{esc(p.get('order_id', '—'))} | {esc(p['name'])} - {p['price']} نقطة | {d} | {esc(p.get('status', 'مكتمل'))}\n"
    await safe_edit(q.message, txt, main_kb(q.from_user.id), parse_mode="HTML")

async def birthday_q(update, context):
    q = update.callback_query
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return ConversationHandler.END
    await q.answer()
    u = get_user(q.from_user.id)
    if u["birthday"]:
        await safe_edit(q.message, f"🎂 عيد ميلادك: {u['birthday']}", main_kb(q.from_user.id))
        return ConversationHandler.END
    await q.message.reply_text(
        "🎂 اكتب تاريخ ميلادك بصيغة يوم-شهر.\n"
        "مثال: 29-07 يعني 29 يوليو.\n"
        "يمكنك أيضًا كتابة 29/07."
    )
    return BIRTHDAY_INPUT

async def birthday_recv(update, context):
    raw = (update.message.text or "").strip().replace("/", "-").replace(".", "-")
    try:
        parts = [x.strip() for x in raw.split("-")]
        if len(parts) != 2 or not all(re.fullmatch(r"\d{1,2}", x) for x in parts):
            raise ValueError("format")
        first, second = map(int, parts)

        # الصيغة الأساسية يوم-شهر. نقبل شهر-يوم فقط إذا كانت واضحة بلا التباس:
        # مثال 7-29 تعني 29 يوليو، لأن 29 لا يمكن أن يكون شهرًا.
        if second > 12 and 1 <= first <= 12:
            month, day = first, second
        else:
            day, month = first, second

        # سنة كبيسة مرجعية لقبول 29 فبراير والتحقق من الأيام الفعلية.
        datetime.strptime(f"2000-{month:02d}-{day:02d}", "%Y-%m-%d")
    except (ValueError, TypeError):
        await update.message.reply_text(
            "⚠️ التاريخ غير صحيح. اكتب يوم-شهر، مثال 29-07.\n"
            "لو كتبت 7-29 هيتفهم تلقائيًا على إنه 29 يوليو. "
            "يمكنك كتابة 29-02 للسنة الكبيسة."
        )
        return BIRTHDAY_INPUT
    u = get_user(update.effective_user.id)
    u["birthday"] = f"{day:02d}-{month:02d}"
    await save_async("users", users)
    await update.message.reply_text(
        f"✅ اتسجل تاريخ ميلادك: {u['birthday']} 🎂",
        reply_markup=main_kb(update.effective_user.id)
    )
    return ConversationHandler.END

async def search_start(update, context):
    q = update.callback_query; await q.answer()
    await q.message.reply_text("🔍 اكتب اسم المنتج:")
    return SEARCH_INPUT

async def search_recv(update, context):
    term = update.message.text.strip().lower()
    results = [(pid,p) for pid,p in products.items() if term in p["name"].lower()]
    if not results:
        await update.message.reply_text("❌ مفيش نتايج", reply_markup=main_kb(update.effective_user.id))
        return ConversationHandler.END
    kb = [[InlineKeyboardButton(short_name(p['name'], p['points_price']), callback_data=f"view_{pid}", style="primary")] for pid,p in results]
    await update.message.reply_text("نتايج:", reply_markup=InlineKeyboardMarkup(kb))
    return ConversationHandler.END

# ================== المتجر ==================
async def shop_q(update, context):
    q = update.callback_query; await q.answer()
    if not products:
        await safe_edit(q.message, "⚠️ المتجر فاضي", main_kb(q.from_user.id)); return
    kb = [[InlineKeyboardButton(short_name(p['name'], p['points_price']), callback_data=f"view_{pid}", style="primary")] for pid,p in products.items()]
    kb.append([InlineKeyboardButton("🔙 رجوع", callback_data="back_main", style="danger")])
    await safe_edit(q.message, "🛍️ اختر:", InlineKeyboardMarkup(kb))

async def view_q(update, context):
    q = update.callback_query; await q.answer()
    pid = q.data[5:]
    if pid not in products: return
    p = products[pid]; a = avg(pid)
    stars = "★"*int(round(a)) + "☆"*(5-int(round(a)))
    txt = f"<b>{esc(p['name'])}</b>\n{esc(str(p.get('desc', ''))[:2500])}\n\n💰 {p['points_price']} نقطة\n⭐ {stars} ({a:.1f}/5)"
    kb = [[InlineKeyboardButton(f"✅ اشتري بـ {p['points_price']}", callback_data=f"buy_{pid}", style="success")],
          [InlineKeyboardButton("⭐ قيّم", callback_data=f"rate_menu_{pid}", style="primary")],
          [InlineKeyboardButton("🔙 رجوع", callback_data="shop", style="danger")]]
    markup = InlineKeyboardMarkup(kb)

    try:
        if p.get("photo"):
            if len(txt) <= 1000:        # حد تيليجرام للتعليق 1024 حرفًا؛ الوصف الطويل كان يفشل بصمت
                await q.message.reply_photo(p["photo"], caption=txt, parse_mode="HTML", reply_markup=markup)
            else:
                await q.message.reply_photo(p["photo"])
                await q.message.reply_text(txt, parse_mode="HTML", reply_markup=markup)
        else:
            await q.message.reply_text(txt, parse_mode="HTML", reply_markup=markup)
        try: await q.message.delete()
        except BadRequest: pass
    except Exception as e:
        logger.error(f"view_q error: {e}")

async def buy_tool_q(update, context):
    q = update.callback_query
    pid = q.data[4:]
    if pid not in products:
        await q.answer("المنتج غير موجود", show_alert=True); return
    uid = str(q.from_user.id)
    p = products[pid]
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return
    price = int(p.get("points_price", 0))
    if price <= 0:
        await q.answer("⚠️ سعر المنتج غير مضبوط", show_alert=True); return

    await q.answer("⏳ جاري تجهيز طلبك...")
    # Serialize purchases per customer to prevent double-spending.
    async with get_lock(f"purchase_{uid}"):
        u = get_user(uid)
        if u["points"] < price:
            await q.message.reply_text(f"❌ نقاطك مش كافية! معاك {u['points']}")
            return
        # Deliver first. If Telegram fails, the balance stays unchanged.
        try:
            if p.get("file"):
                await context.bot.send_document(q.from_user.id, p["file"], caption=f"📦 {p['name']}")
            elif p.get("video"):
                await context.bot.send_video(q.from_user.id, p["video"], caption=f"📦 {p['name']}")
            elif p.get("photo"):
                await context.bot.send_photo(q.from_user.id, p["photo"], caption=f"📦 {p['name']}")
        except Exception:
            logger.exception("Product delivery failed")
            await q.message.reply_text("❌ مقدرناش نبعت المنتج، ولم يتم خصم أي نقاط. حاول تاني أو تواصل مع الدعم.")
            return

        u["points"] -= price
        order_id = uuid.uuid4().hex[:10].upper()
        purchases.setdefault(uid, []).append({
            "order_id": order_id, "pid": pid, "name": p["name"],
            "price": price, "date": int(time.time()), "status": "مكتمل"
        })
        saved_users = await safe_save("users")
        saved_purchases = await safe_save("purchases")

    if not (saved_users and saved_purchases):
        await q.message.reply_text(f"⚠️ تم تسليم المنتج وخصم النقاط، لكن تسجيل الطلب #{order_id} تأخر بسبب مشكلة مؤقتة. "
                                   "هتتم إعادة الحفظ تلقائيًا ولا داعي لتكرار الشراء.")
        try: await context.bot.send_message(ADMIN_ID, f"⚠️ تعذر حفظ طلب #{order_id} للمستخدم {uid} (تتم إعادة المحاولة تلقائيًا).")
        except Exception: pass
    reward = await quest_bonus(q.from_user.id, "buy")
    txt = f"✅ تم الطلب بنجاح!\n🧾 رقم الطلب: #{order_id}\n📦 {esc(p['name'])}\n💰 رصيدك: {u['points']}"
    if reward:
        txt += f"\n🎯 مكافأة المهمة: +{reward} نقطة"
    await safe_edit(q.message, txt, main_kb(q.from_user.id), parse_mode="HTML")

async def rate_menu_q(update, context):
    q = update.callback_query; await q.answer()
    pid = q.data[10:]
    kb = [[InlineKeyboardButton(f"{i}★", callback_data=f"rate_{pid}_{i}", style="primary") for i in range(1,6)],
          [InlineKeyboardButton("🔙 رجوع", callback_data=f"view_{pid}", style="danger")]]
    await safe_edit(q.message, "قيّم:", InlineKeyboardMarkup(kb))

async def rate_q(update, context):
    q = update.callback_query
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return
    parts = q.data.split("_")
    if len(parts) != 3:
        await q.answer(); return
    _, pid, s = parts
    if pid not in products:
        await q.answer(); return
    try: score = int(s)
    except ValueError:
        await q.answer(); return
    if not 1 <= score <= 5:
        await q.answer(); return
    voters = ratings.setdefault(f"__v_{pid}", [])
    if q.from_user.id in voters:
        await q.answer("⚠️ قيّمت قبل كده!", show_alert=True); return
    await q.answer()
    voters.append(q.from_user.id)
    ratings.setdefault(pid, []).append(score)
    await save_async("ratings", ratings)
    r = await quest_bonus(q.from_user.id, "rate")
    txt = f"⭐ شكراً! {score} نجوم" + (f"\n🎯 +{r} مهمة" if r else "")
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

# ================== شراء نقاط ==================
async def buy_points_start(update, context):
    q = update.callback_query
    if check_banned(q.from_user.id):
        await q.answer("🚫 انت محظور", show_alert=True); return ConversationHandler.END
    await q.answer()
    txt = "⭐ اشتري نقاط\n\n📦 باقات جاهزة:\n"
    for b in config["bundles"]: txt += f"• {b['points']} نقطة = {b['stars']} ⭐\n"
    kb = [[InlineKeyboardButton(f"{b['points']} نقطة - {b['stars']}⭐", callback_data=f"bundle_{i}", style="success")] for i,b in enumerate(config["bundles"])]
    kb.append([InlineKeyboardButton("✍️ مبلغ مخصص", callback_data="custom_amount", style="primary")])
    kb.append([InlineKeyboardButton("🔙 رجوع", callback_data="back_main", style="danger")])
    await safe_edit(q.message, txt, InlineKeyboardMarkup(kb))
    return BUY_PICK

async def bundle_selected(update, context):
    q = update.callback_query; await q.answer()
    try:
        idx = int(q.data.split("_")[1])
        b = config["bundles"][idx]
        context.user_data["buy_amount"] = b["points"]
        context.user_data["buy_stars"] = b["stars"]
    except (ValueError, IndexError, KeyError):
        await buy_points_start(update, context)
        return BUY_PICK

    await safe_edit(q.message,
        f"📦 {b['points']} نقطة\n⭐ السعر: {b['stars']}\n\n"
        f"اكتب كوبون خصم أو دوس تخطي",
        InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ تخطي", callback_data="skip_coupon", style="danger")]]))
    return BUY_COUPON

async def custom_amount_q(update, context):
    q = update.callback_query; await q.answer()
    await safe_edit(q.message, "✍️ اكتب عدد النقاط:")
    return BUY_AMOUNT

async def buy_amount_recv(update, context):
    try:
        amount = int(update.message.text.strip())
        if amount <= 0 or amount > 100000: raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ اكتب رقم 1-100000"); return BUY_AMOUNT
    context.user_data["buy_amount"] = amount
    stars, disc = calc_stars(amount, update.effective_user.id)
    context.user_data["buy_stars"] = stars
    await update.message.reply_text(
        f"🧾 {amount} نقطة\n🎁 خصم: {disc}%\n⭐ السعر: {stars}\n\nاكتب كوبون أو دوس تخطي",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⏭️ تخطي", callback_data="skip_coupon", style="danger")]]))
    return BUY_COUPON

async def coupon_recv(update, context):
    code = update.message.text.strip().upper()
    context.user_data.pop("coupon", None)
    amount = context.user_data.get("buy_amount")
    base_stars = context.user_data.get("buy_stars")
    if not amount or not base_stars:
        await update.message.reply_text("⚠️ انتهت الجلسة. ابدأ من الأول.", reply_markup=main_kb(update.effective_user.id))
        return ConversationHandler.END

    if code in coupons and int(coupons[code].get("used", 0)) < int(coupons[code].get("uses", 0)) and 0 < int(coupons[code].get("discount", 0)) < 100:
        disc = coupons[code]["discount"]
        context.user_data["coupon"] = code
        stars = max(1, int(base_stars * (100-disc) / 100))   # السعر المعروض = السعر الفعلي (حد أدنى 1)
        context.user_data["buy_stars"] = stars
        await update.message.reply_text(f"✅ كوبون {disc}%!\n⭐ السعر الجديد: {stars}")
    else:
        await update.message.reply_text("❌ كوبون غلط")

    amount = context.user_data["buy_amount"]; stars = context.user_data["buy_stars"]
    kb = [[InlineKeyboardButton(f"✅ ادفع {stars}⭐", callback_data="confirm_buy", style="success")],
          [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_buy", style="danger")]]
    await update.message.reply_text(f"🧾 {amount} نقطة\n⭐ السعر النهائي: {stars}",
        reply_markup=InlineKeyboardMarkup(kb))
    return BUY_CONFIRM

async def skip_coupon_q(update, context):
    q = update.callback_query; await q.answer()
    amount = context.user_data.get("buy_amount"); stars = context.user_data.get("buy_stars")
    if not amount:
        await safe_edit(q.message, "⚠️ ابدأ من الأول", main_kb(q.from_user.id))
        return ConversationHandler.END
    kb = [[InlineKeyboardButton(f"✅ ادفع {stars}⭐", callback_data="confirm_buy", style="success")],
          [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_buy", style="danger")]]
    await safe_edit(q.message, f"🧾 {amount} نقطة\n⭐ السعر النهائي: {stars}", InlineKeyboardMarkup(kb))
    return BUY_CONFIRM

async def confirm_buy_q(update, context):
    q = update.callback_query; await q.answer()
    amount = context.user_data.get("buy_amount"); stars = context.user_data.get("buy_stars")
    if not amount:
        await safe_edit(q.message, "⚠️ ابدأ من الأول", main_kb(q.from_user.id))
        return ConversationHandler.END
    coupon_code = context.user_data.get("coupon", "")
    payload = f"pts_{uuid.uuid4().hex}"
    pending_payments[payload] = {
        "user_id": q.from_user.id, "points": int(amount), "stars": int(stars),
        "coupon": coupon_code, "created_at": int(time.time())
    }
    try:
        await save_async("pending_payments", pending_payments)
    except StorageError:
        pending_payments.pop(payload, None)      # لا نرسل فاتورة لا نستطيع تسجيلها
        raise
    try:
        await q.message.reply_invoice(title=f"{amount} نقطة", description=f"شراء {amount} نقطة",
            payload=payload, provider_token="", currency="XTR",
            prices=[LabeledPrice(f"{amount} نقطة", stars)])
    except Exception:
        pending_payments.pop(payload, None)
        await safe_save("pending_payments")
        raise
    context.user_data.clear()
    return ConversationHandler.END

async def cancel_buy_q(update, context):
    q = update.callback_query; await q.answer()
    context.user_data.clear()
    await safe_edit(q.message, "❌ اتلغى", main_kb(q.from_user.id))
    return ConversationHandler.END

async def precheckout(update, context):
    pcq = update.pre_checkout_query
    pending = pending_payments.get(pcq.invoice_payload)
    if not pending or int(pending.get("user_id", 0)) != pcq.from_user.id:
        await pcq.answer(ok=False, error_message="بيانات الفاتورة غير صحيحة. ابدأ عملية شراء جديدة.")
        return
    if int(time.time()) - int(pending.get("created_at", 0)) > 3600:
        await pcq.answer(ok=False, error_message="انتهت صلاحية الفاتورة. ابدأ عملية شراء جديدة.")
        return
    if check_banned(pcq.from_user.id):
        await pcq.answer(ok=False, error_message="🚫 أنت محظور من الدفع.")
        return
    if pcq.currency != "XTR" or int(pcq.total_amount) != int(pending.get("stars", -1)):
        await pcq.answer(ok=False, error_message="قيمة الفاتورة غير مطابقة.")
        return
    code = pending.get("coupon", "")
    if code:
        c = coupons.get(code)
        reserved = sum(1 for item in pending_payments.values()
                       if item.get("coupon") == code and int(time.time()) - int(item.get("created_at", 0)) <= 3600)
        if not c or int(c.get("used", 0)) + reserved > int(c.get("uses", 0)):
            await pcq.answer(ok=False, error_message="الكوبون لم يعد متاحًا. ابدأ عملية شراء جديدة.")
            return
    await pcq.answer(ok=True)

async def success_pay(update, context):
    pay = update.message.successful_payment
    uid = update.effective_user.id
    charge_id = pay.telegram_payment_charge_id
    u = get_user(uid)

    # Telegram may retry an update. Never credit the same charge twice.
    if charge_id in payments or charge_id in u.get("credited_payments", []):
        pending_payments.pop(pay.invoice_payload, None)
        await safe_save("pending_payments")
        return
    if charge_id in unsettled_payments:
        return          # قيد إعادة التسجيل التلقائي

    pending = pending_payments.get(pay.invoice_payload)
    if not pending or int(pending.get("user_id", 0)) != uid:
        await update.message.reply_text("⚠️ لم نتمكن من مطابقة عملية الدفع بطلبك. احتفظ بإيصال الدفع وتواصل مع الدعم.")
        return
    if pay.currency != "XTR" or int(pay.total_amount) != int(pending.get("stars", -1)):
        await update.message.reply_text("⚠️ بيانات الدفع غير مطابقة. احتفظ بإيصال الدفع وتواصل مع الدعم.")
        return

    amount = int(pending["points"])
    coupon_code = pending.get("coupon", "")
    try:
        await settle_payment(uid, charge_id, amount, int(pay.total_amount), pay.invoice_payload)
    except StorageError as e:
        # الدفع تم فعلًا في تيليجرام: لا نضيع النقاط. نحفظ الدفعة وتُعاد محاولة تسجيلها تلقائيًا كل 30 ثانية.
        unsettled_payments[charge_id] = {"user_id": uid, "points": amount, "stars": int(pay.total_amount),
                                         "payload": pay.invoice_payload, "coupon": coupon_code,
                                         "created_at": int(time.time()), "attempts": 1}
        _save_unsettled_local()
        logger.error("تعذر تسجيل الدفعة %s الآن وستتم إعادة المحاولة: %s", charge_id, e)
        await update.message.reply_text("✅ استلمنا دفعتك، لكن تسجيل النقاط تأخر بسبب مشكلة مؤقتة. "
                                        "هتتضاف نقاطك تلقائيًا خلال دقائق وهنبلغك. "
                                        f"احتفظ برقم العملية: {charge_id}")
        try:
            await context.bot.send_message(ADMIN_ID, f"⚠️ دفعة معلّقة بانتظار التسجيل\nالمستخدم: {uid}\n"
                                           f"النقاط: {amount}\nرقم العملية: {charge_id}\n(تتم إعادة المحاولة تلقائيًا)")
        except Exception: pass
        return

    await finalize_payment(pay.invoice_payload, coupon_code, charge_id)
    await update.message.reply_text(
        f"✅ تم الدفع بنجاح!\n+{amount} نقطة\n💰 رصيدك: {u['points']}",
        reply_markup=main_kb(uid)
    )

# ================== دعم ==================
async def support_start(update, context):
    q = update.callback_query; await q.answer()
    await safe_edit(q.message, "📞 اكتب رسالتك للدعم (نص، صورة، فيديو، أو ملف):")
    return SUPPORT_MSG

async def support_recv(update, context):
    uid = update.effective_user.id
    tid = uuid.uuid4().hex[:6].upper()
    msg = update.message
    text = msg.text or msg.caption or "📸 مرفق"

    tickets[tid] = {"uid": uid, "msg": text, "date": int(time.time()), "replied": False}
    await save_async("tickets", tickets)

    await update.message.reply_text("✅ وصلت! هنرد عليك قريب", reply_markup=main_kb(uid))
    try:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("💬 رد", callback_data=f"reply_ticket_{tid}", style="primary")]])
        caption = f"📩 تذكرة #{tid}\nمن: {uid}\n\n{text}"
        if msg.photo:
            await context.bot.send_photo(ADMIN_ID, msg.photo[-1].file_id, caption=caption[:1000], reply_markup=kb)
        elif msg.video:
            await context.bot.send_video(ADMIN_ID, msg.video.file_id, caption=caption[:1000], reply_markup=kb)
        elif msg.document:
            await context.bot.send_document(ADMIN_ID, msg.document.file_id, caption=caption[:1000], reply_markup=kb)
        else:
            await context.bot.send_message(ADMIN_ID, caption[:4000], reply_markup=kb)
    except Exception:
        logger.exception("تعذر إرسال إشعار التذكرة %s للمدير", tid)
    return ConversationHandler.END

# ================== الأدمن ==================
async def admin_panel_q(update, context, from_cmd=False, skip_answer=False):
    q = update.callback_query
    if not from_cmd and not skip_answer: await q.answer()
    if not is_admin(update.effective_user.id): return
    kb = [
        [InlineKeyboardButton("🛒 إضافة منتج", callback_data="add_product", style="success"),
         InlineKeyboardButton("❌ حذف", callback_data="del_product", style="danger")],
        [InlineKeyboardButton("📢 بث", callback_data="broadcast", style="primary"),
         InlineKeyboardButton("🎟️ كوبون", callback_data="add_coupon", style="primary")],
        [InlineKeyboardButton("⚡ flash sale", callback_data="flash_sale", style="primary")],
        [InlineKeyboardButton("📊 إحصائيات", callback_data="stats", style="primary"),
         InlineKeyboardButton("📥 تصدير CSV", callback_data="export_csv", style="primary")],
        [InlineKeyboardButton("📩 التذاكر", callback_data="tickets_list", style="primary"),
         InlineKeyboardButton("🚫 حظر", callback_data="ban_user", style="danger"),
         InlineKeyboardButton("✅ فك حظر", callback_data="unban_user", style="success")],
        [InlineKeyboardButton("📋 المنتجات", callback_data="list_products", style="primary")],
        [InlineKeyboardButton("🤖 الموظف الذكي", callback_data="ai_manager", style="success")],
        [InlineKeyboardButton("🔙 رجوع", callback_data="back_main", style="danger")],
    ]
    txt = (f"🔧 لوحة المدير\n👥 مستخدمين: {len(users)}\n"
           f"💰 سعر النقطة: {config['star_per_point']}⭐\n🎁 هدية: {config['daily_gift']}")
    if from_cmd:
        await update.message.reply_text(txt, reply_markup=InlineKeyboardMarkup(kb))
    else:
        await safe_edit(q.message, txt, InlineKeyboardMarkup(kb))

async def admin_panel_open_q(update, context):
    await admin_panel_q(update, context, from_cmd=False)

async def add_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    context.user_data.clear()
    await q.message.reply_text("🖊️ اسم المنتج:")
    return ADD_NAME

async def add_name(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    context.user_data["n"] = update.message.text.strip()
    await update.message.reply_text("💰 السعر (نقاط):"); return ADD_PRICE

async def add_price(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    try:
        pr = int(update.message.text.strip())
        if pr <= 0: raise ValueError
        context.user_data["pr"] = pr
    except ValueError:
        await update.message.reply_text("⚠️ رقم موجب"); return ADD_PRICE
    await update.message.reply_text("📝 الوصف:"); return ADD_DESC

async def add_desc(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    context.user_data["d"] = update.message.text.strip()
    await update.message.reply_text("🏷️ التصنيف (أو skip):"); return ADD_CATEGORY

async def add_category(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    txt = update.message.text.strip()
    context.user_data["cat"] = None if txt.lower() == "skip" else txt
    await update.message.reply_text("📎 ابعت ملف (document)، صورة، فيديو، أو skip:"); return ADD_FILE

async def send_with_retry(make_call, tries=3):
    """يرسل مع احترام RetryAfter (الرسالة لا تضيع عند الضغط)، ويرجع True/False."""
    for _ in range(tries):
        try:
            await make_call()
            return True
        except RetryAfter as e:
            await asyncio.sleep(_retry_secs(e))
        except Exception:
            return False
    return False

async def notify_new_product(bot, admin_chat_id, product):
    """إشعار المستخدمين بمنتج جديد في مهمة خلفية حتى لا يتجمد البوت أثناء الإرسال."""
    sent = 0
    notice = f"🆕 منتج جديد في المتجر!\n📦 {product['name']}\n💰 السعر: {product['points_price']} نقطة\n\nافتح المتجر وشوف التفاصيل."
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🛍️ افتح المتجر", callback_data="shop", style="primary")]])
    for uid, user_data in list(users.items()):
        if user_data.get("banned"):
            continue
        if await send_with_retry(lambda: bot.send_message(int(uid), notice, reply_markup=kb)):
            sent += 1
            if sent % 25 == 0:
                await asyncio.sleep(1)
    await bot.send_message(admin_chat_id, f"✅ تم إرسال الإشعار إلى {sent} مستخدم.")

async def add_file(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    photo = update.message.photo[-1].file_id if update.message.photo else None
    doc = update.message.document.file_id if update.message.document else None
    video = update.message.video.file_id if update.message.video else None
    txt = (update.message.text or "").strip().lower()
    if not photo and not doc and not video and txt != "skip":
        await update.message.reply_text("⚠️ ملف، صورة، فيديو، أو skip"); return ADD_FILE
    pid = str(max([int(k) for k in products] + [0]) + 1)
    products[pid] = {"name": context.user_data["n"], "points_price": context.user_data["pr"],
        "desc": context.user_data["d"], "photo": photo, "file": doc, "video": video, "category": context.user_data.get("cat")}
    try:
        await save_async("products", products)
    except StorageError:
        products.pop(pid, None)       # لا نعلن منتجًا لم يُحفظ
        raise
    await update.message.reply_text(f"✅ المنتج اتضاف بنجاح!\n🆔 ID: {pid}\n📢 جاري إرسال إشعار للمستخدمين... ")
    context.application.create_task(
        notify_new_product(context.bot, update.effective_chat.id, products[pid]), update=update)
    context.user_data.clear(); return ConversationHandler.END

async def del_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    if not products:
        await safe_edit(q.message, "⚠️ فاضي"); return
    kb = [[InlineKeyboardButton(short_name(p['name'], '❌'), callback_data=f"del_{pid}", style="danger")] for pid,p in products.items()]
    kb.append([InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")])
    await safe_edit(q.message, "اختر:", InlineKeyboardMarkup(kb))

async def del_confirm(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    pid = q.data[4:]
    if pid in products:
        del products[pid]
        await save_async("products", products)
        # تنظيف تقييمات المنتج المحذوف حتى لا يرثها منتج جديد يأخذ نفس الرقم
        if pid in ratings or f"__v_{pid}" in ratings:
            ratings.pop(pid, None); ratings.pop(f"__v_{pid}", None)
            await save_async("ratings", ratings)
    await safe_edit(q.message, "✅ اتحذف", InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")]]))

async def list_q(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    if not products:
        await safe_edit(q.message, "فاضي", InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")]])); return
    txt = "📋 المنتجات:\n" + "\n".join(f"• {p['name']} — {p['points_price']}" for p in products.values())
    await safe_edit(q.message, txt, InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")]]))

async def broadcast_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    await safe_edit(q.message, f"📢 ابعت الرسالة ({len(users)} مستخدم):")
    return BROADCAST_MSG

async def run_broadcast(bot, msg, status):
    text = msg.text or msg.caption or ""
    sent, failed = 0, 0
    for uid in list(users.keys()):
        if users[uid].get("banned"): continue
        if msg.photo: call = lambda: bot.send_photo(int(uid), msg.photo[-1].file_id, caption=text or None)
        elif msg.video: call = lambda: bot.send_video(int(uid), msg.video.file_id, caption=text or None)
        elif msg.document: call = lambda: bot.send_document(int(uid), msg.document.file_id, caption=text or None)
        else: call = lambda: bot.send_message(int(uid), text)
        if await send_with_retry(call, tries=5): sent += 1
        else: failed += 1
        if sent > 0 and sent % 25 == 0: await asyncio.sleep(1)
    await status.edit_text(f"✅ {sent} وصلت\n❌ {failed} فشلت")

async def broadcast_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    msg = update.message
    status = await msg.reply_text("⏳ جاري...")
    # يعمل في الخلفية: البث الطويل كان يجمّد كل ردود البوت حتى ينتهي
    context.application.create_task(run_broadcast(context.bot, msg, status), update=update)
    return ConversationHandler.END

async def stats_q(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    total_pts = sum(u.get("points",0) for u in users.values())
    txt = (f"📊 إحصائيات:\n\n👥 مستخدمين: {len(users)}\n"
           f"💰 نقاط: {total_pts}\n📦 منتجات: {len(products)}\n"
           f"🧾 إجمالي الطلبات: {sum(len(v) for v in purchases.values())}\n📩 تذاكر دعم: {len(tickets)}")
    await safe_edit(q.message, txt, InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")]]))

async def export_csv_q(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    out = io.StringIO(); w = csv.writer(out)
    w.writerow(["uid","points","streak","referred_by","joined"])
    for uid,u in users.items():
        w.writerow([uid, u.get("points",0), u.get("streak",0), u.get("referred_by",""), u.get("joined",0)])
    out.seek(0)
    await q.message.reply_document(io.BytesIO(out.read().encode("utf-8")), filename="users.csv")

async def flash_sale_q(update, context):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer(); return
    fs = config["flash_sale"]
    if fs["active"] and time.time() < fs["ends"]:
        fs["active"] = False
        msg = "✅ اتوقف العرض"
    else:
        fs["active"] = True; fs["discount"] = 20; fs["ends"] = time.time() + 3600
        msg = "⚡ عرض ساعة! خصم 20%"
    await save_async("config", config)
    await q.answer(msg, show_alert=True)
    await admin_panel_q(update, context, from_cmd=False, skip_answer=True)

async def add_coupon_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    await q.message.reply_text("🎟️ اسم الكوبون:")
    return COUPON_NAME

async def coupon_name_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    context.user_data["cname"] = update.message.text.strip().upper()
    await update.message.reply_text("💰 نسبة الخصم %:"); return COUPON_DISC

async def coupon_disc_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    try:
        disc = int(update.message.text.strip())
        if not (0 < disc < 100): raise ValueError
        context.user_data["cdisc"] = disc
    except ValueError:
        await update.message.reply_text("⚠️ رقم بين 1 و 99"); return COUPON_DISC
    await update.message.reply_text("🔢 عدد الاستخدامات:"); return COUPON_USES

async def coupon_uses_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    try:
        uses = int(update.message.text.strip())
        if uses <= 0: raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ رقم أكبر من 0"); return COUPON_USES
    name = context.user_data["cname"]
    coupons[name] = {"discount": context.user_data["cdisc"], "uses": uses, "used": 0}
    await save_async("coupons", coupons)
    await update.message.reply_text(f"✅ كوبون {name} جاهز!")
    context.user_data.clear(); return ConversationHandler.END

async def tickets_list_q(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    open_t = {k:v for k,v in tickets.items() if not v["replied"]}
    if not open_t:
        await safe_edit(q.message, "📭 مفيش تذاكر", InlineKeyboardMarkup([[InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")]])); return

    kb = []
    for tid,t in list(open_t.items())[:10]:
        kb.append([InlineKeyboardButton(f"رد على تذكرة {tid}", callback_data=f"reply_ticket_{tid}", style="primary")])
    kb.append([InlineKeyboardButton("🔙 رجوع", callback_data="admin_panel", style="danger")])
    await safe_edit(q.message, "📩 اختر تذكرة للرد عليها:", InlineKeyboardMarkup(kb))

async def reply_ticket_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    tid = q.data.split("_")[-1]
    if tid not in tickets: return
    context.user_data["ticket_id"] = tid
    await q.message.reply_text(f"✍️ الرد على تذكرة {tid}:\n\n{tickets[tid]['msg']}")
    return ADMIN_REPLY

async def admin_reply_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    tid = context.user_data.get("ticket_id")
    if not tid or tid not in tickets:
        await update.message.reply_text("⚠️ التذكرة مش موجودة"); return ConversationHandler.END
    t = tickets[tid]
    try:
        await context.bot.send_message(int(t["uid"]), f"📞 رد الدعم:\n\n{update.message.text}")
    except Exception as e:
        await update.message.reply_text(f"❌ فشل: {redact(e)}")
        context.user_data.clear(); return ConversationHandler.END
    t["replied"] = True
    await save_async("tickets", tickets)
    await update.message.reply_text("✅ اتبعت!")
    context.user_data.clear(); return ConversationHandler.END

async def ban_user_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    await q.message.reply_text("🚫 ابعت UID:")
    return BAN_INPUT

async def ban_user_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    uid = update.message.text.strip()
    if uid == str(ADMIN_ID):
        await update.message.reply_text("⚠️ لا يمكنك حظر نفسك!")
        return ConversationHandler.END
    if uid in users:
        users[uid]["banned"] = True; await save_async("users", users)
        await update.message.reply_text(f"🚫 اتحظر {uid}")
    else:
        await update.message.reply_text("⚠️ مش موجود")
    return ConversationHandler.END

async def unban_user_start(update, context):
    q = update.callback_query; await q.answer()
    if not is_admin(q.from_user.id): return
    await q.message.reply_text("✅ ابعت UID لفك الحظر:")
    return UNBAN_INPUT

async def unban_user_recv(update, context):
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    uid = update.message.text.strip()
    if uid in users:
        users[uid]["banned"] = False; await save_async("users", users)
        await update.message.reply_text(f"✅ اتفك الحظر عن {uid}")
    else:
        await update.message.reply_text("⚠️ مش موجود")
    return ConversationHandler.END

async def set_rate_cmd(update, context):
    if not is_admin(update.effective_user.id): return
    if not context.args:
        await update.message.reply_text("⚠️ Usage: /setrate 1"); return
    try:
        value = int(context.args[0])
        if value < 1: raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ اكتب رقم صحيح أكبر من 0"); return
    config["star_per_point"] = value; await save_async("config", config)
    await update.message.reply_text(f"✅ سعر النقطة بقى {config['star_per_point']}⭐")

async def set_daily_cmd(update, context):
    if not is_admin(update.effective_user.id): return
    if not context.args:
        await update.message.reply_text("⚠️ Usage: /setdaily 20"); return
    try:
        value = int(context.args[0])
        if value < 0: raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ اكتب رقم صحيح (صفر أو أكبر)"); return
    config["daily_gift"] = value; await save_async("config", config)
    await update.message.reply_text(f"✅ الهدية اليومية بقت {config['daily_gift']}")

async def set_offers_cmd(update, context):
    if not is_admin(update.effective_user.id): return
    if not context.args:
        await update.message.reply_text("⚠️ Usage: /setoffers 100:10 500:20"); return
    try:
        offers = [{"min":int(a.split(":")[0]),"discount":int(a.split(":")[1])} for a in context.args]
        if any(o["min"] < 1 or not 0 <= o["discount"] <= 90 for o in offers): raise ValueError
        offers.sort(key=lambda x: x["min"])
    except (ValueError, IndexError): await update.message.reply_text("⚠️ صيغة غلط"); return
    config["offers"] = offers; await save_async("config", config)
    await update.message.reply_text("✅ العروض اتحدثت")

async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("❌ اتلغى", reply_markup=main_kb(update.effective_user.id))
    return ConversationHandler.END

async def ai_manager_start(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.message.reply_text("⛔ هذه الميزة للمدير فقط.")
        return ConversationHandler.END
    context.user_data["ai_history"] = []
    await q.message.reply_text(
        "🤖 أهلًا يا مدير! أنا موظف المتجر الذكي.\n\n"
        "اسألني عن حالة المتجر أو الأخطاء والتقارير.\n"
        "أمثلة:\n• البوت عامل إيه؟\n• اعرض تقرير الطلبات\n"
        "• اعمل كوبون SALE خصم 20 عدد 100\n"
        "• اعمل عروض 100:10 500:20\n\n"
        "اكتب /cancel للخروج. أي تغيير إداري يحتاج موافقتك.")
    return AI_CHAT


def manager_report():
    total_orders = sum(len(v) for v in purchases.values())
    total_points = sum(int(u.get("points", 0) or 0) for u in users.values())
    active_users = sum(1 for u in users.values() if not u.get("banned"))
    open_tickets = sum(1 for t in tickets.values() if not t.get("replied"))
    return ("تقرير المتجر الحالي:\n"
            f"عدد الحسابات المسجلة: {len(users)}\n"
            f"الحسابات غير المحظورة: {active_users}\n"
            f"عدد المنتجات: {len(products)}\n"
            f"عدد الطلبات المسجلة: {total_orders}\n"
            f"مجموع أرصدة النقاط: {total_points}\n"
            f"عدد الكوبونات: {len(coupons)}\n"
            f"تذاكر الدعم التي لم يتم الرد عليها: {open_tickets}\n"
            f"عدد المدفوعات المسجلة: {len(payments)}\n"
            f"مدفوعات بانتظار التسجيل: {len(unsettled_payments)}\n"
            + "آخر الأخطاء المسجلة: " + (" | ".join(recent_errors[-5:]) if recent_errors else "لا توجد أخطاء مسجلة منذ بدء التشغيل"))


async def ask_openrouter(messages):
    if not OPENROUTER_API_KEY:
        return "⚠️ مفتاح OpenRouter غير مضبوط. أضف OPENROUTER_API_KEY في GitHub Secrets ثم أعد تشغيل الـWorkflow."
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}",
               "Content-Type": "application/json",
               "HTTP-Referer": "https://github.com/",
               "X-Title": "Tools Store AI Manager"}
    payload = {"model": OPENROUTER_MODEL, "messages": messages, "temperature": 0.3, "max_tokens": 900}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(35.0, connect=10.0)) as client:
            response = await client.post("https://openrouter.ai/api/v1/chat/completions", headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()
            return data["choices"][0]["message"]["content"].strip()
    except httpx.TimeoutException:
        return "⚠️ خدمة الذكاء الاصطناعي تأخرت في الرد. جرّب مرة أخرى بعد قليل."
    except httpx.HTTPStatusError as e:
        return f"⚠️ خدمة الذكاء الاصطناعي رفضت الطلب (HTTP {e.response.status_code}). راجع المفتاح والرصيد وإعدادات النموذج."
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError, AttributeError):
        logger.exception("OpenRouter request failed")
        return "⚠️ تعذر الاتصال بموظف الذكاء الاصطناعي حاليًا. تم تسجيل المشكلة في سجل التشغيل."


async def ai_manager_recv(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    text_in = (update.message.text or "").strip()
    if not text_in:
        await update.message.reply_text("اكتب رسالة نصية أو /cancel للخروج.")
        return AI_CHAT

    # أوامر محددة ومحدودة، مع تأكيد صريح قبل تغيير بيانات المتجر.
    coupon_match = re.fullmatch(r"اعمل\s+كوبون\s+([A-Za-z0-9_-]{3,24})\s+خصم\s+(\d{1,2})\s+عدد\s+(\d{1,6})", text_in, re.I)
    if coupon_match:
        name, discount, uses = coupon_match.group(1).upper(), int(coupon_match.group(2)), int(coupon_match.group(3))
        if not 1 <= discount <= 90 or uses < 1:
            await update.message.reply_text("⚠️ الخصم لازم يكون من 1 إلى 90% وعدد الاستخدامات أكبر من صفر.")
            return AI_CHAT
        if name in coupons:
            await update.message.reply_text("⚠️ الكوبون ده موجود بالفعل. اختار اسمًا آخر.")
            return AI_CHAT
        context.user_data["ai_pending_action"] = {"type":"coupon", "name":name, "discount":discount, "uses":uses}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ موافق، أنشئ الكوبون", callback_data="ai_confirm"), InlineKeyboardButton("❌ إلغاء", callback_data="ai_cancel")]])
        await update.message.reply_text(f"راجع العملية قبل التنفيذ:\n🎟️ الكوبون: {name}\n💰 الخصم: {discount}%\n🔢 الاستخدامات: {uses}", reply_markup=kb)
        return AI_CHAT

    offers_match = re.fullmatch(r"اعمل\s+عروض\s+((?:\d{1,7}:\d{1,2}\s*)+)", text_in, re.I)
    if offers_match:
        try:
            offers = [{"min":int(x.split(":")[0]), "discount":int(x.split(":")[1])} for x in offers_match.group(1).split()]
            if any(o["min"] < 1 or not 0 <= o["discount"] <= 90 for o in offers): raise ValueError
            offers.sort(key=lambda x:x["min"])
            if len({o["min"] for o in offers}) != len(offers): raise ValueError
        except ValueError:
            await update.message.reply_text("⚠️ الصيغة غير صحيحة. مثال: اعمل عروض 100:10 500:20")
            return AI_CHAT
        context.user_data["ai_pending_action"] = {"type":"offers", "offers":offers}
        summary = "\n".join(f"• من {o['min']} نقطة: خصم {o['discount']}%" for o in offers)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ موافق، فعّل العروض", callback_data="ai_confirm"), InlineKeyboardButton("❌ إلغاء", callback_data="ai_cancel")]])
        await update.message.reply_text("راجع العروض قبل تفعيلها:\n" + summary, reply_markup=kb)
        return AI_CHAT

    if any(word in text_in.lower() for word in ("تقرير", "احصائ", "إحصائ", "عامل ايه", "حالة المتجر", "الطلبات")):
        report = manager_report()
    else:
        report = "لا توجد بيانات تقرير مطلوبة في هذه الرسالة."

    history = context.user_data.setdefault("ai_history", [])
    system_prompt = ("أنت موظف إداري مساعد لمتجر تيليجرام. تحدث بالعربية المصرية الواضحة. "
        "استخدم تقرير المتجر التالي عند الحاجة، ولا تخترع أرقامًا أو تدّعي أنك نفذت إجراءً. "
        "لا تطلب أسرارًا أو رموز دخول. لا تنفذ حذفًا أو حظرًا أو تعديل مدفوعات. "
        "أي تعديل في بيانات المتجر يتم فقط عبر أزرار التأكيد المحددة في البرنامج. "
        "إذا أبلغك المدير عن خطأ، اشرح الاحتمالات واطلب سجل الخطأ إن لم يكن متاحًا. "
        "لا تدّع إصلاح كود البوت أو نشر تحديث بنفسك.")
    messages = [{"role":"system", "content":system_prompt + "\n\n" + report}]
    messages.extend(history[-8:])
    messages.append({"role":"user", "content":text_in})
    wait = await update.message.reply_text("🤖 بفكر وبراجع المعلومات...")
    answer = await ask_openrouter(messages)
    history.extend([{"role":"user", "content":text_in}, {"role":"assistant", "content":answer}])
    history[:] = history[-10:]
    try:
        await wait.edit_text(answer[:4000])
    except BadRequest:
        await update.message.reply_text(answer[:4000])
    return AI_CHAT


async def ai_manager_confirm(update, context):
    q = update.callback_query
    await q.answer()
    if not is_admin(q.from_user.id):
        await q.message.reply_text("⛔ غير مصرح لك.")
        return ConversationHandler.END
    action = context.user_data.get("ai_pending_action")
    if not action:
        await q.message.reply_text("⚠️ مفيش عملية معلقة.")
        return AI_CHAT
    if action["type"] == "coupon":
        name = action["name"]
        if name in coupons:
            await q.message.reply_text("⚠️ الكوبون موجود بالفعل؛ لم يتم إنشاء نسخة مكررة.")
        else:
            coupons[name] = {"discount":action["discount"], "uses":action["uses"], "used":0}
            await save_async("coupons", coupons)
            await q.message.reply_text(f"✅ تم إنشاء الكوبون {name} بخصم {action['discount']}% وعدد {action['uses']} استخدام.")
    elif action["type"] == "offers":
        config["offers"] = action["offers"]
        await save_async("config", config)
        await q.message.reply_text("✅ تم حفظ العروض الجديدة.")
    context.user_data.pop("ai_pending_action", None)
    return AI_CHAT


async def ai_manager_cancel(update, context):
    q = update.callback_query
    await q.answer("تم الإلغاء")
    if not is_admin(q.from_user.id):
        return AI_CHAT
    context.user_data.pop("ai_pending_action", None)
    await q.message.reply_text("❌ تم إلغاء العملية. لم يتم تغيير أي بيانات.")
    return AI_CHAT


async def help_q(update, context):
    q = update.callback_query; await q.answer()
    txt = "📚 كل الأوامر:\n\n/start - القائمة الرئيسية\n/help - المساعدة\n/cancel - إلغاء أي عملية"
    if is_admin(q.from_user.id):
        txt += "\n\n⚙️ أوامر المدير:\n/admin - لوحة المدير\n/setrate - سعر النقطة\n/setdaily - الهدية اليومية\n/setoffers - العروض"
    await safe_edit(q.message, txt, main_kb(q.from_user.id))

async def help_cmd(update, context):
    txt = "📚 كل الأوامر:\n\n/start - القائمة الرئيسية\n/help - المساعدة\n/cancel - إلغاء أي عملية"
    if is_admin(update.effective_user.id):
        txt += "\n\n⚙️ أوامر المدير:\n/admin - لوحة المدير\n/setrate - سعر النقطة\n/setdaily - الهدية اليومية\n/setoffers - العروض"
    await update.message.reply_text(txt, reply_markup=main_kb(update.effective_user.id))

async def post_init(app: Application):
    await init_storage()          # تحميل البيانات من Supabase قبل استقبال أي تحديث
    user_commands = [
        BotCommand("start", "القائمة الرئيسية"),
        BotCommand("help", "المساعدة وكل الأوامر"),
        BotCommand("cancel", "إلغاء أي عملية"),
    ]
    try:
        await app.bot.set_my_commands(user_commands)
    except Exception as e:
        logger.error(f"Failed to set user commands: {redact(e)}")

    admin_commands = [
        BotCommand("start", "القائمة الرئيسية"),
        BotCommand("help", "المساعدة"),
        BotCommand("cancel", "إلغاء أي عملية"),
        BotCommand("admin", "لوحة المدير"),
        BotCommand("setrate", "تغيير سعر النقطة"),
        BotCommand("setdaily", "تغيير الهدية اليومية"),
        BotCommand("setoffers", "تعديل العروض"),
    ]
    try:
        await app.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    except Exception as e:
        logger.error(f"Failed to set admin commands: {redact(e)}")
    app.bot_data["bg_task"] = asyncio.create_task(background_loop(app.bot))

async def post_shutdown(app: Application):
    task = app.bot_data.get("bg_task")
    if task:
        task.cancel()
        try: await task
        except (asyncio.CancelledError, Exception): pass
    try:
        await flush_dirty()         # آخر محاولة لحفظ أي جدول معلّق قبل الإغلاق
    finally:
        await close_storage()

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    logger.error("Exception while handling an update:", exc_info=err)
    recent_errors.append(redact(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | {type(err).__name__}: {str(err)[:500]}"))
    del recent_errors[:-20]
    if isinstance(err, StorageError) and isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ حصلت مشكلة مؤقتة في حفظ البيانات. حاول تاني بعد شوية.")
        except Exception:
            pass
    try:
        err_txt = ("🚨 تنبيه خطأ في البوت\n"
                   f"النوع: {type(err).__name__}\n"
                   f"التفاصيل: {redact(str(err))[:2500]}\n\n"
                   "تم تسجيل الخطأ في سجل التشغيل. أرسل التفاصيل لموظف AI لتحليل السبب واقتراح إصلاح؛ "
                   "لن يغيّر الموظف ملفات الكود أو ينشرها تلقائيًا.")
        await context.bot.send_message(ADMIN_ID, err_txt[:4000])
    except Exception:
        logger.exception("Could not notify admin about error")

def build_application():
    if not TOKEN:
        raise RuntimeError("متغير BOT_TOKEN غير موجود. أضفه في GitHub Secrets واربطه بملف YAML.")
    if not (SUPABASE_URL and SUPABASE_KEY) and not ALLOW_LOCAL_STORAGE:
        raise RuntimeError("SUPABASE_URL و SUPABASE_KEY غير موجودين. أضفهما في GitHub Secrets واربطهما بملف YAML.")
    app = (Application.builder().token(TOKEN).post_init(post_init).post_shutdown(post_shutdown).build())

    add_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_start, pattern="^add_product$")],
        states={
            ADD_NAME:[MessageHandler(filters.TEXT & ~filters.COMMAND, add_name)],
            ADD_PRICE:[MessageHandler(filters.TEXT & ~filters.COMMAND, add_price)],
            ADD_DESC:[MessageHandler(filters.TEXT & ~filters.COMMAND, add_desc)],
            ADD_CATEGORY:[MessageHandler(filters.TEXT & ~filters.COMMAND, add_category)],
            ADD_FILE:[MessageHandler(filters.Document.ALL | filters.PHOTO | filters.VIDEO | (filters.TEXT & ~filters.COMMAND), add_file)],
        },
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    buy_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(buy_points_start, pattern="^buy_points$")],
        states={
            BUY_PICK:[
                CallbackQueryHandler(bundle_selected, pattern="^bundle_"),
                CallbackQueryHandler(custom_amount_q, pattern="^custom_amount$"),
                CallbackQueryHandler(back_main_q, pattern="^back_main$"),
            ],
            BUY_AMOUNT:[MessageHandler(filters.TEXT & ~filters.COMMAND, buy_amount_recv)],
            BUY_COUPON:[MessageHandler(filters.TEXT & ~filters.COMMAND, coupon_recv),
                       CallbackQueryHandler(skip_coupon_q, pattern="^skip_coupon$")],
            BUY_CONFIRM:[CallbackQueryHandler(confirm_buy_q, pattern="^confirm_buy$"),
                        CallbackQueryHandler(cancel_buy_q, pattern="^cancel_buy$")],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_chat=True, per_user=True)

    broadcast_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(broadcast_start, pattern="^broadcast$")],
        # (TEXT & ~COMMAND): كان /cancel يُرسل لكل المستخدمين كأنه رسالة بث
        states={BROADCAST_MSG:[MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.VIDEO | filters.Document.ALL, broadcast_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    support_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(support_start, pattern="^support$")],
        states={SUPPORT_MSG:[MessageHandler(filters.ALL & ~filters.COMMAND, support_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    birthday_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(birthday_q, pattern="^birthday$")],
        states={BIRTHDAY_INPUT:[MessageHandler(filters.TEXT & ~filters.COMMAND, birthday_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    search_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(search_start, pattern="^search$")],
        states={SEARCH_INPUT:[MessageHandler(filters.TEXT & ~filters.COMMAND, search_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    coupon_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_coupon_start, pattern="^add_coupon$")],
        states={
            COUPON_NAME:[MessageHandler(filters.TEXT & ~filters.COMMAND, coupon_name_recv)],
            COUPON_DISC:[MessageHandler(filters.TEXT & ~filters.COMMAND, coupon_disc_recv)],
            COUPON_USES:[MessageHandler(filters.TEXT & ~filters.COMMAND, coupon_uses_recv)],
        },
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    ticket_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(reply_ticket_start, pattern="^reply_ticket_")],
        states={ADMIN_REPLY:[MessageHandler(filters.TEXT & ~filters.COMMAND, admin_reply_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    ban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(ban_user_start, pattern="^ban_user$")],
        states={BAN_INPUT:[MessageHandler(filters.TEXT & ~filters.COMMAND, ban_user_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    unban_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(unban_user_start, pattern="^unban_user$")],
        states={UNBAN_INPUT:[MessageHandler(filters.TEXT & ~filters.COMMAND, unban_user_recv)]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    ai_manager_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(ai_manager_start, pattern="^ai_manager$")],
        states={AI_CHAT:[
            MessageHandler(filters.TEXT & ~filters.COMMAND, ai_manager_recv),
            CallbackQueryHandler(ai_manager_confirm, pattern="^ai_confirm$"),
            CallbackQueryHandler(ai_manager_cancel, pattern="^ai_cancel$"),
        ]},
        fallbacks=[CommandHandler("cancel", cancel)], per_chat=True, per_user=True)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setrate", set_rate_cmd))
    app.add_handler(CommandHandler("setdaily", set_daily_cmd))
    app.add_handler(CommandHandler("setoffers", set_offers_cmd))
    app.add_handler(CommandHandler("cancel", cancel))

    for c in [add_conv, buy_conv, broadcast_conv, support_conv, birthday_conv, search_conv, coupon_conv, ticket_conv, ban_conv, unban_conv, ai_manager_conv]:
        app.add_handler(c)

    app.add_handler(CallbackQueryHandler(admin_panel_open_q, pattern="^admin_panel$"))
    app.add_handler(CallbackQueryHandler(my_points_q, pattern="^my_points$"))
    app.add_handler(CallbackQueryHandler(daily_q, pattern="^daily$"))
    app.add_handler(CallbackQueryHandler(show_offers_q, pattern="^show_offers$"))
    app.add_handler(CallbackQueryHandler(shop_q, pattern="^shop$"))
    app.add_handler(CallbackQueryHandler(view_q, pattern="^view_"))
    app.add_handler(CallbackQueryHandler(buy_tool_q, pattern="^buy_(?!points$)"))
    app.add_handler(CallbackQueryHandler(rate_menu_q, pattern="^rate_menu_"))
    app.add_handler(CallbackQueryHandler(rate_q, pattern="^rate_"))
    app.add_handler(CallbackQueryHandler(loyalty_reward_q, pattern="^loyalty_reward$"))
    app.add_handler(CallbackQueryHandler(leaderboard_q, pattern="^leaderboard$"))
    app.add_handler(CallbackQueryHandler(quests_q, pattern="^quests$"))
    app.add_handler(CallbackQueryHandler(referral_q, pattern="^referral$"))
    app.add_handler(CallbackQueryHandler(my_purchases_q, pattern="^my_purchases$"))
    app.add_handler(CallbackQueryHandler(del_start, pattern="^del_product$"))
    app.add_handler(CallbackQueryHandler(del_confirm, pattern="^del_"))
    app.add_handler(CallbackQueryHandler(list_q, pattern="^list_products$"))
    app.add_handler(CallbackQueryHandler(stats_q, pattern="^stats$"))
    app.add_handler(CallbackQueryHandler(export_csv_q, pattern="^export_csv$"))
    app.add_handler(CallbackQueryHandler(flash_sale_q, pattern="^flash_sale$"))
    app.add_handler(CallbackQueryHandler(tickets_list_q, pattern="^tickets_list$"))
    app.add_handler(CallbackQueryHandler(help_q, pattern="^help$"))
    app.add_handler(CallbackQueryHandler(back_main_q, pattern="^back_main$"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, success_pay))

    app.add_error_handler(error_handler)
    return app

def main():
    app = build_application()
    print("✅ البوت شغال...")
    app.run_polling()

if __name__ == "__main__":
    if "--migrate" in sys.argv:
        sys.exit(asyncio.run(migrate_local_to_supabase()))
    main()
