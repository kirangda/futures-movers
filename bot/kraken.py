"""Minimal Kraken Futures (Kraken Pro derivatives) REST client.
Public: tickers, instruments, 1-minute candles. Private (needs the API key): wallet, leverage, orders, positions, fills.
Order endpoints are only used when MODE=live (they need a key with trading rights)."""
import base64, hashlib, hmac, threading, time, urllib.parse
import requests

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
    """{symbol: instrument} (tickSize, contractValueTradePrecision, tradeable, suspended), cached for 1 hour."""
    if time.time() - _INS["t"] > 3600 or not _INS["d"]:
        _INS["d"] = {i["symbol"]: i for i in _get("/derivatives/api/v3/instruments")["instruments"]}; _INS["t"] = time.time()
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
        params = params or {}
        post = urllib.parse.urlencode(params)
        last = None
        for prefix in ([self.prefix] if self.prefix is not None else ["", "/derivatives"]):
            nonce = str(int(time.time() * 1000))
            msg = (post + nonce + prefix + path).encode()
            sig = hmac.new(base64.b64decode(self.secret), hashlib.sha256(msg).digest(), hashlib.sha512).digest()
            h = {"APIKey": self.key, "Nonce": nonce, "Authent": base64.b64encode(sig).decode()}
            url = BASE + "/derivatives" + path + (("?" + post) if post and method == "GET" else "")
            if method != "GET": h["Content-Type"] = "application/x-www-form-urlencoded"
            r = _s().request(method, url, headers=h, data=post if method != "GET" else None, timeout=15)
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
        return self._signed("PUT", "/api/v3/leveragepreferences", {"symbol": symbol, "maxLeverage": lev})

    def send_order(self, **p):
        p = {k: (("true" if v else "false") if isinstance(v, bool) else v) for k, v in p.items() if v is not None}
        return self._signed("POST", "/api/v3/sendorder", p)

    def cancel_order(self, order_id):
        return self._signed("POST", "/api/v3/cancelorder", {"order_id": order_id})

    def open_positions(self):
        return self._signed("GET", "/api/v3/openpositions").get("openPositions", [])

    def open_orders(self):
        return self._signed("GET", "/api/v3/openorders").get("openOrders", [])

    def fills(self):
        return self._signed("GET", "/api/v3/fills").get("fills", [])
