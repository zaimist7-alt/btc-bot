import os, json, time, threading, requests
from flask import Flask

PORT = int(os.getenv("PORT", "10000"))
TOKEN = os.getenv("BOT_TOKEN", "").strip()
FILE = "/tmp/prices.json"

# ---------- настройки сигналов ----------
BUY_DAYS = 180                   # окно истории для сигнала покупки (6 месяцев)
BUY_MODE = "avg"                 # avg = средняя, min = минимум, ago = цена в начале окна
BUY_DISCOUNT_PCT = 10            # покупать при просадке от ориентира, %
SELL_TARGETS = (5, 10, 20)       # уровни прибыли для сигналов продажи, %
HISTORY_DAYS = BUY_DAYS + 10     # сколько дней истории загружать (запас для окна BUY_DAYS)
DROP_DAYS = 150                  # окно для /drop (падение за 5 месяцев), не связано с BUY_DAYS
BUY_PERIOD_TXT = f"{BUY_DAYS // 30} месяцев ({BUY_DAYS} дней)"
BUY_AGO_TXT = f"{BUY_PERIOD_TXT} назад"
BUY_MODE_NAMES = {"avg": "средняя", "min": "минимум", "ago": f"цена {BUY_AGO_TXT}"}

# ---------- кнопки меню ----------
BTN_BUY = "🛒 Купил"
BTN_BUY_OLD = "🛒 Купить"         # старая кнопка, для совместимости
BTN_SELL = "💰 Продал"
BTN_STATUS = "📊 Статус"
BTN_PRICE = "💲 Цена"
BTN_DROP = "📉 Падение"
BTN_HELP = "❓ Команды"
BTN_SELL_YES = "✅ Да, продал"
BTN_SELL_NO = "✖️ Отмена"

MENU_ROWS = [
    [{"text": BTN_BUY}, {"text": BTN_SELL}],
    [{"text": BTN_STATUS}, {"text": BTN_PRICE}],
    [{"text": BTN_DROP}, {"text": BTN_HELP}],
]
KEYBOARD = {"keyboard": MENU_ROWS, "resize_keyboard": True}
SELL_CONFIRM_KEYBOARD = {
    "keyboard": [[{"text": BTN_SELL_YES}, {"text": BTN_SELL_NO}]] + MENU_ROWS,
    "resize_keyboard": True,
}
BUTTON_COMMANDS = {
    BTN_BUY: "/buy",
    BTN_BUY_OLD: "/buy",
    BTN_SELL: "/sell",
    BTN_STATUS: "/status",
    BTN_PRICE: "/price",
    BTN_DROP: "/drop",
    BTN_HELP: "/help",
}
HELP_TEXT = (
    "Команды бота:\n"
    f"{BTN_PRICE} — цена BTC сейчас ($ и ₽)\n"
    f"{BTN_STATUS} — твоя покупка, прибыль % и пороги продажи\n"
    f"{BTN_DROP} — насколько BTC упал за {DROP_DAYS} дней от максимума\n"
    f"{BTN_BUY} — ввести цену покупки (или /bought — по текущей)\n"
    f"{BTN_SELL} — ввести цену продажи и подтвердить\n"
    "/sold — продал без указания цены\n"
    "Можно также просто написать число — это цена покупки в рублях."
)

# постоянное хранилище (Upstash Redis REST), необязательно
KV_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
KV_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
KV_KEY = "btc_bot_state"

app = Flask(__name__)
data = {}
lock = threading.Lock()

_cache = {"price": {"t": 0, "v": None}, "drop": {"t": 0, "v": None}}


@app.route("/")
def home():
    return "BTC bot is alive"


@app.route("/health")
def health():
    return "ok"


# ---------- источники данных ----------
def _kraken_price():
    r = requests.get("https://api.kraken.com/0/public/Ticker",
                     params={"pair": "XBTUSD"}, timeout=15)
    j = r.json()["result"]
    k = list(j.keys())[0]
    return float(j[k]["c"][0])


def _coingecko_price():
    r = requests.get("https://api.coingecko.com/api/v3/simple/price",
                     params={"ids": "bitcoin", "vs_currencies": "usd"}, timeout=15)
    return float(r.json()["bitcoin"]["usd"])


def _bitstamp_price():
    r = requests.get("https://www.bitstamp.net/api/v2/ticker/btcusd/", timeout=15)
    return float(r.json()["last"])


def get_btc_usd():
    if time.time() - _cache["price"]["t"] < 30 and _cache["price"]["v"]:
        return _cache["price"]["v"]
    for fn in (_kraken_price, _coingecko_price, _bitstamp_price):
        try:
            v = fn()
            if v and v > 0:
                _cache["price"] = {"t": time.time(), "v": v}
                return v
        except Exception as e:
            print("price source failed:", e)
    return _cache["price"]["v"]


def get_rate():
    try:
        r = requests.get("https://www.cbr-xml-daily.ru/daily_json.js", timeout=15)
        return float(r.json()["Valute"]["USD"]["Value"])
    except Exception as e:
        print("cbr failed:", e)
        return None


def get_btc_rub():
    usd = get_btc_usd()
    rate = get_rate()
    if usd and rate:
        return usd * rate, usd, rate
    return None, None, None


def _daily_history():
    """Дневные свечи (ts, high, low, close) за ~HISTORY_DAYS дней, старые в начале списка."""
    # 1) Kraken: дневные свечи, до 720 дней
    try:
        r = requests.get("https://api.kraken.com/0/public/OHLC",
                         params={"pair": "XBTUSD", "interval": 1440}, timeout=20)
        rows = r.json()["result"]
        rows = [v for k, v in rows.items() if isinstance(v, list)][0]
        rows = rows[-HISTORY_DAYS:]
        if rows:
            return [(float(x[0]), float(x[2]), float(x[3]), float(x[4])) for x in rows]
    except Exception as e:
        print("kraken ohlc failed:", e)
    # 2) Bitstamp
    try:
        r = requests.get("https://www.bitstamp.net/api/v2/ohlc/btcusd/",
                         params={"step": 86400, "limit": HISTORY_DAYS}, timeout=20)
        rows = r.json()["data"]["ohlc"][-HISTORY_DAYS:]
        if rows:
            return [(float(x["timestamp"]), float(x["high"]), float(x["low"]),
                     float(x["close"])) for x in rows]
    except Exception as e:
        print("bitstamp ohlc failed:", e)
    # 3) CoinGecko: почасовые точки -> дневные закрытия
    try:
        r = requests.get("https://api.coingecko.com/api/v3/coins/bitcoin/market_chart",
                         params={"vs_currency": "usd", "days": HISTORY_DAYS},
                         timeout=25)
        by_day = {}
        for p in r.json()["prices"]:
            if p[1]:
                by_day[int(p[0] // 86400000)] = float(p[1])
        if by_day:
            days = [(d * 86400, px, px, px) for d, px in sorted(by_day.items())]
            return days[-HISTORY_DAYS:]
    except Exception as e:
        print("coingecko chart failed:", e)
    return []


def _stats_window(history):
    """Статистика за последние BUY_DAYS дней: минимум, средняя, цена в начале окна, максимум (USD)."""
    part = history[-BUY_DAYS:]
    if not part:
        return None
    closes = [row[3] for row in part]
    return {
        "min": min(row[2] for row in part),
        "avg": sum(closes) / len(closes),
        "ago": closes[0],
        "max": max(row[1] for row in part),
    }


def get_drop_info():
    """(текущая USD, максимум за DROP_DAYS дней, падение %, статистика за BUY_DAYS дней или None)"""
    cached = _cache["drop"]["v"]
    if time.time() - _cache["drop"]["t"] < 900 and cached and len(cached) == 4:
        return cached
    history = _daily_history()
    # максимум для /drop считаем по последним DROP_DAYS дням, как и раньше (5 месяцев)
    mx = max((row[1] for row in history[-DROP_DAYS:]), default=None)
    stat = _stats_window(history)

    cur = get_btc_usd()
    if not mx or not cur:
        return cached if cached and len(cached) == 4 else (None, None, None, None)
    res = (cur, mx, (mx - cur) / mx * 100, stat)
    _cache["drop"] = {"t": time.time(), "v": res}
    return res


# ---------- хранилище ----------
def kv_ready():
    return bool(KV_URL and KV_TOKEN)


def kv_cmd(cmd):
    r = requests.post(KV_URL, headers={"Authorization": f"Bearer {KV_TOKEN}"},
                      json=cmd, timeout=15)
    return r.json()


def load():
    global data
    data = {}
    if kv_ready():
        try:
            res = kv_cmd(["GET", KV_KEY]).get("result")
            if res:
                data = json.loads(res)
                print("state loaded from upstash:", len(data), "users")
                _normalize_users()
                return
        except Exception as e:
            print("kv load failed:", e)
    try:
        with open(FILE) as f:
            data = json.load(f)
            print("state loaded from local file")
    except Exception:
        data = {}
    _normalize_users()


def save():
    blob = json.dumps(data, ensure_ascii=False)
    try:
        with open(FILE, "w") as f:
            f.write(blob)
    except Exception:
        pass
    if kv_ready():
        try:
            kv_cmd(["SET", KV_KEY, blob])
        except Exception as e:
            print("kv save failed:", e)


def send(chat_id, text, reply_markup=KEYBOARD):
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": chat_id, "text": text, "reply_markup": reply_markup}, timeout=10)
    except Exception as e:
        print("send error:", e)


# ---------- состояние пользователя ----------
def new_tp():
    return {str(level): False for level in SELL_TARGETS}


def ensure_user(cid):
    """Словарь пользователя с полями buy_notified, tp_notified, pending (в т.ч. для старых записей)."""
    info = data.setdefault(str(cid), {})
    if not isinstance(info, dict):
        info = {}
        data[str(cid)] = info
    info.setdefault("buy_notified", False)
    info.setdefault("pending", None)
    info.setdefault("pending_sell_price", None)
    if info.get("pending") not in (None, "buy", "sell", "sell_confirm"):
        info["pending"] = None
    tp = info.setdefault("tp_notified", {})
    if not isinstance(tp, dict):
        tp = {}
        info["tp_notified"] = tp
    for level in SELL_TARGETS:
        tp.setdefault(str(level), False)
    return info


def _normalize_users():
    for cid in list(data.keys()):
        ensure_user(cid)


# ---------- логика ----------
def check_drop(chat_id, force=False):
    cur, mx, drop, _ = get_drop_info()
    info = ensure_user(chat_id)
    if cur is None or mx is None:
        if force:
            send(chat_id, "Не смог получить данные за 5 месяцев, попробуй позже")
        return
    rub, usd, rate = get_btc_rub()
    if drop >= 50:
        if force or not info.get("drop_notified"):
            txt = f"📉 Падение за 5 мес: {drop:.0f}%\nМаксимум: ${mx:,.0f}\nСейчас: ${cur:,.0f}"
            if rub:
                txt += f"\nВ рублях: {rub:,.0f} ₽ (курс {rate:.2f})"
            send(chat_id, txt)
            info["drop_notified"] = True
            save()
    else:
        if force:
            txt = f"За 5 мес:\nМаксимум: ${mx:,.0f}\nСейчас: ${cur:,.0f}\nПадение: {drop:.0f}% (порог 50%)"
            if rub:
                txt += f"\nВ рублях: {rub:,.0f} ₽"
            send(chat_id, txt)
        if info.get("drop_notified"):
            info["drop_notified"] = False
            save()


def check_buy(chat_id):
    """Сигнал покупки: цена <= ориентир за BUY_DAYS дней (6 мес.) * (1 - BUY_DISCOUNT_PCT/100)."""
    info = ensure_user(chat_id)
    if info.get("buy_rub"):
        return
    cur, mx, drop, stat = get_drop_info()
    if cur is None or not stat:
        return
    ref = stat.get(BUY_MODE) or stat.get("avg")
    if not ref:
        return
    threshold = ref * (1 - BUY_DISCOUNT_PCT / 100.0)
    if cur <= threshold:
        if not info.get("buy_notified"):
            rub, usd, rate = get_btc_rub()
            txt = f"🛒 Сигнал покупки: цена ниже ориентира на {BUY_DISCOUNT_PCT}%+\n"
            txt += f"Сейчас: ${cur:,.0f}"
            if rub:
                txt += f" / {rub:,.0f} ₽ (курс {rate:.2f})"
            txt += f"\nОриентир ({BUY_MODE_NAMES.get(BUY_MODE, BUY_MODE)}): ${ref:,.0f}"
            txt += f"\nПорог ({BUY_DISCOUNT_PCT}% ниже): ${threshold:,.0f}"
            txt += (f"\nЗа {BUY_PERIOD_TXT}:\n"
                    f"• минимум: ${stat['min']:,.0f}\n"
                    f"• средняя: ${stat['avg']:,.0f}\n"
                    f"• {BUY_AGO_TXT}: ${stat['ago']:,.0f}\n"
                    f"• максимум: ${stat['max']:,.0f}\n"
                    f"Купил — /bought")
            send(chat_id, txt)
            info["buy_notified"] = True
            save()
    else:
        if info.get("buy_notified"):
            info["buy_notified"] = False
            save()


def parse_price(text):
    try:
        return float(text.replace("₽", "").replace(" ", "").replace(",", ".").strip())
    except (ValueError, AttributeError):
        return None


def do_bought(chat_id, price):
    """Записать цену покупки (₽), сбросить флаги продаж и pending, ответить порогами."""
    info = ensure_user(chat_id)
    info["buy_rub"] = price
    info["notified"] = False
    info["tp_notified"] = new_tp()
    info["pending"] = None
    info["pending_sell_price"] = None
    save()
    txt = f"✅ Купил по {price:,.0f} ₽. Записал.\nПороги продажи:"
    for level in SELL_TARGETS:
        txt += f"\n• +{level}% → {price * (1 + level / 100.0):,.0f} ₽"
    rub, usd, rate = get_btc_rub()
    if rub:
        pct = (rub - price) / price * 100
        txt += f"\nСейчас BTC: {rub:,.0f} ₽ (${usd:,.0f}) — {pct:+.1f}% к покупке"
    send(chat_id, txt)


def _close_deal(info):
    """Закрыть сделку: убрать покупку, сбросить пороги/флаги/pending. Возвращает старую цену покупки."""
    had = info.pop("buy_rub", None)
    info["tp_notified"] = new_tp()
    info["notified"] = False
    info["buy_notified"] = False
    info["pending"] = None
    info["pending_sell_price"] = None
    return had


def _sold_closed_text(price):
    return (f"✅ Продано по {price:,.0f} ₽. Сделка закрыта. "
            f"Теперь жду сигнал покупки: цена на {BUY_DISCOUNT_PCT}% ниже средней за {BUY_DAYS // 30} месяцев.")


def confirm_sell(chat_id):
    """Кнопка «✅ Да, продал»: закрыть сделку по сохранённой pending_sell_price."""
    info = ensure_user(chat_id)
    price = info.get("pending_sell_price")
    if info.get("pending") != "sell_confirm" or not price or not info.get("buy_rub"):
        info["pending"] = None
        info["pending_sell_price"] = None
        save()
        send(chat_id, "Нет продажи для подтверждения. Нажми 💰 Продал, чтобы продать.")
        return
    _close_deal(info)
    save()
    send(chat_id, _sold_closed_text(price))


def cancel_sell(chat_id):
    """Кнопка «✖️ Отмена»: сбросить подтверждение, покупка остаётся открытой."""
    info = ensure_user(chat_id)
    info["pending"] = None
    info["pending_sell_price"] = None
    save()
    if info.get("buy_rub"):
        send(chat_id, "Отмена. Покупка остаётся открытой.")
    else:
        send(chat_id, "Отмена.")


def handle(chat_id, text):
    cid = str(chat_id)
    info = ensure_user(cid)
    text = (text or "").strip()

    # 1) подтверждение / отмена продажи — не сбрасывают pending
    if text == BTN_SELL_YES:
        confirm_sell(chat_id)
        return
    if text == BTN_SELL_NO:
        cancel_sell(chat_id)
        return

    # 2) число = ввод цены (покупка или продажа, в зависимости от pending)
    price = parse_price(text)
    if price and price > 0:
        if info.get("pending") == "sell":
            buy = info.get("buy_rub")
            if not buy:
                info["pending"] = None
                info["pending_sell_price"] = None
                save()
                send(chat_id, "У тебя нет открытой покупки")
                return
            info["pending_sell_price"] = price
            info["pending"] = "sell_confirm"
            save()
            pct = (price - buy) / buy * 100
            profit = price - buy
            txt = (f"Продажа по {price:,.0f} ₽. Прибыль: {pct:+.1f}%, {profit:+,.0f} ₽ за 1 BTC. "
                   f"Подтвердить?")
            send(chat_id, txt, reply_markup=SELL_CONFIRM_KEYBOARD)
            return
        do_bought(chat_id, price)
        return

    # 3) любая команда/кнопка/текст сбрасывает pending
    changed = info.get("pending") is not None or info.get("pending_sell_price") is not None
    info["pending"] = None
    info["pending_sell_price"] = None
    if changed:
        save()

    cmd = BUTTON_COMMANDS.get(text, text)

    if cmd == "/start":
        send(chat_id, "Привет!\n\n"
                      "1) Напиши цену покупки в РУБЛЯХ, например: 6500000 — сохраню её и буду следить за ростом\n"
                      "2) /bought — записать покупку по текущей цене (или /bought 6500000 — по своей цене)\n"
                      "3) /sold — продал: убрать цену покупки и сбросить пороги\n"
                      f"4) Сигнал покупки: пришлю, когда цена упадёт на {BUY_DISCOUNT_PCT}%+ ниже ориентира — "
                      f"{BUY_MODE_NAMES.get(BUY_MODE, BUY_MODE)} за {BUY_PERIOD_TXT}\n"
                      f"5) Сигналы продажи: «ты в плюсе» на +{'% / +'.join(str(x) for x in SELL_TARGETS)}%\n"
                      "6) /drop — падение за 5 месяцев на 50%+\n"
                      "7) /price — цена в ₽ и $\n"
                      "8) /status — что сохранено\n"
                      "9) Кнопки меню внизу чата: 🛒 Купил, 💰 Продал, 📊 Статус, 💲 Цена, 📉 Падение, ❓ Команды")

    elif cmd == "/help":
        send(chat_id, HELP_TEXT)

    elif cmd == "/price":
        rub, usd, rate = get_btc_rub()
        if rub:
            send(chat_id, f"BTC сейчас:\n${usd:,.0f}\n{rub:,.0f} ₽\nКурс USD/RUB: {rate:.2f}")
        else:
            send(chat_id, "Не смог получить цену, попробуй ещё раз через минуту")

    elif cmd == "/drop":
        check_drop(chat_id, force=True)

    elif cmd == "/buy":
        info["pending"] = "buy"
        save()
        send(chat_id, "Введи цену, по которой ты купил, в рублях (например: 4282770). "
                      "Или нажми /bought — запишу по текущей цене.")

    elif cmd == "/sell":
        if not info.get("buy_rub"):
            info["pending"] = None
            save()
            send(chat_id, "У тебя нет открытой покупки")
        else:
            info["pending"] = "sell"
            save()
            send(chat_id, "Введи цену, по которой ты продал, в рублях.")

    elif cmd == "/bought" or cmd.startswith("/bought "):
        parts = cmd.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if arg:
            price = parse_price(arg)
            if not price or price <= 0:
                send(chat_id, "Напиши цену покупки в рублях, например: /bought 6500000")
                return
        else:
            rub, usd, rate = get_btc_rub()
            if not rub:
                send(chat_id, "Не смог получить текущую цену — укажи её сам: /bought 6500000")
                return
            price = rub
        do_bought(chat_id, price)

    elif cmd == "/sold" or cmd.startswith("/sold "):
        parts = cmd.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if arg:
            # /sold 4500000 — продажа по цене сразу, без окна подтверждения
            price = parse_price(arg)
            if not price or price <= 0:
                send(chat_id, "Напиши цену продажи в рублях, например: /sold 4500000")
                return
            if not info.get("buy_rub"):
                send(chat_id, "У тебя нет открытой покупки")
                return
            _close_deal(info)
            save()
            send(chat_id, _sold_closed_text(price))
        else:
            had = _close_deal(info)
            save()
            if had:
                send(chat_id, f"✅ Продажа записана (покупка была {had:,.0f} ₽).\n"
                              "Цена покупки убрана, пороги и уведомления сброшены — жду сигнал на покупку.")
            else:
                send(chat_id, "Цена покупки не была задана. Пороги и уведомления сброшены.")

    elif cmd == "/status":
        buy = info.get("buy_rub")
        mode = "облако ☁️" if kv_ready() else "память (сбросится при перезапуске)"
        lines = []
        if buy:
            lines.append(f"Цена покупки: {buy:,.0f} ₽")
            rub, usd, rate = get_btc_rub()
            if rub:
                pct = (rub - buy) / buy * 100
                lines.append(f"Сейчас BTC: {rub:,.0f} ₽ (${usd:,.0f}) — {pct:+.1f}% к покупке")
            tp = info.get("tp_notified") or {}
            lines.append("Пороги продажи:")
            for level in SELL_TARGETS:
                mark = "уже сообщил" if tp.get(str(level)) else "ждём"
                lines.append(f"• +{level}% → {buy * (1 + level / 100.0):,.0f} ₽ — {mark}")
        else:
            lines.append("Цена покупки не задана. Напиши число, например: 6500000, или /bought")
            _, _, _, stat = get_drop_info()
            if stat:
                ref = stat.get(BUY_MODE) or stat.get("avg")
                thr = ref * (1 - BUY_DISCOUNT_PCT / 100.0)
                st = "уже отправлен" if info.get("buy_notified") else "ждём"
                lines.append(f"Сигнал покупки: {BUY_MODE_NAMES.get(BUY_MODE, BUY_MODE)} за {BUY_PERIOD_TXT} — "
                             f"${ref:,.0f}, порог ${thr:,.0f} (−{BUY_DISCOUNT_PCT}%) — {st}")
        lines.append(f"Хранилище: {mode}")
        send(chat_id, "\n".join(lines))

    else:
        send(chat_id, "Напиши число (цену в рублях) или /bought, /sold, /price, /drop, /status")


def check_all(rub, usd):
    """Один проход сигналов продажи по всем пользователям (rub — текущая цена в ₽)."""
    for cid, info in list(data.items()):
        info = ensure_user(cid)
        buy = info.get("buy_rub")
        if not buy:
            continue
        pct = (rub - buy) / buy * 100
        tp = info["tp_notified"]
        changed = False
        # пороги прибыли +5 / +10 / +20 %
        for level in SELL_TARGETS:
            key = str(level)
            if pct >= level and not tp.get(key):
                send(cid, f"💰 Ты в плюсе: +{pct:.1f}% (цель +{level}%)!\n"
                          f"Твоя: {buy:,.0f} ₽\nСейчас: {rub:,.0f} ₽ (${usd:,.0f})")
                tp[key] = True
                changed = True
            elif pct < level - 1 and tp.get(key):
                tp[key] = False
                changed = True
        # старое уведомление — только для прибыли 0–5%
        if 0 < pct < SELL_TARGETS[0]:
            if not info.get("notified"):
                send(cid, f"🚀 BTC вырос выше твоей цены!\nТвоя: {buy:,.0f} ₽\n"
                          f"Сейчас: {rub:,.0f} ₽ (${usd:,.0f})\nПрибыль: +{pct:.1f}%")
                info["notified"] = True
                changed = True
        elif pct <= 0 and info.get("notified"):
            info["notified"] = False
            changed = True
        if changed:
            save()
    for cid in list(data.keys()):
        check_drop(cid)
        check_buy(cid)


def bot_loop():
    print("Bot loop started")
    offset = None
    last_check = 0
    while True:
        try:
            params = {"timeout": 25}
            if offset:
                params["offset"] = offset
            r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                             params=params, timeout=35)
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                msg = u.get("message", {})
                chat_id = msg.get("chat", {}).get("id")
                text = (msg.get("text") or "").strip()
                if chat_id:
                    handle(chat_id, text)
        except Exception as e:
            print("updates error:", e)
            time.sleep(5)

        if time.time() - last_check > 60:
            last_check = time.time()
            try:
                rub, usd, rate = get_btc_rub()
                if rub:
                    with lock:
                        check_all(rub, usd)
            except Exception as e:
                print("check error:", e)


if __name__ == "__main__":
    if not TOKEN:
        print("BOT_TOKEN не задан!")
    load()
    threading.Thread(target=bot_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
