"""Minimal Kraken Futures (Kraken Pro derivatives) REST client.
Public: tickers, instruments, 1-minute candles. Private (needs the API key): wallet, leverage, orders, positions, fills.
Order endpoints are only used when MODE=live (they need a key with trading rights)."""
import base64, hashlib, hmac, threading, time, urllib.parse
from decimal import Decimal
import requests

_NONCE = {"n": 0}; _NLOCK = threading.Lock(); _PLOCK = threading.Lock()   # _PLOCK: one private call at a time


def _nonce():
    """Strictly increasing nonce, also across threads."""
    with _NLOCK:
        _NONCE["n"] = max(_NONCE["n"] + 1, int(time.time() * 1000)); return str(_NONCE["n"])


def num(v):
    """Plain decimal text for the API: 1.001e-05 -> '0.00001001', 15000.0 -> '15000', 2.0 -> '2'."""
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, (int, float, Decimal)):
        s = format(Decimal(str(v)).normalize(), "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    return v

BASE = "https://futures.kraken.com"
_TL = threading.local()


def _s():
    """One HTTP session per thread (the main loop and the Telegram command thread never share one)."""
    if not hasattr(_TL, "s"): _TL.s = requests.Session()
    return _TL.s


def _get(path, **p):
    for a in range(3):
        try:
            r = _s().get(BASE + path, params=p, timeout=15)
            if r.status_code == 200: return r.json()
        except Exception:
            pass
        time.sleep(1 + a)
    raise RuntimeError(f"Kraken GET {path} failed")


def tickers():
    """{symbol: ticker dict} for every perpetual (bid, ask, last, markPrice, ...)."""
    return {t["symbol"]: t for t in _get("/derivatives/api/v3/tickers")["tickers"]}


_INS = {"t": 0, "d": {}}


def instruments():
    """{symbol: instrument} (tickSize, contractValueTradePrecision, tradeable, suspended), cached for 10 minutes."""
    if time.time() - _INS["t"] > 600 or not _INS["d"]:
        try: _INS["d"] = {i["symbol"]: i for i in _get("/derivatives/api/v3/instruments")["instruments"]}; _INS["t"] = time.time()
        except Exception:
            if not _INS["d"]: raise                       # no cache at all yet
    return _INS["d"]


def candles_1m(sym, since):
    """1-minute candles (t in seconds, o, h, l, c) from `since` until now; max 2000 per call, paged."""
    out, frm, now = [], int(since), int(time.time())
    while frm < now:
        to = min(now, frm + 60 * 1999)
        d = _get(f"/api/charts/v1/trade/{sym}/1m", **{"from": frm, "to": to}).get("candles", [])
        out += [(c["time"] / 1000, float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])) for c in d]
        frm = to
    seen, res = set(), []
    for c in sorted(out):
        if c[0] not in seen: seen.add(c[0]); res.append(c)
    return res


class Private:
    """Signed requests. Kraken: Authent = base64(HMAC-SHA512(base64decode(secret), SHA256(postData + nonce + endpointPath)))."""
    def __init__(self, key, secret):
        self.key, self.secret = key.strip(), secret.strip(); self.prefix = None   # learned on first call

    def _signed(self, method, path, params=None):
        with _PLOCK: return self._signed_locked(method, path, params)

    def _signed_locked(self, method, path, params=None):
        params = {k: ([num(x) for x in v] if isinstance(v, (list, tuple)) else num(v)) for k, v in (params or {}).items() if v is not None}
        post = urllib.parse.urlencode(params, doseq=True)
        last = None
        for prefix in ([self.prefix] if self.prefix is not None else ["", "/derivatives"]):
            nonce = _nonce()
            msg = (post + nonce + prefix + path).encode()
            sig = hmac.new(base64.b64decode(self.secret), hashlib.sha256(msg).digest(), hashlib.sha512).digest()
            h = {"APIKey": self.key, "Nonce": nonce, "Authent": base64.b64encode(sig).decode()}
            # Kraken documents every parameter "in: query" (also for POST/PUT); the signed postData is that query string
            url = BASE + "/derivatives" + path + (("?" + post) if post else "")
            r = _s().request(method, url, headers=h, timeout=15)
            j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"result": "error", "error": r.text[:200]}
            if j.get("result") == "success":
                self.prefix = prefix; return j
            last = j
            if "authenticationError" not in str(j) and "apiKey" not in str(j): break
        raise RuntimeError(f"Kraken {path}: {last}")

    def accounts(self):
        return self._signed("GET", "/api/v3/accounts")

    def wallet_usd(self):
        """Balance and free margin of the multi-collateral (flex) futures wallet, in USD."""
        a = self.accounts().get("accounts", {})
        f = a.get("flex") or {}
        return dict(balance=float(f.get("balanceValue") or f.get("portfolioValue") or 0),
                    available=float(f.get("availableMargin") or 0), raw_keys=sorted(a.keys()))

    # ---- trading (MODE=live only; needs General API = Full access) ----
    def set_leverage(self, symbol, lev):
        """Isolated margin with this max leverage for the contract (multi-collateral)."""
        return self._signed("PUT", "/api/v3/leveragepreferences", {"symbol": symbol, "maxLeverage": int(lev) if float(lev).is_integer() else lev})

    def send_order(self, **p):
        return self._signed("POST", "/api/v3/sendorder", p)

    def cancel_order(self, order_id):
        return self._signed("POST", "/api/v3/cancelorder", {"order_id": order_id})

    def open_positions(self):
        return self._signed("GET", "/api/v3/openpositions").get("openPositions", [])

    def open_orders(self):
        return self._signed("GET", "/api/v3/openorders").get("openOrders", [])

    def order_status(self, order_id=None, cli_ord_id=None):
        """Kraken's status for one order/trigger (TRIGGER_PLACED, ENTERED_BOOK, FULLY_EXECUTED, CANCELLED, REJECTED, ...).
        None = Kraken returned nothing (only covers open orders and those closed in the last 5 s)."""
        p = {"orderIds": [order_id]} if order_id else {"cliOrdIds": [cli_ord_id]}
        o = self._signed("POST", "/api/v3/orders/status", p).get("orders") or []
        return o[0].get("status") if o else None

    def fills(self, last_fill_time=None):
        return self._signed("GET", "/api/v3/fills", {"lastFillTime": last_fill_time} if last_fill_time else None).get("fills", [])
