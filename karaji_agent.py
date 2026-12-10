"""
مدیر هوشمند کرجی مارکت (فروشگاه میکسینی) — Mixin API v4
------------------------------------------------------------
نصب:   pip install requests openai
متغیرهای محیطی:
  SHOP_URL=https://karajimarket.ir
  MIXIN_API_KEY=...            (کلید API از پنل میکسین)
  LLM_API_KEY=...  LLM_BASE_URL=...(هر سرویس سازگار با OpenAI)  LLM_MODEL=gpt-4o-mini
  ALERT_TOKEN=...  ALERT_CHAT_ID=...   (ربات «بله» برای هشدار؛ اختیاری)
  ALERT_API=https://tapi.bale.ai       (برای تلگرام: https://api.telegram.org)

اجرا:
  python karaji_agent.py monitor          # نگهبان ۲۴ ساعته: هر ۱۰ دقیقه چک می‌کند و هشدار می‌دهد
  python karaji_agent.py chat             # گفتگو به فارسی؛ هر تغییر قبل از اجرا تأیید می‌خواهد
  python karaji_agent.py audit            # گزارش کامل مشکلات محصولات و سئو
  python karaji_agent.py seo [--id 12] [--apply]
  python karaji_agent.py price --percent 8 [--category 15] [--apply]
بدون --apply فقط پیش‌نمایش است و چیزی در سایت عوض نمی‌شود.
"""
import os, sys, json, re, time, ssl, socket, argparse
from datetime import datetime, timedelta, timezone
import requests
from openai import OpenAI


def env(name, default=None):
    v = os.getenv(name, default)
    if v is None:
        sys.exit(f"متغیر {name} تنظیم نشده است.")
    return v


SHOP = env("SHOP_URL", "https://karajimarket.ir").rstrip("/")
HEAD = {"Authorization": f"Api-Key {env('MIXIN_API_KEY')}"}
_LLM_KEY = os.getenv("LLM_API_KEY") or ""
llm = OpenAI(api_key=_LLM_KEY, base_url=os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1") if _LLM_KEY else None
MODEL = os.getenv("LLM_MODEL") or "gpt-4o-mini"
STATE_FILE = "agent_state.json"


# ---------------- Mixin API ----------------
def api(method, path, retries=3, **kw):
    for i in range(retries):
        try:
            r = requests.request(method, f"{SHOP}/api/v4/{path}", headers=HEAD, timeout=60, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and i < retries - 1:
                time.sleep(5 * (i + 1)); continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {path} → {r.status_code}: {r.text[:300]}")
            return r.json() if r.text else {}
        except requests.RequestException:
            if i == retries - 1: raise
            time.sleep(5 * (i + 1))


def items(path, **params):
    page = 1
    while True:
        res = api("GET", path, params={"page": page, "page_size": 100, **params})
        yield from res.get("data", [])
        if not res.get("pagination", {}).get("has_next"):
            return
        page += 1


def product(pid):
    return api("GET", f"products/{pid}/")["data"]


# ---------------- LLM ----------------
def ask_json(system, user):
    if llm is None:
        sys.exit("کلید هوش مصنوعی (LLM_API_KEY) تنظیم نشده است.")
    r = llm.chat.completions.create(
        model=MODEL, temperature=0.3, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
    return json.loads(r.choices[0].message.content)


def plain(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


# ---------------- هشدار ----------------
def alert(msg):
    print(f"[{datetime.now():%H:%M}] {msg}")
    tok, chat = os.getenv("ALERT_TOKEN"), os.getenv("ALERT_CHAT_ID")
    if tok and chat:
        base = os.getenv("ALERT_API", "https://tapi.bale.ai")
        try:
            requests.post(f"{base}/bot{tok}/sendMessage", json={"chat_id": chat, "text": msg[:4000]}, timeout=20)
        except requests.RequestException as e:
            print("ارسال هشدار نشد:", e)


def load_state():
    try:
        return json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        return {"seen": []}


def save_state(s):
    s["seen"] = s["seen"][-5000:]
    json.dump(s, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


def once(state, key, msg):
    """هر مشکل فقط یک بار هشدار داده شود."""
    if key not in state["seen"]:
        state["seen"].append(key)
        alert(msg)


# ---------------- سلامت فنی سایت ----------------
def site_health():
    problems = []
    host = SHOP.split("//")[1].split("/")[0]
    for path in ("/", "/sitemap.xml", "/robots.txt"):
        try:
            t = time.time()
            r = requests.get(SHOP + path, timeout=30, headers={"User-Agent": "KarajiMonitor/1.0"})
            dt = time.time() - t
            if r.status_code != 200:
                problems.append(f"⛔ {path} کد {r.status_code} داد")
            elif path == "/" and dt > 4:
                problems.append(f"🐢 صفحه اصلی کند است: {dt:.1f} ثانیه")
        except requests.RequestException as e:
            problems.append(f"⛔ سایت در دسترس نیست ({path}): {type(e).__name__}")
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=15) as s, ctx.wrap_socket(s, server_hostname=host) as ss:
            exp = datetime.strptime(ss.getpeercert()["notAfter"], "%b %d %H:%M:%S %Y %Z")
            days = (exp - datetime.utcnow()).days
            if days < 14:
                problems.append(f"🔒 گواهی SSL تا {days} روز دیگر منقضی می‌شود")
    except Exception as e:
        problems.append(f"🔒 مشکل SSL: {e}")
    return problems


# ---------------- بررسی محصولات ----------------
def product_issues(p):
    out = []
    if p.get("available") and not p.get("price") and not p.get("has_variants"):
        out.append("موجود است ولی قیمت ندارد")
    if not p.get("default_image") and not p.get("images"):
        out.append("عکس ندارد")
    if not p.get("seo_title"):
        out.append("عنوان سئو ندارد")
    if not p.get("seo_description"):
        out.append("توضیح متای سئو ندارد")
    if p.get("compare_at_price") and p.get("price") and p["compare_at_price"] <= p["price"]:
        out.append("قیمت قبل از تخفیف کمتر یا مساوی قیمت فعلی است")
    return out


def cmd_audit(a=None):
    names, report = {}, []
    for p in items("products/"):
        iss = product_issues(p)
        key = (p.get("name") or "").strip()
        if key in names:
            iss.append(f"نام تکراری با محصول #{names[key]}")
        names[key] = p["id"]
        if iss:
            report.append(f"#{p['id']} {p['name']}: " + "، ".join(iss))
    print("\n".join(report) or "مشکلی پیدا نشد ✔")
    return report


# ---------------- سئو ----------------
SEO_SYS = """تو متخصص سئوی فروشگاه اینترنتی فارسی «کرجی مارکت» (لوازم خانگی، قهوه، لوازم جانبی موبایل) هستی.
فقط JSON با این کلیدها برگردان:
seo_title (۴۵ تا ۶۰ کاراکتر، کلمه کلیدی اصلی اول + «کرجی مارکت»),
seo_description (۱۲۰ تا ۱۵۵ کاراکتر، با دعوت به خرید),
description (HTML کامل: پاراگراف معرفی، <h2>ویژگی‌ها</h2> با <ul>، <h2>مناسب چه کسانی است</h2>، <h2>سؤالات متداول</h2> با ۳ سؤال و جواب),
tags (۳ تا ۶ برچسب فارسی).
هیچ مشخصه‌ی فنی، گارانتی یا عددی را که در داده نیست از خودت نساز؛ اگر داده کم است، کلی ولی درست بنویس.
توضیحات فعلی محصول را حفظ و کامل کن، حذف نکن."""


def seo_fields(p):
    data = {"name": p.get("name"), "english_name": p.get("english_name"),
            "category": (p.get("main_category") or {}).get("name"),
            "brand": (p.get("brand") or {}).get("name") if isinstance(p.get("brand"), dict) else p.get("brand"),
            "price_toman": p.get("price"), "guarantee": p.get("guarantee"),
            "attributes": p.get("main_attributes"), "description": plain(p.get("description"))[:3000]}
    s = ask_json(SEO_SYS, json.dumps(data, ensure_ascii=False, default=str))
    old_tags = {t["value"] for t in p.get("tags", [])}
    return {"seo_title": s["seo_title"][:70], "seo_description": s["seo_description"][:170],
            "description": s["description"],
            "tags": [{"value": t} for t in s.get("tags", []) if t not in old_tags]}


def cmd_seo(a):
    ids = [a.id] if a.id else [p["id"] for p in items("products/") if not (p.get("seo_title") and p.get("seo_description"))]
    for pid in ids:
        p = product(pid)
        f = seo_fields(p)
        print(f"\n#{pid} {p['name']}\n  عنوان: {f['seo_title']}\n  متا: {f['seo_description']}")
        if a.apply:
            api("PATCH", f"products/{pid}/", json=f)
            print("  ✔ اعمال شد")


# ---------------- قیمت ----------------
def cmd_price(a):
    params = {"category_id": a.category} if a.category else {}
    for p in items("products/", **params):
        if not p.get("price") or p.get("has_variants"):
            continue
        new = int(round(p["price"] * (1 + a.percent / 100) / a.round) * a.round)
        print(f"#{p['id']} {p['name']}: {p['price']:,} → {new:,} تومان")
        if a.apply:
            api("PATCH", f"products/{p['id']}/", json={"price": new})


# ---------------- نگهبان ۲۴ ساعته ----------------
REPLY_SYS = """تو پشتیبان مؤدب «کرجی مارکت» هستی. برای دیدگاه مشتری یک پاسخ کوتاه، گرم و دقیق فارسی بنویس.
وعده‌ی قیمت، تخفیف یا زمان ارسال نده. اگر سؤال فنی است و جوابش را نمی‌دانی، بگو همکاران پیگیری می‌کنند. JSON: {"reply": "..."}"""


def monitor_cycle(state, a):
    # ۱) سلامت فنی
    for prob in site_health():
        once(state, f"site:{prob[:40]}:{datetime.now():%Y%m%d%H}", f"🚨 کرجی مارکت\n{prob}")

    # ۲) سفارش‌های جدید و سفارش‌های مانده
    for o in items("orders/", status=["processing"]):
        once(state, f"order:{o['id']}", f"🛒 سفارش جدید #{o.get('order_id', o['id'])}\n{o.get('customer_name')} {o.get('customer_phone')}\nمبلغ: {o.get('final_price'):,} تومان")
        try:
            created = datetime.fromisoformat(str(o["creation_date"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - created > timedelta(hours=a.late_hours):
                once(state, f"late:{o['id']}", f"⏰ سفارش #{o.get('order_id', o['id'])} بیش از {a.late_hours} ساعت در حال پردازش مانده")
        except Exception:
            pass

    # ۳) دیدگاه‌های تأییدنشده + پیش‌نویس پاسخ
    for c in items("product-comments/", confirmed=False):
        if f"cm:{c['id']}" in state["seen"]:
            continue
        if llm is None:
            reply = "(پیش‌نویس خودکار غیرفعال است؛ کلید هوش مصنوعی تنظیم نشده)"
        else:
            try:
                reply = ask_json(REPLY_SYS, f"محصول: {c.get('product_name')}\nدیدگاه: {c.get('text')}")["reply"]
            except Exception as e:
                reply = f"(ساخت پیش‌نویس نشد: {e})"
        state.setdefault("drafts", {})[str(c["id"])] = {"product_id": c["product_id"], "text": reply}
        once(state, f"cm:{c['id']}", f"💬 دیدگاه جدید روی {c.get('product_name')}:\n«{c.get('text')}»\n\nپیش‌نویس پاسخ:\n{reply}\n\nبرای ارسال: python karaji_agent.py chat ← «پاسخ دیدگاه {c['id']} را بفرست»")

    # ۴) مشکلات محصولات (روزی یک بار)
    today = f"{datetime.now():%Y%m%d}"
    if state.get("audit_day") != today:
        state["audit_day"] = today
        rep = cmd_audit()
        if rep:
            alert(f"📋 گزارش روزانه محصولات: {len(rep)} مورد\n" + "\n".join(rep[:25]))


def cmd_check(a):
    """یک دور بررسی (برای اجرای زمان‌بندی‌شده در GitHub Actions)."""
    state = load_state()
    try:
        monitor_cycle(state, a)
    except Exception as e:
        alert(f"⚠️ خطا در بررسی: {e}")
    save_state(state)


def cmd_monitor(a):
    alert("✅ نگهبان کرجی مارکت روشن شد")
    state = load_state()
    while True:
        try:
            monitor_cycle(state, a)
        except Exception as e:
            once(state, f"err:{type(e).__name__}:{datetime.now():%Y%m%d%H}", f"⚠️ خطا در چرخه‌ی بررسی: {e}")
        save_state(state)
        time.sleep(a.every * 60)


# ---------------- حالت گفتگو ----------------
def tool(name, desc, props, req=()):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": list(req)}}}


TOOLS = [
    tool("search_products", "جستجوی محصولات", {"search": {"type": "string"}}),
    tool("get_product", "جزئیات کامل یک محصول", {"id": {"type": "integer"}}, ["id"]),
    tool("update_product", "تغییر محصول. فیلدها: name, price (تومان), compare_at_price, available, stock, description, seo_title, seo_description, guarantee",
         {"id": {"type": "integer"}, "fields": {"type": "object"}}, ["id", "fields"]),
    tool("seo_product", "نوشتن سئو و توضیحات کامل برای یک محصول", {"id": {"type": "integer"}}, ["id"]),
    tool("list_orders", "لیست سفارش‌ها", {"status": {"type": "string", "description": "processing|shipping|finished|canceled"}}),
    tool("set_order_status", "تغییر وضعیت سفارش",
         {"id": {"type": "integer"}, "status": {"type": "string", "enum": ["processing", "shipping", "finished", "canceled"]}}, ["id", "status"]),
    tool("list_comments", "دیدگاه‌های تأییدنشده با پیش‌نویس پاسخ", {}),
    tool("reply_comment", "ارسال پاسخ به دیدگاه",
         {"comment_id": {"type": "integer"}, "product_id": {"type": "integer"}, "text": {"type": "string"}}, ["comment_id", "product_id", "text"]),
    tool("sales_summary", "خلاصه فروش بین دو تاریخ میلادی YYYY-MM-DD",
         {"from_date": {"type": "string"}, "to_date": {"type": "string"}}, ["from_date", "to_date"]),
    tool("site_check", "بررسی سلامت فنی سایت", {}),
    tool("audit", "لیست مشکلات همه‌ی محصولات", {}),
]
WRITES = {"update_product", "seo_product", "set_order_status", "reply_comment"}


def run_tool(n, x):
    if n == "search_products":
        return [{k: p.get(k) for k in ("id", "name", "price", "available", "stock_number")}
                for p in api("GET", "products/", params={"search": x.get("search", ""), "page_size": 20})["data"]]
    if n == "get_product":
        p = product(x["id"]); p["description"] = plain(p.get("description"))[:1500]
        return {k: p.get(k) for k in ("id", "name", "price", "compare_at_price", "available", "stock",
                                      "guarantee", "seo_title", "seo_description", "description", "main_category")}
    if n == "update_product":
        return api("PATCH", f"products/{x['id']}/", json=x["fields"]).get("message", "ok")
    if n == "seo_product":
        return api("PATCH", f"products/{x['id']}/", json=seo_fields(product(x["id"]))).get("message", "ok")
    if n == "list_orders":
        return [{k: o.get(k) for k in ("id", "order_id", "customer_name", "status_display", "final_price", "creation_date_display")}
                for o in api("GET", "orders/", params={"status": [x["status"]] if x.get("status") else None, "page_size": 30})["data"]]
    if n == "set_order_status":
        return api("PATCH", f"order-process/{x['id']}/status/", json={"status": x["status"], "return_stock": x["status"] == "canceled"})
    if n == "list_comments":
        drafts = load_state().get("drafts", {})
        return [{**{k: c.get(k) for k in ("id", "product_id", "product_name", "text")}, "draft": drafts.get(str(c["id"]), {}).get("text")}
                for c in api("GET", "product-comments/", params={"confirmed": False, "page_size": 30})["data"]]
    if n == "reply_comment":
        return api("POST", "product-comments/reply/", json={"product_id": x["product_id"], "parent_id": x["comment_id"],
                                                          "text": x["text"], "confirmed": True})
    if n == "sales_summary":
        return api("GET", "reports/order/summary/", params={"from_date": x["from_date"], "to_date": x["to_date"]})
    if n == "site_check":
        return site_health() or ["همه چیز سالم است"]
    if n == "audit":
        return cmd_audit()[:60]


SYS = f"""تو مدیر هوشمند فروشگاه «کرجی مارکت» ({SHOP}) روی میکسین هستی و فارسی ساده و کوتاه جواب می‌دهی.
امروز {datetime.now():%Y-%m-%d} است. همه‌ی اطلاعات را با ابزارها از سایت بخوان و هیچ عددی را حدس نزن.
قیمت‌ها به تومان است. قبل از هر تغییر دقیقاً بگو چه چیزی از چه مقداری به چه مقداری عوض می‌شود."""


def cmd_chat(a):
    msgs = [{"role": "system", "content": SYS}]
    while True:
        try:
            u = input("\nشما: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not u:
            continue
        msgs.append({"role": "user", "content": u})
        while True:
            m = llm.chat.completions.create(model=MODEL, messages=msgs, tools=TOOLS).choices[0].message
            msgs.append(m.model_dump(exclude_none=True))
            if not m.tool_calls:
                print("\nدستیار:", m.content); break
            for c in m.tool_calls:
                x = json.loads(c.function.arguments or "{}")
                if c.function.name in WRITES and input(f"⚠️ {c.function.name} {json.dumps(x, ensure_ascii=False)[:300]}\nاجرا شود؟ (y/n) ").lower() != "y":
                    res = "کاربر اجازه نداد"
                else:
                    try:
                        res = run_tool(c.function.name, x)
                    except Exception as e:
                        res = f"خطا: {e}"
                msgs.append({"role": "tool", "tool_call_id": c.id, "content": json.dumps(res, ensure_ascii=False, default=str)[:8000]})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("monitor"); s.add_argument("--every", type=int, default=10, help="دقیقه")
    s.add_argument("--late-hours", type=int, default=24)
    s = sp.add_parser("check"); s.add_argument("--late-hours", type=int, default=24)
    sp.add_parser("chat"); sp.add_parser("audit")
    s = sp.add_parser("seo"); s.add_argument("--id", type=int); s.add_argument("--apply", action="store_true")
    s = sp.add_parser("price"); s.add_argument("--percent", type=float, required=True)
    s.add_argument("--category", type=int); s.add_argument("--round", type=int, default=1000)
    s.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    {"monitor": cmd_monitor, "check": cmd_check, "chat": cmd_chat, "audit": cmd_audit, "seo": cmd_seo, "price": cmd_price}[a.cmd](a)
