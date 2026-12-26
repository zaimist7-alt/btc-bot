import os, json, time, threading, requests
from flask import Flask

PORT = int(os.getenv("PORT", "10000"))
TOKEN = os.getenv("BOT_TOKEN", "").strip()
FILE = "/tmp/prices.json"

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


def get_drop_info():
    """(текущая, максимум за 150 дней, падение %)"""
    if time.time() - _cache["drop"]["t"] < 900 and _cache["drop"]["v"]:
        return _cache["drop"]["v"]
    mx = None
    # 1) Kraken: дневные свечи, до 720 дней
    try:
        r = requests.get("https://api.kraken.com/0/public/OHLC",
                         params={"pair": "XBTUSD", "interval": 1440}, timeout=20)
        rows = r.json()["result"]
        rows = [v for k, v in rows.items() if isinstance(v, list)][0]
        rows = rows[-150:]
        if rows:
            mx = max(float(row[2]) for row in rows)
    except Exception as e:
        print("kraken ohlc failed:", e)
    # 2) Bitstamp
    if not mx:
        try:
            r = requests.get("https://www.bitstamp.net/api/v2/ohlc/btcusd/",
                             params={"step": 86400, "limit": 150}, timeout=20)
            rows = r.json()["data"]["ohlc"]
            if rows:
                mx = max(float(row["high"]) for row in rows)
        except Exception as e:
            print("bitstamp ohlc failed:", e)
    # 3) CoinGecko
    if not mx:
        try:
            r = requests.get("https://api.coingecko.com/api/v3/coins/bitcoin/market_chart",
                             params={"vs_currency": "usd", "days": 150},
                             timeout=25)
            prices = [p[1] for p in r.json()["prices"] if p[1]]
            if prices:
                mx = max(prices)
        except Exception as e:
            print("coingecko chart failed:", e)

    cur = get_btc_usd()
    if not mx or not cur:
        return _cache["drop"]["v"] or (None, None, None)
    res = (cur, mx, (mx - cur) / mx * 100)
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
                return
        except Exception as e:
            print("kv load failed:", e)
    try:
        with open(FILE) as f:
            data = json.load(f)
            print("state loaded from local file")
    except Exception:
        data = {}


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


def send(chat_id, text):
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as e:
        print("send error:", e)


# ---------- логика ----------
def check_drop(chat_id, force=False):
    cur, mx, drop = get_drop_info()
    cid = str(chat_id)
    info = data.setdefault(cid, {})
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


def handle(chat_id, text):
    cid = str(chat_id)
    data.setdefault(cid, {})

    if text == "/start":
        send(chat_id, "Привет!\n\n1) Напиши цену покупки в РУБЛЯХ, например: 6500000 — напишу, когда вырастет выше\n2) /drop — падение за 5 месяцев на 50%+\n3) /price — цена в ₽ и $\n4) /status — что сохранено")

    elif text == "/price":
        rub, usd, rate = get_btc_rub()
        if rub:
            send(chat_id, f"BTC сейчас:\n${usd:,.0f}\n{rub:,.0f} ₽\nКурс USD/RUB: {rate:.2f}")
        else:
            send(chat_id, "Не смог получить цену, попробуй ещё раз через минуту")

    elif text == "/drop":
        check_drop(chat_id, force=True)

    elif text == "/status":
        buy = data.get(cid, {}).get("buy_rub")
        mode = "облако ☁️" if kv_ready() else "память (сбросится при перезапуске)"
        if buy:
            send(chat_id, f"Твоя цена покупки: {buy:,.0f} ₽\nХранилище: {mode}")
        else:
            send(chat_id, f"Цена покупки не задана. Напиши число, например: 6500000\nХранилище: {mode}")

    else:
        try:
            price = float(text.replace("₽", "").replace(" ", "").replace(",", ".").strip())
            data[cid]["buy_rub"] = price
            data[cid]["notified"] = False
            save()
            rub, usd, rate = get_btc_rub()
            if rub:
                send(chat_id, f"Сохранил: {price:,.0f} ₽\nСейчас BTC: {rub:,.0f} ₽ (${usd:,.0f})\nНапишу, когда вырастет выше.")
            else:
                send(chat_id, f"Сохранил: {price:,.0f} ₽")
        except ValueError:
            send(chat_id, "Напиши число (цену в рублях) или /price, /drop, /status")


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
                        for cid, info in list(data.items()):
                            buy = info.get("buy_rub")
                            if buy and rub > buy and not info.get("notified"):
                                send(cid, f"🚀 BTC вырос выше твоей цены!\nТвоя: {buy:,.0f} ₽\nСейчас: {rub:,.0f} ₽ (${usd:,.0f})")
                                info["notified"] = True
                                save()
                            elif buy and rub <= buy and info.get("notified"):
                                info["notified"] = False
                                save()
                        for cid in list(data.keys()):
                            check_drop(cid)
            except Exception as e:
                print("check error:", e)


if __name__ == "__main__":
    if not TOKEN:
        print("BOT_TOKEN не задан!")
    load()
    threading.Thread(target=bot_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
