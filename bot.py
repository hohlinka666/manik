#!/usr/bin/env python3
"""
Telegram-бот для записи клиентов (мастера, студии, любые услуги по записи).

Только стандартная библиотека Python 3.8+.

Переменные окружения:
  BOT_TOKEN   токен от @BotFather (обязательно)
  ADMIN_IDS   Telegram ID администраторов через запятую (обязательно для админ-панели)
  DB_PATH     путь к файлу базы SQLite (по умолчанию bookings.db рядом с ботом)
  TZ_OFFSET   часовой пояс по умолчанию, UTC+N (потом меняется в админ-панели)

Всё остальное (график, услуги, тексты, параметры) настраивается в самом боте: /admin
"""
import copy
import html
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env_file(path):
    """Читает .env (для локального запуска). Уже заданные переменные не перезаписывает."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env_file(os.path.join(BASE_DIR, ".env"))


def parse_ids(s):
    return [int(x) for x in re.split(r"[,\s;]+", s or "") if x.strip().lstrip("-").isdigit()]


DB_PATH = os.environ.get("DB_PATH") or os.environ.get("BOT_DB") or os.path.join(BASE_DIR, "bookings.db")
ADMIN_IDS = parse_ids(os.environ.get("ADMIN_IDS") or os.environ.get("OWNER_IDS"))

log = logging.getLogger("booking-bot")

CFG = {}
TZ = timezone.utc
STATE = {}  # user_id -> состояние диалога
DB_LOCK = threading.RLock()

DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WD_FULL = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]

BTN_BOOK = "📅 Записаться"
BTN_MY = "🗂 Мои записи"
BTN_PRICE = "💰 Прайс"
BTN_INFO = "ℹ️ Контакты и вопросы"
BTN_ADMIN = "⚙️ Админ-панель"
BTN_CANCEL = "❌ Отмена"
MENU_BUTTONS = (BTN_BOOK, BTN_MY, BTN_PRICE, BTN_INFO, BTN_ADMIN)

MENU = {
    "keyboard": [[{"text": BTN_BOOK}],
                 [{"text": BTN_MY}, {"text": BTN_PRICE}],
                 [{"text": BTN_INFO}]],
    "resize_keyboard": True,
}
MENU_ADMIN = {"keyboard": MENU["keyboard"] + [[{"text": BTN_ADMIN}]], "resize_keyboard": True}


def _default_tz():
    try:
        return float(os.environ.get("TZ_OFFSET", "3"))
    except ValueError:
        return 3.0


DEFAULTS = {
    "business_name": "Студия красоты",
    "currency": "₽",
    "utc_offset_hours": _default_tz(),
    "slot_step_minutes": 30,
    "buffer_minutes": 0,
    "days_ahead": 14,
    "min_lead_hours": 2,
    "max_active_per_client": 3,
    "ask_phone": True,
    "reminder_hours_before": [24, 2],
    "work_hours": {"mon": "10:00-19:00", "tue": "10:00-19:00", "wed": "10:00-19:00",
                   "thu": "10:00-19:00", "fri": "10:00-19:00", "sat": "10:00-16:00",
                   "sun": None},
    "welcome": "Здравствуйте! Это бот записи «{business_name}». Выберите удобное время за минуту, "
               "без переписки. Выберите действие в меню ниже.",
    "contacts": "",
    "faq": [],
    # примеры услуг: отредактируйте их в /admin → Услуги
    "services": [
        {"id": 1, "name": "Маникюр классический", "price": 1500, "duration": 60},
        {"id": 2, "name": "Маникюр + покрытие гель-лак", "price": 2200, "duration": 90},
        {"id": 3, "name": "Педикюр", "price": 2500, "duration": 90},
    ],
}

# параметры, которые меняются в админ-панели: ключ -> (название, тип, минимум, максимум)
PARAMS = {
    "slot_step_minutes": ("Шаг времени записи (мин)", int, 5, 240),
    "buffer_minutes": ("Пауза между клиентами (мин)", int, 0, 240),
    "min_lead_hours": ("Записаться не позже чем за (часов)", int, 0, 168),
    "days_ahead": ("Запись открыта на (дней вперёд)", int, 1, 120),
    "max_active_per_client": ("Макс. записей у одного клиента", int, 1, 20),
    "utc_offset_hours": ("Часовой пояс (UTC+)", float, -12, 14),
    "reminder_hours_before": ("Напоминания за (часов)", list, 0, 168),
}


# ───────────────────────── база данных и настройки ─────────────────────────

def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with DB_LOCK:
        conn = db()
        try:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS bookings(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT, name TEXT, phone TEXT,
                service TEXT NOT NULL,
                price TEXT,
                start_ts INTEGER NOT NULL,
                end_ts INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                reminded TEXT NOT NULL DEFAULT '',
                created_ts INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_b_time ON bookings(start_ts, status);
            CREATE TABLE IF NOT EXISTS days_off(day TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            conn.commit()
        finally:
            conn.close()


def q(sql, args=(), one=False):
    with DB_LOCK:
        conn = db()
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    if one:
        return rows[0] if rows else None
    return rows


def ex(sql, args=()):
    with DB_LOCK:
        conn = db()
        try:
            cur = conn.execute(sql, args)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def load_settings():
    global CFG, TZ
    merged = copy.deepcopy(DEFAULTS)
    for r in q("SELECT key, value FROM settings"):
        try:
            merged[r["key"]] = json.loads(r["value"])
        except ValueError:
            log.warning("Не удалось прочитать настройку %s", r["key"])
    wh = dict(DEFAULTS["work_hours"])
    wh.update(merged.get("work_hours") or {})
    merged["work_hours"] = wh
    CFG = merged
    TZ = timezone(timedelta(hours=float(CFG["utc_offset_hours"])))


def save_setting(key, value):
    global TZ
    ex("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, json.dumps(value, ensure_ascii=False)))
    CFG[key] = value
    if key == "utc_offset_hours":
        TZ = timezone(timedelta(hours=float(value)))


def get_service(sid):
    for s in CFG["services"]:
        if s["id"] == int(sid):
            return s
    raise KeyError(sid)


# ───────────────────────── время и форматирование ─────────────────────────

def parse_hm(s):
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def parse_window(spec):
    a, b = spec.split("-")
    return parse_hm(a), parse_hm(b)


def now():
    return datetime.now(TZ)


def ts_of(dt):
    return int(dt.timestamp())


def from_ts(ts):
    return datetime.fromtimestamp(ts, TZ)


def fmt_date(d):
    return f"{d.day} {MONTHS[d.month - 1]}, {WD[d.weekday()]}"


def fmt_dt(dt):
    return f"{fmt_date(dt)} в {dt:%H:%M}"


def esc(s):
    return html.escape(str(s if s is not None else ""), quote=False)


def fmt_price(svc):
    p = svc.get("price")
    if p is None or p == "":
        return ""
    if isinstance(p, (int, float)):
        return f"{p} {CFG['currency']}"
    return str(p)


def svc_line(s):
    price = fmt_price(s)
    return f"{s['name']} - {price}, {s['duration']} мин" if price else f"{s['name']}, {s['duration']} мин"


# ───────────────────────── записи и слоты ─────────────────────────

def create_booking(user, svc, start_ts, phone):
    """Атомарно проверяет, что время свободно, и создаёт запись. None, если занято."""
    occupied_end = start_ts + (svc["duration"] + CFG["buffer_minutes"]) * 60
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Клиент"
    with DB_LOCK:
        conn = db()
        try:
            clash = conn.execute(
                "SELECT 1 FROM bookings WHERE status='active' AND start_ts<? AND end_ts>?",
                (occupied_end, start_ts)).fetchone()
            if clash:
                return None
            cur = conn.execute(
                "INSERT INTO bookings(user_id,username,name,phone,service,price,start_ts,end_ts,created_ts)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (user["id"], user.get("username"), name, phone, svc["name"],
                 fmt_price(svc), start_ts, occupied_end, ts_of(now())))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def day_window(d):
    if q("SELECT 1 FROM days_off WHERE day=?", (d.isoformat(),), one=True):
        return None
    spec = CFG["work_hours"].get(DAY_KEYS[d.weekday()])
    if not spec:
        return None
    return parse_window(spec)


def free_slots(d, duration):
    win = day_window(d)
    if not win:
        return []
    start_m, end_m = win
    step = max(5, int(CFG["slot_step_minutes"]))
    occupied = duration + int(CFG["buffer_minutes"])
    earliest = now() + timedelta(hours=CFG["min_lead_hours"])
    day0 = datetime(d.year, d.month, d.day, tzinfo=TZ)
    busy = q("SELECT start_ts,end_ts FROM bookings WHERE status='active' AND end_ts>? AND start_ts<?",
             (ts_of(day0), ts_of(day0 + timedelta(days=1))))
    out = []
    m = start_m
    while m + duration <= end_m:
        s = day0 + timedelta(minutes=m)
        e = s + timedelta(minutes=occupied)
        if s >= earliest and not any(ts_of(s) < be and ts_of(e) > bs for bs, be in busy):
            out.append(s)
        m += step
    return out


# ───────────────────────── Telegram API ─────────────────────────

def api(method, **params):
    params = {k: v for k, v in params.items() if v is not None}
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/{method}"
    req = urllib.request.Request(url, data=json.dumps(params).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    timeout = int(params.get("timeout", 0)) + 20
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            res = json.load(e)
        except Exception:
            res = {"ok": False, "description": str(e)}
    if not res.get("ok"):
        log.warning("Telegram %s: %s", method, res.get("description"))
    return res


def plain(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def send(chat_id, text, markup=None):
    try:
        res = api("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True, reply_markup=markup)
        if not res.get("ok") and "parse entities" in str(res.get("description", "")):
            res = api("sendMessage", chat_id=chat_id, text=plain(text),
                      disable_web_page_preview=True, reply_markup=markup)
        return res
    except Exception as e:
        log.warning("sendMessage не удалось: %s", e)
        return {"ok": False}


def edit(chat_id, mid, text, markup=None):
    try:
        res = api("editMessageText", chat_id=chat_id, message_id=mid, text=text, parse_mode="HTML",
                  disable_web_page_preview=True, reply_markup=markup)
        if not res.get("ok") and "parse entities" in str(res.get("description", "")):
            res = api("editMessageText", chat_id=chat_id, message_id=mid, text=plain(text),
                      disable_web_page_preview=True, reply_markup=markup)
        return res
    except Exception as e:
        log.warning("editMessageText не удалось: %s", e)
        return {"ok": False}


def show(chat_id, mid, text, markup=None):
    if mid:
        return edit(chat_id, mid, text, markup)
    return send(chat_id, text, markup)


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(rows):
    return {"inline_keyboard": rows}


def chunk(items, n):
    return [items[i:i + n] for i in range(0, len(items), n)]


def is_admin(uid):
    return uid in ADMIN_IDS


def menu(chat_id):
    return MENU_ADMIN if is_admin(chat_id) else MENU


def notify_admins(text, markup=None):
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS пуст, уведомление администратору не отправлено")
    for aid in ADMIN_IDS:
        send(aid, text, markup)


# ───────────────────────── сценарий клиента ─────────────────────────

def show_services(chat_id, mid=None):
    rows = []
    for s in CFG["services"]:
        price = fmt_price(s)
        label = f"{s['name']} - {price}" if price else s["name"]
        rows.append([btn(label, f"s:{s['id']}")])
    show(chat_id, mid, "Выберите услугу:", kb(rows))


def show_days(chat_id, mid, sid):
    svc = get_service(sid)
    today = now().date()
    buttons = []
    for i in range(int(CFG["days_ahead"]) + 1):
        d = today + timedelta(days=i)
        if free_slots(d, svc["duration"]):
            buttons.append(btn(f"{d:%d.%m} {WD[d.weekday()]}", f"d:{sid}:{d:%Y%m%d}"))
    back = [btn("◀️ Назад", "back")]
    if not buttons:
        show(chat_id, mid, "К сожалению, свободных окошек на ближайшее время нет. "
                           "Загляните позже или свяжитесь с нами напрямую.", kb([back]))
        return
    show(chat_id, mid, f"<b>{esc(svc['name'])}</b>\nВыберите дату:", kb(chunk(buttons, 3) + [back]))


def show_times(chat_id, mid, sid, d):
    svc = get_service(sid)
    slots = free_slots(d, svc["duration"])
    back = [btn("◀️ Другая дата", f"s:{sid}")]
    if not slots:
        show(chat_id, mid, "На этот день свободного времени уже нет. Выберите другую дату.", kb([back]))
        return
    buttons = [btn(f"{s:%H:%M}", f"t:{sid}:{d:%Y%m%d}:{s:%H%M}") for s in slots]
    show(chat_id, mid, f"<b>{esc(svc['name'])}</b>, {fmt_date(d)}\nВыберите время:",
         kb(chunk(buttons, 4) + [back]))


def active_count(uid):
    row = q("SELECT COUNT(*) AS c FROM bookings WHERE user_id=? AND status='active' AND start_ts>?",
            (uid, ts_of(now())), one=True)
    return row["c"]


def choose_time(cb, sid, d, hhmm):
    chat_id = cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    uid = cb["from"]["id"]
    svc = get_service(sid)
    start = datetime(d.year, d.month, d.day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=TZ)
    if start not in free_slots(d, svc["duration"]):
        show(chat_id, mid, "Это время только что заняли. Выберите другое:")
        show_times(chat_id, None, sid, d)
        return
    if active_count(uid) >= int(CFG["max_active_per_client"]):
        show(chat_id, mid, "У вас уже максимальное число активных записей. "
                           "Отмените одну из них в разделе «Мои записи», чтобы записаться снова.")
        return
    STATE[uid] = {"step": "phone", "service": sid, "start": ts_of(start)}
    if not CFG["ask_phone"]:
        show(chat_id, mid, "Оформляю запись…")
        finalize(cb["from"], chat_id, "")
        return
    show(chat_id, mid, f"<b>{esc(svc['name'])}</b>\n{fmt_dt(start)}")
    send(chat_id, "Оставьте номер телефона для связи: нажмите кнопку ниже или напишите номер сообщением.",
         {"keyboard": [[{"text": "📱 Отправить мой номер", "request_contact": True}], [{"text": BTN_CANCEL}]],
          "resize_keyboard": True, "one_time_keyboard": True})


def finalize(user, chat_id, phone):
    st = STATE.pop(user["id"], None)
    if not st:
        send(chat_id, "Не нашёл начатую запись. Нажмите «Записаться», чтобы начать заново.", menu(chat_id))
        return
    try:
        svc = get_service(st["service"])
    except KeyError:
        send(chat_id, "Список услуг изменился. Пожалуйста, начните запись заново.", menu(chat_id))
        return
    start_ts = st["start"]
    bid = create_booking(user, svc, start_ts, phone)
    if not bid:
        send(chat_id, "Это время только что заняли. Выберите другое.", menu(chat_id))
        show_services(chat_id)
        return
    start = from_ts(start_ts)
    price = fmt_price(svc)
    text = (f"✅ Вы записаны!\n\n<b>{esc(svc['name'])}</b>\n🗓 {fmt_dt(start)}"
            f"\n⏱ {svc['duration']} мин" + (f"\n💰 {esc(price)}" if price else ""))
    if CFG["contacts"]:
        text += f"\n\n{CFG['contacts']}"
    text += "\n\nНапомним о визите заранее. Отменить запись можно в разделе «Мои записи»."
    send(chat_id, text, menu(chat_id))

    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Клиент"
    uname = f" (@{esc(user['username'])})" if user.get("username") else ""
    admin_text = (f"🆕 <b>Новая запись #{bid}</b>\n"
                  f"<a href=\"tg://user?id={user['id']}\">{esc(name)}</a>{uname}\n"
                  f"📞 {esc(phone) or 'не указан'}\n"
                  f"{esc(svc['name'])}{(' - ' + esc(price)) if price else ''}\n"
                  f"🗓 {fmt_dt(start)}")
    notify_admins(admin_text, kb([[btn("Отменить запись", f"oc:{bid}")]]))


def handle_phone(m, st):
    uid = m["from"]["id"]
    chat_id = m["chat"]["id"]
    text = (m.get("text") or "").strip()
    if text == BTN_CANCEL:
        STATE.pop(uid, None)
        send(chat_id, "Запись отменена. Возвращаю в меню.", menu(chat_id))
        return
    phone = None
    if m.get("contact"):
        phone = m["contact"].get("phone_number")
    elif 10 <= len(re.sub(r"\D", "", text)) <= 15:
        phone = text
    if not phone:
        send(chat_id, "Не получилось распознать номер. Напишите его в формате +79991234567 "
                      "или нажмите кнопку «Отправить мой номер».")
        return
    finalize(m["from"], chat_id, phone)


def show_my(chat_id, uid):
    rows = q("SELECT * FROM bookings WHERE user_id=? AND status='active' AND start_ts>? ORDER BY start_ts",
             (uid, ts_of(now())))
    if not rows:
        send(chat_id, "У вас нет предстоящих записей. Нажмите «Записаться», чтобы выбрать время.", menu(chat_id))
        return
    for b in rows:
        send(chat_id, f"<b>{esc(b['service'])}</b>\n🗓 {fmt_dt(from_ts(b['start_ts']))}",
             kb([[btn("Отменить запись", f"c:{b['id']}")]]))


def show_price(chat_id):
    lines = ["<b>Услуги и цены</b>\n"]
    for s in CFG["services"]:
        price = fmt_price(s)
        lines.append(f"• {esc(s['name'])} - {esc(price)} ({s['duration']} мин)" if price
                     else f"• {esc(s['name'])} ({s['duration']} мин)")
    send(chat_id, "\n".join(lines), menu(chat_id))


def show_info(chat_id):
    text = CFG["contacts"] or "Контакты пока не заполнены."
    rows = [[btn(item["q"], f"f:{i}")] for i, item in enumerate(CFG["faq"])]
    if rows:
        text += "\n\n<b>Частые вопросы:</b>"
    send(chat_id, text, kb(rows) if rows else menu(chat_id))


# ───────────────────────── админ-панель ─────────────────────────

def ask(chat_id, mid, uid, state, prompt):
    """Просит админа прислать текст. Следующее его сообщение попадёт в handle_admin_input."""
    state["step"] = "adm"
    STATE[uid] = state
    show(chat_id, mid, prompt, kb([[btn("✖️ Отмена", "a:cancel")]]))


def admin_menu(chat_id, mid=None):
    rows = [[btn("📋 Записи", "a:bk")],
            [btn("🕒 График работы", "a:sch")],
            [btn("💅 Услуги и цены", "a:svc")],
            [btn("✏️ Тексты и FAQ", "a:txt")],
            [btn("🔧 Параметры", "a:par")]]
    show(chat_id, mid, "<b>⚙️ Админ-панель</b>\nЧто настроить?", kb(rows))


def admin_bookings_menu(chat_id, mid):
    show(chat_id, mid, "<b>📋 Записи</b>", kb([
        [btn("Сегодня", "a:bk:t"), btn("Завтра", "a:bk:m"), btn("7 дней", "a:bk:w")],
        [btn("◀️ Назад", "a:menu")]]))


def list_bookings(chat_id, day_from, days):
    t0 = datetime(day_from.year, day_from.month, day_from.day, tzinfo=TZ)
    t1 = t0 + timedelta(days=days)
    rows = q("SELECT * FROM bookings WHERE status='active' AND start_ts>=? AND start_ts<? ORDER BY start_ts",
             (ts_of(t0), ts_of(t1)))
    if not rows:
        send(chat_id, "Записей нет.")
        return
    lines, last, buttons = [], None, []
    for b in rows:
        st = from_ts(b["start_ts"])
        if days > 1 and st.date() != last:
            last = st.date()
            lines.append(f"\n<b>{fmt_date(st.date())}</b>")
        uname = f" @{esc(b['username'])}" if b["username"] else ""
        lines.append(f"{st:%H:%M} - {esc(b['service'])} - {esc(b['name'])}{uname} {esc(b['phone'])} (#{b['id']})")
        if len(buttons) < 20:
            buttons.append([btn(f"❌ Отменить #{b['id']} ({st:%d.%m %H:%M})", f"oc:{b['id']}")])
    send(chat_id, "\n".join(lines).strip(), kb(buttons))


def admin_schedule(chat_id, mid):
    rows = []
    for i, k in enumerate(DAY_KEYS):
        spec = CFG["work_hours"].get(k)
        rows.append([btn(f"{WD_FULL[i]}: {spec or 'выходной'}", f"a:wd:{i}")])
    rows.append([btn("🏖 Выходные даты и отпуск", "a:off")])
    rows.append([btn("◀️ Назад", "a:menu")])
    show(chat_id, mid, f"<b>🕒 График работы</b>\nЧасовой пояс: UTC+{CFG['utc_offset_hours']:g}\n"
                       "Выберите день недели, чтобы изменить часы:", kb(rows))


def admin_day(chat_id, mid, i):
    spec = CFG["work_hours"].get(DAY_KEYS[i])
    rows = [[btn("✏️ Изменить часы", f"a:wdh:{i}")]]
    if spec:
        rows.append([btn("🚫 Сделать выходным", f"a:wdx:{i}")])
        rows.append([btn("📋 Применить ко всем дням", f"a:wdall:{i}")])
    rows.append([btn("◀️ Назад", "a:sch")])
    show(chat_id, mid, f"<b>{WD_FULL[i]}</b>\nСейчас: {spec or 'выходной'}", kb(rows))


def admin_off(chat_id, mid):
    today = now().date().isoformat()
    ex("DELETE FROM days_off WHERE day<?", (today,))
    days = [r["day"] for r in q("SELECT day FROM days_off ORDER BY day LIMIT 40")]
    rows = []
    for d in days:
        dd = datetime.strptime(d, "%Y-%m-%d").date()
        rows.append([btn(f"🗑 {dd:%d.%m.%Y} ({WD[dd.weekday()]})", f"a:offd:{dd:%Y%m%d}")])
    rows.append([btn("➕ Добавить даты", "a:offadd")])
    rows.append([btn("◀️ Назад", "a:sch")])
    text = "<b>🏖 Выходные даты</b>\nВ эти дни запись закрыта. Нажмите на дату, чтобы открыть её снова."
    if not days:
        text += "\n\nСейчас закрытых дат нет."
    show(chat_id, mid, text, kb(rows))


def admin_services(chat_id, mid):
    rows = [[btn(svc_line(s), f"a:sv:{s['id']}")] for s in CFG["services"]]
    rows.append([btn("➕ Добавить услугу", "a:svadd")])
    rows.append([btn("◀️ Назад", "a:menu")])
    show(chat_id, mid, "<b>💅 Услуги и цены</b>\nВыберите услугу, чтобы изменить или удалить:", kb(rows))


def admin_service(chat_id, mid, sid):
    s = get_service(sid)
    price = fmt_price(s) or "не указана"
    show(chat_id, mid, f"<b>{esc(s['name'])}</b>\nЦена: {esc(price)}\nДлительность: {s['duration']} мин",
         kb([[btn("✏️ Название", f"a:sve:{sid}:n"), btn("💰 Цена", f"a:sve:{sid}:p")],
             [btn("⏱ Длительность", f"a:sve:{sid}:d")],
             [btn("🗑 Удалить услугу", f"a:svdel:{sid}")],
             [btn("◀️ Назад", "a:svc")]]))


def admin_texts(chat_id, mid):
    show(chat_id, mid, f"<b>✏️ Тексты</b>\nНазвание: {esc(CFG['business_name'])}\n\n"
                       "Что изменить?",
         kb([[btn("Название заведения", "a:tx:business_name")],
             [btn("Приветствие", "a:tx:welcome")],
             [btn("Контакты (адрес, телефон, как добраться)", "a:tx:contacts")],
             [btn("❓ Частые вопросы (FAQ)", "a:faq")],
             [btn("◀️ Назад", "a:menu")]]))


def admin_faq(chat_id, mid):
    rows = [[btn(f"🗑 {item['q'][:50]}", f"a:faqd:{i}")] for i, item in enumerate(CFG["faq"])]
    rows.append([btn("➕ Добавить вопрос", "a:faqadd")])
    rows.append([btn("◀️ Назад", "a:txt")])
    text = "<b>❓ Частые вопросы</b>\nНажмите на вопрос, чтобы удалить его."
    if not CFG["faq"]:
        text += "\n\nПока вопросов нет."
    show(chat_id, mid, text, kb(rows))


def param_value(key):
    v = CFG[key]
    if key == "reminder_hours_before":
        return ", ".join(f"{x:g}" for x in v) if v else "выкл"
    if key == "utc_offset_hours":
        return f"UTC+{v:g}"
    return f"{v:g}" if isinstance(v, float) else str(v)


def admin_params(chat_id, mid):
    rows = [[btn(f"{title}: {param_value(k)}", f"a:pe:{k}")] for k, (title, *_rest) in PARAMS.items()]
    rows.append([btn(f"Спрашивать телефон: {'да' if CFG['ask_phone'] else 'нет'}", "a:askph")])
    rows.append([btn("◀️ Назад", "a:menu")])
    show(chat_id, mid, "<b>🔧 Параметры</b>\nНажмите на параметр, чтобы изменить:", kb(rows))


# ввод значений ----------------------------------------------------------------

def parse_hours(text):
    t = text.strip().lower()
    if t in ("выходной", "нет", "-", "off", "закрыто"):
        return "off", None
    mt = re.match(r"^(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})$", t)
    if not mt:
        return "err", None
    h1, m1, h2, m2 = map(int, mt.groups())
    if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
        return "err", None
    a, b = h1 * 60 + m1, h2 * 60 + m2
    if a >= b or b > 24 * 60:
        return "err", None
    return "ok", f"{h1:02d}:{m1:02d}-{h2:02d}:{m2:02d}"


def parse_one_date(s, ref):
    s = s.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    mt = re.match(r"^(\d{1,2})\.(\d{1,2})$", s)
    if mt:
        d, mo = int(mt.group(1)), int(mt.group(2))
        for year in (ref.year, ref.year + 1):
            try:
                cand = ref.replace(year=year, month=mo, day=d)
            except ValueError:
                continue
            if cand >= ref:
                return cand
    return None


def parse_dates(text, ref):
    """«31.12», «25.12-31.12», «31.12.2026», «2026-12-31». Возвращает список дат или None."""
    parts = re.split(r"\s*[–—]\s*|\s-\s|(?<=\d)-(?=\d{1,2}\.\d{1,2})", text.strip())
    if len(parts) == 1:
        d = parse_one_date(parts[0], ref)
        return [d] if d else None
    if len(parts) == 2:
        a, b = parse_one_date(parts[0], ref), parse_one_date(parts[1], ref)
        if a and b and a <= b and (b - a).days <= 120:
            return [a + timedelta(days=i) for i in range((b - a).days + 1)]
    return None


def parse_price(text):
    t = text.strip()
    if t in ("", "-", "нет"):
        return ""
    if re.fullmatch(r"\d+", t):
        return int(t)
    return t[:40]


def handle_admin_input(m, st):
    chat_id = m["chat"]["id"]
    uid = m["from"]["id"]
    text = (m.get("text") or "").strip()
    if not text:
        send(chat_id, "Отправьте значение текстом.")
        return
    kind = st["kind"]
    cancel = kb([[btn("✖️ Отмена", "a:cancel")]])

    if kind == "wd_hours":
        res, val = parse_hours(text)
        if res == "err":
            send(chat_id, "Не понял формат. Напишите, например: 10:00-19:00 или слово «выходной».", cancel)
            return
        wh = dict(CFG["work_hours"])
        wh[DAY_KEYS[st["day"]]] = val
        save_setting("work_hours", wh)
        STATE.pop(uid, None)
        send(chat_id, "✅ Сохранено")
        admin_day(chat_id, None, st["day"])

    elif kind == "off_add":
        dates = parse_dates(text, now().date())
        if not dates:
            send(chat_id, "Не понял дату. Примеры: 31.12 или 25.12-08.01 (период).", cancel)
            return
        for d in dates:
            ex("INSERT OR IGNORE INTO days_off(day) VALUES(?)", (d.isoformat(),))
        t0 = datetime(dates[0].year, dates[0].month, dates[0].day, tzinfo=TZ)
        t1 = datetime(dates[-1].year, dates[-1].month, dates[-1].day, tzinfo=TZ) + timedelta(days=1)
        n = q("SELECT COUNT(*) AS c FROM bookings WHERE status='active' AND start_ts>=? AND start_ts<?",
              (ts_of(t0), ts_of(t1)), one=True)["c"]
        STATE.pop(uid, None)
        msg = f"✅ Закрыто для записи дней: {len(dates)}."
        if n:
            msg += f"\n⚠️ На эти даты уже есть записей: {n}. Они остались, проверьте раздел «Записи»."
        send(chat_id, msg)
        admin_off(chat_id, None)

    elif kind == "svc_add":
        data = st["data"]
        if st["stage"] == "name":
            if len(text) > 60:
                send(chat_id, "Слишком длинное название (максимум 60 символов).", cancel)
                return
            data["name"] = text
            st["stage"] = "price"
            send(chat_id, "Цена? Напишите число (например 1500) или текст («от 2000»). "
                          "Если цены нет, отправьте «-».", cancel)
        elif st["stage"] == "price":
            data["price"] = parse_price(text)
            st["stage"] = "duration"
            send(chat_id, "Длительность в минутах? Например: 60", cancel)
        else:
            if not text.isdigit() or not 5 <= int(text) <= 720:
                send(chat_id, "Нужно целое число минут от 5 до 720.", cancel)
                return
            sid = max([s["id"] for s in CFG["services"]] + [0]) + 1
            services = list(CFG["services"]) + [{"id": sid, "name": data["name"], "price": data["price"],
                                                 "duration": int(text)}]
            save_setting("services", services)
            STATE.pop(uid, None)
            send(chat_id, "✅ Услуга добавлена")
            admin_services(chat_id, None)

    elif kind == "svc_edit":
        try:
            svc = get_service(st["sid"])
        except KeyError:
            STATE.pop(uid, None)
            send(chat_id, "Эта услуга уже удалена.")
            return
        field = st["field"]
        if field == "n":
            if len(text) > 60:
                send(chat_id, "Слишком длинное название (максимум 60 символов).", cancel)
                return
            svc["name"] = text
        elif field == "p":
            svc["price"] = parse_price(text)
        else:
            if not text.isdigit() or not 5 <= int(text) <= 720:
                send(chat_id, "Нужно целое число минут от 5 до 720.", cancel)
                return
            svc["duration"] = int(text)
        save_setting("services", CFG["services"])
        STATE.pop(uid, None)
        send(chat_id, "✅ Сохранено")
        admin_service(chat_id, None, svc["id"])

    elif kind == "text":
        key = st["key"]
        if key == "business_name" and len(text) > 60:
            send(chat_id, "Слишком длинное название (максимум 60 символов).", cancel)
            return
        save_setting(key, text)
        STATE.pop(uid, None)
        send(chat_id, "✅ Сохранено")
        admin_texts(chat_id, None)

    elif kind == "faq_add":
        if st["stage"] == "q":
            if len(text) > 60:
                send(chat_id, "Вопрос должен быть короче 60 символов, он будет надписью на кнопке.", cancel)
                return
            st["q"] = text
            st["stage"] = "a"
            send(chat_id, "Теперь напишите ответ на этот вопрос:", cancel)
        else:
            save_setting("faq", list(CFG["faq"]) + [{"q": st["q"], "a": text}])
            STATE.pop(uid, None)
            send(chat_id, "✅ Вопрос добавлен")
            admin_faq(chat_id, None)

    elif kind == "param":
        key = st["key"]
        title, typ, lo, hi = PARAMS[key]
        try:
            if typ is list:
                if text.lower() in ("-", "нет", "выкл", "0"):
                    val = []
                else:
                    val = sorted({float(x.replace(",", ".")) for x in re.split(r"[,\s;]+", text) if x}, reverse=True)
                    val = [int(x) if x == int(x) else x for x in val]
                    if any(not lo <= x <= hi for x in val):
                        raise ValueError
            else:
                val = typ(text.replace(",", "."))
                if not lo <= val <= hi:
                    raise ValueError
                if typ is float and val == int(val):
                    val = int(val)
        except ValueError:
            send(chat_id, f"Не подошло. Допустимо: от {lo} до {hi}.", cancel)
            return
        save_setting(key, val)
        STATE.pop(uid, None)
        send(chat_id, "✅ Сохранено")
        admin_params(chat_id, None)


PARAM_HINTS = {
    "slot_step_minutes": "Через сколько минут предлагать время для записи. Например: 30",
    "buffer_minutes": "Пауза после каждой записи (уборка, подготовка). Например: 10, или 0 если не нужна.",
    "min_lead_hours": "За сколько часов до начала клиент ещё может записаться. Например: 2",
    "days_ahead": "На сколько дней вперёд открыта запись. Например: 14",
    "max_active_per_client": "Сколько предстоящих записей может быть у одного клиента. Например: 3",
    "utc_offset_hours": "Ваш часовой пояс относительно UTC. Москва: 3, Иркутск: 8, Новосибирск: 7.",
    "reminder_hours_before": "За сколько часов напоминать клиенту. Можно несколько через запятую, "
                            "например: 24, 2. Чтобы выключить напоминания, отправьте «-».",
}


def handle_admin_callback(cb, p):
    chat_id = cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    uid = cb["from"]["id"]
    a = p[0] if p else "menu"

    if a in ("menu", "cancel"):
        STATE.pop(uid, None)
        admin_menu(chat_id, mid)
    elif a == "bk":
        if len(p) == 1:
            admin_bookings_menu(chat_id, mid)
        else:
            today = now().date()
            if p[1] == "t":
                list_bookings(chat_id, today, 1)
            elif p[1] == "m":
                list_bookings(chat_id, today + timedelta(days=1), 1)
            else:
                list_bookings(chat_id, today, 7)
    elif a == "sch":
        admin_schedule(chat_id, mid)
    elif a == "wd":
        admin_day(chat_id, mid, int(p[1]))
    elif a == "wdh":
        i = int(p[1])
        ask(chat_id, mid, uid, {"kind": "wd_hours", "day": i},
            f"<b>{WD_FULL[i]}</b>\nНапишите рабочие часы в формате <code>10:00-19:00</code> "
            "или слово «выходной».")
    elif a == "wdx":
        i = int(p[1])
        wh = dict(CFG["work_hours"])
        wh[DAY_KEYS[i]] = None
        save_setting("work_hours", wh)
        admin_day(chat_id, mid, i)
    elif a == "wdall":
        i = int(p[1])
        spec = CFG["work_hours"].get(DAY_KEYS[i])
        save_setting("work_hours", {k: spec for k in DAY_KEYS})
        admin_schedule(chat_id, mid)
    elif a == "off":
        admin_off(chat_id, mid)
    elif a == "offadd":
        ask(chat_id, mid, uid, {"kind": "off_add"},
            "Какие даты закрыть для записи?\nНапишите одну дату (<code>31.12</code>) "
            "или период (<code>25.12-08.01</code>).")
    elif a == "offd":
        d = datetime.strptime(p[1], "%Y%m%d").date()
        ex("DELETE FROM days_off WHERE day=?", (d.isoformat(),))
        admin_off(chat_id, mid)
    elif a == "svc":
        admin_services(chat_id, mid)
    elif a == "sv":
        admin_service(chat_id, mid, int(p[1]))
    elif a == "svadd":
        ask(chat_id, mid, uid, {"kind": "svc_add", "stage": "name", "data": {}},
            "<b>Новая услуга</b>\nКак она называется?")
    elif a == "sve":
        sid, field = int(p[1]), p[2]
        get_service(sid)
        prompts = {"n": "Новое название услуги:",
                   "p": "Новая цена. Число (1500), текст («от 2000») или «-», чтобы убрать цену:",
                   "d": "Новая длительность в минутах. Например: 60"}
        ask(chat_id, mid, uid, {"kind": "svc_edit", "sid": sid, "field": field}, prompts[field])
    elif a == "svdel":
        s = get_service(int(p[1]))
        if len(CFG["services"]) <= 1:
            show(chat_id, mid, "Нельзя удалить последнюю услугу. Сначала добавьте другую.",
                 kb([[btn("◀️ Назад", f"a:sv:{s['id']}")]]))
            return
        show(chat_id, mid, f"Удалить услугу «{esc(s['name'])}»?\nУже созданные записи сохранятся.",
             kb([[btn("Да, удалить", f"a:svdelok:{s['id']}"), btn("Нет", f"a:sv:{s['id']}")]]))
    elif a == "svdelok":
        if len(CFG["services"]) > 1:
            save_setting("services", [s for s in CFG["services"] if s["id"] != int(p[1])])
        admin_services(chat_id, mid)
    elif a == "txt":
        admin_texts(chat_id, mid)
    elif a == "tx":
        key = p[1]
        if key not in ("business_name", "welcome", "contacts"):
            return
        hints = {"business_name": "Напишите название заведения (оно подставляется в приветствие).",
                 "welcome": "Напишите текст приветствия. Название заведения подставится вместо "
                            "<code>{business_name}</code>. Можно использовать "
                            "&lt;b&gt;жирный&lt;/b&gt; и &lt;i&gt;курсив&lt;/i&gt;.",
                 "contacts": "Напишите контакты: адрес, телефон, график, как добраться. "
                             "Этот текст видит клиент и в разделе контактов, и после записи."}
        cur = CFG.get(key) or "пусто"
        ask(chat_id, mid, uid, {"kind": "text", "key": key},
            f"{hints[key]}\n\n<b>Сейчас:</b>\n{esc(cur)}")
    elif a == "faq":
        admin_faq(chat_id, mid)
    elif a == "faqadd":
        ask(chat_id, mid, uid, {"kind": "faq_add", "stage": "q"},
            "Напишите вопрос (коротко, он будет надписью на кнопке):")
    elif a == "faqd":
        i = int(p[1])
        faq = list(CFG["faq"])
        if 0 <= i < len(faq):
            faq.pop(i)
            save_setting("faq", faq)
        admin_faq(chat_id, mid)
    elif a == "par":
        admin_params(chat_id, mid)
    elif a == "pe":
        key = p[1]
        if key not in PARAMS:
            return
        ask(chat_id, mid, uid, {"kind": "param", "key": key},
            f"<b>{PARAMS[key][0]}</b>\nСейчас: {param_value(key)}\n\n{PARAM_HINTS[key]}")
    elif a == "askph":
        save_setting("ask_phone", not CFG["ask_phone"])
        admin_params(chat_id, mid)


def handle_admin_command(chat_id, cmd, args):
    today = now().date()
    if cmd in ("/admin", "/help"):
        admin_menu(chat_id)
    elif cmd == "/today":
        list_bookings(chat_id, today, 1)
    elif cmd == "/tomorrow":
        list_bookings(chat_id, today + timedelta(days=1), 1)
    elif cmd == "/week":
        list_bookings(chat_id, today, 7)


def cancel_by_admin(chat_id, bid, cb_message=None):
    b = q("SELECT * FROM bookings WHERE id=? AND status='active'", (bid,), one=True)
    if not b:
        send(chat_id, f"Запись #{bid} уже неактуальна.")
        return
    ex("UPDATE bookings SET status='cancelled' WHERE id=?", (b["id"],))
    send(chat_id, f"❌ Запись #{b['id']} отменена, клиент уведомлён.")
    send(b["user_id"], f"К сожалению, запись на {esc(b['service'])} {fmt_dt(from_ts(b['start_ts']))} "
                       f"пришлось отменить. Нажмите «Записаться», чтобы выбрать другое время.",
         menu(b["user_id"]))


# ───────────────────────── обработчики ─────────────────────────

def handle_callback(cb):
    api("answerCallbackQuery", callback_query_id=cb["id"])
    chat_id = cb["message"]["chat"]["id"]
    mid = cb["message"]["message_id"]
    uid = cb["from"]["id"]
    parts = cb.get("data", "").split(":")
    act = parts[0]
    try:
        if act == "a":
            if is_admin(uid):
                handle_admin_callback(cb, parts[1:])
        elif act == "back":
            show_services(chat_id, mid)
        elif act == "s":
            show_days(chat_id, mid, int(parts[1]))
        elif act == "d":
            show_times(chat_id, mid, int(parts[1]), datetime.strptime(parts[2], "%Y%m%d").date())
        elif act == "t":
            choose_time(cb, int(parts[1]), datetime.strptime(parts[2], "%Y%m%d").date(), parts[3])
        elif act == "c":
            b = q("SELECT * FROM bookings WHERE id=? AND user_id=? AND status='active'",
                  (int(parts[1]), uid), one=True)
            if not b:
                edit(chat_id, mid, "Эта запись уже неактуальна.")
                return
            edit(chat_id, mid,
                 f"Отменить запись?\n<b>{esc(b['service'])}</b>, {fmt_dt(from_ts(b['start_ts']))}",
                 kb([[btn("Да, отменить", f"cc:{b['id']}"), btn("Нет", "keep")]]))
        elif act == "cc":
            b = q("SELECT * FROM bookings WHERE id=? AND user_id=? AND status='active'",
                  (int(parts[1]), uid), one=True)
            if not b:
                edit(chat_id, mid, "Эта запись уже неактуальна.")
                return
            ex("UPDATE bookings SET status='cancelled' WHERE id=?", (b["id"],))
            edit(chat_id, mid, "Запись отменена. Если захотите выбрать другое время, нажмите «Записаться».")
            u = cb["from"]
            who = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x) or "Клиент"
            notify_admins(f"❌ Клиент отменил запись #{b['id']}\n{esc(who)}, {esc(b['service'])}, "
                          f"{fmt_dt(from_ts(b['start_ts']))}")
        elif act == "keep":
            edit(chat_id, mid, "Хорошо, запись сохранена. Ждём вас!")
        elif act == "f":
            item = CFG["faq"][int(parts[1])]
            send(chat_id, f"<b>{esc(item['q'])}</b>\n\n{item['a']}")
        elif act == "oc":
            if is_admin(uid):
                cancel_by_admin(chat_id, int(parts[1]))
    except (IndexError, ValueError, KeyError):
        send(chat_id, "Что-то изменилось, начнём сначала.", menu(chat_id))


def handle_message(m):
    if m["chat"]["type"] != "private" or "from" not in m:
        return
    uid = m["from"]["id"]
    chat_id = m["chat"]["id"]
    text = (m.get("text") or "").strip()

    st = STATE.get(uid)
    if st:
        if text in MENU_BUTTONS or text.startswith("/"):
            STATE.pop(uid, None)
        elif st["step"] == "phone":
            handle_phone(m, st)
            return
        elif st["step"] == "adm":
            if is_admin(uid):
                handle_admin_input(m, st)
                return
            STATE.pop(uid, None)

    if text.startswith("/"):
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        if cmd == "/start":
            welcome = CFG["welcome"].replace("{business_name}", esc(CFG["business_name"]))
            if is_admin(uid):
                welcome += "\n\nВы вошли как администратор. Настройки: /admin"
            send(chat_id, welcome, menu(chat_id))
        elif cmd == "/myid":
            send(chat_id, f"Ваш Telegram ID: <code>{uid}</code>")
        elif is_admin(uid):
            handle_admin_command(chat_id, cmd, args)
        return

    if text == BTN_BOOK:
        show_services(chat_id)
    elif text == BTN_MY:
        show_my(chat_id, uid)
    elif text == BTN_PRICE:
        show_price(chat_id)
    elif text == BTN_INFO:
        show_info(chat_id)
    elif text == BTN_ADMIN and is_admin(uid):
        admin_menu(chat_id)
    else:
        send(chat_id, "Выберите действие в меню ниже.", menu(chat_id))


def handle_update(u):
    if "message" in u:
        handle_message(u["message"])
    elif "callback_query" in u:
        handle_callback(u["callback_query"])


# ───────────────────────── напоминания ─────────────────────────

def send_reminders():
    t = ts_of(now())
    rows = q("SELECT * FROM bookings WHERE status='active' AND start_ts>?", (t,))
    for b in rows:
        done = set(x for x in b["reminded"].split(",") if x)
        changed = False
        for h in sorted(CFG["reminder_hours_before"], reverse=True):
            if str(h) in done:
                continue
            trigger = b["start_ts"] - int(h * 3600)
            if t < trigger:
                continue
            done.add(str(h))
            changed = True
            # не напоминаем, если запись создана позже этого момента или бот долго был выключен
            if b["created_ts"] >= trigger or t - trigger > 3600:
                continue
            send(b["user_id"],
                 f"⏰ Напоминаем о записи\n<b>{esc(b['service'])}</b>\n🗓 {fmt_dt(from_ts(b['start_ts']))}\n\n"
                 f"Если планы изменились, отмените запись заранее, чтобы освободить время.",
                 kb([[btn("Отменить запись", f"c:{b['id']}")]]))
        if changed:
            ex("UPDATE bookings SET reminded=? WHERE id=?", (",".join(sorted(done)), b["id"]))


def reminder_loop():
    while True:
        try:
            send_reminders()
        except Exception:
            log.exception("Ошибка в напоминаниях")
        time.sleep(60)


# ───────────────────────── запуск ─────────────────────────

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not os.environ.get("BOT_TOKEN"):
        sys.exit("Не задана переменная окружения BOT_TOKEN (токен от @BotFather).")
    init_db()
    load_settings()

    me = api("getMe")
    if not me.get("ok"):
        sys.exit("Не удалось подключиться к Telegram. Проверьте BOT_TOKEN и доступ в интернет.")
    log.info("Бот запущен: @%s, база: %s", me["result"].get("username"), DB_PATH)
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS не задан: админ-панель недоступна. Напишите боту /myid, "
                    "добавьте ID в переменную ADMIN_IDS и перезапустите бота.")

    api("deleteWebhook")
    api("setMyCommands", commands=[{"command": "start", "description": "Меню"},
                                   {"command": "myid", "description": "Узнать свой Telegram ID"}])
    for aid in ADMIN_IDS:
        api("setMyCommands", scope={"type": "chat", "chat_id": aid}, commands=[
            {"command": "admin", "description": "Админ-панель"},
            {"command": "today", "description": "Записи на сегодня"},
            {"command": "tomorrow", "description": "Записи на завтра"},
            {"command": "week", "description": "Записи на 7 дней"},
            {"command": "start", "description": "Меню"}])

    threading.Thread(target=reminder_loop, daemon=True).start()

    offset = None
    while True:
        try:
            res = api("getUpdates", offset=offset, timeout=30,
                      allowed_updates=["message", "callback_query"])
            if not res.get("ok"):
                time.sleep(5)
                continue
            for u in res["result"]:
                offset = u["update_id"] + 1
                try:
                    handle_update(u)
                except Exception:
                    log.exception("Ошибка при обработке обновления")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            log.warning("Нет связи с Telegram: %s. Повтор через 5 секунд.", e)
            time.sleep(5)
        except KeyboardInterrupt:
            log.info("Остановлено")
            break


if __name__ == "__main__":
    main()
