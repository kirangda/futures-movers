"""Live order execution on Kraken Futures (MODE=live). Paper mode never imports or calls this.

Design: strict and fail-closed.
- The bot assumes it is the only one trading FUTURES on the coins it holds (you may trade OTHER coins by hand).
  It never enters a market where Kraken shows any position. If it ever sees something on its coin that is not its
  own (a bigger position, the opposite side, a foreign fill that adds to it), it stops acting on that trade
  ("needs you"): its stop and target stay on Kraken, nothing else is sent, and you are told until you /resolve it.
- Every trade gets a random tag; all its orders carry client ids fm-<tag>-<kind>-<ms>. Fills belong to a trade by
  its entry client id, its tag, its stop/target order ids, or - closing side only, after its entry - as forced
  exits on its coin (liquidation, auto-deleveraging, a triggered stop that Kraken reports under a new id).
- The bot's share = its entry fills minus its exit fills (exact decimals). It never grows. Stop, target and any
  market close are sized to min(share, Kraken's position), so they can never close more than the bot holds.
- When data is missing or contradictory, the bot never guesses in the unsafe direction: it keeps the stop, sends
  nothing that could close more than its share, and tells you. No timer ever hands a position over or drops a stop.

Trade states: opening -> open -> target | stopped | target, then stopped | time exit | closed | liquidated
              opening -> void (never filled)          opening/open -> needs_you -> /resolve -> closed
Entry : refuses markets with any position (two readings); isolated margin; ONE immediate-or-cancel limit order
        capped at signal +/- 0.5%. The row (with client id and tag) is saved BEFORE the order is sent.
Exits : a reduce-only STOP (market on trigger, mark price) and a reduce-only LIMIT target, both on Kraken.
"""
import os, time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import kraken

PREFIX = "fm"                       # every bot order carries a client id starting with this
REJECTED = {"insufficientAvailableFunds", "wouldCauseLiquidation", "maxPositionViolation", "fixedLeverageTooHigh",
            "tooManySmallOrders", "tooManyOrders", "invalidPrice", "invalidSize", "outsidePriceCollar",
            "wouldIncreasePriceDislocation", "marketSuspended", "marketInactive", "marketIsPostOnly",
            "marketIsCancelOnly", "postWouldExecute", "selfFill", "wouldNotReducePosition", "clientOrderIdTooBig",
            "clientOrderIdInvalid", "wouldProcessAfterSpecifiedTime", "invalidDomainConfiguration", "notFound"}
GONE = {"CANCELLED", "FULLY_EXECUTED", "REJECTED", "TRIGGER_ACTIVATION_FAILURE"}
ALIVE = {"TRIGGER_PLACED", "ENTERED_BOOK"}
TOL = 1e-9


def _dec(x): return Decimal(str(x))


def dsum(xs):
    """Exact sum of sizes (0.7 + 0.1 = 0.8, not 0.7999999999999999)."""
    return float(sum((_dec(x) for x in xs), Decimal(0)))


def round_price(px, tick, up):
    q = (_dec(px) / _dec(tick)).to_integral_value(ROUND_CEILING if up else ROUND_FLOOR)
    return float(q * _dec(tick))


def round_size(size, precision):
    step = _dec(10) ** (-int(precision))
    return float((_dec(size) / step).to_integral_value(ROUND_FLOOR) * step)


def vwap(F):
    n = sum((_dec(f["size"]) for f in F), Decimal(0))
    return float(sum((_dec(f["size"]) * _dec(f["price"]) for f in F), Decimal(0)) / n) if n else None


def executions(status):
    """(filled size, average price) from a sendorder response's orderEvents."""
    ev = [dict(size=e.get("amount") or 0, price=e.get("price") or 0) for e in (status or {}).get("orderEvents") or []
          if e.get("type") == "EXECUTION"]
    return dsum(e["size"] for e in ev), vwap(ev)


def _ts(s):
    if isinstance(s, (int, float)): return float(s)
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def cid_of(x): return str(x.get("cliOrdId") or x.get("cli_ord_id") or "")


def tag_of(c):
    """Tag of a bot client id 'fm-<tag>-<kind>-<ms>' (None for anything else)."""
    p = c.split("-")
    return p[1] if len(p) >= 4 and p[0] == PREFIX else None


def new_tag(): return os.urandom(5).hex()


def fmtp(p): return f"{p:.6g}" if p else "–"


def full(n, size): return n >= size * (1 - 1e-6) - TOL


class Live:
    def __init__(self, priv, log, tg, max_slip=0.005):
        self.p, self.log, self.tg, self.max_slip = priv, log, tg, max_slip
        self.alerted, self.mem, self.fill_cache, self.warned, self.flatread = {}, {}, {}, set(), {}
        self.last_fetch = 0
        self.mark_sent = lambda t, size: None     # bot.py: records in the DB that the entry is about to be sent (+ size)
        self.load_noted = lambda: set()           # bot.py: symbols already reported as "not the bot's" (kept across restarts)
        self.save_noted = lambda syms: None
        self.noted = None
        self.tag_state = lambda tag: None         # bot.py: DB status of the trade with this tag (None = unknown tag)

    # ------------------------------------------------------------------ helpers
    def ins(self, sym):
        i = kraken.instruments().get(sym)
        if not i: raise RuntimeError(f"{sym} is not a Kraken futures market")
        return i

    def prec(self, sym): return self.ins(sym).get("contractValueTradePrecision", 0)

    def m(self, t):
        """Per-trade hints kept in memory. Losing them (restart) only makes the bot more careful, never less."""
        return self.mem.setdefault(t["id"], dict(gone=0, flat=0, big=0, listed=False, placed=0, tplaced=0))

    def _st(self, r): return (r or {}).get("sendStatus") or {}

    def _alert(self, t, kind, text, every=3600):
        k = (t.get("id"), kind)
        if time.time() - self.alerted.get(k, 0) > every: self.alerted[k] = time.time(); self.tg(text)

    def ocid(self, t, kind): return f"{PREFIX}-{t['tag']}-{kind}-{int(time.time() * 1000)}"

    def entry_cid(self, t): return self.ocid(t, "e")

    def _protect(self, t, which, size, _retry=False):
        """Place the reduce-only stop ('s') or target ('t'). Returns order_id, or None if Kraken rejected it."""
        size = round_size(size, self.prec(t["sym"]))
        if size <= 0: return None
        tick = float(self.ins(t["sym"])["tickSize"]); d = 1 if t["side"] == "LONG" else -1
        opp = "sell" if d == 1 else "buy"
        if which == "s":
            px = round_price(t["stop"], tick, up=(d == -1))           # stop rounded away from the entry
            r = self.p.send_order(orderType="stp", symbol=t["sym"], side=opp, size=size, stopPrice=px,
                                  triggerSignal="mark", reduceOnly=True, cliOrdId=self.ocid(t, "s"))
        else:
            px = round_price(t["tp"], tick, up=(d == -1))             # target rounded toward the entry
            r = self.p.send_order(orderType="lmt", symbol=t["sym"], side=opp, size=size, limitPrice=px,
                                  reduceOnly=True, cliOrdId=self.ocid(t, "t"))
        st = self._st(r)
        if st.get("status") in ("invalidPrice", "invalidSize") and not _retry:      # tick/size step may have changed
            kraken._INS["t"] = 0; return self._protect(t, which, size, True)
        if st.get("status") in ("tooManyOrders", "makerProtectionOrderLimitExceeded", "editAlreadyHeld") and not _retry:
            time.sleep(2); return self._protect(t, which, size, True)                 # temporary: try once more
        if st.get("status") in ("placed", "partiallyFilled", "filled") and st.get("order_id"): return st["order_id"]
        self.log("protective order rejected", t["sym"], which, st.get("status"))
        return None

    def _flatten(self, t, size, kind):
        """Reduce-only market close of at most 'size'. Returns (filled, avg price); may be partial or 0."""
        size = round_size(size, self.prec(t["sym"]))
        if size <= 0: return 0.0, None
        d = 1 if t["side"] == "LONG" else -1
        r = self.p.send_order(orderType="mkt", symbol=t["sym"], side="sell" if d == 1 else "buy", size=size,
                              reduceOnly=True, cliOrdId=self.ocid(t, kind))
        return executions(self._st(r))

    def _own_orders(self, O, t, kind):
        """This trade's open orders of one kind ('s' stop, 't' target), found by its tag."""
        want = ("stp", "stop") if kind == "s" else ("lmt",)
        pre = f"{PREFIX}-{t['tag']}-{kind}-"
        return [o for o in O if o["symbol"] == t["sym"] and str(o.get("orderType")) in want and cid_of(o).startswith(pre)]

    def _cancel(self, oid):
        try: self.p.cancel_order(oid)
        except Exception as e: self.log("cancel failed", oid, e)

    def _needs_you(self, t, update_cb, why):
        update_cb(t, status="needs_you"); t["status"] = "needs_you"
        has = "its stop/target stay on Kraken" if t.get("stop_id") else "⚠️ it has NO stop on Kraken"
        self.tg(f"🚨 {t['coin']}: {why}\nThe bot stops acting on this trade ({has}); nothing else is sent. "
                f"Please check {t['sym']} on Kraken, fix it there, then send /resolve {t['coin']}.")

    # ------------------------------------------------------------------ entry
    def open(self, t, sig, bid, ask, margin, lev, free_margin):
        """t must already be saved with status 'opening', t['cid'] and t['tag'].
        Returns ('open', fields) | ('closed', fields) | ('pending', why) | ('soft', why) | ('skip', why).
        'soft'/'skip' are only returned when nothing was sent."""
        try:
            i = self.ins(t["sym"])
            held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())
            if not held: held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())   # one empty answer is not enough
        except Exception as e: return "soft", f"Kraken not readable right now ({type(e).__name__})"
        if held: return "skip", "Kraken shows a position in this market (the bot never trades a coin you hold)"
        if not i.get("tradeable", True) or i.get("suspended") or i.get("postOnly") or i.get("isExpired"): return "skip", "market not tradeable on Kraken right now"
        if free_margin is not None and free_margin < margin * 1.05: return "skip", f"not enough free margin on Kraken ({free_margin:,.0f} USD)"
        try:                                                           # market is flat: leftover bot orders here protect nothing
            old = [o for o in self.p.open_orders() if o["symbol"] == t["sym"] and cid_of(o).startswith(PREFIX)]
            for o in old: self._cancel(o["order_id"])
            if old and [o for o in self.p.open_orders() if o["symbol"] == t["sym"] and cid_of(o).startswith(PREFIX)]:
                return "soft", "old bot orders on this market could not be cancelled yet"
        except Exception as e: return "soft", f"Kraken not readable right now ({type(e).__name__})"
        d = 1 if t["side"] == "LONG" else -1
        ref = ask if d == 1 else bid
        if not ref: return "soft", "no live price from Kraken"
        size = round_size(margin * lev / ref, i.get("contractValueTradePrecision", 0))
        if size <= 0: return "skip", "position too small for this market's size steps"
        cap = round_price(sig * (1 + d * self.max_slip), float(i["tickSize"]), up=(d == -1))
        try: self.p.set_leverage(t["sym"], lev)
        except Exception as e: return "soft", f"could not set isolated {lev:g}x leverage ({type(e).__name__})"
        self.mark_sent(t, size)                                        # from here on a position on this market may be ours
        r = self.p.send_order(orderType="ioc", symbol=t["sym"], side="buy" if d == 1 else "sell", size=size,
                              limitPrice=cap, cliOrdId=t["cid"])          # an exception here leaves the row 'opening'
        st = self._st(r); n, px = executions(st); s = st.get("status")
        if not n:
            if s in ("iocWouldNotExecute", "cancelled"): return "soft", f"price beyond the {self.max_slip * 100:g}% cap ({fmtp(cap)})"
            if s in REJECTED: return "skip", f"Kraken rejected the order: {s}"
            n, px = self._confirm(t, size)                                 # look right away instead of a minute later
            if not n: return "pending", f"Kraken answered '{s}' without fill details; confirming from Kraken"
        t = dict(t, size=n, entry=px)
        try: sid = self._protect(t, "s", n)
        except Exception as e:                                      # unknown whether placed: reconcile adopts or places it
            self.log("stop placement error", e); return "open", dict(size=n, orig_size=n, entry=px, stop_id=None, tp_id=None)
        if not sid:                                                 # rejected: close again at once
            cn, cpx = self._flatten(t, n, "x")
            if full(cn, n):
                self.tg(f"🚨 {t['coin']}: Kraken rejected the stop, so the position was closed again at once ({fmtp(cpx)}).")
                return "closed", dict(size=n, entry=px, exit=cpx)
            self.tg(f"🚨 {t['coin']}: stop rejected AND the emergency close filled only {cn:g} of {n:g}. The bot keeps the rest tracked and retries every minute. Check Kraken.")
            return "open", dict(size=float(_dec(n) - _dec(cn)), orig_size=n, entry=px, stop_id=None, tp_id=None)
        try: tid = self._protect(t, "t", n)
        except Exception as e: self.log("target placement error", e); tid = None
        if not tid: self.tg(f"⚠️ {t['coin']}: target order not placed yet; retried every minute (the stop is in place).")
        return "open", dict(size=n, orig_size=n, entry=px, stop_id=sid, tp_id=tid)

    def _confirm(self, t, size):
        """Entry answered without fill details: check Kraken's fills (by the entry's client id) for a few seconds.
        Only fills prove the order filled; a position alone is handled by reconcile."""
        for _ in range(3):
            time.sleep(1.5)
            try:
                F = [f for f in self.p.fills() if cid_of(f) == t["cid"]]
                if F: return dsum(f["size"] for f in F), vwap(F)
            except Exception as e: self.log("entry confirm error", type(e).__name__)
        return 0, None

    # ------------------------------------------------------------------ every minute
    def reconcile(self, trades, now, close_cb, update_cb):
        O = self.p.open_orders()                       # orders first, then positions (a stop filling in between is then seen as flat)
        P = {p["symbol"]: p for p in self.p.open_positions()}
        self.readings = getattr(self, "readings", 0) + 1
        ctx = dict(n=self.readings, O=O, OID={o["order_id"]: o for o in O}, P=P, fills=None, prune=True,
                   since=min([t["opened"] for t in trades], default=now) - 60)
        for t in trades:
            try: self._one(t, now, ctx, close_cb, update_cb)
            except Exception as e:
                self.log("reconcile error", t.get("coin"), type(e).__name__, e)
                has_stop = bool(self._own_orders(O, t, "s")) if t.get("tag") else False
                self._alert(t, "err", f"⚠️ {t.get('coin')}: could not check the trade on Kraken ({type(e).__name__}). Retrying every minute. "
                                      + ("Its stop is on Kraken." if has_stop else "Its stop is NOT confirmed — please check Kraken."))
        mine = {t["sym"] for t in trades}
        if self.noted is None: self.noted = set(self.load_noted())
        before = set(self.noted)
        for sym, pos in P.items():
            if sym not in mine and sym not in self.noted:
                self.noted.add(sym)
                self.tg(f"ℹ️ Kraken shows a {pos.get('side')} position in {sym} that the bot did not open. The bot leaves it alone and won't trade that coin while it is open.")
        self.noted &= set(P)                           # forget it once Kraken no longer shows it
        if self.noted != before: self.save_noted(self.noted)
        # leftover bot orders that belong to no tracked trade
        tags = {t.get("tag") for t in trades}
        osyms = {o["symbol"] for o in O if cid_of(o).startswith(PREFIX)}
        self.flatread = {s_: (self.flatread.get(s_, 0) + 1 if s_ not in P else 0) for s_ in osyms}
        for o in O:
            c = cid_of(o)
            if not c.startswith(PREFIX): continue
            tg_ = tag_of(c)
            if tg_ and tg_ in tags: continue
            st = self.tag_state(tg_) if tg_ else None
            if (st and st not in ("open", "opening", "needs_you")) or self.flatread.get(o["symbol"], 0) >= 2:
                self._cancel(o["order_id"])            # trade known finished, or market flat in 2 readings
            elif o["symbol"] in P and ("unknown", o["order_id"]) not in self.warned:
                self.warned.add(("unknown", o["order_id"]))
                self.tg(f"⚠️ Kraken has a bot order ({c}) on a position in {o['symbol']} that the bot's database does not know "
                        f"(restored database or a second bot?). It is kept, not cancelled. Please check Kraken and the server.")

    def _fills(self, ctx):
        """Account fills back to the oldest tracked trade. Each call re-reads an overlapping window (15 min before the
        previous read) so a fill that shows up late is never missed; de-duplicated by fill id."""
        if ctx.get("fills_err"): raise ctx["fills_err"]
        if ctx["fills"] is None:
            try:
                since = ctx.get("since", 0)
                cutoff = max(since, self.last_fetch - 900) if self.last_fetch else since
                t0 = time.time()
                page = self.p.fills(); new = list(page); n = 0
                while len(page) >= 100 and _ts(page[-1]["fillTime"]) >= cutoff and n < 30:
                    n += 1; time.sleep(1.2 if n > 1 else 0)    # stay far below Kraken's rate limit (25 units per page)
                    bound = datetime.fromtimestamp(_ts(page[-1]["fillTime"]) + 0.001, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                    page = self.p.fills(bound); new += page    # +1 ms: fills sharing the oldest timestamp are not skipped
                for f in new: self.fill_cache[f["fill_id"]] = f
                if ctx.get("prune"):
                    for fid in [k for k, f in self.fill_cache.items() if _ts(f["fillTime"]) < since - 86400]: self.fill_cache.pop(fid)
                    self.last_fetch = t0
                ctx["fills"] = sorted(self.fill_cache.values(), key=lambda f: _ts(f["fillTime"]), reverse=True)
            except Exception as e:
                ctx["fills_err"] = e; raise
        return ctx["fills"]

    def _attribute(self, t, ctx):
        """(entry fills, exit fills, foreign fills) of this trade from Kraken's fills."""
        d = 1 if t["side"] == "LONG" else -1; close_side = "sell" if d == 1 else "buy"
        fills = [f for f in self._fills(ctx) if f["symbol"] == t["sym"]]
        E = [f for f in fills if t.get("cid") and cid_of(f) == t["cid"]]
        t0 = min([_ts(f["fillTime"]) for f in E], default=t["opened"] - 1)
        mine = f"{PREFIX}-{t['tag']}-"; ids = {t.get("stop_id"), t.get("tp_id")} - {None}
        X, foreign = [], []
        for f in fills:
            if f in E: continue
            c = cid_of(f)
            own = c.startswith(mine) or f.get("order_id") in ids
            if own:
                if f["side"] == close_side: X.append(f)
                continue
            if _ts(f["fillTime"]) < t0: continue            # before this trade's entry
            if f["side"] == close_side: X.append(f)         # forced exit on its coin (liquidation, ADL, stop under a new id)
            else: foreign.append(f)                         # something ADDED to the position that is not the bot's
        return E, X, foreign

    def _one(self, t, now, ctx, close_cb, update_cb):
        m = self.m(t); d = 1 if t["side"] == "LONG" else -1
        pos = ctx["P"].get(t["sym"])
        if m.get("seen") != ctx.get("n"): m["seen"] = ctx.get("n"); m["gone"] = 0 if pos else m["gone"] + 1   # once per reading
        if t.get("status") == "needs_you": return self._waiting(t, now, ctx, close_cb, m)
        if pos and pos.get("side") != ("long" if d == 1 else "short"):
            return self._needs_you(t, update_cb, f"Kraken shows the opposite side ({pos.get('side')} {pos.get('size')}) in {t['sym']}.")
        if t.get("status") == "opening": return self._opening(t, now, ctx, close_cb, update_cb, pos, m)
        # ---- open
        try: E, X, foreign = self._attribute(t, ctx); ok = True
        except Exception: E = X = foreign = None; ok = False
        orig = t.get("orig_size") or t.get("size") or 0
        if ok and E:
            n = dsum(f["size"] for f in E)
            if n > orig + TOL or (t.get("exit_reason") == "provisional" and n >= (t.get("size") or 0) - TOL):   # only grows: a partial view never shrinks it
                orig = n; px = vwap(E)
                update_cb(t, orig_size=n, entry=px, exit_reason=None); t.update(orig_size=n, entry=px, exit_reason=None)
        if ok and foreign:
            return self._needs_you(t, update_cb, f"a fill on {t['sym']} that adds to the position is not the bot's ({dsum(f['size'] for f in foreign):g}).")
        if ok:
            out = dsum(f["size"] for f in X)
            share = max(0.0, float(_dec(orig) - _dec(out)))
        else: share = t.get("size") or orig                 # fills unreadable: last known share (never more)
        share = min(share, t.get("size") or share)          # the bot's share never grows
        if pos is None:
            if m["gone"] < 2: return                        # one empty answer proves nothing
            if ok and full(out, orig): return self._finish(t, X, now, close_cb)
            m["flat"] += 1                                  # flat, exit not confirmed by fills yet: keep everything, send nothing
            if m["flat"] >= 5:
                self._alert(t, "flat", f"⚠️ {t['coin']}: Kraken shows no position, but its exit fills ({out if ok else '?'} of {orig:g}) "
                                       f"are not visible yet. The stop is kept and nothing new is sent. If this lasts, check Kraken and send /resolve {t['coin']}.")
            return
        m["flat"] = 0
        k = float(pos["size"])
        if ok and share <= TOL:                         # fills can run ahead of positions: 2 readings before deciding
            m["done"] = m.get("done", 0) + 1
            if m["done"] >= 2: return self._needs_you(t, update_cb, f"the bot's exits are complete, but Kraken still shows {k:g} in {t['sym']}.")
            return
        m["done"] = 0
        if k > share * (1 + 1e-6) + TOL:
            m["big"] += 1
            if m["big"] >= 3: return self._needs_you(t, update_cb, f"Kraken shows {k:g} in {t['sym']}, more than the bot's {share:g}.")
        else: m["big"] = 0
        eff = round_size(min(k, share), self.prec(t["sym"]))
        if abs(eff - (t.get("size") or 0)) > TOL: update_cb(t, size=eff); t["size"] = eff
        if eff <= 0:                                    # a remainder below Kraken's size step can't carry a stop
            self._alert(t, "dust", f"⚠️ {t['coin']}: {k:g} left in {t['sym']} is below Kraken's minimum order size, so no stop can be placed for it. Please close it on Kraken, then /resolve {t['coin']}.")
            return
        if t.get("exit_reason") == "provisional" and now - t["opened"] > 900:
            self._alert(t, "prov", f"⚠️ {t['coin']}: the entry's fills are still not visible on Kraken; the position is protected with the size Kraken shows. Please check Kraken.")
        if not self._stop(t, eff, now, ctx, update_cb, m, X if ok else None): return
        if now >= t["deadline"]:                    # time limit: cancel the target, keep the stop until flat
            for o in self._own_orders(ctx["O"], t, "t"): self._cancel(o["order_id"])
            if t.get("exit_reason") != "time exit": update_cb(t, exit_reason="time exit"); t["exit_reason"] = "time exit"
            n, px = self._flatten(t, eff, "z")
            if not full(n, eff):
                self._alert(t, "timeexit", f"⏱ {t['coin']}: time limit — closed {n:g} of {eff:g} so far; the rest is retried every minute (stop stays on Kraken).", every=600)
            return
        if t.get("exit_reason") != "closed": self._target(t, eff, now, ctx, update_cb, m)   # closing: no new target

    def _beyond_stop(self, t):
        """True if the price is already at/through the stop level (a new stop would fire at once)."""
        try:
            tk = kraken.tickers().get(t["sym"]) or {}
            px = float(tk.get("markPrice") or tk.get("last") or 0)
        except Exception: return False
        if not px: return False
        return px <= t["stop"] if t["side"] == "LONG" else px >= t["stop"]

    def _stop(self, t, eff, now, ctx, update_cb, m, X=None):
        """Keep exactly one stop of the right size. Returns False if the trade was closed at market instead."""
        own = self._own_orders(ctx["O"], t, "s")
        if own:
            own.sort(key=lambda o: o["order_id"] != t.get("stop_id"))
            keep = own[0]
            for o in own[1:]: self._cancel(o["order_id"])                  # duplicates from earlier glitches
            if keep["order_id"] != t.get("stop_id"): update_cb(t, stop_id=keep["order_id"]); t["stop_id"] = keep["order_id"]
            m["listed"] = True
            ss = float(keep.get("unfilledSize", keep.get("size", eff)) or eff)
            if abs(ss - eff) > max(TOL, eff * 1e-6):                         # wrong size: replace (new first, then cancel old)
                try: sid = self._protect(t, "s", eff)
                except Exception as e: self.log("stop resize error", e); sid = None
                if sid: self._cancel(keep["order_id"]); update_cb(t, stop_id=sid); t["stop_id"] = sid
            return True
        try: s = self.p.order_status(t["stop_id"]) if t.get("stop_id") else None
        except Exception: s = "?"
        if s in ALIVE: return True                                  # active on Kraken, just not listed this time
        if X and t.get("stop_id") and any(f.get("order_id") == t["stop_id"] for f in X): s = "CANCELLED"   # it executed (maybe partly)
        was = m["listed"]; m["listed"] = False
        if self._beyond_stop(t): return self._close_now(t, eff, update_cb, "pastStop",
                                                        f"price is past the stop level, closing the bot's share at market")
        if s not in GONE and not was and now - m["placed"] < 300:   # can't tell: at most one new stop per 5 minutes
            self._alert(t, "stopwait", f"⚠️ {t['coin']}: the stop is not visible on Kraken; a new one was tried less than 5 minutes ago. Waiting before placing another. Please check Kraken.", every=900)
            return True
        m["placed"] = now
        try: sid = self._protect(t, "s", eff)
        except Exception as e:                                      # answer lost: it may be on Kraken -> found by tag next minute
            self.log("stop placement error", e)
            self._alert(t, "stopfail", f"⚠️ {t['coin']}: placing the stop failed ({type(e).__name__}); checking again next minute. Stop NOT confirmed — please check Kraken.", every=600)
            return True
        if sid:
            update_cb(t, stop_id=sid); t["stop_id"] = sid
            self._alert(t, "stopre", f"🔁 {t['coin']}: stop order placed on Kraken again.", every=600)
            return True
        return self._close_now(t, eff, update_cb, "nostop", "Kraken refused the stop, closing the bot's share at market")

    def _close_now(self, t, eff, update_cb, kind, why):
        """No stop possible: close the bot's share at market, up to 3 tries now (Kraken's 1% band can fill partly),
        then again every minute until flat."""
        done = 0.0
        for i in range(3):
            n, px = self._flatten(t, float(_dec(eff) - _dec(done)), "y")
            done = dsum([done, n])
            if full(done, eff) or not n: break
            time.sleep(1)
        if t.get("exit_reason") != "closed": update_cb(t, exit_reason="closed"); t["exit_reason"] = "closed"
        self._alert(t, kind, f"🚨 {t['coin']}: {why} ({done:g} of {eff:g} filled). Retrying every minute until flat.", every=600)
        return False

    def _target(self, t, eff, now, ctx, update_cb, m):
        own = self._own_orders(ctx["O"], t, "t")
        if own:
            own.sort(key=lambda o: o["order_id"] != t.get("tp_id"))
            keep = own[0]
            for o in own[1:]: self._cancel(o["order_id"])
            if keep["order_id"] != t.get("tp_id"): update_cb(t, tp_id=keep["order_id"]); t["tp_id"] = keep["order_id"]
            ss = float(keep.get("unfilledSize", keep.get("size", eff)) or eff)
            if ss > eff * (1 + 1e-6) + TOL:                              # bigger than the bot's share: replace
                try: tid = self._protect(t, "t", eff)
                except Exception as e: self.log("target resize error", e); tid = None
                if tid: self._cancel(keep["order_id"]); update_cb(t, tp_id=tid); t["tp_id"] = tid
            return
        try: s = self.p.order_status(t["tp_id"]) if t.get("tp_id") else None
        except Exception: s = "?"
        if s in ALIVE: return
        if s not in GONE and now - m["tplaced"] < 300: return       # can't tell: at most one new target per 5 minutes
        m["tplaced"] = now
        try: tid = self._protect(t, "t", eff)
        except Exception as e: self.log("target placement error", e); return
        if tid: update_cb(t, tp_id=tid); t["tp_id"] = tid
        else: self._alert(t, "tprej", f"⚠️ {t.get('coin')}: Kraken did not accept the target order. Retrying; the stop is unaffected.")

    def _opening(self, t, now, ctx, close_cb, update_cb, pos, m):
        """Entry not confirmed yet. Only the entry's own fills prove it filled; never voided while it might have."""
        try: E = self._attribute(t, ctx)[0]; ok = True
        except Exception: E = None; ok = False
        if E:
            n = dsum(f["size"] for f in E); px = vwap(E)
            update_cb(t, status="open", size=n, orig_size=n, entry=px, exit_reason=None)
            t.update(status="open", size=n, orig_size=n, entry=px, exit_reason=None)
            self.tg(f"🔁 {t['coin']}: entry confirmed on Kraken ({n:g} at {fmtp(px)}). Checking stop and target.")
            return self._one(t, now, ctx, close_cb, update_cb)
        sent = t.get("exit_reason") in ("sent", "reported_filled")
        if pos:
            k = float(pos["size"]); req = t.get("req_size") or 0
            if not sent:                                    # the bot never sent its entry: this position is not the bot's
                update_cb(t, status="void")
                self.tg(f"ℹ️ {t['coin']}: the bot stopped before sending its entry; the {pos.get('side')} position in {t['sym']} is not the bot's and is left alone.")
                return
            if not req or k > req * (1 + 1e-6) + TOL:
                return self._needs_you(t, update_cb, f"Kraken shows {k:g} in {t['sym']} but the bot's entry was for {req:g}.")
            # the market was flat seconds before sending, so this is the bot's fill: protect it now, confirm size later
            px = float(pos["price"])
            update_cb(t, status="open", size=k, orig_size=k, entry=px, exit_reason="provisional")
            t.update(status="open", size=k, orig_size=k, entry=px, exit_reason="provisional")
            self.tg(f"🔁 {t['coin']}: entry seen on Kraken ({k:g} at {fmtp(px)}); fills not visible yet. Protecting it now.")
            return self._one(t, now, ctx, close_cb, update_cb)
        if not ok or now - t["opened"] < 900 or m["gone"] < 3: return    # positions and fills can lag: never void early
        try: s = self.p.order_status(cli_ord_id=t.get("cid"))
        except Exception: s = None                          # an immediate-or-cancel order can't be alive after 15 min
        if s in ALIVE: return
        update_cb(t, status="void"); self.mem.pop(t["id"], None)
        if sent: self.tg(f"ℹ️ {t['coin']}: no position, fill or open order on Kraken after 15 minutes, so the entry did not happen. Slot freed.")

    def _waiting(self, t, now, ctx, close_cb, m):
        """needs_you: nothing is sent. Finishes by itself only if Kraken is flat AND the fills confirm the whole exit."""
        try: E, X, foreign = self._attribute(t, ctx)
        except Exception: E = X = foreign = None
        orig = t.get("orig_size") or t.get("size") or 0
        if X is not None and not foreign and m["gone"] >= 2 and orig and full(dsum(f["size"] for f in X), orig):
            return self._finish(t, X, now, close_cb)
        self._alert(t, "needs", f"🚨 {t['coin']}: still needs you — check {t['sym']} on Kraken, then send /resolve {t['coin']}.")

    def _finish(self, t, F, now, close_cb):
        orig = t.get("orig_size") or t.get("size") or 0
        mine = f"{PREFIX}-{t['tag']}-"
        own = lambda f: cid_of(f).startswith(mine) or f.get("order_id") in (t.get("stop_id"), t.get("tp_id"))
        take, n = [], Decimal(0)
        for f in sorted(F, key=lambda f: (not own(f), _ts(f["fillTime"]))):      # the trade's own fills first
            q = min(_dec(f["size"]), _dec(orig) - n) if orig else _dec(f["size"])
            if q <= 0: break
            take.append(dict(f, size=float(q))); n += q
        px = vwap(take)
        types = {f.get("fillType") for f in take}
        stop = any(f.get("order_id") == t.get("stop_id") or cid_of(f).startswith(mine + "s-") for f in take)
        tgt = [f for f in take if f.get("order_id") == t.get("tp_id") or cid_of(f).startswith(mine + "t-")]
        other = t.get("exit_reason") if t.get("exit_reason") in ("time exit", "closed") else "closed"
        if types & {"liquidation", "partialLiquidation"}: st = "liquidated"
        elif stop and tgt: st = "target, then stopped"
        elif stop: st = "stopped"
        elif tgt and len(tgt) == len(take): st = "target"
        else: st = other
        when = max([_ts(f["fillTime"]) for f in take], default=now)
        self.cancel_all(t)
        self.mem.pop(t["id"], None)
        close_cb(t, st, px, when, float(n))                                     # P&L on everything that was closed

    def cancel_all(self, t, O=None):
        """Cancel every open order of this trade (by tag and by its stored ids)."""
        try: O = O if O is not None else self.p.open_orders()
        except Exception: O = []
        ids = {o["order_id"] for o in O if t.get("tag") and cid_of(o).startswith(f"{PREFIX}-{t['tag']}-")}
        ids |= {t.get("stop_id"), t.get("tp_id")} - {None}
        for oid in ids: self._cancel(oid)

    def resolve(self, t, now, close_cb, force=False):
        """/resolve: the user checked Kraken. Only for 'needs you' / unconfirmed trades. Refused while Kraken still holds
        the market (unless forced, because the bot's stop would be removed). Cancels the trade's orders and records it
        closed: exits the fills show at their price, any rest estimated at the current price. Returns a message."""
        if t.get("status") not in ("needs_you", "opening") and not force:
            return f"{t['coin']} is a normal open trade managed by the bot; /resolve is only for trades marked NEEDS YOU."
        held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())
        if held and not force:
            return (f"Kraken still shows a position in {t['sym']}. /resolve would remove the bot's stop and leave it open WITHOUT a stop. "
                    f"Close or fix it on Kraken first, or send /resolve {t['coin']} force if you really want that.")
        X = None
        try: X = self._attribute(t, dict(fills=None, since=t["opened"] - 60))[1]
        except Exception: pass
        self.cancel_all(t); self.mem.pop(t["id"], None)
        orig = t.get("orig_size") or t.get("size") or 0
        n = dsum(f["size"] for f in X) if X else 0
        px = vwap(X) if X else None
        if X and not full(n, orig):                                 # rest valued at the current price
            try: cur = float((kraken.tickers().get(t["sym"]) or {}).get("last") or 0)
            except Exception: cur = 0
            if cur: px = float((_dec(px) * _dec(n) + _dec(cur) * (_dec(orig) - _dec(n))) / _dec(orig))
            else: px = None
        close_cb(t, "closed", px, now, orig)
        return (f"✅ {t['coin']}: the bot's orders for this trade are cancelled and it is closed in the bot"
                + (". ⚠️ The position on Kraken is still open and has NO stop now." if held else ". Check Kraken shows what you expect."))

    def close_all(self, trades, update_cb):
        """Emergency: cancel targets, close the bot's share of every open trade at market (stops stay until flat).
        Exits are recorded by reconcile once Kraken's fills confirm them; the caller keeps retrying."""
        O = self.p.open_orders()
        P = {p["symbol"]: p for p in self.p.open_positions()}
        flat = True
        for t in trades:
            try:
                pos = P.get(t["sym"])
                if not pos or t.get("status") != "open": continue           # unconfirmed / needs_you: not touched
                for o in self._own_orders(O, t, "t"): self._cancel(o["order_id"])
                if t.get("exit_reason") != "closed": update_cb(t, exit_reason="closed"); t["exit_reason"] = "closed"
                orig = t.get("orig_size") or t.get("size") or 0
                try:
                    X = self._attribute(t, dict(fills=None, since=t["opened"] - 60))[1]
                    share = max(0.0, float(_dec(orig) - _dec(dsum(f["size"] for f in X))))
                except Exception: share = t.get("size") or orig
                eff = min(float(pos["size"]), share, t.get("size") or share)
                if eff <= TOL: continue
                n, px = self._flatten(t, eff, "c")
                if not full(n, eff):
                    flat = False
                    self._alert(t, "ca", f"⚠️ Close-all: {t['coin']} closed {n:g} of {eff:g} this minute; retrying every minute. Check Kraken if this persists.", every=600)
            except Exception as e:
                flat = False; self.log("closeall error", t.get("coin"), e)
        return flat
