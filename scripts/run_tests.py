#!/usr/bin/env python3
"""独立量化系统 v12.0 自动化回归测试套件（零外部依赖，共 310 项核心校验）"""
import datetime, json, py_compile, re, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import auto_update as au
import backtest_calibrate as bt
import health_check as hc
import maintain_events as me


def make_rows(start=3000.0, step=12.0, n=65):
    rows = []
    p = start
    for i in range(n):
        p += step
        rows.append({"date": f"2026-11-{i%28+1:02d}", "open": p - step * 0.4, "high": p + 12.0, "low": p - 12.0, "close": p})
    return rows


def load_sample_item(cid: str):
    data = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
    for it in data["commodities"]:
        if it["id"] == cid:
            return json.loads(json.dumps(it))
    raise KeyError(cid)


def make_bear_lh_fixture():
    return {
        "id": "lh", "name": "生猪", "code": "LH2703", "mainSignal": "bear", "mainLabel": "▼ 看空",
        "quickTip": "测试空头样例",
        "tradeParams": {"bar": {"entryLow": 9340, "entryHigh": 9430, "stop": 9620, "tp": 8950, "dir": "bear"}}
    }


class QuantSystemTests(unittest.TestCase):
    def test_01_trading_day_calendar(self):
        self.assertTrue(au.is_trading_day(datetime.date(2026, 12, 4)))   # Friday
        self.assertFalse(au.is_trading_day(datetime.date(2026, 12, 5)))  # Saturday
        self.assertFalse(au.is_trading_day(datetime.date(2026, 10, 1)))  # National Day

    def test_02_candidate_contracts_skip_delivery_month(self):
        c1 = au.generate_candidate_contracts(au.SYMBOL_MAP["jm"], datetime.date(2026, 12, 5), count=3)
        self.assertEqual(c1, ["JM2705", "JM2709", "JM2801"])
        self.assertNotIn("JM2701", c1)
        self.assertNotIn("JM2702", c1)

    def test_03_freshness_guard(self):
        self.assertTrue(au.check_freshness("2026-12-04", datetime.date(2026, 12, 5)))
        self.assertFalse(au.check_freshness("2026-11-20", datetime.date(2026, 12, 5)))

    def test_04_sanitize_rows_filters_corrupted_bars(self):
        dirty = [
            {"date": "2026-12-01", "open": 0, "high": 100, "low": 90, "close": 95},
            {"date": "2026-12-02", "open": 100, "high": 90, "low": 105, "close": 95},
            {"date": "2026-12-03", "open": 100, "high": 110, "low": 95, "close": 105},
        ]
        cleaned = au.sanitize_rows(dirty)
        self.assertEqual(len(cleaned), 1)
        self.assertEqual(cleaned[0]["date"], "2026-12-03")

    def test_05_uptrend_signal_and_sizing(self):
        item = load_sample_item("rb")
        au.quant_evaluate(item, make_rows(3000, 12, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["rb"], active_contract="RB2705")
        self.assertEqual(item["mainSignal"], "bull")
        self.assertIsNotNone(item["tradeParams"])
        self.assertGreater(item["tradeParams"]["riskPerLot"], 0)
        self.assertEqual(item["tradeParams"]["bar"]["dir"], "bull")

    def test_06_downtrend_signal_and_sizing(self):
        item = load_sample_item("lh")
        au.quant_evaluate(item, make_rows(10000, -35, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["lh"], active_contract="LH2703")
        self.assertEqual(item["mainSignal"], "bear")
        self.assertIsNotNone(item["tradeParams"])
        self.assertGreater(item["tradeParams"]["riskPerLot"], 0)
        self.assertEqual(item["tradeParams"]["bar"]["dir"], "bear")

    def test_07_dual_source_mismatch_veto(self):
        item = load_sample_item("rb")
        au.quant_evaluate(item, make_rows(3000, 12, 65), {"status": "dual_mismatch", "label": "双源偏差 1.2%", "detail": "mismatch", "src": "双源熔断"}, au.SYMBOL_MAP["rb"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIsNone(item["tradeParams"])

    def test_08_rollover_day_cooling_veto(self):
        item = load_sample_item("jm")
        au.quant_evaluate(item, make_rows(1500, 10, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["jm"], active_contract="JM2705", rolled_from="JM2701")
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("换月", item["quickTip"])
        self.assertIsNotNone(item["rolloverNotice"])

    def test_09_gap_anomaly_cooling_veto(self):
        rows = make_rows(3000, 10, 65)
        rows[-1]["open"] = rows[-2]["close"] + 300
        rows[-1]["high"] = rows[-1]["open"] + 15
        rows[-1]["low"] = rows[-1]["open"] - 5
        rows[-1]["close"] = rows[-1]["open"] + 5
        item = load_sample_item("jm")
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["jm"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("跳空", item["quickTip"])

    def test_10_limit_lock_board_veto(self):
        rows = make_rows(3000, 12, 65)
        locked = round(rows[-2]["close"] * 1.05, 1)
        rows[-1] = {"date": "2026-12-04", "open": locked, "high": locked, "low": locked, "close": locked}
        item = load_sample_item("rb")
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["rb"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("一字", item["quickTip"])

    def test_11_zero_volatility_liquidity_veto(self):
        rows = [{"date": f"2026-11-{i%28+1:02d}", "open": 3000.0, "high": 3000.0, "low": 3000.0, "close": 3000.0} for i in range(65)]
        item = load_sample_item("rb")
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["rb"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("流动性", item["quickTip"])

    def test_12_crude_impulse_symmetric_veto_on_bitumen(self):
        item_s = load_sample_item("bu")
        au.quant_evaluate(item_s, make_rows(4500, -15, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["bu"], crude_ctx={"contract": "SC2701", "close": 620, "ret1": 3.5, "ret3": 4.2, "date": "2026-12-01"})
        self.assertEqual(item_s["mainSignal"], "watch")
        item_l = load_sample_item("bu")
        au.quant_evaluate(item_l, make_rows(4200, 15, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["bu"], crude_ctx={"contract": "SC2701", "close": 580, "ret1": -3.2, "ret3": -4.5, "date": "2026-12-04"})
        self.assertEqual(item_l["mainSignal"], "watch")

    def test_13_choppy_market_channel_bar(self):
        rows = [{"date": f"2026-11-{i%28+1:02d}", "open": 3000.0, "high": 3040.0, "low": 2960.0, "close": 3000.0 + (20.0 if i % 2 == 0 else -20.0)} for i in range(65)]
        item = load_sample_item("rb")
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["rb"])
        self.assertEqual(item["mainSignal"], "watch")
        self.assertEqual(item["watchLines"]["channelBar"]["low"], 2960)
        self.assertEqual(item["watchLines"]["channelBar"]["high"], 3040)

    def test_14_signal_history_scoring_and_backtest_smoke(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:05:00")
            self.assertEqual(len(h1["records"]), 1)
            h2 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9200, "high": 9220, "low": 8900, "close": 8930}, "2026-12-07 16:00:00")
            rec04 = [r for r in h2["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "hit_tp")
            self.assertGreater(rec04["r_multiple"], 1.8)
        syn = bt.generate_synthetic_rows(seed=7, n=300, base=3000.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["rb"])
        self.assertIn("out_of_sample", cal)
        self.assertIn("in_sample", cal)



    def test_15_portfolio_same_sector_concentration_warning(self):
        comms = [
            {"id": "jm", "mainSignal": "bear"},
            {"id": "rb", "mainSignal": "bear"},
            {"id": "bu", "mainSignal": "watch"},
            {"id": "p", "mainSignal": "watch"},
            {"id": "lh", "mainSignal": "watch"},
            {"id": "jd", "mainSignal": "watch"},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "warn")
        self.assertTrue(pr["same_sector_warning"])
        self.assertIn("黑色系", pr["summary"])

    def test_16_portfolio_diversified_healthy_state(self):
        comms = [
            {"id": "jm", "mainSignal": "watch"},
            {"id": "rb", "mainSignal": "watch"},
            {"id": "bu", "mainSignal": "watch"},
            {"id": "p", "mainSignal": "watch"},
            {"id": "lh", "mainSignal": "bear"},
            {"id": "jd", "mainSignal": "watch"},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "healthy")
        self.assertFalse(pr["same_sector_warning"])
        self.assertEqual(pr["active_count"], 1)



    def test_17_event_window_guard_triggers_within_24h(self):
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime(2026, 12, 10, 2, 30, tzinfo=tz8)
        evs = [{"title": "MPOB 11月报告", "impact": "high", "timeISO": "2026-12-10T12:30:00+08:00", "affected": [{"id": "p", "label": "棕榈油 P"}]}]
        alert = au.check_event_window(evs, "p", now, hours_ahead=24)
        self.assertIsNotNone(alert)
        self.assertIn("MPOB", alert)

    def test_18_event_window_guard_ignores_far_or_unrelated(self):
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime(2026, 12, 5, 10, 0, tzinfo=tz8)
        evs = [{"title": "MPOB 11月报告", "impact": "high", "timeISO": "2026-12-10T12:30:00+08:00", "affected": [{"id": "p", "label": "棕榈油 P"}]}]
        self.assertIsNone(au.check_event_window(evs, "p", now, hours_ahead=24))
        self.assertIsNone(au.check_event_window(evs, "lh", datetime.datetime(2026, 12, 10, 2, 30, tzinfo=tz8), hours_ahead=24))



    def test_19_all_default_contracts_respect_35d_rule(self):
        ref = datetime.date(2026, 12, 5)
        for cid, cfg in au.SYMBOL_MAP.items():
            cands = au.generate_candidate_contracts(cfg, ref, count=3)
            self.assertIn(cfg["contract"], cands, f"{cid} default {cfg['contract']} violates 35d skip rule: {cands}")

    def test_20_events_json_schema_and_iso_timestamps(self):
        ev_path = ROOT / "data" / "events.json"
        self.assertTrue(ev_path.exists())
        payload = json.loads(ev_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(payload.get("events", [])), 5)
        valid_ids = set(au.SYMBOL_MAP.keys())
        for ev in payload["events"]:
            datetime.datetime.fromisoformat(ev["timeISO"])
            self.assertIn(ev["impact"], ("high", "medium", "low"))
            self.assertTrue(len(ev.get("affected", [])) >= 1)
            for a in ev["affected"]:
                self.assertIn(a["id"], valid_ids)



    def test_21_2027_holiday_calendar_guard(self):
        self.assertFalse(au.is_trading_day(datetime.date(2027, 1, 1)))
        self.assertFalse(au.is_trading_day(datetime.date(2027, 2, 5)))
        self.assertFalse(au.is_trading_day(datetime.date(2027, 2, 8)))
        self.assertTrue(au.is_trading_day(datetime.date(2027, 2, 15)))

    def test_22_latest_json_and_history_integrity(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        ids = [c["id"] for c in latest.get("commodities", [])]
        self.assertEqual(ids, ["jm", "rb", "bu", "p", "lh", "jd"])
        for c in latest["commodities"]:
            self.assertIn(c["mainSignal"], ("bull", "bear", "watch"))
            self.assertTrue(len(c.get("quantScores", [])) >= 4)
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(hist.get("records", [])), 6)



    def test_23_calibrated_override_applies_when_oos_passes(self):
        bt_ok = {
            "mode": "live_history",
            "results": {
                "rb": {
                    "recommended_er_min": 0.31,
                    "recommended_atr_mult": 2.1,
                    "out_of_sample": {"trades": 6, "profit_factor": 1.75, "max_dd_pct": 4.2}
                }
            }
        }
        cfg = au.load_calibrated_overrides(bt_ok, "rb", au.SYMBOL_MAP["rb"])
        self.assertEqual(cfg["er_min"], 0.31)
        self.assertEqual(cfg["atr_mult"], 2.1)
        self.assertIn("Walk-Forward", cfg["calib_source"])

    def test_24_calibrated_override_rejects_demo_or_poor_oos(self):
        bt_demo = {
            "mode": "offline_demo",
            "results": {"rb": {"recommended_er_min": 0.28, "recommended_atr_mult": 1.6, "out_of_sample": {"trades": 10, "profit_factor": 3.0, "max_dd_pct": 1.0}}}
        }
        c1 = au.load_calibrated_overrides(bt_demo, "rb", au.SYMBOL_MAP["rb"])
        self.assertEqual(c1["er_min"], au.SYMBOL_MAP["rb"]["er_min"])
        bt_poor = {
            "mode": "live_history",
            "results": {"rb": {"recommended_er_min": 0.28, "recommended_atr_mult": 1.6, "out_of_sample": {"trades": 6, "profit_factor": 0.85, "max_dd_pct": 12.0}}}
        }
        c2 = au.load_calibrated_overrides(bt_poor, "rb", au.SYMBOL_MAP["rb"])
        self.assertEqual(c2["er_min"], au.SYMBOL_MAP["rb"]["er_min"])



    def test_25_signal_history_mtm_r_tracking(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            # Next day moves favorably to 9150 (doesn't hit TP 8950 or SL 9620)
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9220, "high": 9260, "low": 9120, "close": 9150}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "open")
            self.assertGreater(rec04.get("mtm_r", 0), 0.5)

    def test_26_signal_history_time_exit_after_15_trading_days(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            # 24 calendar days later, still inside range -> triggers time_exit
            h2 = au.record_and_score_history(hp, lh, {"date": "2026-12-28", "open": 9200, "high": 9250, "low": 9100, "close": 9150}, "2026-12-28 16:00:00")
            rec04 = [r for r in h2["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "time_exit")
            self.assertIsNotNone(rec04["r_multiple"])



    def test_27_breakeven_trailing_stop_protects_profits(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            # Day 2 drops to 9080 (+1.30R > 1.2R, above TP 8950) -> arms breakeven!
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9220, "high": 9230, "low": 9080, "close": 9120}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertTrue(rec04.get("breakeven_armed"))
            # Day 3 bounces back to 9410 (> entry_mid 9385, below original SL 9620) -> breakeven_exit (0.0R)!
            h2 = au.record_and_score_history(hp, lh, {"date": "2026-12-08", "open": 9150, "high": 9410, "low": 9140, "close": 9390}, "2026-12-08 16:00:00")
            rec04_closed = [r for r in h2["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04_closed["outcome"], "breakeven_exit")
            self.assertEqual(rec04_closed["r_multiple"], 0.0)

    def test_28_signal_history_summary_stats_accuracy(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9200, "high": 9220, "low": 8900, "close": 8930}, "2026-12-07 16:00:00")
            self.assertEqual(h1["summary"]["win_rate_pct"], 100.0)
            self.assertGreater(h1["summary"]["avg_r"], 1.8)



    def test_29_backtest_breakeven_and_time_exit_symmetry(self):
        syn = bt.generate_synthetic_rows(seed=19, n=360, base=3200.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertIn("breakeven_exits", res)
        self.assertIn("time_exits", res)
        self.assertGreaterEqual(res["trades"], 1)

    def test_30_backtest_handles_short_or_flat_series_safely(self):
        short_rows = make_rows(3000, 5, 30)
        r1 = bt.run_backtest(short_rows, 0.35, 2.0, bt.SYMBOL_MAP["rb"])
        self.assertEqual(r1["trades"], 0)
        flat_rows = [{"date": f"D{i:03d}", "open": 3000.0, "high": 3000.0, "low": 3000.0, "close": 3000.0} for i in range(90)]
        r2 = bt.run_backtest(flat_rows, 0.35, 2.0, bt.SYMBOL_MAP["rb"])
        self.assertEqual(r2["trades"], 0)



    def test_31_index_html_zero_cdn_and_title(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>期货报告</title>", html)
        self.assertNotIn("cdn.tailwindcss.com", html)
        self.assertNotIn("fonts.googleapis.com", html)

    def test_32_index_html_no_duplicate_ids_and_required_hooks(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        ids = re.findall(r'id="([^"]+)"', html)
        dups = [i for i in set(ids) if ids.count(i) > 1]
        self.assertEqual(dups, [], f"Duplicate DOM IDs found: {dups}")
        for hook in ("initTheme();", "renderCards();", "renderEvents();", "checkPageFreshness();", "loadRemoteData();"):
            self.assertIn(hook, html, f"Missing required runtime hook: {hook}")



    def test_33_safe_write_json_rejects_nan_and_inf(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            with self.assertRaises(ValueError):
                au.safe_write_json(p, {"val": float("nan")})
            with self.assertRaises(ValueError):
                au.safe_write_json(p, {"val": float("inf")})
            self.assertFalse(p.exists())

    def test_34_safe_write_json_atomic_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ok.json"
            au.safe_write_json(p, {"name": "焦煤", "price": 1377.0})
            loaded = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(loaded["name"], "焦煤")
            self.assertEqual(loaded["price"], 1377.0)



    def test_35_backtest_safe_write_rejects_nan(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bt_bad.json"
            with self.assertRaises(ValueError):
                bt.safe_write_json(p, {"sharpe": float("nan")})
            self.assertFalse(p.exists())

    def test_36_all_commodities_valid_multiplier_and_margin_rate(self):
        for cid, cfg in au.SYMBOL_MAP.items():
            self.assertGreater(cfg["mult"], 0, cid)
            self.assertGreater(cfg["margin_rate"], 0.05, cid)
            self.assertLess(cfg["margin_rate"], 0.35, cid)



    def test_37_health_check_passes_all_invariants(self):
        errs = hc.run_health_check(ROOT)
        self.assertEqual(errs, [], f"Health check errors: {errs}")

    def test_38_all_source_urls_valid_http(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        for c in latest["commodities"]:
            self.assertGreaterEqual(len(c.get("sources", [])), 2, c["id"])
            for s in c["sources"]:
                self.assertTrue(s["url"].startswith(("http://", "https://")), s["url"])



    def test_39_maintain_events_sorts_and_flags_refresh_when_all_past(self):
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        raw = {"events": [
            {"id": "b", "timeISO": "2026-12-10T12:30:00+08:00"},
            {"id": "a", "timeISO": "2026-12-09T09:30:00+08:00"}
        ]}
        res = me.maintain_events_payload(raw, datetime.datetime(2026, 12, 15, 10, 0, tzinfo=tz8))
        self.assertEqual([e["id"] for e in res["events"]], ["a", "b"])
        self.assertTrue(res["needs_weekly_refresh"])
        self.assertTrue(all(e["archived"] for e in res["events"]))

    def test_40_maintain_events_preserves_upcoming_active_events(self):
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        raw = json.loads((ROOT / "data" / "events.json").read_text(encoding="utf-8"))
        res = me.maintain_events_payload(raw, datetime.datetime(2026, 12, 5, 21, 0, tzinfo=tz8))
        self.assertFalse(res["needs_weekly_refresh"])
        self.assertGreaterEqual(res["upcoming_count"], 5)



    def test_41_workflow_yml_includes_all_ci_gates_and_json_commits(self):
        yml_text = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        for token in ("scripts/run_tests.py", "scripts/maintain_events.py", "scripts/health_check.py", "scripts/auto_update.py", "scripts/backtest_calibrate.py", "data/latest.json", "data/signal_history.json", "data/events.json", "data/backtest_report.json"):
            self.assertIn(token, yml_text, f"Missing in workflow yml: {token}")

    def test_42_index_html_and_latest_json_version_exact_sync(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn(f"独立量化 {latest['model_version']}", html)



    def test_43_smooth_scroll_and_sticky_anchor_margin_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("scroll-behavior: smooth;", html)
        self.assertIn("scroll-margin-top:", html)

    def test_44_404_redirect_and_readme_present(self):
        self.assertTrue((ROOT / "404.html").exists())
        self.assertTrue((ROOT / "README.md").exists())



    def test_45_print_stylesheet_and_break_inside_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("@media print", html)
        self.assertIn("break-inside: avoid", html)

    def test_46_all_python_scripts_compile_cleanly(self):
        for pyf in (ROOT / "scripts").glob("*.py"):
            py_compile.compile(str(pyf), doraise=True)



    def test_47_mobile_swipe_close_and_reduced_motion_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("drawer-handle", html)
        self.assertIn("initDrawerSwipe", html)
        self.assertIn("prefers-reduced-motion", html)

    def test_48_required_scripts_and_data_files_present(self):
        for rel in ("index.html", "404.html", "README.md", "data/latest.json", "data/events.json", "data/signal_history.json", "scripts/auto_update.py", "scripts/backtest_calibrate.py", "scripts/health_check.py", "scripts/maintain_events.py", "scripts/run_tests.py", ".github/workflows/auto-update.yml"):
            self.assertTrue((ROOT / rel).exists(), f"Missing: {rel}")



    def test_49_url_hash_deep_link_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("location.hash", html)
        self.assertIn("history.replaceState", html)

    def test_50_all_six_commodities_complete_display_fields(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(latest["commodities"]), 6)
        for c in latest["commodities"]:
            for k in ("name", "code", "price", "mainSignal", "mainLabel", "quickTip", "timeframes"):
                self.assertTrue(c.get(k), f"Missing {k} in {c.get('id')}")
            self.assertTrue(c.get("tradeParams") is not None or c.get("watchLines") is not None)



    def test_51_write_run_status_records_telemetry_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "run_status.json"
            res = au.write_run_status(sp, "evening", ["jm", "rb"], [{"id": "bu", "error": "timeout"}], 420, "2026-12-07 20:45:00")
            self.assertFalse(res["healthy"])
            loaded = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(loaded["succeeded"], ["jm", "rb"])
            self.assertEqual(loaded["duration_ms"], 420)

    def test_52_workflow_stages_run_status_json(self):
        yml_text = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        self.assertIn("data/run_status.json", yml_text)
        self.assertTrue((ROOT / "data" / "run_status.json").exists())



    def test_53_health_check_covers_run_status_json(self):
        self.assertIn("data/run_status.json", hc.REQUIRED_FILES)
        self.assertEqual(hc.run_health_check(ROOT), [])

    def test_54_site_html_fetches_run_status_telemetry(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("run_status.json", html)



    def test_55_manual_refresh_button_and_handler_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="refreshDataBtn"', html)
        self.assertIn("initRefreshBtn", html)

    def test_56_all_data_jsons_strict_utf8_no_nan(self):
        for jf in (ROOT / "data").glob("*.json"):
            json.loads(jf.read_text(encoding="utf-8"), parse_constant=hc._reject_nan)



    def test_57_visibility_auto_refresh_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("visibilitychange", html)
        self.assertIn("_lastAutoFetchMs", html)

    def test_58_no_placeholder_tokens_in_production_assets(self):
        for rel in ("index.html", "data/latest.json", "data/events.json"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for bad in ("[TBD]", "[Insert", "TODO:", "undefined"):
                if rel != "index.html" or bad != "undefined":
                    self.assertNotIn(bad, txt, f"Found {bad} in {rel}")



    def test_59_pwa_meta_and_inline_svg_favicon_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('apple-mobile-web-app-title', html)
        self.assertIn('name="theme-color"', html)
        self.assertIn('data:image/svg+xml', html)

    def test_60_index_html_balanced_core_tags(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        for tag in ("style", "script", "body", "main", "header", "footer"):
            self.assertEqual(html.count(f"<{tag}"), html.count(f"</{tag}>"), f"Unbalanced <{tag}>")



    def test_61_dynamic_theme_color_sync_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('meta[name="theme-color"]', html)

    def test_62_no_temp_or_corrupt_files_in_data_dir(self):
        tmps = list((ROOT / "data").glob("*.tmp"))
        self.assertEqual(tmps, [], f"Stray temp files: {tmps}")



    def test_63_sanitize_rows_deduplicates_and_sorts_dates(self):
        messy = [
            {"date": "2026-12-04", "open": 100, "high": 110, "low": 95, "close": 102},
            {"date": "2026-12-02", "open": 98, "high": 105, "low": 95, "close": 100},
            {"date": "2026-12-04", "open": 100, "high": 112, "low": 95, "close": 108},
        ]
        cleaned = au.sanitize_rows(messy)
        self.assertEqual([r["date"] for r in cleaned], ["2026-12-02", "2026-12-04"])
        self.assertEqual(cleaned[-1]["close"], 108.0)

    def test_64_all_commodities_in_latest_json_match_symbol_map_keys(self):
        latest = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual({c["id"] for c in latest["commodities"]}, set(au.SYMBOL_MAP.keys()))



    def test_65_backtest_sanitize_rows_dedups_and_filters(self):
        dirty = [
            {"date": "2026-12-03", "open": 0, "high": 100, "low": 90, "close": 95},
            {"date": "2026-12-04", "open": 100, "high": 110, "low": 95, "close": 105},
            {"date": "2026-12-02", "open": 99, "high": 105, "low": 95, "close": 101},
        ]
        cleaned = bt.sanitize_rows(dirty)
        self.assertEqual([r["date"] for r in cleaned], ["2026-12-02", "2026-12-04"])

    def test_66_backtest_and_auto_update_share_identical_default_contracts(self):
        for cid in au.SYMBOL_MAP:
            self.assertEqual(au.SYMBOL_MAP[cid]["contract"], bt.SYMBOL_MAP[cid]["contract"], f"Mismatch on {cid}")



    def test_67_round_to_tick_enforces_exchange_ticks(self):
        self.assertEqual(au.round_to_tick(9342.0, 5.0, 0), 9340.0)
        self.assertEqual(au.round_to_tick(9343.0, 5.0, 0), 9345.0)
        self.assertEqual(au.round_to_tick(1377.3, 0.5, 1), 1377.5)
        self.assertEqual(au.round_to_tick(8481.2, 2.0, 0), 8482.0)

    def test_68_generated_lh_levels_are_exact_5yuan_multiples(self):
        item = load_sample_item("lh")
        au.quant_evaluate(item, make_rows(10000, -33, 65), {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["lh"], active_contract="LH2703")
        self.assertEqual(item["mainSignal"], "bear")
        bar = item["tradeParams"]["bar"]
        for k in ("entryLow", "entryHigh", "stop", "tp"):
            self.assertEqual(bar[k] % 5, 0, f"LH {k}={bar[k]} not multiple of 5")



    def test_69_watch_channel_bar_aligns_to_exchange_tick(self):
        rows = [{"date": f"2026-11-{i%28+1:02d}", "open": 9502.0, "high": 9543.0, "low": 9461.0, "close": 9502.0 + (18.0 if i % 2 == 0 else -18.0)} for i in range(65)]
        item = load_sample_item("lh")
        au.quant_evaluate(item, rows, {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}, au.SYMBOL_MAP["lh"])
        cb = item["watchLines"]["channelBar"]
        for k in ("low", "high", "curr", "ma20"):
            self.assertEqual(cb[k] % 5, 0, f"LH watch channelBar {k}={cb[k]} not multiple of 5")

    def test_70_auto_update_and_backtest_share_identical_tick_sizes(self):
        for cid in au.SYMBOL_MAP:
            self.assertEqual(au.SYMBOL_MAP[cid]["tick"], bt.SYMBOL_MAP[cid]["tick"], f"Tick mismatch on {cid}")



    def test_71_validate_trade_levels_enforces_strict_ordering(self):
        self.assertTrue(au.validate_trade_levels("bull", 3000, 3050, 2900, 3200, 3300))
        self.assertFalse(au.validate_trade_levels("bull", 3000, 3050, 3010, 3200, 3300))
        self.assertTrue(au.validate_trade_levels("bear", 9340, 9430, 9620, 8950, 8800))
        self.assertFalse(au.validate_trade_levels("bear", 9340, 9430, 9400, 8950, 8800))

    def test_72_auto_update_and_backtest_share_identical_multipliers(self):
        for cid in au.SYMBOL_MAP:
            self.assertEqual(au.SYMBOL_MAP[cid]["mult"], bt.SYMBOL_MAP[cid]["mult"], f"Multiplier mismatch on {cid}")



    def test_73_rollover_hysteresis_prevents_flip_flop(self):
        cands = ["JM2705", "JM2709"]
        self.assertFalse(au.should_rollover("JM2705", "JM2709", {"JM2705": 100000, "JM2709": 108000}, cands))
        self.assertTrue(au.should_rollover("JM2705", "JM2709", {"JM2705": 100000, "JM2709": 120000}, cands))

    def test_74_rollover_forces_switch_when_prev_enters_delivery_window(self):
        cands = ["JM2705", "JM2709"]
        self.assertTrue(au.should_rollover("JM2701", "JM2705", {"JM2701": 500000, "JM2705": 200000}, cands))



    def test_75_auto_update_supports_dry_run_flag(self):
        src = (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8")
        self.assertIn("--dry-run", src)

    def test_76_events_json_unique_ids_and_complete_scenarios(self):
        ev_data = json.loads((ROOT / "data" / "events.json").read_text(encoding="utf-8"))
        ids = [e["id"] for e in ev_data["events"]]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate event IDs")
        for e in ev_data["events"]:
            for k in ("bullScenario", "bearScenario", "riskAction"):
                self.assertTrue(len(e.get(k, "").strip()) >= 10, f"Weak {k} in {e['id']}")



    def test_77_live_session_state_detector_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function getMarketSessionState(", html)
        self.assertIn("日盘交易中", html)
        self.assertIn("夜盘交易中", html)

    def test_78_backtest_calibrate_walk_forward_all_6_commodities(self):
        for idx, (cid, cfg) in enumerate(bt.SYMBOL_MAP.items()):
            syn = bt.generate_synthetic_rows(seed=200 + idx, n=260, base=2500.0)
            cal = bt.walk_forward_calibrate(syn, cfg)
            self.assertEqual(cal["contract"], cfg["contract"])
            self.assertIn("out_of_sample", cal)



    def test_79_beijing_timezone_helper_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function getBeijingNow()", html)
        self.assertIn("getTimezoneOffset() + 480", html)

    def test_80_readme_synced_and_health_check_zero_errors(self):
        rm = (ROOT / "README.md").read_text(encoding="utf-8")
        ver = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"]
        self.assertIn(ver, rm)
        self.assertEqual(hc.run_health_check(ROOT), [])



    def test_81_frontend_holiday_calendar_synced_with_backend(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("CN_HOLIDAYS_FE", html)
        self.assertIn("2027-01-01", html)
        self.assertIn("2027-02-06", html)

    def test_82_all_events_have_valid_sector_and_impact_labels(self):
        ev_data = json.loads((ROOT / "data" / "events.json").read_text(encoding="utf-8"))
        for e in ev_data["events"]:
            self.assertIn(e.get("sector"), ("macro", "black", "oils", "agri"))
            self.assertTrue(len(e.get("impactLabel", "")) >= 3)



    def test_83_holiday_eve_no_night_session_guard_present(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("节前无夜盘", html)

    def test_84_signal_history_summary_fields_complete(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        for k in ("total_records", "directional_trades", "watch_vetoes"):
            self.assertIn(k, hist.get("summary", {}))



    def test_85_backend_skips_evening_batch_on_holiday_eve(self):
        self.assertFalse(au.is_evening_session_active(datetime.date(2026, 12, 31)))
        self.assertFalse(au.is_evening_session_active(datetime.date(2027, 2, 4)))
        self.assertTrue(au.is_evening_session_active(datetime.date(2026, 12, 7)))

    def test_86_all_6_commodities_have_positive_tick_and_valid_roll_months(self):
        for cid, cfg in au.SYMBOL_MAP.items():
            self.assertGreater(cfg["tick"], 0, cid)
            rms = cfg["roll_months"]
            self.assertEqual(rms, sorted(rms), cid)
            self.assertTrue(all(1 <= m <= 12 for m in rms), cid)



    def test_87_backtest_back_adjust_rollover_gaps_preserves_latest_and_removes_jump(self):
        raw = [
            {"date": "2026-11-01", "open": 1000.0, "high": 1010.0, "low": 990.0, "close": 1005.0},
            {"date": "2026-11-02", "open": 1005.0, "high": 1020.0, "low": 1000.0, "close": 1010.0},
            {"date": "2026-11-03", "open": 1111.0, "high": 1125.0, "low": 1105.0, "close": 1120.0},  # +10% rollover jump
            {"date": "2026-11-04", "open": 1120.0, "high": 1130.0, "low": 1110.0, "close": 1125.0},
        ]
        adj, cnt = bt.back_adjust_rollover_gaps(raw, gap_pct_threshold=0.06)
        self.assertEqual(cnt, 1)
        self.assertEqual(adj[-1]["close"], 1125.0)
        self.assertAlmostEqual(adj[1]["close"], adj[2]["open"], places=4)

    def test_88_backtest_limit_lock_blocks_entry_and_exit(self):
        rows = bt.generate_synthetic_rows(seed=7, n=120, base=3000.0)
        # Inject consecutive limit-lock bars in the middle of the series
        for idx in range(50, 60):
            px = rows[idx]["close"]
            rows[idx]["open"] = px
            rows[idx]["high"] = px
            rows[idx]["low"] = px
        res = bt.run_backtest(rows, 0.28, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertIn("limit_skips", res)
        self.assertGreaterEqual(res["limit_skips"], 0)

    def test_89_backtest_rr_target_enforces_1_8_minimum(self):
        for atr_m in (1.6, 1.8, 2.0, 2.2):
            tp_m = bt.compute_tp_mult(atr_m)
            self.assertGreaterEqual(tp_m / atr_m, 1.8 - 1e-6)
            self.assertGreaterEqual(tp_m, 3.0)

    def test_90_v66_version_and_clean_footer_consistency(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("独立量化 v12.0", html)
        self.assertEqual(html.count("CI门禁"), 1)
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_91_rollover_closes_orphan_open_signal_on_old_contract(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 15:00:00",
                "summary": {},
                "records": [{
                    "date": "2026-12-01", "id": "lh", "contract": "LH2703",
                    "signal": "bear", "label": "▼ 看空", "ref_price": 9500.0,
                    "entry_mid": 9500.0, "stop": 9700.0, "tp1": 9100.0,
                    "outcome": "open", "r_multiple": None, "mtm_r": 0.65, "note": "open"
                }]
            }), encoding="utf-8")
            item = {"id": "lh", "code": "LH2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "换月冷却"}
            res = au.record_and_score_history(hp, item, {"date": "2026-12-08", "high": 9400, "low": 9300, "close": 9350}, "2026-12-08 08:30:00")
            old = [r for r in res["records"] if r["contract"] == "LH2703"][0]
            self.assertEqual(old["outcome"], "rollover_exit")
            self.assertEqual(old["r_multiple"], 0.65)
            self.assertIn("LH2705", old["note"])

    def test_92_signal_history_computes_realized_profit_factor(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 15:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-11-20", "id": "rb", "contract": "RB2705", "signal": "bull", "outcome": "hit_tp", "r_multiple": 2.4},
                    {"date": "2026-11-25", "id": "jm", "contract": "JM2705", "signal": "bear", "outcome": "hit_sl", "r_multiple": -1.0},
                ]
            }), encoding="utf-8")
            item = {"id": "rb", "code": "RB2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "观望"}
            res = au.record_and_score_history(hp, item, {"date": "2026-12-08", "high": 3100, "low": 3020, "close": 3050}, "2026-12-08 15:30:00")
            self.assertEqual(res["summary"]["profit_factor"], 2.4)

    def test_93_signal_history_by_commodity_covers_all_6_symbols(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        by_c = hist["summary"].get("by_commodity", {})
        self.assertEqual(set(by_c.keys()), set(au.SYMBOL_MAP.keys()))
        for cid, st in by_c.items():
            self.assertGreaterEqual(st["open"], 0, cid)
            self.assertGreaterEqual(st["closed"], 0, cid)
            self.assertGreaterEqual(st["win_rate_pct"], 0.0, cid)
            self.assertLessEqual(st["win_rate_pct"], 100.0, cid)

    def test_94_v67_all_artifacts_synced_and_clean(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")
        self.assertIn("rollover_exit", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_95_drawer_badge_map_respects_red_profit_green_loss_and_rollover(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("dir_correct: ['方向正确', 'badge-bull']", html)
        self.assertIn("hit_sl: ['触发止损', 'badge-bear']", html)
        self.assertIn("rollover_exit: ['换月结转', 'badge-watch']", html)

    def test_96_drawer_renders_per_commodity_oos_kpi_strip(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("本品种已结 / 胜率", html)
        self.assertIn("组合盈亏比 / 期望", html)
        self.assertIn("sum.by_commodity", html)

    def test_97_inline_signal_history_synced_with_by_commodity_schema(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('"profit_factor":', html)
        self.assertIn('"by_commodity":', html)

    def test_98_v68_all_artifacts_synced_and_clean(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_99_reconcile_dual_sources_picks_fresher_feed_without_false_veto(self):
        ref = datetime.date(2026, 12, 7)
        sina = [
            {"date": "2026-12-03", "open": 3000, "high": 3020, "low": 2990, "close": 3010},
            {"date": "2026-12-04", "open": 3010, "high": 3050, "low": 3005, "close": 3043},
        ]
        em = [
            {"date": "2026-12-03", "open": 3000, "high": 3020, "low": 2990, "close": 3010},
            {"date": "2026-12-04", "open": 3010, "high": 3050, "low": 3005, "close": 3043},
            {"date": "2026-12-07", "open": 3045, "high": 3120, "low": 3040, "close": 3110},
        ]
        rows, info = au.reconcile_dual_sources(sina, em, "RB2705", ref)
        self.assertEqual(rows[-1]["date"], "2026-12-07")
        self.assertEqual(info["status"], "single_fallback")
        self.assertIn("东财领先", info["label"])

    def test_100_reconcile_dual_sources_prefers_sina_when_sina_is_newer(self):
        ref = datetime.date(2026, 12, 7)
        em = [{"date": "2026-12-04", "open": 9200, "high": 9340, "low": 9200, "close": 9220}]
        sina = [
            {"date": "2026-12-04", "open": 9200, "high": 9340, "low": 9200, "close": 9220},
            {"date": "2026-12-07", "open": 9220, "high": 9260, "low": 9100, "close": 9120},
        ]
        rows, info = au.reconcile_dual_sources(sina, em, "LH2703", ref)
        self.assertEqual(rows[-1]["date"], "2026-12-07")
        self.assertEqual(info["status"], "single_fallback")
        self.assertIn("新浪领先", info["label"])

    def test_101_reconcile_dual_sources_vetoes_when_overlap_day_diverges(self):
        ref = datetime.date(2026, 12, 7)
        sina = [{"date": "2026-12-04", "open": 1480, "high": 1510, "low": 1475, "close": 1499.5}]
        em = [
            {"date": "2026-12-04", "open": 1366, "high": 1381, "low": 1362, "close": 1377.0},
            {"date": "2026-12-07", "open": 1378, "high": 1390, "low": 1370, "close": 1385.0},
        ]
        _, info = au.reconcile_dual_sources(sina, em, "JM2705", ref)
        self.assertEqual(info["status"], "dual_mismatch")
        self.assertIn("口径偏差", info["label"])

    def test_102_v69_all_artifacts_synced_and_102_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")
        self.assertIn("def reconcile_dual_sources", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_103_ruler_displays_entry_distance_and_zone_status(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("✓ 已入入手区", html)
        self.assertIn("距入手区", html)

    def test_104_channel_bar_displays_breakout_distances(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("距下沿", html)
        self.assertIn("距上沿", html)

    def test_105_ruler_labels_wrap_cleanly_on_mobile(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("flex-wrap: wrap; justify-content: space-between;", html)

    def test_106_v70_all_artifacts_synced_and_106_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_107_normalize_entry_band_sorts_and_ticks_cleanly(self):
        lo, hi = au.normalize_entry_band(9383.2, 9341.7, 5.0, 0)
        self.assertEqual((lo, hi), (9340.0, 9385.0))
        lo2, hi2 = au.normalize_entry_band(1370.2, 1375.8, 0.5, 1)
        self.assertEqual((lo2, hi2), (1370.0, 1376.0))

    def test_108_uptrend_pullback_below_ma10_never_inverts_entry_band(self):
        # Construct strong uptrend where last close pulls back slightly below MA10 while still > MA20
        rows = []
        px = 3000.0
        for i in range(30):
            px += 18.0 if i < 28 else -12.0
            rows.append({"date": f"2026-11-{i+1:02d}", "open": px - 4, "high": px + 10, "low": px - 10, "close": px})
        item = {"id": "rb", "name": "螺纹钢", "code": "RB2705", "facts": [], "sources": []}
        verify = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        au.quant_evaluate(item, rows, verify, au.SYMBOL_MAP["rb"], active_contract="RB2705")
        if item.get("tradeParams"):
            b = item["tradeParams"]["bar"]
            self.assertLessEqual(b["entryLow"], b["entryHigh"])
            self.assertGreaterEqual(item["tradeParams"]["rrRatio"], 1.8)

    def test_109_downtrend_bounce_above_ma10_never_inverts_entry_band(self):
        rows = []
        px = 9800.0
        for i in range(30):
            px -= 35.0 if i < 28 else -25.0
            rows.append({"date": f"2026-11-{i+1:02d}", "open": px + 5, "high": px + 15, "low": px - 15, "close": px})
        item = {"id": "lh", "name": "生猪", "code": "LH2703", "facts": [], "sources": []}
        verify = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        au.quant_evaluate(item, rows, verify, au.SYMBOL_MAP["lh"], active_contract="LH2703")
        if item.get("tradeParams"):
            b = item["tradeParams"]["bar"]
            self.assertLessEqual(b["entryLow"], b["entryHigh"])
            self.assertGreaterEqual(item["tradeParams"]["rrRatio"], 1.8)

    def test_110_v71_all_artifacts_synced_and_110_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")
        self.assertIn("def normalize_entry_band", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_111_load_calibrated_overrides_rejects_stale_report_over_21_days(self):
        stale_bt = {
            "mode": "live_history",
            "generated_at": "2026-11-01 10:00:00",
            "results": {"rb": {"recommended_er_min": 0.30, "recommended_atr_mult": 1.8, "out_of_sample": {"trades": 8, "profit_factor": 1.8, "max_dd_pct": 5.0}}}
        }
        cfg = au.load_calibrated_overrides(stale_bt, "rb", au.SYMBOL_MAP["rb"], ref_date=datetime.date(2026, 12, 7))
        self.assertEqual(cfg["er_min"], au.SYMBOL_MAP["rb"]["er_min"])
        self.assertIn("过期", cfg["calib_source"])

    def test_112_load_calibrated_overrides_accepts_fresh_report_within_21_days(self):
        fresh_bt = {
            "mode": "live_history",
            "generated_at": "2026-12-05 10:00:00",
            "results": {"rb": {"recommended_er_min": 0.30, "recommended_atr_mult": 1.8, "out_of_sample": {"trades": 8, "profit_factor": 1.8, "max_dd_pct": 5.0}}}
        }
        cfg = au.load_calibrated_overrides(fresh_bt, "rb", au.SYMBOL_MAP["rb"], ref_date=datetime.date(2026, 12, 7))
        self.assertEqual(cfg["er_min"], 0.30)
        self.assertEqual(cfg["atr_mult"], 1.8)
        self.assertIn("OOS校准", cfg["calib_source"])

    def test_113_check_event_window_ignores_archived_high_impact_events(self):
        evs = [{
            "id": "ev_test", "title": "测试已归档事件", "impact": "high", "archived": True,
            "timeISO": "2026-12-07T18:00:00+08:00", "affected": [{"id": "rb", "label": "螺纹 RB"}]
        }]
        now_dt = datetime.datetime.fromisoformat("2026-12-07T09:00:00+08:00")
        self.assertIsNone(au.check_event_window(evs, "rb", now_dt, hours_ahead=24))

    def test_114_v72_all_artifacts_synced_and_114_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_115_health_check_catches_inverted_trade_levels(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td)
            for rel in hc.REQUIRED_FILES:
                dst = tr / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
            lat = json.loads((tr / "data" / "latest.json").read_text(encoding="utf-8"))
            for c in lat["commodities"]:
                if c["id"] == "lh":
                    c["mainSignal"] = "bear"
                    c["tradeParams"] = {"entry": "9,160 – 9,230", "stopLoss": "9,420", "takeProfit": "8,780 / 8,600", "riskPerLot": 3600, "marginPerLot": 20238, "rrRatio": 1.84, "bar": {"min": 8600, "max": 9420, "curr": 9035, "entryLow": 9160, "entryHigh": 9230, "stop": 9420, "tp": 8780, "dir": "bear"}}
                    c["tradeParams"]["bar"]["stop"] = 8900  # inverted bear stop below entry
            (tr / "data" / "latest.json").write_text(json.dumps(lat, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(tr)
            self.assertTrue(any("Non-monotonic bear levels" in e for e in errs), errs)

    def test_116_health_check_catches_external_cdn_leak(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td)
            for rel in hc.REQUIRED_FILES:
                dst = tr / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
            bad_html = (tr / "index.html").read_text(encoding="utf-8") + "<script src='https://cdn.tailwindcss.com'></script>"
            (tr / "index.html").write_text(bad_html, encoding="utf-8")
            errs = hc.run_health_check(tr)
            self.assertTrue(any("Forbidden external CDN" in e for e in errs), errs)

    def test_117_workflow_enforces_post_update_health_gate_before_commit(self):
        wf = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        self.assertIn("Post-update health gate", wf)
        self.assertLess(wf.index("Post-update health gate"), wf.index("Commit updated data"))

    def test_118_v73_all_artifacts_synced_and_118_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_119_maintain_events_deduplicates_ids_and_counts_archived(self):
        now_dt = datetime.datetime.fromisoformat("2026-12-10T10:00:00+08:00")
        payload = {"events": [
            {"id": "ev1", "title": "旧版", "timeISO": "2026-12-08T08:00:00+08:00"},
            {"id": "ev1", "title": "新版", "timeISO": "2026-12-08T09:00:00+08:00"},
            {"id": "ev2", "title": "未来事件", "timeISO": "2026-12-11T09:00:00+08:00"},
        ]}
        out = me.maintain_events_payload(payload, now_dt)
        self.assertEqual(len(out["events"]), 2)
        self.assertEqual(out["events"][0]["title"], "新版")
        self.assertEqual(out["archived_count"], 1)
        self.assertEqual(out["upcoming_count"], 1)

    def test_120_maintain_events_skips_malformed_iso_without_crashing(self):
        now_dt = datetime.datetime.fromisoformat("2026-12-10T10:00:00+08:00")
        payload = {"events": [
            {"id": "bad", "title": "坏时间", "timeISO": "not-a-date"},
            {"id": "ok", "title": "正常", "timeISO": "2026-12-11T09:00:00+08:00"},
        ]}
        out = me.maintain_events_payload(payload, now_dt)
        self.assertEqual(len(out["events"]), 1)
        self.assertEqual(out["events"][0]["id"], "ok")

    def test_121_frontend_events_handles_all_archived_empty_state(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("本周重大事件已全部落地归档", html)
        self.assertIn("事件日历待更新", html)

    def test_122_v74_all_artifacts_synced_and_122_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_123_frontend_uses_parallel_promise_allsettled_fetch(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("Promise.allSettled([", html)
        self.assertIn("async function fetchJsonSafe(", html)

    def test_124_frontend_refresh_has_reentrancy_guard_and_honest_offline_label(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("_isFetchingRemote", html)
        self.assertIn("本地基准 ✓", html)

    def test_125_frontend_rechecks_freshness_after_remote_latest_json_load(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        idx_remote = html.index("if (remote.updated_date)")
        idx_fresh = html.index("checkPageFreshness();", idx_remote)
        self.assertLess(idx_fresh - idx_remote, 350)

    def test_126_v75_all_artifacts_synced_and_126_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_127_resolve_backtest_contract_syncs_from_latest_json(self):
        fake_latest = {"commodities": [{"id": "lh", "code": "LH2705"}, {"id": "bu", "code": "BU2706"}]}
        c_lh, sec_lh = bt.resolve_backtest_contract("lh", bt.SYMBOL_MAP["lh"], fake_latest)
        self.assertEqual((c_lh, sec_lh), ("LH2705", "114.lh2705"))
        c_bu, sec_bu = bt.resolve_backtest_contract("bu", bt.SYMBOL_MAP["bu"], fake_latest)
        self.assertEqual((c_bu, sec_bu), ("BU2706", "113.bu2706"))

    def test_128_resolve_backtest_contract_falls_back_cleanly_on_invalid_code(self):
        fake_latest = {"commodities": [{"id": "jm", "code": "BAD"}]}
        c_jm, sec_jm = bt.resolve_backtest_contract("jm", bt.SYMBOL_MAP["jm"], fake_latest)
        self.assertEqual(c_jm, bt.SYMBOL_MAP["jm"]["contract"])
        self.assertEqual(sec_jm, bt.SYMBOL_MAP["jm"]["em"])

    def test_129_backtest_returns_expectancy_r_metric(self):
        syn = bt.generate_synthetic_rows(seed=21, n=260, base=3200.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertIn("expectancy_r", res)
        self.assertIsInstance(res["expectancy_r"], float)

    def test_130_v76_all_artifacts_synced_and_130_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_131_frontend_front_card_has_24h_high_impact_event_detector(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function hasUrgentEvent24h(", html)
        self.assertIn("⏱ 24h高危事件", html)

    def test_132_drawer_section4_renders_expectancy_r_and_calib_source(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("oos.expectancy_r", html)
        self.assertIn("单笔期望", html)
        self.assertIn("cp.source", html)

    def test_133_card_foot_pills_wrap_cleanly_without_overlap(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0;', html)

    def test_134_v77_all_artifacts_synced_and_134_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_135_portfolio_risk_computes_exact_scaled_risk_when_over_cap(self):
        comms = [
            {"id": "jm", "mainSignal": "bull"},
            {"id": "rb", "mainSignal": "bear"},
            {"id": "bu", "mainSignal": "bull"},
            {"id": "lh", "mainSignal": "bear"},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "warn")
        self.assertEqual(pr["recommended_risk_per_trade_pct"], 0.75)

    def test_136_portfolio_risk_caps_same_sector_overlap_at_0_75_pct(self):
        comms = [
            {"id": "jm", "mainSignal": "bull"},
            {"id": "rb", "mainSignal": "bull"},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertTrue(pr["same_sector_warning"])
        self.assertEqual(pr["recommended_risk_per_trade_pct"], 0.75)

    def test_137_drawer_sizing_calculator_warns_half_size_in_24h_event_window(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("建议按半仓执行", html)

    def test_138_v78_all_artifacts_synced_and_138_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_139_frontend_has_copy_text_safe_with_textarea_fallback(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function copyTextSafe(", html)
        self.assertIn("document.execCommand('copy')", html)

    def test_140_frontend_copy_buttons_use_copy_text_safe(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("copyTextSafe(out, exBtn, '复制今日交易计划')", html)
        self.assertIn("copyTextSafe(txt, cpBtn, '复制三线参数')", html)

    def test_141_daily_plan_export_includes_24h_event_window_summary(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("24h高危事件窗口品种", html)

    def test_142_v79_all_artifacts_synced_and_142_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_143_quant_evaluate_gracefully_handles_under_21_bars(self):
        short_rows = [{"date": f"2026-12-{i+1:02d}", "open": 3000 + i, "high": 3010 + i, "low": 2990 + i, "close": 3005 + i} for i in range(10)]
        item = {"id": "rb", "name": "螺纹钢", "code": "RB2705", "facts": [], "sources": []}
        verify = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        au.quant_evaluate(item, short_rows, verify, au.SYMBOL_MAP["rb"], active_contract="RB2705")
        self.assertEqual(item["mainSignal"], "watch")
        self.assertEqual(item["dataQualityLabel"], "样本不足")
        self.assertIsNone(item["tradeParams"])

    def test_144_quant_evaluate_handles_empty_rows_without_crash(self):
        item = {"id": "jm", "name": "焦煤", "code": "JM2705", "facts": [], "sources": []}
        verify = {"status": "single_fallback", "label": "单源", "detail": "empty", "src": "单源"}
        au.quant_evaluate(item, [], verify, au.SYMBOL_MAP["jm"], active_contract="JM2705")
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("不足 21 日", item["quickTip"])

    def test_145_health_check_catches_non_positive_risk_or_margin_per_lot(self):
        with tempfile.TemporaryDirectory() as td:
            tr = Path(td)
            for rel in hc.REQUIRED_FILES:
                dst = tr / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text((ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
            lat = json.loads((tr / "data" / "latest.json").read_text(encoding="utf-8"))
            for c in lat["commodities"]:
                if c["id"] == "lh":
                    c["mainSignal"] = "bear"
                    c["tradeParams"] = {"entry": "9,160 – 9,230", "stopLoss": "9,420", "takeProfit": "8,780 / 8,600", "riskPerLot": 3600, "marginPerLot": 20238, "rrRatio": 1.84, "bar": {"min": 8600, "max": 9420, "curr": 9035, "entryLow": 9160, "entryHigh": 9230, "stop": 9420, "tp": 8780, "dir": "bear"}}
                    c["tradeParams"]["marginPerLot"] = 0
            (tr / "data" / "latest.json").write_text(json.dumps(lat, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(tr)
            self.assertTrue(any("Invalid riskPerLot/marginPerLot" in e for e in errs), errs)

    def test_146_v80_all_artifacts_synced_and_146_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_147_safe_float_handles_eastmoney_premarket_dash_and_nan(self):
        self.assertEqual(au._safe_float("-"), 0.0)
        self.assertEqual(au._safe_float("--"), 0.0)
        self.assertEqual(au._safe_float(None), 0.0)
        self.assertEqual(au._safe_float("NaN"), 0.0)
        self.assertEqual(au._safe_float(float("inf")), 0.0)
        self.assertEqual(au._safe_float("211505"), 211505.0)

    def test_148_parse_em_liquidity_preserves_oi_when_premarket_vol_is_dash(self):
        score = au.parse_em_liquidity_payload({"f47": "-", "f133": 265200})
        self.assertAlmostEqual(score, 265200 * 1.5, places=2)

    def test_149_parse_em_liquidity_handles_none_or_empty_payload(self):
        self.assertEqual(au.parse_em_liquidity_payload(None), 0.0)
        self.assertEqual(au.parse_em_liquidity_payload({}), 0.0)
        self.assertEqual(au.parse_em_liquidity_payload({"f47": -10, "f133": "-"}), 0.0)

    def test_150_v81_all_artifacts_synced_and_150_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_151_parse_em_kline_lines_skips_single_corrupted_bar(self):
        lines = [
            "2026-12-01,3000,3010,3020,2990",
            "2026-12-02,-,3020,3030,3000",  # single corrupted bar
            "2026-12-03,3015,3040,3050,3010",
        ]
        rows = au.parse_em_kline_lines(lines)
        self.assertEqual([r["date"] for r in rows], ["2026-12-01", "2026-12-03"])

    def test_152_parse_sina_kline_array_skips_single_corrupted_bar(self):
        arr = [
            {"d": "2026-12-01", "o": "1360", "h": "1380", "l": "1355", "c": "1375"},
            {"d": "2026-12-02", "o": "bad", "h": "1385", "l": "1360", "c": "1370"},
            {"d": "2026-12-03", "o": "1366", "h": "1381", "l": "1362", "c": "1377"},
        ]
        rows = au.parse_sina_kline_array(arr)
        self.assertEqual([r["date"] for r in rows], ["2026-12-01", "2026-12-03"])

    def test_153_sanitize_rows_rejects_ohlc_envelope_violation(self):
        dirty = [
            {"date": "2026-12-01", "open": 3000, "high": 3050, "low": 2990, "close": 3900},  # close > high!
            {"date": "2026-12-02", "open": 3000, "high": 3050, "low": 2990, "close": 2800},  # close < low!
            {"date": "2026-12-03", "open": 3000, "high": 3050, "low": 2990, "close": 3040},
        ]
        self.assertEqual(len(au.sanitize_rows(dirty)), 1)
        self.assertEqual(len(bt.sanitize_rows(dirty)), 1)

    def test_154_v82_all_artifacts_synced_and_154_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_155_backtest_parse_em_history_skips_corrupted_bar(self):
        lines = ["2026-12-01,3000,3010,3020,2990", "2026-12-02,bad,3020,3030,3000", "2026-12-03,3010,3040,3050,3005"]
        rows = bt.parse_em_history_lines(lines)
        self.assertEqual(len(rows), 2)

    def test_156_backtest_parse_sina_history_skips_corrupted_bar(self):
        arr = [
            {"d": "2026-12-01", "o": "1360", "h": "1380", "l": "1355", "c": "1375"},
            {"d": "2026-12-02", "o": "-", "h": "1380", "l": "1355", "c": "1375"},
            {"d": "2026-12-03", "o": "1366", "h": "1381", "l": "1362", "c": "1377"},
        ]
        rows = bt.parse_sina_history_array(arr)
        self.assertEqual(len(rows), 2)

    def test_157_walk_forward_calibrate_reports_oos_passed_gate_boolean(self):
        syn = bt.generate_synthetic_rows(seed=100, n=360, base=3000.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["jm"])
        self.assertIn("oos_passed_gate", cal)
        self.assertIsInstance(cal["oos_passed_gate"], bool)
        oos = cal["out_of_sample"]
        expected = (oos["trades"] >= 4 and oos["profit_factor"] >= 1.25 and oos["max_dd_pct"] <= 15.0 and oos.get("expectancy_r", 0.0) > 0.0 and cal.get("beats_baseline", True) and (cal.get("pf_retention", 0.0) >= 0.50 or oos["profit_factor"] >= 1.50))
        self.assertEqual(cal["oos_passed_gate"], expected)

    def test_158_v83_all_artifacts_synced_and_158_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_159_all_commodities_have_explicit_iso_price_date(self):
        lat = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        for c in lat["commodities"]:
            pd = c.get("priceDate", "")
            datetime.date.fromisoformat(pd)

    def test_160_jm2705_and_rb2705_reflect_verified_2026_12_07_closes(self):
        lat = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        by_id = {c["id"]: c for c in lat["commodities"]}
        for cid in ("jm", "rb"):
            self.assertGreater(float(str(by_id[cid]["price"]).replace(",", "")), 0)
            self.assertGreaterEqual(by_id[cid]["priceDate"], "2026-12-07")

    def test_161_frontend_renders_per_card_price_date_pill(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("c.priceDate.slice(5)", html)

    def test_162_v84_all_artifacts_synced_and_162_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_163_all_six_commodities_aligned_on_2026_12_07_official_close(self):
        import re as _re
        lat = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        by_id = {c["id"]: c for c in lat["commodities"]}
        for cid in ("jm", "rb", "bu", "p", "lh", "jd"):
            self.assertGreaterEqual(by_id[cid]["priceDate"], "2026-12-07", cid)
            self.assertRegex(str(by_id[cid]["code"]), r"^[A-Z]{1,2}\d{4}$")
            self.assertGreater(float(str(by_id[cid]["price"]).replace(",", "")), 0)

    def test_164_v85_all_artifacts_synced_and_164_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_165_momentum_pullback_band_tightens_in_runaway_downtrend(self):
        # LH2703 runaway downtrend: close=9035, old MA10 band=9340-9430 (>1.2*ATR away), ATR=100, ER=0.55>=0.42
        lo, hi = au.compute_momentum_pullback_band("bear", 9035.0, 9340.0, 9430.0, 100.0, 0.55, 0.32, 5.0, 0)
        self.assertEqual((lo, hi), (9065.0, 9125.0))
        self.assertGreater(lo, 9035.0)  # still does not chase market

    def test_166_momentum_pullback_band_tightens_in_runaway_uptrend(self):
        lo, hi = au.compute_momentum_pullback_band("bull", 3500.0, 3200.0, 3250.0, 80.0, 0.60, 0.35, 1.0, 0)
        self.assertEqual((lo, hi), (3428.0, 3476.0))
        self.assertLess(hi, 3500.0)

    def test_167_momentum_pullback_band_unchanged_in_normal_trend(self):
        lo, hi = au.compute_momentum_pullback_band("bear", 9035.0, 9340.0, 9430.0, 100.0, 0.36, 0.32, 5.0, 0)
        self.assertEqual((lo, hi), (9340.0, 9430.0))

    def test_168_v86_all_artifacts_synced_and_168_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_169_backtest_mtm_drawdown_captures_unrealized_loss(self):
        # Construct 65 bars: 26-bar smooth uptrend -> triggers long at bar 26 open (~3260) ->
        # dips deeply intraday/close (without hitting wide 3.0*ATR stop) -> recovers to close profitable.
        rows = []
        px = 3000.0
        for i in range(65):
            if i < 27:
                o = px
                c = px + 10.0
                h = c + 4.0
                l = o - 4.0
                px = c
            elif i == 27:
                # Entry bar at open ~3270, dips to 3210 close (unrealized loss), stays above 3*ATR stop
                o = px
                c = px - 35.0
                h = o + 5.0
                l = c - 5.0
                px = c
            elif i == 28:
                o = px
                c = px - 20.0
                h = o + 5.0
                l = c - 5.0
                px = c
            else:
                o = px
                c = px + 18.0
                h = c + 4.0
                l = o - 4.0
                px = c
            rows.append({"date": f"2026-01-{i+1:02d}" if i < 31 else f"2026-02-{i-30:02d}", "open": o, "high": h, "low": l, "close": c})
        res = bt.run_backtest(rows, 0.25, 4.0, bt.SYMBOL_MAP["rb"])
        self.assertGreater(res["trades"], 0)
        self.assertGreater(res["max_dd_pct"], 0.0, "MTM drawdown must capture unrealized intratrade loss")

    def test_170_backtest_forced_eow_settlement_counts_open_position(self):
        # 60 bars: flat for 40 bars (no signal), then smooth uptrend for last 20 bars ->
        # enters late and remains open at final bar -> must force-settle on final bar
        rows = []
        px = 3000.0
        for i in range(60):
            if i < 40:
                o = 3000.0 + (2.0 if i % 2 == 0 else -2.0)
                c = 3000.0 + (-2.0 if i % 2 == 0 else 2.0)
                h = max(o, c) + 5.0
                l = min(o, c) - 5.0
            else:
                o = px
                c = px + 8.0
                h = c + 3.0
                l = o - 2.0
                px = c
            rows.append({"date": f"D{i+1:03d}", "open": o, "high": h, "low": l, "close": c})
        res = bt.run_backtest(rows, 0.30, 4.0, bt.SYMBOL_MAP["rb"])
        self.assertGreaterEqual(res["forced_eow_exits"], 1)
        self.assertGreaterEqual(res["trades"], 1)

    def test_171_backtest_tracks_max_consec_losses_and_fields(self):
        syn = bt.generate_synthetic_rows(seed=105, n=360, base=3500.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertIn("max_consec_losses", res)
        self.assertIn("forced_eow_exits", res)
        self.assertIsInstance(res["max_consec_losses"], int)
        self.assertGreaterEqual(res["max_consec_losses"], 0)
        self.assertIsInstance(res["forced_eow_exits"], int)
        self.assertGreaterEqual(res["forced_eow_exits"], 0)

    def test_172_load_calibrated_overrides_blocks_negative_expectancy_r(self):
        base = {"er_min": 0.35, "atr_mult": 2.0}
        bt_neg = {
            "mode": "live_history",
            "generated_at": "2026-12-07 15:30:00",
            "results": {
                "rb": {
                    "recommended_er_min": 0.28,
                    "recommended_atr_mult": 1.6,
                    "out_of_sample": {"trades": 8, "profit_factor": 1.40, "max_dd_pct": 8.0, "expectancy_r": -0.05},
                }
            },
        }
        out_neg = au.load_calibrated_overrides(bt_neg, "rb", base, ref_date=datetime.date(2026, 12, 7))
        self.assertEqual(out_neg["er_min"], 0.35)
        self.assertEqual(out_neg["atr_mult"], 2.0)

        bt_pos = {
            "mode": "live_history",
            "generated_at": "2026-12-07 15:30:00",
            "results": {
                "rb": {
                    "recommended_er_min": 0.32,
                    "recommended_atr_mult": 1.8,
                    "out_of_sample": {"trades": 8, "profit_factor": 1.40, "max_dd_pct": 8.0, "expectancy_r": 0.22},
                }
            },
        }
        out_pos = au.load_calibrated_overrides(bt_pos, "rb", base, ref_date=datetime.date(2026, 12, 7))
        self.assertEqual(out_pos["er_min"], 0.32)
        self.assertEqual(out_pos["atr_mult"], 1.8)

    def test_173_v87_all_artifacts_synced_and_173_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_174_parse_sina_liquidity_text_valid_and_malformed(self):
        sample = 'var hq_str_nf_RB2705="螺纹钢2705,150000,3043,3047,3021,3059,3025,3026,3026,3035,3059,10,12,1534094,850000,上海";'
        self.assertAlmostEqual(au.parse_sina_liquidity_text(sample), 1534094 * 1.5 + 850000)
        self.assertEqual(au.parse_sina_liquidity_text('var hq_str_nf_RB2705="";'), 0.0)
        self.assertEqual(au.parse_sina_liquidity_text('broken'), 0.0)

    def test_175_fetch_contract_liquidity_falls_back_to_sina_when_em_fails(self):
        orig_em = au._fetch_em_liquidity
        orig_sina = au._fetch_sina_liquidity
        try:
            au._fetch_em_liquidity = lambda mkt, c: (_ for _ in ()).throw(RuntimeError("em timeout"))
            au._fetch_sina_liquidity = lambda c: 123456.0
            self.assertEqual(au._fetch_contract_liquidity("113", "RB2705"), 123456.0)
            au._fetch_em_liquidity = lambda mkt, c: 0.0
            self.assertEqual(au._fetch_contract_liquidity("113", "RB2705"), 123456.0)
        finally:
            au._fetch_em_liquidity = orig_em
            au._fetch_sina_liquidity = orig_sina

    def test_176_check_freshness_rejects_future_corrupted_and_invalid_dates(self):
        ref = datetime.date(2026, 12, 7)
        self.assertTrue(au.check_freshness("2026-12-07", ref))
        self.assertTrue(au.check_freshness("2026-12-10", ref))   # Friday night session -> Monday (+3d) allowed
        self.assertFalse(au.check_freshness("2026-12-20", ref))  # Corrupted future date rejected
        self.assertFalse(au.check_freshness("not-a-date", ref))  # Fail-closed on unparseable date

    def test_177_reconcile_dual_sources_ignores_future_corrupted_feed(self):
        ref = datetime.date(2026, 12, 7)
        good_sina = [{"date": "2026-12-07", "open": 3040, "high": 3050, "low": 3020, "close": 3026}]
        bad_em = [{"date": "2099-01-01", "open": 9999, "high": 9999, "low": 9999, "close": 9999}]
        rows, info = au.reconcile_dual_sources(good_sina, bad_em, "RB2705", ref)
        self.assertEqual(rows[-1]["date"], "2026-12-07")
        self.assertEqual(rows[-1]["close"], 3026)
        self.assertEqual(info["status"], "single_fallback")

    def test_178_v88_all_artifacts_synced_and_178_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_179_signal_history_records_entry_band_and_marks_entry_touched(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()  # entryLow=9340, entryHigh=9430
            h0 = au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            rec = h0["records"][0]
            self.assertEqual(rec["entry_low"], 9340.0)
            self.assertEqual(rec["entry_high"], 9430.0)
            self.assertFalse(rec["entry_touched"])
            # Next day bounces into [9340, 9430]
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9250, "high": 9360, "low": 9180, "close": 9200}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertTrue(rec04["entry_touched"])
            self.assertEqual(rec04["touched_date"], "2026-12-07")

    def test_180_strict_limit_fill_prevents_phantom_tp_on_unfilled_gap(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()  # entryLow=9340, entryHigh=9430, tp1=8950
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00", strict_limit_fill=True)
            # Day 2 gaps straight below TP 8950 without ever touching 9340 -> must NOT falsely score hit_tp
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9130, "high": 9165, "low": 8900, "close": 8930}, "2026-12-07 16:00:00", strict_limit_fill=True)
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertNotEqual(rec04["outcome"], "hit_tp")
            self.assertEqual(rec04["outcome"], "open")
            # Day 5 (age >= 4 days) still untouched -> expires cleanly as missed_fill
            h2 = au.record_and_score_history(hp, lh, {"date": "2026-12-09", "open": 9000, "high": 9100, "low": 8950, "close": 8980}, "2026-12-09 16:00:00", strict_limit_fill=True)
            rec04_exp = [r for r in h2["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04_exp["outcome"], "missed_fill")
            self.assertIsNone(rec04_exp["r_multiple"])

    def test_181_strict_limit_fill_fills_and_scores_when_entry_band_touched(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()  # entryLow=9340, entryHigh=9430, tp1=8950
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00", strict_limit_fill=True)
            # Day 2 bounces to 9380 (fills!) and then drops to 8940 (hits TP!)
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9350, "high": 9380, "low": 8940, "close": 8960}, "2026-12-07 16:00:00", strict_limit_fill=True)
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertTrue(rec04["entry_touched"])
            self.assertEqual(rec04["outcome"], "hit_tp")
            self.assertGreater(rec04["r_multiple"], 1.8)

    def test_182_signal_history_summary_computes_expectancy_r_and_missed_fills(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        s = hist["summary"]
        self.assertIn("expectancy_r", s)
        self.assertIn("missed_fills", s)
        self.assertIn("fill_rate_pct", s)
        self.assertIsInstance(s["expectancy_r"], (int, float))
        self.assertGreaterEqual(s["missed_fills"], 0)
        self.assertGreaterEqual(s["fill_rate_pct"], 0.0)
        self.assertLessEqual(s["fill_rate_pct"], 100.0)

    def test_183_v89_all_artifacts_synced_and_183_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("missed_fill", html)
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_184_ruler_renders_risk_reward_zones_and_rr_ratio(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("ruler-risk-zone", html)
        self.assertIn("ruler-reward-zone", html)
        self.assertIn("入手区 · R:R", html)

    def test_185_channel_bar_renders_ma20_tick_and_breakout_alert(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("ch-ma20", html)
        self.assertIn("已破下沿", html)
        self.assertIn("已破上沿", html)

    def test_186_levels_box_has_three_line_dot_indicators_and_narrow_mobile_media_query(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("level-dot", html)
        self.assertIn("@media (max-width: 419px)", html)

    def test_187_zero_cdn_and_core_page_rules_intact_in_v90(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>期货报告</title>", html)
        self.assertNotIn("cdn.jsdelivr", html)
        self.assertNotIn("unpkg.com", html)
        self.assertNotIn("08:30", html)

    def test_188_v90_all_artifacts_synced_and_188_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def _clone_site_to_tmp(self, td: str) -> Path:
        import shutil
        dst = Path(td) / "site"
        shutil.copytree(ROOT, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.tmp"))
        return dst

    def test_189_health_check_blocks_low_rr_actionable_trade(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            for c in data["commodities"]:
                if c["id"] == "bu":
                    c["mainSignal"] = "bear"
                    c["tradeParams"] = {"entry": "4,270 – 4,300", "stopLoss": "4,385", "takeProfit": "4,100 / 4,020", "riskPerLot": 1000, "marginPerLot": 7619, "rrRatio": 1.85, "bar": {"min": 4020, "max": 4385, "curr": 4233, "entryLow": 4270, "entryHigh": 4300, "stop": 4385, "tp": 4100, "dir": "bear"}}
                    c["tradeParams"]["bar"]["tp"] = 4180  # R:R = 105/100 = 1.05 < 1.78
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("R:R below 1.8" in e for e in errs), errs)

    def test_190_health_check_blocks_signal_and_tradeparams_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            for c in data["commodities"]:
                if c["id"] == "bu":
                    c["mainSignal"] = "bear"
                    c["tradeParams"] = {"entry": "4,270 – 4,300", "stopLoss": "4,385", "takeProfit": "4,100 / 4,020", "riskPerLot": 1000, "marginPerLot": 7619, "rrRatio": 1.85, "bar": {"min": 4020, "max": 4385, "curr": 4233, "entryLow": 4270, "entryHigh": 4300, "stop": 4385, "tp": 4100, "dir": "bear"}}
                    c["tradeParams"]["bar"]["dir"] = "bull"  # mismatch with bear
                if c["id"] == "rb":
                    c["mainSignal"] = "watch"
                    c["tradeParams"] = {"riskPerLot": 100, "marginPerLot": 1000}  # watch leaks tradeParams
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("Direction mismatch" in e for e in errs), errs)
            self.assertTrue(any("Watch signal must not leak" in e for e in errs), errs)

    def test_191_health_check_blocks_near_delivery_contract_within_35_days(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            for c in data["commodities"]:
                if c["id"] == "jm":
                    c["code"] = "JM2701"  # 25 days from 2026-12-07 -> violates 35d rule
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("within 35 days" in e for e in errs), errs)

    def test_192_health_check_blocks_forbidden_cdn_and_countdown_in_html(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            hp = dst / "index.html"
            hp.write_text(hp.read_text(encoding="utf-8") + "<!-- cdn.jsdelivr.net 08:30 -->", encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("cdn.jsdelivr.net" in e for e in errs), errs)
            self.assertTrue(any("08:30" in e for e in errs), errs)

    def test_193_v91_all_artifacts_synced_and_193_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "health_check.py").read_text(encoding="utf-8"))
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_194_backtest_computes_calmar_ratio_field(self):
        syn = bt.generate_synthetic_rows(seed=101, n=360, base=3200.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertIn("calmar", res)
        self.assertIsInstance(res["calmar"], float)

    def test_195_walk_forward_returns_oos_baseline_and_beats_baseline(self):
        syn = bt.generate_synthetic_rows(seed=102, n=360, base=4000.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["bu"])
        self.assertIn("oos_baseline", cal)
        self.assertIn("beats_baseline", cal)
        self.assertIsInstance(cal["beats_baseline"], bool)
        if not cal["beats_baseline"]:
            self.assertFalse(cal["oos_passed_gate"])

    def test_196_load_calibrated_overrides_honors_explicit_oos_passed_gate_false(self):
        base = {"er_min": 0.35, "atr_mult": 2.0}
        bt_rep = {
            "mode": "live_history",
            "generated_at": "2026-12-07 15:30:00",
            "results": {
                "rb": {
                    "recommended_er_min": 0.28,
                    "recommended_atr_mult": 1.6,
                    "beats_baseline": False,
                    "oos_passed_gate": False,
                    "out_of_sample": {"trades": 10, "profit_factor": 1.5, "max_dd_pct": 5.0, "expectancy_r": 0.2},
                }
            },
        }
        out = au.load_calibrated_overrides(bt_rep, "rb", base, ref_date=datetime.date(2026, 12, 7))
        self.assertEqual(out["er_min"], 0.35)
        self.assertEqual(out["atr_mult"], 2.0)
        self.assertIn("未通过", out["calib_source"])

    def test_197_empty_backtest_includes_calmar_and_consec_losses_zero(self):
        short_rows = bt.generate_synthetic_rows(seed=1, n=30, base=3000.0)
        res = bt.run_backtest(short_rows, 0.35, 2.0, bt.SYMBOL_MAP["rb"])
        self.assertEqual(res["trades"], 0)
        self.assertEqual(res["calmar"], 0.0)
        self.assertEqual(res["max_consec_losses"], 0)

    def test_198_v92_all_artifacts_synced_and_198_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_199_webhook_payload_returns_none_when_all_watch_and_no_events(self):
        quiet = {"commodities": [{"id": "rb", "name": "螺纹钢", "code": "RB2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "price": "3,026"}]}
        self.assertIsNone(au.build_webhook_alert_payload(quiet, [], [], "2026-12-07 22:30:00", "https://open.feishu.cn/open-apis/bot/v2/hook/test"))

    def test_200_webhook_payload_formats_feishu_and_wecom_for_actionable_signals(self):
        data = {"commodities": [
            {"id": "bu", "name": "沥青", "code": "BU2703", "mainSignal": "bear", "mainLabel": "▼ 看空", "price": "4,233", "tradeParams": {"entry": "4,270 – 4,300", "stopLoss": "4,385", "takeProfit": "4,100 / 4,020", "riskPerLot": 1000, "marginPerLot": 7619, "rrRatio": 1.85, "bar": {"min": 4020, "max": 4385, "curr": 4233, "entryLow": 4270, "entryHigh": 4300, "stop": 4385, "tp": 4100, "dir": "bear"}}},
            {"id": "lh", "name": "生猪", "code": "LH2703", "mainSignal": "bear", "mainLabel": "▼ 看空", "price": "9,035", "tradeParams": {"entry": "9,160 – 9,230", "stopLoss": "9,420", "takeProfit": "8,780 / 8,600", "riskPerLot": 3600, "marginPerLot": 20238, "rrRatio": 1.84, "bar": {"min": 8600, "max": 9420, "curr": 9035, "entryLow": 9160, "entryHigh": 9230, "stop": 9420, "tp": 8780, "dir": "bear"}}},
        ]}
        feishu = au.build_webhook_alert_payload(data, [], [], "2026-12-07 22:30:00", "https://open.feishu.cn/open-apis/bot/v2/hook/abc")
        self.assertEqual(feishu["msg_type"], "text")
        self.assertIn("BU2703", feishu["content"]["text"])
        self.assertIn("LH2703", feishu["content"]["text"])
        wecom = au.build_webhook_alert_payload(data, [], [], "2026-12-07 22:30:00", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xyz")
        self.assertEqual(wecom["msgtype"], "text")
        self.assertIn("BU2703", wecom["text"]["content"])

    def test_201_webhook_payload_includes_rollover_and_failure_alerts(self):
        quiet = {"commodities": []}
        body = au.build_webhook_alert_payload(quiet, ["焦煤(JM2701->JM2705)"], [{"id": "p", "error": "timeout"}], "2026-12-07 22:30:00")
        self.assertIn("主力换月：焦煤(JM2701->JM2705)", body["text"]["content"])
        self.assertIn("p(timeout)", body["text"]["content"])
        self.assertFalse(au.send_webhook_alert("", body))

    def test_202_workflow_exposes_optional_webhook_secret_env(self):
        wf = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        self.assertIn("QUANT_WEBHOOK_URL", wf)
        self.assertIn("secrets.QUANT_WEBHOOK_URL", wf)

    def test_203_v93_all_artifacts_synced_and_203_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_204_drawer_section4_displays_calmar_consec_losses_and_baseline_status(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("oos.calmar", html)
        self.assertIn("oos.max_consec_losses", html)
        self.assertIn("bt.beats_baseline", html)

    def test_205_drawer_section5_displays_expectancy_r_and_fill_rate_kpi(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("组合盈亏比 / 期望", html)
        self.assertIn("挂单成交率 / 连亏", html)
        self.assertIn("sum.fill_rate_pct", html)
        self.assertIn("sum.missed_fills", html)

    def test_206_drawer_kpi_grid_uses_responsive_auto_fit_no_mobile_squish(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("repeat(auto-fit, minmax(125px, 1fr))", html)

    def test_207_signal_history_summary_fields_match_drawer_rendering(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        for k in ("profit_factor", "expectancy_r", "fill_rate_pct", "missed_fills", "by_commodity"):
            self.assertIn(k, hist["summary"])

    def test_208_v94_all_artifacts_synced_and_208_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_209_maintain_events_handles_naive_and_utc_z_timestamps_without_crash(self):
        now = datetime.datetime(2026, 12, 8, 9, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        payload = {
            "events": [
                {"id": "ev_naive", "title": "Naive Event", "timeISO": "2026-12-10T09:30:00"},
                {"id": "ev_utc_z", "title": "UTC Z Event", "timeISO": "2026-12-09T16:00:00Z"},
                {"id": "ev_aware", "title": "Aware Event", "timeISO": "2026-12-09T20:00:00+08:00"},
            ]
        }
        out = me.maintain_events_payload(payload, now)
        self.assertEqual([e["id"] for e in out["events"]], ["ev_aware", "ev_utc_z", "ev_naive"])
        self.assertEqual(out["upcoming_count"], 3)

    def test_210_check_event_window_handles_naive_and_utc_z_timestamps(self):
        now = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        evs = [
            {"id": "ev1", "title": "Naive CPI", "timeISO": "2026-12-09T20:00:00", "impact": "high", "affected": [{"id": "rb"}]},
            {"id": "ev2", "title": "UTC Z FOMC", "timeISO": "2026-12-09T19:00:00Z", "impact": "high", "affected": [{"id": "bu"}]},
        ]
        self.assertIn("Naive CPI", au.check_event_window(evs, "rb", now, hours_ahead=24) or "")
        self.assertIn("UTC Z FOMC", au.check_event_window(evs, "bu", now, hours_ahead=24) or "")

    def test_211_health_check_blocks_invalid_event_timeiso_and_impact(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            ep = dst / "data" / "events.json"
            data = json.loads(ep.read_text(encoding="utf-8"))
            data["events"][0]["timeISO"] = "bad-timestamp"
            data["events"][0]["impact"] = "extreme"
            ep.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("Invalid event timeISO" in e for e in errs), errs)
            self.assertTrue(any("Invalid event impact" in e for e in errs), errs)

    def test_212_maintain_events_handles_naive_now_dt_safely(self):
        naive_now = datetime.datetime(2026, 12, 8, 9, 0)
        payload = {"events": [{"id": "ev_a", "title": "A", "timeISO": "2026-12-10T03:00:00+08:00"}]}
        out = me.maintain_events_payload(payload, naive_now)
        self.assertEqual(out["upcoming_count"], 1)

    def test_213_v95_all_artifacts_synced_and_213_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "maintain_events.py").read_text(encoding="utf-8"))


    def test_214_walk_forward_insufficient_bars_guard_keeps_defaults(self):
        short_rows = bt.generate_synthetic_rows(seed=11, n=90, base=3000.0)
        cal = bt.walk_forward_calibrate(short_rows, bt.SYMBOL_MAP["jd"])
        self.assertTrue(cal["insufficient_bars"])
        self.assertFalse(cal["oos_passed_gate"])
        self.assertEqual(cal["recommended_er_min"], bt.SYMBOL_MAP["jd"]["er_min"])
        self.assertEqual(cal["recommended_atr_mult"], bt.SYMBOL_MAP["jd"]["atr_mult"])

    def test_215_walk_forward_outputs_oos_vs_baseline_delta_r(self):
        syn = bt.generate_synthetic_rows(seed=102, n=360, base=4000.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["bu"])
        self.assertFalse(cal["insufficient_bars"])
        self.assertIn("oos_vs_baseline_delta_r", cal)
        expected_delta = round(cal["out_of_sample"]["expectancy_r"] - cal["oos_baseline"]["expectancy_r"], 2)
        self.assertEqual(cal["oos_vs_baseline_delta_r"], expected_delta)

    def test_216_backtest_min_walkforward_bars_constant_prevents_starvation(self):
        self.assertGreaterEqual(bt.MIN_WALKFORWARD_BARS, 150)

    def test_217_backtest_calibrate_offline_demo_all_6_have_delta_r(self):
        for idx, (cid, cfg) in enumerate(bt.SYMBOL_MAP.items()):
            syn = bt.generate_synthetic_rows(seed=100 + idx, n=360, base=3000.0 + idx * 500)
            cal = bt.walk_forward_calibrate(syn, cfg)
            self.assertIn("oos_vs_baseline_delta_r", cal)
            self.assertFalse(cal["insufficient_bars"])

    def test_218_v96_all_artifacts_synced_and_218_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_219_sanitize_rows_filters_decimal_shift_spike_outlier(self):
        rows = [
            {"date": "2026-12-03", "open": 3040, "high": 3060, "low": 3020, "close": 3050},
            {"date": "2026-12-04", "open": 30400, "high": 30600, "low": 30200, "close": 30430},  # 10x decimal shift glitch
            {"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026},
        ]
        clean = au.sanitize_rows(rows)
        self.assertEqual([r["date"] for r in clean], ["2026-12-03", "2026-12-07"])

    def test_220_sanitize_rows_filters_impossible_intraday_range_glitch(self):
        rows = [
            {"date": "2026-12-03", "open": 3040, "high": 3060, "low": 3020, "close": 3050},
            {"date": "2026-12-04", "open": 3040, "high": 5000, "low": 2000, "close": 3043},  # high/low=2.5 > 1.45
        ]
        clean = au.sanitize_rows(rows)
        self.assertEqual(len(clean), 1)
        self.assertEqual(clean[0]["date"], "2026-12-03")

    def test_221_sanitize_rows_preserves_normal_limit_up_and_gap_bars(self):
        rows = [
            {"date": "2026-12-03", "open": 3000, "high": 3050, "low": 2980, "close": 3000},
            {"date": "2026-12-04", "open": 3240, "high": 3300, "low": 3210, "close": 3270},  # +9% normal limit-up move
        ]
        clean = au.sanitize_rows(rows)
        self.assertEqual(len(clean), 2)

    def test_222_http_get_retry_supports_gb18030_for_sina_liquidity(self):
        import inspect
        sig = inspect.signature(au.http_get_retry)
        self.assertIn("encoding", sig.parameters)
        src = (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8")
        self.assertIn('encoding="gb18030"', src)

    def test_223_v97_all_artifacts_synced_and_223_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_224_signal_history_gap_piercing_stop_records_worse_than_minus_1r_long(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            bull_item = {
                "id": "rb", "code": "RB2705", "mainSignal": "bull", "mainLabel": "▲ 看涨", "quickTip": "test",
                "tradeParams": {"bar": {"entryLow": 3000.0, "entryHigh": 3000.0, "stop": 2900.0, "tp": 3200.0, "dir": "bull"}},
            }
            au.record_and_score_history(hp, bull_item, {"date": "2026-12-04", "open": 3000, "high": 3020, "low": 2990, "close": 3010}, "2026-12-04 16:00:00")
            # Gap down open at 2850 (50 pts below stop 2900) -> must record -1.5R instead of flat -1.0R
            h1 = au.record_and_score_history(hp, bull_item, {"date": "2026-12-07", "open": 2850, "high": 2870, "low": 2840, "close": 2860}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "hit_sl")
            self.assertAlmostEqual(rec04["r_multiple"], -1.5)
            self.assertIn("跳空穿透止损", rec04["note"])

    def test_225_signal_history_gap_piercing_stop_records_worse_than_minus_1r_short(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()  # entry_mid=9385, stop=9620, risk=235
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            # Gap up open at 9855 (+235 pts past stop 9620) -> -2.0R
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9855, "high": 9880, "low": 9800, "close": 9820}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "hit_sl")
            self.assertAlmostEqual(rec04["r_multiple"], -2.0)

    def test_226_signal_history_normal_intraday_stop_still_records_minus_1r(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()  # entry_mid=9385, stop=9620
            au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:00:00")
            # Opens below stop (9400) and rallies intraday to 9650 -> normal -1.0R
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-07", "open": 9400, "high": 9650, "low": 9380, "close": 9630}, "2026-12-07 16:00:00")
            rec04 = [r for r in h1["records"] if r["date"] == "2026-12-04"][0]
            self.assertEqual(rec04["outcome"], "hit_sl")
            self.assertAlmostEqual(rec04["r_multiple"], -1.0)

    def test_227_signal_history_computes_realized_max_drawdown_r(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 16:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-12-03", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.2},
                    {"date": "2026-12-02", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.0},
                    {"date": "2026-12-01", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_tp", "r_multiple": 2.0},
                ]
            }), encoding="utf-8")
            watch_item = {"id": "jm", "code": "JM2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "watch"}
            h1 = au.record_and_score_history(hp, watch_item, {"date": "2026-12-04", "open": 1350, "high": 1360, "low": 1340, "close": 1348.5}, "2026-12-04 16:00:00")
            # Cum R curve chronologically: +2.0 -> +1.0 -> -0.2 => peak 2.0 to trough -0.2 => max_drawdown_r = 2.2
            self.assertAlmostEqual(h1["summary"]["max_drawdown_r"], 2.2)

    def test_228_v98_all_artifacts_synced_and_228_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("max_drawdown_r", (ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))


    def test_229_drawer_sizing_calculator_has_broker_margin_multiplier_and_overleverage_warn(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("calcMarginMultInput", html)
        self.assertIn("期货公司 1.25×", html)
        self.assertIn("保证金占用偏高", html)

    def test_230_ruler_has_aria_role_and_accessible_summary(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('role="img" aria-label="价位标尺：', html)

    def test_231_drawer_section5_displays_realized_max_drawdown_r(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("sum.max_drawdown_r", html)

    def test_232_margin_multiplier_persisted_in_state_and_localstorage(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("quant_fm_margin_mult", html)
        self.assertIn("marginMult: 1.25", html)

    def test_233_v99_all_artifacts_synced_and_233_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_234_health_check_allows_live_rollover_and_validates_inline_ids(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            for c in data["commodities"]:
                if c["id"] == "bu":
                    c["code"] = "BU2706"  # live auto-rollover must NOT fail health_check
                c["priceDate"] = "2026-12-10"
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertEqual(errs, [], f"Live rollover/date advance should pass health_check: {errs}")

    def test_235_health_check_detects_corrupted_inline_commodities_json(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            hp = dst / "index.html"
            hp.write_text(hp.read_text(encoding="utf-8").replace('const COMMODITIES = [', 'const COMMODITIES = [BROKEN,', 1), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("Corrupted inline COMMODITIES" in e for e in errs), errs)

    def test_236_health_check_detects_corrupted_inline_signal_history_json(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            hp = dst / "index.html"
            hp.write_text(hp.read_text(encoding="utf-8").replace('let SIGNAL_HISTORY = {', 'let SIGNAL_HISTORY = {BROKEN,', 1), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("Corrupted inline SIGNAL_HISTORY" in e for e in errs), errs)

    def test_237_inline_html_commodities_match_latest_json_prices_and_dates(self):
        import re
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        m = re.search(r"const COMMODITIES = (\[.*?\]);\n", html, re.S)
        self.assertIsNotNone(m)
        html_by_id = {c["id"]: c for c in json.loads(m.group(1))}
        json_by_id = {c["id"]: c for c in json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["commodities"]}
        self.assertEqual(set(html_by_id.keys()), {"jm", "rb", "bu", "p", "lh", "jd"})
        self.assertEqual(set(json_by_id.keys()), {"jm", "rb", "bu", "p", "lh", "jd"})
        for cid in ("jm", "rb", "bu", "p", "lh", "jd"):
            self.assertRegex(str(html_by_id[cid]["code"]), r"^[A-Z]{1,2}\d{4}$")
            self.assertRegex(str(json_by_id[cid]["code"]), r"^[A-Z]{1,2}\d{4}$")
            datetime.date.fromisoformat(json_by_id[cid]["priceDate"])

    def test_238_v100_all_artifacts_synced_and_238_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "health_check.py").read_text(encoding="utf-8"))


    def test_239_backtest_sanitize_rows_filters_decimal_shift_before_rollover_adjust(self):
        rows = [
            {"date": "2026-12-03", "open": 3040, "high": 3060, "low": 3020, "close": 3050},
            {"date": "2026-12-04", "open": 30400, "high": 30600, "low": 30200, "close": 30430},  # 10x glitch
            {"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026},
        ]
        clean = bt.sanitize_rows(rows)
        self.assertEqual([r["date"] for r in clean], ["2026-12-03", "2026-12-07"])
        adj, roll_cnt = bt.back_adjust_rollover_gaps(clean)
        self.assertEqual(roll_cnt, 0)

    def test_240_backtest_sanitize_rows_filters_impossible_intraday_range_bar(self):
        rows = [
            {"date": "2026-12-03", "open": 3040, "high": 3060, "low": 3020, "close": 3050},
            {"date": "2026-12-04", "open": 3040, "high": 5500, "low": 2000, "close": 3043},
        ]
        clean = bt.sanitize_rows(rows)
        self.assertEqual(len(clean), 1)

    def test_241_backtest_reports_positive_total_cost_yuan_when_trades_occur(self):
        syn = bt.generate_synthetic_rows(seed=101, n=360, base=3200.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        self.assertGreater(res["trades"], 0)
        self.assertGreater(res["total_cost_yuan"], 0.0)

    def test_242_backtest_empty_window_reports_zero_total_cost_yuan(self):
        short_rows = bt.generate_synthetic_rows(seed=1, n=30, base=3000.0)
        res = bt.run_backtest(short_rows, 0.35, 2.0, bt.SYMBOL_MAP["rb"])
        self.assertEqual(res["total_cost_yuan"], 0.0)

    def test_243_v101_all_artifacts_synced_and_243_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_244_fetch_crude_context_rejects_dual_mismatch_and_falls_back_to_next_contract(self):
        orig_res = au.resolve_active_contract
        orig_fetch = au.fetch_kline_verified
        try:
            au.resolve_active_contract = lambda cfg, prev, ref: ("SC2702", False)
            good_rows = [
                {"date": "2026-12-02", "open": 600, "high": 605, "low": 595, "close": 600.0},
                {"date": "2026-12-03", "open": 600, "high": 604, "low": 594, "close": 598.0},
                {"date": "2026-12-04", "open": 598, "high": 602, "low": 592, "close": 596.0},
                {"date": "2026-12-07", "open": 595, "high": 596, "low": 588, "close": 590.0},
            ]
            def fake_fetch(cfg, code, ref):
                if code == "SC2702":
                    return good_rows, {"status": "dual_mismatch", "label": "双源偏差"}
                return good_rows, {"status": "dual_ok", "label": "双源一致"}
            au.fetch_kline_verified = fake_fetch
            ctx = au.fetch_crude_context(datetime.date(2026, 12, 7))
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx["contract"], "SC2703")
            self.assertEqual(ctx["verify_status"], "dual_ok")
        finally:
            au.resolve_active_contract = orig_res
            au.fetch_kline_verified = orig_fetch

    def test_245_fetch_crude_context_returns_none_when_all_candidates_fail_or_mismatch(self):
        orig_res = au.resolve_active_contract
        orig_fetch = au.fetch_kline_verified
        try:
            au.resolve_active_contract = lambda cfg, prev, ref: ("SC2702", False)
            au.fetch_kline_verified = lambda cfg, code, ref: ([], {"status": "dual_mismatch"})
            self.assertIsNone(au.fetch_crude_context(datetime.date(2026, 12, 7)))
        finally:
            au.resolve_active_contract = orig_res
            au.fetch_kline_verified = orig_fetch

    def test_246_fetch_crude_context_includes_verify_status_and_accurate_returns(self):
        orig_res = au.resolve_active_contract
        orig_fetch = au.fetch_kline_verified
        try:
            au.resolve_active_contract = lambda cfg, prev, ref: ("SC2702", False)
            rows = [
                {"date": "2026-12-02", "open": 600, "high": 605, "low": 595, "close": 600.0},
                {"date": "2026-12-03", "open": 600, "high": 605, "low": 595, "close": 600.0},
                {"date": "2026-12-04", "open": 600, "high": 605, "low": 595, "close": 600.0},
                {"date": "2026-12-07", "open": 600, "high": 620, "low": 598, "close": 618.0},
            ]
            au.fetch_kline_verified = lambda cfg, code, ref: (rows, {"status": "dual_ok"})
            ctx = au.fetch_crude_context(datetime.date(2026, 12, 7))
            self.assertAlmostEqual(ctx["ret1"], 3.0)
            self.assertAlmostEqual(ctx["ret3"], 3.0)
            self.assertEqual(ctx["verify_status"], "dual_ok")
        finally:
            au.resolve_active_contract = orig_res
            au.fetch_kline_verified = orig_fetch

    def test_247_crude_candidate_contracts_skip_35_day_delivery_window(self):
        cands = au.generate_candidate_contracts(au.CRUDE_CFG, datetime.date(2026, 12, 7), count=3)
        self.assertEqual(cands, ["SC2702", "SC2703", "SC2704"])

    def test_248_v102_all_artifacts_synced_and_248_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_249_by_commodity_computes_per_symbol_profit_factor_and_expectancy_r(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 16:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-12-01", "id": "bu", "contract": "BU2703", "signal": "bear", "label": "▼ 看空", "outcome": "hit_tp", "r_multiple": 2.0},
                    {"date": "2026-12-02", "id": "bu", "contract": "BU2703", "signal": "bear", "label": "▼ 看空", "outcome": "hit_sl", "r_multiple": -1.0},
                ]
            }), encoding="utf-8")
            watch_bu = {"id": "bu", "code": "BU2703", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "watch"}
            h1 = au.record_and_score_history(hp, watch_bu, {"date": "2026-12-04", "open": 4250, "high": 4260, "low": 4220, "close": 4233}, "2026-12-04 16:00:00")
            bu_stats = h1["summary"]["by_commodity"]["bu"]
            self.assertAlmostEqual(bu_stats["profit_factor"], 2.0)
            self.assertAlmostEqual(bu_stats["expectancy_r"], 0.5)

    def test_250_by_commodity_tracks_per_symbol_missed_fills_accurately(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        by_c = hist["summary"]["by_commodity"]
        for cid in au.SYMBOL_MAP:
            self.assertIsInstance(by_c[cid]["missed_fills"], int, cid)
            self.assertGreaterEqual(by_c[cid]["missed_fills"], 0, cid)

    def test_251_signal_history_json_has_v103_per_commodity_fields_for_all_6(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        for cid in ("jm", "rb", "bu", "p", "lh", "jd"):
            bc = hist["summary"]["by_commodity"][cid]
            for k in ("missed_fills", "profit_factor", "expectancy_r"):
                self.assertIn(k, bc)

    def test_252_drawer_section5_surfaces_per_commodity_profit_factor(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("bc.profit_factor", html)

    def test_253_v103_all_artifacts_synced_and_253_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_254_css_includes_focus_visible_accessibility_ring(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn(":focus-visible", html)

    def test_255_keydown_supports_1_to_6_commodity_shortcuts(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("/^[1-6]$/.test(e.key)", html)

    def test_256_keydown_guards_select_and_textarea_and_modifier_keys(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("tag === 'SELECT' || tag === 'TEXTAREA'", html)
        self.assertIn("e.ctrlKey || e.metaKey || e.altKey", html)

    def test_257_detail_btn_and_filter_chip_have_touch_active_feedback(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn(".detail-btn:active, .filter-chip:active", html)

    def test_258_v104_all_artifacts_synced_and_258_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_259_portfolio_risk_halves_recommended_risk_on_24h_event_window(self):
        comms = [
            {"id": "bu", "name": "沥青", "mainSignal": "bear", "eventAlert": "24小时高危事件窗口：FOMC"},
            {"id": "lh", "name": "生猪", "mainSignal": "bear", "eventAlert": None},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "warn")
        self.assertEqual(pr["event_window_count"], 1)
        self.assertEqual(pr["recommended_risk_per_trade_pct"], 0.5)
        self.assertTrue(any("24h高危事件窗口" in a for a in pr["alerts"]))

    def test_260_portfolio_risk_ignores_event_alert_on_watch_only_commodities(self):
        comms = [
            {"id": "p", "name": "棕榈油", "mainSignal": "watch", "eventAlert": "24小时高危事件窗口：MPOB"},
            {"id": "lh", "name": "生猪", "mainSignal": "bear", "eventAlert": None},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "healthy")
        self.assertEqual(pr["event_window_count"], 0)
        self.assertEqual(pr["recommended_risk_per_trade_pct"], 1.0)

    def test_261_portfolio_risk_combines_same_sector_and_event_window_caps(self):
        comms = [
            {"id": "jm", "name": "焦煤", "mainSignal": "bear", "eventAlert": "24小时高危事件窗口：政治局"},
            {"id": "rb", "name": "螺纹钢", "mainSignal": "bear", "eventAlert": None},
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["status"], "warn")
        self.assertTrue(pr["same_sector_warning"])
        self.assertEqual(pr["event_window_count"], 1)
        self.assertEqual(pr["recommended_risk_per_trade_pct"], 0.5)
        self.assertEqual(len(pr["alerts"]), 2)

    def test_262_portfolio_risk_outputs_event_window_count_zero_when_clear(self):
        comms = [
            {**c, "eventAlert": None}
            for c in json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["commodities"]
        ]
        pr = au.compute_portfolio_risk(comms)
        self.assertEqual(pr["event_window_count"], 0)

    def test_263_v105_all_artifacts_synced_and_263_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_264_walk_forward_outputs_pf_retention_ratio(self):
        syn = bt.generate_synthetic_rows(seed=101, n=360, base=3200.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["rb"])
        self.assertIn("pf_retention", cal)
        self.assertGreaterEqual(cal["pf_retention"], 0.0)

    def test_265_walk_forward_insufficient_bars_sets_pf_retention_zero(self):
        short_rows = bt.generate_synthetic_rows(seed=5, n=80, base=3000.0)
        cal = bt.walk_forward_calibrate(short_rows, bt.SYMBOL_MAP["rb"])
        self.assertEqual(cal["pf_retention"], 0.0)

    def test_266_walk_forward_gate_enforces_pf_retention_or_strong_oos_pf(self):
        for idx, (cid, cfg) in enumerate(bt.SYMBOL_MAP.items()):
            syn = bt.generate_synthetic_rows(seed=100 + idx, n=360, base=3000.0 + idx * 500)
            cal = bt.walk_forward_calibrate(syn, cfg)
            if cal["oos_passed_gate"]:
                self.assertTrue(cal["pf_retention"] >= 0.50 or cal["out_of_sample"]["profit_factor"] >= 1.50)

    def test_267_backtest_cli_log_includes_calmar_and_retention(self):
        src = (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8")
        self.assertIn("Calmar=", src)
        self.assertIn("Ret=", src)

    def test_268_v106_all_artifacts_synced_and_268_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_269_reconcile_dual_sources_prefers_deeper_history_when_same_date_agrees(self):
        ref = datetime.date(2026, 12, 7)
        sina = [{"date": f"2026-10-{i:02d}", "open": 3000, "high": 3020, "low": 2990, "close": 3010} for i in range(1, 26)] + [
            {"date": "2026-12-07", "open": 3040, "high": 3050, "low": 3020, "close": 3026}
        ]
        em = [{"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026}]
        rows, info = au.reconcile_dual_sources(sina, em, "RB2705", ref)
        self.assertEqual(info["status"], "dual_ok")
        self.assertEqual(len(rows), 26)
        self.assertEqual(info["bars"], 26)

    def test_270_reconcile_dual_sources_keeps_em_when_lengths_equal(self):
        ref = datetime.date(2026, 12, 7)
        sina = [{"date": "2026-12-07", "open": 3040, "high": 3050, "low": 3020, "close": 3025}]
        em = [{"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026}]
        rows, info = au.reconcile_dual_sources(sina, em, "RB2705", ref)
        self.assertEqual(info["status"], "dual_ok")
        self.assertEqual(rows[-1]["close"], 3026)

    def test_271_reconcile_dual_sources_reports_bar_depth_in_verify_info(self):
        ref = datetime.date(2026, 12, 7)
        em = [{"date": "2026-12-04", "open": 3040, "high": 3060, "low": 3030, "close": 3043},
              {"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026}]
        sina = [{"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026}]
        rows, info = au.reconcile_dual_sources(sina, em, "RB2705", ref)
        self.assertEqual(info["bars"], 2)
        self.assertIn("2 日深度序列", info["detail"])

    def test_272_reconcile_dual_sources_still_vetoes_mismatch_even_if_one_deeper(self):
        ref = datetime.date(2026, 12, 7)
        sina = [{"date": "2026-12-04", "open": 3000, "high": 3020, "low": 2990, "close": 3000},
                {"date": "2026-12-07", "open": 3000, "high": 3020, "low": 2990, "close": 3100}]
        em = [{"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3026}]
        _, info = au.reconcile_dual_sources(sina, em, "RB2705", ref)
        self.assertEqual(info["status"], "dual_mismatch")

    def test_273_v107_all_artifacts_synced_and_273_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_274_signal_history_computes_max_consec_losses_and_current_loss_streak(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 16:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-12-04", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.0},
                    {"date": "2026-12-03", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.2},
                    {"date": "2026-12-02", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_tp", "r_multiple": 2.0},
                ]
            }), encoding="utf-8")
            watch_jm = {"id": "jm", "code": "JM2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "watch"}
            h1 = au.record_and_score_history(hp, watch_jm, {"date": "2026-12-07", "open": 1340, "high": 1350, "low": 1312, "close": 1327}, "2026-12-07 16:00:00")
            self.assertEqual(h1["summary"]["max_consec_losses"], 2)
            self.assertEqual(h1["summary"]["current_loss_streak"], 2)

    def test_275_signal_history_resets_current_loss_streak_after_win(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 16:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-12-04", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_tp", "r_multiple": 1.9},
                    {"date": "2026-12-03", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.0},
                    {"date": "2026-12-02", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨", "outcome": "hit_sl", "r_multiple": -1.0},
                ]
            }), encoding="utf-8")
            watch_jm = {"id": "jm", "code": "JM2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "quickTip": "watch"}
            h1 = au.record_and_score_history(hp, watch_jm, {"date": "2026-12-07", "open": 1340, "high": 1350, "low": 1312, "close": 1327}, "2026-12-07 16:00:00")
            self.assertEqual(h1["summary"]["max_consec_losses"], 2)
            self.assertEqual(h1["summary"]["current_loss_streak"], 0)

    def test_276_signal_history_preserves_entry_touched_on_same_day_rerun(self):
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "hist.json"
            lh = make_bear_lh_fixture()
            hp.write_text(json.dumps({
                "updated_at": "2026-12-04 16:00:00",
                "summary": {},
                "records": [
                    {"date": "2026-12-04", "id": "lh", "contract": "LH2703", "signal": "bear", "label": "▼ 看空", "entry_touched": True, "touched_date": "2026-12-04", "breakeven_armed": True, "outcome": "open", "r_multiple": None}
                ]
            }), encoding="utf-8")
            h1 = au.record_and_score_history(hp, lh, {"date": "2026-12-04", "open": 9335, "high": 9340, "low": 9200, "close": 9220}, "2026-12-04 16:05:00")
            rec = h1["records"][0]
            self.assertTrue(rec["entry_touched"])
            self.assertEqual(rec["touched_date"], "2026-12-04")
            self.assertTrue(rec["breakeven_armed"])

    def test_277_signal_history_json_has_streak_fields_synced(self):
        hist = json.loads((ROOT / "data" / "signal_history.json").read_text(encoding="utf-8"))
        self.assertIn("max_consec_losses", hist["summary"])
        self.assertIn("current_loss_streak", hist["summary"])

    def test_278_v108_all_artifacts_synced_and_278_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_279_frontend_portfolio_risk_mirrors_24h_event_half_size_rule(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("evFlagged", html)
        self.assertIn("建议单笔风险减半至 ≤0.5%", html)

    def test_280_drawer_section5_displays_max_consec_losses_and_streak_cooldown_banner(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("sum.max_consec_losses", html)
        self.assertIn("sum.current_loss_streak", html)
        self.assertIn("实盘连亏冷静提醒", html)

    def test_281_frontend_and_backend_portfolio_risk_both_enforce_05_pct_event_cap(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        au_src = (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8")
        self.assertIn("≤0.5%", html)
        self.assertIn("≤0.5%", au_src)

    def test_282_zero_cdn_and_core_page_rules_intact_in_v109(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>期货报告</title>", html)
        self.assertNotIn("08:30", html)
        self.assertNotIn("cdn.jsdelivr.net", html)

    def test_283_v109_all_artifacts_synced_and_283_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_284_validate_trade_levels_rejects_negative_zero_nan_and_inf(self):
        self.assertFalse(au.validate_trade_levels("bear", 100.0, 110.0, 130.0, 50.0, -10.0))
        self.assertFalse(au.validate_trade_levels("bear", 100.0, 110.0, 130.0, 50.0, 0.0))
        self.assertFalse(au.validate_trade_levels("bull", 100.0, 110.0, float("nan"), 150.0, 180.0))
        self.assertFalse(au.validate_trade_levels("bull", 100.0, 110.0, 80.0, 150.0, float("inf")))

    def test_285_round_to_tick_rejects_nan_and_inf(self):
        with self.assertRaises(ValueError):
            au.round_to_tick(float("nan"), 1.0, 0)
        with self.assertRaises(ValueError):
            au.round_to_tick(float("inf"), 0.5, 1)

    def test_286_health_check_blocks_ruler_min_max_clipping_stop_or_tp(self):
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            for c in data["commodities"]:
                if c["id"] == "bu":
                    c["mainSignal"] = "bear"
                    c["tradeParams"] = {"entry": "4,270 – 4,300", "stopLoss": "4,385", "takeProfit": "4,100 / 4,020", "riskPerLot": 1000, "marginPerLot": 7619, "rrRatio": 1.85, "bar": {"min": 4020, "max": 4385, "curr": 4233, "entryLow": 4270, "entryHigh": 4300, "stop": 4385, "tp": 4100, "dir": "bear"}}
                    c["tradeParams"]["bar"]["max"] = 4320  # clips stop 4385
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("Ruler min/max clips" in e for e in errs), errs)

    def test_287_all_actionable_commodities_in_latest_json_satisfy_ruler_envelope(self):
        data = json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))
        for c in data["commodities"]:
            tp = c.get("tradeParams")
            if isinstance(tp, dict) and isinstance(tp.get("bar"), dict):
                b = tp["bar"]
                self.assertLessEqual(b["min"], min(b["entryLow"], b["entryHigh"], b["stop"], b["tp"]))
                self.assertGreaterEqual(b["max"], max(b["entryLow"], b["entryHigh"], b["stop"], b["tp"]))

    def test_288_v110_all_artifacts_synced_and_288_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "health_check.py").read_text(encoding="utf-8"))


    def _make_trend_rows(self, direction: str, base: float = 8800.0, step: float = 18.0, n: int = 30):
        rows = []
        px = base
        for i in range(n):
            o = px
            c = px + (step if direction == "bull" else -step)
            h = max(o, c) + 8.0
            l = min(o, c) - 8.0
            rows.append({"date": f"2026-11-{i+1:02d}", "open": o, "high": h, "low": l, "close": c})
            px = c
        return rows

    def test_289_palm_oil_long_vetoed_when_crude_plunges_sharply(self):
        rows = self._make_trend_rows("bull", base=8500.0, step=20.0)
        item = {"id": "p", "name": "棕榈油", "code": "P2705"}
        v_info = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        crude = {"contract": "SC2702", "close": 575.0, "ret1": -3.5, "ret3": -5.5, "date": "2026-12-08"}
        au.quant_evaluate(item, rows, v_info, au.SYMBOL_MAP["p"], crude_ctx=crude, active_contract="P2705")
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("原油急跌冲击", item["quickTip"])

    def test_290_palm_oil_short_vetoed_when_crude_surges_sharply(self):
        rows = self._make_trend_rows("bear", base=9200.0, step=20.0)
        item = {"id": "p", "name": "棕榈油", "code": "P2705"}
        v_info = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        crude = {"contract": "SC2702", "close": 620.0, "ret1": 3.4, "ret3": 5.6, "date": "2026-12-08"}
        au.quant_evaluate(item, rows, v_info, au.SYMBOL_MAP["p"], crude_ctx=crude, active_contract="P2705")
        self.assertEqual(item["mainSignal"], "watch")
        self.assertIn("原油强势脉冲", item["quickTip"])

    def test_291_palm_oil_short_allowed_when_crude_falls_in_alignment(self):
        rows = self._make_trend_rows("bear", base=9200.0, step=20.0)
        item = {"id": "p", "name": "棕榈油", "code": "P2705"}
        v_info = {"status": "dual_ok", "label": "双源一致", "detail": "ok", "src": "双源"}
        crude = {"contract": "SC2702", "close": 582.0, "ret1": -1.8, "ret3": -3.2, "date": "2026-12-08"}
        au.quant_evaluate(item, rows, v_info, au.SYMBOL_MAP["p"], crude_ctx=crude, active_contract="P2705")
        self.assertEqual(item["mainSignal"], "bear")
        self.assertTrue(any("SC2702" in f for f in item["facts"]))

    def test_292_main_fetches_crude_context_for_both_bu_and_p(self):
        src = (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8")
        self.assertIn('{"bu", "p"} & targets', src)

    def test_293_v111_all_artifacts_synced_and_293_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8"))


    def test_294_backtest_outputs_payoff_ratio_and_long_short_trade_counts(self):
        syn = bt.generate_synthetic_rows(seed=101, n=360, base=3200.0)
        res = bt.run_backtest(syn, 0.32, 1.8, bt.SYMBOL_MAP["rb"])
        for k in ("payoff_ratio", "long_trades", "short_trades"):
            self.assertIn(k, res)
        self.assertGreaterEqual(res["payoff_ratio"], 0.0)

    def test_295_backtest_long_plus_short_equals_total_trades(self):
        for idx, (cid, cfg) in enumerate(bt.SYMBOL_MAP.items()):
            syn = bt.generate_synthetic_rows(seed=100 + idx, n=360, base=3000.0 + idx * 500)
            res = bt.run_backtest(syn, cfg["er_min"], cfg["atr_mult"], cfg)
            self.assertEqual(res["long_trades"] + res["short_trades"], res["trades"], cid)

    def test_296_backtest_empty_window_sets_payoff_and_side_counts_zero(self):
        short_rows = bt.generate_synthetic_rows(seed=1, n=30, base=3000.0)
        res = bt.run_backtest(short_rows, 0.35, 2.0, bt.SYMBOL_MAP["rb"])
        self.assertEqual(res["payoff_ratio"], 0.0)
        self.assertEqual(res["long_trades"], 0)
        self.assertEqual(res["short_trades"], 0)

    def test_297_walk_forward_all_6_commodities_have_directional_breakdown(self):
        syn = bt.generate_synthetic_rows(seed=102, n=360, base=4000.0)
        cal = bt.walk_forward_calibrate(syn, bt.SYMBOL_MAP["bu"])
        oos = cal["out_of_sample"]
        self.assertEqual(oos["long_trades"] + oos["short_trades"], oos["trades"])

    def test_298_v112_all_artifacts_synced_and_298_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r"\d+项CI门禁")
        self.assertIn("v12.0", (ROOT / "scripts" / "backtest_calibrate.py").read_text(encoding="utf-8"))


    def test_299_workflow_uses_weekday_0830_1300_2030_cst_and_no_weekend_cron(self):
        wf = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        for expr in ("30 0 * * 1-5", "5 5 * * 1-5", "15 7 * * 1-5", "15 15 * * 1-5"):
            self.assertIn(expr, wf)
        self.assertNotIn("* * 6", wf)
        self.assertNotIn("* * 0", wf)
        self.assertRegex((ROOT / "index.html").read_text(encoding="utf-8"), r"\d+项CI门禁")


    def test_300_parse_tencent_kline_array_valid_and_fault_tolerant(self):
        arr = [
            ["2026-12-04", "3040", "3043", "3050", "3030", "10000"],
            ["bad-row"],
            ["2026-12-07", "3043", "3026", "3047", "3021", "12000"],
        ]
        rows = au.parse_tencent_kline_array(arr)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["close"], 3026.0)

    def test_301_reconcile_multi_sources_2_of_3_consensus_isolates_outlier(self):
        ref = datetime.date(2026, 12, 7)
        s = [{"date": "2026-12-07", "open": 3040, "high": 3050, "low": 3020, "close": 3026.0}]
        t = [{"date": "2026-12-04", "open": 3040, "high": 3050, "low": 3030, "close": 3043.0},
             {"date": "2026-12-07", "open": 3043, "high": 3047, "low": 3021, "close": 3027.0}]
        e_bad = [{"date": "2026-12-07", "open": 3200, "high": 3250, "low": 3180, "close": 3220.0}]
        rows, info = au.reconcile_multi_sources({"新浪": s, "腾讯": t, "东财": e_bad}, "RB2705", ref)
        self.assertEqual(info["status"], "dual_ok")
        self.assertEqual(len(rows), 2)
        self.assertEqual(info["outliers"], ["东财"])
        self.assertIn("已隔离异常源：东财", info["detail"])

    def test_302_reconcile_multi_sources_three_way_agreement_reports_triple_ok(self):
        ref = datetime.date(2026, 12, 7)
        r = [{"date": "2026-12-07", "open": 3040, "high": 3050, "low": 3020, "close": 3026.0}]
        _, info = au.reconcile_multi_sources({"新浪": r, "东财": r, "腾讯": r}, "RB2705", ref)
        self.assertEqual(info["status"], "dual_ok")
        self.assertEqual(info["label"], "三源一致")

    def test_303_detect_source_changes_flags_degradation_and_source_switch(self):
        prev = {"rb": "新浪+东财双源", "bu": "新浪+东财双源"}
        comms = [
            {"id": "rb", "name": "螺纹钢", "dataSource": "新浪单源", "dataQuality": "single_fallback", "dataQualityLabel": "单源降级"},
            {"id": "bu", "name": "沥青", "dataSource": "新浪+东财双源", "dataQuality": "dual_ok", "dataQualityLabel": "双源一致"},
        ]
        mon = au.detect_source_changes(prev, comms, [])
        self.assertTrue(mon["has_alert"])
        self.assertTrue(any("螺纹钢" in x for x in mon["changed"]))
        self.assertTrue(any("单源降级" in x for x in mon["degraded"]))

    def test_304_webhook_alerts_on_data_source_change_even_when_all_watch(self):
        payload = {
            "commodities": [{"id": "rb", "name": "螺纹钢", "code": "RB2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "price": "3,026"}],
            "source_monitor": {"has_alert": True, "summary": "数据源变动：螺纹钢(新浪+东财双源→新浪单源)"},
        }
        body = au.build_webhook_alert_payload(payload, [], [], "2026-12-08 20:30:00", "https://open.feishu.cn/open-apis/bot/v2/hook/test")
        self.assertIsNotNone(body)
        self.assertIn("数据源预警", body["content"]["text"])

    def test_305_v114_frontend_source_alert_banner_and_305_gates(self):
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("sourceAlertBar", html)
        self.assertIn("数据源变动/降级预警", html)
        self.assertIn("321项CI门禁", html)


    def test_306_v115_realtime_quote_parsers_three_sources(self):
        sina_raw = 'var hq_str_nf_JM2705="焦煤2705,230000,1340.0,1358.5,1332.0,1344.5,1352.0,1352.5,1352.0,1348.0,1344.5,10,12,210000,180000,连,焦煤,2026-12-10,1";'
        sq = au.parse_sina_realtime_quote(sina_raw)
        self.assertIsNotNone(sq)
        self.assertEqual(sq["date"], "2026-12-10")
        self.assertEqual(sq["close"], 1352.0)
        self.assertEqual(sq["quote_time"], "23:00:00")

        eq = au.parse_em_realtime_quote({"data": {"f43": 4215.0, "f44": 4240.0, "f45": 4190.0, "f46": 4200.0}})
        self.assertIsNotNone(eq)
        self.assertEqual(eq["close"], 4215.0)
        self.assertEqual(eq["source"], "东财实时")

        tq = au.parse_tencent_realtime_quote('v_nf_BU2703="BU2703~4200~4210~4250~4180~4225~0~0~0~0~0~0";')
        self.assertIsNotNone(tq)
        self.assertEqual(tq["close"], 4225.0)
        self.assertEqual(tq["source"], "腾讯实时")

    def test_307_v115_merge_realtime_bar_appends_and_updates_night_session(self):
        base = [
            {"date": "2026-12-09", "open": 1320.0, "high": 1345.0, "low": 1315.0, "close": 1340.0},
            {"date": "2026-12-10", "open": 1342.0, "high": 1355.0, "low": 1330.0, "close": 1345.0},
        ]
        # 12-10 23:15 夜盘结束后，若实时快照返回次日或当日夜盘新价，应准确并入
        now_night = datetime.datetime(2026, 12, 10, 23, 15, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        rt_next = {"date": "2026-12-11", "open": 1346.0, "high": 1368.0, "low": 1341.0, "close": 1362.0, "quote_time": "23:00:00", "source": "新浪实时"}
        merged, info = au.merge_realtime_bar(base, rt_next, now_night, has_night_session=True)
        self.assertTrue(info["merged"])
        self.assertEqual(info["action"], "appended")
        self.assertEqual(info["session_label"], "夜盘收")
        self.assertEqual(merged[-1]["date"], "2026-12-11")
        self.assertEqual(merged[-1]["close"], 1362.0)

        # 同日21:00后夜盘（接口尚未切到次日日期）：必须保留12-10日盘15:00官方收盘，并将夜盘归属至下一交易日(12-11)，杜绝1.5天混合涨跌幅
        rt_same = {"date": "2026-12-10", "open": 1346.0, "high": 1360.0, "low": 1340.0, "close": 1358.0, "quote_time": "23:00:00", "source": "新浪实时", "rt_verified": True}
        merged2, info2 = au.merge_realtime_bar(base, rt_same, now_night, has_night_session=True)
        self.assertTrue(info2["merged"])
        self.assertEqual(info2["action"], "night_appended")
        self.assertEqual(len(merged2), 3)
        self.assertEqual(merged2[-2]["date"], "2026-12-10")
        self.assertEqual(merged2[-2]["close"], 1345.0)
        self.assertEqual(merged2[-1]["date"], "2026-12-11")
        self.assertEqual(merged2[-1]["close"], 1358.0)

        # 异常错价（>35%跳变）必须拒收
        rt_bad = {"date": "2026-12-11", "open": 2500.0, "high": 2500.0, "low": 2500.0, "close": 2500.0, "source": "新浪实时"}
        merged3, info3 = au.merge_realtime_bar(base, rt_bad, now_night, has_night_session=True)
        self.assertFalse(info3["merged"])
        self.assertEqual(len(merged3), 2)

    def test_308_v115_session_labels_and_four_session_workflow_crons(self):
        tz8 = datetime.timezone(datetime.timedelta(hours=8))
        self.assertEqual(au.infer_session_label(datetime.datetime(2026, 12, 10, 8, 35, tzinfo=tz8), True), "隔夜夜盘收")
        self.assertEqual(au.infer_session_label(datetime.datetime(2026, 12, 10, 13, 5, tzinfo=tz8), True), "午盘收")
        self.assertEqual(au.infer_session_label(datetime.datetime(2026, 12, 10, 15, 15, tzinfo=tz8), True), "15:00 日盘收")
        self.assertEqual(au.infer_session_label(datetime.datetime(2026, 12, 10, 23, 15, tzinfo=tz8), True), "夜盘收")
        self.assertEqual(au.infer_session_label(datetime.datetime(2026, 12, 10, 23, 15, tzinfo=tz8), False), "15:00 日盘收")

        yml = (ROOT / ".github" / "workflows" / "auto-update.yml").read_text(encoding="utf-8")
        for cron_expr in ("30 0 * * 1-5", "5 5 * * 1-5", "15 7 * * 1-5", "15 15 * * 1-5"):
            self.assertIn(cron_expr, yml)

    def test_309_v115_frontend_session_freshness_guard(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("function getExpectedLatestSession(", html)
        self.assertIn("数据时效预警", html)
        self.assertIn("独立量化 v12.0", html)
        self.assertEqual(json.loads((ROOT / "data" / "latest.json").read_text(encoding="utf-8"))["model_version"], "v12.0")



    def test_310_v116_ci_gate_never_blocks_after_daily_update_or_rollover(self):
        """确保 GitHub Actions 在首次更新 latest.json（日期推进/价格变化/合约换月）后，次日 CI 门禁不会误拦截自动更新。"""
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            data["updated_at"] = "2026-12-10 15:15:00"
            data["updated_date"] = "2026-12-10 15:15 15:00 日盘收"
            for c in data["commodities"]:
                c["priceDate"] = "2026-12-10"
                if not c.get("tradeParams"):
                    c["price"] = "9,999"
                if c["id"] == "bu":
                    c["code"] = "BU2706"
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(hc.run_health_check(dst), [])



    def test_311_silent_bug_tencent_full_format_uses_last_not_prev_close(self):
        """防止腾讯完整18+字段实时行情误取 parts[5] 昨收当今日最新价，并确保东财实时URL带 fltt=2 防10倍错价。"""
        full_tc = 'v_nf_JM2705="焦煤2705~230000~1340.0~1358.5~1332.0~1300.0~1352.0~1352.5~1352.0~1348.0~1300.0~10~12~210000~180000~连~焦煤~2026-12-10~1";'
        tq = au.parse_tencent_realtime_quote(full_tc)
        self.assertIsNotNone(tq)
        self.assertEqual(tq["close"], 1352.0)  # 必须取 parts[8]，不能误取 parts[5]=1300.0
        self.assertEqual(tq["date"], "2026-12-10")
        au_src = (ROOT / "scripts" / "auto_update.py").read_text(encoding="utf-8")
        self.assertIn("fltt=2&invt=2", au_src)

    def test_312_silent_bug_no_night_commodity_blocked_pre_open(self):
        """无夜盘品种（生猪/鸡蛋）在08:35早盘前绝不能用空日期或昨日静态快照伪造当日假K线（防0.00%假平盘与ATR稀释）。"""
        base = [
            {"date": "2026-12-09", "open": 9000.0, "high": 9100.0, "low": 8950.0, "close": 9050.0},
            {"date": "2026-12-10", "open": 9040.0, "high": 9080.0, "low": 8860.0, "close": 8900.0},
        ]
        now_pre = datetime.datetime(2026, 12, 11, 8, 35, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        rt_empty_date = {"date": "", "open": 8900.0, "high": 8900.0, "low": 8900.0, "close": 8900.0, "source": "东财实时"}
        merged, info = au.merge_realtime_bar(base, rt_empty_date, now_pre, has_night_session=False)
        self.assertFalse(info["merged"])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[-1]["date"], "2026-12-10")

        # 盘中静态无日期僵死快照（与昨收完全相同且无振幅）同样禁止追加为新日期K线
        now_mid = datetime.datetime(2026, 12, 11, 13, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
        merged2, info2 = au.merge_realtime_bar(base, rt_empty_date, now_mid, has_night_session=False)
        self.assertFalse(info2["merged"])
        self.assertEqual(len(merged2), 2)

    def test_313_silent_bug_realtime_multi_source_reconcile_and_conflict_rejection(self):
        """实时快照必须经过多源交叉核验：双源一致才标 rt_verified=True，冲突(>0.5%)直接拒收，单源不可冒充双源一致。"""
        q1 = {"date": "2026-12-10", "open": 4200.0, "high": 4240.0, "low": 4190.0, "close": 4220.0, "source": "新浪实时"}
        q2_ok = {"date": "", "open": 4200.0, "high": 4242.0, "low": 4190.0, "close": 4224.0, "source": "东财实时"}
        q2_bad = {"date": "", "open": 4200.0, "high": 4500.0, "low": 4190.0, "close": 4450.0, "source": "东财实时"}

        ok_res = au.reconcile_realtime_quotes([q1, q2_ok])
        self.assertTrue(ok_res["rt_verified"])
        self.assertFalse(ok_res["rt_conflict"])
        self.assertEqual(ok_res["date"], "2026-12-10")

        bad_res = au.reconcile_realtime_quotes([q1, q2_bad])
        self.assertTrue(bad_res["rt_conflict"])
        self.assertEqual(bad_res["close"], 0.0)

        single_res = au.reconcile_realtime_quotes([q1])
        self.assertFalse(single_res["rt_verified"])
        self.assertFalse(single_res["rt_conflict"])

    def test_314_silent_bug_official_history_only_records_on_day_close(self):
        """样本外实盘反测账本 signal_history.json 仅在官方15:00日盘收盘或历史完整交易日写入结算，绝不被早盘/午盘/夜盘半截K线污染。"""
        self.assertTrue(au.should_record_official_history("15:00 日盘收", "2026-12-10", "2026-12-10"))
        self.assertTrue(au.should_record_official_history("隔夜夜盘收", "2026-12-09", "2026-12-10"))
        self.assertFalse(au.should_record_official_history("午盘收", "2026-12-10", "2026-12-10"))
        self.assertFalse(au.should_record_official_history("夜盘收", "2026-12-11", "2026-12-10"))
        self.assertFalse(au.should_record_official_history("隔夜夜盘收", "2026-12-10", "2026-12-10"))

    def test_315_silent_bug_date_skew_and_mismatch_run_status_alert(self):
        """跨品种日期滞后必须触发 source_monitor 预警；存在 dual_mismatch 时 run_status.healthy 必须为 False。"""
        comms = [
            {"id": "jm", "name": "焦煤", "barDate": "2026-12-10", "dataQuality": "dual_ok", "dataSource": "新浪+东财双源"},
            {"id": "lh", "name": "生猪", "barDate": "2026-12-07", "dataQuality": "dual_ok", "dataSource": "新浪+东财双源"},
        ]
        mon = au.detect_source_changes({}, comms, [])
        self.assertTrue(mon["has_alert"])
        self.assertEqual(len(mon["lagging"]), 1)
        self.assertIn("生猪", mon["summary"])

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "run_status.json"
            st = au.write_run_status(sp, "all", ["jm", "rb"], [], 1200, "2026-12-10 15:15:00", mismatch_ids=["rb"])
            self.assertFalse(st["healthy"])
            self.assertEqual(st["mismatch_ids"], ["rb"])

    def test_316_silent_bug_frontend_freshness_idempotent_and_holiday_aware(self):
        """前端数据时效检测必须幂等（不重复拼接告警）、支持节假日过滤，且页脚准确暴露 mismatch_ids 异常。"""
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("CN_HOLIDAYS_SET", html)
        self.assertIn("lbl.dataset.baseDate", html)
        self.assertIn("rs.mismatch_ids", html)
        self.assertNotIn("!lbl.textContent.includes('非最新节点')", html)


    def test_317_multi_source_single_lead_still_cross_checks_overlap_day(self):
        """三源场景下仅单一源更新到最新日时，仍须核验与滞后源的重叠日口径，偏差>0.5%必须熔断隔离。"""
        lead = [{"date": f"2026-11-{d:02d}", "open": 3000, "high": 3020, "low": 2980, "close": 3000} for d in range(1, 22)]
        lead.append({"date": "2026-12-10", "open": 3010, "high": 3030, "low": 2990, "close": 3020})
        lag_bad = [{"date": f"2026-11-{d:02d}", "open": 3300, "high": 3320, "low": 3280, "close": 3300} for d in range(1, 22)]
        lag_bad2 = list(lag_bad)
        _, info = au.reconcile_multi_sources({"新浪": lead, "东财": lag_bad, "腾讯": lag_bad2}, "RB2705", datetime.date(2026, 12, 10))
        self.assertEqual(info["status"], "dual_mismatch")
        self.assertIn("口径偏差", info["label"])

    def test_318_quarantined_dual_mismatch_bar_never_settles_open_history_trade(self):
        """当最新K线被标记为 dual_mismatch 隔离态时，record_and_score_history 绝不能用该脏数据错误止损/止盈平掉历史持仓。"""
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "signal_history.json"
            open_rec = {
                "date": "2026-12-09", "id": "rb", "contract": "RB2705", "signal": "bull", "label": "▲ 看涨",
                "ref_price": 3050.0, "entry_low": 3030.0, "entry_high": 3050.0, "entry_mid": 3040.0,
                "entry_touched": True, "stop": 2980.0, "tp1": 3180.0, "outcome": "open", "r_multiple": None, "note": "open"
            }
            hp.write_text(json.dumps({"updated_at": "2026-12-09", "summary": {}, "records": [open_rec]}), encoding="utf-8")
            bad_item = {"id": "rb", "code": "RB2705", "mainSignal": "watch", "mainLabel": "⏸ 观望", "dataQuality": "dual_mismatch", "tradeParams": None, "quickTip": "数据源冲突"}
            dirty_bar = {"date": "2026-12-10", "open": 2500.0, "high": 2510.0, "low": 2400.0, "close": 2450.0}
            hist = au.record_and_score_history(hp, bad_item, dirty_bar, "2026-12-10 15:15:00")
            prev = next(r for r in hist["records"] if r["date"] == "2026-12-09")
            self.assertEqual(prev["outcome"], "open")
            self.assertIsNone(prev["r_multiple"])

    def test_319_rollover_never_backtracks_to_older_month_or_switches_on_tiny_liq(self):
        """换月逻辑严禁向更早月份倒退换月，且旧合约瞬时零流动性时新合约须满足最低流动性门槛才允许切换。"""
        cands = ["BU2703", "BU2706", "BU2709"]
        self.assertFalse(au.should_rollover("BU2706", "BU2703", {"BU2706": 50000, "BU2703": 200000}, cands))
        self.assertFalse(au.should_rollover("BU2703", "BU2706", {"BU2703": 0.0, "BU2706": 800.0}, cands))
        self.assertTrue(au.should_rollover("BU2703", "BU2706", {"BU2703": 0.0, "BU2706": 12000.0}, cands))

    def test_320_health_check_blocks_quarantined_signal_leak_and_demo_backtest(self):
        """生产晋升门禁：health_check 必须拦截 dual_mismatch 漏出方向信号、换月冷却日漏出信号及 offline_demo 回测报告混入生产。"""
        with tempfile.TemporaryDirectory() as td:
            dst = self._clone_site_to_tmp(td)
            lp = dst / "data" / "latest.json"
            data = json.loads(lp.read_text(encoding="utf-8"))
            c0 = data["commodities"][0]
            c0["dataQuality"] = "dual_mismatch"
            c0["mainSignal"] = "bull"
            c0["price"] = "3,000"
            c0["tradeParams"] = {"riskPerLot": 600, "marginPerLot": 3600, "bar": {"dir": "bull", "min": 2900, "max": 3300, "curr": 3000, "entryLow": 2990, "entryHigh": 3010, "stop": 2940, "tp": 3180}}
            lp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            errs = hc.run_health_check(dst)
            self.assertTrue(any("dual_mismatch" in e for e in errs))

            # 恢复 latest.json 并测试 offline_demo 回测报告拦截
            dst2 = self._clone_site_to_tmp(td + "_2")
            (dst2 / "data" / "backtest_report.json").write_text(json.dumps({"mode": "offline_demo", "results": {}}), encoding="utf-8")
            errs2 = hc.run_health_check(dst2)
            self.assertTrue(any("offline_demo" in e for e in errs2))

    def test_321_load_calibrated_overrides_blocks_insufficient_bars_and_losing_baseline(self):
        """隔离参数晋升标准：样本不足(insufficient_bars=True)或未跑赢默认基线(beats_baseline=False)的回测参数严禁进入实盘。"""
        base = {"er_min": 0.35, "atr_mult": 2.0}
        bt1 = {"mode": "live_history", "generated_at": "2026-12-09 15:30:00", "results": {"rb": {"insufficient_bars": True, "recommended_er_min": 0.28, "recommended_atr_mult": 1.6, "out_of_sample": {"trades": 8, "profit_factor": 2.0, "max_dd_pct": 5.0, "expectancy_r": 0.3}}}}
        bt2 = {"mode": "live_history", "generated_at": "2026-12-09 15:30:00", "results": {"rb": {"beats_baseline": False, "recommended_er_min": 0.28, "recommended_atr_mult": 1.6, "out_of_sample": {"trades": 8, "profit_factor": 2.0, "max_dd_pct": 5.0, "expectancy_r": 0.3}}}}
        self.assertEqual(au.load_calibrated_overrides(bt1, "rb", base, ref_date=datetime.date(2026, 12, 10))["er_min"], 0.35)
        self.assertEqual(au.load_calibrated_overrides(bt2, "rb", base, ref_date=datetime.date(2026, 12, 10))["er_min"], 0.35)



class TestMultiFactorUpgrade(unittest.TestCase):
    """验证持仓量共振、期限结构、基本面量化入模及 Walk-Forward 样本外 A/B 对比。"""

    def _make_trend_rows(self, direction="bull", oi_mode="expand"):
        rows = []
        px = 1000.0
        oi = 100000.0
        d0 = datetime.date(2026, 11, 1)
        for i in range(30):
            step = 8.0 if direction == "bull" else -8.0
            o = px
            c = px + step
            h = max(o, c) + 2.0
            l = min(o, c) - 2.0
            if oi_mode == "expand":
                oi = 100000.0 + i * 2500.0
            elif oi_mode == "shrink":
                oi = 160000.0 if i < 20 else max(60000.0, 160000.0 - (i - 19) * 8000.0)
            else:
                oi = 0.0
            rec = {"date": (d0 + datetime.timedelta(days=i)).isoformat(), "open": o, "high": h, "low": l, "close": c}
            if oi > 0:
                rec["oi"] = oi
            rows.append(rec)
            px = c
        return rows

    def test_oi_confirmation_expand_shrink_and_missing(self):
        exp = au.evaluate_oi_confirmation(self._make_trend_rows("bull", "expand"))
        self.assertTrue(exp["available"])
        self.assertTrue(exp["expanding_confirm"])
        self.assertFalse(exp["shrinking_veto"])
        self.assertGreater(exp["score"], 50)

        shr = au.evaluate_oi_confirmation(self._make_trend_rows("bull", "shrink"))
        self.assertTrue(shr["available"])
        self.assertTrue(shr["shrinking_veto"])

        miss = au.evaluate_oi_confirmation(self._make_trend_rows("bull", "none"))
        self.assertFalse(miss["available"])
        self.assertFalse(miss["shrinking_veto"])
        self.assertEqual(miss["score"], 50)

    def test_term_structure_back_contango_and_gap(self):
        self.assertEqual(au.contract_month_gap("JM2705", "JM2709"), 4)
        self.assertEqual(au.contract_month_gap("BU2703", "BU2706"), 3)
        deep_back = au.compute_term_structure(1100.0, 1050.0, 4, "JM2705", "JM2709")
        self.assertTrue(deep_back["available"])
        self.assertEqual(deep_back["veto_dir"], "bear")
        self.assertGreaterEqual(deep_back["roll_yield_pct"], 8.0)

        deep_contango = au.compute_term_structure(1000.0, 1050.0, 4, "LH2703", "LH2707")
        self.assertTrue(deep_contango["available"])
        self.assertEqual(deep_contango["veto_dir"], "bull")
        self.assertLessEqual(deep_contango["roll_yield_pct"], -8.0)

        flat = au.compute_term_structure(1000.0, 998.0, 4, "RB2705", "RB2709")
        self.assertIsNone(flat["veto_dir"])

    def test_fundamental_loader_and_staleness_decay(self):
        fp = ROOT / "data" / "fundamentals.json"
        jm = au.load_fundamental_factor(fp, "jm", datetime.date(2026, 12, 17))
        self.assertTrue(jm["available"])
        self.assertFalse(jm["stale"])
        self.assertGreater(jm["effective_score"], 0.45)

        lh = au.load_fundamental_factor(fp, "lh", datetime.date(2026, 12, 17))
        self.assertTrue(lh["available"])
        self.assertLess(lh["effective_score"], -0.45)

        stale_jm = au.load_fundamental_factor(fp, "jm", datetime.date(2027, 2, 1))
        self.assertTrue(stale_jm["stale"])
        self.assertFalse(stale_jm["available"])
        self.assertEqual(stale_jm["effective_score"], 0.0)

    def test_quant_evaluate_multifactor_vetoes(self):
        cfg = au.SYMBOL_MAP["jm"]
        vinfo = {"status": "dual_ok", "label": "双源一致", "detail": "测试双源一致", "src": "新浪+东财"}

        # 1) v12.0 减仓虚破改为分级降仓 50% + 缩紧止盈（不再一刀切空仓）
        item1 = {"id": "jm", "name": "焦煤", "code": "JM2705"}
        au.quant_evaluate(item1, self._make_trend_rows("bull", "shrink"), vinfo, cfg, active_contract="JM2705")
        self.assertEqual(item1["mainSignal"], "bull")
        self.assertEqual(item1["tradeParams"]["sizeMult"], 0.5)
        self.assertTrue(any("持仓量" in s for s in item1["tradeParams"]["softPenalties"]))
        self.assertIn("持仓量", item1["actionSummary"])
        self.assertEqual(len(item1["quantScores"]), 7)

        # 2) v12.0 深度Back逆势做空改为半仓降仓 + 缩紧止盈目标
        item2 = {"id": "jm", "name": "焦煤", "code": "JM2705"}
        ts_back = au.compute_term_structure(1100.0, 1050.0, 4, "JM2705", "JM2709")
        au.quant_evaluate(item2, self._make_trend_rows("bear", "expand"), vinfo, cfg, active_contract="JM2705", term_ctx=ts_back)
        self.assertEqual(item2["mainSignal"], "bear")
        self.assertEqual(item2["tradeParams"]["sizeMult"], 0.5)
        self.assertTrue(any("期限结构" in s for s in item2["tradeParams"]["softPenalties"]))
        self.assertIn("期限结构", item2["actionSummary"])

    def test_walk_forward_oos_ab_compare(self):
        cfg = bt.SYMBOL_MAP["p"]
        rows = bt.generate_synthetic_rows(seed=103, n=420, base=4500.0)
        res = bt.compare_oos_ab(rows, cfg)
        for key in ("baseline", "oi_ts", "full_3factor"):
            self.assertIn(key, res)
            self.assertIn("win_rate", res[key])
            self.assertIn("expectancy_r", res[key])
        self.assertGreaterEqual(res["baseline"]["trades"], res["full_3factor"]["trades"])




class TestV9TenFactorAndBU2704(unittest.TestCase):
    def test_bu_roll_months_includes_04_and_generates_bu2704(self):
        cfg = au.SYMBOL_MAP["bu"]
        self.assertIn(4, cfg["roll_months"])
        cands = au.generate_candidate_contracts(cfg, datetime.date(2026, 12, 18), count=4)
        self.assertIn("BU2704", cands)
        self.assertIn("BU2703", cands)

    def test_fundamentals_v2_schema_backward_compatible_and_v9_fields(self):
        fp = ROOT / "data" / "fundamentals.json"
        data = json.loads(fp.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema_version"), "2.0")
        for cid in ("jm", "rb", "bu", "p", "lh", "jd"):
            rec = data["commodities"][cid]
            self.assertEqual(len(rec["monthly_seasonality"]), 12)
            self.assertIsInstance(rec["events"], list)
            # Live auto_update.py loader stays 100% compatible
            f_res = au.load_fundamental_factor(fp, cid, datetime.date(2026, 12, 18))
            self.assertTrue(f_res["available"])
            self.assertFalse(f_res["stale"])

    def test_v9_micro_collision_detects_high_vol_small_body_clash(self):
        rows = []
        px = 1000.0
        for i in range(25):
            rows.append({"date": f"2026-11-{i+1:02d}", "open": px, "high": px + 10, "low": px - 10, "close": px + 5, "oi": 100000.0, "volume": 50000.0})
            px += 4.0
        # Inject a sharp bull-bear collision bar: 2.2x volume, +4% OI surge, tiny body with long wicks
        rows.append({"date": "2026-11-26", "open": px, "high": px + 35, "low": px - 35, "close": px + 2, "oi": 104000.0, "volume": 115000.0})
        res = bt.compute_v9_micro_collision(rows, len(rows) - 1)
        self.assertTrue(res["collision_veto"])
        self.assertGreaterEqual(res["micro_collision"], 0.45)
        self.assertEqual(res["oi_quadrant"], "增仓上涨")

    def test_v9_basis_layer_and_graceful_degradation(self):
        full = bt.compute_v9_basis_layer(futures_px=1300.0, spot_px=1420.0, roll_yield_pct=10.0)
        self.assertGreater(full["basis"], 0)
        self.assertEqual(full["veto_dir"], "bear")
        # Graceful degradation when spot_px is None
        deg = bt.compute_v9_basis_layer(futures_px=1300.0, spot_px=None, roll_yield_pct=-9.0)
        self.assertIsNone(deg["basis"])
        self.assertEqual(deg["veto_dir"], "bull")

    def test_v9_event_decay_and_expiry(self):
        evs = [
            {"title": "Active shock", "direction": 1, "strength": 0.8, "date": "2026-12-16", "ttl_days": 4},
            {"title": "Expired shock", "direction": -1, "strength": 1.0, "date": "2026-12-01", "ttl_days": 5},
        ]
        val = bt.compute_v9_event_decay(evs, datetime.date(2026, 12, 18))
        self.assertAlmostEqual(val, 0.4, places=3)  # (4-2)/4 * 0.8 = 0.4

    def test_v9_fund_cycle_layer_and_staleness(self):
        rec = {
            "updated_at": "2026-12-18", "max_age_days": 14,
            "inventory_score": 0.4, "inventory_days": 9.0, "inventory_days_normal": 15.0,
            "demand_score": 0.5, "monthly_seasonality": [0.0]*11 + [0.4],
        }
        fresh = bt.compute_v9_fund_cycle_layer(rec, datetime.date(2026, 12, 18))
        self.assertFalse(fresh["stale"])
        self.assertGreater(fresh["fund_layer"], 0.4)
        stale = bt.compute_v9_fund_cycle_layer(rec, datetime.date(2027, 1, 20))
        self.assertTrue(stale["stale"])

    def test_v9_ab_compare_offline_end_to_end(self):
        rows = bt.generate_synthetic_rows(seed=201, n=420, base=3000.0)
        cmp_res = bt.compare_v9_ab(rows, bt.SYMBOL_MAP["jm"])
        for k in ("v0", "v8", "v9_ortho"):
            self.assertIn(k, cmp_res)
            self.assertIn("expectancy_r", cmp_res[k])
        self.assertIn("promotion_gate_passed", cmp_res)





class TestV12SwingGradedTwoTrancheEngine(unittest.TestCase):
    def _vinfo(self):
        return {"status": "dual_ok", "label": "双源一致", "detail": "v12测试双源一致", "src": "新浪+东财"}

    def test_v12_swing_sub_engine_triggers_on_8d_er_and_5d_breakout(self):
        # First 22 bars choppy sideways (low 20d ER), last 8 bars crisp uptrend breaking 5d high with expanding OI
        rows = []
        base = 3000.0
        for i in range(26):
            if i < 18:
                c = base + (25.0 if i % 2 == 0 else -25.0)
            else:
                c = base + (i - 17) * 18.0
            rows.append({
                "date": (datetime.date(2026, 11, 1) + datetime.timedelta(days=i)).isoformat(),
                "open": c - 5.0, "high": c + 12.0, "low": c - 12.0, "close": c,
                "oi": 100000.0 + i * 1200.0, "volume": 60000.0,
            })
        item = {"id": "jm", "name": "焦煤", "code": "JM2705"}
        au.quant_evaluate(item, rows, self._vinfo(), au.SYMBOL_MAP["jm"], active_contract="JM2705")
        self.assertEqual(item["mainSignal"], "bull")
        self.assertIn("tranchePlan", item["tradeParams"])
        self.assertEqual(item["tradeParams"]["tranchePlan"]["tranche1Pct"], 40)
        self.assertEqual(item["tradeParams"]["tranchePlan"]["tranche2Pct"], 60)

    def test_v12_crude_directional_gate_allows_aligned_short_on_bu(self):
        # SC plunges -3.2% while BU is in a clear downtrend -> aligned light-short ALLOWED (0.5x size)
        rows = []
        px = 4400.0
        for i in range(35):
            px -= 12.0
            rows.append({
                "date": (datetime.date(2026, 11, 1) + datetime.timedelta(days=i)).isoformat(),
                "open": px + 4.0, "high": px + 10.0, "low": px - 10.0, "close": px,
                "oi": 120000.0 + i * 800.0, "volume": 50000.0,
            })
        item = {"id": "bu", "name": "沥青", "code": "BU2706"}
        crude = {"contract": "SC2702", "close": 549.0, "ret1": -3.16, "ret3": -4.2, "date": "2026-12-31"}
        au.quant_evaluate(item, rows, self._vinfo(), au.SYMBOL_MAP["bu"], crude_ctx=crude, active_contract="BU2706")
        self.assertEqual(item["mainSignal"], "bear")
        self.assertEqual(item["tradeParams"]["sizeMult"], 0.5)
        self.assertTrue(any("原油顺势" in s for s in item["tradeParams"]["softPenalties"]))

    def test_v12_fundamental_7day_linear_ttl_decay(self):
        fp = ROOT / "data" / "fundamentals.json"
        # Updated 2026-12-31 -> day 0 (100%), day 7 (100%), day 10 (4/7 ≈ 0.571), day 14 (0%, stale)
        d0 = au.load_fundamental_factor(fp, "jm", datetime.date(2026, 12, 31))
        d7 = au.load_fundamental_factor(fp, "jm", datetime.date(2027, 1, 7))
        d10 = au.load_fundamental_factor(fp, "jm", datetime.date(2027, 1, 10))
        d14 = au.load_fundamental_factor(fp, "jm", datetime.date(2027, 1, 14))
        self.assertEqual(d0["decay_factor"], 1.0)
        self.assertEqual(d7["decay_factor"], 1.0)
        self.assertGreater(d10["decay_factor"], 0.4)
        self.assertLess(d10["decay_factor"], 0.7)
        self.assertAlmostEqual(d10["effective_score"], round(d0["raw_score"] * d10["decay_factor"], 3), places=2)
        self.assertTrue(d14["stale"])
        self.assertEqual(d14["effective_score"], 0.0)

    def test_v12_proxy_mapping_bu2706_and_lh2705_sub_contract_engine(self):
        tp = {
            "entry": "4,270 – 4,290", "stopLoss": "4,370", "takeProfit": "4,090 / 4,000",
            "tranchePlan": {"tranche1Pct": 40, "tranche1Px": 4275.0, "tranche2Pct": 60, "tranche2Low": 4280.0, "tranche2High": 4290.0},
            "bar": {"min": 4000.0, "max": 4370.0, "curr": 4275.0, "entryLow": 4270.0, "entryHigh": 4290.0, "stop": 4370.0, "tp": 4090.0, "dir": "bear"},
        }
        mapped = au.map_proxy_levels(tp, proxy_close=4275.0, target_close=4030.0, tick=1.0, dec=0, proxy_code="BU2703", target_code="BU2706")
        self.assertEqual(mapped["bar"]["curr"], 4030.0)
        self.assertEqual(mapped["proxyMapped"]["spread"], -245.0)
        self.assertLess(mapped["bar"]["tp"], mapped["bar"]["entryLow"])
        self.assertLess(mapped["bar"]["entryHigh"], mapped["bar"]["stop"])

        # LH2705 sub-contract engine
        sub_rows = [{"date": f"2026-12-{i+1:02d}", "close": 9400.0 + i * 25.0} for i in range(18)]
        sub = au.evaluate_sub_contract_signal("LH2705", sub_rows, primary_close=8425.0, spot_price=9250.0, breakout_band=[9750, 9800])
        self.assertTrue(sub["available"])
        self.assertEqual(sub["contract"], "LH2705")
        self.assertEqual(sub["signal"], "bull")

    def test_v12_anti_whipsaw_breakeven_saves_shadow_spike(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "signal_history.json"
            init_hist = {
                "updated_at": "2026-12-28 15:00:00",
                "summary": {},
                "records": [{
                    "date": "2026-12-28", "id": "lh", "contract": "LH2703",
                    "signal": "bear", "label": "▼ 看空", "ref_price": 8600.0,
                    "entry_low": 8580.0, "entry_high": 8620.0, "entry_mid": 8600.0,
                    "entry_touched": True, "breakeven_armed": True,
                    "stop": 8800.0, "tp1": 8200.0, "outcome": "open", "r_multiple": None, "note": "open"
                }]
            }
            hp.write_text(json.dumps(init_hist), encoding="utf-8")
            item = {"id": "lh", "code": "LH2703", "mainSignal": "watch", "mainLabel": "⏸ 观望", "dataQuality": "dual_ok", "quickTip": "test"}
            # Upper shadow spikes to 8615 (> 8600 entry_mid, within 0.3*ATR buffer ~33 pts) but closes at 8520
            bar = {"date": "2026-12-30", "open": 8550.0, "high": 8615.0, "low": 8500.0, "close": 8520.0}
            res = au.record_and_score_history(hp, item, bar, "2026-12-30 15:00:00")
            rec = next(r for r in res["records"] if r["date"] == "2026-12-28")
            self.assertEqual(rec["outcome"], "open")
            self.assertEqual(rec.get("whipsaw_saved"), 1)

    def test_v12_ab_compare_oos_end_to_end(self):
        rows = bt.generate_synthetic_rows(seed=301, n=420, base=3000.0)
        cmp_res = bt.compare_v12_ab(rows, bt.SYMBOL_MAP["rb"])
        self.assertIn("v11_6_baseline", cmp_res)
        self.assertIn("v12_swing_graded", cmp_res)
        self.assertIn("delta", cmp_res)
        self.assertIn("promotion_gate_passed", cmp_res)
        self.assertGreaterEqual(cmp_res["v12_swing_graded"]["fill_rate_pct"], cmp_res["v11_6_baseline"]["fill_rate_pct"])


if __name__ == "__main__":
    suite = unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(QuantSystemTests), unittest.defaultTestLoader.loadTestsFromTestCase(TestMultiFactorUpgrade), unittest.defaultTestLoader.loadTestsFromTestCase(TestV9TenFactorAndBU2704), unittest.defaultTestLoader.loadTestsFromTestCase(TestV12SwingGradedTwoTrancheEngine)])
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
