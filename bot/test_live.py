# Simulated-exchange tests for live.py (run: python3 bot/test_live.py). Never touches Kraken.
import os, sys, time, uuid
os.environ.update(MODE="live", KRAKEN_KEY="k", KRAKEN_SECRET="c2VjcmV0", BOT_DB="/tmp/lt.db", MARGIN="100", LEVERAGE="2", START_BALANCE="600")
if os.path.exists("/tmp/lt.db"): os.remove("/tmp/lt.db")
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, os.path.dirname(HERE)); sys.path.insert(0, HERE)
import kraken
INS = {"PF_WIFUSD": dict(symbol="PF_WIFUSD", tickSize=0.0001, contractValueTradePrecision=0, tradeable=True),
       "PF_XBTUSD": dict(symbol="PF_XBTUSD", tickSize=1, contractValueTradePrecision=4, tradeable=True),
       "PF_PEPEUSD": dict(symbol="PF_PEPEUSD", tickSize=0.00000001, contractValueTradePrecision=-3, tradeable=True),
       "PF_SOLUSD": dict(symbol="PF_SOLUSD", tickSize=0.01, contractValueTradePrecision=2, tradeable=True),
       "PF_ETHUSD": dict(symbol="PF_ETHUSD", tickSize=0.1, contractValueTradePrecision=3, tradeable=True)}
kraken.instruments = lambda: INS
kraken.tickers = lambda: {s_: dict(last=p["last"], markPrice=p["last"], bid=p["bid"], ask=p["ask"]) for s_, p in F.px.items()}   # the simulated market, never the real API
CLOCK = {"t": 1_800_000_000.0}
iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(round((ts % 1) * 1000)):03d}Z"
class Fake:
    def __init__(s):
        s.pos, s.orders, s.FL, s.px, s.lev, s.calls = {}, {}, [], {}, {}, []
        s.reject_stop = s.partial = s.mkt_fill = s.empty_pos_once = s.no_events = s.raise_after_stop = False
        s.raise_for = None; s.free = 10_000
    def wallet_usd(s): return dict(balance=s.free, available=s.free, raw_keys=["flex"])
    def set_leverage(s, sym, lev): s.lev[sym] = lev; return {"result": "success"}
    def _fill(s, sym, side, size, price, oid, cid, ftype):
        s.FL.insert(0, dict(fill_id=str(uuid.uuid4()), order_id=oid, symbol=sym, side=side, size=size, price=price, fillTime=iso(CLOCK["t"]), fillType=ftype, cliOrdId=cid))
        p = s.pos.get(sym); d = 1 if side == "buy" else -1
        if p is None: s.pos[sym] = dict(symbol=sym, side="long" if d == 1 else "short", size=size, price=price); return
        if (1 if p["side"] == "long" else -1) == d: p["price"] = (p["price"] * p["size"] + price * size) / (p["size"] + size); p["size"] += size
        else:
            p["size"] = round(p["size"] - size, 10)
            if p["size"] <= 1e-12: del s.pos[sym]
    def send_order(s, **o):
        if s.raise_for and s.raise_for(o): raise TimeoutError("simulated network timeout")
        s.calls.append(o); oid = str(uuid.uuid4()); sym = o["symbol"]; size = float(o["size"]); side = o["side"]; ro = o.get("reduceOnly") in (True, "true")
        ok = lambda st, ev=(): {"result": "success", "sendStatus": {"status": st, "order_id": oid, "orderEvents": list(ev)}}
        if o["orderType"] in ("ioc", "mkt"):
            mk = s.px[sym]; price = mk["ask"] if side == "buy" else mk["bid"]
            if ro:
                p = s.pos.get(sym)
                if not p: return ok("wouldNotReducePosition")
                size = min(size, p["size"])
            if o["orderType"] == "ioc" and ((side == "buy" and price > float(o["limitPrice"])) or (side == "sell" and price < float(o["limitPrice"]))): return ok("iocWouldNotExecute")
            if o["orderType"] == "mkt" and s.mkt_fill is not False:
                size = min(size, s.mkt_fill)
                if size <= 0: return ok("cancelled")
            if s.partial and o["orderType"] == "ioc": size = s.partial
            s._fill(sym, side, size, price, oid, o.get("cliOrdId"), "taker")
            if s.no_events and o["orderType"] == "ioc": return ok(s.no_events if isinstance(s.no_events, str) else "filled")
            return ok("placed", [{"type": "EXECUTION", "price": price, "amount": size}])     # Kraken's documented example: 'placed' + EXECUTION
        if o["orderType"] == "stp" and s.reject_stop: return ok("invalidPrice")
        s.orders[oid] = dict(o, order_id=oid, size=size, reduceOnly=ro)
        if o["orderType"] == "stp" and s.raise_after_stop: raise TimeoutError("timeout after the order reached Kraken")
        return ok("placed", [{"type": "PLACE"}])
    def cancel_order(s, oid): return {"result": "success", "cancelStatus": {"status": "cancelled" if s.orders.pop(oid, None) else "notFound"}}
    def open_positions(s):
        if s.empty_pos_once: s.empty_pos_once = (s.empty_pos_once - 1) if isinstance(s.empty_pos_once, int) and s.empty_pos_once is not True else False; return []
        return [dict(p) for p in s.pos.values()]
    def open_orders(s):     # real field names: orderType 'stop' for stops, unfilledSize instead of size
        return [dict({k: v for k, v in o.items() if k != "size"}, orderType="stop" if o["orderType"] == "stp" else o["orderType"], unfilledSize=o["size"]) for o in s.orders.values()]
    def order_status(s, order_id=None, cli_ord_id=None):
        if order_id: return ("TRIGGER_PLACED" if s.orders[order_id]["orderType"] == "stp" else "ENTERED_BOOK") if order_id in s.orders else None   # None: >5 s old
        return None
    def fills(s, last=None):  # 100 per page, newest first, strictly before lastFillTime
        L = sorted(s.FL, key=lambda f: f["fillTime"], reverse=True)
        if last is not None: L = [f for f in L if f["fillTime"] < last]
        s.fill_calls = getattr(s, "fill_calls", 0) + 1
        return L[:100]
    def move(s, sym, last, liquidate=False):
        s.px[sym] = dict(bid=last, ask=last, last=last)
        if liquidate and sym in s.pos:
            p = s.pos[sym]; s._fill(sym, "sell" if p["side"] == "long" else "buy", p["size"], last, "liq", None, "liquidation"); return
        for oid, o in list(s.orders.items()):
            p = s.pos.get(sym)
            if o["symbol"] != sym or oid not in s.orders or not p: continue
            hit = (o["orderType"] == "stp" and ((o["side"] == "sell" and last <= float(o["stopPrice"])) or (o["side"] == "buy" and last >= float(o["stopPrice"])))) or \
                  (o["orderType"] == "lmt" and ((o["side"] == "sell" and last >= float(o["limitPrice"])) or (o["side"] == "buy" and last <= float(o["limitPrice"]))))
            if hit:
                del s.orders[oid]
                s._fill(sym, o["side"], min(o["size"], p["size"]), float(o["limitPrice"]) if o["orderType"] == "lmt" else last, oid, o.get("cliOrdId"), "maker" if o["orderType"] == "lmt" else "taker")
import bot, scanner3, live
bot.NEAR_LOW = 0; bot.DOUBLE_BOTTOM = False   # filter tested separately below; the fake exchange has no candle history
F = Fake(); bot.LIVE.p = F
MSG = []; bot.tg = lambda m: MSG.append(m); bot.LIVE.tg = bot.tg
bot.time.time = lambda: CLOCK["t"]; live.time.time = lambda: CLOCK["t"]
ok = True
def check(n, c):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + n)
def sig(base, sym, kind, side, e, tp, st, ac, hold=5):
    return {"results": [dict(base=base, sym=sym, spread=0.001, vol=5e6, setups=[dict(state="enter", kind=kind, name=kind, side=side, entry=e, tp=tp, stop=st, hold=hold, warn=[], at_close=ac)])]}
def T(sym): return {sym: F.px[sym]}
def step(dt=60, n=1):
    for _ in range(n):
        CLOCK["t"] += dt; bot.live_step()
def trade(coin): r = bot.con.execute("SELECT * FROM trades WHERE coin=? ORDER BY id DESC", (coin,)).fetchone(); return dict(r) if r else None
def stops(sym): return [o for o in F.orders.values() if o["symbol"] == sym and o["orderType"] == "stp"]
def reset():
    for d_ in (bot.LIVE.mem, bot.LIVE.alerted, bot.LIVE.fill_cache, bot.LIVE.flatread): d_.clear()
    bot.LIVE.warned.clear(); bot.LIVE.last_fetch = 0; bot.LIVE.noted = None; bot.kv("noted", "")
    for a_ in ("order_status", "open_orders", "open_positions", "fills", "cancel_order", "send_order"): F.__dict__.pop(a_, None)
    bot.CLOSEALL.clear(); bot.kv("paused", "0"); F.__init__(); bot.LIVE.p = F; bot.con.execute("DELETE FROM trades"); bot.con.execute("DELETE FROM seen"); bot.PENDING.clear(); bot.SOFT.clear()
A = iter(range(1000, 9999))

print("--- normal operation")
F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
t = trade("WIF"); e = [c for c in F.calls if c["orderType"] == "ioc"][0]; st = stops("PF_WIFUSD"); tp = [o for o in F.orders.values() if o["orderType"] == "lmt"]
check("entry: IOC sell capped at 0.1320 (signal −0.5%), client id stored before sending", e["side"] == "sell" and float(e["limitPrice"]) == 0.132 and e["cliOrdId"] == t["cid"])
check("isolated 2x leverage set", F.lev.get("PF_WIFUSD") == 2)
check(f"size 200 USD / 0.1330 = {t['size']:g}", t["size"] == 1503 and t["status"] == "open")
check("stop: reduce-only buy stp 0.1423 (rounded up), trigger mark", len(st) == 1 and float(st[0]["stopPrice"]) == 0.1423 and st[0]["reduceOnly"] and st[0]["triggerSignal"] == "mark")
check("target: reduce-only buy limit 0.1273", len(tp) == 1 and float(tp[0]["limitPrice"]) == 0.1273 and tp[0]["reduceOnly"])
F.move("PF_WIFUSD", 0.1270); step(); t = trade("WIF")
check("one reading without position does not close yet", t["status"] == "open")
step(); t = trade("WIF")
check("second reading: recorded as 'target', stop cancelled", t["status"] == "target" and t["exit"] == 0.1273 and not F.orders)
exp = 1503 * 0.1330 * ((0.1330 - 0.1273) / 0.1330 - 0.0005 - 0.0002 - 0.0003 * (t["closed"] - t["opened"]) / 86400)
check(f"P&L {t['pnl']:+.2f} USD matches the fills", abs(t["pnl"] - round(exp, 2)) < 0.011)
F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("long size 200/150.05 = 1.33 (2 decimals)", trade("SOL")["size"] == 1.33)
F.move("PF_SOLUSD", 112.0); step(n=2); check("stop → 'stopped', target cancelled", trade("SOL")["status"] == "stopped" and not F.orders)
F.px["PF_XBTUSD"] = dict(bid=60500, ask=60510, last=60500); s4 = sig("BTC", "PF_XBTUSD", "trend", "LONG", 60000, 61200, 45000, next(A))
n0 = len(MSG); bot.open_entries(s4, T("PF_XBTUSD")); bot.open_entries(s4, T("PF_XBTUSD"))
check("price beyond cap: nothing on Kraken, no row, told once", "PF_XBTUSD" not in F.pos and trade("BTC") is None and len(MSG) - n0 == 1)
F.px["PF_XBTUSD"] = dict(bid=60100, ask=60110, last=60100); bot.open_entries(s4, T("PF_XBTUSD"))
check("entered once back in range: 0.0033 BTC", trade("BTC")["status"] == "open" and trade("BTC")["size"] == 0.0033)
CLOCK["t"] += 5 * 86400; F.px["PF_XBTUSD"] = dict(bid=60300, ask=60310, last=60300); step()
check("time limit: target cancelled, market close sent, stop kept until flat", "PF_XBTUSD" not in F.pos and len(stops("PF_XBTUSD")) == 1)
step(n=2); t = trade("BTC"); check("time exit recorded after Kraken shows flat; stop then cancelled", t["status"] == "time exit" and t["exit"] == 60300 and not F.orders)

print("--- review findings")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
CLOCK["t"] += 5 * 86400; F.mkt_fill = 0.5; step()
check("C1 partial close at time limit: 0.83 left, trade still open, stop still on Kraken", F.pos["PF_SOLUSD"]["size"] == 0.83 and trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
F.mkt_fill = 0; step()
check("C1 zero fill: trade open, stop kept, size 0.83 tracked", trade("SOL")["size"] == 0.83 and len(stops("PF_SOLUSD")) == 1)
F.mkt_fill = False; step(n=3)
check("C1 later full close → 'time exit'", trade("SOL")["status"] == "time exit" and "PF_SOLUSD" not in F.pos and not F.orders)
reset(); F.reject_stop = True; F.mkt_fill = 0.5; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
t = trade("SOL"); check("C2 stop rejected + partial emergency close: row KEPT with the rest (0.83) and an alarm", t and t["status"] == "open" and t["size"] == 0.83 and any("emergency close filled only" in m for m in MSG))
F.mkt_fill = False; step(); step(n=2)
check("C2 next minute: closes the rest, then recorded closed", trade("SOL")["status"] == "closed" and "PF_SOLUSD" not in F.pos)
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), {**T("PF_SOLUSD")})
F.mkt_fill = 0; bot.CLOSEALL.set(); step()
check("C3 close-all rejected by Kraken: trades stay open, stops stay, close-all retried", trade("WIF")["status"] == "open" and trade("SOL")["status"] == "open" and len(stops("PF_WIFUSD")) == 1 and bot.CLOSEALL.is_set())
F.mkt_fill = False; step(); step(n=2)
check("C3 next minute: everything closed and recorded", not F.pos and bot.open_trades() == [] and not bot.CLOSEALL.is_set() and trade("WIF")["status"] == "closed")
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.empty_pos_once = True; step(); step()
check("C4 one empty positions answer: nothing closed, stops untouched", trade("WIF")["status"] == "open" and trade("SOL")["status"] == "open" and len(stops("PF_WIFUSD")) == 1 and len(stops("PF_SOLUSD")) == 1)
F.orders.pop(trade("WIF")["stop_id"]); F.raise_for = lambda o: o["symbol"] == "PF_SOLUSD"; F.orders.pop(trade("SOL")["tp_id"]); step()
check("I1 error on SOL does not stop the WIF check: WIF stop re-placed", len(stops("PF_WIFUSD")) == 1 and trade("WIF")["stop_id"] == stops("PF_WIFUSD")[0]["order_id"])
F.raise_for = None
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode,cid) VALUES('o1','ETH','PF_ETHUSD','trend','trend','LONG',1,1,2,0.5,0.5,100,2,?,?,?,'opening','live','fmzz')", (int(CLOCK["t"]),) * 3)
try: txt = bot.trades_text(); st_ = bot.status_text({}); crash = False
except Exception: crash = True
check("I2 /trades and /status work while an entry is unconfirmed", not crash)
bot.con.execute("DELETE FROM trades WHERE key='o1'")
reset(); F.pos["PF_SOLUSD"] = dict(symbol="PF_SOLUSD", side="short", size=5, price=150); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("I3 your own position in the market → bot does not enter", trade("SOL") is None and F.pos["PF_SOLUSD"]["size"] == 5 and not [c for c in F.calls if c["orderType"] == "ioc"])
reset(); F.no_events = True; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("I4 fill reported without events: confirmed within seconds from Kraken, stop placed at once", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
F.no_events = False; step()
check("I4 next minute: adopted from positions, stop + target placed", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1 and len(F.orders) == 2)
reset(); F.raise_after_stop = True; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.raise_after_stop = False; step()
check("I5 timeout after the stop reached Kraken: existing stop adopted, no duplicate", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1 and trade("SOL")["stop_id"] == stops("PF_SOLUSD")[0]["order_id"])
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0); F.raise_for = lambda o: o["orderType"] == "ioc"
try: bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
except Exception: pass
F.raise_for = None; cid = trade("SOL")["cid"]
F._fill("PF_SOLUSD", "buy", 1.33, 150.05, "e1", cid, "taker"); CLOCK["t"] += 600; F._fill("PF_SOLUSD", "sell", 1.33, 112.0, "s1", "manual-stop", "taker"); step(n=3)
t = trade("SOL"); check(f"I6 entry + stop while the bot was down: real loss recorded ({t['pnl']:+.2f} USD)", t["status"] == "closed" and t["pnl"] < -45)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0); F.raise_for = lambda o: o["orderType"] == "ioc"
try: bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
except Exception: pass
F.raise_for = None; step(n=4); s4 = trade("SOL")["status"]; step(n=13)
check("timeout before Kraken got the order: kept 15 min (fills may lag), then void, slot freed", s4 == "opening" and trade("SOL")["status"] == "void" and bot.open_trades() == [])
reset(); F.px["PF_PEPEUSD"] = dict(bid=0.00001000, ask=0.00001001, last=0.00001); F.reject_stop = True
bot.open_entries(sig("PEPE", "PF_PEPEUSD", "trend", "LONG", 0.00001, 0.0000102, 0.0000075, next(A)), T("PF_PEPEUSD"))
check("stop rejected + full emergency close → no position, round trip recorded as closed", "PF_PEPEUSD" not in F.pos and trade("PEPE")["status"] == "closed")
check("PEPE size in multiples of 1,000", [c for c in F.calls if c["symbol"] == "PF_PEPEUSD"][0]["size"] % 1000 == 0)
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
F.move("PF_WIFUSD", 0.2, liquidate=True); step(n=2); check("liquidation recognised", trade("WIF")["status"] == "liquidated" and not F.orders)
reset(); F.pos["PF_ETHUSD"] = dict(symbol="PF_ETHUSD", side="long", size=1, price=2000); n0 = len(MSG); step(n=2)
check("unknown position: one note, never touched", "PF_ETHUSD" in F.pos and sum("did not open" in m for m in MSG[n0:]) == 1)
reset(); F.free = 50; F.px["PF_SOLUSD"] = dict(bid=150, ask=150.05, last=150)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("free margin 50 < 100 → skipped, nothing sent", not F.pos and trade("SOL") is None)
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode,pnl,closed) VALUES('L','X','PF_X','trend','trend','LONG',1,1,2,0.5,0.5,100,2,?,?,?,'stopped','live',-400,?)", (int(CLOCK["t"]),) * 4)
bot.loss_guard(); check("daily loss limit pauses new entries", bot.kv("paused") == "1")


print("--- second review findings")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.empty_pos_once = 6; step(n=6)
check("R1 six empty position answers in a row: trade still open, stop + target untouched", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1 and len(F.orders) == 2)
step(n=2); check("R1 after the glitch: still tracked normally", trade("SOL")["status"] == "open" and F.pos["PF_SOLUSD"]["size"] == 1.33)
CLOCK["t"] += 5 * 86400; F.px["PF_SOLUSD"] = dict(bid=149.0, ask=149.05, last=149.0); F.mkt_fill = 0.5; step(); F.mkt_fill = False
F.px["PF_SOLUSD"] = dict(bid=148.0, ask=148.05, last=148.0); step(n=3); t = trade("SOL")
exp = 0.5 * 149 + 0.83 * 148; exp = (exp - 1.33 * 150.05) - 1.33 * 150.05 * 0.0005 - exp * 0.0005 - 1.33 * 150.05 * 0.0003 * (t["closed"] - t["opened"]) / 86400
check(f"R3 P&L over BOTH partial closes: {t['pnl']:+.2f} USD (expected ≈ {exp:+.2f})", t["status"] == "time exit" and abs(t["pnl"] - exp) < 0.15)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
tp = [o for o in F.orders.values() if o["orderType"] == "lmt"][0]; F.pos["PF_SOLUSD"]["size"] = 1.33
F._fill("PF_SOLUSD", "sell", 1.0, 153.0, tp["order_id"], tp["cliOrdId"], "maker"); tp["size"] = 0.33; step()
F.move("PF_SOLUSD", 112.0); step(n=3); t = trade("SOL")
check(f"R3 1.0 at target + 0.33 stopped: P&L uses all 1.33 ({t['pnl']:+.2f} USD, winner part included)", t["status"] == "target, then stopped" and t["pnl"] > -14 and abs(t["pnl"] - ((1.0 * 153 + 0.33 * 112) - 1.33 * 150.05 - 0.4)) < 1.0)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.empty_pos_once = 1; bot.CLOSEALL.set(); step()
check("R2 close-all with an empty positions answer: NOT reported done, retried", bot.CLOSEALL.is_set() and not any("Close-all done" in m for m in MSG[-3:]))
step(n=3); check("R2 then really closed and confirmed", not bot.CLOSEALL.is_set() and trade("SOL")["status"] == "closed" and any("Close-all done" in m for m in MSG[-3:]))
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
orig_pos = F.open_positions; F.open_positions = lambda: (_ for _ in ()).throw(TimeoutError("x"))
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.open_positions = orig_pos
check("R4 Kraken unreadable at entry: no row left, signal still valid (retried)", trade("SOL") is None and not [c for c in F.calls if c["orderType"] == "ioc"])
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, A.__next__() and 0 or 999999), T("PF_SOLUSD"))
reset(); F.reject_stop = True; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
t = trade("SOL"); check("R5 stop rejected + closed at once: round trip RECORDED (counts for the loss brake)", t and t["status"] == "closed" and t["pnl"] is not None and t["pnl"] < 0)


print("--- my 3rd review: stops not listed by openorders")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
real_oo = F.open_orders; F.open_orders = lambda: [o for o in real_oo() if o["orderType"] != "stp"]     # list hides triggers
step(n=10)
check("hidden but active stop confirmed via order status: no duplicate stops in 10 minutes", len(stops("PF_SOLUSD")) == 1)
F.order_status = lambda order_id=None, cli_ord_id=None: (_ for _ in ()).throw(TimeoutError("status lookup down")); step(n=10)
check("status lookup unavailable: at most one extra stop per 5 minutes (no spam)", len(stops("PF_SOLUSD")) <= 3)
F.open_orders = real_oo


print("--- independent review 3")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
old = trade("SOL"); F.move("PF_SOLUSD", 153.5)                                     # target hit
real_cancel = F.cancel_order; F.cancel_order = lambda oid: {"result": "success", "cancelStatus": {"status": "notFound"}}   # cancel of old stop fails
step(n=2); F.cancel_order = real_cancel
check("setup: old trade closed at target, its stop left over on Kraken", trade("SOL")["status"] == "target" and len(stops("PF_SOLUSD")) == 1)
F.px["PF_SOLUSD"] = dict(bid=200.00, ask=200.05, last=200.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 200.0, 204.0, 150.0, next(A)), T("PF_SOLUSD"))
st = stops("PF_SOLUSD"); new = trade("SOL")
check("I1 new trade: leftover stop of the old trade cancelled, own stop at 150 for the new size", new["id"] != old["id"] and len(st) == 1 and float(st[0]["stopPrice"]) == 150.0 and st[0]["size"] == new["size"])
step(n=2); check("I1 only the new trade's own orders are adopted", trade("SOL")["stop_id"] == stops("PF_SOLUSD")[0]["order_id"] and str(stops("PF_SOLUSD")[0]["cliOrdId"]).startswith(f"fm-{new['tag']}-s-"))
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0); F.raise_for = lambda o: o["orderType"] == "ioc"
s9 = sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)); n0 = len(MSG)
bot.open_entries(s9, T("PF_SOLUSD")); F.raise_for = None
check("I2 lost answer: user told 'confirming', row kept", trade("SOL")["status"] == "opening" and any("answer was lost" in m for m in MSG[n0:]))
for _ in range(17): step(); bot.open_entries(s9, T("PF_SOLUSD"))
check("I2 no misleading 'skipped' message; after void the signal is retried and entered", not any("skipped: already a trade on this coin" in m for m in MSG[n0:]) and trade("SOL")["status"] == "open")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.orders.pop(trade("SOL")["stop_id"]); real_t = bot.kraken.tickers; bot.kraken.tickers = lambda: (_ for _ in ()).throw(RuntimeError("public API down"))
CLOCK["t"] += 60
try: bot.live_step()
except Exception: pass
bot.kraken.tickers = real_t
check("I3 public price feed down: live check still runs, stop re-placed", len(stops("PF_SOLUSD")) == 1)
bot.kv("closeall", "1"); bot.CLOSEALL.clear(); src = open(bot.__file__).read()
check("I4 close-all is stored and restored after a restart", 'if MODE == "live" and kv("closeall") == "1":' in src and bot.kv("closeall") == "1")
bot.kv("closeall", "0")
check("M2 leverage above 2 refused in live mode (3x liquidates before the stop on some markets)", 'LEV > 2' in src)
reset(); day = time.strftime("%Y-%m-%d", time.localtime(CLOCK["t"]))
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode,pnl,closed) VALUES('L1','X','PF_X','trend','trend','LONG',1,1,2,0.5,0.5,100,2,?,?,?,'stopped','live',-250,?)", (int(CLOCK["t"]),) * 4)
bot.loss_guard(); p1 = bot.kv("paused")
bot.kv("guard_base", -250); bot.kv("guard_base_day", time.strftime("%Y-%m-%d")); bot.kv("paused", "0")
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode,pnl,closed) VALUES('L2','Y','PF_Y','trend','trend','LONG',1,1,2,0.5,0.5,100,2,?,?,?,'stopped','live',-210,?)", (int(CLOCK["t"]),) * 4)
bot.loss_guard()
check("M5 daily brake fires, and fires again after /resume + another full limit of losses", p1 == "1" and bot.kv("paused") == "1")


print("--- review B (line-by-line + API)")
reset(); F.no_events = "placed"; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.no_events = False
check("B1 IOC answered 'placed' without events: confirmed at once, not deleted", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
step(); check("B1 next minute: adopted with stop + target", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
reset(); F.no_events = "filled"; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
real_pos = F.open_positions; calls = {"n": 0}
def late():                                         # flat before sending, then invisible after the fill
    calls["n"] += 1; return real_pos() if calls["n"] <= 2 else []
F.open_positions = late; real_fills = F.fills; F.fills = lambda last=None: []
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.no_events = False
F.open_positions = lambda: []; F_fl = list(F.FL); F.FL.clear(); F.__dict__.pop("fills", None); n0 = len(MSG)
step(n=8)
check("B2 'filled' entry + positions/fills invisible for 8 min: never voided", trade("SOL")["status"] == "opening")
F.open_positions = real_pos; F.FL[:] = F_fl; step()
check("B2 once visible: adopted and protected", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
hid = F.open_orders; F.open_orders = lambda: [o for o in hid() if o["orderType"] != "stop"]; so = F.order_status; F.order_status = lambda order_id=None, cli_ord_id=None: None
step(n=10); F.open_orders = hid; F.order_status = so
check("B4 status lookup returns nothing: treated as unknown → max 1 extra stop per 5 min", 1 <= len(stops("PF_SOLUSD")) <= 3)
reset()
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode) VALUES('p1','SOL','PF_SOLUSD','trend','trend','LONG',150,150,153,112.5,75,500,2,?,?,?,'open','paper')", (int(CLOCK["t"]), int(CLOCK["t"]) + 9999, int(CLOCK["t"])))
F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("B5 an old PAPER trade does not block or count in live mode", trade("SOL")["mode"] == "live" and trade("SOL")["status"] == "open" and len(bot.open_trades()) == 1)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
bot.kv("paused", "1"); bot.kv("closeall", "1"); bot.CLOSEALL.set(); n0 = len(MSG)
F.fills = lambda last=None: []                     # Kraken's fills never show the exits
step(n=14); F.__dict__.pop("fills", None)
check("B6 close-all can't block forever: released after 10 min flat with a warning", not bot.CLOSEALL.is_set() and any("could not be confirmed" in m for m in MSG[n0:]))
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
for i in range(260): F._fill("PF_ETHUSD", "buy", 0.001, 2000, f"m{i}", None, "taker"); CLOCK["t"] += 0.0004 if i % 3 else 0   # 260 manual fills, shared timestamps
F.pos.pop("PF_ETHUSD", None); bot.LIVE.warned.add("PF_ETHUSD")
F.move("PF_SOLUSD", 153.5); F.fill_calls = 0; step(n=2)
check(f"B3 >100 fills with shared timestamps: exit still confirmed ({F.fill_calls} fill pages read)", trade("SOL")["status"] == "target")
F.fill_calls = 0; step(n=5); check(f"B3 afterwards only 1 page per check ({F.fill_calls} calls in 5 min)", F.fill_calls <= 5)
reset(); F.pos["PF_ETHUSD"] = dict(symbol="PF_ETHUSD", side="long", size=1, price=2000)
F.orders["x"] = dict(order_id="x", symbol="PF_ETHUSD", orderType="stp", side="sell", size=1, stopPrice=1900, reduceOnly=True, cliOrdId="fm-77-s-1")
n0 = len(MSG); step(); check("E1 a bot stop the database does not know is KEPT on a position, with a warning", "x" in F.orders and any("database does not know" in m for m in MSG[n0:]))
bot.con.execute("INSERT INTO trades(id,key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode) VALUES(77,'k77','ETH','PF_ETHUSD','trend','trend','LONG',1,1,1,1,1,1,1,1,1,1,'target','live')"); bot.con.execute("UPDATE trades SET tag='77' WHERE id=77")
step(); check("B minor: an old stop of a FINISHED bot trade on your position is cancelled", "x" not in F.orders and "PF_ETHUSD" in F.pos)


print("--- review A (fault injection)")
reset(); F.pos["PF_SOLUSD"] = dict(symbol="PF_SOLUSD", side="long", size=2.0, price=140.0); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
rp = F.open_positions; cnt = {"n": 0}
def glitch():
    cnt["n"] += 1; return [] if cnt["n"] == 1 else rp()
F.open_positions = glitch
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.__dict__.pop("open_positions", None)
check("A2 one empty positions answer: 2nd reading sees your manual SOL → no entry", trade("SOL") is None and F.pos["PF_SOLUSD"]["size"] == 2.0)
reset(); F.pos["PF_SOLUSD"] = dict(symbol="PF_SOLUSD", side="long", size=2.0, price=140.0); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
cnt["n"] = 0
def glitch2():
    cnt["n"] += 1; return [] if cnt["n"] <= 2 else rp()
F.open_positions = glitch2
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.__dict__.pop("open_positions", None)
mine = trade("SOL")["size"]; n0 = len(MSG); step()
step(n=3)
check("A2 if mixed anyway: 'needs you' — stop stays at the bot's own size, you are told",
      trade("SOL")["status"] == "needs_you" and [o["size"] for o in stops("PF_SOLUSD")] == [mine] and any("more than the bot" in m for m in MSG[n0:]))
CLOCK["t"] += 5 * 86400; step(n=3)
check("A2 'needs you': no time exit, nothing sent — your 2.0 SOL untouched", F.pos["PF_SOLUSD"]["size"] >= 2.0 and trade("SOL")["status"] == "needs_you")
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
cnt["n"] = 0
def glitch3():
    cnt["n"] += 1; return [] if cnt["n"] == 1 else rp()
F.open_positions = glitch3; step(); F.__dict__.pop("open_positions", None)
CLOCK["t"] += 50; F.move("PF_WIFUSD", 0.1270); step(dt=10)
a_ = trade("WIF"); F.px["PF_WIFUSD"] = dict(bid=0.1400, ask=0.1401, last=0.1400)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1400, 0.1344, 0.1500, next(A)), T("PF_WIFUSD"))
cnt["n"] = 0
def glitch4():
    cnt["n"] += 1; return [] if cnt["n"] <= 2 else rp()
F.open_positions = glitch4; step(n=2); F.__dict__.pop("open_positions", None)
check("A1 previous trade's exit fills never close the next trade on the same coin",
      a_["status"] == "target" and trade("WIF")["status"] == "open" and len(stops("PF_WIFUSD")) == 1)
reset(); F.no_events = "placed"; F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
real_send = F.send_order
def nofill(**o):
    if o["orderType"] == "ioc": return {"sendStatus": {"status": "placed", "order_id": "zz"}}
    return real_send(**o)
F.send_order = nofill
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.__dict__.pop("send_order", None); F.no_events = False
step(n=10); s10 = trade("SOL")["status"]; step(n=8)
check("A3 'placed' entry that never filled: kept 15 min, then freed with a notice", s10 == "opening" and trade("SOL")["status"] == "void" and any("Slot freed" in m for m in MSG))
check("A4 size steps subtracted exactly", live.round_size(str(live._dec(0.091) - live._dec(0.066)), 3) == 0.025 and live.round_size(str(live._dec(0.0033) - live._dec(0.0011)), 4) == 0.0022)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
so = stops("PF_SOLUSD")[0]; so["size"] = so["size"] / 2; step()
check("A4 a stop smaller than the position is replaced by a full-size one", [o["size"] for o in stops("PF_SOLUSD")] == [trade("SOL")["size"]])


print("--- 3 parallel reviews (C, D, E)")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
step(); sid = trade("SOL")["stop_id"]; F.orders.pop(sid); so = F.order_status; F.order_status = lambda order_id=None, cli_ord_id=None: None
bot.LIVE.m(trade("SOL"))["placed"] = CLOCK["t"]           # a stop was placed recently (throttle would apply)
step(); F.__dict__.pop("order_status", None)
check("C2 a listed stop that disappears (consumed/partly filled) is re-placed the next minute, no 5-min wait", len(stops("PF_SOLUSD")) == 1)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
tr = trade("SOL"); sz = tr["size"]
F._fill("PF_SOLUSD", "sell", sz, 112.5, tr["stop_id"], f"fm-{tr['id']}-s-1", "taker"); F.orders.clear()      # stopped while the bot was down
F.pos["PF_SOLUSD"] = dict(symbol="PF_SOLUSD", side="long", size=sz * 0.5, price=111.0)      # meanwhile YOU bought SOL
step(n=3)
check("E2 stopped while down + you bought SOL: never taken over → 'needs you', no orders on your SOL", trade("SOL")["status"] == "needs_you" and not F.orders and F.pos["PF_SOLUSD"]["size"] == sz * 0.5)
reset(); F.pos["PF_SOLUSD"] = dict(symbol="PF_SOLUSD", side="short", size=0.47, price=106.0)
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode,cid) VALUES('k39','SOL','PF_SOLUSD','trendS','trendS','SHORT',106,106,100,130,150,100,2,?,?,?,'opening','live','fmnotsent')", (int(CLOCK["t"]), int(CLOCK["t"]) + 9999, int(CLOCK["t"])))
step(n=2)
check("Fuzz 700: an entry recorded but never sent (crash) never adopts your existing position", trade("SOL")["status"] == "void" and not F.orders and F.pos["PF_SOLUSD"]["size"] == 0.47)
check("E3 single-instance lock + Berlin time check in main()", "fcntl.flock" in open(bot.__file__).read() and "tm_gmtoff" in open(bot.__file__).read())

print("--- review round 4 (F, G, H)")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F._fill("PF_SOLUSD", "buy", 5.0, 150, "u1", None, "taker"); step(); F._fill("PF_SOLUSD", "sell", 2.0, 151, "u2", None, "taker"); step(n=2)
check("H1 you trade the bot's coin: 'needs you' at once, its stop kept, nothing else sent", trade("SOL")["status"] == "needs_you" and len(stops("PF_SOLUSD")) == 1 and not [c for c in F.calls if c["orderType"] == "mkt"])
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); tr = trade("SOL")
F._fill("PF_SOLUSD", "buy", 1.0, 150, "u1", None, "taker"); step()
F._fill("PF_SOLUSD", "sell", 1.0, 153, tr["tp_id"], f"fm-{tr['id']}-t-1", "maker"); F.orders[tr["tp_id"]]["size"] = 0.33; step(n=7)
CLOCK["t"] += 5 * 86400; step(n=3)
check("H2 you bought the bot's coin: 'needs you'; no time-exit market close on the mixed position", trade("SOL")["status"] == "needs_you" and not [c for c in F.calls if c["orderType"] == "mkt"])
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.orders.clear(); CLOCK["t"] += 5 * 86400
F.fills = lambda last=None: (_ for _ in ()).throw(ConnectionError("fills down")); step(n=3); F.__dict__.pop("fills", None)
check("F-A trade history down: stop repair + time exit still happen", "PF_SOLUSD" not in F.pos)

print("--- strict rebuild (round 5 findings)")
check("J1 sizes add up exactly (0.7 + 0.1 = 0.8)", live.dsum([0.7, 0.1]) == 0.8 and live.dsum([4.3, 0.1]) == 4.4)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); tr = trade("SOL")
F._fill("PF_SOLUSD", "sell", 1.33, 112.5, "oldstop", "fm-deadbeef00-s-1", "taker")       # a fill from ANOTHER (restored-DB) trade tag...
F._fill("PF_SOLUSD", "buy", 1.33, 112.5, "x", tr["cid"] + "x", "taker")                  # (keep the position as it was)
step(n=2)
check("K2 fills of another trade's tag are never this trade's own exits (DB restore / id reuse)", trade("SOL")["status"] in ("open", "needs_you") and len(stops("PF_SOLUSD")) == 1)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.empty_pos_once = 40; step(n=40); n0 = len(MSG); step(n=3)
check("K3 40 min of empty positions answers: never handed off; stop kept and managed afterwards",
      trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1 and not any("treated as yours" in m for m in MSG))
CLOCK["t"] += 5 * 86400; step(n=3)
check("K3 ... and the time exit still happens", "PF_SOLUSD" not in F.pos and trade("SOL")["status"] == "time exit")
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0); F.raise_after_ioc = True
real_send = F.send_order
def lost(**o):
    r = real_send(**o)
    if o["orderType"] == "ioc": raise TimeoutError("answer lost after Kraken filled")
    return r
F.send_order = lost
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); F.__dict__.pop("send_order", None)
real_pos = F.open_positions; F.open_positions = lambda: []; fl = list(F.FL); F.FL.clear()
step(n=5); s5 = trade("SOL")["status"]
F.__dict__.pop("open_positions", None); F.FL[:] = fl; step()
check("K7 lost IOC answer + positions/fills lagging 5 min: not voided, then adopted and protected", s5 == "opening" and trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); tr = trade("SOL")
tp = F.orders[tr["tp_id"]]; F.orders["dup"] = dict(tp, order_id="dup", cliOrdId=f"fm-{tr['tag']}-t-2")     # duplicate target
step()
check("I1a duplicate target cleaned up (only one target of the bot's size)", len([o for o in F.orders.values() if o["orderType"] == "lmt"]) == 1)
F._fill("PF_SOLUSD", "buy", 1.0, 150, "u1", None, "taker"); step()
check("needs you: /resolve cancels the bot's orders and closes it in the bot; your SOL stays", trade("SOL")["status"] == "needs_you")
bot.kv("resolve_SOL", "1"); n0 = len(MSG); bot.live_step()
check("L1 /resolve refused while Kraken still holds the coin (would leave it without a stop)", trade("SOL")["status"] == "needs_you" and len(stops("PF_SOLUSD")) == 1 and any("WITHOUT a stop" in m for m in MSG[n0:]))
F.pos.pop("PF_SOLUSD"); bot.kv("resolve_SOL", "1"); bot.live_step()
check("L1 /resolve after you closed it on Kraken: closed in the bot, its orders gone", trade("SOL")["status"] == "closed" and not F.orders)
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); bot.kv("resolve_SOL", "1"); n0 = len(MSG); bot.live_step()
check("L1 /resolve on a normal open trade is refused", trade("SOL")["status"] == "open" and len(stops("PF_SOLUSD")) == 1 and any("only for trades marked NEEDS YOU" in m for m in MSG[n0:]))
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD")); tr = trade("SOL")
e = [f for f in F.FL if live.cid_of(f) == tr["cid"]][0]; e["size"] = 0.66; F.FL.append(dict(e, fill_id="hidden", size=0.67)); hid = F.FL.pop()
step(); F.FL.append(hid); step(n=2)
check("L2 a partial view of the entry fills never shrinks the trade (stop stays 1.33, no 'needs you')", trade("SOL")["status"] == "open" and [o["size"] for o in stops("PF_SOLUSD")] == [1.33])
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
F.orders.clear(); F.px["PF_SOLUSD"] = dict(bid=110.0, ask=110.05, last=110.0); step()
check("L3 price past the stop with no stop: closed at market at once (not waiting 5 min)", "PF_SOLUSD" not in F.pos)

reset(); F.pos["PF_ETHUSD"] = dict(symbol="PF_ETHUSD", side="long", size=1, price=2000); n0 = len(MSG); step()
bot.LIVE.noted = None; step()                                  # simulated restart: memory lost, kv kept
check("M1 'position the bot did not open' note sent once, not again after a restart", sum("did not open" in m for m in MSG[n0:]) == 1)

bot.EXCLUDE = {"Commodities"}
sc = dict(results=[dict(base="XAU", sym="PF_XAUUSD", cat="Commodities", setups=[dict(kind="fibS4", state="enter", entry=1)]),
                   dict(base="SOL", sym="PF_SOLUSD", cat="Layer 1", setups=[dict(kind="fibS4", state="enter", entry=1)])])
check("EXCLUDE_MARKETS: commodities are never candidates, crypto still is", [r["base"] for _, r, z in bot.candidates(sc)] == ["SOL"])
bot.EXCLUDE = set()

import pandas as _pd
def _cdf(lows, highs=None, closes=None, n=None):
    n=len(lows); highs=highs or [max(x*1.1,0) for x in lows]; closes=closes or lows
    return _pd.DataFrame(dict(t=[time.time()-14400*(n-i+1) for i in range(n)], o=closes, h=highs, l=lows, c=closes, v=[1]*n))
check("near-low: 1.5% above the 20-candle low is flagged, 10% is not, window is exactly 20",
      abs(bot.near_low(_cdf([100]*30, closes=[101.5]*30)) - 0.015) < 1e-9 and bot.near_low(_cdf([100]*30, closes=[110]*30)) > 0.03
      and abs(bot.near_low(_cdf([90] + [100]*29, closes=[101.5]*30)) - 0.015) < 1e-9)
lows=[110]*5+[100]+[110]*12+[100.5]+[110]*11
check("double bottom detected (two lows 100/100.5, 12 apart, rally between); steady fall is not; flat lows without rally are not",
      bot.double_bottom(_cdf(lows, highs=[115]*30)) is True and bot.double_bottom(_cdf([110-i for i in range(30)], highs=[111-i for i in range(30)])) is False
      and bot.double_bottom(_cdf([100]*30, highs=[101]*30)) is False)
# full entry path: a SHORT on a double bottom is skipped (permanently), a LONG is never filtered, missing data -> wait
bot.NEAR_LOW, bot.DOUBLE_BOTTOM = 0.03, True
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
scanner3.CACHE[("kraken","PF_WIFUSD","4h")] = _cdf(lows, highs=[115]*30, closes=[110]*30)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD"))
check("entry path: SHORT on a double bottom is skipped with the right message, nothing sent", trade("WIF") is None and not F.calls and any("double bottom" in m for m in MSG[-2:]))
reset(); F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
scanner3.CACHE[("kraken","PF_SOLUSD","4h")] = _cdf([100]*30, closes=[100.5]*30)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, next(A)), T("PF_SOLUSD"))
check("entry path: LONG is never filtered (opened even right at the low)", trade("SOL")["status"] == "open")
reset(); F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330); scanner3.CACHE.pop(("kraken","PF_WIFUSD","4h"), None)
_rc = scanner3.candles; scanner3.candles = lambda *a: (_ for _ in ()).throw(ConnectionError("down"))
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, next(A)), T("PF_WIFUSD")); scanner3.candles = _rc
check("entry path: no chart data -> SHORT waits (not traded unfiltered, not skipped for good)", trade("WIF") is None and not F.calls and any("not available yet" in m for m in MSG[-2:]))
bot.NEAR_LOW, bot.DOUBLE_BOTTOM = 0, False
print("--- API formatting and signing")
sent = []
class R:
    headers = {"content-type": "application/json"}
    def json(self): return {"result": "success"}
class S:
    def request(self, method, url, headers=None, data=None, timeout=None): sent.append((method, url, data, headers)); return R()
kraken._TL.s = S(); P = kraken.Private("key", "c2VjcmV0"); P.prefix = ""
P.send_order(orderType="lmt", symbol="PF_PEPEUSD", side="buy", size=15000.0, limitPrice=1.001e-05, reduceOnly=True)
P.set_leverage("PF_PEPEUSD", 2.0)
check("I7 numbers in plain decimals", "limitPrice=0.00001001" in sent[0][1] and "size=15000&" in sent[0][1] and "reduceOnly=true" in sent[0][1] and "e-" not in sent[0][1].split("?")[1])
check("I8 leverage: PUT with query string 'maxLeverage=2'", sent[1][0] == "PUT" and sent[1][1].endswith("?symbol=PF_PEPEUSD&maxLeverage=2"))
check("B: order parameters in the query string as documented (not in a body)", "?orderType=lmt" in sent[0][1] and "limitPrice=0.00001001" in sent[0][1] and sent[0][2] is None)
ns = [int(kraken._nonce()) for _ in range(1000)]; check("M5 nonces strictly increasing", all(b > a for a, b in zip(ns, ns[1:])))
check("rounding helpers", live.round_size(1503.9, 0) == 1503 and live.round_size(0.00337, 4) == 0.0033 and live.round_size(15999, -3) == 15000 and live.round_price(0.142291, 0.0001, True) == 0.1423)
print("ALL PASS" if ok else "SOME FAILED")
