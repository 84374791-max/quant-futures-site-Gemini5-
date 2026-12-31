"""One-time LC2705 registration using actual completed daily bars, never copied prices."""
import datetime
import json
import re
from pathlib import Path
import auto_update as au

ROOT = Path(__file__).resolve().parent.parent


def main():
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    cfg = au.SYMBOL_MAP["lc"]
    # Seed only completed daily bars; today's intraday observation is not a close.
    rows = au._fetch_sina("LC2705")
    rows = [r for r in rows if r["date"] < now.date().isoformat()]
    if len(rows) < 21:
        raise RuntimeError("LC2705 completed daily history is insufficient")
    item = {
        "id": "lc", "name": "碳酸锂", "code": "LC2705", "exchange": "GFEX",
        "group": "新能源材料", "schedule": "08:45 早班",
        "dataSession": "15:00 日盘收（无夜盘）", "barDate": rows[-1]["date"],
        "eventAlert": None,
    }
    au.quant_evaluate(item, rows, {
        "status": "single_fallback", "label": "单源待复核", "src": "新浪LC2705",
        "detail": "初始化采用新浪LC2705已完成日K；等待下一次自动抓取的同合约多源校验",
    }, cfg)
    latest_path = ROOT / "data/latest.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    latest["commodities"] = [c for c in latest["commodities"] if c["id"] != "lc"] + [item]
    latest["portfolio_risk"] = au.compute_portfolio_risk(latest["commodities"])
    latest["source_monitor"] = au.detect_source_changes({}, latest["commodities"], [])
    au.safe_write_json(latest_path, latest)
    fund_path = ROOT / "data/fundamentals.json"
    fund = json.loads(fund_path.read_text(encoding="utf-8"))
    fund["commodities"]["lc"] = {
        "name": "碳酸锂", "available": False, "updated_at": "", "max_age_days": 7,
        "inventory_score": 0.0, "supply_policy_score": 0.0, "demand_margin_score": 0.0,
        "spot_price": None, "spot_unit": "元/吨（含税电池级，同日口径）",
        "spot_source_note": "未接入已核验同日现货，不计算伪基差",
        "inventory_days": None, "inventory_days_normal": None,
        "demand_score": 0.0, "cycle_phase": "待核验", "cycle_score": 0.0,
        "monthly_seasonality": [0.0] * 12, "events": [],
        "summary": "待核验：电池级现货、分环节库存/仓单、冶炼产量、正极排产、动力与储能需求。零分表示未评分，并非供需中性；未填假价格、未编造季节性。",
    }
    au.safe_write_json(fund_path, fund)
    # The recorder rebuilds zero-initialized per-symbol statistics, without fake old trades.
    hist_path = ROOT / "data/signal_history.json"
    au.record_and_score_history(hist_path, item, rows[-1], now.isoformat())
    html_path = ROOT / "index.html"
    html = html_path.read_text(encoding="utf-8")
    # Only extend the fallback; preserve existing user-authored entries.
    match = re.search(r"const COMMODITIES = (\[.*?\]);\n", html, re.S)
    fallback = json.loads(match.group(1))
    fallback = [c for c in fallback if c["id"] != "lc"] + [item]
    html = html[:match.start(1)] + json.dumps(fallback, ensure_ascii=False, indent=2) + html[match.end(1):]
    history = json.loads(hist_path.read_text(encoding="utf-8"))
    html = re.sub(r"let SIGNAL_HISTORY = (\{.*?\});", lambda m: "let SIGNAL_HISTORY = " + json.dumps(history, ensure_ascii=False) + ";", html)
    html_path.write_text(html, encoding="utf-8")
    print("Registered LC2705 with completed bars through", rows[-1]["date"])


if __name__ == "__main__":
    main()
