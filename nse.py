"""NSE closing prices: the backup for when Yahoo's prices fail.

Uses NSE's own free data server (https://www.nseindia.com/nse-mcp; no key, non-commercial use).
It is called only after Yahoo has failed for a stock, up to 50 symbols a call.
NSE gives a price but no market cap, so each good Yahoo scan leaves a small "base" for the stock
(share count, price, 12-month profit, ROE, ROCE...). Backup market cap = remembered shares x NSE close.
BSE-only stocks (numeric codes) are not on NSE and are not covered.
"""
import json, time, urllib.request
from datetime import date, datetime

URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"
BATCH = 50
MAX_CALLS = 40        # per run
MAX_AGE = 7           # days a remembered base stays usable
MAX_MOVE = 0.15       # a bigger price move since then may be a split or bonus: do not trust the share count
KEEP = ("name", "latest_q", "ret1y", "sales_q", "sales_growth", "growth_src", "np_q", "ttm_np", "equity", "roe", "roce")

calls = 0
_quotes = {}          # symbol -> (close, "YYYY-MM-DD") or None when NSE has no answer
_broken = 0


def covers(sym):
    return bool(sym) and not sym.isdigit()


def _fetch(syms):
    global calls
    calls += 1
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "get_bulk_quote", "arguments": {"symbols": syms}}}).encode()
    req = urllib.request.Request(URL, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    raw = urllib.request.urlopen(req, timeout=30).read().decode()
    if not raw.lstrip().startswith("{"):       # event-stream form of the same answer
        raw = next(l[5:] for l in raw.splitlines() if l.startswith("data:"))
    res = json.loads(raw)["result"]
    if res.get("isError"):
        raise ValueError("NSE returned an error")
    out = {}
    for q in json.loads(res["content"][0]["text"])["quotes"]:
        if q.get("symbol") and isinstance(q.get("close"), (int, float)) and q["close"] > 0 and q.get("date"):
            out[q["symbol"]] = (float(q["close"]), q["date"])
    return out


def price(sym, nearby=(), today=None):
    """(close, date) from NSE, or None. `nearby`: symbols likely to be needed next, fetched in the same call."""
    global _broken
    if not covers(sym):
        return None
    if sym not in _quotes:
        if calls >= MAX_CALLS or _broken >= 3:
            return None
        want = [sym] + [s for s in dict.fromkeys(nearby) if covers(s) and s != sym and s not in _quotes][:BATCH - 1]
        try:
            got = _fetch(want)
            _broken = 0
        except Exception as e:
            _broken += 1
            print("NSE backup: call failed,", type(e).__name__, flush=True)
            time.sleep(1)
            return None
        for s in want:
            _quotes[s] = got.get(s)
    q = _quotes[sym]
    if q is None or _age(q[1], today) > MAX_AGE:      # suspended or thinly traded: too old to use
        return None
    return q


def _age(d, today=None):
    return ((today or date.today()) - datetime.strptime(d, "%Y-%m-%d").date()).days


def base_of(r, today=None):
    """What to remember from a good Yahoo row, or None."""
    if not (covers(r["sym"]) and r.get("price") and r.get("mcap")) or r.get("px_src") == "nse" or r.get("src") == "tapetide":
        return None
    return {**{k: r.get(k) for k in KEEP}, "p": r["price"], "sh": r["mcap"] / r["price"], "d": str(today or date.today())}


def reprice(r, base, nearby=(), today=None):
    """Fill price, market cap and P/E of row r from NSE. True if it worked."""
    if not base or _age(base["d"], today) > MAX_AGE:
        return False
    q = price(r["sym"], nearby, today)
    if not q or abs(q[0] / base["p"] - 1) > MAX_MOVE:
        return False
    r["price"], r["mcap"], r["px_src"] = q[0], base["sh"] * q[0], "nse"
    np = r.get("ttm_np")
    r["pe"] = r["mcap"] / np if np and np > 0 else None
    if r.get("ret1y") is None:
        r["ret1y"] = base.get("ret1y")
    if not r.get("name") or r["name"] == r["sym"]:
        r["name"] = base.get("name") or r["sym"]
    return True


def row_from(sym, base, nearby=(), today=None):
    """A whole row when Yahoo gave nothing at all: last good figures + today's NSE price. None if not possible."""
    if not base:
        return None
    r = {"sym": sym, **{k: base.get(k) for k in KEEP}, "price": None, "mcap": None, "pe": None}
    return r if reprice(r, base, nearby, today) else None
