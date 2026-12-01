#!/usr/bin/env python3
"""KuCoin multi-timeframe scanner: top movers + volume, candlestick/chart patterns,
Fibonacci retracement, 4h/1h/15m trend alignment, 1% target trade plan."""
import time, sys, json, math
import requests
import numpy as np
import pandas as pd

API = "https://api.kucoin.com"
CAPITAL = 1000.0        # trading capital (USDT)
LEVERAGE = 2.0
TARGET_PCT = 0.01       # 1% move target
RISK_PCT = 0.01         # max loss per trade = 1% of capital
MIN_VOL = 2_000_000     # min 24h USDT volume
EXCLUDE = {"USDC", "USDT", "DAI", "TUSD", "FDUSD", "USDD", "PYUSD", "XAUT", "PAXG", "EUR", "USDE", "USD1"}
TF = {"4h": ("4hour", 4 * 3600), "1h": ("1hour", 3600), "15m": ("15min", 900)}
S = requests.Session()


def get(path, **params):
    for _ in range(3):
        r = S.get(API + path, params=params, timeout=15)
        if r.status_code == 429:
            time.sleep(1.5); continue
        j = r.json()
        if j.get("code") == "200000":
            return j["data"]
        time.sleep(1)
    raise RuntimeError(f"API error {path} {params}")


def universe():
    t = pd.DataFrame(get("/api/v1/market/allTickers")["ticker"])
    t = t[t.symbol.str.endswith("-USDT")].copy()
    t["base"] = t.symbol.str.split("-").str[0]
    bad = t.base.isin(EXCLUDE) | t.base.str.contains(r"(?:3L|3S|2L|2S|UP|DOWN)$")
    stocks = {"GOOGL","TSLA","META","AAPL","NVDA","MSFT","AMZN","COIN","MSTR","SPY","QQQ","HOOD","CRCL","NFLX","AMD"}
    bad |= t.base.apply(lambda b: b.endswith("ON") and b[:-2] in stocks)  # tokenized stocks
    t = t[~bad]
    for c in ("changeRate", "volValue", "last"):
        t[c] = pd.to_numeric(t[c], errors="coerce")
    t = t[t.volValue >= MIN_VOL].dropna(subset=["changeRate", "last"])
    gainers = t.nlargest(10, "changeRate")
    volume = t.nlargest(10, "volValue")
    return gainers, volume


def candles(sym, tf, n=200):
    typ, sec = TF[tf]
    end = int(time.time()); start = end - sec * n
    d = get("/api/v1/market/candles", symbol=sym, type=typ, startAt=start, endAt=end)
    df = pd.DataFrame(d, columns=["t", "o", "c", "h", "l", "v", "q"]).astype(float)
    df = df.sort_values("t").reset_index(drop=True)
    return df.iloc[:-1].reset_index(drop=True)  # drop the still-forming candle


# ---------- indicators ----------
def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def rsi(s, n=14):
    d = s.diff(); up = d.clip(lower=0).ewm(alpha=1/n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1/n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))

def atr(df, n=14):
    pc = df.c.shift()
    tr = pd.concat([df.h - df.l, (df.h - pc).abs(), (df.l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1/n, adjust=False).mean()

def pivots(df, k=3):
    hi, lo = [], []
    for i in range(k, len(df) - k):
        if df.h[i] == df.h[i-k:i+k+1].max(): hi.append(i)
        if df.l[i] == df.l[i-k:i+k+1].min(): lo.append(i)
    return hi, lo


def trend(df):
    c = df.c; e20, e50 = ema(c, 20), ema(c, 50)
    slope = (e20.iloc[-1] - e20.iloc[-6]) / e20.iloc[-6]
    if c.iloc[-1] > e20.iloc[-1] > e50.iloc[-1] and slope > 0: return 1
    if c.iloc[-1] < e20.iloc[-1] < e50.iloc[-1] and slope < 0: return -1
    return 0


# ---------- candlestick patterns (last closed candles) ----------
def candle_patterns(df):
    o, h, l, c = df.o.values, df.h.values, df.l.values, df.c.values
    out = []
    body = abs(c[-1] - o[-1]); rng = h[-1] - l[-1] or 1e-12
    up_w = h[-1] - max(o[-1], c[-1]); lo_w = min(o[-1], c[-1]) - l[-1]
    pb = abs(c[-2] - o[-2])
    if c[-2] < o[-2] and c[-1] > o[-1] and c[-1] >= o[-2] and o[-1] <= c[-2] and body > pb:
        out.append(("Bullish engulfing", 1))
    if c[-2] > o[-2] and c[-1] < o[-1] and c[-1] <= o[-2] and o[-1] >= c[-2] and body > pb:
        out.append(("Bearish engulfing", -1))
    if lo_w > 2 * body and up_w < 0.3 * rng and body / rng < 0.35:
        out.append(("Hammer / bullish pin", 1))
    if up_w > 2 * body and lo_w < 0.3 * rng and body / rng < 0.35:
        out.append(("Shooting star / bearish pin", -1))
    b3 = abs(c[-3] - o[-3]); m = abs(c[-2] - o[-2])
    if c[-3] < o[-3] and m < 0.4 * b3 and c[-1] > o[-1] and c[-1] > (o[-3] + c[-3]) / 2:
        out.append(("Morning star", 1))
    if c[-3] > o[-3] and m < 0.4 * b3 and c[-1] < o[-1] and c[-1] < (o[-3] + c[-3]) / 2:
        out.append(("Evening star", -1))
    if all(c[-i] > o[-i] for i in (1, 2, 3)) and c[-1] > c[-2] > c[-3]:
        out.append(("Three white soldiers", 1))
    if all(c[-i] < o[-i] for i in (1, 2, 3)) and c[-1] < c[-2] < c[-3]:
        out.append(("Three black crows", -1))
    if body / rng < 0.1 and not out:
        out.append(("Doji (indecision)", 0))
    return out


# ---------- chart patterns ----------
def chart_patterns(df):
    out = []; a = atr(df).iloc[-1]; c = df.c
    hi20, lo20 = df.h.iloc[-21:-1].max(), df.l.iloc[-21:-1].min()
    vavg = df.v.iloc[-21:-1].mean()
    if c.iloc[-1] > hi20 and df.v.iloc[-1] > 1.3 * vavg: out.append(("Range breakout + volume", 1))
    if c.iloc[-1] < lo20 and df.v.iloc[-1] > 1.3 * vavg: out.append(("Range breakdown + volume", -1))
    hi, lo = pivots(df)
    if len(hi) >= 2 and len(lo) >= 2:
        h1, h2, l1, l2 = df.h[hi[-2]], df.h[hi[-1]], df.l[lo[-2]], df.l[lo[-1]]
        if h2 > h1 and l2 > l1: out.append(("Higher highs / higher lows", 1))
        if h2 < h1 and l2 < l1: out.append(("Lower highs / lower lows", -1))
        if abs(h2 - h1) / h1 < 0.004 and l2 > l1: out.append(("Ascending triangle", 1))
        if abs(l2 - l1) / l1 < 0.004 and h2 < h1: out.append(("Descending triangle", -1))
        if abs(l2 - l1) / l1 < 0.006 and lo[-1] - lo[-2] >= 5:
            mid = df.h[lo[-2]:lo[-1]].max()
            if c.iloc[-1] > mid: out.append(("Double bottom (confirmed)", 1))
        if abs(h2 - h1) / h1 < 0.006 and hi[-1] - hi[-2] >= 5:
            mid = df.l[hi[-2]:hi[-1]].min()
            if c.iloc[-1] < mid: out.append(("Double top (confirmed)", -1))
    imp = c.iloc[-9] - c.iloc[-21]
    cons = df.h.iloc[-8:].max() - df.l.iloc[-8:].min()
    if imp > 3 * a and cons < 1.6 * a and c.iloc[-1] > ema(c, 20).iloc[-1]: out.append(("Bull flag", 1))
    if imp < -3 * a and cons < 1.6 * a and c.iloc[-1] < ema(c, 20).iloc[-1]: out.append(("Bear flag", -1))
    return out


# ---------- Fibonacci ----------
def fib(df, look=120):
    d = df.iloc[-look:].reset_index(drop=True)
    ih, il = int(d.h.idxmax()), int(d.l.idxmin())
    H, L = d.h[ih], d.l[il]; p = d.c.iloc[-1]; R = H - L
    if R <= 0: return None
    if ih > il:   # up-leg, measure pullback from high
        direction, ratio = 1, (H - p) / R
        lv = {r: H - r * R for r in (0.236, 0.382, 0.5, 0.618, 0.786)}
        ext = {1.272: L + 1.272 * R, 1.618: L + 1.618 * R}
    else:         # down-leg, measure bounce from low
        direction, ratio = -1, (p - L) / R
        lv = {r: L + r * R for r in (0.236, 0.382, 0.5, 0.618, 0.786)}
        ext = {1.272: H - 1.272 * R, 1.618: H - 1.618 * R}
    if 0.5 <= ratio <= 0.66: zone = "Golden pocket 0.5–0.618"
    elif 0.382 <= ratio < 0.5: zone = "0.382–0.5 retrace"
    elif 0.66 < ratio <= 0.786: zone = "Deep 0.618–0.786"
    elif ratio < 0.236: zone = "Near swing extreme (breakout zone)"
    elif ratio < 0.382: zone = "Shallow 0.236–0.382"
    else: zone = "Beyond 0.786 (leg failing)"
    return dict(dir=direction, ratio=ratio, high=H, low=L, levels=lv, ext=ext, zone=zone)


def analyse(sym):
    data = {tf: candles(sym, tf) for tf in TF}
    if any(len(d) < 60 for d in data.values()): return None
    tr = {tf: trend(d) for tf, d in data.items()}
    r1 = rsi(data["1h"].c).iloc[-1]; r15 = rsi(data["15m"].c).iloc[-1]
    cp = {tf: candle_patterns(data[tf]) for tf in ("15m", "1h")}
    ch = {tf: chart_patterns(data[tf]) for tf in ("1h", "4h")}
    f1, f4 = fib(data["1h"]), fib(data["4h"])
    a15 = atr(data["15m"]).iloc[-1]; price = data["15m"].c.iloc[-1]
    v = data["1h"].v; vol_boost = v.iloc[-3:].mean() / v.iloc[-23:-3].mean()

    best = None
    for d in (1, -1):
        s, why = 0.0, []
        s += 3 * (tr["4h"] == d) - 2 * (tr["4h"] == -d)
        s += 2 * (tr["1h"] == d) - 1.5 * (tr["1h"] == -d)
        s += 1 * (tr["15m"] == d)
        why.append(f"Trend 4h/1h/15m: {tr['4h']:+d}/{tr['1h']:+d}/{tr['15m']:+d}")
        for tf, w in (("15m", 1.5), ("1h", 2)):
            for n, pd_ in cp[tf]:
                if pd_ == d: s += w; why.append(f"{tf} {n}")
                elif pd_ == -d: s -= w * 0.7
        for tf, w in (("1h", 1.5), ("4h", 2)):
            for n, pd_ in ch[tf]:
                if pd_ == d: s += w; why.append(f"{tf} {n}")
                elif pd_ == -d: s -= w * 0.5
        for f, w, tf in ((f1, 2, "1h"), (f4, 1.5, "4h")):
            if f and f["dir"] == d:
                if 0.382 <= f["ratio"] <= 0.66: s += w; why.append(f"{tf} fib {f['zone']}")
                elif f["ratio"] > 0.786: s -= 1
        if vol_boost > 1.5: s += 1; why.append(f"1h volume x{vol_boost:.1f}")
        rr = r1 if d == 1 else 100 - r1
        if rr > 78: s -= 2; why.append("RSI stretched – chase risk")
        elif 45 <= rr <= 68: s += 0.5
        if best is None or s > best[0]: best = (s, d, why)

    score, d, why = best
    # Stop: beyond the 15m swing / ATR, capped so it stays tradeable for a 1% target
    sw = data["15m"].iloc[-12:]
    raw_sl = (sw.l.min() - 0.3 * a15) if d == 1 else (sw.h.max() + 0.3 * a15)
    sl_dist = abs(price - raw_sl) / price
    raw_sl_pct = sl_dist * 100
    if raw_sl_pct > 1.2: why.append(f"Swing stop {raw_sl_pct:.1f}% away - stop capped at 1.2%")
    if a15 / price > 0.008: score -= 1.5; why.append(f"15m ATR {a15/price*100:.1f}% - very noisy for 1% target")
    sl_dist = min(max(sl_dist, 0.004), 0.012)
    sl = price * (1 - d * sl_dist)
    tp1 = price * (1 + d * TARGET_PCT)
    tp2 = None
    if f1 and f1["dir"] == d:
        cands = [x for x in list(f1["levels"].values()) + list(f1["ext"].values())
                 if (x - price) * d > price * TARGET_PCT * 1.2]
        if cands: tp2 = min(cands, key=lambda x: abs(x - price))
    notional = min(CAPITAL * LEVERAGE, CAPITAL * RISK_PCT / sl_dist)
    return dict(symbol=sym, price=price, dir="LONG" if d == 1 else "SHORT", score=round(score, 1),
                why=why, entry=price, sl=sl, tp1=tp1, tp2=tp2, sl_pct=sl_dist * 100,
                rr=TARGET_PCT / sl_dist, raw_sl_pct=raw_sl_pct, notional=notional,
                win=notional * TARGET_PCT, loss=notional * sl_dist,
                rsi1h=r1, rsi15=r15, trend=tr, fib1h=f1, fib4h=f4, atr15_pct=a15 / price * 100,
                candles=data)


def fmt(x):
    if x is None: return "-"
    return f"{x:.{max(2, 6 - int(math.log10(abs(x))) - 1) if x else 2}f}"


def main():
    g, v = universe()
    print("TOP 10 GAINERS (24h, vol >= 2M USDT)")
    for r in g.itertuples(): print(f"  {r.symbol:14s} {r.changeRate*100:+7.2f}%  vol {r.volValue/1e6:8.1f}M  {r.last}")
    print("TOP 10 BY VOLUME")
    for r in v.itertuples(): print(f"  {r.symbol:14s} {r.changeRate*100:+7.2f}%  vol {r.volValue/1e6:8.1f}M  {r.last}")
    syms = list(dict.fromkeys(list(g.symbol) + list(v.symbol)))
    res = []
    for s in syms:
        try:
            a = analyse(s)
            if a: res.append(a)
        except Exception as e:
            print("skip", s, e, file=sys.stderr)
        time.sleep(0.15)
    res.sort(key=lambda r: r["score"], reverse=True)
    meta = {r.symbol: dict(chg=r.changeRate, vol=r.volValue) for r in pd.concat([g, v]).itertuples()}
    print("\nRANKED SETUPS")
    for r in res:
        print(f"{r['symbol']:14s} {r['dir']:5s} score {r['score']:5.1f} | entry {fmt(r['entry'])} "
              f"SL {fmt(r['sl'])} ({r['sl_pct']:.2f}%) TP1 {fmt(r['tp1'])} TP2 {fmt(r['tp2'])} | "
              f"RSI1h {r['rsi1h']:.0f} | {'; '.join(r['why'][:5])}")
    out = []
    for r in res:
        x = {k: r[k] for k in r if k != "candles"}
        x.update(meta.get(r["symbol"], {}))
        x["c15"] = r["candles"]["15m"].tail(96)[["t", "o", "h", "l", "c"]].values.tolist()
        x["c1h"] = r["candles"]["1h"].tail(120)[["t", "o", "h", "l", "c"]].values.tolist()
        out.append(x)
    json.dump(dict(ts=int(time.time()), results=out, capital=CAPITAL, lev=LEVERAGE),
              open("scan.json", "w"), default=lambda o: float(o) if hasattr(o, "__float__") else str(o))


if __name__ == "__main__":
    main()
