"""Offline research helpers. No forecasts, orders or changes to the research DB."""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
from statistics import median

from hithink import DEFAULT_DB, codes_of, day, valid_num


def load_rows(db, code, kind, source, cutoff):
    # Do not present the current cache as a vintage that predated collection.
    rows = {}
    for uid, payload in db.execute("""SELECT uid,payload FROM observations
            WHERE source=? AND code=? AND kind=? AND substr(captured,1,10)<=?
            ORDER BY captured""", (source, code, kind, str(cutoff))):
        rows[uid] = json.loads(payload)
    return rows


def trend(db, code, source, cutoff):
    keys = ("operating_income", "parent_holder_net_profit", "accounts_receivable",
            "assets_total", "act_cash_flow_net", "pay_fixed_assets_etc_cash")
    if source == "archive-eastmoney":
        tables = ("income", "balance", "cashflow")
        fields = ("TOTAL_OPERATE_INCOME", "PARENT_NETPROFIT", "ACCOUNTS_RECE",
                  "TOTAL_ASSETS", "NETCASH_OPERATE", "CONSTRUCT_LONG_ASSET")
        keys = ("total_operating_income", *keys[1:])
    else:
        tables = ("income", "balance", "cash")
        fields = keys
    series = [load_rows(db, code, k, source, cutoff) for k in tables]
    result = []
    for period in sorted(set().union(*series)):
        if any(period not in s for s in series):
            result.append(dict(period=period, issue="MISSING_STATEMENT"))
            continue
        items = [s[period] for s in series]
        dates = [str(day(x["report_date_ms"])) if source == "hithink" else x["NOTICE_DATE"][:10]
                 for x in items]
        if not all(period <= d <= str(cutoff) for d in dates):
            result.append(dict(period=period, issue="CHECK_PUBLICATION"))
            continue
        values = {k: items[i//2].get(field) for i, (k, field) in enumerate(zip(keys, fields))}
        lag = max((date.fromisoformat(d)-date.fromisoformat(period)).days for d in dates)
        result.append(dict(period=period, disclosed=dates, max_lag_days=lag,
                           vintage="CHECK_LATER_VERSION" if lag > 150 else "ORIGINAL_NOT_VERIFIED",
                           **values))
    return result


def percentile(current, history, minimum):
    sample = [x for x in history if valid_num(x) and x > 0]
    if not valid_num(current) or current <= 0 or len(sample) < minimum:
        return dict(n=len(sample), percentile=None)
    rank = sum((x < current) + .5 * (x == current) for x in sample)
    return dict(n=len(sample), percentile=round(100*rank/len(sample), 2))


def valuations(db, codes, session, cutoff, peers):
    series = {c: load_rows(db, c, "valuation", "hithink", cutoff) for c in codes}
    result = {}
    for code, values in series.items():
        current = values.get(str(session), {})
        result[code] = {}
        for metric in ("pe_ttm", "pb_mrq"):
            x = current.get(metric)
            windows = {}
            for years in (3, 5, 10):
                start = session - timedelta(days=365*years)
                prior = [r.get(metric) for d, r in values.items() if str(start) <= d < str(session)]
                windows[str(years)] = percentile(x, prior, 200*years)
            if peers:
                sample = [s.get(str(session), {}).get(metric) for c, s in series.items() if c != code]
                windows["other_peers"] = percentile(x, sample, 3)
                positive = [v for v in sample if valid_num(v) and v > 0]
                windows["other_peers"]["median"] = median(positive) if len(positive) >= 3 else None
            result[code][metric] = {"value": x, "raw_snapshot_distribution": windows}
    return result


def review(payload):
    """User-supplied total return indices on aligned sessions, including dividends once."""
    records = payload["series"]
    dates = [date.fromisoformat(r["date"]) for r in records]
    if not dates or dates != sorted(set(dates)) or str(dates[0]) != payload["start"]:
        raise ValueError("unaligned dates")
    if dates[0] <= date.fromisoformat(payload["decision_date"]):
        raise ValueError("start must follow decision")
    stock, benchmark = ([r[k] for r in records] for k in ("stock_tr", "benchmark_tr"))
    if not all(valid_num(v) and v > 0 for v in stock + benchmark):
        raise ValueError("positive total-return indices required")
    cost = payload["round_trip_fraction"]
    if not valid_num(cost) or not 0 <= cost < 1:
        raise ValueError("invalid round-trip cost as fraction of initial capital")
    peak, drawdown = stock[0], 0
    output = {}
    for i, dt in enumerate(dates):
        peak = max(peak, stock[i])
        drawdown = min(drawdown, stock[i]/peak-1)
        for horizon in (30, 90, 365, 1095):
            elapsed = (dt-dates[0]).days
            if horizon in output or not horizon <= elapsed <= horizon+10:
                continue
            ret, base = stock[i]/stock[0]-1-cost, benchmark[i]/benchmark[0]-1
            output[horizon] = dict(end=str(dt), net_return=ret, benchmark_return=base,
                                   excess=ret-base, gross_drawdown=drawdown,
                                   vs_idle_cash_at_zero_interest=ret)
    return {"mode": "COUNTERFACTUAL_ONLY", "horizons_calendar_days": output}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("trend", "valuation", "review"))
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--source", choices=("hithink", "archive-eastmoney"), default="hithink")
    p.add_argument("--codes")
    p.add_argument("--as-of", type=date.fromisoformat)
    p.add_argument("--session", type=date.fromisoformat)
    p.add_argument("--comparable-peers", action="store_true")
    p.add_argument("--input", type=Path)
    a = p.parse_args()
    if a.mode == "review":
        if not a.input:
            p.error("--input required")
        result = review(json.loads(a.input.read_text("utf-8-sig")))
    else:
        if not a.codes or not a.as_of:
            p.error("--codes and --as-of required")
        codes = codes_of(a.codes)
        with sqlite3.connect(a.db.resolve().as_uri()+"?mode=ro", uri=True) as db:
            if a.mode == "trend":
                result = {c: trend(db, c, a.source, a.as_of) for c in codes}
            else:
                if not a.session or a.session > a.as_of or a.source != "hithink":
                    p.error("select a session no later than --as-of and use hithink")
                result = valuations(db, codes, a.session, a.as_of, a.comparable_peers)
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
