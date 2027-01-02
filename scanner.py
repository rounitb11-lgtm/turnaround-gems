#!/usr/bin/env python3
"""Turnaround GEMS scanner.

Pulls quarterly results from Yahoo Finance (free, no key) for every symbol in
candidates.txt, computes ROE and ROCE from TTM profit, tests the conditions
and writes data.js (read by index.html) and state.json.

If Yahoo's prices fail, nse.py supplies NSE closing prices instead.

Usage:
  .venv/bin/python scanner.py                  scan everything
  .venv/bin/python scanner.py --only STLTECH,TIPSMUSIC
  .venv/bin/python scanner.py --notify         desktop notification for NEW matches
"""
import argparse, json, math, os, subprocess, sys, time, warnings
from datetime import datetime, timedelta

warnings.filterwarnings("ignore")
import yfinance as yf
import tapetide as tt
import nse

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- Your conditions (edit here) -------------------------------------------
RULES = {
    "mcap_min": 1000, "mcap_max": 25000,   # market cap, Rs Cr
    "sales_growth_min": 26,               # YoY quarterly sales growth, %
    "pe_min": 5, "pe_max": 150,           # price / TTM EPS
    "roe_min": 10,                        # TTM net profit / equity, %
    "roce_min": 10,                       # TTM EBIT / (equity + debt), %
    "result_after": "2026-09-30",         # latest quarter must end on/after this
    "inst_min": 1,                        # FIIs or DIIs (either one alone) hold at least this %, latest quarter
}
# Microcaps (incl. small caps and SME stocks) are judged on tighter quality rules.
MICRO_RULES = {**RULES, "mcap_min": 200, "mcap_max": 1000, "sales_growth_min": 30, "roe_min": 20, "roce_min": 20}

# Each universe has its own stock list, saved state, output file and alert label.
UNIVERSES = {
    "main":  {"rules": RULES, "cand": "candidates.txt", "state": "state.json", "out": "data.js", "var": "SCAN", "label": "Turnaround GEMS"},
    "micro": {"rules": MICRO_RULES, "cand": "micro_candidates.txt", "state": "state_micro.json", "out": "data_micro.js", "var": "MICRO", "label": "GEMS Microcaps"},
}
U = UNIVERSES["main"]
LIST_QUARTER = "2026-09-30"   # the two lists hold this quarter; December 2026 results go to the Q3 section (q3.py)
CR = 1e7


def ticker_for(sym):
    return f"{sym}.BO" if sym.isdigit() else f"{sym}.NS"


def num(x):
    try:
        x = float(x)
        return None if math.isnan(x) else x
    except Exception:
        return None


def row(df, *names):
    for n in names:
        if df is not None and n in df.index:
            return df.loc[n]
    return None


def ttm(series):
    """Trailing twelve months: the 4 most recent quarters, or the 2 most recent half-years
    for companies (mostly SME) that report every six months. The periods must run back to
    back; if one is missing (e.g. Sep 2025 then Sep 2026) the result is None, not a wrong sum."""
    if series is None or len(series) < 2:
        return None
    idx = list(series.index)
    step = abs((idx[0] - idx[1]).days)
    n = 4 if 60 < step < 120 else 2 if 150 < step < 220 else None
    if n is None or len(idx) < n:
        return None
    if any(not (step - 45 < abs((idx[i] - idx[i + 1]).days) < step + 45) for i in range(n - 1)):
        return None
    vals = [num(v) for v in series.iloc[:n]]
    return sum(vals) if None not in vals else None


def ttm_from_annual(q, a):
    """TTM when the quarterly/half-yearly history has a gap: last full financial year
    + the periods reported since - the same periods a year earlier."""
    if q is None or a is None or len(a) == 0:
        return None
    L = q.index[0]
    fy = [d for d in a.index if d <= L]
    if not fy:
        return None
    A = max(fy)
    total = num(a[A])
    if total is None:
        return None
    for d in [d for d in q.index if d > A]:
        prev = [p for p in q.index if abs((d - p).days - 365) <= 20]
        cur, old = num(q[d]), (num(q[prev[0]]) if prev else None)
        if cur is None or old is None:
            return None
        total += cur - old
    return total


def one_year_return(t, info):
    """Share price change over the last 12 months, in %. Yahoo's 52-week change first, price history as a fallback."""
    ch = num(info.get("52WeekChange"))
    if ch is not None:
        return ch * 100
    try:
        h = t.history(period="1y", auto_adjust=True)["Close"].dropna()
        if len(h) > 100 and h.iloc[0] > 0:
            return (h.iloc[-1] / h.iloc[0] - 1) * 100
    except Exception:
        pass
    return None


def scan_one(sym, tries=3):
    t = yf.Ticker(ticker_for(sym))
    q = t.quarterly_income_stmt
    b = t.quarterly_balance_sheet
    if q is None or q.empty or b is None or b.empty:
        return {"sym": sym, "status": "no data"}
    q = q.sort_index(axis=1, ascending=False)
    b = b.sort_index(axis=1, ascending=False)
    cols = list(q.columns)
    latest = cols[0]

    rev = row(q, "Total Revenue", "Operating Revenue")
    ni = row(q, "Net Income Common Stockholders", "Net Income")
    ebit = row(q, "EBIT")
    pbt = row(q, "Pretax Income")
    intr = row(q, "Interest Expense")

    # YoY sales growth: same quarter last year
    growth = None
    if rev is not None:
        cur = num(rev[latest])
        for c in cols[1:]:
            if abs((latest - c).days - 365) <= 20:
                prev = num(rev[c])
                if cur is not None and prev and prev > 0:
                    growth = (cur / prev - 1) * 100
                break

    annual = {}
    def T(series, *names):
        """TTM from back-to-back periods, else from the annual figures (fetched only if needed)."""
        v = ttm(series)
        if v is None and series is not None:
            if "df" not in annual:
                try:
                    annual["df"] = t.income_stmt.sort_index(axis=1, ascending=False)
                except Exception:
                    annual["df"] = None
            v = ttm_from_annual(series.sort_index(ascending=False), row(annual["df"], *names))
        return v

    ttm_ni = T(ni, "Net Income Common Stockholders", "Net Income")
    ttm_ebit = T(ebit, "EBIT")
    if ttm_ebit is None and pbt is not None:
        p, i = T(pbt, "Pretax Income"), T(intr, "Interest Expense") if intr is not None else 0
        ttm_ebit = (p + (i or 0)) if p is not None else None

    eq = num(row(b, "Stockholders Equity", "Common Stock Equity").iloc[0]) if row(b, "Stockholders Equity", "Common Stock Equity") is not None else None
    debt_row = row(b, "Total Debt")
    debt = num(debt_row.iloc[0]) if debt_row is not None else 0
    debt = debt or 0

    info = {}
    for attempt in range(tries):
        try:
            info = t.info or {}
        except Exception:
            info = {}
        if info.get("marketCap"):
            break
        if attempt < tries - 1:
            time.sleep(1.5 * (attempt + 1))
    price, mcap = num(info.get("currentPrice")), num(info.get("marketCap"))
    ret1y = one_year_return(t, info)

    out = {
        "sym": sym, "name": info.get("shortName") or sym,
        "latest_q": str(latest.date()),
        "price": price,
        "ret1y": ret1y,
        "mcap": mcap / CR if mcap else None,
        "sales_q": (num(rev[latest]) / CR) if rev is not None and num(rev[latest]) else None,
        "sales_growth": growth,
        "growth_src": "yahoo" if growth is not None else "screener prefilter",
        "np_q": (num(ni[latest]) / CR) if ni is not None and num(ni[latest]) is not None else None,
        "ttm_np": ttm_ni / CR if ttm_ni is not None else None,
        "equity": eq / CR if eq else None,
        "pe": (mcap / ttm_ni) if (mcap and ttm_ni and ttm_ni > 0) else None,
        "roe": (ttm_ni / eq * 100) if (ttm_ni is not None and eq and eq > 0) else None,
        "roce": (ttm_ebit / (eq + debt) * 100) if (ttm_ebit is not None and eq and eq + debt > 0) else None,
    }
    return evaluate(out)


def evaluate(r):
    R = U["rules"]
    checks = {
        "mcap": r["mcap"] is not None and R["mcap_min"] < r["mcap"] < R["mcap_max"],
        # Yahoo often lacks the year-ago quarter's revenue. The candidate list was already
        # filtered on Screener for sales growth, so trust that when Yahoo has no figure.
        "sales_growth": (r["sales_growth"] > R["sales_growth_min"]) if r["sales_growth"] is not None else True,
        "pe": r["pe"] is not None and R["pe_min"] < r["pe"] < R["pe_max"],
        "roe": r["roe"] is not None and r["roe"] > R["roe_min"],
        "roce": r["roce"] is not None and r["roce"] > R["roce_min"],
        "fresh": r["latest_q"] >= R["result_after"],
    }
    missing = [k for k in ("mcap", "pe", "roe", "roce") if r[k] is None]
    r["checks"] = checks
    r["passed"] = sum(checks.values())
    r["status"] = "match" if all(checks.values()) else ("incomplete" if missing and all(v for k, v in checks.items() if k not in missing) else "no match")
    r["missing"] = missing
    return r


def notify(title, msg):
    if sys.platform != "darwin":
        return
    subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "{title}"'], check=False)


def telegram(text):
    """Send a Telegram message to every chat id in TELEGRAM_CHAT_ID (comma separated).
    Needs TELEGRAM_BOT_TOKEN. Each person must press Start on the bot once first."""
    import urllib.parse, urllib.request
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not token or not chats:
        return False
    ok = 0
    for chat in chats:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data), timeout=20)
            ok += 1
        except Exception as e:
            print("telegram failed for one chat:", type(e).__name__)
    return ok > 0


NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()  # private topic name, kept in a GitHub secret


def ntfy(text):
    import urllib.request
    if not NTFY_TOPIC:
        return False
    try:
        req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=text.encode(),
                                     headers={"Title": "Turnaround GEMS", "Tags": "chart_with_upwards_trend"})
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception as e:
        print("ntfy failed:", type(e).__name__)
        return False


def alert_text(rows_by_sym, new):
    lines = [f"{U['label']}: {len(new)} new match(es)"]
    for sym in new[:10]:
        r = rows_by_sym[sym]
        g = f"{r['sales_growth']:+.0f}%" if r.get("sales_growth") is not None else "n/a"
        lines.append(f"\n{r.get('name', sym)} ({sym})\nMcap Rs {r['mcap']:,.0f} Cr | P/E {r['pe']:.1f}\nROE {r['roe']:.0f}% | ROCE {r['roce']:.0f}% | Sales YoY {g}"
                     + (f" | 1Y return {r['ret1y']:+.0f}%" if r.get('ret1y') is not None else "")
                     + (f"\nFII {r['fii'] or 0:.1f}% | DII {r['dii'] or 0:.1f}%" if r.get('sh_q') else ""))
    if len(new) > 10:
        lines.append(f"\n...and {len(new) - 10} more")
    return "\n".join(lines)


SLIM = ("sym", "name", "mcap", "pe", "roe", "roce", "sales_growth", "ret1y", "listed", "latest_q", "status", "src", "fii", "dii", "sh_q")


def quarter_target(today):
    """Most recent quarter end strictly before `today` (the quarter companies are reporting now)."""
    ends = [datetime(y, m, d).date() for y in (today.year - 1, today.year) for m, d in ((3, 31), (6, 30), (9, 30), (12, 31))]
    return max(e for e in ends if e < today)


def write_outputs(rows, done, total, new=None, out_dir=HERE):
    """Write data.js for the page. Only matches are shipped in full; other rows are just counted,
    which keeps the file small so the page loads fast."""
    matches = sorted((r for r in rows if r.get("status") == "match"), key=lambda r: -(r.get("roe") or 0))
    counts = {k: sum(1 for r in rows if r.get("status") == k) for k in ("match", "incomplete", "no match", "no data", "error")}
    payload = {"generated": datetime.now().strftime("%d %b %Y, %H:%M"), "done": done, "total": total,
               "rules": U["rules"], "new": new or [], "counts": counts,
               "rows": [{k: r.get(k) for k in SLIM} for r in matches]}
    with open(os.path.join(out_dir, U["out"]), "w") as f:
        f.write(f"window.{U['var']} = " + json.dumps(payload, default=str, separators=(",", ":")) + ";\n")
    seal_file(os.path.join(out_dir, U["out"]))


def seal_file(path):
    """Write path + '.enc': the file encrypted for the site's key (vault_pub.txt). Only the
    login password can open it, so the public repository never holds readable results."""
    pem = os.path.join(HERE, "vault_pub.txt")
    if not os.path.exists(pem):
        return
    import base64
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    pub = serialization.load_pem_public_key(open(pem, "rb").read())
    k, iv = AESGCM.generate_key(256), os.urandom(12)
    wk = pub.encrypt(k, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    b = lambda x: base64.b64encode(x).decode()
    with open(path + ".enc", "w") as f:
        json.dump({"k": b(wk), "iv": b(iv), "c": b(AESGCM(k).encrypt(iv, open(path, "rb").read(), None))}, f)


FAIL_LABEL = {"mcap": "market cap", "sales_growth": "sales growth", "pe": "P/E", "roe": "ROE", "roce": "ROCE", "fresh": "quarter date", "inst": "FII/DII holding"}


def result_alert(events):
    """events: list of scanned rows whose newest quarter just appeared."""
    lines = [f"{U['label']}: results in, still matching: {len(events)} compan{'y' if len(events) == 1 else 'ies'}"]
    for r in events[:12]:
        head = f"\n{r.get('name', r['sym'])} ({r['sym']}), quarter to {r['latest_q']}"
        if r.get("status") == "match":
            g = f"{r['sales_growth']:+.0f}%" if r.get("sales_growth") is not None else "n/a"
            lines.append(f"{head}\n  MATCH: sales {g} | ROE {r['roe']:.0f}% | ROCE {r['roce']:.0f}% | P/E {r['pe']:.1f}")
        else:
            failed = [FAIL_LABEL[k] for k, v in (r.get("checks") or {}).items() if not v]
            lines.append(f"{head}\n  No match. Failed: {', '.join(failed) or r.get('status')}")
    if len(events) > 12:
        lines.append(f"\n...and {len(events) - 12} more")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma separated symbols")
    ap.add_argument("--notify", action="store_true", help="send alerts for new matches and new results")
    ap.add_argument("--mode", choices=("full", "fast", "probe", "test", "q4micro", "q3", "q3replay"), default="full",
                    help="full = every symbol; fast = only stocks that have not yet reported the current quarter")
    ap.add_argument("--delay", type=float, default=0.5)
    ap.add_argument("--dir", default=HERE, help="folder holding the stock list, state and output files")
    ap.add_argument("--universe", choices=tuple(UNIVERSES), default="main", help="main = ₹1,000-25,000 Cr; micro = ₹200-1,000 Cr incl. SME")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    ap.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    a = ap.parse_args()
    if a.mode == "test":
        ok = ntfy("Turnaround GEMS: test alert. Phone alerts are working.")
        print("test alert sent" if ok else "test alert NOT sent (is the NTFY_TOPIC secret set?)")
        return
    if a.test_telegram:
        ntfy("Turnaround GEMS: test message. Alerts are connected.")
        print("sent" if telegram("Turnaround GEMS: test message. Alerts are connected.") else "not sent (check token and chat id)")
        return

    if a.mode == "q4micro":           # one-off test: Microcaps rules on the Q4 FY26 results
        if not tt.enabled():
            print("q4micro: TAPETIDE_TOKEN is not set"); return
        import q4micro
        q4micro.run(a.dir, ntfy, seal_file)
        return
    if a.mode in ("q3", "q3replay"):   # Q3 FY27: every listed company, checked as it reports
        if not tt.enabled():
            print("q3: TAPETIDE_TOKEN is not set"); return
        import q3
        q3.run(a.dir, ntfy, seal_file, RULES, MICRO_RULES, SLIM, notify=a.notify,
               replay=("2026-09-30", "2026-11-03", "2026-11-13") if a.mode == "q3replay" else None,
               yahoo=lambda s: scan_one(s, 2))
        return
    if a.mode == "probe":
        ok = nse.price("RELIANCE", ("INFY", "TCS"))
        print("NSE price backup:", f"reachable, prices dated {ok[1]}" if ok else "NOT reachable from here", flush=True)
        if not tt.enabled():
            print("probe: TAPETIDE_TOKEN is not set"); return
        if a.universe == "main":
            tt.probe()
        return

    global U
    U = UNIVERSES[a.universe]
    D = a.dir
    all_syms = open(os.path.join(D, U["cand"])).read().split()
    state_path = os.path.join(D, U["state"])
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"matched": []}
    first_run = not os.path.exists(state_path)
    had_seen = "seen" in state
    state.setdefault("seen", {}); state.setdefault("status", {}); state.setdefault("rows", {}); state.setdefault("src", {})
    base = state.setdefault("base", {})     # last good Yahoo figures per stock, for the NSE price backup
    use_tt = tt.enabled()
    today = datetime.strptime(a.today, "%Y-%m-%d").date() if a.today else datetime.utcnow().date()
    target = min(quarter_target(today), datetime.strptime(LIST_QUARTER, "%Y-%m-%d").date())

    syms = a.only.split(",") if a.only else all_syms
    if a.mode == "fast" and not a.only:
        if (today - target).days > 75 or not had_seen:
            print(f"fast mode: outside results window for quarter {target} (or no baseline yet); nothing to do")
            return
        syms = [s for s in all_syms
                if state["seen"].get(s, "") < str(target) and state["status"].get(s) not in ("no data", "error")]
        if not syms:
            print(f"fast mode: every stock has reported quarter {target}; nothing to do")
            return
        print(f"fast mode: {len(syms)} stocks still to report quarter {target}", flush=True)
    elif a.mode == "full" and not a.only and had_seen:
        # Stocks Yahoo has no data for are skipped, except in the first full scan of each
        # results season, when all of them are re-checked in case Yahoo has added them.
        recheck = state.get("recheck") != str(target)
        if use_tt:
            pass                     # no-data stocks go to Tapetide instead of being skipped
        elif recheck:
            n = sum(state["status"].get(s) == "no data" for s in all_syms)
            print(f"season re-check for quarter {target}: including {n} no-data stocks", flush=True)
            state["recheck"] = str(target)
        else:
            syms = [s for s in all_syms if state["status"].get(s) != "no data"]
            print(f"full mode: skipping {len(all_syms) - len(syms)} no-data stocks (re-checked once a season)", flush=True)

    def tt_row(s):
        """Tapetide figures for s, or None (nothing there / this run's call budget used up)."""
        nonlocal use_tt
        try:
            r = tt.scan(s, target)
        except tt.Budget:
            return "budget"
        except RuntimeError as e:      # token refused: stop using Tapetide this run
            print(str(e), flush=True); use_tt = False
            return None
        except Exception:
            return None
        if not r.get("latest_q"):
            return None
        r = evaluate(r)
        if r.get("status") == "match" and r.get("ret1y") is None:
            try:
                tt.add_return(r)       # one extra call a week per matched stock
            except Exception:
                pass
        return r

    # If Yahoo fails for many stocks in a row it is probably down: stop retrying each stock (the waits
    # alone would outlast the job) and only test it again every 25th stock, until it answers.
    y_fails, nse_used = 0, 0
    rows, tt_used, tt_budget, frozen = [], 0, 0, 0
    for i, s in enumerate(syms, 1):
        r = None
        if use_tt and (state["src"].get(s) == "tt" or state["status"].get(s) == "no data"):
            r = tt_row(s)              # Yahoo has nothing for these: go straight to Tapetide
        if r is None or r == "budget":
            budget_hit = r == "budget"
            r = None
            down = y_fails >= 8
            tries = 1 if down else 3
            for attempt in range(tries):
                if down and i % 25:
                    r = {"sym": s, "status": "error", "error": "Yahoo not answering"}
                    break
                try:
                    r = scan_one(s, tries)
                    break
                except Exception as e:
                    if attempt == tries - 1:
                        r = {"sym": s, "status": "error", "error": str(e)[:120]}
                    else:
                        time.sleep(2 + attempt * 3)
            if r.get("mcap"):
                y_fails = 0
                b = nse.base_of(r, today)
                if b:
                    base[s] = b
            elif s in base:                 # Yahoo had this stock before, so this is a failure, not a gap
                y_fails += 1
                ahead = [x for x in syms[i:] if x in base]
                if r.get("status") in ("no data", "error"):
                    r2 = nse.row_from(s, base[s], ahead, today)
                    if r2:
                        r = evaluate(r2)
                elif nse.reprice(r, base[s], ahead, today):
                    r = evaluate(r)
                nse_used += r.get("px_src") == "nse"
            if use_tt and not budget_hit and r.get("status") in ("no data", "incomplete", "error") and state["src"].get(s) != "tt":
                r2 = tt_row(s)
                if isinstance(r2, dict):
                    r = r2
            if budget_hit and r.get("status") in ("no data", "error") and s in state["rows"]:
                r = state["rows"][s]   # keep the last Tapetide answer until next run's budget
            tt_budget += budget_hit
        if r.get("src") == "tapetide":
            state["src"][s] = "tt"; tt_used += 1
        elif r.get("status") not in ("no data", "error"):
            state["src"].pop(s, None)
        if (r.get("latest_q") or "") > LIST_QUARTER:   # has reported a later quarter: keep its September entry
            r = state["rows"].get(s) or {"sym": s, "status": state["status"].get(s, "no match"), "latest_q": state["seen"].get(s)}
            frozen += 1
        rows.append(r)
        if i % 20 == 0 or i == len(syms):
            print(f"{i}/{len(syms)}  matches so far: {sum(r.get('status') == 'match' for r in rows)}", flush=True)
        time.sleep(a.delay)

    # Seventh condition: FIIs or DIIs (either alone) hold at least inst_min % in the latest quarter.
    # Checked only for stocks that pass the other six; answers are cached for a week.
    inst = {"checked": 0, "failed": 0, "no data": 0, "waiting": 0, "errors": 0}
    if use_tt:
        table = tt.inst_map()      # FII/DII of every stock in range, for the snapshot lists on the page
        if U is UNIVERSES["main"] and table:
            with open(os.path.join(D, "inst.js"), "w") as f:
                f.write("window.INST=" + json.dumps({"generated": datetime.now().strftime("%d %b %Y"), "min": RULES["inst_min"],
                                                     "h": table}, separators=(",", ":")) + ";\n")
            seal_file(os.path.join(D, "inst.js"))
        print(f"FII/DII table: {len(table)} stocks", flush=True)
    for r in rows:
        if r.get("status") != "match":
            continue
        if not use_tt:
            r["status"], r["missing"] = "incomplete", ["inst"]; inst["waiting"] += 1
            continue
        try:
            h = tt.holding(r["sym"])
        except tt.Budget:
            inst["waiting"] += 1
            if state["status"].get(r["sym"]) != "match":
                r["status"], r["missing"] = "incomplete", ["inst"]
            else:                                  # keep last run's verdict until there is budget
                old = state["rows"].get(r["sym"]) or {}
                r.update({k: old.get(k) for k in ("fii", "dii", "sh_q")})
            continue
        except Exception:
            h = None; inst["errors"] += 1
        inst["checked"] += 1
        r["checks"] = {**(r.get("checks") or {}), "inst": tt.inst_ok(h, U["rules"]["inst_min"])}
        if h:
            r["fii"], r["dii"], r["sh_q"] = h.get("fii"), h.get("dii"), h.get("as_of")
        if h is None:
            r["status"], r["missing"] = "incomplete", ["inst"]; inst["no data"] += 1
        elif not r["checks"]["inst"]:
            r["status"] = "no match"; inst["failed"] += 1
    print(f"FII/DII check: {inst['checked']} checked, {inst['failed']} below {U['rules']['inst_min']}%, "
          f"{inst['no data']} without shareholding data, {inst['waiting']} waiting, {inst['errors']} errors", flush=True)

    print(f"NSE price backup: {nse_used} stocks, {nse.calls} calls", flush=True)
    if use_tt or tt_used:
        tt.save_cache()
        print(f"tapetide: {tt_used} stocks from Tapetide, {tt.calls} calls this run, {tt_budget} waiting for the next run", flush=True)
    print(f"kept at the September quarter: {frozen} stocks that have since reported", flush=True)
    revived = [r["sym"] for r in rows if state["status"].get(r["sym"]) == "no data" and r.get("status") not in ("no data", "error")]
    if revived:
        print("back in the scan (Yahoo now has data):", len(revived), "stocks", flush=True)

    # newest quarter appearing for a stock = "result is in"
    events = [r for r in rows if r.get("latest_q") and had_seen
              and r["latest_q"] > state["seen"].get(r["sym"], "") and r["latest_q"] >= str(target)]

    for r in rows:
        s = r["sym"]
        if a.only:
            break
        state["status"][s] = r.get("status")
        if r.get("latest_q"):
            state["seen"][s] = r["latest_q"]
        if r.get("status") == "match":
            state["rows"][s] = {k: r.get(k) for k in SLIM}
        else:
            state["rows"].pop(s, None)

    if a.only:
        all_rows = rows
    else:
        all_rows = [state["rows"][s] if s in state["rows"] else {"sym": s, "status": state["status"].get(s, "no data")} for s in all_syms]

    matched = [r["sym"] for r in all_rows if r.get("status") == "match"]
    new = [m for m in matched if m not in state["matched"]]
    if a.notify and not first_run:
        by_sym = {r["sym"]: r for r in rows}
        if new:
            notify(U["label"], f"{len(new)} new match(es): " + ", ".join(new[:5]))
            msg = alert_text({**state["rows"], **by_sym}, new)
            telegram(msg); ntfy(msg)
        ev = [r for r in events if r["sym"] not in new and r.get("status") == "match"]  # matches only; no-match results stay silent
        if ev:
            msg = result_alert(ev)
            telegram(msg); ntfy(msg)
    if not a.only:
        state["matched"] = matched
        state["updated"] = datetime.now().isoformat()
        json.dump(state, open(state_path, "w"), separators=(",", ":"))
    write_outputs(all_rows, len(syms) if a.only else len(all_syms), len(syms) if a.only else len(all_syms), new, D)
    # counts only: the Actions log of a public repository is public
    print("done. matches:", len(matched), "| new:", len(new), "| results in:", len(events))


if __name__ == "__main__":
    main()
