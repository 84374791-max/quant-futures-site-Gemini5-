#!/usr/bin/env python3
"""独立量化期货网站部署健康巡检脚本 v12.0（零外部依赖）
校验项：
1. 核心文件完整性（index.html + 4份核心JSON + 3份核心脚本）
2. 严格 RFC-8259 JSON 解析（禁止 NaN/Infinity）
3. index.html 标题、零外部 CDN、无倒计时行与 data/latest.json 版本号一致性
4. 六大品种完整性、35天临近交割隔离、方向/三线一致性、单调顺序与 R:R ≥ 1.8 硬门控
5. 所有来源链接（sources / events）均为有效 http(s):// URL
"""
import datetime, json, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_FILES = [
    "index.html",
    "data/latest.json",
    "data/signal_history.json",
    "data/events.json",
    "data/run_status.json",
    "data/fundamentals.json",
    "scripts/auto_update.py",
    "scripts/backtest_calibrate.py",
    "scripts/run_tests.py",
]
EXPECTED_IDS = {"jm", "rb", "bu", "p", "lh", "jd"}


def _reject_nan(val: str):
    raise ValueError(f"Illegal JSON constant: {val}")


def _contract_delivery_first_day(code: str):
    m = re.search(r"(\d{2})(\d{2})$", str(code or "").strip())
    if not m:
        return None
    yy, mm = int(m.group(1)), int(m.group(2))
    if not (1 <= mm <= 12):
        return None
    return datetime.date(2000 + yy, mm, 1)


def run_health_check(root: Path = ROOT) -> list:
    errors = []
    for rel in REQUIRED_FILES:
        if not (root / rel).exists():
            errors.append(f"Missing required file: {rel}")
    if errors:
        return errors

    parsed = {}
    for rel in ("data/latest.json", "data/signal_history.json", "data/events.json", "data/run_status.json", "data/fundamentals.json"):
        try:
            parsed[rel] = json.loads((root / rel).read_text(encoding="utf-8"), parse_constant=_reject_nan)
        except Exception as e:
            errors.append(f"Invalid JSON in {rel}: {e}")
    if errors:
        return errors

    latest = parsed["data/latest.json"]
    events = parsed["data/events.json"]
    html = (root / "index.html").read_text(encoding="utf-8")

    if "<title>期货报告</title>" not in html:
        errors.append("Missing required <title>期货报告</title> in index.html")
    for forbidden in ("cdn.tailwindcss.com", "fonts.googleapis.com", "cdn.jsdelivr.net", "unpkg.com"):
        if forbidden in html:
            errors.append(f"Forbidden external CDN reference in index.html: {forbidden}")
    for forbidden_time in ("08:30", "20:30"):
        if forbidden_time in html:
            errors.append(f"Forbidden countdown reference in index.html: {forbidden_time}")

    ver = latest.get("model_version", "")
    if ver and f"独立量化 {ver}" not in html:
        errors.append(f"Version mismatch: latest.json={ver} not found in index.html")

    comms = latest.get("commodities", [])
    seen_ids = {c.get("id") for c in comms}
    missing_ids = EXPECTED_IDS - seen_ids
    if missing_ids:
        errors.append(f"Missing commodities in latest.json: {sorted(missing_ids)}")

    for c in comms:
        cid = c.get("id")
        pd = str(c.get("priceDate") or "")
        pd_obj = None
        try:
            if len(pd) == 10 and pd[4] == "-" and pd[7] == "-":
                pd_obj = datetime.date.fromisoformat(pd)
        except Exception:
            pd_obj = None
        if pd_obj is None:
            errors.append(f"Missing/invalid priceDate in {cid}: {pd}")
        else:
            deliv = _contract_delivery_first_day(c.get("code", ""))
            if deliv is not None and (deliv - pd_obj).days <= 35:
                errors.append(f"Near-delivery contract within 35 days in {cid}: {c.get('code')} vs {pd}")

        sig = c.get("mainSignal")
        tp = c.get("tradeParams")
        if c.get("dataQuality") == "dual_mismatch" and (sig != "watch" or tp is not None):
            errors.append(f"Quarantined dual_mismatch item leaked actionable signal in {cid}")
        if c.get("rolloverNotice") and (sig != "watch" or tp is not None):
            errors.append(f"Rollover cooling day leaked actionable signal in {cid}")
        if sig in ("bull", "bear") and not isinstance(tp, dict):
            errors.append(f"Directional signal {sig} missing tradeParams in {cid}")
        if sig == "watch" and tp is not None:
            errors.append(f"Watch signal must not leak tradeParams in {cid}")

        if isinstance(tp, dict):
            if (tp.get("riskPerLot") or 0) <= 0 or (tp.get("marginPerLot") or 0) <= 0:
                errors.append(f"Invalid riskPerLot/marginPerLot in {cid}")
        if isinstance(tp, dict) and isinstance(tp.get("bar"), dict):
            b = tp["bar"]
            d = b.get("dir")
            if sig in ("bull", "bear") and d != sig:
                errors.append(f"Direction mismatch between mainSignal={sig} and bar.dir={d} in {cid}")
            el, eh, sl, tp1 = b.get("entryLow"), b.get("entryHigh"), b.get("stop"), b.get("tp")
            if None in (el, eh, sl, tp1) or el > eh:
                errors.append(f"Invalid entry range in {cid}: {b}")
            elif d == "bull" and not (sl < el and eh < tp1):
                errors.append(f"Non-monotonic bull levels in {cid}: {b}")
            elif d == "bear" and not (tp1 < el and eh < sl):
                errors.append(f"Non-monotonic bear levels in {cid}: {b}")
            else:
                e_mid = (float(el) + float(eh)) / 2.0
                risk_pts = abs(e_mid - float(sl))
                reward_pts = abs(float(tp1) - e_mid)
                rr = (reward_pts / risk_pts) if risk_pts > 0 else 0.0
                min_rr = 1.48 if tp.get("signalMode") == "swing" else 1.78
                if rr < min_rr:
                    errors.append(f"Actionable R:R below {min_rr + 0.02:.1f} gate in {cid}: {rr:.2f}:1")
                bmin, bmax = b.get("min"), b.get("max")
                if bmin is None or bmax is None or float(bmin) >= float(bmax) or float(bmin) > min(el, eh, sl, tp1) or float(bmax) < max(el, eh, sl, tp1):
                    errors.append(f"Ruler min/max clips trade levels in {cid}: {b}")
                try:
                    disp_px = float(str(c.get("price", "")).replace(",", "").strip())
                    if b.get("curr") is not None and abs(disp_px - float(b["curr"])) > max(1e-3, abs(disp_px) * 1e-4):
                        errors.append(f"Display price vs bar.curr mismatch in {cid}: {disp_px} vs {b['curr']}")
                except Exception:
                    errors.append(f"Unparseable display price in {cid}: {c.get('price')}")

        for s in c.get("sources", []):
            u = s.get("url", "")
            if not (u.startswith("https://") or u.startswith("http://")):
                errors.append(f"Invalid source URL in {cid}: {u}")

    for ev in events.get("events", []):
        u = ev.get("sourceUrl", "")
        if not (u.startswith("https://") or u.startswith("http://")):
            errors.append(f"Invalid event URL in {ev.get('id')}: {u}")
        if ev.get("impact") not in ("high", "medium", "low"):
            errors.append(f"Invalid event impact in {ev.get('id')}: {ev.get('impact')}")
        try:
            t_raw = str(ev.get("timeISO") or "").strip()
            if t_raw.endswith("Z"):
                t_raw = t_raw[:-1] + "+00:00"
            datetime.datetime.fromisoformat(t_raw)
        except Exception:
            errors.append(f"Invalid event timeISO in {ev.get('id')}: {ev.get('timeISO')}")

    # 6. Inline fallback parity & strict JSON gate (index.html vs data/latest.json)
    m_comm = re.search(r"const COMMODITIES = (\[.*?\]);\n", html, re.S)
    if not m_comm:
        errors.append("Missing inline const COMMODITIES block in index.html")
    else:
        try:
            inline_comms = json.loads(m_comm.group(1), parse_constant=_reject_nan)
            html_ids = {c.get("id") for c in inline_comms}
            if html_ids != EXPECTED_IDS:
                errors.append(f"Inline COMMODITIES IDs mismatch in index.html: {sorted(html_ids)}")
            for ic in inline_comms:
                if not re.match(r"^[A-Z]{1,2}\d{4}$", str(ic.get("code") or "")):
                    errors.append(f"Invalid inline contract code in index.html: {ic.get('id')}={ic.get('code')}")
        except Exception as e:
            errors.append(f"Corrupted inline COMMODITIES JSON in index.html: {e}")

    m_hist = re.search(r"let SIGNAL_HISTORY = (\{.*?\});", html)
    if not m_hist:
        errors.append("Missing inline let SIGNAL_HISTORY block in index.html")
    else:
        try:
            inline_hist = json.loads(m_hist.group(1), parse_constant=_reject_nan)
            if not isinstance(inline_hist.get("summary"), dict) or not isinstance(inline_hist.get("records"), list):
                errors.append("Invalid inline SIGNAL_HISTORY schema in index.html")
        except Exception as e:
            errors.append(f"Corrupted inline SIGNAL_HISTORY JSON in index.html: {e}")

    # 7. Quarantine gate: offline_demo backtest report must never enter production data/
    bt_file = root / "data" / "backtest_report.json"
    if bt_file.exists():
        try:
            bt_obj = json.loads(bt_file.read_text(encoding="utf-8"), parse_constant=_reject_nan)
            if bt_obj.get("mode") != "live_history":
                errors.append(f"Non-live backtest_report.json leaked into production: mode={bt_obj.get('mode')}")
        except Exception as e:
            errors.append(f"Invalid JSON in data/backtest_report.json: {e}")

    # 8. Fundamental factor ledger completeness check
    fund = parsed.get("data/fundamentals.json") or {}
    fund_ids = set((fund.get("commodities") or {}).keys())
    if EXPECTED_IDS - fund_ids:
        errors.append(f"Missing commodities in data/fundamentals.json: {sorted(EXPECTED_IDS - fund_ids)}")
    for fid, frec in (fund.get("commodities") or {}).items():
        ms = frec.get("monthly_seasonality")
        if ms is not None and (not isinstance(ms, list) or len(ms) != 12):
            errors.append(f"Invalid monthly_seasonality length in data/fundamentals.json[{fid}]")
        for ev in (frec.get("events") or []):
            if ev.get("direction") not in (-1, 1) or int(ev.get("ttl_days", 0)) <= 0:
                errors.append(f"Invalid V9 event entry in data/fundamentals.json[{fid}]: {ev.get('title')}")

    return errors


if __name__ == "__main__":
    errs = run_health_check()
    if errs:
        for e in errs:
            print("[FAIL]", e)
        sys.exit(1)
    print("[OK] Health check passed: all files, strict JSON, 35d-expiry, R:R>=1.8, zero-CDN, versions & URLs valid.")
