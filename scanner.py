#!/usr/bin/env python3
"""Turnaround GEMS scanner.

Pulls quarterly results from Yahoo Finance (free, no key) for every symbol in
candidates.txt, computes ROE and ROCE from TTM profit, tests the six conditions
and writes data.js (read by index.html) and state.json.

Usage:
  .venv/bin/python scanner.py                  scan everything
  .venv/bin/python scanner.py --only STLTECH,TIPSMUSIC
  .venv/bin/python scanner.py --notify         desktop notification for NEW matches
"""
import argparse, json, math, os, subprocess, sys, time, warnings
from datetime import datetime, timedelta

warnings.filterwarnings("ignore")
import yfinance as yf

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- Your conditions (edit here) -------------------------------------------
RULES = {
    "mcap_min": 500, "mcap_max": 25000,   # market cap, Rs Cr
    "sales_growth_min": 26,               # YoY quarterly sales growth, %
    "pe_min": 5, "pe_max": 150,           # price / TTM EPS
    "roe_min": 10,                        # TTM net profit / equity, %
    "roce_min": 10,                       # TTM EBIT / (equity + debt), %
    "result_after": "2026-09-30",         # latest quarter must end on/after this
}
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
    """Sum of the 4 most recent quarters, or None if any is missing."""
    if series is None:
        return None
    vals = [num(v) for v in series.iloc[:4]]
    return sum(vals) if len(vals) == 4 and None not in vals else None


def scan_one(sym):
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

    ttm_ni = ttm(ni)
    ttm_ebit = ttm(ebit)
    if ttm_ebit is None and pbt is not None:
        p, i = ttm(pbt), ttm(intr) if intr is not None else 0
        ttm_ebit = (p + (i or 0)) if p is not None else None

    eq = num(row(b, "Stockholders Equity", "Common Stock Equity").iloc[0]) if row(b, "Stockholders Equity", "Common Stock Equity") is not None else None
    debt_row = row(b, "Total Debt")
    debt = num(debt_row.iloc[0]) if debt_row is not None else 0
    debt = debt or 0

    info = {}
    for attempt in range(3):
        try:
            info = t.info or {}
        except Exception:
            info = {}
        if info.get("marketCap"):
            break
        time.sleep(1.5 * (attempt + 1))
    price, mcap = num(info.get("currentPrice")), num(info.get("marketCap"))

    out = {
        "sym": sym, "name": info.get("shortName") or sym,
        "latest_q": str(latest.date()),
        "price": price,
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
    R = RULES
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


NTFY_TOPIC = "gems-24045bddfcdb"  # free push alerts: install the ntfy app and subscribe to this topic


def ntfy(text):
    import urllib.request
    try:
        req = urllib.request.Request("https://ntfy.sh/" + NTFY_TOPIC, data=text.encode(),
                                     headers={"Title": "Turnaround GEMS", "Tags": "chart_with_upwards_trend"})
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception as e:
        print("ntfy failed:", type(e).__name__)
        return False


def alert_text(rows_by_sym, new):
    lines = [f"Turnaround GEMS: {len(new)} new match(es)"]
    for sym in new[:10]:
        r = rows_by_sym[sym]
        g = f"{r['sales_growth']:+.0f}%" if r.get("sales_growth") is not None else "n/a"
        lines.append(f"\n{r.get('name', sym)} ({sym})\nMcap Rs {r['mcap']:,.0f} Cr | P/E {r['pe']:.1f}\nROE {r['roe']:.0f}% | ROCE {r['roce']:.0f}% | Sales YoY {g}")
    if len(new) > 10:
        lines.append(f"\n...and {len(new) - 10} more")
    return "\n".join(lines)


SLIM = ("sym", "name", "mcap", "pe", "roe", "roce", "sales_growth", "latest_q", "status")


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
               "rules": RULES, "new": new or [], "counts": counts,
               "rows": [{k: r.get(k) for k in SLIM} for r in matches]}
    with open(os.path.join(out_dir, "data.js"), "w") as f:
        f.write("window.SCAN = " + json.dumps(payload, default=str, separators=(",", ":")) + ";\n")


FAIL_LABEL = {"mcap": "market cap", "sales_growth": "sales growth", "pe": "P/E", "roe": "ROE", "roce": "ROCE", "fresh": "quarter date"}


def result_alert(events):
    """events: list of scanned rows whose newest quarter just appeared."""
    lines = [f"Results in, still matching: {len(events)} compan{'y' if len(events) == 1 else 'ies'}"]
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
    ap.add_argument("--mode", choices=("full", "fast"), default="full",
                    help="full = every symbol; fast = only stocks that have not yet reported the current quarter")
    ap.add_argument("--delay", type=float, default=0.5)
    ap.add_argument("--dir", default=HERE, help="folder holding candidates.txt, state.json and data.js")
    ap.add_argument("--today", help="override today's date (YYYY-MM-DD), for testing")
    ap.add_argument("--test-telegram", action="store_true", help="send a test message and exit")
    a = ap.parse_args()
    if a.test_telegram:
        ntfy("Turnaround GEMS: test message. Alerts are connected.")
        print("sent" if telegram("Turnaround GEMS: test message. Alerts are connected.") else "not sent (check token and chat id)")
        return

    D = a.dir
    all_syms = open(os.path.join(D, "candidates.txt")).read().split()
    state_path = os.path.join(D, "state.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"matched": []}
    first_run = not os.path.exists(state_path)
    had_seen = "seen" in state
    state.setdefault("seen", {}); state.setdefault("status", {}); state.setdefault("rows", {})
    today = datetime.strptime(a.today, "%Y-%m-%d").date() if a.today else datetime.utcnow().date()
    target = quarter_target(today)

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
        if recheck:
            n = sum(state["status"].get(s) == "no data" for s in all_syms)
            print(f"season re-check for quarter {target}: including {n} no-data stocks", flush=True)
            state["recheck"] = str(target)
        else:
            syms = [s for s in all_syms if state["status"].get(s) != "no data"]
            print(f"full mode: skipping {len(all_syms) - len(syms)} no-data stocks (re-checked once a season)", flush=True)

    rows = []
    for i, s in enumerate(syms, 1):
        for attempt in range(3):
            try:
                rows.append(scan_one(s))
                break
            except Exception as e:
                if attempt == 2:
                    rows.append({"sym": s, "status": "error", "error": str(e)[:120]})
                time.sleep(2 + attempt * 3)
        if i % 20 == 0 or i == len(syms):
            print(f"{i}/{len(syms)}  matches so far: {sum(r.get('status') == 'match' for r in rows)}", flush=True)
        time.sleep(a.delay)

    revived = [r["sym"] for r in rows if state["status"].get(r["sym"]) == "no data" and r.get("status") not in ("no data", "error")]
    if revived:
        print("back in the scan (Yahoo now has data):", revived, flush=True)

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
            notify("Turnaround GEMS", f"{len(new)} new match(es): " + ", ".join(new[:5]))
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
    print("done. matches:", len(matched), "| new:", new[:10], "| results in:", [r["sym"] for r in events][:10])


if __name__ == "__main__":
    main()
