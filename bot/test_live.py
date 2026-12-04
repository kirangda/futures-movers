# Simulated-exchange tests for live.py (run: python3 bot/test_live.py). Never touches Kraken.
import os, sys, time, json, itertools, uuid
os.environ.update(MODE="live", KRAKEN_KEY="k", KRAKEN_SECRET="c2VjcmV0", BOT_DB="/tmp/lt.db", MARGIN="100", LEVERAGE="2", START_BALANCE="600")
if os.path.exists("/tmp/lt.db"): os.remove("/tmp/lt.db")
sys.path.insert(0, "/home/claude/webapp"); sys.path.insert(0, "/home/claude/webapp/bot")
import kraken
INS = {"PF_WIFUSD": dict(symbol="PF_WIFUSD", tickSize=0.0001, contractValueTradePrecision=0, tradeable=True),
       "PF_XBTUSD": dict(symbol="PF_XBTUSD", tickSize=1, contractValueTradePrecision=4, tradeable=True),
       "PF_PEPEUSD": dict(symbol="PF_PEPEUSD", tickSize=0.00000001, contractValueTradePrecision=-3, tradeable=True),
       "PF_SOLUSD": dict(symbol="PF_SOLUSD", tickSize=0.01, contractValueTradePrecision=2, tradeable=True)}
kraken.instruments = lambda: INS
CLOCK = {"t": 1_800_000_000.0}
iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))
class Fake:
    def __init__(s): s.pos, s.orders, s.FL, s.px, s.lev, s.reject_stop, s.partial, s.free, s.calls = {}, {}, [], {}, {}, False, None, 10_000, []
    def wallet_usd(s): return dict(balance=s.free, available=s.free, raw_keys=["flex"])
    def set_leverage(s, sym, lev): s.lev[sym] = lev; return {"result": "success"}
    def _fill(s, sym, side, size, price, oid, cid, ftype):
        s.FL.insert(0, dict(fill_id=str(uuid.uuid4()), order_id=oid, symbol=sym, side=side, size=size, price=price, fillTime=iso(CLOCK["t"]), fillType=ftype, cliOrdId=cid))
        p = s.pos.get(sym); d = 1 if side == "buy" else -1
        if p is None: s.pos[sym] = dict(symbol=sym, side="long" if d == 1 else "short", size=size, price=price); return
        pd_ = 1 if p["side"] == "long" else -1
        if pd_ == d: p["price"] = (p["price"] * p["size"] + price * size) / (p["size"] + size); p["size"] += size
        else:
            p["size"] = round(p["size"] - size, 10)
            if p["size"] <= 1e-12: del s.pos[sym]
    def send_order(s, **o):
        s.calls.append(o); oid = str(uuid.uuid4()); sym = o["symbol"]; size = float(o["size"]); side = o["side"]
        if o["orderType"] in ("ioc", "mkt"):
            mk = s.px[sym]; price = mk["ask"] if side == "buy" else mk["bid"]
            if o.get("reduceOnly") in (True, "true"):
                p = s.pos.get(sym)
                if not p: return {"result": "success", "sendStatus": {"status": "wouldNotReducePosition", "order_id": oid, "orderEvents": []}}
                size = min(size, p["size"])
            if o["orderType"] == "ioc" and ((side == "buy" and price > float(o["limitPrice"])) or (side == "sell" and price < float(o["limitPrice"]))):
                return {"result": "success", "sendStatus": {"status": "iocWouldNotExecute", "order_id": oid, "orderEvents": []}}
            if s.partial and o["orderType"] == "ioc": size = s.partial
            s._fill(sym, side, size, price, oid, o.get("cliOrdId"), "taker")
            return {"result": "success", "sendStatus": {"status": "filled", "order_id": oid, "orderEvents": [{"type": "EXECUTION", "price": price, "amount": size}]}}
        if o["orderType"] == "stp" and s.reject_stop:
            return {"result": "success", "sendStatus": {"status": "invalidPrice", "order_id": oid, "orderEvents": []}}
        s.orders[oid] = dict(o, order_id=oid, size=size, reduceOnly=o.get("reduceOnly") in (True, "true"))
        return {"result": "success", "sendStatus": {"status": "placed", "order_id": oid, "orderEvents": [{"type": "PLACE"}]}}
    def cancel_order(s, oid):
        st = "cancelled" if s.orders.pop(oid, None) else "notFound"; return {"result": "success", "cancelStatus": {"status": st}}
    def open_positions(s): return [dict(p) for p in s.pos.values()]
    def open_orders(s): return [dict(o) for o in s.orders.values()]
    def fills_(s): return list(s.FL)
    def move(s, sym, last, liquidate=False):
        """Market moves: resting reduce-only stop / limit orders fill like on the exchange."""
        s.px[sym] = dict(bid=last, ask=last, last=last)
        if liquidate and sym in s.pos:
            p = s.pos[sym]; s._fill(sym, "sell" if p["side"] == "long" else "buy", p["size"], last, "liq", None, "liquidation"); return
        for oid, o in list(s.orders.items()):
            if o["symbol"] != sym or oid not in s.orders: continue
            p = s.pos.get(sym)
            if not p: continue
            hit = (o["orderType"] == "stp" and ((o["side"] == "sell" and last <= float(o["stopPrice"])) or (o["side"] == "buy" and last >= float(o["stopPrice"])))) or \
                  (o["orderType"] == "lmt" and ((o["side"] == "sell" and last >= float(o["limitPrice"])) or (o["side"] == "buy" and last <= float(o["limitPrice"]))))
            if hit:
                del s.orders[oid]
                price = float(o["limitPrice"]) if o["orderType"] == "lmt" else last
                s._fill(sym, o["side"], min(o["size"], p["size"]), price, oid, o.get("cliOrdId"), "maker" if o["orderType"] == "lmt" else "taker")
Fake.fills = Fake.fills_
import bot
F = Fake(); bot.LIVE.p = F
MSG = []; bot.tg = lambda m: MSG.append(m); bot.LIVE.tg = bot.tg
bot.time.time = lambda: CLOCK["t"]
import live; live.time.time = lambda: CLOCK["t"]
ok = True
def check(n, c):
    global ok; ok &= bool(c); print(("PASS " if c else "FAIL ") + n)
def sig(base, sym, kind, side, e, tp, st, ac, hold=5):
    return {"results": [dict(base=base, sym=sym, spread=0.001, vol=5e6, setups=[dict(state="enter", kind=kind, name=kind, side=side, entry=e, tp=tp, stop=st, hold=hold, warn=[], at_close=ac)])]}
def T(sym): return {sym: F.px[sym]}
def step(dt=60):
    CLOCK["t"] += dt
    bot.LIVE.reconcile([t for t in bot.open_trades() if t.get("mode") == "live"], int(CLOCK["t"]), bot.close, bot.update_trade)
def trade(coin): return dict(bot.con.execute("SELECT * FROM trades WHERE coin=? ORDER BY id DESC", (coin,)).fetchone())

# 1. short entry: IOC capped at +0.5% worse, isolated 2x, size from 100 USD margin, stop + target placed and rounded
F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, 1), T("PF_WIFUSD"))
t = trade("WIF"); e = F.calls[0]; st = [o for o in F.orders.values() if o["orderType"] == "stp"]; tp = [o for o in F.orders.values() if o["orderType"] == "lmt"]
check("entry is IOC sell with limit 0.1320 (signal −0.5%)", e["orderType"] == "ioc" and e["side"] == "sell" and float(e["limitPrice"]) == 0.132)
check("isolated 2x leverage set", F.lev.get("PF_WIFUSD") == 2)
check(f"size = 200 USD / 0.1330 = {t['size']:g} whole contracts", t["size"] == 1503 and t["status"] == "open")
check("stop: reduce-only buy stp at 0.1423 (rounded up), trigger last", len(st) == 1 and st[0]["side"] == "buy" and float(st[0]["stopPrice"]) == 0.1423 and st[0]["reduceOnly"] and st[0]["triggerSignal"] == "last")
check("target: reduce-only buy limit at 0.1273 (rounded towards entry)", len(tp) == 1 and float(tp[0]["limitPrice"]) == 0.1273 and tp[0]["reduceOnly"])
# 2. target hit on Kraken -> recorded, stop cancelled
F.move("PF_WIFUSD", 0.1270); step()
t = trade("WIF"); check("target fill recorded as 'target', stop order cancelled", t["status"] == "target" and t["exit"] == 0.1273 and not F.orders and "PF_WIFUSD" not in F.pos)
exp = 1503 * 0.1330 * ((0.1330 - 0.1273) / 0.1330 - 0.0005 - 0.0002 - 0.0003 * (t["closed"] - t["opened"]) / 86400)
check(f"P&L {t['pnl']:+.2f} USD matches the fills", abs(t["pnl"] - round(exp, 2)) < 0.011)
# 3. long entry + stop hit
F.px["PF_SOLUSD"] = dict(bid=150.00, ask=150.05, last=150.0)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, 2), T("PF_SOLUSD"))
t = trade("SOL"); check(f"long size 200/150.05 = {t['size']:g} (2 decimals)", t["size"] == 1.33)
F.move("PF_SOLUSD", 112.0); step(); t = trade("SOL")
check("stop fill recorded as 'stopped', target cancelled", t["status"] == "stopped" and not F.orders)
# 4. IOC not filled (price ran > 0.5%) -> no trade, told once, kept pending, entered later
F.px["PF_XBTUSD"] = dict(bid=60500, ask=60510, last=60500)
s4 = sig("BTC", "PF_XBTUSD", "trend", "LONG", 60000, 61200, 45000, 3)
n0 = len(MSG); bot.open_entries(s4, T("PF_XBTUSD")); bot.open_entries(s4, T("PF_XBTUSD"))
check("price beyond cap: no position, no trade row, one message", "PF_XBTUSD" not in F.pos and bot.con.execute("SELECT COUNT(*) FROM trades WHERE coin='BTC'").fetchone()[0] == 0 and len(MSG) - n0 == 1)
F.px["PF_XBTUSD"] = dict(bid=60100, ask=60110, last=60100); bot.open_entries(s4, T("PF_XBTUSD"))
t = trade("BTC"); check(f"entered when back in range: size {t['size']:g} BTC (4 decimals)", t["status"] == "open" and t["size"] == 0.0033)
# 5. time limit: cancels both orders and closes at market
CLOCK["t"] += 5 * 86400; F.px["PF_XBTUSD"] = dict(bid=60300, ask=60310, last=60300); step()
t = trade("BTC"); check("time limit: market close, both orders cancelled", t["status"] == "time exit" and t["exit"] == 60300 and not F.orders and "PF_XBTUSD" not in F.pos)
# 6. stop rejected -> position closed again at once
F.reject_stop = True; F.px["PF_PEPEUSD"] = dict(bid=0.00001000, ask=0.00001001, last=0.00001)
bot.open_entries(sig("PEPE", "PF_PEPEUSD", "trend", "LONG", 0.00001, 0.0000102, 0.0000075, 4), T("PF_PEPEUSD"))
check("stop rejected -> position closed immediately, no trade kept", "PF_PEPEUSD" not in F.pos and bot.con.execute("SELECT COUNT(*) FROM trades WHERE coin='PEPE'").fetchone()[0] == 0 and any("could not be placed" in m for m in MSG))
check("PEPE size in multiples of 1,000 (precision −3)", [c for c in F.calls if c["symbol"] == "PF_PEPEUSD"][0]["size"] % 1000 == 0)
F.reject_stop = False
# 7. someone cancels the stop on Kraken -> re-placed
F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, 5), T("PF_WIFUSD"))
sid = trade("WIF")["stop_id"]; F.orders.pop(sid); step()
st = [o for o in F.orders.values() if o["orderType"] == "stp"]
check("missing stop re-placed and stored", len(st) == 1 and trade("WIF")["stop_id"] == st[0]["order_id"])
# 8. liquidation on Kraken
F.move("PF_WIFUSD", 0.2, liquidate=True); step(); t = trade("WIF")
check("liquidation recognised", t["status"] == "liquidated" and not F.orders)
# 9. partial entry fill -> protective orders use the filled size
F.partial = 500; F.px["PF_WIFUSD"] = dict(bid=0.1330, ask=0.1331, last=0.1330)
bot.open_entries(sig("WIF", "PF_WIFUSD", "fibS4", "SHORT", 0.1326, 0.127296, 0.14229, 6), T("PF_WIFUSD"))
check("partial fill: size 500, stop and target for 500", trade("WIF")["size"] == 500 and all(o["size"] == 500 for o in F.orders.values()))
F.partial = None
# 10. crash while sending: 'opening' row + position on Kraken -> adopted with stop and target
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode) VALUES('x','SOL','PF_SOLUSD','trend','trend','LONG',150,150,153,112.5,75,100,2,?,?,?,'opening','live')", (int(CLOCK["t"]), int(CLOCK["t"]) + 86400 * 5, int(CLOCK["t"])))
F.px["PF_SOLUSD"] = dict(bid=150, ask=150.05, last=150); F._fill("PF_SOLUSD", "buy", 1.33, 150.05, "o1", "fmX", "taker"); step()
t = trade("SOL"); n_sol = [o for o in F.orders.values() if o["symbol"] == "PF_SOLUSD"]
check("restart: entry adopted, stop and target placed", t["status"] == "open" and t["size"] == 1.33 and len(n_sol) == 2)
# 11. crash while sending, but nothing filled -> void after 2 minutes, slot freed
bot.con.execute("INSERT INTO trades(key,coin,sym,kind,name,side,signal_entry,entry,tp,stop,liq,margin,lev,opened,deadline,last_check,status,mode) VALUES('y','BTC','PF_XBTUSD','trend','trend','LONG',1,1,2,0.5,0.5,100,2,?,?,?,'opening','live')", (int(CLOCK["t"]), int(CLOCK["t"]) + 999, int(CLOCK["t"])))
step(); step(); step()
check("unfilled 'opening' row becomes void", trade("BTC")["status"] == "void" and "BTC" not in [x["coin"] for x in bot.open_trades()])
# 12. unknown position (manual trade) -> warned once, untouched
F.pos["PF_ETHUSD"] = dict(symbol="PF_ETHUSD", side="long", size=1, price=2000); n0 = len(MSG); step(); step()
check("unknown position: one warning, left alone", "PF_ETHUSD" in F.pos and sum("did not open" in m for m in MSG[n0:]) == 1)
# 13. /closeall
bot.LIVE.close_all([t for t in bot.open_trades() if t.get("mode") == "live"], int(CLOCK["t"]), bot.close)
check("closeall: bot positions closed and orders cancelled, manual ETH position untouched",
      "PF_WIFUSD" not in F.pos and "PF_SOLUSD" not in F.pos and "PF_ETHUSD" in F.pos and not F.orders and not bot.open_trades())
# 14. not enough free margin on Kraken -> skip
F.free = 50; F.px["PF_SOLUSD"] = dict(bid=150, ask=150.05, last=150)
bot.open_entries(sig("SOL", "PF_SOLUSD", "trend", "LONG", 150.0, 153.0, 112.5, 7), T("PF_SOLUSD"))
check("free margin 50 < 100 -> skipped, nothing sent", not F.pos.get("PF_SOLUSD") and any("not enough free margin" in m for m in MSG[-2:]))
F.free = 10_000
# 15. daily loss guard
bot.con.execute("UPDATE trades SET pnl=-400, closed=? WHERE status='stopped'", (int(CLOCK["t"]),)); bot.kv("paused", "0"); bot.loss_guard()
check("daily loss guard pauses new entries", bot.kv("paused") == "1" and any("Daily loss limit" in m for m in MSG[-2:]))
# 16. rounding helpers
check("round_size/round_price", live.round_size(1503.9, 0) == 1503 and live.round_size(0.00337, 4) == 0.0033 and live.round_size(15999, -3) == 15000 and live.round_price(0.142291, 0.0001, True) == 0.1423 and live.round_price(0.127296, 0.0001, True) == 0.1273)
print("ALL PASS" if ok else "SOME FAILED")
