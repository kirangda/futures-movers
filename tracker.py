"""Signal tracker: every "Enter now" becomes a paper trade that is followed to its result.

Each signal is scored on its own as 1,000 EUR margin at 2x (2,000 position), target +1.2%,
time exit after the setup's hold days, liquidation at about -49%. Results are kept in
signal-log.json and, when GITHUB_TOKEN is set, saved to a separate branch of the repo so they
survive restarts and redeploys (that branch never triggers a Render deploy)."""
import base64, json, os, threading, time
import requests

MARGIN, LEV, FEE_RT = 1000.0, 2.0, 0.0008
LIQ = 1 / LEV - 0.01
LOCAL = "/tmp/signal-log.json"
GH_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GH_REPO = os.getenv("GITHUB_REPO", "kirangda/futures-movers").strip()
GH_BRANCH = os.getenv("LOG_BRANCH", "signal-log").strip()
GH_PATH = "signal-log.json"
API = "https://api.github.com"
LOCK = threading.Lock()
SIGNALS = []                 # list of dicts, newest last
STATE = {"sha": None, "dirty": False, "last_save": 0, "store": "memory", "err": None}


def _gh(method, path, **kw):
    h = {"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    return requests.request(method, API + path, headers=h, timeout=15, **kw)


def load():
    """Load the log from GitHub (preferred) or the local file."""
    data = None
    if GH_TOKEN:
        try:
            r = _gh("GET", f"/repos/{GH_REPO}/contents/{GH_PATH}", params={"ref": GH_BRANCH})
            if r.status_code == 200:
                j = r.json(); STATE["sha"] = j["sha"]
                data = json.loads(base64.b64decode(j["content"]).decode())
                STATE["store"] = "github"
            elif r.status_code == 404:
                STATE["store"] = "github"      # branch or file not created yet
            else:
                STATE["err"] = f"GitHub load {r.status_code}"
        except Exception as e:
            STATE["err"] = f"GitHub load {type(e).__name__}"
    if data is None:
        try: data = json.load(open(LOCAL))
        except Exception: data = []
        if STATE["store"] != "github": STATE["store"] = "local"
    # "4h Fib · 1h candle" was removed from the app: drop its trades that are still open (closed ones stay as history)
    removed = lambda x: x.get("status") == "open" and (x.get("kind") == "fib1h" or "1h candle" in x.get("setup", ""))
    gone = [x for x in data if removed(x)]
    # one candle that hits two Fib levels used to be logged as two trades: keep only the first per coin/strategy/side/entry
    seen, dups, keep = set(), [], []
    for x in data:
        if removed(x): continue
        k = sig_id(x["coin"], x.get("kind", "fib"), x.get("side", "LONG"), x["entry"]) + f"|{x.get('opened')}"
        if k in seen: dups.append(x); continue
        seen.add(k); keep.append(x)
    with LOCK:
        SIGNALS[:] = keep
        if gone or dups: STATE["dirty"] = True
    if dups:
        print(f"tracker: removed {len(dups)} duplicate signals:", [(x.get("coin"), x.get("setup")) for x in dups], flush=True)
        if not gone: save(force=True)
    if gone:
        print(f"tracker: removed {len(gone)} open '4h Fib · 1h candle' trades:", [x.get("coin") for x in gone], flush=True)
        save(force=True)


def _ensure_branch():
    r = _gh("GET", f"/repos/{GH_REPO}/git/ref/heads/{GH_BRANCH}")
    if r.status_code == 200: return True
    main = _gh("GET", f"/repos/{GH_REPO}")
    base = main.json().get("default_branch", "main") if main.status_code == 200 else "main"
    ref = _gh("GET", f"/repos/{GH_REPO}/git/ref/heads/{base}")
    if ref.status_code != 200: return False
    c = _gh("POST", f"/repos/{GH_REPO}/git/refs", json={"ref": f"refs/heads/{GH_BRANCH}", "sha": ref.json()["object"]["sha"]})
    return c.status_code in (200, 201)


def save(force=False):
    """Write locally every time; push to GitHub at most every 10 minutes (or when forced)."""
    with LOCK:
        blob = json.dumps(SIGNALS, separators=(",", ":"))
    try: open(LOCAL, "w").write(blob)
    except Exception: pass
    if not GH_TOKEN or not STATE["dirty"]: return
    if not force and time.time() - STATE["last_save"] < 600: return
    try:
        if not _ensure_branch():
            STATE["err"] = "GitHub: could not create the signal-log branch (check token permissions)"; return
        body = {"message": f"Signal log update {time.strftime('%Y-%m-%d %H:%M', time.gmtime())} UTC", "branch": GH_BRANCH,
                "content": base64.b64encode(blob.encode()).decode()}
        if STATE["sha"]: body["sha"] = STATE["sha"]
        r = _gh("PUT", f"/repos/{GH_REPO}/contents/{GH_PATH}", json=body)
        if r.status_code == 409 or r.status_code == 422:      # stale sha: refresh and retry once
            g = _gh("GET", f"/repos/{GH_REPO}/contents/{GH_PATH}", params={"ref": GH_BRANCH})
            if g.status_code == 200: body["sha"] = g.json()["sha"]; r = _gh("PUT", f"/repos/{GH_REPO}/contents/{GH_PATH}", json=body)
        if r.status_code in (200, 201):
            STATE["sha"] = r.json()["content"]["sha"]; STATE["dirty"] = False; STATE["last_save"] = time.time(); STATE["err"] = None
            STATE["store"] = "github"
        else:
            STATE["err"] = f"GitHub save {r.status_code}"
    except Exception as e:
        STATE["err"] = f"GitHub save {type(e).__name__}"


def sig_id(coin, kind, side, entry, opened=None):
    """One trade per coin, strategy, side and entry price (a candle hitting two Fib levels is still one trade)."""
    return f"{coin}|{kind}|{side}|{float(entry):.8g}"


def record(results, now=None):
    """Add every new 'enter' setup from a scan as a paper trade."""
    now = now or time.time(); added = 0
    with LOCK:
        keys = {s["key"] for s in SIGNALS} | {sig_id(s["coin"], s.get("kind", "fib"), s.get("side", "LONG"), s["entry"]) for s in SIGNALS}
        for r in results:
            for z in r.get("setups") or []:
                if z.get("state") != "enter" or not z.get("entry"): continue
                side = z.get("side", r.get("dir", "LONG")); d = 1 if side == "LONG" else -1
                key = f"{r['base']}|{z['name']}|{z['entry']:.8g}"
                sid = sig_id(r["base"], z.get("kind", "fib"), side, z["entry"])
                if key in keys or sid in keys: continue
                e = float(z["entry"])
                SIGNALS.append(dict(key=key, id=f"{int(now)}-{len(SIGNALS)}", coin=r["base"], sym=r["sym"], setup=z["name"],
                                    kind=z.get("kind", "fib"), side=side, entry=e, tp=float(z["tp"]),
                                    liq=e * (1 - d * LIQ), hold=float(z.get("hold", 5)), warn=list(z.get("warn") or []),
                                    opened=int(now), status="open", closed=None, exit=None, pnl_pct=0.0, pnl=0.0,
                                    best=0.0, worst=0.0, last=e, spread=float(r.get("spread") or 0.0),
                                    stop=float(z["stop"]) if z.get("stop") else None,
                                    ema20d=z.get("ema20d")))
                keys.add(key); keys.add(sid); added += 1
        if added: STATE["dirty"] = True
    return added


def cost(s, status):
    """Trading cost as a fraction of the position. Kraken: market entry (0.05% + half the spread), target = limit
    order (0.02% maker), other exits market (0.05% + half the spread). Old KuCoin trades: 0.08% round trip."""
    if not s["sym"].startswith("PF_"): return FEE_RT
    sp = s.get("spread") or 0.0
    return 0.0005 + sp / 2 + (0.0002 if status == "target" else 0.0005 + sp / 2 + (0.0005 if status == "stopped" else 0.0))


def update(get_candles, now=None):
    """Move every open paper trade forward using 1h candles (high/low) since it was opened.
    get_candles(sym) -> DataFrame with t,o,h,l,c (including the forming candle)."""
    now = now or time.time(); changed = False
    with LOCK: open_ = [s for s in SIGNALS if s["status"] == "open"]
    cache = {}
    for s in open_:
        try:
            if s["sym"] not in cache: cache[s["sym"]] = get_candles(s["sym"])
            df = cache[s["sym"]]
        except Exception:
            continue
        if df is None or not len(df): continue
        d = 1 if s["side"] == "LONG" else -1; e = s["entry"]; N = MARGIN * LEV
        deadline = s["opened"] + s["hold"] * 86400
        rows = df[df.t + 3600 > s["opened"]]          # candles overlapping the time after entry
        res = None
        for t, h, l, c in zip(rows.t.values, rows.h.values, rows.l.values, rows.c.values):
            if t >= deadline: break
            adv = (e - l) / e if d == 1 else (h - e) / e
            fav = (h - e) / e if d == 1 else (e - l) / e
            s["worst"] = max(s["worst"], adv * 100); s["best"] = max(s["best"], fav * 100)
            if s.get("stop") and ((l <= s["stop"]) if d == 1 else (h >= s["stop"])): res = ("stopped", s["stop"], int(t) + 1800); break
            if adv >= LIQ: res = ("liquidated", s["liq"], int(t) + 1800); break
            if (h >= s["tp"]) if d == 1 else (l <= s["tp"]): res = ("target", s["tp"], int(t) + 1800); break
        last = float(df.c.values[-1]); s["last"] = last
        if res is None and now >= deadline:
            before = df[df.t < deadline]
            px = float(before.c.values[-1]) if len(before) else last
            res = ("time exit", px, int(deadline))
        if res:
            status, px, tclose = res
            move = d * (px - e) / e
            s.update(status=status, exit=float(px), closed=max(int(s["opened"]), min(int(tclose), int(now))),
                     pnl_pct=round(move * 100, 3),
                     pnl=round(-MARGIN if status == "liquidated" else N * (move - cost(s, status)), 2))
            changed = True
        else:
            move = d * (last - e) / e
            s.update(pnl_pct=round(move * 100, 3), pnl=round(N * (move - cost(s, "open")), 2))
    if changed:
        with LOCK: STATE["dirty"] = True
    return changed


COMBO_KINDS = ("fibS1d", "trend", "trendS", "fibS4")     # order = priority when signals arrive together
COMBO_LIMITS = {"fibS4": 2, "fibS1d": 1}; COMBO_SLOTS = 3; COMBO_MARGIN = 500.0


def combo(sig):
    """Replay the combo rules on the logged signals, exactly as tested: a 1,500 EUR account, 500 EUR x2 per trade,
    at most 3 trades open, at most 2 '4h Fib short v2' and 1 '1d Fib short' at a time, never two trades on the same
    coin, signals with a warning (incl. night signals) skipped. P&L is shown for 500 EUR margin."""
    RANKS = {k: i for i, k in enumerate(COMBO_KINDS)}
    cand = sorted((s for s in sig if s.get("kind") in COMBO_KINDS and not s.get("warn")), key=lambda s: (s["opened"], RANKS[s["kind"]]))
    open_, taken, skipped = [], [], []
    for s in cand:
        open_ = [o for o in open_ if o["status"] == "open" or (o["closed"] or 0) > s["opened"]]
        lim = COMBO_LIMITS.get(s["kind"])
        if (len(open_) >= COMBO_SLOTS or any(o["coin"] == s["coin"] for o in open_)
                or (lim is not None and sum(o["kind"] == s["kind"] for o in open_) >= lim)):
            skipped.append(s["id"]); continue
        taken.append(s["id"]); open_.append(s)
    by = {s["id"]: s for s in sig}; k = COMBO_MARGIN / MARGIN
    T = [by[i] for i in taken]; closed = [s for s in T if s["status"] != "open"]
    return {"taken": taken, "skipped": skipped, "trades": len(T), "closed": len(closed),
            "wins": sum(s["pnl"] > 0 for s in closed), "liq": sum(s["status"] == "liquidated" for s in closed),
            "pnl": round(sum(s["pnl"] for s in closed) * k, 2), "open_pnl": round(sum(s["pnl"] for s in T if s["status"] == "open") * k, 2),
            "open": [by[i]["coin"] for i in taken if by[i]["status"] == "open"], "margin": COMBO_MARGIN,
            "backtest": {"profit": 6450, "days": 1095, "per_day": 5.9, "won": 77, "dd": 26, "account": 1500}}


def summary():
    with LOCK: sig = [dict(s) for s in SIGNALS]
    return {"signals": sig, "store": STATE["store"], "err": STATE["err"], "github": bool(GH_TOKEN),
            "margin": MARGIN, "lev": LEV, "started": min((s["opened"] for s in sig), default=None), "combo": combo(sig)}
