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


def cid_of(x): return str(x.get("cliOrdId") or x.get("cli_ord_id") or "")


def fmtp(p): return f"{p:.6g}" if p else "–"


def full(n, size): return n >= size * (1 - 1e-6) - TOL


class Live:
    def __init__(self, priv, log, tg, max_slip=0.005):
        self.p, self.log, self.tg, self.max_slip = priv, log, tg, max_slip
        self.warned, self.gone, self.alerted, self.placed, self.fill_cache, self.used = set(), {}, {}, {}, {}, set()
        self.manual = {}                    # symbol -> last time Kraken showed a position there that is not (only) the bot's
        self.listed, self.osfail, self.flat_since = {}, {}, {}   # trade id -> stop seen in openorders last check; order-status failures
        self.is_closed = lambda tid: False  # set by bot.py: True if the DB knows this trade id as finished
        self.mark_sent = lambda t: None     # set by bot.py: records in the DB that the entry order is about to be sent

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

    def _protect(self, t, which, size, _retry=False):
        """Place the reduce-only stop ('s') or target ('t'). Returns order_id, or None if Kraken rejected it."""
        tick = float(self.ins(t["sym"])["tickSize"]); d = 1 if t["side"] == "LONG" else -1
        opp = "sell" if d == 1 else "buy"
        if which == "s":
            px = round_price(t["stop"], tick, up=(d == -1))
            r = self.p.send_order(orderType="stp", symbol=t["sym"], side=opp, size=size, stopPrice=px,
                                  triggerSignal="mark", reduceOnly=True, cliOrdId=self.tcid(t, "s"))
        else:
            px = round_price(t["tp"], tick, up=(d == -1))
            r = self.p.send_order(orderType="lmt", symbol=t["sym"], side=opp, size=size, limitPrice=px,
                                  reduceOnly=True, cliOrdId=self.tcid(t, "t"))
        st = self._st(r)
        if st.get("status") in ("invalidPrice", "invalidSize") and not _retry:      # tick/size step may have changed
            kraken._INS["t"] = 0; return self._protect(t, which, round_size(size, self.ins(t["sym"]).get("contractValueTradePrecision", 0)), True)
        if st.get("status") in ("placed", "partiallyFilled", "filled") and st.get("order_id"): return st["order_id"]
        self.log("protective order rejected", t["sym"], which, st.get("status"))
        if which == "t": self._alert(t, f"⚠️ {t.get('coin')}: Kraken did not accept the target order ({st.get('status')}). Retrying every minute; the stop is unaffected.", every=3600)
        return None

    def _flatten(self, t, size, tag):
        """Reduce-only market close. Returns (filled, avg price); may be partial or 0 (mkt has 1% price protection)."""
        d = 1 if t["side"] == "LONG" else -1
        r = self.p.send_order(orderType="mkt", symbol=t["sym"], side="sell" if d == 1 else "buy", size=size,
                              reduceOnly=True, cliOrdId=self.tcid(t, tag))
        return executions(self._st(r))

    def _own_size(self, t, pos):
        """The bot's part of Kraken's position: never more than this trade's own fills (a manual position is never taken over)."""
        k = float(pos["size"]); mine = t.get("orig_size") or t.get("size") or k
        if k > mine * (1 + 1e-6) + TOL:
            self.manual[t["sym"]] = time.time()
            self._alert(t, f"⚠️ {t['coin']}: Kraken shows {k:g} in {t['sym']}, more than the bot's {mine:g}. The bot manages and closes only its own {mine:g}; please check Kraken.")
        return min(k, mine)

    def _closing(self, t, ctx):
        """Closing fills that belong to THIS trade: its own client ids (fm-<id>-...), its stop/target order ids, or fills
        without a bot id (liquidation, manual close) after it opened and not already used by another trade."""
        d = 1 if t["side"] == "LONG" else -1; mine = f"{PREFIX}-{t.get('id')}-"
        out = []
        ent = [_ts(f["fillTime"]) for f in self._fills(ctx) if t.get("cid") and cid_of(f) == t["cid"]]
        t0 = min(ent) if ent else t["opened"] - 1                 # Kraken's time of the entry fill, else the local open time
        for f in self._fills(ctx):
            if f["symbol"] != t["sym"] or f["side"] != ("sell" if d == 1 else "buy"): continue
            c = cid_of(f)
            if f.get("order_id") in (t.get("stop_id"), t.get("tp_id")) and f.get("order_id"): out.append(f); continue
            if c == t.get("cid") or f["fill_id"] in self.used: continue
            if c.startswith(PREFIX):
                if c.startswith(mine): out.append(f)
                continue                                        # another bot trade's fill
            if _ts(f["fillTime"]) < t0: continue
            out.append(f)
        return out

    def _mine(self, O, t, kind):
        """Our open reduce-only orders of this kind on the symbol (adopted instead of placing a duplicate)."""
        want = ("stp", "stop") if kind == "s" else ("lmt",)
        tag = f"{PREFIX}-{t.get('id')}-{kind}-"
        return [o for o in O if o["symbol"] == t["sym"] and o.get("reduceOnly") and str(o.get("orderType")) in want
                and cid_of(o).startswith(tag)]

    # ------------------------------------------------------------------ entry
    def open(self, t, sig, bid, ask, margin, lev, free_margin):
        """t must already be saved with status 'opening' and t['cid'].
        Returns ('open', fields) | ('pending', why) | ('soft', why) | ('skip', why).
        'soft'/'skip' are only returned when nothing is (or remains) open on Kraken."""
        try:
            i = self.ins(t["sym"])
            held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())
            if not held: held = any(p["symbol"] == t["sym"] for p in self.p.open_positions())   # 2nd reading: one empty answer is not enough
        except Exception as e: return "soft", f"Kraken not readable right now ({type(e).__name__})"     # nothing sent yet
        if not held and time.time() - self.manual.get(t["sym"], 0) < 900: held = True     # seen in the last 15 min
        if held: return "skip", "you already hold a position in this market on Kraken (the bot never mixes with it)"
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
        self.mark_sent(t)                                              # from here on a position on this market may be ours
        r = self.p.send_order(orderType="ioc", symbol=t["sym"], side="buy" if d == 1 else "sell", size=size,
                              limitPrice=cap, cliOrdId=t["cid"])          # an exception here leaves the row 'opening'
        st = self._st(r); n, px = executions(st); s = st.get("status")
        if not n:
            if s in ("iocWouldNotExecute", "cancelled"): return "soft", f"price beyond the {self.max_slip * 100:g}% cap ({fmtp(cap)})"
            if s in REJECTED: return "skip", f"Kraken rejected the order: {s}"
            n, px = self._confirm(t, size)                                 # look right away instead of a minute later
            if not n: return "pending", f"Kraken answered '{s}' without fill details; confirming from Kraken"     # placed/filled/unknown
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
            rest = round_size(str(_dec(n) - _dec(cn)), self.ins(t["sym"]).get("contractValueTradePrecision", 0))
            return "open", dict(size=rest, orig_size=n, entry=px, stop_id=None, tp_id=None)
        try: tid = self._protect(t, "t", n)
        except Exception as e: self.log("target placement error", e); tid = None
        if not tid: self.tg(f"⚠️ {t['coin']}: target order not placed yet; retried every minute (the stop is in place).")
        return "open", dict(size=n, orig_size=n, entry=px, stop_id=sid, tp_id=tid)

    def _confirm(self, t, size):
        """Entry answered without fill details: check Kraken's fills (by our client id) and positions for a few seconds.
        The market was verified flat before sending, so a position now is this order's (never more than its size)."""
        for _ in range(3):
            time.sleep(1.5)
            try:
                F = [f for f in self.p.fills() if cid_of(f) == t["cid"]]
                if F:
                    n = sum(float(f["size"]) for f in F); return n, sum(float(f["size"]) * float(f["price"]) for f in F) / n
                p = [p for p in self.p.open_positions() if p["symbol"] == t["sym"]]
                if p: return min(float(p[0]["size"]), size), float(p[0]["price"])
            except Exception as e: self.log("entry confirm error", type(e).__name__)
        return 0, None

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
        for sym in P:
            if sym not in mine: self.manual[sym] = time.time()
        for sym, pos in P.items():
            if sym not in mine and sym not in self.warned:
                self.warned.add(sym)
                self.tg(f"ℹ️ Kraken shows a {pos.get('side')} position in {sym} that the bot did not open. The bot leaves it alone.")
        ids_by_sym = {}
        for t in trades: ids_by_sym.setdefault(t["sym"], set()).add(str(t.get("id")))
        for o in O:                                    # our leftover orders: no bot trade on the symbol, or an older trade's
            c = cid_of(o)
            if not c.startswith(PREFIX): continue
            parts = c.split("-")
            owner = parts[1] if len(parts) > 2 and c.startswith(PREFIX + "-") else None
            if owner and owner in ids_by_sym.get(o["symbol"], ()): continue          # belongs to a tracked trade
            if o["symbol"] not in P or (owner and self.is_closed(owner)):
                self._cancel(o["order_id"])            # flat market (protects nothing) or the trade is known finished
            elif ("unknown", o["order_id"]) not in self.warned:                   # DB doesn't know it: never remove a stop
                self.warned.add(("unknown", o["order_id"]))
                self.tg(f"⚠️ Kraken has a bot order ({c}) on a position in {o['symbol']} that the bot's database does not know "
                        f"(restored or replaced database, or a second bot?). It is kept, not cancelled. Please check Kraken and the server.")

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
        if t.get("status") == "open" and t.get("cid"):  # Kraken's entry fills are the true trade size (an adoption from the
            E = [f for f in self._fills(ctx) if cid_of(f) == t["cid"]]          # position alone may have seen only a remainder)
            if E:
                n = sum(float(f["size"]) for f in E)
                if abs(n - (t.get("orig_size") or 0)) > TOL:
                    px = sum(float(f["size"]) * float(f["price"]) for f in E) / n
                    update_cb(t, orig_size=n, entry=px); t.update(orig_size=n, entry=px)
        else: E = None
        if t.get("status") == "open" and pos and (E or not t.get("cid")):   # its own exits may already be complete
            F = [f for f in self._closing(t, ctx) if self._own(t, f)]
            if F and full(sum(float(f["size"]) for f in F), t.get("orig_size") or t.get("size") or 0):
                return self._finish(t, F, now, close_cb)
        if t.get("status") == "opening" and pos and pos.get("side") != ("long" if d == 1 else "short") and now - t["opened"] > 180:
            update_cb(t, status="void"); return
        if pos and pos.get("side") != ("long" if d == 1 else "short"):
            self._alert(t, f"⚠️ {t['coin']}: Kraken shows the opposite side in {t['sym']}. The bot does not touch it; please check Kraken.")
            return
        if t.get("status") == "opening":
            if pos:
                F = [f for f in self._fills(ctx) if t.get("cid") and cid_of(f) == t.get("cid")]
                if not F and t.get("exit_reason") not in ("sent", "reported_filled"):   # entry never sent: not our position
                    update_cb(t, status="void"); self.manual[t["sym"]] = time.time()
                    self.tg(f"ℹ️ {t['coin']}: the bot stopped before sending its entry; the {pos.get('side')} position in {t['sym']} is not the bot's and is left alone.")
                    return
                if F:
                    size = sum(float(f["size"]) for f in F); px = sum(float(f["size"]) * float(f["price"]) for f in F) / size
                else:                                   # fills not visible yet: at most what the capped IOC could have bought
                    px = float(pos["price"]); cap = t["margin"] * t["lev"] / (px * (1 - 2 * self.max_slip))
                    size = min(float(pos["size"]), cap)
                update_cb(t, status="open", size=size, orig_size=size, entry=px, exit_reason=None)
                t.update(status="open", size=size, orig_size=size, entry=px, exit_reason=None)
                self.tg(f"🔁 {t['coin']}: entry confirmed on Kraken ({size:g} at {fmtp(px)}). Checking stop and target.")
            else:
                F = [f for f in self._fills(ctx) if t.get("cid") and cid_of(f) == t.get("cid")]
                if F:                                  # it was filled and is already flat again (e.g. stopped while the bot was down)
                    n = sum(float(f["size"]) for f in F); px = sum(float(f["size"]) * float(f["price"]) for f in F) / n
                    update_cb(t, status="open", size=n, orig_size=n, entry=px, exit_reason=None)
                    t.update(status="open", size=n, orig_size=n, entry=px, exit_reason=None)
                else:
                    self.gone[t["id"]] = self.gone.get(t["id"], 0) + 1
                    if now - t["opened"] < 180 or self.gone[t["id"]] < 3: return
                    rep = t.get("exit_reason") == "reported_filled"
                    if rep and now - t["opened"] < 900:                 # Kraken said filled: wait up to 15 min for proof
                        self._alert(t, f"⚠️ {t['coin']}: Kraken answered the entry without fill details, and no position or fill is visible yet. Still checking.")
                        return
                    try: s = self.p.order_status(cli_ord_id=t.get("cid")); self.osfail.pop(t["id"], None)
                    except Exception as e:                              # can't verify -> keep waiting, tell the user if it lasts
                        self.osfail[t["id"]] = self.osfail.get(t["id"], 0) + 1
                        if self.osfail[t["id"]] >= 10: self._alert(t, f"⚠️ {t['coin']}: the entry can't be verified on Kraken ({type(e).__name__}); it keeps a slot until it can. Please check Kraken.")
                        return
                    if s in ("ENTERED_BOOK", "TRIGGER_PLACED"): return
                    update_cb(t, status="void"); self.gone.pop(t["id"], None)
                    if rep: self.tg(f"ℹ️ {t['coin']}: no position, fill or open order on Kraken after 15 minutes, so the entry did not happen. Slot freed.")
                    return
        if pos:
            self.gone.pop(t["id"], None); self.flat_since.pop(t["id"], None)
            size = self._own_size(t, pos)
            if float(pos["size"]) > size + TOL:                 # a manual position remains: the bot's part may already be closed
                F = self._closing(t, ctx)
                if full(sum(float(f["size"]) for f in F), t.get("orig_size") or size): return self._finish(t, F, now, close_cb)
            if abs(size - (t.get("size") or 0)) > TOL: update_cb(t, size=size); t["size"] = size
            # stop: keep / adopt / place; never leave the position unprotected
            state = self._stop_state(t) if (not t.get("stop_id") or t["stop_id"] not in ctx["OID"]) else "listed"
            if state == "unknown" and self.listed.get(t["id"]): state = "gone"     # was listed a minute ago: consumed, re-place now
            self.listed[t["id"]] = state in ("listed", "alive")
            if state == "listed":                               # listed but smaller than the position -> replace it
                so = ctx["OID"][t["stop_id"]]; ss = float(so.get("unfilledSize", so.get("size", size)) or size)
                if ss < size * (1 - 1e-6) - TOL:
                    try: sid = self._protect(t, "s", size)
                    except Exception as e: self.log("stop resize error", e); sid = None
                    if sid: self._cancel(t["stop_id"]); update_cb(t, stop_id=sid); t["stop_id"] = sid
            if state == "alive":
                pass                                    # Kraken confirms the stop is active even if the list does not show it
            elif state != "listed":
                own = self._mine(ctx["O"], t, "s")
                if own:
                    update_cb(t, stop_id=own[0]["order_id"]); t["stop_id"] = own[0]["order_id"]
                    for o in own[1:]: self._cancel(o["order_id"])
                elif state == "unknown" and now - self.placed.get(t["id"], 0) < 300:   # can't verify: max one new stop per 5 min
                    self._alert(t, f"⚠️ {t['coin']}: the stop is not visible on Kraken; a new one was tried less than 5 minutes ago. Waiting before placing another. Please check Kraken.", every=900)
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
        F = self._closing(t, ctx)
        n = sum(float(f["size"]) for f in F)
        orig = t.get("orig_size") or t.get("size") or 0
        self.flat_since.setdefault(t["id"], now)
        if not full(n, orig) and now - self.flat_since[t["id"]] >= 6 * 3600:   # flat 6 h and the market no longer exists: settled
            try: gone_mkt = t["sym"] not in kraken.instruments()
            except Exception: gone_mkt = False
            if gone_mkt:
                self.tg(f"⚠️ {t['coin']}: {t['sym']} no longer exists on Kraken and the position is gone; recorded as settled. Check Kraken for the settlement amount.")
                self.gone.pop(t["id"], None); close_cb(t, "closed", None, now, orig); return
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
        self._finish(t, F, now, close_cb)

    def _own(self, t, f):
        return cid_of(f).startswith(f"{PREFIX}-{t.get('id')}-") or bool(f.get("order_id") and f.get("order_id") in (t.get("stop_id"), t.get("tp_id")))

    def _finish(self, t, F, now, close_cb):
        orig = t.get("orig_size") or t.get("size") or 0
        own = lambda f: self._own(t, f)
        take, n, v = [], 0.0, 0.0
        for f in sorted(F, key=lambda f: (not own(f), _ts(f["fillTime"]))):      # the trade's own fills first
            q = min(float(f["size"]), orig - n) if orig else float(f["size"])
            if q <= TOL: break
            take.append(f); n += q; v += q * float(f["price"])
        F = take; px = v / n
        ids = {f["order_id"] for f in F}; types = {f.get("fillType") for f in F}
        if types & {"liquidation", "partialLiquidation"}: st = "liquidated"
        else:
            stop = any(f.get("order_id") == t.get("stop_id") or "-s-" in cid_of(f) for f in F)
            tgt = [f for f in F if f.get("order_id") == t.get("tp_id") or "-t-" in cid_of(f)]
            other = t.get("exit_reason") if t.get("exit_reason") in ("time exit", "closed") else "closed"
            if stop and tgt: st = "target, then stopped"
            elif stop: st = "stopped"
            elif tgt and len(tgt) == len(F): st = "target"
            else: st = other
        when = max([_ts(f["fillTime"]) for f in F], default=now)
        for oid in (t.get("tp_id"), t.get("stop_id")):
            if oid: self._cancel(oid)
        self.gone.pop(t["id"], None); self.used.update(f["fill_id"] for f in F)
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
                size = self._own_size(t, pos); n, px = self._flatten(t, size, "c")
                if not full(n, size): flat = False
            except Exception as e:
                flat = False; self.log("closeall error", t.get("coin"), e)
        return flat
