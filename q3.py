"""Q3 FY27 (quarter to 31 Dec 2026): every listed company, checked as it reports.

Unlike the September lists, this does not start from a fixed stock list. Tapetide's feed of results
filings says who has reported; any company of Rs 200-25,000 Cr in it is checked against the rules for
its size (RULES from Rs 1,000 Cr, MICRO_RULES below that), and each new match goes to the phone once.

Calls are kept low: the cheapest test comes first (size and FII/DII from daily tables, then the
quarterly figures, and the balance sheet only if sales growth passes).
State lives in tt_cache.json under _meta (Actions cache, never public). Logs print counts only.
"""
import json, os, time
from datetime import date, datetime, timedelta, timezone
import tapetide as tt

TARGET = "2026-12-31"
SEASON_FROM = "2027-01-01"
IST = timezone(timedelta(hours=5, minutes=30))
UNIVERSE = "Market Capitalization > 190 AND Market Capitalization < 26500"
LABEL = {"mcap": "market cap", "growth": "sales growth", "pe": "P/E", "roe": "ROE", "roce": "ROCE", "inst": "FII/DII holding"}


def now_ist():
    return datetime.now(IST)


def universe():
    """{symbol: [market cap Cr, price, name]} of every listed stock in the size range, refreshed daily."""
    meta = tt.cache().setdefault("_meta", {})
    if meta.get("uni") and tt._fresh(meta, "uni", 18):
        return meta["uni"]
    out, cur, whole = {}, None, False
    try:
        for _ in range(120):
            kw = {"query": UNIVERSE, "limit": 50}
            if cur:
                kw["cursor"] = cur
            r = tt.get("/screens/fundamental", _hold=True, **kw)
            if not isinstance(r, dict):
                break
            for x in r.get("data") or []:
                m = tt._n(x.get("market_cap_cr"))
                if x.get("symbol") and m:
                    out[x["symbol"]] = [m, tt._n(x.get("ltp")), x.get("name") or x["symbol"]]
            cur = (r.get("meta") or {}).get("next_cursor")
            if not cur:
                whole = True
                break
    except tt.Budget:
        pass
    old = meta.get("uni") or {}
    if out and (whole or len(out) >= len(old)):
        meta["uni"], meta["uni_at"] = out, time.time()
        for s, (m, p, n) in out.items():            # today's price and size, without a call per stock
            if p:
                c = tt.cache().setdefault(s, {})
                q = c.get("quote") or {}
                c["quote"] = {**q, "price": p, "mcap": m, "name": q.get("name") or n}
                c["quote_at"] = time.time()
    return meta.get("uni") or {}


def feed(since, until=None, target=TARGET):
    """{symbol: filed_at} of companies that filed results for `target` in the window, and whether it was read fully."""
    out = {}
    for _ in range(40):
        kw = {"since": since, "limit": 500}
        if until:
            kw["until"] = until
        r = tt.get("/market/results-declared", **kw)
        if not isinstance(r, dict) or not isinstance(r.get("data"), list):
            return out, False
        for x in r["data"]:
            if x.get("quarter_end") == target and x.get("symbol"):
                out.setdefault(x["symbol"], x.get("filed_at") or "")      # newest first
        m = r.get("meta") or {}
        if not m.get("has_more") or not m.get("next_until"):
            return out, True
        until = m["next_until"]
    return out, False


def growth_of(t, target):
    """YoY sales growth of the quarter ending `target`, in %."""
    ends = [tt._end(p) for p in t["periods"]]
    sales = tt._row(t, "Sales", "Revenue", "Total Revenue", "Revenue from Operations")
    if sales is None or target not in ends:
        return None
    cur = tt._n(sales[ends.index(target)])
    for e, v in zip(ends, sales):
        if e and abs((target - e).days - 365) <= 20:
            v = tt._n(v)
            return (cur / v - 1) * 100 if cur is not None and v and v > 0 else None
    return None


def rules_for(mcap, R, MR):
    return MR if mcap < R["mcap_min"] else R


def check(sym, filed, target, R, MR, guess, yahoo=None):
    """(status, row or reason). status: match, no match, incomplete, waiting (figures not out yet)."""
    c = tt.cache().setdefault(sym, {})
    stamp = f"{target}|{filed}"
    if c.get("qf") != stamp:
        tries = c.get("qn", 0) if c.get("qw") == stamp else 0
        if tries and time.time() - c.get("qt", 0) < min(6 * 3600, 900 * 2 ** tries):
            return "waiting", None
        r = tt.get(tt_path(sym) + "/financials", section="quarterly", periods=8)
        t = tt._table(r) if r else None
        ends = [e for e in (tt._end(p) for p in t["periods"]) if e] if t else []
        if not ends or max(ends) < target or target not in ends:
            c["qw"], c["qn"], c["qt"] = stamp, tries + 1, time.time()
            return "waiting", None
        c["q"], c["q_at"], c["latest"], c["qf"] = t, time.time(), str(max(ends)), stamp
        for k in ("bsf", "pl", "missing", "qw", "qn", "qt"):
            c.pop(k, None)
    g = growth_of(c["q"], target)
    if g is not None and g <= rules_for(guess, R, MR)["sales_growth_min"] and g <= R["sales_growth_min"]:
        return "no match", "growth"
    if c.get("bsf") != stamp:
        r = tt.get(tt_path(sym) + "/financials", section="balance_sheet", periods=1)
        b = tt._table(r) if r else None
        if b or not c.get("bs"):
            c["bs"] = b
        if b:
            c["bsf"] = stamp
    return settle(sym, target, R, MR, stamp, yahoo)


def tt_path(sym):
    import urllib.parse
    return "/stocks/" + urllib.parse.quote(tt.tt_symbol(sym))


def own_share(r, c):
    """Net profit as filed includes the part that belongs to outside shareholders of subsidiaries;
    TTM EPS x shares is the part that belongs to this company's own. Returns (row, higher):
    a clearly lower own profit is used for P/E and ROE at once; a clearly higher one comes back as a
    second row, to be confirmed elsewhere first (an old EPS from before a bonus or split looks the same)."""
    t, np_ = c.get("q"), r.get("ttm_np")
    eps = tt._row(t, "EPS in Rs", "EPS") if t else None
    if not (eps and np_ is not None and r.get("mcap") and r.get("price") and (r.get("equity") or 0) > 0):
        return r, None
    e = tt._ttm([tt._end(p) for p in t["periods"]], eps)
    if e is None:
        return r, None
    own = e * r["mcap"] / r["price"]
    alt = {**r, "ttm_np": own, "pe": r["mcap"] / own if own > 0 else None, "roe": own / r["equity"] * 100}
    if np_ > 0 and own < 0.9 * np_:
        return alt, None
    return r, alt if own > max(0, np_ + 0.1 * abs(np_)) else None


def second_source(sym, r, stamp, target, yahoo):
    """Yahoo's figures for a stock whose history on Tapetide is too short (recent listings). Asked every
    6 hours until it has the quarter. Sales growth stays Tapetide's when Yahoo has none."""
    c = tt.cache()[sym]
    y = c.get("yq") if c.get("yqf") == stamp else None
    if y is None and not (c.get("yqt") == stamp and tt._fresh(c, "yq", 6)):
        c["yqt"], c["yq_at"] = stamp, time.time()
        try:
            y = yahoo(sym)
        except Exception:
            y = None
        if y and y.get("latest_q") == str(target) and y.get("roe") is not None:
            c["yqf"], c["yq"] = stamp, {k: y.get(k) for k in ("ttm_np", "equity", "roe", "roce", "sales_growth", "latest_q")}
            y = c["yq"]
        else:
            y = None
    if not y:
        return None
    out = {**r, **{k: v for k, v in y.items() if v is not None}, "src": "yahoo"}
    if r.get("sales_growth") is not None:
        out["sales_growth"] = r["sales_growth"]
    out["pe"] = out["mcap"] / out["ttm_np"] if out.get("mcap") and (out.get("ttm_np") or 0) > 0 else None
    return out


def settle(sym, target, R, MR, stamp, yahoo):
    """Judge on Tapetide's figures; if something cannot be worked out, try the second source."""
    c = tt.cache()[sym]
    r, higher = own_share(tt.scan(sym, target), c)
    v, x = judge(r, target, R, MR)
    if v == "no match" and higher and judge(higher, target, R, MR)[0] != "no match":
        v, x = "incomplete", x          # would pass on its own shareholders' profit: needs confirming
    if v == "incomplete" and x != "mcap" and yahoo and r.get("mcap"):
        y = second_source(sym, r, stamp, target, yahoo)
        if y:
            v, x = judge(y, target, R, MR)
    return v, x


def judge(r, target, R, MR):
    """A rule that is clearly missed decides it; only then does a missing figure make it incomplete."""
    m = r.get("mcap")
    if not m:
        return "incomplete", "mcap"
    U = rules_for(m, R, MR)
    if not U["mcap_min"] <= m < U["mcap_max"]:
        return "no match", "mcap"
    missing = []
    for key, field, lo in (("growth", "sales_growth", "sales_growth_min"), ("roe", "roe", "roe_min"), ("roce", "roce", "roce_min")):
        if r.get(field) is None:
            missing.append(key)
        elif r[field] <= U[lo]:
            return "no match", key
    if (r.get("ttm_np") is not None and r["ttm_np"] <= 0) or (r.get("equity") is not None and r["equity"] <= 0):
        return "no match", "roe"
    if r.get("pe") is None:
        missing.append("pe")
    elif not U["pe_min"] < r["pe"] < U["pe_max"]:
        return "no match", "pe"
    if missing:
        return "incomplete", missing[0]
    r["band"] = "micro" if U is MR else "main"
    return "match", r


def upcoming(uni, q2):
    """Board meetings to approve results in the next 14 days, for stocks in the size range."""
    meta = tt.cache().setdefault("_meta", {})
    if not tt._fresh(meta, "cal", 6):
        out, cur, whole, t0 = {}, None, False, now_ist().date()
        for _ in range(12):
            kw = {"category": "results", "from": str(t0), "to": str(t0 + timedelta(days=14)), "limit": 500}
            if cur:
                kw["cursor"] = cur
            r = tt.get("/market/calendar", **kw)
            if not isinstance(r, dict):
                break
            for x in r.get("data") or []:
                if x.get("symbol") and x.get("date"):
                    out.setdefault(x["symbol"], str(x["date"])[:10])
            cur = (r.get("meta") or {}).get("next_cursor")
            if not cur:
                whole = True
                break
        if whole:
            meta["cal"], meta["cal_at"] = out, time.time()
    today = str(now_ist().date())
    rows = [[d, s, uni[s][2], round(uni[s][0]), 1 if s in q2 else 0]
            for s, d in (meta.get("cal") or {}).items() if s in uni and d >= today and 200 <= uni[s][0] < 25000]
    return sorted(rows, key=lambda x: (x[0], -x[4], -x[3]))


def run(here, ntfy, seal_file, R, MR, slim, notify=True, replay=None, yahoo=None):
    """replay=(target, since, until): dry run on an earlier quarter. No alerts, no page data."""
    target = date.fromisoformat(replay[0] if replay else TARGET)
    R = {**R, "result_after": str(target)}
    MR = {**MR, "result_after": str(target)}
    meta = tt.cache().setdefault("_meta", {})
    st = meta.setdefault("q3replay" if replay else "q3", {})
    st.setdefault("filed", {}); st.setdefault("alerted", [])
    uni = universe()
    table = tt.inst_map()
    today = str(now_ist().date())

    # 1. who has reported: the last two days every run, the whole season once a day (some rows appear late)
    sweep = st.get("swept") != today
    since = replay[1] if replay else SEASON_FROM if sweep or not st.get("read") else \
        max(SEASON_FROM, str(date.fromisoformat(st["read"]) - timedelta(days=2)))
    filed, whole = feed(since, replay[2] if replay else None, str(target))
    st["filed"].update(filed)
    if whole:
        st["read"] = today
        if sweep:
            st["swept"] = today
    in_range = [s for s in st["filed"] if s in uni and 190 < uni[s][0] < 26500]

    # 2. check each one
    res, rows, left = {}, [], 0
    order = sorted(in_range, key=lambda s: st["filed"][s], reverse=True)
    over = False
    for s in order:
        h = table.get(s)
        if h and not tt.inst_ok({"fii": h[0], "dii": h[1]}, R["inst_min"]):
            res[s] = ("no match", "inst")
            continue
        try:
            if over and tt.cache().get(s, {}).get("qf") != f"{target}|{st['filed'][s]}":
                left += 1
                continue
            v, x = check(s, st["filed"][s], target, R, MR, uni[s][0], yahoo)
            if v == "match" and s not in st["alerted"] and not replay:    # confirm on a fresh price
                tt.cache()[s].pop("quote_at", None)
                v, x = settle(s, target, R, MR, f"{target}|{st['filed'][s]}", yahoo)
            if v == "match":
                h = tt.holding(s)
                if h is None:
                    v, x = "incomplete", "inst"
                elif not tt.inst_ok(h, R["inst_min"]):
                    v, x = "no match", "inst"
                else:
                    x.update(fii=h.get("fii"), dii=h.get("dii"), sh_q=h.get("as_of"), status="match", filed=st["filed"][s][:16])
                    if not replay:
                        tt.add_return(x)
                    rows.append(x)
        except tt.Budget:
            over = True
            left += 1
            continue
        except RuntimeError:
            raise
        except Exception:
            v, x = "error", None
        res[s] = (v, x if isinstance(x, str) else None)
    rows.sort(key=lambda r: -(r.get("roe") or 0))
    count = lambda k: sum(v[0] == k for v in res.values())
    why = {}
    for v, x in res.values():
        if v != "match" and x:
            why[x] = why.get(x, 0) + 1
    print(f"Q3: {len(uni)} stocks in range, {len(st['filed'])} filings, {len(in_range)} in range, {len(rows)} matches, "
          f"{count('waiting')} waiting for figures, {count('incomplete')} incomplete, {count('error')} errors, {left} left for the next run")
    print("Q3: first rule missed:", why, "| feed read fully:", whole, "| Tapetide calls:", tt.calls, "+", tt.hold_calls, "| left today:", tt.remaining, flush=True)

    q2 = {}
    for f, band in (("state.json", "main"), ("state_micro.json", "micro")):
        try:
            for s in json.load(open(os.path.join(here, f))).get("matched") or []:
                q2[tt.tt_symbol(s)] = band
        except Exception:
            pass
    if replay:
        seen = [s for s in in_range if s in res and res[s][0] not in ("waiting", "error")]
        got, want = {r["sym"] for r in rows}, {s for s in seen if s in q2}
        print(f"replay: {len(seen)} checked; on the live lists {len(want)}, found again {len(got & want)}, missed {len(want - got)}, extra {len(got - want)}")
        out = os.path.join(here, "q3test.js")
        json.dump({"missed": {s: [res[s], tt.cache()[s].get("quote")] for s in want - got},
                   "extra": [{k: r.get(k) for k in (*slim, "band")} for r in rows if r["sym"] not in want],
                   "rows": [{k: r.get(k) for k in (*slim, "band")} for r in rows]}, open(out, "w"), default=str)
        seal_file(out)
        tt.save_cache()
        return rows

    # 3. tell the phone, once per stock
    new = [r for r in rows if r["sym"] not in st["alerted"]]
    if new and notify:
        sent = True
        for i in range(0, len(new), 8):
            part = new[i:i + 8]
            lines = [f"Q3 FY27 results: {len(new)} new match(es)" + (f", part {i // 8 + 1}" if len(new) > 8 else "")]
            for r in part:
                lines.append(f"\n{r['name']} ({r['sym']})" + (" - Microcap" if r["band"] == "micro" else "")
                             + (" - also matched in Q2" if r["sym"] in q2 else "")
                             + f"\nSales YoY +{r['sales_growth']:.0f}% | ROE {r['roe']:.0f}% | ROCE {r['roce']:.0f}%"
                             + f"\nMcap Rs {r['mcap']:,.0f} Cr | P/E {r['pe']:.1f} | FII {r['fii'] or 0:.1f}% | DII {r['dii'] or 0:.1f}%")
            ok = ntfy("\n".join(lines))
            sent = sent and ok
            if ok:
                st["alerted"] += [r["sym"] for r in part]
        print("Q3: phone alert", "sent" if sent else "NOT sent, will retry next run", "for", len(new), "stocks")

    # 4. page data
    days = {}
    for s in in_range:
        days[st["filed"][s][:10]] = days.get(st["filed"][s][:10], 0) + 1
    try:
        cal = upcoming(uni, q2)
    except tt.Budget:
        cal = []
    cal = [x for x in cal if x[1] not in st["filed"]]
    part = lambda b: {"generated": now_ist().strftime("%d %b %Y, %H:%M"), "new": [r["sym"] for r in new if r["band"] == b],
                      "rules": MR if b == "micro" else R,
                      "rows": [{**{k: r.get(k) for k in slim}, "filed": r.get("filed"), "q2": r["sym"] in q2} for r in rows if r["band"] == b]}
    out = os.path.join(here, "q3.js")
    with open(out, "w") as f:
        f.write("window.Q3=" + json.dumps({
            "generated": now_ist().strftime("%d %b %Y, %H:%M"), "total": sum(200 <= u[0] < 25000 for u in uni.values()),
            "reported": len(in_range), "waiting": count("waiting") + left, "incomplete": count("incomplete") + count("error"),
            "why": why, "look": sorted([s, uni[s][2], round(uni[s][0]), LABEL.get(x, x)] for s, (v, x) in res.items() if v == "incomplete"),
            "days": sorted(days.items()), "next": cal[:900], "main": part("main"), "micro": part("micro")},
            separators=(",", ":"), default=str) + ";\n")
    seal_file(out)
    tt.save_cache()
    return rows
