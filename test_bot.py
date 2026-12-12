# -*- coding: utf-8 -*-
"""
اختبارات bot.py.
ملاحظة مهمة: بيئة الاختبار بلا إنترنت ولا مكتبتي telegram/httpx الحقيقيتين، لذلك هذه الاختبارات
تستخدم بدائل (stubs) بسيطة لهما + خادم Supabase وهمي يحاكي PostgREST. تختبر منطق الكود (الحفظ، إعادة المحاولة،
منع التكرار، المعالجات) لكنها لا تثبت التوافق مع تيليجرام الحقيقي أو Supabase الحقيقي.
"""
import sys, types, os, re, json, asyncio, base64, logging, tempfile, unittest, time
from unittest.mock import AsyncMock, MagicMock

# ---------------------------------------------------------------- httpx stub
httpx = types.ModuleType("httpx")
class HTTPError(Exception): pass
class TransportError(HTTPError): pass
class TimeoutException(TransportError): pass
class HTTPStatusError(HTTPError):
    def __init__(self, *a, response=None): super().__init__(*a); self.response = response
class Timeout:
    def __init__(self, *a, **k): pass
class Response:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode()
        self.text = "" if payload is None else json.dumps(payload)
    def json(self): return self._payload
    def raise_for_status(self):
        if self.status_code >= 400: raise HTTPStatusError("err", response=self)
FAKE = None
class AsyncClient:
    def __init__(self, **kw): pass
    async def request(self, method, url, params=None, json=None, headers=None):
        return FAKE.handle(method, url, params or {}, json, headers or {})
    async def post(self, url, headers=None, json=None):
        return FAKE.handle("POST", url, {}, json, headers or {})
    async def aclose(self): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
for n, v in dict(HTTPError=HTTPError, TransportError=TransportError, TimeoutException=TimeoutException,
                 HTTPStatusError=HTTPStatusError, Timeout=Timeout, AsyncClient=AsyncClient).items():
    setattr(httpx, n, v)
sys.modules["httpx"] = httpx

# ---------------------------------------------------------------- telegram stub
tg = types.ModuleType("telegram"); tge = types.ModuleType("telegram.error"); tgx = types.ModuleType("telegram.ext")
class TObj:
    def __init__(self, **kw): self.__dict__.update(kw)
class InlineKeyboardButton:             # بدون باراميتر style عمدًا (اختبار المسار البديل api_kwargs)
    def __init__(self, text, url=None, callback_data=None, *, api_kwargs=None):
        self.text, self.url, self.callback_data, self.api_kwargs = text, url, callback_data, api_kwargs or {}
    def to_dict(self):
        d = {"text": self.text}
        if self.callback_data: d["callback_data"] = self.callback_data
        d.update(self.api_kwargs); return d
class InlineKeyboardMarkup:
    def __init__(self, rows): self.inline_keyboard = rows
class LabeledPrice:
    def __init__(self, label, amount): self.label, self.amount = label, amount
class BotCommand:
    def __init__(self, c, d): self.command, self.description = c, d
class BotCommandScopeChat:
    def __init__(self, chat_id): self.chat_id = chat_id
class Update(TObj): pass
class BadRequest(Exception): pass
class Forbidden(Exception): pass
class RetryAfter(Exception):
    def __init__(self, s): super().__init__("flood"); self.retry_after = s
class ContextTypes:
    DEFAULT_TYPE = object
class Handler:
    def __init__(self, *a, **k): self.a, self.k = a, k
class CallbackQueryHandler(Handler):
    def __init__(self, cb, pattern=None): self.cb, self.pattern = cb, pattern
class CommandHandler(Handler):
    def __init__(self, cmd, cb): self.cmd, self.cb = cmd, cb
class PreCheckoutQueryHandler(Handler):
    def __init__(self, cb): self.cb = cb
class MessageHandler(Handler):
    def __init__(self, flt, cb): self.flt, self.cb = flt, cb
class ConversationHandler:
    END = -1
    def __init__(self, entry_points, states, fallbacks, **kw):
        self.entry_points, self.states, self.fallbacks, self.kw = entry_points, states, fallbacks, kw
class Flt:
    def __init__(self, fn): self.fn = fn
    def __call__(self, m): return self.fn(m)
    def __and__(self, o): return Flt(lambda m: self.fn(m) and o.fn(m))
    def __or__(self, o): return Flt(lambda m: self.fn(m) or o.fn(m))
    def __invert__(self): return Flt(lambda m: not self.fn(m))
class _Filters:
    TEXT = Flt(lambda m: m.get("text") is not None)
    COMMAND = Flt(lambda m: (m.get("text") or "").startswith("/"))
    PHOTO = Flt(lambda m: bool(m.get("photo")))
    VIDEO = Flt(lambda m: bool(m.get("video")))
    ALL = Flt(lambda m: True)
    SUCCESSFUL_PAYMENT = Flt(lambda m: bool(m.get("successful_payment")))
    class Document: ALL = Flt(lambda m: bool(m.get("document")))
class Application:
    @staticmethod
    def builder(): return _Builder()
class _Builder:
    def __init__(self): self.cfg = {}
    def token(self, t): self.cfg["token"] = t; return self
    def post_init(self, f): self.cfg["post_init"] = f; return self
    def post_shutdown(self, f): self.cfg["post_shutdown"] = f; return self
    def build(self): return _App(self.cfg)
class _App:
    def __init__(self, cfg):
        self.cfg, self.handlers, self.err = cfg, [], None
        self.bot = MagicMock(); self.bot_data = {}; self.tasks = []
    def add_handler(self, h): self.handlers.append(h)
    def add_error_handler(self, f): self.err = f
    def create_task(self, coro, update=None):
        t = asyncio.ensure_future(coro); self.tasks.append(t); return t
tg.Update, tg.InlineKeyboardButton, tg.InlineKeyboardMarkup = Update, InlineKeyboardButton, InlineKeyboardMarkup
tg.LabeledPrice, tg.BotCommand, tg.BotCommandScopeChat = LabeledPrice, BotCommand, BotCommandScopeChat
tge.BadRequest, tge.RetryAfter, tge.Forbidden = BadRequest, RetryAfter, Forbidden
for n, v in dict(Application=Application, ContextTypes=ContextTypes, ConversationHandler=ConversationHandler,
                 MessageHandler=MessageHandler, CallbackQueryHandler=CallbackQueryHandler,
                 CommandHandler=CommandHandler, PreCheckoutQueryHandler=PreCheckoutQueryHandler,
                 filters=_Filters).items():
    setattr(tgx, n, v)
sys.modules.update({"telegram": tg, "telegram.error": tge, "telegram.ext": tgx})

# ---------------------------------------------------------------- fake Supabase (PostgREST)
SECRET = "sb_secret_TESTKEY_1234567890abcdef"
class FakeSupabase:
    def __init__(self):
        self.tables = {t: {} for t in ["products","users","ratings","coupons","tickets","purchases",
                                       "payments","pending_payments","bot_config"]}
        self.max_rows = 1000; self.down = False; self.fail_next = 0; self.fail_status = 503
        self.log = []; self.rpc_calls = 0
    def handle(self, method, url, params, body, headers):
        self.log.append((method, url, dict(params), body))
        if self.down: raise TransportError("connection refused")
        if self.fail_next > 0:
            self.fail_next -= 1
            return Response(self.fail_status, {"message": "unavailable"})
        if headers.get("apikey") != SECRET: return Response(401, {"message": "bad key"})
        assert "Authorization" not in headers, "sb_secret keys must not be sent as Bearer"
        path = url.split("/rest/v1", 1)[1]
        if path.startswith("/rpc/credit_payment"): return self.rpc(body)
        table = path.lstrip("/")
        if table not in self.tables: return Response(404, {"message": "no table"})
        t = self.tables[table]
        if method == "GET":
            ids = sorted(t); off = int(params.get("offset", 0)); lim = min(int(params.get("limit", 1000)), self.max_rows)
            return Response(200, [{"id": i, "data": t[i]} for i in ids[off:off+lim]])
        if method == "POST":
            ignore = "ignore-duplicates" in headers.get("Prefer", "")
            for row in body:
                if row["id"] in t and ignore: continue
                t[row["id"]] = json.loads(json.dumps(row["data"]))
            return Response(201)
        if method == "DELETE":
            for i in re.findall(r'"((?:[^"\\]|\\.)*)"', params["id"]): t.pop(i.replace('\\"', '"').replace("\\\\", "\\"), None)
            return Response(204)
        return Response(400)
    def rpc(self, a):
        self.rpc_calls += 1
        p, u = self.tables["payments"], self.tables["users"]
        new = a["p_charge_id"] not in p
        if new:
            p[a["p_charge_id"]] = {"user_id": a["p_user_id"], "points": a["p_points"], "stars": a["p_stars"],
                                   "payload": a["p_payload"], "date": a["p_date"]}
        uid = str(a["p_user_id"])
        u.setdefault(uid, {"points": 0, "credited_payments": []})
        d = u[uid]; credited = False
        if a["p_charge_id"] not in d.get("credited_payments", []):
            d["points"] = d.get("points", 0) + a["p_points"]
            d.setdefault("credited_payments", []).append(a["p_charge_id"]); credited = True
        return Response(200, {"credited": credited, "payment_recorded": new, "points": d["points"]})

# ---------------------------------------------------------------- import bot
os.environ.update({"BOT_TOKEN": "123456789:AAH_fake_token_for_tests_abcdefghijklmnop", "SUPABASE_URL": "https://x.supabase.co",
                   "SUPABASE_KEY": SECRET, "OPENROUTER_API_KEY": "or-key-for-tests-123456", "ADMIN_ID": "1"})
_tmp = tempfile.mkdtemp(); os.chdir(_tmp)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
bot.RETRY_BASE_DELAY = 0.0

# ---------------------------------------------------------------- helpers
def new_env():
    global FAKE
    FAKE = FakeSupabase()
    bot.store = None; bot.snapshots.clear(); bot.dirty.clear(); bot.unsettled_payments.clear()
    for d in bot.STORES.values(): d.clear()
    return FAKE

def msg_obj(text=None, uid=5, **kw):
    m = MagicMock(); m.text = text; m.caption = None; m.photo = kw.get("photo"); m.video = None; m.document = None
    m.reply_text = AsyncMock(); m.reply_photo = AsyncMock(); m.reply_invoice = AsyncMock(); m.delete = AsyncMock()
    m.edit_text = AsyncMock(); m.edit_caption = AsyncMock(); m.reply_document = AsyncMock()
    return m

def cq_update(data, uid=5):
    q = MagicMock(); q.data = data; q.from_user = MagicMock(id=uid); q.answer = AsyncMock(); q.message = msg_obj()
    u = MagicMock(); u.callback_query = q; u.effective_user = MagicMock(id=uid, first_name="Ali"); u.effective_chat = MagicMock(id=uid)
    return u, q

def ctx():
    c = MagicMock(); c.bot = MagicMock(); c.bot.send_message = AsyncMock(); c.bot.send_document = AsyncMock()
    c.bot.send_video = AsyncMock(); c.bot.send_photo = AsyncMock(); c.user_data = {}; c.args = []
    c.application = MagicMock(); c.application.create_task = lambda coro, update=None: asyncio.ensure_future(coro)
    return c

def pay_update(uid, charge, payload, stars):
    m = msg_obj(); sp = MagicMock(); sp.telegram_payment_charge_id = charge; sp.invoice_payload = payload
    sp.currency = "XTR"; sp.total_amount = stars; m.successful_payment = sp
    u = MagicMock(); u.message = m; u.effective_user = MagicMock(id=uid)
    return u, m

class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = new_env()
        bot.apply_config_defaults()
        await bot.init_storage()

# ================================================================= TESTS
class T01_Basics(unittest.TestCase):
    def test_button_style_fallback_goes_through_api_kwargs(self):
        b = bot.InlineKeyboardButton("x", callback_data="a", style="success")
        self.assertEqual(b.to_dict()["style"], "success")
        self.assertEqual(bot.InlineKeyboardButton("y", callback_data="b").to_dict().get("style"), None)

    def test_redact_hides_all_secrets(self):
        s = f"err https://api.telegram.org/bot{bot.TOKEN}/getUpdates key={SECRET} or={bot.OPENROUTER_API_KEY}"
        r = bot.redact(s)
        for secret in (bot.TOKEN, SECRET, bot.OPENROUTER_API_KEY): self.assertNotIn(secret, r)
        self.assertNotIn("AAH_fake", bot.redact("https://api.telegram.org/bot987654321:AAH_another_fake_token_abcdefghij/x"))

    def test_log_formatter_redacts(self):
        rec = logging.LogRecord("x", logging.ERROR, "f", 1, f"boom {SECRET}", None, None)
        self.assertNotIn(SECRET, bot._log_handler.formatter.format(rec))
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)

    def test_key_roles(self):
        def jwt(role): return "h." + base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode().rstrip("=") + ".s"
        self.assertEqual(bot.key_role(jwt("service_role")), "service_role")
        bot.check_supabase_key(jwt("service_role")); bot.check_supabase_key("sb_secret_abc")
        for bad in (jwt("anon"), "sb_publishable_abc"):
            with self.assertRaises(RuntimeError): bot.check_supabase_key(bad)

class T02_Storage(Base):
    async def test_load_from_supabase_with_pagination(self):
        self.fake.max_rows = 3
        for i in range(10): self.fake.tables["products"][str(i)] = {"name": f"p{i}", "points_price": 5}
        self.fake.tables["users"]["7"] = {"points": 42}
        await bot.init_storage()
        self.assertEqual(len(bot.products), 10)         # كل الصفحات حُمّلت رغم أن الخادم يقطع عند 3
        self.assertEqual(bot.users["7"]["points"], 42)

    async def test_defaults_persisted_and_existing_config_kept(self):
        self.fake.tables["bot_config"]["daily_gift"] = 77
        await bot.init_storage()
        self.assertEqual(bot.config["daily_gift"], 77)
        self.assertEqual(self.fake.tables["bot_config"]["daily_gift"], 77)
        self.assertIn("levels", self.fake.tables["bot_config"])

    async def test_only_changed_rows_are_written(self):
        for i in range(5): bot.get_user(i)
        await bot.save_async("users", bot.users)
        self.fake.log.clear()
        bot.users["2"]["points"] = 9
        await bot.save_async("users", bot.users)
        posts = [l for l in self.fake.log if l[0] == "POST"]
        self.assertEqual(len(posts), 1); self.assertEqual([r["id"] for r in posts[0][3]], ["2"])
        self.fake.log.clear(); await bot.save_async("users", bot.users)
        self.assertEqual([l for l in self.fake.log if l[0] == "POST"], [])

    async def test_delete_product_and_users_are_protected(self):
        bot.products["1"] = {"name": "a"}; await bot.save_async("products", bot.products)
        del bot.products["1"]; await bot.save_async("products", bot.products)
        self.assertNotIn("1", self.fake.tables["products"])
        bot.get_user(9); await bot.save_async("users", bot.users)
        del bot.users["9"]; await bot.save_async("users", bot.users)
        self.assertIn("9", self.fake.tables["users"])

    async def test_retry_then_success(self):
        self.fake.fail_next = 2
        bot.products["1"] = {"name": "a"}; await bot.save_async("products", bot.products)
        self.assertIn("1", self.fake.tables["products"]); self.assertNotIn("products", bot.dirty)

    async def test_permanent_error_not_retried(self):
        self.fake.fail_next = 1; self.fake.fail_status = 401
        bot.products["1"] = {"name": "a"}; self.fake.log.clear()
        with self.assertRaises(bot.StorageError): await bot.save_async("products", bot.products)
        self.assertEqual(len(self.fake.log), 1)

    async def test_outage_raises_marks_dirty_and_recovers(self):
        self.fake.down = True
        bot.products["1"] = {"name": "a"}; self.fake.log.clear()
        with self.assertRaises(bot.StorageError) as cm: await bot.save_async("products", bot.products)
        self.assertEqual(len(self.fake.log), bot.RETRY_ATTEMPTS)
        self.assertIn("products", bot.dirty); self.assertNotIn(SECRET, str(cm.exception))
        self.fake.down = False
        await bot.flush_dirty()
        self.assertIn("1", self.fake.tables["products"]); self.assertEqual(bot.dirty, set())

    async def test_startup_aborts_if_supabase_down(self):
        self.fake.down = True
        with self.assertRaises(bot.StorageError): await bot.init_storage()

    async def test_missing_supabase_env_refuses_to_start(self):
        old = (bot.SUPABASE_URL, bot.SUPABASE_KEY); bot.SUPABASE_URL = bot.SUPABASE_KEY = ""
        try:
            with self.assertRaises(RuntimeError): await bot.init_storage()
        finally: bot.SUPABASE_URL, bot.SUPABASE_KEY = old

    async def test_special_char_ids_delete(self):
        bot.coupons['A"B\\C'] = {"discount": 5}; await bot.save_async("coupons", bot.coupons)
        self.assertIn('A"B\\C', self.fake.tables["coupons"])
        del bot.coupons['A"B\\C']; await bot.save_async("coupons", bot.coupons)
        self.assertEqual(self.fake.tables["coupons"], {})

    async def test_corrupt_local_json_is_not_silently_replaced(self):
        p = bot.F("zz_test"); p.write_text("{not json", encoding="utf-8")
        with self.assertRaises(RuntimeError): bot.load(p, {})

class T03_Payments(Base):
    def seed_pending(self, uid=5, points=100, stars=90, coupon=""):
        payload = "pts_abc"; bot.pending_payments[payload] = {"user_id": uid, "points": points, "stars": stars,
                                                             "coupon": coupon, "created_at": int(time.time())}
        return payload

    async def test_settle_is_idempotent_even_across_restart(self):
        bot.get_user(5)
        self.assertTrue(await bot.settle_payment(5, "CH1", 100, 90, "p"))
        self.assertFalse(await bot.settle_payment(5, "CH1", 100, 90, "p"))
        self.assertEqual(bot.users["5"]["points"], 100); self.assertEqual(self.fake.tables["users"]["5"]["points"], 100)
        await bot.init_storage()                       # إعادة تشغيل: الذاكرة تُحمّل من القاعدة
        self.assertFalse(await bot.settle_payment(5, "CH1", 100, 90, "p"))
        self.assertEqual(bot.users["5"]["points"], 100); self.assertEqual(self.fake.tables["users"]["5"]["points"], 100)

    async def test_db_function_alone_is_idempotent(self):
        a = dict(p_charge_id="C", p_user_id=8, p_points=50, p_stars=45, p_payload="x", p_date=1)
        await bot.store.rpc("credit_payment", a); await bot.store.rpc("credit_payment", a)
        self.assertEqual(self.fake.tables["users"]["8"]["points"], 50)

    async def test_success_pay_credits_once_and_handles_duplicate_update(self):
        payload = self.seed_pending(coupon="SALE")
        bot.coupons["SALE"] = {"discount": 10, "uses": 5, "used": 0}
        u, m = pay_update(5, "CH2", payload, 90)
        await bot.success_pay(u, ctx()); await bot.success_pay(u, ctx())
        self.assertEqual(bot.users["5"]["points"], 100)
        self.assertEqual(bot.coupons["SALE"]["used"], 1)
        self.assertNotIn(payload, bot.pending_payments)
        self.assertEqual(m.reply_text.await_count, 1)
        await bot.flush_dirty()
        self.assertEqual(self.fake.tables["users"]["5"]["points"], 100)
        self.assertEqual(self.fake.rpc_calls, 1)

    async def test_pending_amount_mismatch_is_rejected(self):
        payload = self.seed_pending(); u, m = pay_update(5, "CH3", payload, 1)
        await bot.success_pay(u, ctx())
        self.assertEqual(bot.users.get("5", {}).get("points", 0), 0)

    async def test_db_outage_during_payment_then_auto_recovery_no_double(self):
        payload = self.seed_pending(); bot.get_user(5)
        await bot.save_async("pending_payments", bot.pending_payments)
        u, m = pay_update(5, "CH4", payload, 90); c = ctx()
        self.fake.down = True
        await bot.success_pay(u, c)
        self.assertEqual(bot.users["5"]["points"], 0)               # لم تُضف نقاط ولم يُدّعَ النجاح
        self.assertIn("CH4", bot.unsettled_payments)
        self.assertIn("استلمنا دفعتك", m.reply_text.await_args.args[0])
        c.bot.send_message.assert_awaited()                           # بُلّغ المدير
        await bot.success_pay(u, ctx())                               # تيليجرام أعاد التحديث: لا تكرار
        self.assertEqual(len(bot.unsettled_payments), 1)
        self.fake.down = False
        bot_obj = MagicMock(); bot_obj.send_message = AsyncMock()
        await bot.retry_unsettled(bot_obj); await bot.retry_unsettled(bot_obj)
        self.assertEqual(bot.users["5"]["points"], 100); self.assertEqual(self.fake.tables["users"]["5"]["points"], 100)
        self.assertEqual(bot.unsettled_payments, {}); self.assertNotIn(payload, bot.pending_payments)
        bot_obj.send_message.assert_awaited_once()

    async def test_precheckout_rules(self):
        payload = self.seed_pending()
        def pq(**kw):
            q = MagicMock(); q.invoice_payload = payload; q.from_user = MagicMock(id=5); q.currency = "XTR"
            q.total_amount = 90; q.answer = AsyncMock(); [setattr(q, k, v) for k, v in kw.items()]
            u = MagicMock(); u.pre_checkout_query = q; return u, q
        u, q = pq(); await bot.precheckout(u, ctx()); self.assertTrue(q.answer.await_args.kwargs["ok"])
        u, q = pq(total_amount=1); await bot.precheckout(u, ctx()); self.assertFalse(q.answer.await_args.kwargs["ok"])
        u, q = pq(from_user=MagicMock(id=6)); await bot.precheckout(u, ctx()); self.assertFalse(q.answer.await_args.kwargs["ok"])

    async def test_cleanup_pending_keeps_unsettled(self):
        bot.pending_payments["old"] = {"created_at": 1}; bot.pending_payments["keep"] = {"created_at": 1}
        bot.unsettled_payments["C"] = {"payload": "keep"}
        self.assertTrue(bot.cleanup_pending()); self.assertNotIn("old", bot.pending_payments); self.assertIn("keep", bot.pending_payments)

class T04_Handlers(Base):
    async def test_buy_success_and_persisted(self):
        bot.products["1"] = {"name": "Tool", "points_price": 30, "desc": "d", "file": "FID"}
        bot.get_user(5)["points"] = 100
        u, q = cq_update("buy_1"); c = ctx()
        await bot.buy_tool_q(u, c)
        c.bot.send_document.assert_awaited_once()
        self.assertEqual(bot.users["5"]["points"], 100 - 30 + 20)      # خصم 30 + مكافأة مهمة الشراء 20
        self.assertEqual(len(self.fake.tables["purchases"]["5"]), 1)
        self.assertEqual(self.fake.tables["users"]["5"]["points"], 90)

    async def test_buy_insufficient_and_delivery_failure_keep_balance(self):
        bot.products["1"] = {"name": "Tool", "points_price": 30, "desc": "d", "file": "FID"}
        bot.get_user(5)["points"] = 10
        u, q = cq_update("buy_1"); await bot.buy_tool_q(u, ctx())
        self.assertEqual(bot.users["5"]["points"], 10)
        bot.users["5"]["points"] = 100; c = ctx(); c.bot.send_document.side_effect = RuntimeError("tg down")
        u, q = cq_update("buy_1"); await bot.buy_tool_q(u, c)
        self.assertEqual(bot.users["5"]["points"], 100); self.assertEqual(bot.purchases, {})

    async def test_buy_when_db_down_after_delivery_is_not_reported_as_fully_saved(self):
        bot.products["1"] = {"name": "Tool", "points_price": 30, "desc": "d", "file": "FID"}
        bot.get_user(5)["points"] = 100; await bot.save_async("users", bot.users)
        u, q = cq_update("buy_1"); c = ctx(); self.fake.down = True
        await bot.buy_tool_q(u, c)
        warn = " ".join(str(a.args[0]) for a in q.message.reply_text.await_args_list)
        self.assertIn("تسجيل الطلب", warn)
        self.assertIn("users", bot.dirty); self.assertIn("purchases", bot.dirty)
        self.fake.down = False; await bot.flush_dirty()
        self.assertEqual(self.fake.tables["users"]["5"]["points"], bot.users["5"]["points"])
        self.assertEqual(len(self.fake.tables["purchases"]["5"]), 1)

    async def test_referral_only_for_new_users(self):
        bot.get_user(100)
        u, _ = cq_update("x", uid=200); u.message = msg_obj(); c = ctx(); c.args = ["ref_100"]
        await bot.start(u, c)
        self.assertEqual(bot.users["200"]["referred_by"], "100")
        self.assertEqual(bot.users["100"]["points"], bot.config["referral_reward"])
        self.assertEqual(bot.users["200"]["points"], bot.config["referred_bonus"])
        bot.get_user(300)                                          # مستخدم قديم يحاول استغلال رابط
        u, _ = cq_update("x", uid=300); u.message = msg_obj(); c = ctx(); c.args = ["ref_100"]
        await bot.start(u, c)
        self.assertIsNone(bot.users["300"]["referred_by"]); self.assertEqual(bot.users["300"]["points"], 0)
        self.assertEqual(bot.users["100"]["points"], bot.config["referral_reward"])

    async def test_daily_gift_once_and_persisted(self):
        u, q = cq_update("daily"); await bot.daily_q(u, ctx()); await bot.daily_q(u, ctx())
        self.assertEqual(bot.users["5"]["points"], 20 + 5)              # هدية + مهمة daily مرة واحدة
        self.assertEqual(self.fake.tables["users"]["5"]["points"], 25)

    async def test_rating_validation_and_one_vote(self):
        bot.products["1"] = {"name": "a", "points_price": 1, "desc": ""}
        u, q = cq_update("rate_1_9"); await bot.rate_q(u, ctx()); self.assertNotIn("1", bot.ratings)
        u, q = cq_update("rate_1_4"); await bot.rate_q(u, ctx()); await bot.rate_q(u, ctx())
        self.assertEqual(bot.ratings["1"], [4])

    async def test_coupon_displayed_price_matches_charged_price(self):
        bot.coupons["C99"] = {"discount": 99, "uses": 3, "used": 0}
        u, q = cq_update("x"); u.message = msg_obj("c99"); c = ctx(); c.user_data.update(buy_amount=1, buy_stars=1)
        await bot.coupon_recv(u, c)
        self.assertEqual(c.user_data["buy_stars"], 1)
        self.assertIn("1", u.message.reply_text.await_args_list[0].args[0])

    async def test_long_product_description_still_shown(self):
        bot.products["1"] = {"name": "a", "points_price": 1, "desc": "x" * 2000, "photo": "PH"}
        u, q = cq_update("view_1"); await bot.view_q(u, ctx())
        q.message.reply_photo.assert_awaited_once()
        self.assertNotIn("caption", q.message.reply_photo.await_args.kwargs)
        q.message.reply_text.assert_awaited_once()

    async def test_delete_product_cleans_ratings(self):
        bot.products["3"] = {"name": "a", "points_price": 1, "desc": ""}; bot.ratings.update({"3": [5], "__v_3": [5]})
        await bot.save_async("ratings", bot.ratings)
        u, q = cq_update("del_3", uid=1); await bot.del_confirm(u, ctx())
        self.assertNotIn("3", bot.products); self.assertNotIn("3", bot.ratings); self.assertNotIn("__v_3", bot.ratings)
        self.assertNotIn("3", self.fake.tables["ratings"])

    async def test_add_product_saves_then_notifies_in_background(self):
        bot.get_user(10); bot.get_user(11); bot.users["11"]["banned"] = True
        u = MagicMock(); u.effective_user = MagicMock(id=1); u.effective_chat = MagicMock(id=1)
        u.message = msg_obj("skip"); u.message.photo = None; u.message.document = None; u.message.video = None
        c = ctx(); c.user_data.update(n="P", pr=5, d="D", cat=None)
        r = await bot.add_file(u, c); await asyncio.sleep(0.05)
        self.assertEqual(r, bot.ConversationHandler.END); self.assertIn("1", self.fake.tables["products"])
        called = [a.args[0] for a in c.bot.send_message.await_args_list]
        self.assertIn(10, called); self.assertNotIn(11, called)

    async def test_error_handler_redacts_and_informs_user_on_storage_error(self):
        c = ctx(); c.error = bot.StorageError(f"boom {bot.TOKEN}")
        u = bot.Update(effective_message=msg_obj())
        await bot.error_handler(u, c)
        sent = c.bot.send_message.await_args.args[1]
        self.assertNotIn(bot.TOKEN, sent); self.assertNotIn(bot.TOKEN, bot.recent_errors[-1])
        u.effective_message.reply_text.assert_awaited_once()

class T05_Wiring(unittest.TestCase):
    def test_build_application_and_patterns(self):
        new_env(); app = bot.build_application()
        self.assertTrue(callable(app.cfg["post_init"]) and callable(app.cfg["post_shutdown"]) and app.err)
        convs = [h for h in app.handlers if isinstance(h, ConversationHandler)]
        self.assertEqual(len(convs), 11)
        cbs = [h for h in app.handlers if isinstance(h, CallbackQueryHandler)]
        buy = next(h for h in cbs if h.cb is bot.buy_tool_q)
        self.assertTrue(re.search(buy.pattern, "buy_12")); self.assertFalse(re.search(buy.pattern, "buy_points"))
        for h in cbs:
            if h.pattern: re.compile(h.pattern)
        data = ["my_points","daily","shop","view_1","rate_menu_1","rate_1_3","loyalty_reward","leaderboard","quests",
                "referral","my_purchases","del_product","del_2","list_products","stats","export_csv","flash_sale",
                "tickets_list","admin_panel","back_main","buy_points"]
        for d in data:
            hit = [h for h in app.handlers if isinstance(h, CallbackQueryHandler) and re.search(h.pattern, d)]
            hit += [h for cv in convs for h in cv.entry_points if re.search(h.pattern, d)]
            self.assertTrue(hit, f"no handler for {d}")
        for cmd in ("start","admin","help","setrate","setdaily","setoffers","cancel"):
            self.assertTrue(any(isinstance(h, CommandHandler) and h.cmd == cmd for h in app.handlers), cmd)

    def test_broadcast_does_not_capture_commands(self):
        new_env(); app = bot.build_application()
        conv = [c for c in app.handlers if isinstance(c, ConversationHandler) and bot.BROADCAST_MSG in c.states][0]
        flt = conv.states[bot.BROADCAST_MSG][0].flt
        self.assertFalse(flt({"text": "/cancel"})); self.assertTrue(flt({"text": "hello"})); self.assertTrue(flt({"photo": [1]}))

    def test_requires_token_and_supabase(self):
        old = bot.TOKEN; bot.TOKEN = ""
        with self.assertRaises(RuntimeError): bot.build_application()
        bot.TOKEN = old

class T06_Migrate(Base):
    async def test_migration_never_overwrites_existing_rows(self):
        bot.F("users").write_text(json.dumps({"1": {"points": 5}, "2": {"points": 7}}), encoding="utf-8")
        bot.F("products").write_text(json.dumps({"9": {"name": "old"}}), encoding="utf-8")
        self.fake.tables["users"]["1"] = {"points": 999}
        rc = await bot.migrate_local_to_supabase()
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake.tables["users"]["1"]["points"], 999)
        self.assertEqual(self.fake.tables["users"]["2"]["points"], 7)
        self.assertEqual(self.fake.tables["products"]["9"]["name"], "old")
        os.remove(bot.F("users")); os.remove(bot.F("products"))

ConversationHandler, CallbackQueryHandler, CommandHandler = tgx.ConversationHandler, tgx.CallbackQueryHandler, tgx.CommandHandler

if __name__ == "__main__":
    unittest.main(verbosity=2)
