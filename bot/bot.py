#!/usr/bin/env python3
"""Futures-movers trading bot (Kraken Pro perpetuals).

Signals come from the app's own scanner (scanner3.py), so the bot and the app always agree.
Rules = the tested Combo: 1d Fib short, Trend + dip, Trend short, 4h Fib short v2;
500 EUR margin x2 per trade, max 3 open, max 2 x 4h Fib short, max 1 x 1d Fib short,
one trade per coin, entries 07-23 Berlin only (night / warned signals skipped).

MODE=paper (default): no orders are sent. Entries fill at the live bid/ask, exits are followed on
1-minute candles (target, stop, time limit), with Kraken fees and funding. Everything is reported
on Telegram and stored in bot.db.
MODE=live: real orders on Kraken through live.py (needs a key with trading rights). Money values are then USD.
"""
import json, os, queue, sqlite3, sys, threading, time, traceback
from zoneinfo import ZoneInfo

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import scanner3                       # noqa: E402  (the app's signal engine)
import kraken                         # noqa: E402

BER = ZoneInfo("Europe/Berlin")
MODE = os.getenv("MODE", "paper").strip().lower()
START = float(os.getenv("START_BALANCE", "1500"))
MARGIN = float(os.getenv("MARGIN", "500"))
LEV = float(os.getenv("LEVERAGE", "2"))
MAX_SLIP = float(os.getenv("MAX_SLIPPAGE", "0.005"))        # skip if the fill is >0.5% worse than the signal price
TG_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
KEY, SECRET = os.getenv("KRAKEN_KEY", "").strip(), os.getenv("KRAKEN_SECRET", "").strip()
DB = os.getenv("BOT_DB", os.path.join(HERE, "bot.db"))
EVERY = int(os.getenv("EVERY_SEC", "60"))
DAILY_STOP = float(os.getenv("DAILY_LOSS_LIMIT", str(MARGIN if MODE == "live" else START * 0.5)))   # 3-yr worst day was 0.87x margin
CUR = "USD" if MODE == "live" else "€"

COMBO = list(scanner3.COMBO)                   # priority order: fibS1d, trend, trendS, fibS4
LIMITS = dict(scanner3.COMBO_LIMITS); SLOTS = scanner3.COMBO_SLOTS
LIQ = (1 / LEV - 0.01) if LEV > 0 else 0.0
FEE_TAKER, FEE_MAKER, STOP_SLIP, FUND_DAY = 0.0005, 0.0002, 0.0005, 0.0003

LOCK = threading.RLock()
con = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
con.row_factory = sqlite3.Row
con.executescript("""
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, key TEXT UNIQUE, coin TEXT, sym TEXT, kind TEXT, name TEXT, side TEXT,
  signal_entry REAL, entry REAL, tp REAL, stop REAL, liq REAL, margin REAL, lev REAL, opened INTEGER, deadline INTEGER,
  last_check INTEGER, status TEXT, exit REAL, closed INTEGER, pnl REAL, mode TEXT);
CREATE TABLE IF NOT EXISTS seen(key TEXT PRIMARY KEY, t INTEGER, what TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
""")
for col, typ in (("size", "REAL"), ("stop_id", "TEXT"), ("tp_id", "TEXT"), ("cid", "TEXT"), ("exit_reason", "TEXT"), ("orig_size", "REAL"), ("tag", "TEXT"), ("req_size", "REAL")):   # live-trading fields
    try: con.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
    except sqlite3.OperationalError: pass
LIVE = None
if MODE == "live":
    import live
    LIVE = live.Live(kraken.Private(KEY, SECRET), lambda *a: log(*a), lambda m: tg(m), MAX_SLIP)
    def _tag_state(tag):
        with LOCK:
            r = con.execute("SELECT status FROM trades WHERE tag=?", (tag,)).fetchone()
        return r[0] if r else None
    LIVE.tag_state = _tag_state
    LIVE.load_noted = lambda: {x for x in (kv("noted") or "").split(",") if x}
    LIVE.save_noted = lambda syms: kv("noted", ",".join(sorted(syms)))
    LIVE.mark_sent = lambda t, size: update_trade(t, exit_reason="sent", req_size=size)


def kv(k, v=None):
    with LOCK:
        if v is None:
            r = con.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone(); return r[0] if r else None
        con.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, str(v)))


def log(*a): print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def safe(x):
    """Text for logs/messages with every secret removed (exception texts can contain the Telegram URL with the token)."""
    x = str(x)
    for sec in (TG_TOKEN, KEY, SECRET):
        if sec: x = x.replace(sec, "***")
    return x


OUTBOX = queue.Queue()
CLOSEALL = threading.Event()                 # set by the Telegram thread, executed by the main loop (one thread trades)


def tg(text):
    """Queue a Telegram message; a separate thread sends it, so a slow/unreachable Telegram never delays trading."""
    log("TG:", text.replace("\n", " | "))
    if TG_TOKEN and TG_CHAT: OUTBOX.put(text)


def sender():
    while True:
        text = OUTBOX.get()
        a = 0
        while True:                                          # an alert is never dropped during a Telegram/network outage
            try:
                r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                                  json={"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": True}, timeout=(5, 15))
                if r.status_code == 200: break
                log("telegram send failed", r.status_code, safe(r.text[:150]))
                if 400 <= r.status_code < 500 and r.status_code != 429: break   # refused for good (bad message, token, blocked)
                if r.status_code == 429: time.sleep(int((r.json().get("parameters") or {}).get("retry_after", 5)))
            except Exception as e:
                log("telegram send failed", type(e).__name__, safe(e)[:150])
            a += 1; time.sleep(min(60, 3 * a))


def _flush_tg(timeout=20):
    """Send what is queued right now (used before exiting at startup, when the sender thread isn't running yet)."""
    end = time.time() + timeout
    while not OUTBOX.empty() and time.time() < end and TG_TOKEN and TG_CHAT:
        text = OUTBOX.get()
        try: requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", json={"chat_id": TG_CHAT, "text": text}, timeout=(5, 10))
        except Exception: pass


def eur(x): return f"{x:+,.2f} {CUR}"


def fmt(p): return f"{p:.6g}"


# ---------------------------------------------------------------- account
def open_trades():
    """Open trades, including live entries still being confirmed ('opening'): they hold their slot."""
    with LOCK: return [dict(r) for r in con.execute("SELECT * FROM trades WHERE status IN ('open','opening','needs_you') AND mode=? ORDER BY opened", (MODE,))]


def realized(since=0):
    """Closed P&L of the CURRENT mode only (paper € and live USD are never mixed)."""
    with LOCK: return con.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE status NOT IN ('open','opening','needs_you','void') AND closed>=? AND mode=?", (since, MODE)).fetchone()[0]


def update_trade(t, **f):
    with LOCK: con.execute(f"UPDATE trades SET {','.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), t["id"]))


def equity(): return START + realized()


def unrealized(t, price):
    d = 1 if t["side"] == "LONG" else -1
    days = (time.time() - t["opened"]) / 86400
    N = (t.get("size") or 0) * t["entry"] if t.get("mode") == "live" else t["margin"] * t["lev"]
    return N * (d * (price - t["entry"]) / t["entry"] - 2 * FEE_TAKER - FUND_DAY * days)


# ---------------------------------------------------------------- exits
def close(t, status, px, when, size=None):
    d = 1 if t["side"] == "LONG" else -1
    if px is None:
        try: px = float((kraken.tickers().get(t["sym"]) or {}).get("last") or t["entry"])
        except Exception: px = t["entry"]
    N = (size or t.get("size") or 0) * t["entry"] if t.get("mode") == "live" else t["margin"] * t["lev"]
    days = max(0.0, (when - t["opened"]) / 86400)
    if status == "liquidated" and t.get("mode") != "live":
        pnl = -t["margin"]
    else:
        fee_out = FEE_MAKER if status == "target" else FEE_TAKER + (STOP_SLIP if status == "stopped" and t.get("mode") != "live" else 0)
        pnl = N * (d * (px - t["entry"]) / t["entry"] - FEE_TAKER - fee_out - FUND_DAY * days)
    with LOCK:
        con.execute("UPDATE trades SET status=?, exit=?, closed=?, pnl=? WHERE id=?", (status, px, int(when), round(pnl, 2), t["id"]))
    icon = {"target": "✅", "stopped": "🛑", "target, then stopped": "🛑", "time exit": "⏱", "liquidated": "💥", "closed": "✋"}.get(status, "•")
    tg(f"{icon} {t['coin']} {t['side'].lower()} closed: {status}\n{t['name']} · entry {fmt(t['entry'])} → exit {fmt(px)}\n"
       f"P&L {eur(pnl)}{' (estimate; Kraken shows the exact figure)' if t['mode'] == 'live' else ''} (on {t['margin']:.0f} {CUR} x{t['lev']:g}) · held {days:.1f} days\n"
       + (f"Account {equity():,.2f} € (paper)" if t["mode"] == "paper" else "Live trade"))


def manage_exits(T):
    now = int(time.time())
    for t in open_trades():
        if t.get("mode") == "live" or t["status"] != "open": continue          # live trades: Kraken itself + reconcile
        d = 1 if t["side"] == "LONG" else -1
        try:
            C = kraken.candles_1m(t["sym"], t["last_check"] - 60)
        except Exception as e:
            log("candles failed", t["sym"], safe(e))
            if now >= t["deadline"] + 3600:                     # no candles for an hour past the time limit: close at the ticker
                tk = T.get(t["sym"]) or {}
                px = float(tk.get("markPrice") or tk.get("last") or 0)
                if px: close(t, "time exit", px, now); tg(f"⚠️ {t['coin']}: no candle data from Kraken, closed at the current price.")
                elif kv("stuck_" + str(t["id"])) is None:
                    kv("stuck_" + str(t["id"]), now); tg(f"⚠️ {t['coin']}: past its time limit but Kraken gives no price for {t['sym']}. Check Kraken.")
            continue
        res = None; pre_deadline = None
        for ts, o, h, l, c in C:
            if ts < t["opened"]: continue                       # minute of the entry (and earlier) holds pre-entry prices
            if ts + 60 > t["deadline"]: break                   # only candles that end by the time limit
            pre_deadline = c
            if (l <= t["stop"]) if d == 1 else (h >= t["stop"]): res = ("stopped", t["stop"], ts + 30); break
            if (l <= t["liq"]) if d == 1 else (h >= t["liq"]): res = ("liquidated", t["liq"], ts + 30); break
            if (h >= t["tp"]) if d == 1 else (l <= t["tp"]): res = ("target", t["tp"], ts + 30); break
        if res is None and now >= t["deadline"]:
            tk = T.get(t["sym"]) or {}
            px = float((tk.get("bid") if d == 1 else tk.get("ask")) or tk.get("last") or 0)
            if now - t["deadline"] > 300 and pre_deadline:      # bot was down at the deadline: use the last price before it
                px = pre_deadline; res = ("time exit", px, t["deadline"])
            elif px: res = ("time exit", px, now)
        if res: close(t, *res)
        else:
            last = max([ts for ts, *_ in C], default=t["last_check"])
            with LOCK: con.execute("UPDATE trades SET last_check=? WHERE id=?", (int(min(last, now)), t["id"]))


# ---------------------------------------------------------------- entries
NONCRYPTO = {"Commodities", "xStocks", "Equities", "Forex", "Pre-IPO", "Indices"}
_ex = os.getenv("EXCLUDE_MARKETS", "").strip()
EXCLUDE = NONCRYPTO if _ex.lower() == "noncrypto" else {x.strip() for x in _ex.split(",") if x.strip()}   # Kraken categories


NEAR_LOW = float(os.getenv("SKIP_SHORT_NEAR_LOW") or "0.03")   # 3-year test: skipping shorts within 3% of the 20-candle low helped train AND test


def near_low(v):
    """How far the last closed 4h close is above the lowest low of the last 20 closed 4h candles (None if too few)."""
    if v is None or len(v) < 20: return None
    return float(v.c.iloc[-1]) / float(v.l.tail(20).min()) - 1


DOUBLE_BOTTOM = (os.getenv("SKIP_SHORT_DOUBLE_BOTTOM") or "0").strip().lower() in ("1", "true", "yes", "on")   # OFF: independent review found it was fitted to 2024 (no edge in 2026)


def closed_4h(sym):
    """Closed 4h candles for sym: from the scan's cache (refreshed every minute, no extra network call); one fetch
    only if the cache has nothing. None if no data."""
    with scanner3.CLOCK: v = scanner3.CACHE.get(("kraken", sym, "4h"))
    if v is None:
        try: scanner3.candles("kraken", sym, "4h")
        except Exception as e: log("candles fetch failed", sym, safe(e)); return None
        with scanner3.CLOCK: v = scanner3.CACHE.get(("kraken", sym, "4h"))
        if v is None: return None
    return v[v.t + 14400 <= time.time()].reset_index(drop=True)


def double_bottom(v, N=30, tol=0.015, gap=5, bounce=0.03):
    """True if the last N closed 4h candles show two lows within `tol` of each other, at least `gap` candles apart,
    with a rise of at least `bounce` between them (a double bottom: buyers defend that level). Exactly the definition
    used in the 3-year backtest. None if too few candles."""
    try:
        if v is None or len(v) < N: return None
        v = v.tail(N)
        L = v.l.values; H = v.h.values; idx = list(range(N))
        a = int(L.argmin()); far = [i for i in idx if abs(i - a) >= gap]
        if not far: return False
        b = min(far, key=lambda i: L[i]); x, y = sorted((a, b))
        return bool(L[b] <= L[a] * (1 + tol) and H[x:y + 1].max() >= max(L[a], L[b]) * (1 + bounce))
    except Exception as e:
        log("double-bottom check failed", safe(e)); return None


def candidates(scan):
    out = []
    for r in scan.get("results", []):
        if r.get("cat") in EXCLUDE: continue            # markets you chose not to trade (e.g. EXCLUDE_MARKETS=noncrypto)
        for z in r.get("setups") or []:
            if z.get("state") != "enter" or not z.get("entry") or z.get("kind") not in COMBO: continue
            out.append(((COMBO.index(z["kind"]), r.get("spread") if r.get("spread") is not None else 1.0, -(r.get("vol") or 0)), r, z))
    out.sort(key=lambda x: x[0])        # strategy priority, then the most liquid coin first (lowest spread, highest volume)
    return out


def skip(key, why, r, z, notify=True):
    PENDING.pop(key, None)
    with LOCK: con.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)", (key, int(time.time()), why))
    if notify: tg(f"⏭ {r['base']} {z['name']} {z.get('side', '').lower()} skipped: {why}")


SOFT = set()


def soft(key, why, r, z):
    """Temporary skip: told once, but the signal stays eligible while the scanner shows it as 'enter'."""
    if key not in SOFT: SOFT.add(key); tg(f"⏳ {r['base']} {z['name']} {z.get('side', '').lower()} not entered yet: {why}")


PENDING = {}      # signals waiting for a better price: key -> (kind, coin); they keep their place while still "enter"


def open_entries(scan, T):
    cands = candidates(scan)
    live = set()
    for _, r, z in cands:
        sid = int(z["at_close"]) if z.get("at_close") else f"{z['entry']:.8g}"
        live.add(f"{r['base']}|{z['kind']}|{sid}")
    for k in list(PENDING):
        if k not in live: PENDING.pop(k)                    # signal no longer valid: release its place
    for _, r, z in cands:
        try: _try_entry(r, z, T)
        except Exception as e:
            log("entry check failed", r.get("base"), z.get("kind"), safe(e)); traceback.print_exc()
            k = f"err|{r.get('base')}|{z.get('kind')}|{z.get('at_close') or z.get('entry')}"
            if k not in SOFT: SOFT.add(k); tg(f"⚠️ {r.get('base')} {z.get('name')}: entry check failed ({type(e).__name__}: {safe(e)[:120]}). Not traded; please tell Claude/check the log.")


def _try_entry(r, z, T):
    sid = int(z["at_close"]) if z.get("at_close") else f"{z['entry']:.8g}"
    key = f"{r['base']}|{z['kind']}|{sid}"            # one trade per signal candle, even if the entry price is refined later
    with LOCK:
        if con.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone(): return
        if con.execute("SELECT 1 FROM trades WHERE key=? AND status!='void'", (key,)).fetchone(): return   # already handled / being confirmed
    if z.get("warn"): skip(key, "⚠ " + "; ".join(z["warn"]), r, z, notify=False); return
    if kv("paused") == "1": skip(key, "bot is paused (/resume to restart)", r, z); return
    op = open_trades()
    with LOCK: rows = {r_[0] for r_ in con.execute("SELECT key FROM trades WHERE status IN ('open','opening','needs_you')")}
    held = [dict(kind=k2, coin=c2) for k_, (k2, c2) in PENDING.items() if k_ != key and k_ not in rows]   # places held by waiting signals
    op_all = op + held
    if len(op_all) >= SLOTS: skip(key, f"already {SLOTS} trades open", r, z); return
    if any(o["coin"] == r["base"] for o in op_all): skip(key, "already a trade on this coin", r, z); return
    lim = LIMITS.get(z["kind"])
    if lim is not None and sum(o["kind"] == z["kind"] for o in op_all) >= lim: skip(key, f"max {lim} × {z['name']} open", r, z); return
    if MODE == "paper" and equity() - MARGIN * len(op_all) < MARGIN: skip(key, "not enough free money for another trade", r, z); return
    if z.get("side") == "SHORT" and (NEAR_LOW > 0 or DOUBLE_BOTTOM):     # tested short filters (3-year Kraken backtest)
        v = closed_4h(r["sym"])
        if v is None or len(v) < 30:                                     # never trade unfiltered: wait, re-check next minute
            PENDING[key] = (z["kind"], r["base"]); soft(key, "4h chart data not available yet for the short filters", r, z); return
        dist = near_low(v)
        if NEAR_LOW > 0 and dist < NEAR_LOW:
            skip(key, f"last 4h close only {dist * 100:.1f}% above the lowest point of the last 20 4h candles (shorting at the bottom; tested filter)", r, z); return
        if DOUBLE_BOTTOM and double_bottom(v):
            skip(key, "double bottom on the 4h chart (last 5 days): buyers are defending that level (tested filter)", r, z); return
    side = z.get("side", "LONG"); d = 1 if side == "LONG" else -1
    tk = T.get(r["sym"]) or {}
    fill = float((tk.get("ask") if d == 1 else tk.get("bid")) or 0)
    sig = float(z["entry"])
    # price checks are not final: the signal is re-checked every minute while the app still says "enter"
    if not fill: PENDING[key] = (z["kind"], r["base"]); soft(key, "no live price from Kraken right now", r, z); return
    if d * (fill - sig) / sig > MAX_SLIP:
        PENDING[key] = (z["kind"], r["base"]); soft(key, f"price {fmt(fill)} is more than {MAX_SLIP * 100:g}% past the signal {fmt(sig)}; re-checking every minute", r, z); return
    # target and stop are the signal's own price levels (as tested and as shown in the app), not re-based on the fill
    tp = float(z["tp"]); stop = float(z["stop"]) if z.get("stop") else sig * (1 - d * 0.25)
    if d * (tp - fill) <= 0 or d * (fill - stop) <= 0: skip(key, f"price {fmt(fill)} is already beyond the target or stop", r, z); return
    tp_pct = abs(tp / fill - 1); st_pct = abs(stop / fill - 1)
    now = int(time.time())
    t = dict(key=key, coin=r["base"], sym=r["sym"], kind=z["kind"], name=z["name"], side=side, signal_entry=sig, entry=fill,
             tp=tp, stop=stop, liq=fill * (1 - d * LIQ), margin=MARGIN, lev=LEV,
             opened=now, deadline=now + int(float(z.get("hold", 5)) * 86400), last_check=now, status="open", mode=MODE)
    info = {}
    if MODE == "live":
        try: free = LIVE.p.wallet_usd()["available"]
        except Exception as e: soft(key, f"Kraken wallet not readable right now ({type(e).__name__})", r, z); return
        t["status"] = "opening"; t["tag"] = live.new_tag(); t["cid"] = LIVE.entry_cid(t)    # recorded BEFORE the order
        with LOCK:
            con.execute("DELETE FROM trades WHERE key=? AND status='void'", (key,))
            con.execute(f"INSERT INTO trades({','.join(t)}) VALUES({','.join('?' * len(t))})", tuple(t.values()))
            t["id"] = con.execute("SELECT id FROM trades WHERE key=?", (key,)).fetchone()[0]
        try: res, info = LIVE.open(t, sig, float(tk.get("bid") or 0), float(tk.get("ask") or 0), MARGIN, LEV, free)
        except Exception as e:                                    # result unknown: the row stays 'opening' and reconcile decides
            PENDING.pop(key, None)
            tg(f"⏳ {r['base']}: entry order sent but Kraken's answer was lost ({type(e).__name__}). Confirming from Kraken within 3 minutes; if nothing was filled, the signal is retried.")
            return
        if res == "pending":                                      # keep the 'opening' row: reconcile confirms it from Kraken
            PENDING.pop(key, None); update_trade(t, exit_reason="reported_filled")
            with LOCK: con.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)", (key, now, "opening"))
            tg(f"⏳ {r['base']}: entry sent, {info}."); return
        if res == "closed":                                       # stop rejected -> closed again at once: record the round trip
            PENDING.pop(key, None)
            update_trade(t, status="open", entry=info["entry"], size=info["size"], orig_size=info["size"]); t.update(entry=info["entry"], size=info["size"])
            with LOCK: con.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)", (key, now, "closed at once"))
            close(t, "closed", info["exit"], int(time.time()), info["size"]); return
        if res != "open":                                         # only returned when nothing is open on Kraken
            with LOCK: con.execute("DELETE FROM trades WHERE id=?", (t["id"],))
            if res == "soft": PENDING[key] = (z["kind"], r["base"]); soft(key, info, r, z)
            else: skip(key, info, r, z)
            return
        fill = info["entry"]; tp_pct = abs(tp / fill - 1); st_pct = abs(stop / fill - 1)
        update_trade(t, status="open", entry=fill, size=info["size"], orig_size=info.get("orig_size", info["size"]), stop_id=info["stop_id"], tp_id=info["tp_id"], liq=fill * (1 - d * LIQ), exit_reason=None)
        t.update(entry=fill, size=info["size"])
    PENDING.pop(key, None)
    with LOCK:
        if MODE != "live":
            con.execute(f"INSERT INTO trades({','.join(t)}) VALUES({','.join('?' * len(t))})", tuple(t.values()))
        con.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)", (key, now, "opened"))
    dl = time.strftime("%a %d %b %H:%M", time.localtime(t["deadline"]))
    tg(f"{'🟢' if d == 1 else '🔴'} {r['base']}: {side} opened ({MODE.upper() if MODE == 'live' else MODE})\n{z['name']} · {MARGIN:.0f} {CUR} x{LEV:g}"
       + ((f" · size {t['size']:g} · " + (("stop and target are on Kraken" if info.get("tp_id") else "stop is on Kraken, target is retried every minute") if info.get("stop_id") else "⚠️ stop NOT in place yet, the bot retries every minute")) if MODE == "live" else "") + "\n"
       f"Entry {fmt(fill)} (signal {fmt(sig)})\nTarget {fmt(t['tp'])} ({'+' if d == 1 else '−'}{tp_pct * 100:.3g}%)\n"
       f"Stop {fmt(t['stop'])} ({'−' if d == 1 else '+'}{st_pct * 100:.3g}%)\nTime limit {dl}\nOpen trades {len(op) + 1}/{SLOTS}")


# ---------------------------------------------------------------- reports / commands
def status_text(T=None):
    try: T = T or kraken.tickers()
    except Exception: T = {}
    op = open_trades(); lines = []
    for t in op:
        px = float((T.get(t["sym"]) or {}).get("last") or t["entry"])
        lines.append(f"• {t['coin']} {t['side'].lower()} ({t['name']}) entry {fmt(t['entry'])} now {fmt(px)} → {eur(unrealized(t, px))}"
                     + (" · ⚠️ NEEDS YOU (/resolve " + t['coin'] + ")" if t["status"] == "needs_you" else " · confirming entry" if t["status"] == "opening" else ""))
    mid = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))      # today 00:00 (Berlin)
    with LOCK:
        n = con.execute("SELECT COUNT(*), COALESCE(SUM(pnl>0),0) FROM trades WHERE status NOT IN ('open','opening','needs_you','void') AND mode=?", (MODE,)).fetchone()
    acct = (f"Live: closed P&L {eur(realized())} (wallet: /balance)" if MODE == "live" else f"Account {equity():,.2f} € (start {START:,.0f} €, total {eur(realized())})")
    return (f"Mode: {MODE}{' · PAUSED' if kv('paused') == '1' else ''}\n{acct}\n"
            f"Today {eur(realized(int(mid)))} · closed trades {n[0]} (won {n[1]})\nOpen {len(op)}/{SLOTS}:\n" + ("\n".join(lines) or "• none"))


def watchdog():
    hb = int(kv("heartbeat") or 0)
    if hb and time.time() - hb > 900 and kv("wd_alert") != str(hb):
        kv("wd_alert", hb); tg(f"⚠️ Bot: no completed scan since {time.strftime('%H:%M', time.localtime(hb))}. Check the server (journalctl -u futures-bot -n 50).")
    elif kv("wd_alert") not in (None, "", "0") and time.time() - hb < 300:
        kv("wd_alert", "0"); tg("✅ Bot: scanning again.")


def commands():
    off = int(kv("tg_offset") or 0)
    if not off:                                             # first start: ignore commands queued before the bot existed
        try:
            u = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", params={"offset": -1}, timeout=20).json().get("result") or []
            if u: off = u[-1]["update_id"] + 1; kv("tg_offset", off)
        except Exception as e: log("telegram init", type(e).__name__)
    while TG_TOKEN and TG_CHAT:
        try:
            r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", params={"offset": off, "timeout": 50}, timeout=60).json()
            watchdog()
            if not r.get("ok"):
                log("telegram poll error", safe(r)[:200]); time.sleep(30); continue
            for u in r.get("result", []):
                off = u["update_id"] + 1; kv("tg_offset", off)
                m = u.get("message") or {}
                if str((m.get("chat") or {}).get("id")) != TG_CHAT: continue
                w = (m.get("text") or "").strip().split()
                c = w[0].split("@")[0].lower() if w else ""
                if c == "/status": tg(status_text())
                elif c == "/pause": kv("paused", "1"); tg("⏸ Paused: no new trades. Open trades keep their target/stop/time limit. /resume to restart.")
                elif c == "/resume" and CLOSEALL.is_set(): tg("Close-all is still running; /resume works once it reports done.")
                elif c == "/resume" and kv("paused") != "1": tg("Not paused: the bot is already trading.")
                elif c == "/resume":
                    if kv("guard_day") == time.strftime("%Y-%m-%d"):          # paused by the daily brake today: allow another limit
                        today = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
                        kv("guard_base", realized(int(today))); kv("guard_base_day", time.strftime("%Y-%m-%d")); kv("guard_day", "")
                    kv("paused", "0"); tg("▶️ Resumed: new signals will be traded again.")
                elif c == "/balance": tg(balance_text())
                elif c == "/trades": tg(trades_text())
                elif c == "/resolve":
                    if MODE != "live": tg("/resolve only applies in live mode.")
                    elif len(w) < 2: tg("Send /resolve COIN (e.g. /resolve SOL) after you checked and fixed that coin on Kraken.")
                    else:
                        kv("resolve_" + w[1].upper(), "force" if len(w) > 2 and w[2].lower() == "force" else "1")
                        tg(f"OK, checking {w[1].upper()} within a minute.")
                elif c == "/closeall":
                    if MODE != "live": tg("/closeall only applies in live mode.")
                    elif len(w) > 1 and w[1].lower() == "yes":
                        kv("paused", "1"); kv("closeall", "1"); kv("ca_flat", 0); tg("🚨 Closing all bot positions at market and pausing new trades…")
                        CLOSEALL.set()
                    else: tg("This closes ALL bot positions at market price and pauses the bot. To confirm send: /closeall yes")
                elif c in ("/help", "/start"): tg("Commands:\n/status – account and open trades\n/pause – stop new trades\n/resume – trade again\n/trades – totals per strategy + last 10 trades\n/balance – Kraken futures wallet\n/closeall – (live only) close everything at market\n/resolve COIN – (live only) after you fixed a 'needs you' trade on Kraken")
        except Exception as e:
            log("telegram poll", type(e).__name__, safe(e)[:150]); time.sleep(10)


def trades_text():
    with LOCK:
        rows = [dict(r) for r in con.execute("SELECT * FROM trades WHERE status!='void' AND mode=? ORDER BY opened", (MODE,))]
    closed = [t for t in rows if t["status"] not in ("open", "opening", "needs_you")]
    if not rows: return "No trades yet."
    out = [f"All trades: {len(rows)} ({len(closed)} closed, {len(rows) - len(closed)} open)",
           f"Total P&L (closed): {eur(sum(t['pnl'] for t in closed))} · won {sum(t['pnl'] > 0 for t in closed)}/{len(closed)}", ""]
    for k in COMBO:
        g = [t for t in closed if t["kind"] == k]
        if g: out.append(f"{scanner3.STRAT[k]['name']}: {len(g)} trades, {eur(sum(t['pnl'] for t in g))}, won {sum(t['pnl'] > 0 for t in g)}")
    out.append("\nLast 10:")
    for t in rows[-10:][::-1]:
        when = time.strftime("%d.%m %H:%M", time.localtime(t["opened"]))
        out.append(f"{when} {t['coin']} {t['side'].lower()} {t['name']}: " + ("open" if t["status"] == "open" else "confirming entry" if t["status"] == "opening" else "NEEDS YOU" if t["status"] == "needs_you" else f"{t['status']} {eur(t['pnl'] or 0)}"))
    return "\n".join(out)


def balance_text():
    if not (KEY and SECRET): return "No Kraken key set (KRAKEN_KEY / KRAKEN_SECRET)."
    try:
        w = kraken.Private(KEY, SECRET).wallet_usd()
        return f"Kraken futures wallet: {w['balance']:,.2f} USD (available margin {w['available']:,.2f} USD)"
    except Exception as e:
        return f"Kraken key check failed: {safe(e)}"


def live_step():
    """Emergency close first (it must work even if something else fails), then the per-trade check against Kraken."""
    with LOCK: req = [(r_[0][8:], r_[1]) for r_ in con.execute("SELECT k, v FROM kv WHERE k LIKE 'resolve_%' AND v!=''")]
    for rc, how in req:                                          # one request per coin (several can wait at once)
        kv("resolve_" + rc, "")
        T_ = [t for t in open_trades() if t.get("mode") == "live" and t["coin"].upper() == rc]
        if not T_: tg(f"/resolve: no open bot trade on {rc}.")
        for t in T_:
            try: tg(LIVE.resolve(t, int(time.time()), close, force=(how == "force")))
            except Exception as e: tg(f"⚠️ /resolve {rc} failed ({type(e).__name__}); try again in a minute.")
    if CLOSEALL.is_set():
        try: LIVE.close_all([t for t in open_trades() if t.get("mode") == "live"], update_trade)
        except Exception as e: log("close-all error", type(e).__name__, safe(e)[:200])
    try:
        LIVE.reconcile([t for t in open_trades() if t.get("mode") == "live"], int(time.time()), close, update_trade)
        kv("rec_fail", 0)
        lt = [t for t in open_trades() if t.get("mode") == "live" and t["status"] != "needs_you"]   # 'needs you' trades: yours to fix
        if CLOSEALL.is_set() and lt:                                   # Kraken flat for 10 min but fills never add up -> stop waiting
            try: held = {p["symbol"] for p in LIVE.p.open_positions()}
            except Exception: held = None
            n = int(kv("ca_flat") or 0) + 1 if held is not None and not any(t["sym"] in held for t in lt) else 0
            kv("ca_flat", n)
            if n >= 10:
                CLOSEALL.clear(); kv("closeall", "0"); kv("ca_flat", 0)
                tg("⚠️ Close-all: Kraken shows none of the bot's positions for 10 minutes, but some exits could not be confirmed from fills. Please check Kraken; the bot stays paused (/resume works now).")
        if CLOSEALL.is_set() and not lt:                               # done only when Kraken confirmed every exit
            ny = [t["coin"] for t in open_trades() if t.get("mode") == "live" and t["status"] == "needs_you"]
            CLOSEALL.clear(); kv("closeall", "0"); kv("ca_flat", 0); tg("✅ Close-all done: Kraken confirms every bot position is closed. The bot stays paused; /resume to trade again."
                                                                       + (f"\n⚠️ Not touched (need you): {', '.join(ny)}" if ny else ""))
    except Exception as e:
        n = int(kv("rec_fail") or 0) + 1; kv("rec_fail", n); log("reconcile failed", type(e).__name__, safe(e)[:200])
        if n == 5: tg(f"⚠️ Bot: could not read positions/orders from Kraken for 5 minutes ({type(e).__name__}). Stops already on Kraken stay active, but a trade whose stop was not yet confirmed may be unprotected — please check Kraken. Retrying.")


def loss_guard():
    """Emergency brake: after a loss of DAILY_LOSS_LIMIT in one day, no new entries until /resume (open trades keep their exits)."""
    today = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
    day = time.strftime("%Y-%m-%d"); base = float(kv("guard_base") or 0) if kv("guard_base_day") == day else 0.0
    if kv("paused") != "1" and realized(int(today)) - base <= -DAILY_STOP:
        kv("paused", "1"); kv("guard_day", day)
        tg(f"🛑 Daily loss limit reached ({eur(realized(int(today)))}). New trades are paused; open trades keep their stop and target. Send /resume to continue.")


def daily_report():
    now = time.localtime()
    if now.tm_hour == 22 and kv("report_day") != time.strftime("%Y-%m-%d"):
        kv("report_day", time.strftime("%Y-%m-%d")); tg("📊 Daily report\n" + status_text())


# ---------------------------------------------------------------- main
def main():
    os.environ["TZ"] = "Europe/Berlin"; time.tzset()
    if time.localtime().tm_gmtoff not in (3600, 7200):     # keep running (trades need no local time), but say so
        tg("⚠️ Bot: the server has no Berlin time zone data (install tzdata: apt install tzdata). Daily report and daily loss limit use UTC days until then.")
    import fcntl
    global _LOCKF
    _LOCKF = open(DB + ".lock", "w")
    try: fcntl.flock(_LOCKF, fcntl.LOCK_EX | fcntl.LOCK_NB)        # only ONE bot may run on this database
    except OSError:
        print("Another bot process is already running on this database; exiting."); sys.exit(1)
    if MODE not in ("paper", "live"):
        print("MODE must be paper or live."); sys.exit(1)
    if not (LEV > 0 and MARGIN > 0 and DAILY_STOP > 0):
        print("LEVERAGE, MARGIN and DAILY_LOSS_LIMIT must all be above 0."); sys.exit(1)
    if MODE == "live" and LEV > 2:
        print("LEVERAGE above 2 is refused in live mode: on some markets the 25% safety stop would sit at or beyond the liquidation price."); sys.exit(1)
    if MODE == "live" and not (KEY and SECRET):
        print("MODE=live needs KRAKEN_KEY and KRAKEN_SECRET."); sys.exit(1)
    if MODE == "live":                                     # the key must really work before any trade
        try: LIVE.p.wallet_usd(); LIVE.p.open_orders()
        except Exception as e:
            print("MODE=live: the Kraken key does not work:", safe(e)[:200]); tg(f"🚨 Bot NOT started: the Kraken key does not work in live mode ({safe(e)[:150]})."); _flush_tg(); sys.exit(1)
    if MODE == "live":
        tg(f"🤖⚠️ Bot started in LIVE mode: real orders on Kraken. {MARGIN:.0f} USD margin x{LEV:g} per trade · max {SLOTS} open · "
           f"daily loss pause at −{DAILY_STOP:,.0f} USD\n{balance_text()}\nSend /help for commands, /closeall yes to close everything.")
    else:
        tg(f"🤖 Bot started ({MODE} mode). Account {equity():,.2f} € · {MARGIN:.0f} € x{LEV:g} per trade · max {SLOTS} open\n{balance_text()}\nSend /help for commands.")
    if EXCLUDE: tg("🚫 Not trading these Kraken market types: " + ", ".join(sorted(EXCLUDE)))
    if NEAR_LOW > 0: tg(f"🧭 Filter on: no short when the price is within {NEAR_LOW * 100:g}% of its 20-candle (4h) low.")
    if DOUBLE_BOTTOM: tg("🧭 Filter on: no short when the 4h chart shows a double bottom (last 30 candles).")
    other = "paper" if MODE == "live" else "live"
    with LOCK: n_other = con.execute("SELECT COUNT(*) FROM trades WHERE status IN ('open','opening') AND mode=?", (other,)).fetchone()[0]
    if n_other and other == "live":
        tg(f"🚨 {n_other} LIVE trade(s) are still open but the bot now runs in {MODE} mode: they are NOT managed (no time exit, no stop repair). Their stop/target on Kraken stay. Switch back to live or close them on Kraken.")
    elif n_other: tg(f"ℹ️ {n_other} {other} trade(s) from before are left as they are; {MODE} mode does not manage them.")
    if kv("paused") == "1": tg("⏸ Note: the bot is PAUSED (no new trades). Send /resume to trade again.")
    kv("heartbeat", int(time.time()))                       # the first scan after a restart can take ~1 minute
    if MODE == "live" and kv("closeall") == "1":
        CLOSEALL.set(); tg("🚨 Close-all was still running before the restart — continuing.")
    threading.Thread(target=sender, daemon=True).start()
    threading.Thread(target=commands, daemon=True).start()
    fails = 0
    while True:
        t0 = time.time()
        try:
            if LIVE: live_step()                                # first, and independent of the public price feed
            T = kraken.tickers()
            manage_exits(T)
            loss_guard()
            scan = scanner3.run()
            open_entries(scan, kraken.tickers())                # fresh bid/ask: the scan itself takes ~15 s
            kv("heartbeat", int(time.time()))
            uni, errs = scan.get("universe", 0), scan.get("errors", 0)
            low = int(kv("scan_low") or 0) + 1 if (not uni or errs > 0.5 * uni) else 0; kv("scan_low", low)
            if low == 10: tg(f"⚠️ Bot: the scan failed on {errs} of {uni} markets for 10 minutes in a row (analysis errors). Signals are being missed; check the log.")
            if low == 0 and int(kv("scan_lowsent") or 0): kv("scan_lowsent", 0); tg("✅ Bot: scan covers all markets again.")
            if low >= 10: kv("scan_lowsent", 1)
            daily_report()
            if fails >= 5: tg("✅ Scanning works again.")
            fails = 0
            log(f"scan ok: {len(scan.get('results', []))} markets, {len(open_trades())} open, {time.time() - t0:.0f}s")
        except SystemExit: raise
        except Exception as e:
            fails += 1; log("loop error", type(e).__name__, safe(e)[:300])
            if fails == 5: tg(f"⚠️ Bot: 5 failed scans in a row ({type(e).__name__}: {safe(e)[:150]}). It keeps retrying.")
        time.sleep(max(5, EVERY - (time.time() - t0)))


if __name__ == "__main__":
    main()
