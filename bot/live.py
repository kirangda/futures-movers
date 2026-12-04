"""Live order execution on Kraken Futures (MODE=live). Paper mode never imports or calls this.

Core rule: a trade is only marked closed, and its stop only cancelled, when Kraken itself shows the position is flat
(no position in two consecutive readings). Anything uncertain keeps the trade open and protected.

Entry : refuses markets where you already hold a position; isolated margin at the configured leverage; an
        IMMEDIATE-OR-CANCEL limit order capped at signal +/- 0.5% (never fills worse). The trade row (with its client
        order id) is written BEFORE the order is sent, so a crash or timeout can always be resolved from Kraken's data.
Exits : a reduce-only STOP (market on trigger, last price) and a reduce-only LIMIT target, both on Kraken. If the stop is
        rejected the position is closed at market; whatever cannot be closed stays tracked and is retried every minute.
Every minute (reconcile), per trade and isolated from the others: adopt/void unconfirmed entries, re-place or adopt a
missing stop/target, close at the time limit (target cancelled first, stop kept until flat), record exits from fills.
"""
import hashlib, time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import kraken

PREFIX = "fm"                       # every bot order carries a client id starting with this
REJECTED = {"insufficientAvailableFunds", "wouldCauseLiquidation", "maxPositionViolation", "fixedLeverageTooHigh",
            "tooManySmallOrders", "tooManyOrders", "makerProtectionOrderLimitExceeded", "invalidPrice", "invalidSize",
            "outsidePriceCollar", "wouldIncreasePriceDislocation", "marketSuspended", "marketInactive", "marketIsPostOnly",
            "marketIsCancelOnly", "postWouldExecute", "selfFill", "wouldNotReducePosition", "clientOrderIdTooBig",
            "clientOrderIdTooLong", "clientOrderIdInvalid", "wouldProcessAfterSpecifiedTime", "invalidDomainConfiguration"}
GONE = {"CANCELLED", "FULLY_EXECUTED", "REJECTED", "TRIGGER_ACTIVATION_FAILURE"}
TOL = 1e-9


def _dec(x): return Decimal(str(x))


def round_price(px, tick, up):
    q = (_dec(px) / _dec(tick)).to_integral_value(ROUND_CEILING if up else ROUND_FLOOR)
    return float(q * _dec(tick))


def round_size(size, precision):
    step = _dec(10) ** (-int(precision))
    return float((_dec(size) / step).to_integral_value(ROUND_FLOOR) * step)


def executions(status):
    """(filled size, average price) from a sendorder response's orderEvents."""
    n = px = 0.0
    for ev in (status or {}).get("orderEvents") or []:
        if ev.get("type") == "EXECUTION":
            a = float(ev.get("amount") or 0); n += a; px += a * float(ev.get("price") or 0)
    return n, (px / n if n else None)


def _ts(s):
    if isinstance(s, (int, float)): return float(s)
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()


def fmtp(p): return f"{p:.6g}" if p else "–"


def full(n, size): return n >= size * (1 - 1e-6) - TOL


class Live:
    def __init__(self, priv, log, tg, max_slip=0.005):
        self.p, self.log, self.tg, self.max_slip = priv, log, tg, max_slip
        self.warned, self.gone, self.alerted, self.placed, self.fill_cache = set(), {}, {}, {}, {}

    # ------------------------------------------------------------------ helpers
    def ins(self, sym):
        i = kraken.instruments().get(sym)
        if not i: raise RuntimeError(f"{sym} is not a Kraken futures market")
        return i

    def new_cid(self, key, tag="e"):
        h = hashlib.sha1(f"{key}|{time.time()}".encode()).hexdigest()[:16]
        return f"{PREFIX}{h}{tag}{int(time.time() * 1000)}"[:100]

    def _st(self, r): return (r or {}).get("sendStatus") or {}

    def _alert(self, t, text, every=3600):
        k = (t.get("id"), text[:40])
        if time.time() - self.alerted.get(k, 0) > every: self.alerted[k] = time.time(); self.tg(text)

    def tcid(self, t, tag):
        """Client id of a protective order: carries the trade id, so only THIS trade's orders are ever adopted."""
        return f"{PREFIX}-{t.get('id')}-{tag}-{int(time.time() * 1000)}"

    def _protect(self, t, which, size):
        """Place the reduce-only stop ('s') or target ('t'). Returns order_id, or None if Kraken rejected it."""
        tick = float(self.ins(t["sym"])["tickSize"]); d = 1 if t["side"] == "LONG" else -1
        opp = "sell" if d == 1 else "buy"
        if which == "s":
            px = round_price(t["stop"], tick, up=(d == -1))
            r = self.p.send_order(orderType="stp", symbol=t["sym"], side=opp, size=size, stopPrice=px,
                                  triggerSignal="last", reduceOnly=True, cliOrdId=self.tcid(t, "s"))
        else:
            px = round_price(t["tp"], tick, up=(d == -1))
            r = self.p.send_order(orderType="lmt", symbol=t["sym"], side=opp, size=size, limitPrice=px,
                                  reduceOnly=True, cliOrdId=self.tcid(t, "t"))
        st = self._st(r)
        if st.get("status") in ("placed", "partiallyFilled", "filled") and st.get("order_id"): return st["order_id"]
        self.log("protective order rejected", t["sym"], which, st.get("status"))
        if which == "t": self._alert(t, f"⚠️ {t.get('coin')}: Kraken did not accept the target order ({st.get('status')}). Retrying every minute; the stop is unaffected.", every=3600)
        return None

    def _flatten(self, t, size, tag):
        """Reduce-only market close. Returns (filled, avg price); may be partial or 0 (mkt has 1% price protection)."""
        d = 1 if t["side"] == "LONG" else -1
        r = self.p.send_order(orderType="mkt", symbol=t["sym"], side="sell" if d == 1 else "buy", size=size,
                              reduceOnly=True, cliOrdId=self.new_cid(t["key"], tag))
        return executions(self._st(r))

    def _mine(self, O, t, kind):
        """Our open reduce-only orders of this kind on the symbol (adopted instead of placing a duplicate)."""
        want = ("stp", "stop") if kind == "s" else ("lmt",)
        tag = f"{PREFIX}-{t.get('id')}-{kind}-"
        return [o for o in O if o["symbol"] == t["sym"] and o.get("reduceOnly") and str(o.get("orderType")) in want
                and str(o.get("cliOrdId", "")).startswith(tag)]

    # ------------------------------------------------------------------ entry
    def open(self, t, sig, bid, ask, margin, lev, free_margin):
        """t must already be saved with status 'opening' and t['cid'].
        Returns ('open', fields) | ('pending', why) | ('soft', why) | ('skip', why).
        'soft'/'skip' are only returned when nothing is (or remains) open on Kraken."""
        try:
            i = self.ins(t["sym"]); held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())
            old = [o for o in self.p.open_orders() if o["symbol"] == t["sym"] and str(o.get("cliOrdId", "")).startswith(PREFIX)]
            for o in old: self._cancel(o["order_id"])                  # leftovers of an earlier bot trade on this coin
            if old and [o for o in self.p.open_orders() if o["symbol"] == t["sym"] and str(o.get("cliOrdId", "")).startswith(PREFIX)]:
                return "soft", "old bot orders on this market could not be cancelled yet"
        except Exception as e: return "soft", f"Kraken not readable right now ({type(e).__name__})"     # nothing sent yet
        if not i.get("tradeable", True) or i.get("suspended") or i.get("postOnly"): return "skip", "market not tradeable on Kraken right now"
        if free_margin is not None and free_margin < margin * 1.05: return "skip", f"not enough free margin on Kraken ({free_margin:,.0f} USD)"
        if held: return "skip", "you already hold a position in this market on Kraken (the bot never mixes with it)"
        d = 1 if t["side"] == "LONG" else -1
        ref = ask if d == 1 else bid
        if not ref: return "soft", "no live price from Kraken"
        size = round_size(margin * lev / ref, i.get("contractValueTradePrecision", 0))
        if size <= 0: return "skip", "position too small for this market's size steps"
        cap = round_price(sig * (1 + d * self.max_slip), float(i["tickSize"]), up=(d == -1))
        try: self.p.set_leverage(t["sym"], lev)
        except Exception as e: return "skip", f"could not set isolated {lev:g}x leverage: {e}"
        r = self.p.send_order(orderType="ioc", symbol=t["sym"], side="buy" if d == 1 else "sell", size=size,
                              limitPrice=cap, cliOrdId=t["cid"])          # an exception here leaves the row 'opening'
        st = self._st(r); n, px = executions(st); s = st.get("status")
        if not n:
            if s in ("iocWouldNotExecute", "cancelled"): return "soft", f"price beyond the {self.max_slip * 100:g}% cap ({fmtp(cap)})"
            if s in REJECTED: return "skip", f"Kraken rejected the order: {s}"
            return "pending", f"Kraken answered '{s}' without fill details; confirming from Kraken"     # placed/filled/unknown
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
            rest = round_size(n - cn, self.ins(t["sym"]).get("contractValueTradePrecision", 0))
            return "open", dict(size=rest, orig_size=n, entry=px, stop_id=None, tp_id=None)
        try: tid = self._protect(t, "t", n)
        except Exception as e: self.log("target placement error", e); tid = None
        if not tid: self.tg(f"⚠️ {t['coin']}: target order not placed yet; retried every minute (the stop is in place).")
        return "open", dict(size=n, orig_size=n, entry=px, stop_id=sid, tp_id=tid)

    # ------------------------------------------------------------------ every minute
    def reconcile(self, trades, now, close_cb, update_cb):
        O = self.p.open_orders()                       # orders first, then positions (a stop filling in between is then seen as flat)
        P = {p["symbol"]: p for p in self.p.open_positions()}
        ctx = dict(O=O, OID={o["order_id"]: o for o in O}, P=P, fills=None, since=min([t["opened"] for t in trades], default=now) - 60)
        for t in trades:
            try: self._one(t, now, ctx, close_cb, update_cb)
            except Exception as e:
                self.log("reconcile error", t.get("coin"), type(e).__name__, e)
                has_stop = bool(t.get("stop_id")) and t["stop_id"] in ctx["OID"]
                self._alert(t, f"⚠️ {t.get('coin')}: could not check the trade on Kraken ({type(e).__name__}). Retrying every minute. "
                               + ("Its stop is on Kraken." if has_stop else "Its stop is NOT confirmed — please check Kraken."))
        mine = {t["sym"] for t in trades}
        for sym, pos in P.items():
            if sym not in mine and sym not in self.warned:
                self.warned.add(sym)
                self.tg(f"ℹ️ Kraken shows a {pos.get('side')} position in {sym} that the bot did not open. The bot leaves it alone.")
        ids_by_sym = {}
        for t in trades: ids_by_sym.setdefault(t["sym"], set()).add(str(t.get("id")))
        for o in O:                                    # our leftover orders: no bot trade on the symbol, or an older trade's
            c = str(o.get("cliOrdId", ""))
            if not c.startswith(PREFIX): continue
            parts = c.split("-")
            owner = parts[1] if len(parts) > 2 and c.startswith(PREFIX + "-") else None
            if o["symbol"] not in mine or (owner and owner not in ids_by_sym[o["symbol"]]):
                self._cancel(o["order_id"])

    def _fills(self, ctx):
        """All fills back to the oldest tracked trade, from a cache that only fetches what is new: normally one page
        (100 newest) per call; older pages only to close a gap, with an inclusive time boundary and de-duplication."""
        if ctx["fills"] is None:
            since = ctx.get("since", 0)
            page = self.p.fills(); new = list(page)
            known = self.fill_cache
            def covered(pg):                                   # page reaches into what we already have, or past 'since'
                return len(pg) < 100 or any(f["fill_id"] in known for f in pg) or _ts(pg[-1]["fillTime"]) < since
            n = 0
            while not covered(page) and n < 19:
                n += 1; time.sleep(1.2 if n > 1 else 0)          # stay far below Kraken's rate limit (25 units/page)
                oldest = page[-1]["fillTime"]
                bound = datetime.fromtimestamp(_ts(oldest) + 0.001, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                page = self.p.fills(bound); new += page        # +1 ms: fills sharing the oldest timestamp are not skipped
            for f in new: known[f["fill_id"]] = f
            for fid in [k for k, f in known.items() if _ts(f["fillTime"]) < since - 86400]: known.pop(fid)
            ctx["fills"] = sorted(known.values(), key=lambda f: _ts(f["fillTime"]), reverse=True)
        return ctx["fills"]

    def _one(self, t, now, ctx, close_cb, update_cb):
        d = 1 if t["side"] == "LONG" else -1
        pos = ctx["P"].get(t["sym"])
        if t.get("status") == "opening" and pos and pos.get("side") != ("long" if d == 1 else "short") and now - t["opened"] > 180:
            update_cb(t, status="void"); return
        if pos and pos.get("side") != ("long" if d == 1 else "short"):
            self._alert(t, f"⚠️ {t['coin']}: Kraken shows the opposite side in {t['sym']}. The bot does not touch it; please check Kraken.")
            return
        if t.get("status") == "opening":
            if pos:
                size, px = float(pos["size"]), float(pos["price"])
                update_cb(t, status="open", size=size, orig_size=size, entry=px); t.update(status="open", size=size, orig_size=size, entry=px)
                self.tg(f"🔁 {t['coin']}: entry confirmed on Kraken ({size:g} at {fmtp(px)}). Checking stop and target.")
            else:
                F = [f for f in self._fills(ctx) if t.get("cid") and f.get("cliOrdId") == t.get("cid")]
                if F:                                  # it was filled and is already flat again (e.g. stopped while the bot was down)
                    n = sum(float(f["size"]) for f in F); px = sum(float(f["size"]) * float(f["price"]) for f in F) / n
                    update_cb(t, status="open", size=n, orig_size=n, entry=px); t.update(status="open", size=n, orig_size=n, entry=px)
                else:
                    self.gone[t["id"]] = self.gone.get(t["id"], 0) + 1
                    if now - t["opened"] < 180 or self.gone[t["id"]] < 3: return
                    if t.get("exit_reason") == "reported_filled":      # Kraken said filled: never drop it silently
                        self._alert(t, f"⚠️ {t['coin']}: Kraken reported the entry as filled, but no position or fill is visible yet. The trade stays tracked; please check Kraken.")
                        return
                    try: s = self.p.order_status(cli_ord_id=t.get("cid"))
                    except Exception: return                            # can't verify -> keep waiting
                    if s in ("ENTERED_BOOK", "TRIGGER_PLACED"): return
                    update_cb(t, status="void"); self.gone.pop(t["id"], None); return
        if pos:
            self.gone.pop(t["id"], None)
            size = float(pos["size"])
            if abs(size - (t.get("size") or 0)) > TOL: update_cb(t, size=size); t["size"] = size
            # stop: keep / adopt / place; never leave the position unprotected
            state = self._stop_state(t) if (not t.get("stop_id") or t["stop_id"] not in ctx["OID"]) else "listed"
            if state == "alive":
                pass                                    # Kraken confirms the stop is active even if the list does not show it
            elif state != "listed":
                own = self._mine(ctx["O"], t, "s")
                if own:
                    update_cb(t, stop_id=own[0]["order_id"]); t["stop_id"] = own[0]["order_id"]
                    for o in own[1:]: self._cancel(o["order_id"])
                elif state == "unknown" and now - self.placed.get(t["id"], 0) < 300:   # can't verify: max one new stop per 5 min
                    self._alert(t, f"⚠️ {t['coin']}: the stop is not visible on Kraken; a new one was placed less than 5 minutes ago. Waiting before placing another. Please check Kraken.", every=900)
                else:
                    self.placed[t["id"]] = now
                    try: sid = self._protect(t, "s", size)
                    except Exception as e:                  # stop can't even be attempted: close instead of staying unprotected
                        self.log("stop placement error", e); sid = None
                    if sid:
                        update_cb(t, stop_id=sid); t["stop_id"] = sid
                        self._alert(t, f"🔁 {t['coin']}: stop order placed on Kraken again.", every=600)
                    else:
                        n, px = self._flatten(t, size, "y")
                        update_cb(t, exit_reason="closed")
                        self._alert(t, f"🚨 {t['coin']}: no stop possible, closing at market ({n:g} of {size:g} filled). Retrying every minute until flat.", every=600)
                        return
            if now >= t["deadline"]:                    # time limit: cancel the target, keep the stop until flat
                if t.get("tp_id") and t["tp_id"] in ctx["OID"]: self._cancel(t["tp_id"])
                update_cb(t, exit_reason="time exit")
                n, px = self._flatten(t, size, "z")
                if not full(n, size):
                    self._alert(t, f"⏱ {t['coin']}: time limit — closed {n:g} of {size:g} so far; the rest is retried every minute (stop stays on Kraken).", every=600)
                return
            if not t.get("tp_id") or t["tp_id"] not in ctx["OID"]:
                own = self._mine(ctx["O"], t, "t")
                if own:
                    update_cb(t, tp_id=own[0]["order_id"])
                    for o in own[1:]: self._cancel(o["order_id"])
                else:
                    tid = self._protect(t, "t", size)
                    if tid: update_cb(t, tp_id=tid)
            return
        # Kraken shows no position. Closed ONLY when Kraken's closing fills add up to the whole position; an empty or
        # glitching positions answer alone never closes a trade or removes its stop.
        self.gone[t["id"]] = self.gone.get(t["id"], 0) + 1
        if self.gone[t["id"]] < 2: return
        F = [f for f in self._fills(ctx) if f["symbol"] == t["sym"] and f["side"] == ("sell" if d == 1 else "buy")
             and _ts(f["fillTime"]) >= t["opened"] - 30 and f.get("cliOrdId") != t.get("cid")]
        ids = {f["order_id"] for f in F}; types = {f.get("fillType") for f in F}
        n = sum(float(f["size"]) for f in F)
        px = sum(float(f["size"]) * float(f["price"]) for f in F) / n if n else None
        orig = t.get("orig_size") or t.get("size") or 0
        if not full(n, orig):
            if not t.get("stop_id") or t["stop_id"] not in ctx["OID"]:          # a reduce-only stop is harmless if flat
                own = self._mine(ctx["O"], t, "s")
                if own: update_cb(t, stop_id=own[0]["order_id"])
                else:
                    sid = self._protect(t, "s", t.get("size") or orig)
                    if sid: update_cb(t, stop_id=sid)
            if self.gone[t["id"]] >= 5:
                self._alert(t, f"⚠️ {t['coin']}: Kraken shows no position but the closing fills ({n:g} of {orig:g}) do not confirm the exit. The trade stays tracked with its stop; please check Kraken.")
            return
        if types & {"liquidation", "partialLiquidation"}: st = "liquidated"
        elif t.get("stop_id") in ids and t.get("tp_id") in ids: st = "target, then stopped"
        elif t.get("stop_id") in ids: st = "stopped"
        elif t.get("tp_id") in ids: st = "target"
        else: st = t.get("exit_reason") or "closed"
        when = max([_ts(f["fillTime"]) for f in F], default=now)
        for oid in (t.get("tp_id"), t.get("stop_id")):
            if oid: self._cancel(oid)
        self.gone.pop(t["id"], None)
        close_cb(t, st, px, when, n)                                    # P&L on everything that was closed

    def _stop_state(self, t):
        """'alive' / 'gone' / 'unknown' for the trade's last stop, asked directly from Kraken."""
        if not t.get("stop_id"): return "gone"
        try: s = self.p.order_status(t["stop_id"])
        except Exception: return "unknown"
        if s in ("TRIGGER_PLACED", "ENTERED_BOOK"): return "alive"
        return "gone" if s in GONE else "unknown"

    def _cancel(self, oid):
        try: self.p.cancel_order(oid)
        except Exception as e: self.log("cancel failed", oid, e)

    def close_all(self, trades, update_cb):
        """Emergency: cancel targets, close every bot position at market (stops stay until flat).
        Exits are recorded by reconcile once Kraken's fills confirm them; the caller keeps retrying until no trade is open."""
        P = {p["symbol"]: p for p in self.p.open_positions()}
        flat = True
        for t in trades:
            try:
                pos = P.get(t["sym"])
                if not pos: continue
                if t.get("tp_id"): self._cancel(t["tp_id"])
                update_cb(t, exit_reason="closed")
                size = float(pos["size"]); n, px = self._flatten(t, size, "c")
                if not full(n, size): flat = False
            except Exception as e:
                flat = False; self.log("closeall error", t.get("coin"), e)
        return flat
