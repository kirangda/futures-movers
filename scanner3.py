#!/usr/bin/env python3
"""KuCoin movers v3: top % change + volume (futures if reachable, else spot),
1h/4h/1d trend, candle + chart patterns, Fibonacci per TF, direction verdict,
limit-entry ladder, 1% net take-profit, and a no-stop history check (how deep and how long
positions went before reaching +1%)."""
import time, sys, json, threading
from concurrent.futures import ThreadPoolExecutor
import requests, numpy as np, pandas as pd
from kucoin_scanner import ema, rsi, atr, trend, candle_patterns, chart_patterns

SPOT, FUT = "https://api.kucoin.com", "https://api-futures.kucoin.com"
CAPITAL, LEV = 1000.0, 2.0
FEE_RT = 0.0008                  # futures: limit in (0.02%) + market out (0.06%)
TP = 0.012                       # 1.2% price move (~1.1% net after fees)
MIN_VOL = 3_000_000
EXCL = {"USDC", "USDT", "DAI", "TUSD", "FDUSD", "USDD", "PYUSD", "XAUT", "PAXG", "EUR", "USDE", "USD1"}
STOCKS = {"GOOGL", "TSLA", "META", "AAPL", "NVDA", "MSFT", "AMZN", "COIN", "MSTR", "SPY", "QQQ", "HOOD", "CRCL", "NFLX", "AMD"}
ETFS = {"SOXS", "SOXL", "TQQQ", "SQQQ", "SPXL", "SPXS", "TSLL", "NVDL", "MSTU", "MSTZ"}
S = requests.Session()


def jget(base, path, **p):
    for _ in range(3):
        r = S.get(base + path, params=p, timeout=15)
        if r.status_code == 429: time.sleep(1.5); continue
        j = r.json()
        if j.get("code") == "200000": return j["data"]
        time.sleep(1)
    raise RuntimeError(f"{path} {p}")


def futures_ok():
    try: jget(FUT, "/api/v1/timestamp"); return True
    except Exception: return False


def universe(src):
    if src == "futures":
        c = pd.DataFrame(jget(FUT, "/api/v1/contracts/active"))
        c = c[(c.quoteCurrency == "USDT") & c.symbol.str.endswith("USDTM")].copy()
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
    bad = c.base.isin(EXCL) | c.base.isin(ETFS) | c.base.str.contains(r"(?:3L|3S|2L|2S|UP|DOWN)$") | \
          c.base.apply(lambda b: b.endswith("ON") and b[:-2] in STOCKS)
    c = c[~bad & (c.vol >= MIN_VOL)].dropna(subset=["chg", "last"])
    c["abschg"] = c.chg.abs()
    top = pd.concat([c.nlargest(8, "chg"), c.nsmallest(4, "chg"), c.nlargest(6, "vol")]).drop_duplicates("sym")
    return top


def live_price(src, sym):
    with CLOCK: df = CACHE.get((src, sym, "1h"))
    return float(df.c.iloc[-1]) if df is not None and len(df) else None


def _fetch(src, sym, tf, pages=None):
    now = int(time.time())
    if src == "futures":
        g = {"1h": 60, "4h": 240, "1d": 1440}[tf]; pages = pages or {"1h": 7, "4h": 2, "1d": 1}[tf]
        frames, end = [], now * 1000
        for _ in range(pages):          # API returns max 200 candles ending at `to`; page backwards
            d = jget(FUT, "/api/v1/kline/query", symbol=sym, granularity=g, to=end)
            if not d: break
            frames += d; end = int(d[0][0]) - 1
            if len(d) < 200: break
        df = pd.DataFrame([r[:6] for r in frames], columns=["t", "o", "h", "l", "c", "v"]).astype(float)
        df["t"] = df.t / 1000
    else:
        typ, sec, n = {"1h": ("1hour", 3600, 1500), "4h": ("4hour", 14400, 300), "1d": ("1day", 86400, 200)}[tf]
        d = jget(SPOT, "/api/v1/market/candles", symbol=sym, type=typ, startAt=now - sec * n, endAt=now)
        df = pd.DataFrame(d, columns=["t", "o", "c", "h", "l", "v", "q"]).astype(float)[["t", "o", "h", "l", "c", "v"]]
    return df.drop_duplicates("t").sort_values("t").reset_index(drop=True)


CACHE, CLOCK = {}, threading.Lock()
KEEP = {"1h": 1500, "4h": 400, "1d": 200}


def candles(src, sym, tf):
    """Full history on first call, then only the newest page merged into the cached history."""
    key = (src, sym, tf)
    with CLOCK: old = CACHE.get(key)
    if old is None:
        df = _fetch(src, sym, tf)
    else:
        new = _fetch(src, sym, tf, pages=1) if src == "futures" else _fetch(src, sym, tf)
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


# Backtested on top-25 KuCoin futures, ~2 months: share of rejection entries reaching +1% net within 24h
# 150-day backtest, top-25 futures, no stop: share of entries reaching the target within 24h / eventually; liquidated
HIT = {("4h", "4h", 0.382): (79, 95, 2.2), ("4h", "4h", 0.5): (84, 98, 1.2), ("4h", "4h", 0.618): (76, 96, 2.4),
       ("4h", "1h", 0.382): (83, 98, 1.5), ("4h", "1h", 0.5): (79, 95, 2.1), ("4h", "1h", 0.618): (81, 97, 1.9)}
STEP = {"1h": 3600, "4h": 14400}


def fib_plays(V, F, d, price, trend1d):
    """4h Fib levels (0.382/0.5/0.618) of a leg pointing our way, confirmed by a 4h or a 1h rejection candle."""
    out = []; f = F["4h"]
    if (1 if f["up"] else -1) != d: return out
    H, L = f["high"], f["low"]; R = H - L
    fail = (H - 0.786 * R) if d == 1 else (L + 0.786 * R)
    for ctf in ("4h", "1h"):
        df = V[ctf]; o, h, l, c = df.o.values[-3:], df.h.values[-3:], df.l.values[-3:], df.c.values[-3:]
        broken = any((x < fail) if d == 1 else (x > fail) for x in c)
        for r in (0.382, 0.5, 0.618):
            lvl = f["levels"][r]; h24, hev, lq = HIT[("4h", ctf, r)]
            row = dict(kind="fib", name=f"4h Fib {r} · {ctf} candle", tf="4h", ctf=ctf, r=r, lvl=lvl, hr=h24, hev=hev, lq=lq, fail=fail,
                       hold=10, next_close=(int(df.t.iloc[-1]) // STEP[ctf] + 2) * STEP[ctf], warn=[])
            rej = lambda k: ((l[k] <= lvl and c[k] > lvl and c[k] > o[k]) if d == 1 else (h[k] >= lvl and c[k] < lvl and c[k] < o[k]))
            wrong = (price < lvl) if d == 1 else (price > lvl)
            touched = any((l[k] <= lvl) if d == 1 else (h[k] >= lvl) for k in range(3)) and (wrong or abs(price - lvl) / lvl < 0.015)
            if broken: row.update(state="broken")
            elif rej(-1):
                e = c[-1]; row.update(state="enter", entry=e, tp=e * (1 + d * TP))
                mv = (price - e) / e * d
                window = 3600 if ctf == "4h" else 1200
                if time.time() - (float(df.t.iloc[-1]) + STEP[ctf]) > window or mv >= 0.005: row.update(state="missed")
                elif mv <= -0.01: row.update(state="touched")
            elif touched: row.update(state="touched")
            else: row.update(state="waiting", dist=(price - lvl) / price * d * 100)
            if trend1d != d: row["warn"].append("Daily trend does not agree with this side. In testing, trades with the daily trend were liquidated less than half as often.")
            out.append(row)
    return out


def trend_play(V, price, d4):
    """Trend + dip: coin up >=5% in 24h and >=20% over 3 days; wait for a red 4h candle, enter after the next green close."""
    df = V["4h"]; o, h, l, c, v = df.o.values, df.h.values, df.l.values, df.c.values, df.v.values
    if len(c) < 50: return None
    r24 = c[-1] / c[-7] - 1; r72 = c[-1] / c[-19] - 1; r7 = c[-1] / c[-43] - 1
    e20 = ema(df.c, 20).values; ext = c[-1] / e20[-1] - 1
    vr = v[-6:].sum() / max(1e-9, v[-48:-6].mean() * 6)
    # Like the backtest: the trend signal (>=5% in 24h, >=20% in 3 days, above the 4h EMA20) may have fired
    # up to 9 candles ago; the dip and the bounce come after it.
    sig = [i for i in range(len(c) - 9, len(c)) if i >= 18 and c[i] / c[i - 6] - 1 >= 0.05 and c[i] / c[i - 18] - 1 >= 0.20 and c[i] >= e20[i]]
    if not sig: return None
    s0 = sig[0]
    if not any(c[j] < o[j] for j in range(s0 + 1, len(c))) and not (len(c) - 1 in sig):
        return None
    row = dict(kind="trend", name="Trend + dip", tf="4h", ctf="4h", r="trend", hr=98, hev=98, lq=0.0, hold=5,
               next_close=(int(df.t.iloc[-1]) // 14400 + 2) * 14400, lvl=None, fail=None, warn=[],
               r24=r24 * 100, r72=r72 * 100)
    # the red "dip" run right before the last candle (up to 3 red candles)
    k = -2
    while k >= -4 and c[k - 1] < o[k - 1] and c[k] < o[k]: k -= 1
    dip_open = o[k] if c[k] < o[k] else None
    closed_at = float(df.t.iloc[-1]) + 14400
    if c[-1] > o[-1] and dip_open is not None:
        if c[-1] > dip_open:
            e = c[-1]; row.update(state="enter", entry=e, tp=e * (1 + TP), lvl=dip_open)
            mv = (price - e) / e
            if time.time() - closed_at > 3600 or mv >= 0.005: row.update(state="missed")
            elif mv <= -0.01: row.update(state="touched", lvl=dip_open)
        else:
            row.update(state="weak", lvl=dip_open)
    elif c[-1] < o[-1]:
        # dip in progress: the open of the red run is the level a green 4h close must beat
        k = -1
        while k >= -3 and c[k - 1] < o[k - 1]: k -= 1
        row.update(state="touched", lvl=o[k])
    else:
        row.update(state="waiting", dist=0.0)
    if r24 > 0.5: row["warn"].append(f"Up {r24*100:.0f}% in 24h: parabolic. All 4 liquidations in testing came after moves like this.")
    if r72 > 1.0 or r7 > 1.0: row["warn"].append(f"Up {max(r72,r7)*100:.0f}% in {'3' if r72 > 1.0 else '7'} days: blow-off risk (BLESS, BEAT, AKE were liquidated like this).")
    if ext > 0.30: row["warn"].append(f"Price is {ext*100:.0f}% above the 4h EMA20: overextended.")
    if vr > 10: row["warn"].append(f"Volume is {vr:.0f}x normal: often marks a top.")
    if r24 < 0: row["warn"].append("Coin is already down on the day: the trend may have flipped.")
    return row


RANK = {"enter": 0, "touched": 1, "waiting": 2, "weak": 3, "missed": 3, "broken": 4}


def setups(V, F, d, price, trend1d):
    out = fib_plays(V, F, d, price, trend1d)
    tp_ = trend_play(V, price, d) if d == 1 or trend1d == 1 else None
    if tp_: out.append(tp_)
    for z in out:
        z["side"] = "LONG" if (d == 1 or z["kind"] == "trend") else "SHORT"
        if z["side"] == "SHORT":
            z["warn"].insert(0, "Short trade: in testing, shorts were liquidated 4x as often as longs (3.2% vs 0.8%), mostly on small coins that kept pumping.")
    out.sort(key=lambda z: (RANK[z["state"]], len(z["warn"]) > 0, -z["hr"], z.get("dist", 0) or 0))
    return out


def chart_data(src, sym, tf, closed, n):
    """Chart series INCLUDING the still-forming candle (analysis keeps using closed candles only)."""
    with CLOCK: full = CACHE.get((src, sym, tf))
    df = full if full is not None and len(full) >= len(closed) else closed
    df = df.tail(n + 60)
    e20, e50 = ema(df.c, 20), ema(df.c, 50)
    df, e20, e50 = df.tail(n), e20.tail(n), e50.tail(n)
    forming = full is not None and len(full) and float(df.t.iloc[-1]) == float(full.t.iloc[-1])
    return dict(c=df[["t", "o", "h", "l", "c"]].values.tolist(), e20=e20.tolist(), e50=e50.tolist(), forming=bool(forming))


def analyse(src, sym, base, meta):
    D = {tf: candles(src, sym, tf) for tf in ("1h", "4h", "1d")}
    if len(D["1h"]) < 300 or len(D["4h"]) < 60 or len(D["1d"]) < 30: return None
    v1h = D["1h"].iloc[-300:].reset_index(drop=True)
    lp = live_price(src, sym)
    V = {"1h": v1h, "4h": D["4h"], "1d": D["1d"]}
    price = lp or v1h.c.iloc[-1]
    tr = {tf: trend(V[tf]) for tf in V}
    F = {"1h": fib(V["1h"], 120), "4h": fib(V["4h"], 120), "1d": fib(V["1d"], 90)}
    CP = {tf: candle_patterns(V[tf]) for tf in V}
    CH = {tf: chart_patterns(V[tf]) for tf in V}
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

    # Entry ladder: Fib levels on the pullback side (below price for long, above for short)
    lv = []
    for tf, f in F.items():
        for r, x in f["levels"].items():
            dist = (x - price) / price * d * -1          # positive = pullback distance
            if 0.002 <= dist <= 0.12: lv.append(dict(tf=tf, r=r, px=x, dist=dist))
    lv.sort(key=lambda z: z["dist"])
    for z in lv:      # confluence count: levels from other TFs within 0.4%
        z["conf"] = 1 + len({o["tf"] for o in lv if o["tf"] != z["tf"] and abs(o["px"] - z["px"]) / z["px"] < 0.004})
    picks = []
    if lv:
        near = [z for z in lv if z["dist"] <= 0.02]
        picks.append(max(near, key=lambda z: (z["conf"], -z["dist"])) if near else lv[0])
        mid = [z for z in lv if 0.02 < z["dist"] <= 0.06 and z["px"] != picks[0]["px"]]
        if mid: picks.append(max(mid, key=lambda z: (z["conf"], z["r"] in (0.5, 0.618))))
        deep = [z for z in lv if 0.06 < z["dist"] <= 0.12]
        if deep: picks.append(max(deep, key=lambda z: (z["conf"], z["tf"] == "1d")))
    if not picks: picks = [dict(tf="-", r=0, px=price * (1 - d * 0.005), dist=0.005, conf=1)]
    wts = {1: [1.0], 2: [0.4, 0.6], 3: [0.25, 0.35, 0.4]}[len(picks)]
    notional = CAPITAL * LEV
    ladder = [dict(px=p["px"], usdt=notional * w, tf=p["tf"], r=p["r"], dist=p["dist"] * 100, conf=p["conf"]) for p, w in zip(picks, wts)]
    avg = sum(o["usdt"] for o in ladder) / sum(o["usdt"] / o["px"] for o in ladder)
    best = picks[0]
    liq = lambda e: e * (1 - d * (1 / LEV - 0.01))

    SU = setups(V, F, d, price, tr['1d'])
    P0 = SU[0] if SU else None
    side = "green" if d == 1 else "red"; above = "above" if d == 1 else "below"
    strategies = []
    if P0 and P0["kind"] == "fib":
        side = "green" if P0["side"] == "LONG" else "red"; above = "above" if P0["side"] == "LONG" else "below"
        t = (f"Wait for price to reach the 4h Fib {P0['r']} at {P0['lvl']:.6g}. Don't place an order there. "
             f"Enter only when a {P0['ctf']} candle wicks into it and closes back {above} it as a {side} candle. "
             f"Target +1.2%. Close after {P0['hold']} days if not reached. Historically {P0['hr']}% hit within 24h, {P0['hev']}% eventually, {P0['lq']}% liquidated.")
        strategies.append(dict(name=P0["name"], kind="confirm", text=t, lvl=P0["lvl"], state=P0["state"],
                               entry=P0.get("entry"), tp=P0.get("tp"), size=notional, liq=liq(P0.get("entry") or P0["lvl"]), warn=P0["warn"]))
    TRD = next((z for z in SU if z["kind"] == "trend"), None)
    if TRD:
        t = (f"Coin is trending: {TRD['r24']:+.0f}% in 24h, {TRD['r72']:+.0f}% in 3 days. Wait for a red 4h candle (the dip), then enter only if the next green 4h candle closes above where the dip started. "
             "Only a strong green close counts: it must close above the open of the red dip candle(s). Target +1.2%, close after 5 days if not reached. "
             "300-day test: 98% hit the target, about 6 € a day on 1,000 €, worst drop 9%.")
        strategies.append(dict(name="Trend + dip", kind="confirm", text=t, lvl=TRD.get("lvl") or price, state=TRD["state"],
                               entry=TRD.get("entry"), tp=TRD.get("tp"), size=notional, liq=(TRD.get("entry") or price) * (1 - (1 / LEV - 0.01)), warn=TRD["warn"]))
    hi20 = V["1h"].h.iloc[-21:-1].max() if d == 1 else V["1h"].l.iloc[-21:-1].min()
    strategies.append(dict(name="Breakout, then retest with confirmation", kind="single",
        text=f"If the 1h candle closes {above} {hi20:.6g}, wait for price to come back to it and close {above} it again as a {side} candle, then enter.",
        entry=hi20, tp=hi20 * (1 + d * TP), size=notional, liq=liq(hi20)))
    strategies.append(dict(name="Limit ladder (riskier)", kind="ladder",
        text="Resting limit orders fill even when the level breaks: in testing, 25–34% of 1h limit fills saw price close past 0.786. Use small size if you use it.",
        entry=avg, tp=avg * (1 + d * TP), size=notional, liq=liq(avg), orders=ladder))
    if (d == 1 and R["4h"] > 75) or (d == -1 and R["4h"] < 25):
        strategies.append(dict(name="Wait it out", kind="note",
            text="4h is stretched. Pullbacks to the levels are likely; let the rejection setup come to you rather than chasing."))

    hist = no_stop_history(D["1h"], d)
    out = dict(sym=sym, base=base, src=src, price=price, chg=meta["chg"], vol=meta["vol"], funding=meta.get("funding"),
               dir="LONG" if d == 1 else "SHORT", score=round(sc, 1), conf=conf, notes=notes,
               trend=tr, rsi=R, cp={k: [n for n, _ in v] for k, v in CP.items()},
               ch={k: [n for n, _ in v] for k, v in CH.items()},
               fibs={k: dict(up=f["up"], ratio=f["ratio"], high=f["high"], low=f["low"], t_hi=f["t_hi"], t_lo=f["t_lo"], look=f["look"],
                             levels={str(r): x for r, x in f["levels"].items()},
                             full={str(r): x for r, x in f["full"].items()},
                             ext={str(r): x for r, x in f["ext"].items()}) for k, f in F.items()},
               setups=SU, primary=P0,
               strategies=strategies, hist=hist,
               charts={tf: chart_data(src, sym, tf, V[tf], n) for tf, n in (("1h", 300), ("4h", 200), ("1d", 200))})
    return out


def run():
    src = "futures" if futures_ok() else "spot"
    top = universe(src)
    def one(r):
        try: return analyse(src, r.sym, r.base, dict(chg=r.chg, vol=r.vol, funding=r.funding))
        except Exception as e: print("skip", r.sym, e, file=sys.stderr)
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = [a for a in ex.map(one, list(top.itertuples())) if a]
    res.sort(key=lambda a: a["chg"], reverse=True)
    return dict(ts=int(time.time()), src=src, lev=LEV, capital=CAPITAL, tp=TP, results=res)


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
