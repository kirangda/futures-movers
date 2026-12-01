"""Futures Movers web app: FastAPI server that runs the KuCoin scanner on demand
and on a timer, and serves the interactive page."""
import json, os, threading, time, datetime
from zoneinfo import ZoneInfo
import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
import scanner3

EVERY_MIN = int(os.getenv("SCAN_EVERY_MIN", "1"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Berlin"))
TPL = open(os.path.join(os.path.dirname(__file__), "tpl3.html"), encoding="utf-8").read()
STATE = {"data": None, "running": False, "err": None, "started": 0}
LOCK = threading.Lock()
app = FastAPI(title="Futures Movers")


def do_scan():
    with LOCK:
        if STATE["running"]: return False
        STATE["running"], STATE["started"] = True, time.time()
    try:
        d = scanner3.clean(scanner3.run())
        d["tstr"] = datetime.datetime.fromtimestamp(d["ts"], TZ).strftime("%d %b, %H:%M")
        STATE["data"], STATE["err"] = d, None
    except Exception as e:
        STATE["err"] = f"{type(e).__name__}: {e}"
    finally:
        STATE["running"] = False
    return True


def loop():
    while True:
        do_scan()
        time.sleep(EVERY_MIN * 60)


@app.on_event("startup")
def start():
    threading.Thread(target=loop, daemon=True).start()


WAIT_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Futures Movers</title><meta http-equiv="refresh" content="5"></head>
<body style="font:16px system-ui;display:grid;place-items:center;height:90vh;margin:0;background:#f4f4f1;color:#111">
<div style="text-align:center"><h1 style="margin:0 0 8px">Futures movers</h1><p>First scan is running (about 15 seconds). This page reloads by itself.</p><p style="color:#c33">%s</p></div></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    d = STATE["data"]
    if not d:
        return WAIT_PAGE % (STATE["err"] or "")
    d = dict(d, every=EVERY_MIN)
    return TPL.replace("__DATA__", json.dumps(d).replace("</", "<\\/")).replace("__SRC__", "")


@app.post("/api/scan")
def scan():
    if STATE["running"]: return {"started": False, "running": True}
    threading.Thread(target=do_scan, daemon=True).start()
    return {"started": True, "running": True}


@app.get("/api/status")
def status():
    d = STATE["data"]
    return {"ts": d["ts"] if d else 0, "running": STATE["running"], "err": STATE["err"], "every": EVERY_MIN}


@app.get("/api/price")
def price(sym: str = Query(..., max_length=30)):
    try:
        if sym.endswith("USDTM"):
            j = requests.get(f"{scanner3.FUT}/api/v1/ticker", params={"symbol": sym}, timeout=8).json()["data"]
            return {"price": float(j["price"])}
        j = requests.get(f"{scanner3.SPOT}/api/v1/market/orderbook/level1", params={"symbol": sym}, timeout=8).json()["data"]
        return {"price": float(j["price"])}
    except Exception as e:
        return JSONResponse({"err": str(e)}, status_code=502)


@app.get("/healthz")
def health(): return {"ok": True}
