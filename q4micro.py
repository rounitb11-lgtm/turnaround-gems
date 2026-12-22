"""One-off test: the Microcaps rules applied to the Q4 FY26 results (quarter ending Mar 2026).

Rules (same as the Microcaps section):
  market cap Rs 200-1,000 Cr, sales YoY > 30%, ROE > 20%, ROCE > 20%, P/E 5-150.
Figures as they stood when Q4 FY26 results were out:
  - sales growth: Mar 2026 quarter vs Mar 2025 quarter (half-year Mar 2026 vs Mar 2025 for SME
    companies that report half-yearly)
  - ROE / ROCE: TTM to Mar 2026 (FY26), on the Mar 2026 balance sheet
  - market cap and P/E: share price on 29 May 2026 (the results deadline) x today's share count
  - FIIs or DIIs (either alone) held at least 1% in the Mar 2026 shareholding filing
Each match is sent to the phone (ntfy). Logs print counts only (public repository).
Answers are kept in tt_cache.json, so a run cut short by the daily limit picks up where it stopped.
"""
import json, os, time
from datetime import date
import tapetide as tt

RULES = dict(mcap_min=200, mcap_max=1000, growth=30, roe=20, roce=20, pe_min=5, pe_max=150, inst=1)
Q_END, Q_PREV = date(2026, 3, 31), date(2025, 3, 31)
PRICE_DAY = "2026-05-29"


def _sym_path(sym):
    import urllib.parse
    return "/stocks/" + urllib.parse.quote(tt.tt_symbol(sym))


def _col(t, label_end, *names):
    """Value of row `names` in the column whose period ends on label_end."""
    if not t:
        return None
    ends = [tt._end(p) for p in t["periods"]]
    vals = tt._row(t, *names)
    if vals is None or label_end not in ends:
        return None
    return tt._n(vals[ends.index(label_end)])


def _half_revenue(sym, c):
    """Revenue of the half-years ending Mar 2026 and Mar 2025, from the fundamentals series."""
    if "h2" not in c:
        r = tt.get(_sym_path(sym) + "/fundamentals", metrics="revenue", period_type="half_year",
                   **{"from": "2024-10-01", "to": "2026-03-31"})
        by = {}
        for x in (r or {}).get("data") or [] if isinstance(r, dict) else []:
            if x.get("metric") == "revenue" and tt._n(x.get("value")) is not None:
                by.setdefault(x.get("basis"), {})[str(x.get("period_end"))[:10]] = tt._n(x["value"])
        pick = next((v for v in by.values() if "2026-03-31" in v and "2025-03-31" in v), None)
        c["h2"] = [pick["2026-03-31"], pick["2025-03-31"]] if pick else None
    return tuple(c["h2"]) if c["h2"] else (None, None)


def check(sym, c):
    """Returns (row, reason). row is filled when sym meets every rule."""
    if not c.get("q"):
        if c.get("missing"):
            return None, "no data"
        r = tt.get(_sym_path(sym) + "/financials", section="quarterly", periods=8)
        t = tt._table(r) if r else None
        if not t:
            c["missing"], c["missing_at"] = True, time.time()
            return None, "no data"
        ends = [tt._end(p) for p in t["periods"]]
        c["q"], c["q_at"] = t, time.time()
        c["latest"] = str(max(e for e in ends if e)) if any(ends) else ""
    t = c["q"]
    ends = [tt._end(p) for p in t["periods"]]
    sales = tt._row(t, "Sales", "Revenue", "Total Revenue", "Revenue from Operations")
    if sales is not None and Q_END in ends and Q_PREV in ends:
        cur, prev = tt._n(sales[ends.index(Q_END)]), tt._n(sales[ends.index(Q_PREV)])
    else:
        cur, prev = _half_revenue(sym, c)       # SME half-yearly reporters: H2 FY26 vs H2 FY25
    if cur is None or not prev or prev <= 0:
        return None, "no Mar 2026 / Mar 2025 figures"
    growth = (cur / prev - 1) * 100
    if growth <= RULES["growth"]:
        return None, "sales growth"

    # TTM to Mar 2026 from the quarters (or halves); else the FY26 annual figures
    k = [i for i, e in enumerate(ends) if e and e <= Q_END]
    sub = [ends[i] for i in k]

    def ttm(*names):
        v = tt._row(t, *names)
        x = tt._ttm(sub, [v[i] for i in k]) if v is not None else None
        if x is None:
            if "pl26" not in c:
                r = tt.get(_sym_path(sym) + "/financials", section="profit_loss", periods=3)
                c["pl26"] = tt._table(r) if r else None
            x = _col(c["pl26"], Q_END, *names)
        return x

    np_ = ttm("Net Profit", "Net Income", "PAT")
    if np_ is None or np_ <= 0:
        return None, "ROE"
    pbt = ttm("Profit before tax", "PBT")
    intr = ttm("Interest", "Finance Costs") or 0

    if "bs26" not in c:
        r = tt.get(_sym_path(sym) + "/financials", section="balance_sheet", periods=3)
        c["bs26"] = tt._table(r) if r else None
    bs = c["bs26"]
    ec, rs = _col(bs, Q_END, "Equity Capital", "Share Capital"), _col(bs, Q_END, "Reserves", "Other Equity")
    if ec is None or rs is None:
        return None, "no Mar 2026 balance sheet"
    eq = ec + rs
    debt = _col(bs, Q_END, "Borrowings", "Total Borrowings") or 0
    if eq <= 0 or pbt is None:
        return None, "ROE"
    roe, roce = np_ / eq * 100, (pbt + intr) / (eq + debt) * 100
    if roe <= RULES["roe"]:
        return None, "ROE"
    if roce <= RULES["roce"]:
        return None, "ROCE"

    # market cap on 29 May 2026 = that day's close x today's share count
    if "may26" not in c:
        r = tt.get(_sym_path(sym) + "/price", interval="daily", days=10, end_date=PRICE_DAY)
        bars = tt._bars(r) if isinstance(r, dict) else []
        c["may26"] = bars[-1][1] if bars else None
    if not c["may26"]:
        return None, "not trading in May 2026"
    qt = c.get("quote") or {}
    if not (qt.get("price") and qt.get("mcap")):
        r = tt.get(_sym_path(sym) + "/quote")
        if r:
            qt = {"price": tt._pick(r, "price", "last_price", "ltp"), "mcap": tt._pick(r, "market_cap", "mcap"),
                  "name": tt._name(r)}
            c["quote"], c["quote_at"] = qt, time.time()
    if not (qt.get("price") and qt.get("mcap")):
        px = (tt.cache().get("_meta") or {}).get("q4_px", {}).get(sym)   # price + market cap from the screen
        if px and px[0] and px[1]:
            qt = {**qt, "price": px[0], "mcap": px[1]}
    if qt.get("price") and qt.get("mcap"):
        mcap = c["may26"] * qt["mcap"] / qt["price"]
    else:                                       # no live price today: P/E from FY26 EPS instead
        if "pl26" not in c:
            r = tt.get(_sym_path(sym) + "/financials", section="profit_loss", periods=3)
            c["pl26"] = tt._table(r) if r else None
        eps = _col(c["pl26"], Q_END, "EPS in Rs", "EPS", "Basic EPS", "EPS (Rs)")
        if not eps or eps <= 0:
            return None, "no share count"
        mcap = c["may26"] / eps * np_
    if not RULES["mcap_min"] < mcap < RULES["mcap_max"]:
        return None, "market cap"
    pe = mcap / np_
    if not RULES["pe_min"] <= pe <= RULES["pe_max"]:
        return None, "P/E"

    if not c.get("board"):
        r = tt.get(_sym_path(sym) + "/listing-history")
        spans = ((r or {}).get("data") or {}).get("exchanges") or []
        live = [s for s in spans if (s.get("from") or "") <= PRICE_DAY <= (s.get("to") or "9999")] or spans
        c["board"] = ("SME" if any(s.get("segment") == "sme" for s in live) else "Main board") if live else None
    h = tt.holding(sym, "Mar 2026")
    if h is None:
        return None, "no Mar 2026 shareholding"
    if not tt.inst_ok(h, RULES["inst"]):
        return None, "FII/DII below 1%"
    return {"fii": h.get("fii"), "dii": h.get("dii"), "sym": sym, "name": qt.get("name") or sym, "board": c["board"] or "", "mcap": mcap, "pe": pe,
            "growth": growth, "roe": roe, "roce": roce, "sales": cur, "np_ttm": np_}, None


def alert(m):
    tag = f" · {m['board']}" if m["board"] else ""
    return (f"Q4 FY26 microcap test: {m['name']} ({m['sym']}){tag}\n"
            f"Sales YoY +{m['growth']:.0f}% (Mar 2026 vs Mar 2025) · ROE {m['roe']:.0f}% · ROCE {m['roce']:.0f}%\n"
            f"Mcap ₹{m['mcap']:,.0f} Cr · P/E {m['pe']:.1f} (price 29 May 2026)\n"
            f"FII {m.get('fii') or 0:.1f}% · DII {m.get('dii') or 0:.1f}% (Mar 2026)")


SCREEN = ("Market Capitalization > 100 AND Market Capitalization < 2000 AND "
          "Return on equity > 15 AND Return on capital employed > 15")


def universe(here, cache):
    """Every listed stock (NSE, BSE, SME) of Rs 100-2,000 Cr today whose FY26 (Mar 2026) ROE and ROCE
    are above 15% (Tapetide's screen: annual figures on average equity, so it never drops a stock
    that clears 20% on our basis), plus the existing microcap list. Built once, then kept."""
    meta = cache.setdefault("_meta", {})
    if not meta.get("q4_universe") or "q4_px" not in meta:
        syms, cur, px = [], None, {}
        for _ in range(80):
            kw = {"query": SCREEN, "limit": 50}
            if cur:
                kw["cursor"] = cur
            r = tt.get("/screens/fundamental", **kw)
            if not isinstance(r, dict):
                break
            data = r.get("data")
            rows = data if isinstance(data, list) else (data or {}).get("results") or (data or {}).get("rows") or []
            for x in rows:
                if isinstance(x, dict) and x.get("symbol"):
                    syms.append(x["symbol"])
                    px[x["symbol"]] = [tt._n(x.get("ltp")), tt._n(x.get("market_cap_cr"))]
            cur = (r.get("meta") or {}).get("next_cursor")
            if not cur:
                break
        if syms:
            meta["q4_universe"], meta["q4_px"] = sorted(set(syms)), px
        print("screen: stocks found:", len(set(syms)))
    old = open(os.path.join(here, "micro_candidates.txt")).read().split()
    extra = [s for s in meta.get("q4_universe", []) if s not in set(old)]
    return old + extra, len(extra)


def run(here, ntfy, seal_file):
    cache = tt.cache()
    syms, n_new = universe(here, cache)
    print("stocks to check:", len(syms), "| new from the full screen:", n_new)
    sent = set(cache.setdefault("_meta", {}).setdefault("q4micro_sent", []))
    matches, reasons, left, dbg = [], {}, 0, {}
    for i, s in enumerate(syms, 1):
        c = cache.setdefault(s, {})
        try:
            m, why = check(s, c)
        except tt.Budget:
            left = len(syms) - i + 1
            break
        except Exception as e:
            m, why = None, "error"
        if m:
            matches.append(m)
        else:
            reasons[why] = reasons.get(why, 0) + 1
            if why in ("no share count", "no Mar 2026 / Mar 2025 figures", "no Mar 2026 balance sheet"):
                dbg.setdefault(why, []).append([s, (c.get("q") or {}).get("periods", [])[-8:]])
        if i % 50 == 0:
            print(f"{i}/{len(syms)} checked, matches so far: {len(matches)}", flush=True)
            tt.save_cache()
    tt.save_cache()

    matches.sort(key=lambda m: -m["roe"])
    new = [m for m in matches if m["sym"] not in sent]
    if new:
        sme = sum(m["board"] == "SME" for m in matches)
        new_sme = sum(m["board"] == "SME" for m in new)
        ntfy(f"Q4 FY26 microcap test (full list): {len(matches)} stocks meet the Microcaps rules "
             f"({sme} SME). {len(new)} you have not been sent before ({new_sme} SME); one alert each follows."
             + (f"\n{left} stocks not checked yet (daily data limit); run again to finish." if left else ""))
        for m in new:
            ntfy(alert(m))
            sent.add(m["sym"])
            time.sleep(1)
    cache["_meta"]["q4micro_sent"] = sorted(sent)
    tt.save_cache()

    out = os.path.join(here, "q4micro.js")
    with open(out, "w") as f:
        f.write("window.Q4MICRO=" + json.dumps({"generated": time.strftime("%d %b %Y, %H:%M"), "rows": matches,
                                                "left": left, "reasons": reasons, "dbg": dbg}, separators=(",", ":")) + ";")
    seal_file(out)
    print(f"q4 micro test: {len(matches)} matches ({len(new)} alerted now), {left} left for the next run")
    print("not matched, by first failed rule:", dict(sorted(reasons.items(), key=lambda x: -x[1])))
    print(f"tapetide calls this run: {tt.calls}" + (f", quota left today: {tt.remaining}" if tt.remaining else ""))
