"""Read-only HiThink REST pilot. Research only. No account/trade/monitor access."""
import argparse
from datetime import date, datetime, time as dt_time, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request

CN = timezone(timedelta(hours=8))
BASE = "https://fuyao.aicubes.cn/api/"
PILOT = ("601965.SH", "601318.SH", "600406.SH", "600036.SH", "002594.SZ", "601899.SH")
STATEMENTS = {"income": "income-statements", "balance": "balance-sheets",
              "cash": "cash-flow-statements"}
FIELDS = {"income": "parent_holder_net_profit", "balance": "assets_total",
          "cash": "act_cash_flow_net"}
DEFAULT_DB = Path.home() / ".personal-ashare-investor" / "research.sqlite3"


class Blocked(Exception):
    """Messages contain no server text, response body or credentials."""


def key_for_free_account():
    name = "HITHINK_FINANCE_API_KEY"
    key = os.environ.get(name, "").strip()
    if not key and os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
                key = winreg.QueryValueEx(h, name)[0].strip()
        except OSError:
            pass
    if not key:
        root = Path(os.getenv("APPDATA") or Path.home() / "AppData/Roaming") if os.name == "nt" \
            else Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = root / "hithink-finance/credentials.env"
        if path.is_file():
            for line in path.read_text("utf-8-sig").splitlines():
                field, sep, value = line.partition("=")
                if sep and field.strip() == name:
                    key = value.strip().strip("'\"")
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise Blocked("MISSING_OR_INVALID_KEY")
    return key


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def unpack(status, body):
    if not isinstance(body, dict):
        raise Blocked("INVALID_ENVELOPE")
    code = body.get("code")
    if status == 429 or code == 4001:
        raise Blocked("DAILY_LIMIT" if "daily_limited" in str(body.get("message")) else "RATE_LIMIT")
    if status != 200 or type(code) is not int or code != 0:
        raise Blocked(f"HTTP_{status}_CODE_{code if type(code) is int else 'UNKNOWN'}")
    if not isinstance(body.get("data"), dict):
        raise Blocked("INVALID_DATA")
    return body["data"]


def request(path, params, key):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-api-key": key, "Accept": "application/json"})
    try:
        try:
            reply = urllib.request.build_opener(NoRedirect).open(req, timeout=25)
        except urllib.error.HTTPError as err:
            reply = err
        with reply:
            status = reply.code
            data = reply.read(16_000_001)
            if len(data) > 16_000_000:
                raise Blocked("RESPONSE_TOO_LARGE")
            try:
                return unpack(status, json.loads(data))
            except (ValueError, UnicodeError):
                raise Blocked(f"HTTP_{status}_INVALID_JSON") from None
    except (OSError, ValueError, urllib.error.URLError):
        raise Blocked("TRANSPORT_ERROR") from None


def valid_num(x):
    return type(x) in (int, float) and math.isfinite(x)


def day(ms):
    if not valid_num(ms) or not 1e11 < ms < 1e13:
        raise ValueError("INVALID_TIMESTAMP")
    return datetime.fromtimestamp(ms / 1000, CN).date()


def stamp(d):
    return int(datetime.combine(d, dt_time.min, CN).timestamp() * 1000)


def codes_of(text):
    codes = text.upper().split(",")
    if not 1 <= len(codes) <= 10 or len(set(codes)) != len(codes) or not all(
            re.fullmatch(r"(60[0-9]{4}\.SH|00[0-9]{4}\.SZ)", c) for c in codes):
        raise ValueError("USE_1_TO_10_UNIQUE_MAINBOARD_CODES")
    return codes


def jobs(codes, session, years, events):
    group = {"thscodes": ",".join(codes)}
    start = session - timedelta(days=365 * years)
    yield "quote", "a-share/prices/snapshot", group
    yield "valuation", "a-share/valuations/snapshot", group
    yield "daily", "a-share/prices/historical-batch", dict(
        group, interval="1d", adjust="none", start=stamp(start), end=stamp(session + timedelta(days=1))-1)
    for field, path in STATEMENTS.items():
        yield field, f"a-share/financials/{path}-batch", dict(
            group, period="quarterly", start=stamp(start), end=stamp(session + timedelta(days=1))-1)
    if events:
        for code in codes:
            yield "notice", "news/notice/list", {"thscode": code, "ctime": "0", "limit": 50}
            yield "action", "a-share/corporate-actions/adjustment-factors", {
                "thscode": code, "from": start.isoformat(), "to": session.isoformat()}


def split_data(kind, data, codes):
    """Never propagate a group timestamp to an individual quote."""
    if kind == "daily" and (data.get("adjust"), data.get("interval")) != ("none", "1d"):
        raise ValueError("WRONG_BASIS")
    if kind == "notice":
        return {codes[0]: data["items"]}
    if kind == "action":
        if data.get("thscode") != codes[0]:
            raise ValueError("WRONG_SYMBOL")
        return {codes[0]: data["item"]}
    groups = {}
    for row in data["item"]:
        code = row["thscode"]
        if code not in codes or code in groups:
            raise ValueError("UNKNOWN_OR_DUPLICATE_GROUP")
        groups[code] = [row] if kind in ("quote", "valuation") else row["item"]
    return groups


def normalized(kind, code, rows, session, cutoff):
    if not isinstance(rows, list):
        raise ValueError("NOT_LIST")
    seen = {}
    for row in rows:
        if row.get("thscode", code) != code or row.get("ticker", code[:6]) != code[:6]:
            raise ValueError("WRONG_SYMBOL")
        if row.get("currency", "CNY") != "CNY":
            raise ValueError("WRONG_CURRENCY")
        if kind == "daily":
            dt = day(row["date_ms"])
            o, h, lo, c, v, amt = (row[k] for k in (
                "open_price", "high_price", "low_price", "close_price", "volume", "turnover"))
            if (dt > session or not all(map(valid_num, (o, h, lo, c, v, amt)))
                    or not 0 < lo <= min(o, c) <= max(o, c) <= h or min(v, amt) < 0):
                raise ValueError("BAD_BAR")
            uid = str(dt)
        elif kind in STATEMENTS:
            end = day(row["period_end_ms"])
            reported = day(row["report_date_ms"])
            if end > reported or reported > cutoff or end > session:
                raise ValueError("CHECK_DISCLOSURE_DATE")
            uid = str(end)
        elif kind == "notice":
            uid = row["seq"]
            if not isinstance(uid, str) or not uid or not row.get("title"):
                raise ValueError("BAD_NOTICE")
        elif kind == "action":
            uid = str(day(row["ex_date_ms"]))
            if uid > str(session):
                raise ValueError("FUTURE_ACTION")
        else:
            uid = str(session)
        if uid in seen:
            raise ValueError("DUPLICATE_RECORD")
        seen[uid] = row
    return seen


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS observations(
        source TEXT, kind TEXT, code TEXT, uid TEXT, captured TEXT, digest TEXT, payload TEXT,
        PRIMARY KEY(source,kind,code,uid,captured))""")
    return db


def save(db, source, kind, code, rows, captured):
    changes = []
    with db:
        for uid, row in rows.items():
            payload = json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False)
            digest = hashlib.sha256(payload.encode()).hexdigest()
            key = (source, kind, code, uid)
            previous = db.execute("""SELECT digest FROM observations WHERE
                source=? AND kind=? AND code=? AND uid=? ORDER BY captured DESC LIMIT 1""", key).fetchone()
            if previous and previous[0] == digest:
                continue
            db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?)",
                       (*key, captured, digest, payload))
            changes.append({"id": uid, "event": "revision" if previous else "new"})
    return changes


def secondary(codes, session):
    """Independent closing reference only. No user details or API key."""
    symbols = ",".join(c[-2:].lower()+c[:6] for c in codes)
    with urllib.request.urlopen("https://qt.gtimg.cn/q=" + symbols, timeout=12) as r:
        text = r.read(300000).decode("gb18030")
    refs = {}
    for record in text.split(";"):
        f = record.split("~")
        if len(f) > 37 and f[30][:8] == session.strftime("%Y%m%d") and f[30][8:14] >= "150000":
            if float(f[6]) > 0:
                refs[f[2]] = float(f[3])
    return refs


def summarize(parts, session, ref):
    issues, summary = [], {}
    quote = (parts.get("quote") or {}).get(str(session), {})
    price = quote.get("last_price")
    bars = parts.get("daily", {})
    last = bars.get(str(session), {})
    closing = last.get("close_price")
    summary.update(snapshot=price, daily_close=closing, secondary_close=ref)
    if not all(valid_num(p) and p > 0 for p in (price, closing, ref)):
        issues.append("MISSING_CLOSE")
    elif max(price, closing, ref)-min(price, closing, ref) > 0.005:
        issues.append("CLOSE_CONFLICT")
    if any(not valid_num(row.get(k)) or row[k] <= 0
           for row in (quote, last) for k in ("volume", "turnover")):
        issues.append("CHECK_VOLUME")
    if len(bars) >= 20:
        summary["median20_amount_cny"] = statistics.median(bars[d]["turnover"] for d in sorted(bars)[-20:])
    else:
        issues.append("SHORT_HISTORY")
    valuation = parts.get("valuation", {}).get(str(session), {})
    for metric in ("pe_ttm", "pb_mrq"):
        summary[metric] = valuation.get(metric)
        if not valid_num(summary[metric]):
            issues.append("MISSING_" + metric.upper())
    latest = {k: max(parts.get(k, {}), default=None) for k in STATEMENTS}
    summary["latest_periods"] = latest
    if not all(latest.values()) or len(set(latest.values())) != 1:
        issues.append("INCOMPLETE_OR_MISMATCHED_PERIOD")
    else:
        period = latest["income"]
        if (session-date.fromisoformat(period)).days > 145:
            issues.append("CHECK_REPORT_FRESHNESS")
        for k, metric in FIELDS.items():
            value = parts[k][period].get(metric)
            summary[metric] = value
            if not valid_num(value):
                issues.append("MISSING_" + metric.upper())
        summary["disclosed"] = {k: str(day(parts[k][period]["report_date_ms"])) for k in STATEMENTS}
    summary.update(checks=issues, status="REVIEW" if issues else "CROSS_CHECK_ONLY")
    return summary


def run(codes, session, db, getter, ref, years=5, events=False, pause=1.1):
    parts = {c: {} for c in codes}
    errors, updates, audit = [], [], []
    pending = []
    now = datetime.now(CN)
    calls = 0
    for kind, path, params in jobs(codes, session, years, events):
        requested = [params["thscode"]] if "thscode" in params else codes
        if calls:
            time.sleep(pause)
        calls += 1
        try:
            data = getter(path, params)
            captured = datetime.now(CN).isoformat()
            groups = split_data(kind, data, requested)
            audit.append(dict(endpoint=path, requested=len(requested), returned=len(groups),
                              captured=captured, batch_ms=data.get("timestamp")))
            if kind == "quote" and (day(data["timestamp"]) != session or
                                   data["timestamp"] < stamp(session) + 15*3600000 or
                                   data["timestamp"] > datetime.now(CN).timestamp()*1000 + 60000):
                raise ValueError("CHECK_BATCH_TIME")
            if kind == "valuation" and (day(data["timestamp"]) != session or
                                        data["timestamp"] > datetime.now(CN).timestamp()*1000 + 60000):
                raise ValueError("CHECK_VALUATION_TIME")
            for c in requested:
                if c not in groups or (not groups[c] and kind not in ("notice", "action")):
                    errors.append([kind, c, "MISSING_OR_EMPTY"])
                    continue
                rows = normalized(kind, c, groups[c], session, now.date())
                if kind in ("valuation", "quote"):
                    for row in rows.values():
                        row["_batch_ms"] = data["timestamp"]
                if kind in ("notice", "action"):
                    changes = save(db, "hithink", kind, c, rows, captured)
                    updates.append(dict(code=c, kind=kind, changes=changes,
                                        next_cursor=data.get("next_ctime") if kind == "notice" else None))
                else:
                    pending.append((kind, c, rows, captured))
                parts[c][kind] = rows
        except Blocked as exc:
            errors.append([kind, str(exc)])
            break
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError):
            errors.append([kind, "INVALID_OR_STALE_DATA"])
    results = {c: summarize(parts[c], session, ref.get(c[:6])) for c in codes}
    for kind, c, rows, captured in pending:
        if results[c]["checks"]:
            # Keep partial financial series for research, never a failed close or valuation.
            if kind not in STATEMENTS:
                continue
        changes = save(db, "hithink", kind, c, rows, captured)
        revisions = [item for item in changes if item["event"] == "revision"]
        if revisions and kind in STATEMENTS:
            updates.append(dict(code=c, kind=kind, changes=revisions))
            results[c]["status"] = "REVIEW"
    ok = not errors and all(row["status"] == "CROSS_CHECK_ONLY" for row in results.values())
    return dict(mode="HITHINK_CLOSE_RESEARCH", session=str(session), calls=calls, audit=audit,
                errors=errors, results=results, changes=updates, verified_trade=False,
                status="CROSS_CHECK_ONLY" if ok else "REVIEW")


def import_history(folder, code, session, db, captured):
    tables = {"income": "PARENT_NETPROFIT", "balance": "TOTAL_ASSETS", "cashflow": "NETCASH_OPERATE"}
    groups = {}
    for kind, field in tables.items():
        path = folder / f"{code[:6]}-{kind.upper()}.json"
        records = json.loads(path.read_text("utf-8-sig"))
        rows = {}
        for r in records:
            end, published = r["REPORT_DATE"][:10], r["NOTICE_DATE"][:10]
            if (r["SECURITY_CODE"] != code[:6] or end in rows or not valid_num(r[field])
                    or not date.fromisoformat(end) <= date.fromisoformat(published) <= session):
                raise ValueError("INVALID_ARCHIVE")
            rows[end] = r
        groups[kind] = rows
    if not groups["income"] or not all(set(x) == set(groups["income"]) for x in groups.values()):
        raise ValueError("PERIOD_MISMATCH")
    for kind, rows in groups.items():
        save(db, "archive-eastmoney", kind, code, rows, captured)
    return sorted(groups["income"])


def replay(folder, codes, session, db, history_folder=None):
    """Read local public market archives. Never create a simulated HiThink result."""
    def read(name):
        return json.loads((folder / (name+".json")).read_text("utf-8-sig"))
    quotes = read("quotes")
    mapping = {"income": "PARENT_NETPROFIT", "balance": "TOTAL_ASSETS", "cashflow": "NETCASH_OPERATE"}
    financial = {k: {x["SECURITY_CODE"]: x for x in read(k)} for k in mapping}
    result = {}
    captured = datetime.now(CN).isoformat()
    for code in codes:
        c = code[:6]
        q = quotes[c]
        first = datetime.strptime(q["time"], "%Y%m%d%H%M%S")
        second = q["sina"]
        good = (session == first.date() == date.fromisoformat(second["date"])
                and first.hour >= 15 and second["time"] >= "15:00:00" and q["amount_yi"] > 0
                and q["close"] == second["close"] and q["close"] > 0)
        raw = {k: financial[k][c] for k in mapping}
        periods = {r["REPORT_DATE"][:10] for r in raw.values()}
        ready = (len(periods) == 1 and all(r["REPORT_DATE"][:10] <= r["NOTICE_DATE"][:10] <= str(session)
                 and valid_num(r[mapping[k]]) for k, r in raw.items()))
        if good:
            save(db, "archive-tencent-sina", "quote", code, {str(session): q}, captured)
        if ready:
            for k, row in raw.items():
                save(db, "archive-eastmoney", k, code, {row["REPORT_DATE"][:10]: row}, captured)
        result[code] = dict(name=q["name"], tencent=q["close"], sina=second["close"],
                            close_matched=good, periods=sorted(periods), three_statements=ready,
                            disclosed={k: r["NOTICE_DATE"][:10] for k, r in raw.items()})
    ok = all(x["close_matched"] and x["three_statements"] for x in result.values())
    if history_folder:
        for code in codes:
            result[code]["history_periods"] = import_history(
                history_folder, code, session, db, datetime.now(CN).isoformat())
    return dict(mode="ARCHIVE_ONLY", session=str(session), results=result, hithink_calls=0,
                status="ARCHIVE_MATCH" if ok else "REVIEW", verified_trade=False)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["status", "sync", "replay"])
    p.add_argument("--codes", default=",".join(PILOT))
    p.add_argument("--session", type=date.fromisoformat, help="Verified last closed trading day YYYY-MM-DD")
    p.add_argument("--years", type=int, choices=range(1, 11), default=5)
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--events", action="store_true")
    p.add_argument("--archive", type=Path)
    p.add_argument("--history-folder", type=Path)
    p.add_argument("--free-confirmed", action="store_true", help="Only after confirming account free access")
    a = p.parse_args()
    codes = codes_of(a.codes)
    if a.mode == "status":
        key_for_free_account()
        print('{"status":"KEY_PRESENT_NOT_AUTHENTICATED"}')
        return 0
    if not a.session or a.session.weekday() > 4 or datetime.now(CN) < datetime.combine(a.session, dt_time(15), CN):
        raise Blocked("CHECK_CLOSED_SESSION")
    if a.mode == "sync":
        if not a.free_confirmed:
            raise Blocked("FREE_ACCESS_NOT_CONFIRMED")
        key = key_for_free_account()
        try:
            ref = secondary(codes, a.session)
        except (OSError, ValueError, UnicodeError):
            ref = {}
        with connect(a.db) as db:
            result = run(codes, a.session, db, lambda path, params: request(path, params, key),
                         ref, a.years, a.events)
    else:
        if not a.archive:
            p.error("--archive required for replay")
        with connect(a.db) as db:
            result = replay(a.archive, codes, a.session, db, a.history_folder)
    print(json.dumps(result, allow_nan=False, ensure_ascii=False, indent=2))
    return int(result["status"] == "REVIEW")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Blocked, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc) if isinstance(exc, Blocked)
                          else type(exc).__name__, "verified_trade": False}))
        raise SystemExit(2)
