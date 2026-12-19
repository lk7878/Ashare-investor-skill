import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import hithink as h
import research_history as history

D = date(2025, 11, 28)
C = h.PILOT[0]


def fixture(path, params):
    """Synthetic only. No data copied from accounts or external services."""
    codes = params.get("thscodes", "").split(",")
    rows = []
    for c in codes:
        item = dict(thscode=c)
        if path.endswith("prices/snapshot"):
            item.update(last_price=10, volume=1000, turnover=10000)
        elif "valuations/" in path:
            item.update(pe_ttm=12, pb_mrq=1.2)
        elif "historical" in path:
            item["item"] = [dict(date_ms=h.stamp(D-timedelta(days=n)), open_price=10,
                                 high_price=11, low_price=9, close_price=10,
                                 volume=1000, turnover=10000) for n in range(28)
                            if (D-timedelta(days=n)).weekday() < 5]
        elif "financials" in path:
            item["item"] = [dict(thscode=c, period_end_ms=h.stamp(date(2025, 9, 30)),
                                 report_date_ms=h.stamp(date(2025, 10, 30)), assets_total=98,
                                 parent_holder_net_profit=5, act_cash_flow_net=-1)]
        elif "notice" in path:
            return dict(items=[dict(seq="example", title="Test")])
        else:
            return dict(thscode=params["thscode"], item=[])
        rows.append(item)
    return dict(item=rows, timestamp=h.stamp(D)+54000000, interval="1d", adjust="none")


class TestPilot(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = h.connect(Path(folder.name) / "test.sqlite")
        self.addCleanup(self.db.close)

    def execute(self, get=fixture, ref=10, events=False):
        return h.run(h.PILOT, D, self.db, get, {c[:6]: ref for c in h.PILOT},
                     pause=0, events=events)

    def test_six_and_events(self):
        first = self.execute(events=True)
        self.assertEqual(first["calls"], 18)
        self.assertEqual(first["status"], "CROSS_CHECK_ONLY")
        self.assertEqual(len(first["results"]), 6)
        self.assertEqual(first["results"][C]["median20_amount_cny"], 10000)
        self.assertFalse(first["verified_trade"])
        self.assertTrue(first["changes"][0]["changes"])
        self.assertFalse(any(x["changes"] for x in self.execute(events=True)["changes"]))

    def test_failures(self):
        for status, body in [(200, {"code": 2003}), (200, {"code": 0, "data": None}),
                             (429, {"code": 4001}), (200, {"code": 4001, "message": "daily_limited"}),
                             (403, {}), (200, {"code": False, "data": {}})]:
            with self.assertRaises(h.Blocked):
                h.unpack(status, body)

    def test_no_spend(self):
        with patch("sys.argv", ["hithink", "sync", "--session", str(D)]), \
                patch.object(h, "request") as req:
            with self.assertRaisesRegex(h.Blocked, "FREE_ACCESS"):
                h.main()
            req.assert_not_called()

    def test_no_retry(self):
        def fail(path, params):
            raise h.Blocked("DAILY_LIMIT")
        self.assertEqual(self.execute(fail)["calls"], 1)

    def test_partial_and_stale(self):
        for kind in ["stale", "missing", "wrong_adjustment", "future", "null", "duplicate", "empty"]:
            def change(path, params):
                data = fixture(path, params)
                if "historical" in path:
                    if kind == "wrong_adjustment":
                        data["adjust"] = "forward"
                    if kind == "empty":
                        data["item"][0]["item"] = []
                if path.endswith("snapshot") and kind == "stale":
                    data["timestamp"] -= 86400000
                if "balance" in path:
                    if kind == "missing":
                        data["item"].pop()
                    if kind == "duplicate":
                        data["item"].append(data["item"][0])
                    field = data["item"][0]["item"][0]
                    if kind == "future":
                        field["report_date_ms"] = h.stamp(date(2090, 1, 1))
                    if kind == "null":
                        field["assets_total"] = None
                return data
            self.assertEqual(self.execute(change)["status"], "REVIEW", kind)

    def test_price_conflict(self):
        self.assertIn("CLOSE_CONFLICT", self.execute(ref=9)["results"][C]["checks"])

        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM observations WHERE kind='valuation'").fetchone()[0], 0)

    def test_statement_revision(self):
        self.execute()
        def revise(path, params):
            data = fixture(path, params)
            if "income" in path:
                data["item"][0]["item"][0]["parent_holder_net_profit"] = 17
            return data
        revised = self.execute(revise)
        self.assertEqual(revised["status"], "REVIEW")
        self.assertEqual(revised["changes"][0]["changes"][0]["event"], "revision")

    def test_immutable_revisions(self):
        for i, n in enumerate([1, 1, 2], 1):
            h.save(self.db, "test", "income", C, {"x": n}, f"2025-12-0{i}")
        self.assertEqual(history.load_rows(self.db, C, "income", "test", "2025-12-02"), {"x": 1})
        self.assertEqual(history.load_rows(self.db, C, "income", "test", "2025-12-03"), {"x": 2})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 2)

    def test_codes(self):
        for invalid in ["601965.SZ", "300750.SZ", "600036.SH,600036.SH", "601965.SH&x=1"]:
            with self.assertRaises(ValueError):
                h.codes_of(invalid)

    def test_archive_vintage(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            row = dict(REPORT_DATE="2023-12-31", NOTICE_DATE="2025-03-01",
                       SECURITY_CODE=C[:6], TOTAL_ASSETS=10, PARENT_NETPROFIT=1, NETCASH_OPERATE=0)
            for table in ("INCOME", "BALANCE", "CASHFLOW"):
                (path / f"{C[:6]}-{table}.json").write_text(json.dumps([row]), encoding="utf-8")
            h.import_history(path, C, D, self.db, str(D))
            self.assertEqual(history.trend(self.db, C, "archive-eastmoney", D)[0]["vintage"],
                             "CHECK_LATER_VERSION")
            self.assertEqual(history.trend(self.db, C, "archive-eastmoney", "2025-01-01"), [])

    def test_samples(self):
        self.assertIsNone(history.percentile(3, [-1, None, 3], 2)["percentile"])
        self.assertEqual(history.percentile(3, [1, 3, 5], 3)["percentile"], 50)

    def test_counterfactual(self):
        data = dict(decision_date="2025-11-27", start=str(D), round_trip_fraction=.001,
                    series=[dict(date=str(D+timedelta(days=i)), stock_tr=x, benchmark_tr=100)
                            for i, x in [(0, 100), (7, 80), (31, 110)]])
        returns = history.review(data)["horizons_calendar_days"][30]
        self.assertAlmostEqual(returns["net_return"], .099)
        self.assertAlmostEqual(returns["gross_drawdown"], -.2)
        data["decision_date"] = str(D)
        with self.assertRaises(ValueError):
            history.review(data)


if __name__ == "__main__":
    unittest.main()
