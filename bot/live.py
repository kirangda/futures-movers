"""Live order execution on Kraken Futures (MODE=live). Paper mode never imports or calls this.

Entry : isolated margin at the configured leverage, then an IMMEDIATE-OR-CANCEL limit order capped at the signal price
        +/- 0.5% (it can never fill worse than that). Nothing filled -> no trade, re-checked next minute.
Exits : right after the fill, a reduce-only STOP (market when triggered, on the last price) at the signal's stop level and
        a reduce-only LIMIT at the target level are placed on Kraken, so the exchange closes the trade even if the bot or
        the server is down. If the stop cannot be placed, the position is closed immediately.
Every minute the bot compares its trades with what Kraken really holds (reconcile): re-places a missing stop/target,
closes at the time limit, records exits done by Kraken (target, stop, liquidation, manual close), cancels leftover
orders, and warns about positions it does not know.
"""
import hashlib, time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import kraken

FEE_TAKER, FEE_MAKER, FUND_DAY = 0.0005, 0.0002, 0.0003
PREFIX = "fm"                       # every bot order carries a client id starting with this


def _dec(x): return Decimal(str(x))


def round_price(px, tick, up):
    q = (_dec(px) / _dec(tick)).to_integral_value(ROUND_CEILING if up else ROUND_FLOOR)
    return float(q * _dec(tick))


def round_size(size, precision):
    step = _dec(10) ** (-int(precision))
    return float((_dec(size) / step).to_integral_value(ROUND_FLOOR) * step)


def executions(resp_status):
    """(filled size, average price) from a sendorder/cancel response."""
    n = px = 0.0
    for ev in (resp_status or {}).get("orderEvents") or []:
        if ev.get("type") == "EXECUTION":
            a = float(ev.get("amount") or 0); n += a; px += a * float(ev.get("price") or 0)
    return n, (px / n if n else None)


class Live:
    def __init__(self, priv, log, tg, max_slip=0.005):
        self.p, self.log, self.tg, self.max_slip = priv, log, tg, max_slip
        self.warned = set()

    # ------------------------------------------------------------------ helpers
    def ins(self, sym):
        i = kraken.instruments().get(sym)
        if not i: raise RuntimeError(f"{sym} is not a Kraken futures market")
        return i

    def _cid(self, key, tag, n=0):
        h = hashlib.sha1(f"{key}|{n}".encode()).hexdigest()[:16]
        return f"{PREFIX}{h}{tag}{int(time.time())}"[:100]

    def _status(self, r):
        return (r or {}).get("sendStatus") or {}

    def _protect(self, t, which):
        """Place the reduce-only stop ('s') or target ('t') for trade t. Returns the order_id or None."""
        i = self.ins(t["sym"]); tick = float(i["tickSize"]); d = 1 if t["side"] == "LONG" else -1
        opp = "sell" if d == 1 else "buy"
        if which == "s":
            px = round_price(t["stop"], tick, up=(d == -1))           # stop just beyond the level (above for shorts)
            r = self.p.send_order(orderType="stp", symbol=t["sym"], side=opp, size=t["size"], stopPrice=px,
                                  triggerSignal="last", reduceOnly=True, cliOrdId=self._cid(t["key"], "s", int(time.time())))
        else:
            px = round_price(t["tp"], tick, up=(d == -1))             # target rounded towards the entry (fills first)
            r = self.p.send_order(orderType="lmt", symbol=t["sym"], side=opp, size=t["size"], limitPrice=px,
                                  reduceOnly=True, cliOrdId=self._cid(t["key"], "t", int(time.time())))
        st = self._status(r)
        if st.get("status") in ("placed", "partiallyFilled", "filled") and st.get("order_id"): return st["order_id"]
        self.log("protective order rejected", t["sym"], which, st.get("status"))
        return None

    def _market_close(self, sym, side, size, why):
        d = 1 if side == "LONG" else -1
        r = self.p.send_order(orderType="mkt", symbol=sym, side="sell" if d == 1 else "buy", size=size, reduceOnly=True,
                              cliOrdId=self._cid(sym + why, "x", int(time.time() * 1000)))
        return executions(self._status(r))

    # ------------------------------------------------------------------ entry
    def open(self, t, sig, bid, ask, margin, lev, free_margin):
        """Try to open trade t (dict with sym, side, key, tp, stop). Returns ('open', fields) | ('soft', why) | ('skip', why)."""
        i = self.ins(t["sym"])
        if not i.get("tradeable", True) or i.get("suspended"): return "skip", "market not tradeable on Kraken right now"
        if free_margin is not None and free_margin < margin * 1.05: return "skip", f"not enough free margin on Kraken ({free_margin:,.0f} USD)"
        d = 1 if t["side"] == "LONG" else -1
        ref = ask if d == 1 else bid
        if not ref: return "soft", "no live price from Kraken"
        size = round_size(margin * lev / ref, i.get("contractValueTradePrecision", 0))
        if size <= 0: return "skip", "position too small for this market's size steps"
        tick = float(i["tickSize"])
        cap = round_price(sig * (1 + d * self.max_slip), tick, up=(d == -1))   # never fill worse than signal +/- 0.5%
        try: self.p.set_leverage(t["sym"], lev)
        except Exception as e: return "skip", f"could not set isolated {lev:g}x leverage: {e}"
        r = self.p.send_order(orderType="ioc", symbol=t["sym"], side="buy" if d == 1 else "sell", size=size,
                              limitPrice=cap, cliOrdId=self._cid(t["key"], "e", int(time.time())))
        st = self._status(r); n, px = executions(st)
        if not n:
            s = st.get("status")
            if s in ("iocWouldNotExecute", "cancelled", "placed", None):
                return "soft", f"price beyond the {self.max_slip * 100:g}% cap ({fmtp(cap)})"
            return "skip", f"Kraken rejected the order: {s}"
        t = dict(t, size=n, entry=px)
        sid = self._protect(t, "s")
        if not sid:                                            # no stop -> do not keep an unprotected position
            cn, cpx = self._market_close(t["sym"], t["side"], n, "nostop")
            self.tg(f"🚨 {t['coin']}: the stop could not be placed, so the position was closed again at once ({fmtp(cpx)}).")
            return "skip", "stop order rejected; position closed immediately"
        tid = self._protect(t, "t")
        if not tid: self.tg(f"⚠️ {t['coin']}: target order not placed yet; the bot retries every minute (the stop is in place).")
        return "open", dict(size=n, entry=px, stop_id=sid, tp_id=tid)

    # ------------------------------------------------------------------ every minute
    def reconcile(self, trades, now, close_cb, update_cb):
        """Compare the bot's open live trades with Kraken and act. close_cb(t, status, px, when, size); update_cb(t, **fields)."""
        P = {p["symbol"]: p for p in self.p.open_positions()}
        O = self.p.open_orders(); OID = {o["order_id"]: o for o in O}
        mine = {t["sym"] for t in trades}
        fills = None
        for t in trades:
            d = 1 if t["side"] == "LONG" else -1
            pos = P.get(t["sym"])
            if t.get("status") == "opening":                                     # bot stopped while sending the entry
                if pos and pos.get("side") == ("long" if d == 1 else "short"):
                    size, px = float(pos["size"]), float(pos["price"])
                    update_cb(t, status="open", size=size, entry=px); t.update(status="open", size=size, entry=px)
                    self.tg(f"🔁 {t['coin']}: entry confirmed on Kraken after a restart ({size:g} at {fmtp(px)}). Placing stop and target.")
                elif now - t["opened"] > 120:
                    update_cb(t, status="void"); continue
                else: continue
            if pos and (pos.get("side") == ("long" if d == 1 else "short")):
                size = float(pos["size"])
                if abs(size - t["size"]) > 1e-12: update_cb(t, size=size); t["size"] = size
                if now >= t["deadline"]:                                         # time limit
                    for oid in (t.get("tp_id"), t.get("stop_id")):
                        if oid: self._cancel(oid)
                    n, px = self._market_close(t["sym"], t["side"], size, "time")
                    if n: close_cb(t, "time exit", px, now, n)
                    continue
                if not t.get("stop_id") or t["stop_id"] not in OID:
                    sid = self._protect(t, "s")
                    if sid: update_cb(t, stop_id=sid); self.tg(f"🔁 {t['coin']}: stop order was missing on Kraken and has been placed again.")
                    else:
                        n, px = self._market_close(t["sym"], t["side"], size, "nostop2")
                        self.tg(f"🚨 {t['coin']}: stop missing and could not be re-placed, position closed ({fmtp(px)}).")
                        if n: close_cb(t, "closed", px, now, n)
                        continue
                if not t.get("tp_id") or t["tp_id"] not in OID:
                    tid = self._protect(t, "t")
                    if tid: update_cb(t, tp_id=tid)
            else:                                                                # Kraken no longer holds it
                if fills is None: fills = self.p.fills()
                F = [f for f in fills if f["symbol"] == t["sym"] and f["side"] == ("sell" if d == 1 else "buy")
                     and _ts(f["fillTime"]) >= t["opened"] - 5]
                if not F:
                    if now - t["opened"] < 120: continue                         # fills can show up a little late
                    self.tg(f"⚠️ {t['coin']}: position is gone on Kraken but no closing fill was found. Marked closed at the last price.")
                    close_cb(t, "closed", None, now, t["size"]); self._cancel_all(t); continue
                n = sum(float(f["size"]) for f in F); px = sum(float(f["size"]) * float(f["price"]) for f in F) / n
                ids = {f["order_id"] for f in F}; types = {f.get("fillType") for f in F}
                if types & {"liquidation", "partialLiquidation"}: st = "liquidated"
                elif t.get("tp_id") in ids: st = "target"
                elif t.get("stop_id") in ids: st = "stopped"
                else: st = "closed"
                when = max(_ts(f["fillTime"]) for f in F)
                self._cancel_all(t)
                close_cb(t, st, px, when, n)
        for sym, pos in P.items():                                               # positions the bot does not know
            if sym not in mine and sym not in self.warned:
                self.warned.add(sym)
                self.tg(f"ℹ️ Kraken shows a {pos.get('side')} position in {sym} that the bot did not open. The bot leaves it alone.")
        for o in O:                                                              # leftover bot orders
            if str(o.get("cliOrdId", "")).startswith(PREFIX) and o["symbol"] not in mine and o.get("reduceOnly"):
                self._cancel(o["order_id"])

    def _cancel(self, oid):
        try: self.p.cancel_order(oid)
        except Exception as e: self.log("cancel failed", oid, e)

    def _cancel_all(self, t):
        for oid in (t.get("tp_id"), t.get("stop_id")):
            if oid: self._cancel(oid)

    def close_all(self, trades, now, close_cb):
        """Emergency: cancel the bot's orders and close all its positions at market."""
        P = {p["symbol"]: p for p in self.p.open_positions()}
        for t in trades:
            self._cancel_all(t)
            pos = P.get(t["sym"])
            if pos:
                n, px = self._market_close(t["sym"], t["side"], float(pos["size"]), "closeall")
                close_cb(t, "closed", px, now, n or t["size"])


def _ts(s):
    if isinstance(s, (int, float)): return float(s)
    from datetime import datetime
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def fmtp(p): return f"{p:.6g}" if p else "–"
