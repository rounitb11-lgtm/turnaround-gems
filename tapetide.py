"""Tapetide fallback for stocks Yahoo cannot cover (SME, BSE-only, thin NSE microcaps).

Used only when the TAPETIDE_TOKEN secret is set. Answers are cached in tt_cache.json (kept in the
Actions cache, never in the public repository), so a stock costs about one call a day:
  - quote (price, market cap): refreshed once a day
  - quarterly / half-year results + balance sheet: refreshed weekly, and every 6 hours during
    results season until the stock has reported the current quarter
Pro+ allows 2,500 calls a day and 60 a minute; RUN_BUDGET caps each run well below that.
Logs print counts only: the Actions log of a public repository is public.
"""
import calendar, json, os, time, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime

BASE = os.environ.get("TAPETIDE_BASE", "https://api.tapetide.com/v1")
TOKEN = os.environ.get("TAPETIDE_TOKEN", "").strip()
RUN_BUDGET = int(os.environ.get("TAPETIDE_RUN_BUDGET", "700"))
HOLD_BUDGET = int(os.environ.get("TAPETIDE_HOLD_BUDGET", "400"))   # shareholding calls, counted apart
HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "tt_cache.json")
MAP_PATH = os.path.join(HERE, "tt_symbols.json")   # our symbol -> Tapetide symbol, where they differ
MONTHS = {m: i for i, m in enumerate(calendar.month_abbr) if m}

calls = 0
hold_calls = 0
remaining = None   # X-RateLimit-Remaining from the last answer
_cache = None
_map = None


def enabled():
    return bool(TOKEN)


def cache():
    global _cache
    if _cache is None:
        try:
            _cache = json.load(open(CACHE_PATH))
        except Exception:
            _cache = {}
    return _cache


def save_cache():
    if _cache is not None:
        json.dump(_cache, open(CACHE_PATH, "w"), separators=(",", ":"))


def tt_symbol(sym):
    global _map
    if _map is None:
        try:
            _map = json.load(open(MAP_PATH))
        except Exception:
            _map = {}
    return _map.get(sym, sym)


class Budget(Exception):
    pass


def get(path, _hold=False, **params):
    """One API call. Returns parsed JSON, None for 'not found'; raises Budget when this run's cap is hit.
    _hold=True: a shareholding call, counted against HOLD_BUDGET instead of RUN_BUDGET."""
    global calls, remaining, hold_calls
    if (hold_calls >= HOLD_BUDGET) if _hold else (calls >= RUN_BUDGET):
        raise Budget()
    if _hold:
        hold_calls += 1; calls -= 1          # calls is bumped below; keep it for results only
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(4):
        calls += 1
        t0 = time.time()
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + TOKEN, "Accept": "application/json",
                                                   "User-Agent": "turnaround-gems-scanner"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                remaining = r.headers.get("X-RateLimit-Remaining") or remaining
                time.sleep(max(0.0, 1.05 - (time.time() - t0)))   # stay under 60 a minute
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429:                         # throttled (failed calls are not charged)
                calls -= 1
                wait = float(e.headers.get("Retry-After") or 20)
                if wait > 90 or attempt >= 2:         # daily limit reached: stop, keep cached answers
                    raise Budget()
                time.sleep(wait)
                continue
            if e.code in (401, 402, 403):
                raise RuntimeError(f"tapetide refused the token ({e.code})")
            time.sleep(3 * (attempt + 1))
        except Exception:
            time.sleep(3 * (attempt + 1))
    return None


# ---------- response shapes -> {"periods": ["Sep 2026", ...] oldest first, "rows": {name: [values]}} ----------

def _table(obj):
    """Find the statement table in a response, whichever of the known shapes it uses."""
    if isinstance(obj, dict):
        per = obj.get("periods")
        if isinstance(per, list) and per:
            if isinstance(obj.get("rows"), dict):
                return {"periods": per, "rows": obj["rows"]}
            d = obj.get("data")
            if isinstance(d, dict) and d and all(isinstance(v, dict) for v in d.values()):
                return {"periods": per, "rows": {k: [v.get(p) for p in per] for k, v in d.items()}}
        for k in ("data", "quarterly", "balance_sheet", "profit_loss", "section", "result"):
            if k in obj:
                t = _table(obj[k])
                if t:
                    return t
        if isinstance(obj.get("results"), list) and obj["results"]:
            return _table(obj["results"][0])
    if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "periods" in obj[0]:
        return _table(obj[0])            # API: "data": [ {section, periods, data: {row: {period: value}}} ]
    if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "period" in obj[0]:
        per = [x["period"] for x in obj]
        names = [k for k in obj[0] if k != "period"]
        return {"periods": per, "rows": {n: [x.get(n) for x in obj] for n in names}}
    return None


def _end(label):
    """'Sep 2026' -> date(2026, 9, 30)."""
    try:
        m, y = label.split()[:2]
        mi, yi = MONTHS[m[:3].title()], int(y)
        return date(yi, mi, calendar.monthrange(yi, mi)[1])
    except Exception:
        try:
            return datetime.strptime(label[:10], "%Y-%m-%d").date()
        except Exception:
            return None


def _row(t, *names):
    for n in names:
        for k, v in t["rows"].items():
            if k.lower() == n.lower():
                return v
    return None


def _n(x):
    try:
        x = float(x)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _ttm(ends, vals):
    """Sum of back-to-back periods covering 12 months: 4 quarters or 2 half-years, else None."""
    pts = [(e, _n(v)) for e, v in zip(ends, vals) if e]
    if len(pts) < 2:
        return None
    step = (pts[-1][0] - pts[-2][0]).days
    k = 4 if step < 140 else 2 if step < 230 else 0
    if not k or len(pts) < k:
        return None
    last = pts[-k:]
    for (a, _), (b, _) in zip(last, last[1:]):
        if abs((b - a).days - step) > 45:
            return None
    if any(v is None for _, v in last):
        return None
    return sum(v for _, v in last)


def _ttm_annual(ends, vals, a_ends, a_vals):
    """Last financial year + the periods after it - the same periods a year earlier."""
    fy = [(e, _n(v)) for e, v in zip(a_ends, a_vals) if e and _n(v) is not None]
    if not fy:
        return None
    fy_end, fy_val = fy[-1]
    q = {e: _n(v) for e, v in zip(ends, vals) if e}
    after = [e for e in q if e > fy_end]
    if not after:
        return fy_val if fy_end == max(q) else None
    total = fy_val
    for e in after:
        prev = [p for p in q if abs((e - p).days - 365) <= 20]
        if q[e] is None or not prev or q[prev[0]] is None:
            return None
        total += q[e] - q[prev[0]]
    return total


def _pick(d, *keys):
    """First numeric value among keys (case-insensitive, also one level down in nested dicts)."""
    if not isinstance(d, dict):
        return None
    low = {k.lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low and _n(low[k.lower()]) is not None:
            return _n(low[k.lower()])
    for v in d.values():
        if isinstance(v, dict):
            x = _pick(v, *keys)
            if x is not None:
                return x
    return None


def _name(d):
    if isinstance(d, dict):
        for k in ("name", "company_name", "company"):
            if isinstance(d.get(k), str):
                return d[k]
        for v in d.values():
            n = _name(v)
            if n:
                return n
    return None


# ---------- fetching with the cache ----------

def _fresh(entry, key, hours):
    ts = entry.get(key + "_at")
    return ts and (time.time() - ts) < hours * 3600


def fetch(sym, target):
    """Cached quote + results + balance sheet for sym. None if Tapetide has nothing."""
    c = cache().setdefault(sym, {})
    tsym = tt_symbol(sym)
    path = "/stocks/" + urllib.parse.quote(tsym)
    if c.get("missing") and _fresh(c, "missing", 24 * 7):
        return None
    reported = c.get("latest", "") >= str(target)
    in_season = (date.today() - target).days <= 75
    fin_hours = 24 * 7 if (reported or not in_season) else 12
    if not (_fresh(c, "q", fin_hours) and c.get("q")):
        r = get(path + "/financials", section="quarterly", periods=8)
        t = _table(r) if r else None
        if not t:
            c["missing"], c["missing_at"] = True, time.time()
            return None
        c.pop("missing", None)
        ends = [_end(p) for p in t["periods"]]
        latest = str(max(e for e in ends if e)) if any(ends) else ""
        new_period = latest != c.get("latest")
        c["q"], c["q_at"], c["latest"] = t, time.time(), latest
        if new_period or not c.get("bs"):             # balance sheet only changes with a new result
            r = get(path + "/financials", section="balance_sheet", periods=1)
            c["bs"] = _table(r) if r else None
            c.pop("pl", None)
    if not _fresh(c, "quote", 20):
        r = get(path + "/quote")
        if r:
            c["quote"] = {"price": _pick(r, "price", "last_price", "ltp", "current_price", "close"),
                          "mcap": _pick(r, "market_cap", "marketcap", "mcap", "market_cap_cr", "marketCap"),
                          "ret1y": _pick(r, "return_1y", "change_1y", "one_year_return", "returns_1y", "52w_change",
                                         "week52_change", "change_52w"),
                          "name": _name(r)}
            c["quote_at"] = time.time()
    return c


def scan(sym, target):
    """Same output shape as scanner.scan_one, from Tapetide figures (all values in Rs crore)."""
    c = fetch(sym, target)
    if not c or not c.get("q"):
        return {"sym": sym, "status": "no data"}
    t, bs, qt = c["q"], c.get("bs"), c.get("quote") or {}
    ends = [_end(p) for p in t["periods"]]
    sales = _row(t, "Sales", "Revenue", "Total Revenue", "Revenue from Operations")
    ni = _row(t, "Net Profit", "Net Income", "PAT")
    pbt = _row(t, "Profit before tax", "PBT")
    intr = _row(t, "Interest", "Finance Costs")
    if not any(ends) or sales is None:
        return {"sym": sym, "status": "no data"}
    li = max(i for i, e in enumerate(ends) if e)
    latest = ends[li]

    growth = None
    cur = _n(sales[li])
    for i, e in enumerate(ends):
        if e and abs((latest - e).days - 365) <= 20:
            prev = _n(sales[i])
            if cur is not None and prev and prev > 0:
                growth = (cur / prev - 1) * 100

    def T(vals, *annual_names):
        if vals is None:
            return None
        v = _ttm(ends, vals)
        if v is None:
            if "pl" not in c:
                try:
                    r = get("/stocks/" + urllib.parse.quote(tt_symbol(sym)) + "/financials", section="profit_loss", periods=3)
                    c["pl"] = _table(r) if r else None
                except Budget:
                    return None
            pl = c.get("pl")
            if pl:
                a = _row(pl, *annual_names)
                if a is not None:
                    v = _ttm_annual(ends, vals, [_end(p) for p in pl["periods"]], a)
        return v

    ttm_ni = T(ni, "Net Profit", "Net Income", "PAT")
    ttm_pbt = T(pbt, "Profit before tax", "PBT")
    ttm_int = T(intr, "Interest", "Finance Costs") if intr is not None else 0
    eq = debt = None
    if bs:
        ec, rs = _row(bs, "Equity Capital", "Share Capital"), _row(bs, "Reserves", "Other Equity")
        bw = _row(bs, "Borrowings", "Borrowing", "Total Borrowings")   # lenders: "Borrowing"
        if ec is not None and rs is not None:
            eq = (_n(ec[-1]) or 0) + (_n(rs[-1]) or 0)
        debt = (_n(bw[-1]) or 0) if bw is not None else 0
    mcap = qt.get("mcap")
    if mcap and mcap > 5e7:                            # given in rupees, not crore
        mcap = mcap / 1e7
    out = {
        "sym": sym, "name": qt.get("name") or sym, "src": "tapetide",
        "latest_q": str(latest), "price": qt.get("price"), "ret1y": qt.get("ret1y"),
        "mcap": mcap, "sales_q": cur, "sales_growth": growth,
        "growth_src": "tapetide" if growth is not None else "screener prefilter",
        "np_q": _n(ni[li]) if ni is not None else None,
        "ttm_np": ttm_ni, "equity": eq,
        "pe": (mcap / ttm_ni) if (mcap and ttm_ni and ttm_ni > 0) else None,
        "roe": (ttm_ni / eq * 100) if (ttm_ni is not None and eq and eq > 0) else None,
        "roce": ((ttm_pbt + (ttm_int or 0)) / (eq + (debt or 0)) * 100)
                if (ttm_pbt is not None and eq and eq + (debt or 0) > 0) else None,
    }
    return out


HIST_PATH = "/price"          # GET /v1/stocks/{symbol}/price?days=&interval=&end_date= (from the API spec)


def _bars(r):
    """[(date_str, close)] oldest first, from a price-history response (objects or '|' rows)."""
    out = []
    data = r.get("data") if isinstance(r, dict) else r
    if isinstance(data, dict):
        data = data.get("bars") or data.get("prices") or data.get("data")
    cols = ((r.get("meta") or {}).get("columns") or "").split("|") if isinstance(r, dict) else []
    for b in data or []:
        if isinstance(b, str) and cols:
            b = dict(zip(cols, b.split("|")))
        if isinstance(b, dict) and _n(b.get("close")):
            out.append((str(b.get("date", ""))[:10], _n(b["close"])))
    return out


def _history(sym, **kw):
    """Price-history call: (bars oldest first, first_stored_date)."""
    r = get("/stocks/" + urllib.parse.quote(tt_symbol(sym)) + HIST_PATH, interval="daily", **kw)
    if not isinstance(r, dict):
        return [], None
    first = ((r.get("meta") or {}).get("coverage") or {}).get("first_stored_date")
    return _bars(r), first


def _holding_from(r, period=None):
    """{'fii', 'dii', 'as_of'} for `period` ('Mar 2026'), or the latest quarter, from a shareholding answer."""
    x = r
    while isinstance(x, dict) and "periods" not in x and "data" in x:
        x = x["data"]                              # API: {"data": {"data": [ {period_type, periods, data} ]}}
    pats = [p for p in (x if isinstance(x, list) else [x]) if isinstance(p, dict) and p.get("periods")]
    t = next((p for p in pats if p.get("period_type") == "quarterly"), pats[0] if pats else None)
    if not t:
        return None
    d = t.get("data") or {}
    F, D = d.get("FIIs") or {}, d.get("DIIs") or {}
    known = [p for p in set(F) | set(D) if _end(p) and (_n(F.get(p)) is not None or _n(D.get(p)) is not None)]
    per = period or max(known, key=_end, default=None)
    if per not in known:
        return None
    return {"fii": _n(F.get(per)), "dii": _n(D.get(per)), "as_of": per}


def holding(sym, period=None):
    """FII and DII holding (% of shares) for sym, latest quarter or `period`. Refreshed weekly;
    a failed refresh falls back to the last answer. None when Tapetide has no shareholding."""
    if not period:
        m = (cache().get("_meta") or {}).get("inst") or {}
        if tt_symbol(sym) in m:
            f, d = m[tt_symbol(sym)][:2]
            return {"fii": f, "dii": d, "as_of": "latest"}
    c = cache().setdefault(sym, {})
    key = "sh_" + period.replace(" ", "") if period else "sh"
    if key in c and _fresh(c, key, 24 * 7 if not period else 24 * 365):
        return c[key]
    r = get("/stocks/" + urllib.parse.quote(tt_symbol(sym)) + "/shareholding", _hold=True)
    h = _holding_from(r, period) if r else None
    if h is None and r is None and c.get(key):
        return c[key]                              # call failed: keep the last answer
    c[key], c[key + "_at"] = h, time.time()
    return h


INST_SCREEN = ("Market Capitalization > 100 AND Market Capitalization < 30000 AND "
               "FII holding >= 0 AND DII holding >= 0")


def inst_map():
    """{symbol: [fii, dii]} for every listed stock of Rs 100-30,000 Cr, latest shareholding filing,
    from the screen endpoint (50 stocks a call, about 50 calls). Refreshed once a day."""
    meta = cache().setdefault("_meta", {})
    if meta.get("inst") and _fresh(meta, "inst", 20):
        return meta["inst"]
    out, cur = {}, None
    try:
        for _ in range(120):
            kw = {"query": INST_SCREEN, "limit": 50}
            if cur:
                kw["cursor"] = cur
            r = get("/screens/fundamental", _hold=True, **kw)
            if not isinstance(r, dict):
                break
            for x in r.get("data") or []:
                rv = (x or {}).get("ratio_values") or {}
                f, d = _n(rv.get("FII holding")), _n(rv.get("DII holding"))
                if x.get("symbol") and (f is not None or d is not None):
                    out[x["symbol"]] = [f, d, x.get("name") or ""]
            cur = (r.get("meta") or {}).get("next_cursor")
            if not cur:
                break
    except Budget:
        pass
    if len(out) > len(meta.get("inst") or {}) * 0.8:     # keep the old table if this one came back short
        meta["inst"], meta["inst_at"] = out, time.time()
    return meta.get("inst") or {}


def inst_ok(h, minimum=1.0):
    """At least `minimum` % held by FIIs, or by DIIs (each on its own)."""
    return bool(h) and ((h.get("fii") or 0) >= minimum or (h.get("dii") or 0) >= minimum)


def add_return(row):
    """Fill row['ret1y'] from price history: 1-year change, or change since listing for newer stocks
    (then row['listed'] = 'Aug 2026'). Reference price refreshed weekly; a listing price never changes."""
    c = cache().setdefault(row["sym"], {})
    price = (c.get("quote") or {}).get("price")
    ref = c.get("ref2")
    if "ref2" not in c or (not (ref or {}).get("listed") and not _fresh(c, "ref2", 24 * 7)):
        year_ago = date.fromordinal(date.today().toordinal() - 365)
        bars, first = _history(row["sym"], days=20, end_date=str(year_ago))
        if bars:
            ref = {"close": bars[-1][1]}
        elif first and first > str(year_ago):
            d0 = datetime.strptime(first, "%Y-%m-%d").date()
            bars, _ = _history(row["sym"], days=12, end_date=str(date.fromordinal(d0.toordinal() + 12)))
            ref = {"close": bars[0][1], "listed": first} if bars else None
        else:
            ref = None
        if not bars and first is None:
            return row                             # no answer at all: try again next run
        c["ref2"], c["ref2_at"] = ref, time.time()
        c.pop("ref", None); c.pop("ref_at", None)
    if ref and price:
        row["ret1y"] = (price / ref["close"] - 1) * 100
        if ref.get("listed"):
            d0 = datetime.strptime(ref["listed"], "%Y-%m-%d").date()
            row["listed"] = calendar.month_abbr[d0.month] + " " + str(d0.year)
    return row


def probe():
    """Test run: show the response SHAPE (keys only, no figures) for a few known stocks."""
    def shape(o, d=0):
        if isinstance(o, dict):
            return {k: shape(v, d + 1) for k, v in list(o.items())[:25]} if d < 3 else "{...}"
        if isinstance(o, list):
            return [shape(o[0], d + 1)] if o else []
        return type(o).__name__
    for sym in ("APS", "544809"):
        for p, kw in (("/financials", {"section": "quarterly", "periods": 2}),
                      ("/financials", {"section": "balance_sheet", "periods": 1}), ("/quote", {})):
            try:
                r = get("/stocks/" + sym + p, **kw)
            except Exception as e:
                print(sym, p, "error:", type(e).__name__, str(e)[:80]); continue
            t = _table(r) if r else None
            print(sym, p, kw.get("section", ""), "| found" if r else "| not found",
                  "| table rows:", sorted(t["rows"])[:14] if t else None, "| periods:", len(t["periods"]) if t else 0)
            if p == "/quote" or not t:
                print("   shape:", json.dumps(shape(r))[:900])
    for path in ("/search?q=Milkfood", "/stocks/search?q=Milkfood", "/stocks?search=Milkfood"):
        try:
            r = get(path.split("?")[0], **dict([path.split("?")[1].split("=")]))
            print("search", path, "->", json.dumps(shape(r))[:300] if r else "not found")
        except Exception as e:
            print("search", path, "error:", type(e).__name__)
    print("calls used:", calls)
