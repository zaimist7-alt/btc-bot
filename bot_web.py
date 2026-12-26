import os, json, time, threading, requests
from flask import Flask

PORT = int(os.getenv("PORT", "10000"))
TOKEN = os.getenv("BOT_TOKEN", "").strip()
FILE = "/tmp/prices.json"
PRICE_API = "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT"
KLINES_API = "https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=1d&limit=150"
RATE_API = "https://www.cbr-xml-daily.ru/daily_json.js"

app = Flask(__name__)
data = {}
lock = threading.Lock()


@app.route("/")
def home():
    return "BTC bot is alive"


@app.route("/health")
def health():
    return "ok"


def get_btc_usd():
    try:
        r = requests.get(PRICE_API, timeout=10)
        return float(r.json()["price"])
    except Exception:
        return None


def get_rate():
    try:
        r = requests.get(RATE_API, timeout=10)
        return float(r.json()["Valute"]["USD"]["Value"])
    except Exception:
        return None


def get_btc_rub():
    usd = get_btc_usd()
    rate = get_rate()
    if usd and rate:
        return usd * rate, usd, rate
    return None, None, None


def get_drop_info():
    try:
        r = requests.get(KLINES_API, timeout=15)
        klines = r.json()
        mx = max(float(k[2]) for k in klines)
        cur = float(klines[-1][4])
        return cur, mx, (mx - cur) / mx * 100
    except Exception:
        return None, None, None


def load():
    global data
    try:
        with open(FILE) as f:
            data = json.load(f)
    except Exception:
        data = {}


def save():
    try:
        with open(FILE, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


def send(chat_id, text):
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                      json={"chat_id": chat_id, "text": text}, timeout=10)
    except Exception as e:
        print("send error:", e)


def check_drop(chat_id, force=False):
    cur, mx, drop = get_drop_info()
    if cur is None:
        if force:
            send(chat_id, "Не смог получить данные за 5 месяцев")
        return
    rub, usd, rate = get_btc_rub()
    cid = str(chat_id)
    info = data.setdefault(cid, {})
    if drop >= 50:
        if force or not info.get("drop_notified"):
            txt = f"📉 Падение за 5 мес: {drop:.0f}%\nМакс: ${mx:,.0f}\nСейчас: ${cur:,.0f}"
            if rub:
                txt += f"\nВ рублях: {rub:,.0f} ₽ (курс {rate:.2f})"
            send(chat_id, txt)
            info["drop_notified"] = True
            save()
    else:
        if force:
            txt = f"За 5 мес: макс ${mx:,.0f}, сейчас ${cur:,.0f}\nПадение: {drop:.0f}% (порог 50%)"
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
            send(chat_id, "Не смог получить цену, попробуй ещё раз")

    elif text == "/drop":
        check_drop(chat_id, force=True)

    elif text == "/status":
        buy = data.get(cid, {}).get("buy_rub")
        if buy:
            send(chat_id, f"Твоя цена покупки: {buy:,.0f} ₽")
        else:
            send(chat_id, "Цена покупки не задана. Напиши число, например: 6500000")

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
