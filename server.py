"""Futures Movers web app: FastAPI server that runs the Kraken Pro futures scanner on demand
and on a timer, and serves the interactive page."""
import json, os, threading, time, datetime
from zoneinfo import ZoneInfo
import requests, hashlib
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
import scanner3
import tracker

EVERY_MIN = int(os.getenv("SCAN_EVERY_MIN", "1"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Berlin"))
TPL = open(os.path.join(os.path.dirname(__file__), "tpl3.html"), encoding="utf-8").read()
STATE = {"data": None, "running": False, "err": None, "started": 0}
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()
NTFY_TOKEN = os.getenv("NTFY_TOKEN", "").strip()          # optional: ntfy account token -> per-account limits instead of shared-IP limits
TG_TOKEN, TG_CHAT = os.getenv("TELEGRAM_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()
APP_URL = os.getenv("RENDER_EXTERNAL_URL", os.getenv("APP_URL", "")).rstrip("/")
SEEN = set()       # setups already notified
LOCK = threading.Lock()
app = FastAPI(title="Futures Movers")


def do_scan():
    with LOCK:
        if STATE["running"]: return False
        STATE["running"], STATE["started"] = True, time.time()
    try:
        d = scanner3.clean(scanner3.run())
        d["tstr"] = datetime.datetime.fromtimestamp(d["ts"], TZ).strftime("%d %b, %H:%M")
        STATE["data"], STATE["err"] = d, None
        try: push_new_entries(d)
        except Exception as e: print("push_new_entries failed", e, flush=True)
        try:
            tracker.record(d["results"])
            tracker.update(lambda sym: tracker_candles(d["src"], sym))
            tracker.save()
        except Exception as e: print("tracker failed", e, flush=True)
    except Exception as e:
        STATE["err"] = f"{type(e).__name__}: {e}"
    finally:
        STATE["running"] = False
    return True


SEEN_FILE = "/tmp/fm_seen.json"
try: SEEN.update(json.load(open(SEEN_FILE)))
except Exception: pass
PUSHLOG = []      # last alerts sent, shown in the app


NTFY_PAUSE = [0.0]


def push(title, body, tags=""):
    """Send a phone notification through ntfy (JSON publish, so emoji/umlauts are safe) and/or Telegram."""
    if not (NTFY_TOPIC or (TG_TOKEN and TG_CHAT)): return None
    ok, info, sent = None, [], []
    if NTFY_TOPIC and time.time() < NTFY_PAUSE[0]:
        info.append("ntfy skipped (daily limit reached)")
    elif NTFY_TOPIC:
        msg = {"topic": NTFY_TOPIC, "title": title, "message": body, "priority": 4,
               "tags": [t for t in tags.split(",") if t]}
        if APP_URL: msg["click"] = APP_URL
        hdr = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
        ok = False; last = ""
        for attempt in range(4):                       # retry on rate limits (429) and temporary server errors
            try:
                r = requests.post("https://ntfy.sh/", json=msg, headers=hdr, timeout=10)
                if r.status_code == 200:
                    ok = True
                    try: j = r.json(); tp = j.get("topic", ""); mid = j.get("id", "")
                    except Exception: tp, mid = NTFY_TOPIC, ""
                    mask = tp if len(tp) <= 6 else f"{tp[:3]}…{tp[-3:]}"
                    last = f"ntfy 200 · delivered to topic '{mask}' ({len(tp)} letters) · id {mid}"; break
                last = f"ntfy {r.status_code}: {r.text.strip()[:120]}"
                if "42908" in r.text or "daily" in r.text:
                    NTFY_PAUSE[0] = time.time() + 6 * 3600; break        # daily quota: retrying can't help, pause ntfy 6h
                if r.status_code not in (429, 500, 502, 503, 504): break   # daily quota: retrying can't help
            except Exception as e:
                last = f"ntfy error {type(e).__name__}"
            time.sleep(3 * (attempt + 1))
        info.append(last[:60] + (f" (after {attempt + 1} tries)" if attempt else ""))
        sent.append(ok)
    if TG_TOKEN and TG_CHAT:
        try:
            r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", timeout=10,
                              json={"chat_id": TG_CHAT, "text": f"{title}\n{body}" + (f"\n{APP_URL}" if APP_URL else ""), "disable_web_page_preview": True})
            sent.append(r.status_code == 200); info.append("telegram ✓" if r.status_code == 200 else f"telegram {r.status_code}: {r.text[:80]}")
        except Exception as e: sent.append(False); info.append(f"telegram error {type(e).__name__}")
    ok = any(sent)                      # delivered if at least one channel worked
    PUSHLOG.insert(0, {"t": int(time.time()), "title": title, "ok": bool(ok), "info": ", ".join(info)}); del PUSHLOG[20:]
    print("push:", title, info, flush=True)
    return ok


def push_new_entries(d):
    """Alert once per entry signal. Keys include the signal's entry price, so a new signal always alerts;
    the seen-list is saved to disk so a quick restart doesn't repeat alerts (and never swallows new ones)."""
    changed = False
    for r in d.get("results", []):
        for z in r.get("setups") or []:
            if z.get("state") != "enter" or not z.get("entry"): continue
            key = f"{r['base']}|{z.get('kind', z['name'])}|{z.get('side', r['dir'])}|{z['entry']:.8g}"   # one alert per candle, even if it hits 2 Fib levels
            if key in SEEN: continue
            SEEN.add(key); changed = True
            side = z.get("side", r["dir"])
            if any(w.startswith("Night signal") for w in z.get("warn") or []): continue      # tested rules skip 23-07 entries: no alert
            tpp = abs(z["tp"] / z["entry"] - 1) * 100
            body = f"{z['name']} · {side} · entry ~{z['entry']:.6g} · target {z['tp']:.6g} ({'+' if side == 'LONG' else '−'}{tpp:.3g}%) · close by {z.get('hold', 5):g} days"
            if z.get("stop"): body += f"\nStop-loss: {z['stop']:.6g} ({abs(z['stop'] / z['entry'] - 1) * 100:.3g}% {'below' if side == 'LONG' else 'above'} entry) — set it right after entering"
            if z.get("ema20d") is not None: body += f"\nDaily EMA20: {'above ✓' if z['ema20d'] else 'below ✗'} (being tested: above did better in the 3-year test)"
            if z.get("kind") == "blowS": body += "\n👁 Watch only: not a combo trade, the bot does not trade it (being tracked live first)"
            if z.get("combo") and not z.get("warn"): body += "\nCombo ✓ (max 3 open, max 2 × 4h Fib short, max 1 × 1d Fib short, one per coin)"
            if z.get("warn"): body += "\n⚠ " + "\n⚠ ".join(z["warn"])
            push(f"{r['base']}: enter {side.lower()} now" + (" ⚠" if z.get("warn") else (" · Combo" if z.get("combo") else "")), body,
                 "warning" if z.get("warn") else ("chart_with_upwards_trend" if side == "LONG" else "chart_with_downwards_trend"))
    if changed:
        try: json.dump(sorted(SEEN)[-500:], open(SEEN_FILE, "w"))
        except Exception: pass


def keep_awake():
    """Render's free plan sleeps after 15 min without visits; a ping every 10 min keeps scans (and alerts) running."""
    while APP_URL:
        time.sleep(600)
        try: requests.get(APP_URL + "/healthz", timeout=15)
        except Exception: pass


def tracker_candles(src, sym):
    src = "kraken" if sym.startswith("PF_") else ("futures" if sym.endswith("USDTM") else src)   # old KuCoin trades keep KuCoin prices
    with scanner3.CLOCK: df = scanner3.CACHE.get((src, sym, "1h"))
    if df is None or not len(df) or time.time() - df.t.iloc[-1] > 7200:
        df = scanner3._fetch(src, sym, "1h", pages=2)
    return df


def loop():
    while True:
        do_scan()
        time.sleep(EVERY_MIN * 60)


@app.on_event("startup")
def start():
    tracker.load()
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=keep_awake, daemon=True).start()


WAIT_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Futures Movers</title><meta http-equiv="refresh" content="5"></head>
<body style="font:16px system-ui;display:grid;place-items:center;height:90vh;margin:0;background:#f4f4f1;color:#111">
<div style="text-align:center"><h1 style="margin:0 0 8px">Futures movers</h1><p>First scan is running (about 15 seconds). This page reloads by itself.</p><p style="color:#c33">%s</p></div></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    d = STATE["data"]
    if not d:
        return WAIT_PAGE % (STATE["err"] or "")
    d = dict(d, every=EVERY_MIN)
    return TPL.replace("__DATA__", json.dumps(d).replace("</", "<\\/")).replace("__SRC__", "")


@app.get("/api/data")
def data():
    d = STATE["data"]
    if not d: return JSONResponse({"ts": 0}, status_code=503)
    return JSONResponse(dict(d, every=EVERY_MIN), headers={"Cache-Control": "no-store"})


@app.get("/api/signals")
def signals():
    return JSONResponse(tracker.summary(), headers={"Cache-Control": "no-store"})


@app.on_event("shutdown")
def stop():
    tracker.save(force=True)


@app.post("/api/scan")
def scan():
    if STATE["running"]: return {"started": False, "running": True}
    threading.Thread(target=do_scan, daemon=True).start()
    return {"started": True, "running": True}


@app.get("/api/status")
def status():
    d = STATE["data"]
    return {"ts": d["ts"] if d else 0, "running": STATE["running"], "err": STATE["err"], "every": EVERY_MIN, "push": bool(NTFY_TOPIC or (TG_TOKEN and TG_CHAT)), "pushlog": PUSHLOG[:5]}


@app.get("/api/price")
def price(sym: str = Query(..., max_length=30)):
    try:
        if sym.startswith("PF_"):
            j = requests.get(f"{scanner3.KR}/derivatives/api/v3/tickers/{sym}", timeout=8).json()["ticker"]
            return {"price": float(j["last"])}
        if sym.endswith("USDTM"):
            j = requests.get(f"{scanner3.FUT}/api/v1/ticker", params={"symbol": sym}, timeout=8).json()["data"]
            return {"price": float(j["price"])}
        j = requests.get(f"{scanner3.SPOT}/api/v1/market/orderbook/level1", params={"symbol": sym}, timeout=8).json()["data"]
        return {"price": float(j["price"])}
    except Exception as e:
        return JSONResponse({"err": str(e)}, status_code=502)


@app.get("/healthz")
def health(): return {"ok": True}


@app.get("/api/telegram-chat")
def telegram_chat():
    """Setup helper: after TELEGRAM_TOKEN is set and you've sent your bot a message, this shows your chat id."""
    if not TG_TOKEN: return {"ok": False, "msg": "Set TELEGRAM_TOKEN in Render first, then send your bot any message and reload this page."}
    try:
        j = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", timeout=10).json()
    except Exception as e:
        return {"ok": False, "msg": f"Telegram not reachable: {type(e).__name__}"}
    if not j.get("ok"): return {"ok": False, "msg": "Telegram rejected the token: " + str(j.get("description"))}
    chats = {}
    for u in j.get("result", []):
        m = u.get("message") or u.get("channel_post") or {}
        c = m.get("chat") or {}
        if c.get("id"): chats[c["id"]] = c.get("first_name") or c.get("title") or c.get("username") or ""
    if not chats: return {"ok": False, "msg": "No messages yet. Open your bot in Telegram, press Start or send 'hi', then reload this page."}
    return {"ok": True, "set_TELEGRAM_CHAT_ID_to": [dict(chat_id=k, name=v) for k, v in chats.items()]}


@app.post("/api/test-notify")
def test_notify():
    if not (NTFY_TOPIC or (TG_TOKEN and TG_CHAT)): return {"ok": False, "msg": "No NTFY_TOPIC or TELEGRAM_TOKEN/TELEGRAM_CHAT_ID set on the server."}
    ok = push("Futures movers: test ✓", "Notifications are working. You'll get one when a coin turns to Enter now. Umlauts and emoji: ä ö ü ⚠", "white_check_mark")
    return {"ok": bool(ok), "log": PUSHLOG[:1]}


SW = """self.addEventListener('install',e=>self.skipWaiting());self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil(self.clients.matchAll({type:'window'}).then(c=>c.length?c[0].focus():self.clients.openWindow('/')))});"""


@app.get("/sw.js")
def sw():
    from fastapi.responses import Response
    return Response(SW, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.json")
def manifest():
    return {"name": "Futures Movers", "short_name": "Movers", "start_url": "/", "display": "standalone",
            "background_color": "#f4f4f1", "theme_color": "#101112",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"}, {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}]}


@app.get("/icon-{size}.png")
def icon(size: int):
    from fastapi.responses import FileResponse
    return FileResponse(os.path.join(os.path.dirname(__file__), f"icon-{512 if size >= 512 else 192}.png"), media_type="image/png")
