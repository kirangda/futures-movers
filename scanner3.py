#!/usr/bin/env python3
"""KuCoin movers v3: top % change + volume (futures if reachable, else spot),
1h/4h/1d trend, candle + chart patterns, Fibonacci per TF, direction verdict,
five backtested setups, +1.2% take-profit, and a no-stop history check (how deep and how long
positions went before reaching +1%)."""
import time, sys, json, threading
from concurrent.futures import ThreadPoolExecutor
import requests, numpy as np, pandas as pd
from kucoin_scanner import ema, rsi, atr, trend, candle_patterns, chart_patterns

SPOT, FUT = "https://api.kucoin.com", "https://api-futures.kucoin.com"
KR = "https://futures.kraken.com"           # Kraken Pro perpetual futures (EU: MiFID venue "mtf")
KR_EXCLUDE = {"Stablecoin", "Forex", "Pre-IPO", "Indices"}   # crypto, stocks (xStocks, Equities) and commodities are scanned
KR_RES = {"1h": ("1h", 3600), "4h": ("4h", 14400), "1d": ("1d", 86400)}
CAPITAL, LEV = 1000.0, 2.0
FEE_RT = 0.0010                  # Kraken futures: 0.05% taker in + 0.05% out (spread comes on top)
TP = 0.012                       # 1.2% price move (~1.1% net after fees)
MIN_VOL = 1_000_000              # 24h volume rule (USD), same as in the Kraken test
SHORT_STOP = 0.25                # safety stop on every short: close if price rises 25% above the entry
EXCL = {"USDC", "USDT", "DAI", "TUSD", "FDUSD", "USDD", "PYUSD", "XAUT", "PAXG", "EUR", "USDE", "USD1"}
STOCKS = {"GOOGL", "TSLA", "META", "AAPL", "NVDA", "MSFT", "AMZN", "COIN", "MSTR", "SPY", "QQQ", "HOOD", "CRCL", "NFLX", "AMD"}
ETFS = {"SOXS", "SOXL", "TQQQ", "SQQQ", "SPXL", "SPXS", "TSLL", "NVDL", "MSTU", "MSTZ"}
NON_CRYPTO = {"XAG", "XAU", "XPT", "XPD", "APLD", "SKHYNIX", "SPCX", "OIL", "WTI", "BRENT", "NATGAS"}   # metals, stocks, commodities
S = requests.Session()


def jget(base, path, **p):
    for _ in range(3):
        r = S.get(base + path, params=p, timeout=15)
        if r.status_code == 429: time.sleep(1.5); continue
        j = r.json()
        if j.get("code") == "200000": return j["data"]
        time.sleep(1)
    raise RuntimeError(f"{path} {p}")


def kget(path, **p):
    for a in range(3):
        try:
            r = S.get(KR + path, params=p, timeout=15)
            if r.status_code == 200: return r.json()
        except Exception: pass
        time.sleep(1 + a)
    raise RuntimeError(f"Kraken {path} {p}")


_KR_INST = {"t": 0, "d": None}
def kraken_instruments():
    if _KR_INST["d"] is None or time.time() - _KR_INST["t"] > 3600:
        _KR_INST["d"] = {i["symbol"]: i for i in kget("/derivatives/api/v3/instruments")["instruments"]}; _KR_INST["t"] = time.time()
    return _KR_INST["d"]


def kraken_ok():
    try: kget("/derivatives/api/v3/tickers/PF_XBTUSD"); return True
    except Exception: return False


def futures_ok():
    try: jget(FUT, "/api/v1/timestamp"); return True
    except Exception: return False


def universe(src):
    if src == "kraken":
        I = kraken_instruments()
        rows = []
        for t in kget("/derivatives/api/v3/tickers")["tickers"]:
            i = I.get(t["symbol"])
            if not i or t.get("tag") != "perpetual" or not t["symbol"].startswith("PF_") or t.get("suspended"): continue
            if not i.get("mtf") or not i.get("tradeable") or i.get("category") in KR_EXCLUDE: continue   # EU-tradable (MiFID venue) only
            b = i.get("base") or t["pair"].split(":")[0]
            rows.append(dict(sym=t["symbol"], base="BTC" if b == "XBT" else b, cat=i.get("category"), chg=(t.get("change24h") or 0) / 100,
                             vol=float(t.get("volumeQuote") or 0), last=float(t.get("last") or t.get("markPrice") or 0),
                             funding=float(t.get("relativeFundingRate") or 0),
                             spread=((t["ask"] - t["bid"]) / t["last"]) if t.get("ask") and t.get("bid") and t.get("last") else None))
        c = pd.DataFrame(rows)
        c["vrank"] = c.vol.rank(ascending=False, method="min")
        return c[(c.vol >= MIN_VOL) & (c["last"] > 0)]       # every EU market that passes the volume rule (as in the backtest)
    if src == "futures":
        c = pd.DataFrame(jget(FUT, "/api/v1/contracts/active"))
        c = c[(c.quoteCurrency == "USDT") & c.symbol.str.endswith("USDTM")].copy()
        if "assetClass" in c:            # KuCoin labels every contract: keep crypto only (no stocks, metals, oil)
            c = c[c.assetClass.fillna("CRYPTO") == "CRYPTO"].copy()
        c["base"] = c.baseCurrency.replace({"XBT": "BTC"})
        c["chg"] = pd.to_numeric(c.priceChgPct, errors="coerce")
        c["vol"] = pd.to_numeric(c.turnoverOf24h, errors="coerce")
        c["last"] = pd.to_numeric(c.lastTradePrice, errors="coerce")
        c["funding"] = pd.to_numeric(c.get("fundingFeeRate"), errors="coerce")
        c["sym"] = c.symbol
    else:
        c = pd.DataFrame(jget(SPOT, "/api/v1/market/allTickers")["ticker"])
        c = c[c.symbol.str.endswith("-USDT")].copy()
        c["base"] = c.symbol.str.split("-").str[0]
        c["chg"] = pd.to_numeric(c.changeRate, errors="coerce")
        c["vol"] = pd.to_numeric(c.volValue, errors="coerce")
        c["last"] = pd.to_numeric(c["last"], errors="coerce")
        c["funding"] = np.nan; c["sym"] = c.symbol
    bad = c.base.isin(EXCL) | c.base.isin(ETFS) | c.base.isin(NON_CRYPTO) | c.base.str.contains(r"(?:3L|3S|2L|2S|UP|DOWN)$") | \
          c.base.apply(lambda b: b.endswith("ON") and b[:-2] in STOCKS)
    c["vrank"] = c.vol.rank(ascending=False, method="min")      # 1 = most traded
    c = c[~bad & (c.vol >= MIN_VOL)].dropna(subset=["chg", "last"])
    c["abschg"] = c.chg.abs()
    top = pd.concat([c.nlargest(8, "chg"), c.nsmallest(4, "chg"), c.nlargest(6, "vol")]).drop_duplicates("sym")
    return top


def live_price(src, sym):
    with CLOCK: df = CACHE.get((src, sym, "1h"))
    return float(df.c.iloc[-1]) if df is not None and len(df) else None


def _fetch(src, sym, tf, pages=None):
    now = int(time.time())
    if src == "kraken":
        res, sec = KR_RES[tf]
        n = KEEP[tf] if pages is None else 12 * pages        # full history first, then only the newest candles
        d = kget(f"/api/charts/v1/trade/{sym}/{res}", **{"from": now - sec * (n + 1), "to": now})["candles"]
        df = pd.DataFrame([(c["time"] / 1000, float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]), float(c["volume"])) for c in d],
                          columns=["t", "o", "h", "l", "c", "v"])
        df["q"] = df.v * df.c                                 # turnover in USD (1 contract = 1 coin)
        return df.drop_duplicates("t").sort_values("t").reset_index(drop=True)
    if src == "futures":
        g = {"1h": 60, "4h": 240, "1d": 1440}[tf]; pages = pages or {"1h": 7, "4h": 4, "1d": 1}[tf]
        frames, end = [], now * 1000
        for _ in range(pages):          # API returns max 200 candles ending at `to`; page backwards
            d = jget(FUT, "/api/v1/kline/query", symbol=sym, granularity=g, to=end)
            if not d: break
            frames += d; end = int(d[0][0]) - 1
            if len(d) < 200: break
        df = pd.DataFrame([(list(r[:7]) + [0] * 7)[:7] for r in frames], columns=["t", "o", "h", "l", "c", "v", "q"]).astype(float)  # q = turnover in USDT
        df["t"] = df.t / 1000
    else:
        typ, sec, n = {"1h": ("1hour", 3600, 1500), "4h": ("4hour", 14400, 800), "1d": ("1day", 86400, 200)}[tf]
        d = jget(SPOT, "/api/v1/market/candles", symbol=sym, type=typ, startAt=now - sec * n, endAt=now)
        df = pd.DataFrame(d, columns=["t", "o", "c", "h", "l", "v", "q"]).astype(float)[["t", "o", "h", "l", "c", "v", "q"]]
    return df.drop_duplicates("t").sort_values("t").reset_index(drop=True)


CACHE, CLOCK = {}, threading.Lock()
KEEP = {"1h": 1500, "4h": 800, "1d": 200}


def candles(src, sym, tf):
    """Full history on first call, then only the newest page merged into the cached history."""
    key = (src, sym, tf)
    with CLOCK: old = CACHE.get(key)
    if old is None:
        df = _fetch(src, sym, tf)
    else:
        new = _fetch(src, sym, tf, pages=1) if src in ("futures", "kraken") else _fetch(src, sym, tf)
        df = pd.concat([old, new]).drop_duplicates("t", keep="last").sort_values("t").tail(KEEP[tf]).reset_index(drop=True)
    with CLOCK: CACHE[key] = df
    return df.iloc[:-1].reset_index(drop=True)   # drop the still-forming candle


def fib(df, look):
    d = df.iloc[-look:].reset_index(drop=True)
    ih, il = int(d.h.idxmax()), int(d.l.idxmin()); H, L = d.h[ih], d.l[il]; R = H - L; p = d.c.iloc[-1]
    up = ih > il
    lv = {r: (H - r * R) if up else (L + r * R) for r in (0.236, 0.382, 0.5, 0.618, 0.786)}
    ratio = (H - p) / R if up else (p - L) / R
    # 0 = end of the leg, 1 = start of the leg; extensions project beyond the leg's end
    full = {0.0: H if up else L, 1.0: L if up else H}
    ext = {e: (L + e * R) if up else (H - e * R) for e in (1.272, 1.618)}
    return dict(up=up, ratio=ratio, high=H, low=L, levels=lv, full=full, ext=ext, look=look,
                t_hi=float(d.t[ih]), t_lo=float(d.t[il]))


def no_stop_history(h1, d):
    """Enter every hourly close in direction d; how often +TP was reached, how long it took,
    and how far price went against the position first."""
    c, h, l = h1.c.values, h1.h.values, h1.l.values; n = len(c)
    hit24 = hit72 = hit_any = 0; tt, mae_hit, mae_open, tot = [], [], [], 0
    for i in range(50, n - 1):
        e = c[i]; tgt = e * (1 + d * TP); worst = 0.0; done = False; tot += 1
        for j in range(i + 1, n):
            adv = (e - l[j]) / e if d == 1 else (h[j] - e) / e
            worst = max(worst, adv)
            if (h[j] >= tgt) if d == 1 else (l[j] <= tgt):
                k = j - i; hit_any += 1; hit24 += k <= 24; hit72 += k <= 72
                tt.append(k); mae_hit.append(worst); done = True; break
        if not done: mae_open.append(worst)
    allmae = np.array(mae_hit + mae_open) * 100
    return dict(n=tot, days=round(tot / 24), hit24=hit24 / tot, hit72=hit72 / tot, hit=hit_any / tot,
                med_h=float(np.median(tt)) if tt else None, p90_h=float(np.percentile(tt, 90)) if tt else None,
                mae_med=float(np.median(allmae)), mae_p90=float(np.percentile(allmae, 90)), mae_max=float(allmae.max()),
                liq=float((allmae >= (100 / LEV - 1)).mean()), over10=float((allmae >= 10).mean()),
                stuck=len(mae_open), stuck_worst=float(max(mae_open) * 100) if mae_open else 0.0)


# Backtest results (2 years, 2 Dec 2024 - 2 Dec 2026, 185 futures coins, 1,000 EUR at 2x, 1.2% target,
# one trade at a time, every trade followed on 1h candles). Rank = order the app prefers when several setups fire.
# The live signal code below is the SAME logic as that backtest (same conditions, cooldowns and volume rule),
# run on recent closed candles: a setup says "Enter now" when the backtest would have entered at this moment.
STRAT = {   # Kraken Pro 3-year test (4 Dec 2023 - 3 Dec 2026), EU perps, 1M USD volume rule, 1,000 EUR at 2x per trade, real costs
            # (0.05% taker in, 0.02% maker at target, half the spread per market order, funding); entries 07-23 Berlin; checked on KuCoin data
    "fibS1d": dict(rank=1, name="1d Fib short",           hold=10, won=53.4, avg=58.6, n=483,  liq=0,  side="SHORT", tf="1d", note="daily swing; −10% target, stop at the 0.786 level; KuCoin +56.9 EUR per trade"),
    "trend":  dict(rank=2, name="Trend + dip",            hold=5,  won=92.7, avg=14.0, n=289,  liq=0,  side="LONG",  tf="4h", note="+2% target, −25% safety stop; KuCoin +9.1 EUR per trade; skip ⚠"),
    "trendS": dict(rank=3, name="Trend + rally (short)",  hold=5,  won=91.5, avg=6.7,  n=129,  liq=0,  side="SHORT", tf="4h", note="−2% target, +25% safety stop; KuCoin +14.2 EUR per trade; skip ⚠"),
    "fibS4":  dict(rank=4, name="4h Fib short v2",        hold=5,  won=69.2, avg=13.1, n=3635, liq=0,  side="SHORT", tf="4h", note="−4% target, stop at the 0.786 level; KuCoin +12.0 EUR per trade"),
    "boll":   dict(rank=5, name="Bollinger reclaim",      hold=5,  won=87.5, avg=-5.2, n=1750, liq=0,  side="LONG",  tf="4h", note="lost money after costs"),
    "rsi":    dict(rank=6, name="RSI oversold",           hold=5,  won=87.9, avg=-5.7, n=149,  liq=0,  side="LONG",  tf="4h", note="lost money after costs"),
    "fib4h":  dict(rank=7, name="4h Fib · 4h candle",     hold=10, won=92.6, avg=-1.1, n=7975, liq=26, side="LONG",  tf="4h", note="21:11 rules (long + short): lost money in the 3-year test, 26 liquidations"),
    "blowS":  dict(rank=8, name="Blow-off top short (watch only)", hold=5, won=87.5, avg=49.5, n=32, liq=0, side="SHORT", tf="1d",
                   note="WATCH ONLY, not traded by the bot: only 32 trades in 3 years (+49.6 € per trade in 2023-25, +49.1 € in 2025-26); too few to trust yet"),
}
# exits per strategy: target, safety stop (fraction against the entry; "fib" = at the 0.786 level, max 25%)
EXIT = {"fibS1d": (0.10, "fib"), "trend": (0.02, 0.25), "trendS": (0.02, 0.25), "fibS4": (0.04, "fib"),
        "boll": (0.012, None), "rsi": (0.012, None), "fib4h": (0.012, None), "blowS": (0.06, 0.20)}
COMBO = ("fibS1d", "trend", "trendS", "fibS4")   # Kraken 3 years, 1,500 EUR, 500 EUR x2 per trade, max 3 open: +6,450 EUR (KuCoin 2.3 yrs +4,895 EUR)
COMBO_LIMITS = {"fibS4": 2, "fibS1d": 1}; COMBO_SLOTS = 3
AWAKE = (7, 23)                                  # tested entries: 07:00-23:00 Berlin only
STEP = {"1h": 3600, "4h": 14400}
WINDOW = {"4h": 3600}          # how long an "Enter now" stays valid after the candle that triggered it
VOL_MIN = MIN_VOL                           # 24h turnover (USD) at the signal candle, as in the backtest
LOOKBACK = 150                              # closed 4h candles replayed to rebuild cooldowns


def _row(key, **kw):
    st = STRAT[key]
    row = dict(kind=key, name=st["name"], rank=st["rank"], hold=st["hold"], won=st["won"], avg=st["avg"], n=st["n"], lq_bt=st["liq"],
               hr=st["won"], hev=st["won"], lq=0.0, tf=st.get("tf", "4h"), ctf=st.get("tf", "4h"), r=None, lvl=None, fail=None, warn=[], side=st["side"],
               combo=key in COMBO, target_pct=EXIT[key][0] * 100)
    row.update(kw); return row


def _entry_state(row, e, price, closed_at, window):
    """Valid only shortly after the trigger candle closed and while price is within 0.5% of the entry."""
    d = 1 if row.get("side", "LONG") == "LONG" else -1
    tp, st = EXIT.get(row["kind"], (TP, None))
    row.update(state="enter", entry=e, tp=e * (1 + d * tp))
    if st == "fib" and row.get("fail"):                 # stop at the 0.786 level, never more than 25% away
        row["stop"] = e * (1 - d * min(abs(row["fail"] - e) / e, 0.25))
    elif isinstance(st, float): row["stop"] = e * (1 - d * st)
    elif d == -1: row["stop"] = e * (1 + SHORT_STOP)    # other shorts: +25% safety stop
    if row["kind"] in COMBO and row.get("at_close") is not None:
        hr = pd.Timestamp(row["at_close"], unit="s", tz="UTC").tz_convert("Europe/Berlin").hour
        if not (AWAKE[0] <= hr < AWAKE[1]):
            row["warn"].append("Night signal (outside 07–23 Berlin): the tested rules skip it.")
    mv = d * (price - e) / e
    if time.time() - closed_at > window or mv >= 0.005: row.update(state="missed")
    elif mv <= -0.01: row.update(state="touched")


def _arr(df):
    q = df.q.values if "q" in df else df.v.values * df.c.values
    return df.t.values, df.o.values, df.h.values, df.l.values, df.c.values, q


def _vol_ok(q, j): return j >= 5 and q[j - 5:j + 1].sum() >= VOL_MIN


def daily_up_at(d1):
    """Backtest rule per day: the PREVIOUS daily close above its EMA20 and EMA20 above EMA50. Returns day-start -> bool."""
    c = d1.c; e20, e50 = ema(c, 20), ema(c, 50)
    up = ((c > e20) & (e20 > e50)).shift(1).fillna(False).values
    return {int(t // 86400 * 86400): bool(u) for t, u in zip(d1.t.values, up)}, bool(c.iloc[-1] > e20.iloc[-1] > e50.iloc[-1])


def pump_warnings(df, j=None):
    """The conditions that came before every liquidation in testing (on closed 4h candles, at candle j)."""
    t, o, h, l, c, q = _arr(df); j = len(c) - 1 if j is None else j; w = []
    if j < 47: return ["Not enough history to judge this coin."]
    r24 = c[j] / c[j - 6] - 1; r72 = c[j] / c[j - 18] - 1; r7 = c[j] / c[j - 42] - 1
    ext = c[j] / ema(df.c, 20).values[j] - 1; vr = q[j - 5:j + 1].sum() / max(1e-9, q[j - 47:j - 5].mean() * 6)
    if r24 > 0.5: w.append(f"Up {r24*100:.0f}% in 24h: parabolic. All liquidations in testing came after moves like this.")
    if r72 > 1.0 or r7 > 1.0: w.append(f"Up {max(r72, r7)*100:.0f}% in {'3' if r72 > 1.0 else '7'} days: blow-off risk.")
    if ext > 0.30: w.append(f"Price is {ext*100:.0f}% above the 4h EMA20: overextended.")
    if vr > 10: w.append(f"Volume is {vr:.0f}x normal: often marks a top.")
    if r24 < 0: w.append("Coin is already down on the day: the trend may have flipped.")
    return w


def crash_warnings(df, j=None):
    """Mirror of the pump warnings, used for shorts: capitulation crash, overextended down, or already bouncing."""
    t, o, h, l, c, q = _arr(df); j = len(c) - 1 if j is None else j; w = []
    if j < 47: return ["Not enough history to judge this coin."]
    r24 = c[j] / c[j - 6] - 1; r72 = c[j] / c[j - 18] - 1
    ext = c[j] / ema(df.c, 20).values[j] - 1; vr = q[j - 5:j + 1].sum() / max(1e-9, q[j - 47:j - 5].mean() * 6)
    if r24 < -0.35: w.append(f"Down {r24*100:.0f}% in 24h: capitulation. Sharp bounces often follow.")
    if r72 < -0.5: w.append(f"Down {r72*100:.0f}% in 3 days: oversold, squeeze risk.")
    if ext < -0.30: w.append(f"Price is {ext*100:.0f}% below the 4h EMA20: overextended down.")
    if vr > 10: w.append(f"Volume is {vr:.0f}x normal: often marks a bottom.")
    if r24 > 0: w.append("Coin is already up on the day: the down-trend may have flipped.")
    w.insert(0, "Short trade: shorts can be squeezed hard. Use the safety stop.") if w else None
    return w


def trend_events(df, d=1):
    """Exactly the backtest: trend candle i (>=5%/24h, >=20%/3d, above EMA20, volume ok, 6-candle cooldown);
    first red candle k within 6 candles; the first green candle m within 3 candles after k decides (strong if c[m] > o[k])."""
    t, o, h, l, c, q = _arr(df); e20 = ema(df.c, 20).values; n = len(c)
    ev, pend, last = [], None, -99
    for i in range(max(43, n - LOOKBACK), n):
        r24, r72 = c[i] / c[i - 6] - 1, c[i] / c[i - 18] - 1
        ok = (r24 >= 0.05 and r72 >= 0.20 and c[i] >= e20[i]) if d == 1 else (r24 <= -0.05 and r72 <= -0.20 and c[i] <= e20[i])
        if not ok or not _vol_ok(q, i) or i - last < 6: continue
        last = i; red = None                   # "red" = the counter-move candle (red for longs, green for shorts)
        for k in range(i + 1, min(n, i + 7)):
            if (c[k] < o[k]) if d == 1 else (c[k] > o[k]): red = k; break
        if red is None:
            if n - 1 - i < 6: pend = dict(i=i, k=None)
            continue
        grn = None
        for m in range(red + 1, min(n, red + 4)):
            if (c[m] > o[m]) if d == 1 else (c[m] < o[m]): grn = m; break
        if grn is None:
            if n - 1 - red < 3: pend = dict(i=i, k=red)
            continue
        ev.append(dict(i=i, k=red, m=grn, strong=bool((c[grn] > o[red]) if d == 1 else (c[grn] < o[red]))))
    return ev, pend


def trend_play(V, price, d=1):
    """d=1  Trend + dip: up >=5%/24h and >=20%/3d above EMA20; red dip; green 4h close above the dip's open.
    d=-1 Trend + rally (short): down >=5%/24h and >=20%/3d below EMA20; green bounce; red 4h close below the bounce's open."""
    df = V["4h"]
    if len(df) < 50: return None
    t, o, h, l, c, q = _arr(df); n = len(c)
    ev, pend = trend_events(df, d)
    key = "trend" if d == 1 else "trendS"; warnf = pump_warnings if d == 1 else crash_warnings
    base = dict(next_close=(int(t[-1]) // 14400 + 2) * 14400, r24=(c[-1] / c[-7] - 1) * 100, r72=(c[-1] / c[-19] - 1) * 100)
    last = ev[-1] if ev else None
    if last and last["m"] == n - 1:
        row = _row(key, lvl=float(o[last["k"]]), warn=warnf(df, n - 1), **base)
        row["at_close"] = float(t[-1]) + 14400
        if last["strong"]: _entry_state(row, float(c[-1]), price, float(t[-1]) + 14400, WINDOW["4h"])
        else: row.update(state="weak")
        return row
    if pend:
        row = _row(key, warn=warnf(df, n - 1), **base)
        if pend["k"] is None: row.update(state="waiting", dist=0.0)
        else: row.update(state="touched", lvl=float(o[pend["k"]]))
        return row
    return None


def _cooldown_signals(df, cond):
    """Backtest g4(): signal at candle i when cond(i) and volume ok, at most one per 6 candles."""
    t, o, h, l, c, q = _arr(df); n = len(c); sig, last = [], -99
    for i in range(max(210, n - LOOKBACK), n):
        if i - last < 6 or not _vol_ok(q, i): continue
        if cond(i): sig.append(i); last = i
    return sig


def boll_play(V, price):
    df = V["4h"]
    if len(df) < 260: return None
    t, o, h, l, c, q = _arr(df); n = len(c); cs = df.c
    ma, sd = cs.rolling(20).mean().values, cs.rolling(20).std().values
    e50, e200 = ema(cs, 50).values, ema(cs, 200).values
    lb = ma - 2 * sd
    cond = lambda i: c[i - 1] < lb[i - 1] and c[i] > lb[i] and c[i] > o[i] and e50[i] > e200[i]
    sig = _cooldown_signals(df, cond)
    row = _row("boll", lvl=float(lb[-1]), next_close=(int(t[-1]) // 14400 + 2) * 14400)
    if sig and sig[-1] == n - 1:
        _entry_state(row, float(c[-1]), price, float(t[-1]) + 14400, WINDOW["4h"]); return row
    if e50[-1] > e200[-1] and (not sig or n - 1 - sig[-1] >= 6):
        if c[-1] < lb[-1]: row.update(state="touched"); return row
        if price < lb[-1] * 1.01: row.update(state="waiting", dist=(price - lb[-1]) / price * 100); return row
    return None


def rsi_play(V, price):
    df = V["4h"]
    if len(df) < 260: return None
    t, o, h, l, c, q = _arr(df); n = len(c); cs = df.c
    r, e200 = rsi(cs).fillna(50).values, ema(cs, 200).values
    sig = _cooldown_signals(df, lambda i: r[i] < 30 and c[i] > e200[i])
    row = _row("rsi", rsi=float(r[-1]), next_close=(int(t[-1]) // 14400 + 2) * 14400)
    if sig and sig[-1] == n - 1:
        _entry_state(row, float(c[-1]), price, float(t[-1]) + 14400, WINDOW["4h"]); return row
    if c[-1] > e200[-1] and r[-1] < 35 and (not sig or n - 1 - sig[-1] >= 6):
        row.update(state="waiting", dist=0.0); return row
    return None


def _swings(h, l, start):
    out = {}
    for i in range(start, len(h)):
        if i < 119: continue
        w = slice(i - 119, i + 1); H = h[w].max(); L = l[w].min()
        ih = i - 119 + int(h[w].argmax()); il = i - 119 + int(l[w].argmin())
        if H > L and ih > il: out[i] = (H, L, (ih, il))
    return out


def fib_plays(V, F, d, price, trend1d):
    """4h Fib · 4h candle, exactly as live on 2 Dec until 21:11: the current 4h swing (last 120 4h candles) must point the
    coin's way (up-leg for a long, down-leg for a short; side = the coin's overall direction score). At 0.382/0.5/0.618,
    enter when the last closed 4h candle wicks into the level and closes back past it in the trade's colour.
    Off if any of the last 3 closes is past the 0.786 level. Daily trend against the side = warning only."""
    out = []; f = F["4h"]
    if (1 if f["up"] else -1) != d: return out
    H, L = f["high"], f["low"]; R = H - L
    fail = (H - 0.786 * R) if d == 1 else (L + 0.786 * R)
    df = V["4h"]; o, h, l, c = df.o.values[-3:], df.h.values[-3:], df.l.values[-3:], df.c.values[-3:]
    broken = any((x < fail) if d == 1 else (x > fail) for x in c)
    side = "LONG" if d == 1 else "SHORT"
    for r in (0.382, 0.5, 0.618):
        lvl = f["levels"][r]
        row = _row("fib4h", name=f"4h Fib {r} · 4h candle", ctf="4h", r=r, lvl=lvl, fail=fail, side=side,
                   next_close=(int(df.t.iloc[-1]) // 14400 + 2) * 14400)
        rej = lambda k: ((l[k] <= lvl and c[k] > lvl and c[k] > o[k]) if d == 1 else (h[k] >= lvl and c[k] < lvl and c[k] < o[k]))
        wrong = (price < lvl) if d == 1 else (price > lvl)
        touched = any((l[k] <= lvl) if d == 1 else (h[k] >= lvl) for k in range(3)) and (wrong or abs(price - lvl) / lvl < 0.015)
        if broken: row.update(state="broken")
        elif rej(-1): _entry_state(row, float(c[-1]), price, float(df.t.iloc[-1]) + 14400, WINDOW["4h"])
        elif touched: row.update(state="touched")
        else: row.update(state="waiting", dist=(price - lvl) / price * d * 100)
        if trend1d != d: row["warn"].append("Daily trend does not agree with this side. In testing, trades with the daily trend were liquidated less than half as often.")
        if side == "SHORT": row["warn"].insert(0, "Short trade: shorts can be squeezed hard. Use the safety stop.")
        out.append(row)
    return out


def seven_after(ts):
    """First 07:00 Berlin wall-clock time at or after `ts` (correct on daylight-saving change days)."""
    loc = pd.Timestamp(ts, unit="s", tz="UTC").tz_convert("Europe/Berlin")
    for k in (0, 1):
        day = (loc + pd.Timedelta(days=k)).date()
        seven = pd.Timestamp(f"{day} 07:00").tz_localize("Europe/Berlin").timestamp()
        if seven >= ts: return seven
    return ts


def fib_short_v2(V, price, tf, h1_open_at=None):
    """4h Fib short v2 / 1d Fib short — exactly the tested rules (structure only, no direction score):
    the last 120 4h candles (90 daily candles) form a DOWN-leg (the high came before the low); the coin is down over the
    last 30 days; 24h volume >= the volume rule; the last closed candle wicks up into 0.382, 0.5 or 0.618 and closes back
    below it, red; none of the last 3 closes is above the 0.786 level. Entry at the close (4h) or at 07:00 Berlin (1d)."""
    key = "fibS4" if tf == "4h" else "fibS1d"; look = 120 if tf == "4h" else 90; sec = 14400 if tf == "4h" else 86400
    df = V[tf]
    if len(df) < look + 3 or len(V["1d"]) < 32: return None
    t, o, h, l, c, q = _arr(df); w = slice(len(c) - look, len(c))
    ih, il = int(np.argmax(h[w])), int(np.argmin(l[w])); H, L = float(h[w].max()), float(l[w].min()); R = H - L
    if R <= 0 or ih > il: return None                     # needs a down-leg
    fail = L + 0.786 * R; lv = {r: L + r * R for r in (0.382, 0.5, 0.618)}
    q24 = q[-6:].sum() if tf == "4h" else q[-1]
    dd = V["1d"]; dc = dict(zip((dd.t.values // 86400 * 86400).astype(int), dd.c.values))
    day = int((t[-1] + sec) // 86400 * 86400)
    c1, c31 = dc.get(day - 86400), dc.get(day - 31 * 86400)
    r30 = (c1 / c31 - 1) if c1 and c31 else None
    if r30 is None or r30 >= 0 or q24 < VOL_MIN: return None
    nxt = (int(t[-1]) // sec + 2) * sec
    base = dict(fail=fail, next_close=nxt, r30=r30 * 100)
    if any(x > fail for x in c[-3:]): return _row(key, state="broken", lvl=fail, **base)
    hit = [r for r in (0.382, 0.5, 0.618) if h[-1] >= lv[r] and c[-1] < lv[r] and c[-1] < o[-1]]
    if hit:
        r = min(hit); row = _row(key, r=r, lvl=lv[r], **base)
        if tf == "4h":
            row["at_close"] = float(t[-1]) + sec
            # being tested (not a rule yet): last CLOSED daily close above its EMA20? In the 3-year test the 4h Fib short
            # did better above it (+25 € vs +9 € per trade 2023-25, +24 € vs +10 € 2025-26). Logged so live results can confirm.
            dk = dd[dd.t + 86400 <= row["at_close"]]
            if len(dk) >= 20:
                e20 = float(dk.c.ewm(span=20).mean().iloc[-1]); dcl = float(dk.c.iloc[-1])
                row["ema20d"] = bool(dcl > e20); row["ema20d_val"] = e20
            _entry_state(row, float(c[-1]), price, float(t[-1]) + sec, WINDOW["4h"])
        else:                                             # daily: enter at 07:00 Berlin the morning after the daily close
            closed = float(t[-1]) + sec
            seven = seven_after(closed)
            row["at_close"] = seven; row["enter_at"] = seven
            if time.time() < seven: row.update(state="touched", entry=None)
            else:
                e = h1_open_at(seven) if h1_open_at else None
                _entry_state(row, float(e or price), price, seven, 3600)
        return row
    above = {r: x for r, x in lv.items() if x >= price * 0.985}
    if not above: return None
    r = min(above, key=lambda k: above[k]); x = above[r]
    if x <= price * 1.015: return _row(key, state="touched", r=r, lvl=x, **base)
    return _row(key, state="waiting", r=r, lvl=x, dist=(x - price) / price * 100, **base)


def blow_short(V, price, h1_open_at=None):
    """Blow-off top short (watch only) — the tested rule on the last CLOSED daily candle (UTC day): up >= 20% on the day,
    day volume >= 2x the average of the 20 days before, close in the lower 60% of the day's range (upper wick), day volume
    >= the volume rule. Entry at 06:00 UTC the next morning; -6% target, +20% stop, 5 days."""
    dd = V["1d"]
    if len(dd) < 22: return None
    t, o, h, l, c, q = _arr(dd)
    ret = c[-1] / c[-2] - 1; avgq = q[-21:-1].mean(); rng = h[-1] - l[-1]
    if not (ret >= 0.20 and avgq > 0 and q[-1] >= 2 * avgq and rng > 0 and (c[-1] - l[-1]) / rng <= 0.6 and q[-1] >= VOL_MIN): return None
    closed = float(t[-1]) + 86400; at = closed + 6 * 3600
    row = _row("blowS", lvl=float(c[-1]), r24=ret * 100, vx=q[-1] / avgq, at_close=at, enter_at=at)
    if time.time() < at: row.update(state="touched", entry=None)
    elif time.time() - at <= 3600:
        e = h1_open_at(at) if h1_open_at else None
        _entry_state(row, float(e or price), price, at, 3600)
    else: row.update(state="missed")
    return row


RANK = {"enter": 0, "touched": 1, "waiting": 2, "weak": 3, "missed": 3, "broken": 4}


def setups(V, price, dmap, vrank, F=None, d=1, trend1d=1, h1_open_at=None):
    out = []
    for z in (trend_play(V, price, 1), trend_play(V, price, -1), boll_play(V, price), rsi_play(V, price),
              fib_short_v2(V, price, "4h"), fib_short_v2(V, price, "1d", h1_open_at), blow_short(V, price, h1_open_at)):
        if z: out.append(z)
    if F is not None: out += fib_plays(V, F, d, price, trend1d)
    # 1) what to do now (enter > at level > waiting), 2) the strategy's backtest rank, 3) fewer warnings
    out.sort(key=lambda z: (RANK[z["state"]], z["rank"], len(z["warn"]), z.get("dist", 0) or 0))
    return out


def checklist(V, F, price, up_daily, vrank, SU, d=1, trend1d=1):
    """Every strategy, for every coin: each tested condition with its live value and whether it is met."""
    df = V["4h"]; t, o, h, l, c, q = _arr(df); cs = df.c; n = len(c)
    e20, e50, e200 = ema(cs, 20).values, ema(cs, 50).values, ema(cs, 200).values
    r = rsi(cs).fillna(50).values
    ma, sd = cs.rolling(20).mean().values, cs.rolling(20).std().values; lb = ma - 2 * sd
    r24 = (c[-1] / c[-7] - 1) * 100; r72 = (c[-1] / c[-19] - 1) * 100; v24 = q[-6:].sum() / 1e6
    pct = lambda a, b: (a / b - 1) * 100
    vol = dict(label=f"24h volume at least {VOL_MIN/1e6:g}M USD", ok=v24 >= VOL_MIN / 1e6, value=f"{v24:.1f}M")
    f = F["4h"]; lv = f["levels"]
    near = min(((abs(pct(price, lv[k])), k) for k in (0.382, 0.5, 0.618)), default=(None, None))
    rows = {
        "trend": [dict(label="Up at least 5% in 24h", ok=r24 >= 5, value=f"{r24:+.1f}%"),
                  dict(label="Up at least 20% in 3 days", ok=r72 >= 20, value=f"{r72:+.1f}%"),
                  dict(label="Price above the 4h EMA20", ok=c[-1] >= e20[-1], value=f"{pct(c[-1], e20[-1]):+.1f}%"),
                  vol,
                  dict(label="Then: a red 4h candle (dip), and a green 4h close above where the dip started", ok=None, value="")],
        "trendS": [dict(label="Down at least 5% in 24h", ok=r24 <= -5, value=f"{r24:+.1f}%"),
                  dict(label="Down at least 20% in 3 days", ok=r72 <= -20, value=f"{r72:+.1f}%"),
                  dict(label="Price below the 4h EMA20", ok=c[-1] <= e20[-1], value=f"{pct(c[-1], e20[-1]):+.1f}%"),
                  vol,
                  dict(label="Then: a green 4h candle (bounce), and a red 4h close below where the bounce started", ok=None, value="")],
        "boll":  [dict(label="4h EMA50 above EMA200 (uptrend)", ok=e50[-1] > e200[-1], value=f"{pct(e50[-1], e200[-1]):+.1f}%"),
                  dict(label="A 4h close below the lower Bollinger band", ok=bool(c[-1] < lb[-1] or c[-2] < lb[-2]), value=f"{pct(price, lb[-1]):+.0f}% vs band"),
                  dict(label="Then: the next 4h candle closes green back inside the band", ok=None, value=""),
                  vol],
        "rsi":   [dict(label="4h RSI below 30", ok=r[-1] < 30, value=f"RSI {r[-1]:.0f}"),
                  dict(label="Price above the 4h EMA200", ok=c[-1] > e200[-1], value=f"{pct(c[-1], e200[-1]):+.1f}%"),
                  vol],
        "fib4h": [dict(label=f"4h swing points the coin's way ({'up-leg' if d == 1 else 'down-leg'} for a {'long' if d == 1 else 'short'})", ok=bool(f["up"]) == (d == 1), value="up-leg" if f["up"] else "down-leg"),
                  dict(label="Price at the 0.382, 0.5 or 0.618 level (within 1.5%)", ok=near[0] is not None and near[0] < 1.5,
                       value=(f"{near[0]:.1f}% to {near[1]}" if near[0] is not None else "–")),
                  dict(label="Not broken: no 4h close past the 0.786 level", ok=not any(((x < f["high"] - 0.786 * (f["high"] - f["low"])) if d == 1 else (x > f["low"] + 0.786 * (f["high"] - f["low"]))) for x in c[-3:]), value=""),
                  dict(label=f"Then: a 4h candle wicks into it and closes back {'above it, green' if d == 1 else 'below it, red'}", ok=None, value=""),
                  dict(label="Daily trend agrees (otherwise a warning)", ok=trend1d == d, value="agrees" if trend1d == d else "against")],
    }
    dd_ = V["1d"]; r30 = (dd_.c.values[-1] / dd_.c.values[-31] - 1) * 100 if len(dd_) > 31 else 0.0
    for tf_, key, look in (("4h", "fibS4", 120), ("1d", "fibS1d", 90)):
        dfx = V[tf_]; w = dfx.iloc[-look:]
        down = len(w) >= look and int(w.h.values.argmax()) <= int(w.l.values.argmin())
        Hx, Lx = float(w.h.max()), float(w.l.min()); Rx = Hx - Lx; failx = Lx + 0.786 * Rx
        lvx = [Lx + r * Rx for r in (0.382, 0.5, 0.618)]
        nr = min((abs(price / x - 1) * 100 for x in lvx), default=99)
        qx = dfx.q.values[-6:].sum() if tf_ == "4h" else dfx.q.values[-1]
        rows[key] = [dict(label="Coin down over the last 30 days", ok=r30 < 0, value=f"{r30:+.1f}%"),
                     dict(label=f"{'4h' if tf_ == '4h' else 'Daily'} swing is a down-leg (last {look} candles)", ok=down, value="down-leg" if down else "up-leg"),
                     dict(label="Price at the 0.382, 0.5 or 0.618 level (within 1.5%)", ok=nr < 1.5, value=f"{nr:.1f}%"),
                     dict(label="Not broken: no close above the 0.786 level", ok=not any(x > failx for x in dfx.c.values[-3:]), value=f"{failx:.6g}"),
                     dict(label=f"24h volume at least {VOL_MIN/1e6:g}M USD", ok=qx >= VOL_MIN, value=f"{qx/1e6:.1f}M"),
                     dict(label=f"Then: a {'4h' if tf_ == '4h' else 'daily'} candle wicks up into the level and closes back below it, red"
                                + ("" if tf_ == "4h" else " — enter at 07:00 the next morning"), ok=None, value="")]
    td, to_, th, tl, tc, tq = _arr(dd_)
    if len(tc) >= 22:
        bret = (tc[-1] / tc[-2] - 1) * 100; bavg = tq[-21:-1].mean(); brng = th[-1] - tl[-1]; bpos = (tc[-1] - tl[-1]) / brng * 100 if brng > 0 else 50
        rows["blowS"] = [dict(label="Last daily candle up at least 20%", ok=bret >= 20, value=f"{bret:+.1f}%"),
                         dict(label="Day volume at least 2x the 20-day average", ok=bool(bavg > 0 and tq[-1] >= 2 * bavg), value=f"{tq[-1] / bavg:.1f}x" if bavg > 0 else "–"),
                         dict(label="Closed in the lower 60% of the day's range (upper wick)", ok=bpos <= 60, value=f"{bpos:.0f}%"),
                         dict(label=f"Day volume at least {VOL_MIN/1e6:g}M USD", ok=tq[-1] >= VOL_MIN, value=f"{tq[-1]/1e6:.1f}M"),
                         dict(label="Then: short at 06:00 UTC (07:00 Berlin in winter) the next morning — watch only", ok=None, value="")]
    else:
        rows["blowS"] = [dict(label="Needs at least 22 daily candles", ok=False, value=f"{len(tc)}")]
    for key in rows:                                  # plain Python booleans (numpy bools break "is False")
        for x in rows[key]:
            if x["ok"] is not None: x["ok"] = bool(x["ok"])
    out = []
    for key in sorted(STRAT, key=lambda k: STRAT[k]["rank"]):
        st = STRAT[key]; z = next((x for x in SU if x["kind"] == key), None)
        conds = rows[key]
        missing = [x["label"] for x in conds if x["ok"] is False]
        if z: status, why = z["state"], ""
        else:
            status = "inactive"
            why = ("Not active. Needs: " + missing[0] + ".") if missing else "All conditions met: waiting for the confirming candle."
        out.append(dict(key=key, rank=st["rank"], name=st["name"], combo=key in COMBO, side=(("LONG" if d == 1 else "SHORT") if key == "fib4h" else st["side"]),
                        status=status, why=why, conds=conds, won=st["won"], avg=st["avg"], n=st["n"], liq=st["liq"], note=st["note"], hold=st["hold"]))
    return out


def chart_data(src, sym, tf, closed, n):
    """Chart series INCLUDING the still-forming candle (analysis keeps using closed candles only)."""
    with CLOCK: full = CACHE.get((src, sym, tf))
    df = full if full is not None and len(full) >= len(closed) else closed
    e20, e50 = ema(df.c, 20), ema(df.c, 50)          # on the full history, so the visible part is settled
    df, e20, e50 = df.tail(n), e20.tail(n), e50.tail(n)
    forming = full is not None and len(full) and float(df.t.iloc[-1]) == float(full.t.iloc[-1])
    return dict(c=df[["t", "o", "h", "l", "c"]].values.tolist(), e20=e20.tolist(), e50=e50.tolist(), forming=bool(forming))


def analyse(src, sym, base, meta):
    D = {tf: candles(src, sym, tf) for tf in ("1h", "4h", "1d")}
    # new listings (e.g. ANTx) are shown once they have ~5 days of history; each strategy checks its own minimum
    if len(D["1h"]) < 120 or len(D["4h"]) < 30 or len(D["1d"]) < 5: return None
    v1h = D["1h"].iloc[-300:].reset_index(drop=True)
    lp = live_price(src, sym)
    V = {"1h": v1h, "4h": D["4h"], "1d": D["1d"]}
    price = lp or v1h.c.iloc[-1]
    tr = {tf: trend(V[tf]) for tf in V}
    F = {"1h": fib(V["1h"], 120), "4h": fib(V["4h"], 120), "1d": fib(V["1d"], 90)}
    CP = {tf: (candle_patterns(V[tf]) if len(V[tf]) >= 10 else []) for tf in V}
    CH = {tf: (chart_patterns(V[tf]) if len(V[tf]) >= 60 else []) for tf in V}     # too little history: no pattern detection
    R = {tf: float(rsi(V[tf].c).iloc[-1]) for tf in V}

    sc, notes = 0.0, []
    for tf, w in (("1d", 3), ("4h", 2.5), ("1h", 1.5)):
        sc += w * tr[tf]
        for nm, dd in CP[tf]: sc += 0.8 * w / 2 * dd
        for nm, dd in CH[tf]: sc += w / 2 * dd
        f = F[tf]; sc += (0.6 if f["up"] else -0.6) * w / 2
    if R["4h"] > 78: sc -= 2; notes.append(f"4h RSI {R['4h']:.0f}: stretched, pullback likely before more upside")
    if R["4h"] < 22: sc += 2; notes.append(f"4h RSI {R['4h']:.0f}: oversold, bounce likely before more downside")
    d = 1 if sc >= 0 else -1
    conf = "Strong" if abs(sc) >= 9 else "Moderate" if abs(sc) >= 4.5 else "Weak"

    dmap, up_daily = daily_up_at(D["1d"])
    def h1_open_at(ts):
        with CLOCK: full = CACHE.get((src, sym, "1h"))
        if full is None: return None
        m = full[full.t == float(ts)]
        return float(m.o.iloc[0]) if len(m) else None
    SU = setups(V, price, dmap, meta.get("vrank"), F, d, tr["1d"], h1_open_at)
    P0 = SU[0] if SU else None
    liq = lambda e, side="LONG": e * (1 - (1 / LEV - 0.01)) if side == "LONG" else e * (1 + (1 / LEV - 0.01))
    TXT = {
        "trend": lambda z: (f"Coin is trending ({z['r24']:+.0f}% in 24h, {z['r72']:+.0f}% in 3 days). Wait for a red 4h candle (the dip), then enter only if a green 4h candle closes above where the dip started."),
        "trendS": lambda z: (f"Coin is falling ({z['r24']:+.0f}% in 24h, {z['r72']:+.0f}% in 3 days). Wait for a green 4h candle (the bounce), then SHORT only if a red 4h candle closes below where the bounce started."),
        "boll":  lambda z: ("Rule: a 4h candle closes below the lower Bollinger band (20, 2), then the next 4h candle closes green back inside the band, while the 4h EMA50 is above the EMA200. Enter right after that green close."),
        "rsi":   lambda z: (f"Rule: a 4h candle closes with RSI(14) below 30 while price is above the 4h EMA200. Enter right after that close. RSI now: {z['rsi']:.0f}."),
        "fibS4": lambda z: (f"Coin is down {z['r30']:+.0f}% over 30 days and in a falling 4h swing. Short only when a 4h candle wicks up into the Fib {z['r']} ({z['lvl']:.6g}) and closes back below it, red. Stop at the 0.786 level ({z['fail']:.6g})." if z.get('r') else f"Coin is down {z['r30']:+.0f}% over 30 days and in a falling 4h swing; the setup is off (closed above the 0.786 level)."),
        "fibS1d": lambda z: (f"Coin is down {z['r30']:+.0f}% over 30 days and in a falling daily swing. Short only when a DAILY candle wicks up into the Fib {z['r']} ({z['lvl']:.6g}) and closes back below it, red; then enter at 07:00 the next morning. Stop at the 0.786 level ({z['fail']:.6g})." if z.get('r') else f"Coin is down {z['r30']:+.0f}% over 30 days and in a falling daily swing; the setup is off (closed above the 0.786 level)."),
        "blowS": lambda z: (f"WATCH ONLY (the bot does not trade it). The coin jumped {z['r24']:+.0f}% yesterday on {z['vx']:.1f}x its usual volume and closed well below the day's high. Rule: short at 06:00 UTC the next morning."),
        "fib4h": lambda z: (f"Price pulls back to the 4h Fib {z['r']} ({z['lvl']:.6g}) of the current 4h swing. Enter {z['side'].lower()} only when a 4h candle wicks into it and closes back {'above it, green' if z['side'] == 'LONG' else 'below it, red'}."),
    }
    strategies = []
    for key in sorted(STRAT, key=lambda k: STRAT[k]["rank"]):
        z = next((x for x in SU if x["kind"] == key), None)
        if not z: continue
        st = STRAT[key]
        t = (TXT[key](z) + f" Target {'+' if z['side'] == 'LONG' else '−'}{EXIT[key][0]*100:g}%, close after {st['hold']} days if not reached. "
             + f"Kraken 3-year test: {st['won']}% won, {st['avg']:+.1f} € per trade on 1,000 € at 2x after costs, {st['n']} trades, {st['liq']} liquidations ({st['note']}).")
        strategies.append(dict(name=z["name"], kind="confirm", key=key, rank=st["rank"], text=t, lvl=z.get("lvl") or price,
                               state=z["state"], entry=z.get("entry"), tp=z.get("tp"), size=CAPITAL * LEV,
                               liq=liq(z.get("entry") or z.get("lvl") or price, z["side"]), warn=z["warn"], side=z["side"], combo=key in COMBO,
                               stop=z.get("stop") or (((z.get("entry") or z.get("lvl") or price) * (1 + SHORT_STOP)) if z["side"] == "SHORT" else None)))

    hist = no_stop_history(D["1h"], d)
    out = dict(sym=sym, base=base, src=src, price=price, chg=meta["chg"], vol=meta["vol"], funding=meta.get("funding"), spread=meta.get("spread"), cat=meta.get("cat"),
               dir="LONG" if d == 1 else "SHORT", score=round(sc, 1), conf=conf, notes=notes,
               trend=tr, rsi=R, cp={k: [n for n, _ in v] for k, v in CP.items()},
               ch={k: [n for n, _ in v] for k, v in CH.items()},
               fibs={k: dict(up=f["up"], ratio=f["ratio"], high=f["high"], low=f["low"], t_hi=f["t_hi"], t_lo=f["t_lo"], look=f["look"],
                             levels={str(r): x for r, x in f["levels"].items()},
                             full={str(r): x for r, x in f["full"].items()},
                             ext={str(r): x for r, x in f["ext"].items()}) for k, f in F.items()},
               setups=SU, primary=P0, up_daily=up_daily, vrank=meta.get("vrank"),
               checklist=checklist(V, F, price, up_daily, meta.get("vrank"), SU, d, tr["1d"]),
               strategies=strategies, hist=hist,
               charts={tf: chart_data(src, sym, tf, V[tf], n) for tf, n in (("1h", 300), ("4h", 200), ("1d", 200))})
    return out


def run():
    src = "kraken"
    top = universe(src); err = []
    def one(r):
        try: return analyse(src, r.sym, r.base, dict(chg=r.chg, vol=r.vol, funding=r.funding, vrank=float(r.vrank), spread=getattr(r, "spread", None), cat=getattr(r, "cat", None)))
        except Exception as e: err.append(r.sym); print("skip", r.sym, e, file=sys.stderr)
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = [a for a in ex.map(one, list(top.itertuples())) if a]
    pri = lambda a: RANK.get((a.get("primary") or {}).get("state"), 9) if (a.get("primary") or {}).get("state") in ("enter", "touched") else 9
    res.sort(key=lambda a: (pri(a), -a["chg"]))          # active setups first, then by 24h change
    return dict(ts=int(time.time()), src=src, lev=LEV, capital=CAPITAL, tp=TP, results=res, universe=len(top), errors=len(err))


def clean(o):
    """Make the result JSON-safe (numpy types, NaN -> None)."""
    if isinstance(o, dict): return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)): return [clean(v) for v in o]
    if isinstance(o, (np.integer,)): return int(o)
    if isinstance(o, (float, np.floating)):
        o = float(o); return None if o != o or o in (float("inf"), float("-inf")) else o
    if isinstance(o, np.bool_): return bool(o)
    return o


if __name__ == "__main__":
    d = clean(run())
    for a in d["results"]: print(f"{a['base']:9s} {a['chg']*100:+7.1f}% {a['dir']:5s} {a['conf']:8s} wait {a['wait']:.6g}")
    json.dump(d, open("scan3.json", "w"))
