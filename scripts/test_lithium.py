import datetime
import unittest
from unittest.mock import patch
import auto_update as au
import backtest_calibrate as bt


class LithiumTests(unittest.TestCase):
    def test_spec_and_session(self):
        c = au.SYMBOL_MAP["lc"]
        self.assertEqual((c["contract"], c["mult"], c["tick"], c["em_mkt"]), ("LC2705", 1, 20, "225"))
        self.assertIn("lc", au.MORNING_IDS)
        self.assertNotIn("lc", au.EVENING_IDS)
        self.assertEqual(bt.SYMBOL_MAP["lc"]["sina"], "LC2705")

    def test_fixed_contract_never_rolls_on_liquidity(self):
        with patch.object(au, "_fetch_contract_liquidity", side_effect=AssertionError("must not select another month")):
            self.assertEqual(au.resolve_active_contract(au.SYMBOL_MAP["lc"], "LC2709", datetime.date(2026, 12, 31)), ("LC2705", False))
        with self.assertRaises(ValueError):
            au.resolve_active_contract(au.SYMBOL_MAP["lc"], "LC2705", datetime.date(2027, 4, 1))
        self.assertEqual(bt.resolve_backtest_contract("lc", bt.SYMBOL_MAP["lc"], {"commodities": [{"id": "lc", "code": "LC2709"}]})[0], "LC2705")

    def test_missing_fundamentals_and_calibration_block_action(self):
        rows = [{"date": (datetime.date(2026, 9, 1) + datetime.timedelta(days=i)).isoformat(),
                 "open": 70000 + i * 200, "close": 70100 + i * 200,
                 "high": 70500 + i * 200, "low": 69500 + i * 200,
                 "oi": 200000 + i * 1000, "volume": 100000} for i in range(70)]
        item = {"id": "lc", "name": "碳酸锂"}
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "src": "双源", "detail": "fixture"}, au.SYMBOL_MAP["lc"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIsNone(item["tradeParams"])
        self.assertIn("LC2705专属样本外校准未通过", item["actionSummary"])
        self.assertIn("无夜盘", " ".join(item["facts"]))

    def test_term_structure_does_not_infer_scarcity(self):
        r = au.fetch_term_structure(au.SYMBOL_MAP["lc"], "LC2705", 80000, datetime.date(2026, 12, 31))
        self.assertFalse(r["available"])
        self.assertIsNone(r["veto_dir"])

    def test_other_contract_calibration_not_used(self):
        cfg = au.load_calibrated_overrides({"mode": "live_history", "results": {
            "lc": {"contract": "LC2709", "out_of_sample": {"trades": 10, "profit_factor": 3, "max_dd_pct": 1}}
        }}, "lc", au.SYMBOL_MAP["lc"])
        self.assertFalse(cfg["calib_source"].startswith("Walk-Forward"))


if __name__ == "__main__":
    unittest.main()
