#!/usr/bin/env python3
"""独立数理量化回测与分品种 ER/ATR 参数校准引擎 v11.6
核心防作弊设计：
1. 严禁前视偏差：t 日收盘出信号，t+1 日开盘价叠加滑点与手续费成交。
2. 70% 样本内网格校准 + 30% 样本外前瞻检验（Walk-Forward），防止参数过拟合。
3. 零外部依赖（纯 Python 标准库），支持 GitHub Actions 自动拉取 500 日线或本地 --offline-demo 压力测试。
"""
import argparse, datetime, json, math, random, re, ssl, urllib.request
from pathlib import Path

SYMBOL_MAP = {
    "jm": {"name": "焦煤", "contract": "JM2705", "sina": "JM0", "em": "114.jm2705", "mult": 60, "tick": 0.5, "fee_rt": 18.0, "er_min": 0.35, "atr_mult": 2.0},
    "rb": {"name": "螺纹钢", "contract": "RB2705", "sina": "RB0", "em": "113.rb2705", "mult": 10, "tick": 1.0, "fee_rt": 6.0,  "er_min": 0.35, "atr_mult": 2.0},
    "bu": {"name": "沥青", "contract": "BU2706", "sina": "BU0", "em": "113.bu2706", "mult": 10, "tick": 1.0, "fee_rt": 8.0,  "er_min": 0.35, "atr_mult": 2.0},
    "p":  {"name": "棕榈油", "contract": "P2705",  "sina": "P0",  "em": "114.p2705",  "mult": 10, "tick": 2.0, "fee_rt": 6.0,  "er_min": 0.35, "atr_mult": 2.2},
    "lh": {"name": "生猪", "contract": "LH2703", "sina": "LH0", "em": "114.lh2703", "mult": 16, "tick": 5.0, "fee_rt": 35.0, "er_min": 0.32, "atr_mult": 1.8},
    "jd": {"name": "鸡蛋", "contract": "JD2706", "sina": "JD0", "em": "114.jd2706", "mult": 10, "tick": 1.0, "fee_rt": 10.0, "er_min": 0.32, "atr_mult": 1.8},
}
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}
MIN_WALKFORWARD_BARS = 150



def safe_write_json(target_path: Path, payload: dict):
    """严格 RFC-8259 原子写入，禁止 NaN/Infinity 破坏前端解析。"""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    tmp_path.replace(target_path)



def filter_spike_outliers(rows: list, max_jump_ratio: float = 0.35, max_intraday_ratio: float = 1.45) -> list:
    """回测清洗前先剔除小数点错位/极端错价脏K线，避免误触发巴拿马向后复权污染整段历史。"""
    if not rows:
        return []
    cleaned = []
    for r in rows:
        if r["low"] <= 0 or (r["high"] / r["low"]) > max_intraday_ratio:
            continue
        if cleaned:
            prev_c = cleaned[-1]["close"]
            if prev_c > 0 and abs(r["close"] - prev_c) / prev_c > max_jump_ratio:
                continue
        cleaned.append(r)
    return cleaned


def sanitize_rows(rows: list) -> list:
    """回测前清洗历史K线：剔除零价/负价/高低倒挂及极端错价孤立点，按日期去重并严格升序。"""
    by_date = {}
    for r in (rows or []):
        try:
            d = str(r["date"])[:10]
            o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
            if d and o > 0 and h > 0 and l > 0 and c > 0 and h >= max(o, c) and l <= min(o, c):
                rec = {"date": d, "open": o, "high": h, "low": l, "close": c}
                if r.get("oi") is not None and float(r["oi"]) > 0:
                    rec["oi"] = float(r["oi"])
                if r.get("volume") is not None and float(r["volume"]) > 0:
                    rec["volume"] = float(r["volume"])
                for opt_k in ("roll_yield_pct", "fund_score", "spot_price", "basis_pct", "inv_days", "inv_score", "demand_score", "cycle_score", "event_shock"):
                    if r.get(opt_k) is not None:
                        rec[opt_k] = float(r[opt_k])
                by_date[d] = rec
        except Exception:
            continue
    ordered = [by_date[k] for k in sorted(by_date.keys())]
    return filter_spike_outliers(ordered)


def back_adjust_rollover_gaps(rows: list, gap_pct_threshold: float = 0.06) -> tuple:
    """巴拿马向后复权法：消除连续合约换月跳空对 ATR/ER 与盈亏统计的污染，同时保持最新行情为真实盘面价。"""
    if not rows or len(rows) < 2:
        return [dict(r) for r in (rows or [])], 0
    adj = [dict(r) for r in rows]
    rollover_count = 0
    # 从后向前扫描，确保最新一根 K 线价格绝对锚定真实盘面
    for i in range(len(adj) - 1, 0, -1):
        prev_c = adj[i - 1]["close"]
        curr_o = adj[i]["open"]
        if prev_c <= 0:
            continue
        gap_ratio = abs(curr_o - prev_c) / prev_c
        if gap_ratio >= gap_pct_threshold:
            delta = curr_o - prev_c
            rollover_count += 1
            for j in range(0, i):
                for k in ("open", "high", "low", "close"):
                    adj[j][k] = round(max(1.0, adj[j][k] + delta), 4)
    return adj, rollover_count


def compute_tp_mult(atr_mult: float, min_rr: float = 1.8) -> float:
    """确保回测止盈倍数与实盘引擎 R:R >= 1.8 门控严格对齐。"""
    return max(3.0, round(float(atr_mult) * float(min_rr), 2))




def resolve_backtest_contract(cid: str, cfg: dict, latest_payload: dict = None) -> tuple:
    """优先同步 data/latest.json 中的当前活跃主力合约，避免跨季换月后回测仍拉取过期合约。"""
    em_mkt = str(cfg["em"]).split(".")[0]
    contract = cfg["contract"]
    if isinstance(latest_payload, dict):
        for item in (latest_payload.get("commodities") or []):
            if item.get("id") == cid and item.get("code"):
                code = str(item["code"]).strip().upper()
                if len(code) >= 5 and code[-4:].isdigit():
                    contract = code
                break
    return contract, f"{em_mkt}.{contract.lower()}"


def parse_em_history_lines(klines: list) -> list:
    rows = []
    for line in (klines or []):
        try:
            parts = str(line).split(",")
            rec = {"date": parts[0], "open": float(parts[1]), "close": float(parts[2]), "high": float(parts[3]), "low": float(parts[4])}
            if len(parts) > 5 and parts[5] not in ("", "-", "--") and float(parts[5]) > 0:
                rec["volume"] = float(parts[5])
            rows.append(rec)
        except Exception:
            continue
    return sanitize_rows(rows)


def parse_sina_history_array(arr: list) -> list:
    rows = []
    for r in (arr or []):
        try:
            rec = {"date": str(r["d"]), "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]), "close": float(r["c"])}
            if r.get("p") is not None and float(r["p"]) > 0:
                rec["oi"] = float(r["p"])
            if r.get("v") is not None and float(r["v"]) > 0:
                rec["volume"] = float(r["v"])
            rows.append(rec)
        except Exception:
            continue
    return sanitize_rows(rows)


def fetch_history(cfg: dict, limit: int = 500, em_secid: str = None):
    try:
        secid = em_secid or cfg["em"]
        url = f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2&fields2=f51,f52,f53,f54,f55,f56&klt=101&fqt=0&end=20500101&lmt={limit}"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
            klines = (json.loads(r.read().decode("utf-8", errors="ignore")).get("data") or {}).get("klines") or []
        rows = parse_em_history_lines(klines)
        if len(rows) >= MIN_WALKFORWARD_BARS:
            return rows, "东财日线"
    except Exception:
        pass
    import http.client
    url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x=/InnerFuturesNewService.getDailyKLine?symbol={cfg['sina']}"
    sina_headers = dict(HEADERS)
    sina_headers["Connection"] = "close"
    arr = None
    last_err = None
    for _attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=sina_headers)
            with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as r:
                try:
                    raw_bytes = r.read()
                except http.client.IncompleteRead as ie:
                    raw_bytes = ie.partial
            txt = raw_bytes.decode("utf-8", errors="ignore")
            m = re.search(r"=\((\[.*\])\)", txt, re.S)
            if m:
                arr = json.loads(m.group(1))
                break
        except Exception as e:
            last_err = e
    if arr is None:
        raise last_err or RuntimeError("Sina daily kline fetch failed")
    clean_rows = parse_sina_history_array(arr[-limit:])
    adj_rows, roll_cnt = back_adjust_rollover_gaps(clean_rows)
    label = f"新浪连续(已向后复权{roll_cnt}次)" if roll_cnt > 0 else "新浪连续(无换月跳空)"
    return adj_rows, label


def generate_synthetic_rows(seed: int = 42, n: int = 420, base: float = 3000.0):
    """离线多状态合成日线（用于无外网验证算法逻辑与三因子样本外A/B对比）：
    显式模拟国内期货典型微观结构——真趋势增仓、减仓诱多/诱空假突破、深度Back/Contango展期陷阱与基本面周期。
    """
    rng = random.Random(seed)
    rows = []
    px = base
    oi = 120000.0
    d0 = datetime.date(2025, 1, 2)
    # 贴近国内期货真实周期长度：真趋势(26天)、减仓诱多/诱空假突破(7天)后快速反杀(12天)、震荡洗盘(18天)
    schedule = [
        ("true_bull", 26, +0.0038, 0.010, +0.014, +5.5,  +0.62),
        ("fake_bull",  7, +0.0068, 0.008, -0.028, -10.5, -0.58),
        ("revert_dn", 12, -0.0065, 0.010, +0.012, -4.5,  -0.55),
        ("chop",      18,  0.0000, 0.008,  0.000,  0.0,   0.00),
        ("true_bear", 26, -0.0036, 0.010, +0.014, -5.5,  -0.62),
        ("fake_bear",  7, -0.0065, 0.008, -0.028, +11.0, +0.60),
        ("revert_up", 12, +0.0065, 0.010, +0.012, +6.0,  +0.58),
    ]
    expanded = []
    for item_s in schedule:
        expanded.extend([item_s] * item_s[1])
    for i in range(n):
        _, _, drift, vol, oi_drift, ry_base, f_base = expanded[i % len(expanded)]
        ret = drift + rng.gauss(0, vol)
        o = px
        c = max(base * 0.4, o * (1.0 + ret))
        h = max(o, c) * (1.0 + abs(rng.gauss(0, 0.0045)))
        l = min(o, c) * (1.0 - abs(rng.gauss(0, 0.0045)))
        oi = max(35000.0, min(360000.0, oi * (1.0 + oi_drift + rng.gauss(0, 0.006))))
        ry = round(ry_base + rng.gauss(0, 1.2), 2)
        fs = round(max(-1.0, min(1.0, f_base + rng.gauss(0, 0.08))), 3)
        vol_mult = 2.05 if expanded[i % len(expanded)][0] in ("fake_bull", "fake_bear") else 1.0
        vol_bar = round(max(10000.0, 90000.0 * vol_mult * rng.uniform(0.8, 1.25)), 1)
        basis_p = round(ry * 0.45 + rng.gauss(0, 0.8), 2)
        spot_p = round(c / max(0.7, 1.0 - basis_p / 100.0), 2)
        inv_d = round(max(6.0, min(28.0, 15.0 - fs * 7.0 + rng.gauss(0, 0.8))), 2)
        ev_shk = round(fs * 0.7 if expanded[i % len(expanded)][0] in ("revert_dn", "revert_up") else 0.0, 3)
        rows.append({
            "date": (d0 + datetime.timedelta(days=i)).isoformat(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "oi": round(oi, 1),
            "volume": vol_bar,
            "roll_yield_pct": ry,
            "fund_score": fs,
            "spot_price": spot_p,
            "basis_pct": basis_p,
            "inv_days": inv_d,
            "inv_score": fs,
            "demand_score": round(max(-1.0, min(1.0, fs * 0.85)), 3),
            "cycle_score": round(0.35 * math.sin(i / 25.0), 3),
            "event_shock": ev_shk,
        })
        px = c
    return rows


def compare_oos_ab(rows: list, cfg: dict) -> dict:
    """同一 Walk-Forward 样本外窗口（后30%数据）严格 A/B/C 对比：
    - baseline：原纯量价 CTA（仅 ER + MA20 + ATR20 + R:R≥1.8）
    - oi_ts：量价 + 持仓量共振 + 期限结构
    - full_3factor：量价 + 持仓量共振 + 期限结构 + 基本面量化
    """
    split = int(len(rows) * 0.70)
    test_rows = rows[max(0, split - 25):]
    er_min = cfg["er_min"]
    atr_mult = cfg["atr_mult"]
    res = {}
    for mode in ("baseline", "oi_ts", "full_3factor"):
        res[mode] = run_backtest(test_rows, er_min, atr_mult, cfg, factor_mode=mode)
    res["filtered_oi_ts"] = res["baseline"]["trades"] - res["oi_ts"]["trades"]
    res["filtered_full"] = res["baseline"]["trades"] - res["full_3factor"]["trades"]
    return res

def run_backtest(rows: list, er_min: float, atr_mult: float, cfg: dict, equity_init: float = 500000.0, factor_mode: str = "baseline"):
    """无前视偏差日线回测：t 日收盘信号 -> t+1 日开盘价 + 2 tick 滑点成交。"""
    n = len(rows)
    if n < 60:
        return {"trades": 0, "win_rate": 0.0, "profit_factor": 0.0, "max_dd_pct": 0.0, "sharpe": 0.0, "avg_r": 0.0, "breakeven_exits": 0, "time_exits": 0, "limit_skips": 0, "expectancy_r": 0.0, "max_consec_losses": 0, "forced_eow_exits": 0, "calmar": 0.0, "total_cost_yuan": 0.0, "payoff_ratio": 0.0, "long_trades": 0, "short_trades": 0}

    mult = cfg["mult"]
    slip = cfg["tick"] * 2.0
    fee = cfg["fee_rt"]

    equity = equity_init
    prev_mtm_eq = equity_init
    peak = equity_init
    max_dd = 0.0
    daily_rets = []
    r_multiples = []
    gross_win = 0.0
    gross_loss = 0.0
    wins = 0
    cur_consec_losses = 0
    max_consec_losses = 0
    forced_eow_exits = 0
    long_trades = 0
    short_trades = 0

    pos = 0  # +1 long, -1 short, 0 flat
    entry_px = 0.0
    stop_px = 0.0
    tp_px = 0.0
    init_risk = 1.0
    hold_bars = 0
    be_armed = False
    be_exits = 0
    time_exits = 0
    limit_skips = 0
    tp_mult = compute_tp_mult(atr_mult)
    pending = 0  # signal generated at t close, executed at t+1 open

    for i in range(25, n):
        bar = rows[i]

        is_limit_bar = (bar["high"] - bar["low"]) <= 1e-6

        # 1. Execute pending signal at today's open (zero lookahead, blocked on limit-lock bar)
        if pending != 0 and pos == 0:
            if is_limit_bar:
                limit_skips += 1
            else:
                trs = [max(rows[j]["high"] - rows[j]["low"], abs(rows[j]["high"] - rows[j-1]["close"]), abs(rows[j]["low"] - rows[j-1]["close"])) for j in range(i-20, i)]
                atr20 = sum(trs) / 20.0
                if atr20 > 1e-6:
                    if pending == 1:
                        entry_px = bar["open"] + slip
                        stop_px = entry_px - atr_mult * atr20
                        tp_px = entry_px + tp_mult * atr20
                        init_risk = max(entry_px - stop_px, 1e-6)
                        pos = 1
                    else:
                        entry_px = bar["open"] - slip
                        stop_px = entry_px + atr_mult * atr20
                        tp_px = entry_px - tp_mult * atr20
                        init_risk = max(stop_px - entry_px, 1e-6)
                        pos = -1
                    hold_bars = 0
                    be_armed = False
            pending = 0

        # 2. Check intraday stop / breakeven / take-profit / 15-bar time exit (blocked on limit-lock bar)
        if pos != 0 and is_limit_bar:
            hold_bars += 1
            limit_skips += 1
        elif pos == 1:
            hold_bars += 1
            eff_stop = entry_px if be_armed else stop_px
            exit_px = None
            if bar["low"] <= eff_stop:
                exit_px = min(bar["open"], eff_stop) - slip
                if be_armed:
                    be_exits += 1
            elif bar["high"] >= tp_px:
                exit_px = max(bar["open"], tp_px) - slip
            elif hold_bars >= 15:
                exit_px = bar["close"] - slip
                time_exits += 1
            else:
                if (bar["high"] - entry_px) / init_risk >= 1.2:
                    be_armed = True
            if exit_px is not None:
                long_trades += 1
                pnl = (exit_px - entry_px) * mult - fee
                r_m = (exit_px - entry_px) / init_risk
                equity += pnl
                r_multiples.append(r_m)
                if pnl > 0:
                    wins += 1
                    gross_win += pnl
                    cur_consec_losses = 0
                else:
                    gross_loss += abs(pnl)
                    cur_consec_losses += 1
                    max_consec_losses = max(max_consec_losses, cur_consec_losses)
                pos = 0
        elif pos == -1:
            hold_bars += 1
            eff_stop = entry_px if be_armed else stop_px
            exit_px = None
            if bar["high"] >= eff_stop:
                exit_px = max(bar["open"], eff_stop) + slip
                if be_armed:
                    be_exits += 1
            elif bar["low"] <= tp_px:
                exit_px = min(bar["open"], tp_px) + slip
            elif hold_bars >= 15:
                exit_px = bar["close"] + slip
                time_exits += 1
            else:
                if (entry_px - bar["low"]) / init_risk >= 1.2:
                    be_armed = True
            if exit_px is not None:
                short_trades += 1
                pnl = (entry_px - exit_px) * mult - fee
                r_m = (entry_px - exit_px) / init_risk
                equity += pnl
                r_multiples.append(r_m)
                if pnl > 0:
                    wins += 1
                    gross_win += pnl
                    cur_consec_losses = 0
                else:
                    gross_loss += abs(pnl)
                    cur_consec_losses += 1
                    max_consec_losses = max(max_consec_losses, cur_consec_losses)
                pos = 0

        # 3. Generate signal at today's close for tomorrow's open
        if pos == 0 and i < n - 1:
            closes = [rows[j]["close"] for j in range(i-20, i+1)]
            ma20 = sum(closes[-20:]) / 20.0
            trs = [max(rows[j]["high"] - rows[j]["low"], abs(rows[j]["high"] - rows[j-1]["close"]), abs(rows[j]["low"] - rows[j-1]["close"])) for j in range(i-19, i+1)]
            atr20 = sum(trs) / 20.0
            gap = abs(bar["open"] - rows[i-1]["close"])
            direction = abs(closes[-1] - closes[0])
            volatility = sum(abs(closes[k] - closes[k-1]) for k in range(1, len(closes))) or 1e-6
            er = direction / volatility
            if gap <= 2.5 * atr20 and er >= er_min:
                cand = 1 if bar["close"] > ma20 else (-1 if bar["close"] < ma20 else 0)
                # 多因子样本外过滤（严格仅用 i 日及以前数据，零前视偏差）
                if cand != 0 and factor_mode in ("oi_ts", "full_3factor"):
                    # (a) 持仓量(OI)减仓虚破拦截
                    oi_win = [float(rows[j].get("oi", 0.0)) for j in range(i-19, i+1) if float(rows[j].get("oi", 0.0)) > 0]
                    if len(oi_win) >= 10 and float(rows[i].get("oi", 0.0)) > 0 and float(rows[i-5].get("oi", 0.0)) > 0:
                        oi_ma5 = sum(oi_win[-5:]) / 5.0
                        oi_ma20 = sum(oi_win) / len(oi_win)
                        oi_ratio = oi_ma5 / max(oi_ma20, 1e-6)
                        oi_chg5 = (float(rows[i]["oi"]) / float(rows[i-5]["oi"]) - 1.0) * 100.0
                        if oi_ratio < 0.92 and oi_chg5 <= -4.0:
                            cand = 0
                    # (b) 期限结构（年化展期收益）逆势拦截
                    if cand != 0 and bar.get("roll_yield_pct") is not None:
                        ry = float(bar["roll_yield_pct"])
                        if (cand == -1 and ry >= 8.0) or (cand == 1 and ry <= -8.0):
                            cand = 0
                    # (c) 基本面量化背离拦截（仅 full_3factor 启用）
                    if cand != 0 and factor_mode == "full_3factor" and bar.get("fund_score") is not None:
                        fs = float(bar["fund_score"])
                        if (cand == 1 and fs <= -0.45 and er < er_min + 0.10) or (cand == -1 and fs >= 0.45 and er < er_min + 0.10):
                            cand = 0
                pending = cand

        # 3b. Force mark-to-market settlement on final bar if position remains open (prevents hidden unrealized loss)
        if i == n - 1 and pos != 0 and not is_limit_bar:
            exit_px = (bar["close"] - slip) if pos == 1 else (bar["close"] + slip)
            pnl = (exit_px - entry_px) * mult - fee if pos == 1 else (entry_px - exit_px) * mult - fee
            r_m = ((exit_px - entry_px) if pos == 1 else (entry_px - exit_px)) / init_risk
            equity += pnl
            r_multiples.append(r_m)
            forced_eow_exits += 1
            if pos == 1:
                long_trades += 1
            else:
                short_trades += 1
            if pnl > 0:
                wins += 1
                gross_win += pnl
                cur_consec_losses = 0
            else:
                gross_loss += abs(pnl)
                cur_consec_losses += 1
                max_consec_losses = max(max_consec_losses, cur_consec_losses)
            pos = 0

        # 4. Daily mark-to-market equity for realistic intratrade drawdown & Sharpe
        unrealized = (bar["close"] - entry_px) * mult * pos if pos != 0 else 0.0
        mtm_eq = equity + unrealized
        peak = max(peak, mtm_eq)
        dd = (peak - mtm_eq) / max(peak, 1e-6) * 100.0
        max_dd = max(max_dd, dd)
        daily_rets.append((mtm_eq - prev_mtm_eq) / max(prev_mtm_eq, 1e-6))
        prev_mtm_eq = mtm_eq

    trades = len(r_multiples)
    win_rate = (wins / trades * 100.0) if trades else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (2.0 if gross_win > 0 else 0.0)
    avg_r = (sum(r_multiples) / trades) if trades else 0.0
    pos_rs = [x for x in r_multiples if x > 0]
    neg_rs = [abs(x) for x in r_multiples if x < 0]
    p_win = (len(pos_rs) / trades) if trades else 0.0
    p_loss = (len(neg_rs) / trades) if trades else 0.0
    avg_win_r = (sum(pos_rs) / len(pos_rs)) if pos_rs else 0.0
    avg_loss_r = (sum(neg_rs) / len(neg_rs)) if neg_rs else 0.0
    expectancy_r = p_win * avg_win_r - p_loss * avg_loss_r
    payoff_ratio = (avg_win_r / avg_loss_r) if avg_loss_r > 0 else (avg_win_r if avg_win_r > 0 else 0.0)
    mean_d = sum(daily_rets) / max(len(daily_rets), 1)
    std_d = math.sqrt(sum((x - mean_d) ** 2 for x in daily_rets) / max(len(daily_rets), 1)) or 1e-9
    sharpe = (mean_d / std_d) * math.sqrt(252.0) if trades >= 3 else 0.0
    total_ret_pct = ((equity - equity_init) / max(equity_init, 1e-6)) * 100.0
    ann_ret_pct = total_ret_pct * (252.0 / max(len(daily_rets), 1))
    calmar = (ann_ret_pct / max(max_dd, 0.5)) if trades >= 3 else 0.0

    return {
        "trades": trades,
        "win_rate": round(win_rate, 1),
        "profit_factor": round(pf, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "avg_r": round(avg_r, 2),
        "expectancy_r": round(expectancy_r, 2),
        "breakeven_exits": be_exits,
        "time_exits": time_exits,
        "limit_skips": limit_skips,
        "max_consec_losses": max_consec_losses,
        "forced_eow_exits": forced_eow_exits,
        "total_cost_yuan": round(trades * (fee + 2.0 * slip * mult), 2),
        "payoff_ratio": round(payoff_ratio, 2),
        "long_trades": long_trades,
        "short_trades": short_trades
    }


def walk_forward_calibrate(rows: list, cfg: dict):
    if not rows or len(rows) < 120:
        empty = run_backtest([], cfg["er_min"], cfg["atr_mult"], cfg)
        return {
            "contract": cfg["contract"],
            "recommended_er_min": cfg["er_min"],
            "recommended_atr_mult": cfg["atr_mult"],
            "insufficient_bars": True,
            "beats_baseline": False,
            "oos_vs_baseline_delta_r": 0.0,
            "pf_retention": 0.0,
            "oos_passed_gate": False,
            "in_sample": empty,
            "out_of_sample": empty,
            "oos_baseline": empty,
        }
    split = int(len(rows) * 0.7)
    train_rows, test_rows = rows[:split], rows[split-25:]
    best_params = (cfg["er_min"], cfg["atr_mult"])
    best_score = -1e9

    for er_c in (0.28, 0.32, 0.35, 0.38):
        for atr_c in (1.6, 1.8, 2.0, 2.2):
            res = run_backtest(train_rows, er_c, atr_c, cfg)
            if res["trades"] < 3:
                continue
            score = res["sharpe"] + 0.4 * res["profit_factor"] - 0.08 * res["max_dd_pct"]
            if score > best_score:
                best_score = score
                best_params = (er_c, atr_c)

    in_sample = run_backtest(train_rows, best_params[0], best_params[1], cfg)
    out_sample = run_backtest(test_rows, best_params[0], best_params[1], cfg)
    oos_baseline = run_backtest(test_rows, cfg["er_min"], cfg["atr_mult"], cfg)
    same_as_default = (best_params[0] == cfg["er_min"] and best_params[1] == cfg["atr_mult"])
    beats_baseline = bool(same_as_default or out_sample.get("expectancy_r", 0.0) >= oos_baseline.get("expectancy_r", 0.0))
    is_pf = float(in_sample.get("profit_factor", 0.0))
    oos_pf = float(out_sample.get("profit_factor", 0.0))
    pf_retention = round(oos_pf / max(is_pf, 0.1), 2) if is_pf > 0 else 0.0
    retention_ok = bool(pf_retention >= 0.50 or oos_pf >= 1.50)
    oos_passed = bool(
        out_sample.get("trades", 0) >= 4
        and oos_pf >= 1.25
        and out_sample.get("max_dd_pct", 99.0) <= 15.0
        and out_sample.get("expectancy_r", 0.0) > 0.0
        and beats_baseline
        and retention_ok
    )
    delta_r = round(out_sample.get("expectancy_r", 0.0) - oos_baseline.get("expectancy_r", 0.0), 2)
    return {
        "contract": cfg["contract"],
        "recommended_er_min": best_params[0],
        "recommended_atr_mult": best_params[1],
        "insufficient_bars": False,
        "beats_baseline": beats_baseline,
        "oos_vs_baseline_delta_r": delta_r,
        "pf_retention": pf_retention,
        "oos_passed_gate": oos_passed,
        "in_sample": in_sample,
        "out_of_sample": out_sample,
        "oos_baseline": oos_baseline
    }



# ==============================================================================
# V9 正交四层 10 因子验证引擎（仅用于 --v9-ab-compare 样本外交叉验证，不改写实盘主信号）
# 10 因子映射：
#   L1 供需与周期层: 库存 + 库存天数 + 需求 + 周期(月度季节性)
#   L2 现货与基差层: 现货价 -> 真实基差率 + 期限结构
#   L3 量仓与对撞层: 持仓增减(四象限) + 成交量(量比/Vol-OI) + 多空对撞(微观绞肉机 + 跨维降仓)
#   L4 事件与执行层: 事件半衰期TTL + V8分层入场/10日慢通道/15日MA20洗盘熔断/2.2R吊灯追踪
# ==============================================================================

def compute_v9_micro_collision(rows: list, idx: int) -> dict:
    """L3 量仓微结构与多空对撞评估（严格仅用 idx 及以前数据，零前视偏差）。"""
    bar = rows[idx]
    prev = rows[idx - 1] if idx > 0 else bar
    ret = (bar["close"] / max(prev["close"], 1e-6) - 1.0) * 100.0
    bar_range = max(bar["high"] - bar["low"], 1e-6)
    body_ratio = abs(bar["close"] - bar["open"]) / bar_range

    win = rows[max(0, idx - 19): idx + 1]
    ois = [float(r.get("oi", 0.0)) for r in win if float(r.get("oi", 0.0)) > 0]
    vols = [float(r.get("volume", 0.0)) for r in win if float(r.get("volume", 0.0)) > 0]

    oi_ratio, oi_chg5, oi_chg1, oi_quadrant = 1.0, 0.0, 0.0, "数据缺省"
    shrinking_veto = False
    if len(ois) >= 10 and float(bar.get("oi", 0.0)) > 0 and idx >= 5 and float(rows[idx - 5].get("oi", 0.0)) > 0:
        oi_ma5 = sum(ois[-5:]) / 5.0
        oi_ma20 = sum(ois) / len(ois)
        oi_ratio = oi_ma5 / max(oi_ma20, 1e-6)
        oi_chg5 = (float(bar["oi"]) / float(rows[idx - 5]["oi"]) - 1.0) * 100.0
        if float(prev.get("oi", 0.0)) > 0:
            oi_chg1 = (float(bar["oi"]) / float(prev["oi"]) - 1.0) * 100.0
        shrinking_veto = (oi_ratio < 0.92) and (oi_chg5 <= -4.0)
        if ret >= 0 and oi_chg1 >= 0:
            oi_quadrant = "增仓上涨"
        elif ret >= 0 and oi_chg1 < 0:
            oi_quadrant = "减仓上涨"
        elif ret < 0 and oi_chg1 >= 0:
            oi_quadrant = "增仓下跌"
        else:
            oi_quadrant = "减仓下跌"

    vol_ratio, crowding = 1.0, 1.0
    if len(vols) >= 10 and float(bar.get("volume", 0.0)) > 0:
        vol_ma20 = sum(vols) / len(vols)
        vol_ratio = float(bar["volume"]) / max(vol_ma20, 1e-6)
        if len(ois) >= 10 and float(bar.get("oi", 0.0)) > 0:
            paired = [float(r["volume"]) / float(r["oi"]) for r in win if float(r.get("volume", 0.0)) > 0 and float(r.get("oi", 0.0)) > 0]
            if paired:
                crowding = (float(bar["volume"]) / float(bar["oi"])) / max(sum(paired) / len(paired), 1e-6)

    micro_collision = 0.0
    if vol_ratio >= 1.45 and body_ratio <= 0.35 and (oi_chg1 >= 1.5 or crowding >= 1.45):
        micro_collision = min(1.0, (vol_ratio - 1.0) * 0.5 + (0.45 - body_ratio) * 1.2)

    return {
        "oi_ratio": round(oi_ratio, 3),
        "oi_chg5": round(oi_chg5, 2),
        "oi_chg1": round(oi_chg1, 2),
        "oi_quadrant": oi_quadrant,
        "shrinking_veto": shrinking_veto,
        "vol_ratio": round(vol_ratio, 3),
        "crowding": round(crowding, 3),
        "body_ratio": round(body_ratio, 3),
        "micro_collision": round(micro_collision, 3),
        "collision_veto": micro_collision >= 0.45,
    }


def compute_v9_basis_layer(futures_px: float, spot_px=None, roll_yield_pct=None) -> dict:
    """L2 现货价、真实基差率与期限结构正交安全边际层（缺失现货价时优雅降级为仅用期限结构）。"""
    basis, basis_pct, basis_score = None, None, None
    if spot_px is not None and float(spot_px) > 0 and futures_px > 0:
        sp = float(spot_px)
        basis = sp - float(futures_px)
        basis_pct = (basis / sp) * 100.0
        basis_score = max(-1.0, min(1.0, basis_pct / 6.0))

    ts_score = None
    if roll_yield_pct is not None:
        ts_score = max(-1.0, min(1.0, float(roll_yield_pct) / 10.0))

    if basis_score is not None and ts_score is not None:
        spread_layer = 0.60 * basis_score + 0.40 * ts_score
    elif basis_score is not None:
        spread_layer = basis_score
    elif ts_score is not None:
        spread_layer = ts_score
    else:
        spread_layer = 0.0

    return {
        "basis": round(basis, 2) if basis is not None else None,
        "basis_pct": round(basis_pct, 2) if basis_pct is not None else None,
        "spread_layer": round(spread_layer, 3),
        "veto_dir": "bull" if spread_layer <= -0.55 else ("bear" if spread_layer >= 0.55 else None),
    }


def compute_v9_event_decay(events: list, ref_date: datetime.date) -> float:
    """L4 事件半衰期衰减合成：仅计入未过期的有效事件冲击，自动线性衰减并钳位至 [-1, +1]。"""
    total = 0.0
    for ev in (events or []):
        try:
            ev_date = datetime.date.fromisoformat(str(ev.get("date", ""))[:10])
            ttl = max(1, int(ev.get("ttl_days", 5)))
            age = (ref_date - ev_date).days
            if 0 <= age < ttl:
                rem_ratio = (ttl - age) / float(ttl)
                direction = 1.0 if float(ev.get("direction", 0)) >= 0 else -1.0
                strength = max(0.0, min(1.0, float(ev.get("strength", 0.0))))
                total += direction * strength * rem_ratio
        except Exception:
            continue
    return round(max(-1.0, min(1.0, total)), 3)


def compute_v9_fund_cycle_layer(fund_rec: dict, ref_date: datetime.date) -> dict:
    """L1 供需、库存天数与季节性周期正交层（含超期自动衰减归零保护）。"""
    if not isinstance(fund_rec, dict):
        return {"fund_layer": 0.0, "cycle_score": 0.0, "stale": False}
    month_idx = max(0, min(11, ref_date.month - 1))
    ms = fund_rec.get("monthly_seasonality")
    if isinstance(ms, list) and len(ms) == 12:
        cycle_score = max(-1.0, min(1.0, float(ms[month_idx])))
    else:
        cycle_score = max(-1.0, min(1.0, float(fund_rec.get("cycle_score", 0.0))))

    stale = False
    upd = str(fund_rec.get("updated_at") or "")[:10]
    max_age = int(fund_rec.get("max_age_days", 14))
    if upd:
        try:
            if (ref_date - datetime.date.fromisoformat(upd)).days > max_age:
                stale = True
        except Exception:
            stale = True

    if stale:
        return {"fund_layer": round(0.20 * cycle_score, 3), "cycle_score": round(cycle_score, 3), "stale": True}

    inv_score = max(-1.0, min(1.0, float(fund_rec.get("inventory_score", 0.0))))
    if fund_rec.get("inventory_days") is not None and float(fund_rec["inventory_days"]) > 0:
        norm_d = max(1.0, float(fund_rec.get("inventory_days_normal", 15.0)))
        inv_days_score = max(-1.0, min(1.0, (norm_d - float(fund_rec["inventory_days"])) / (norm_d * 0.5)))
    else:
        inv_days_score = inv_score
    demand_score = max(-1.0, min(1.0, float(fund_rec.get("demand_score", fund_rec.get("demand_margin_score", 0.0)))))
    fund_layer = 0.35 * inv_days_score + 0.15 * inv_score + 0.30 * demand_score + 0.20 * cycle_score
    return {
        "fund_layer": round(max(-1.0, min(1.0, fund_layer)), 3),
        "cycle_score": round(cycle_score, 3),
        "stale": False,
    }


def run_backtest_v9(rows: list, er_min: float, atr_mult: float, cfg: dict, mode: str = "v9_ortho", fund_rec: dict = None, equity_init: float = 500000.0) -> dict:
    """V0 / V8 / V9_ortho 零前视偏差回测对比内核（用于第 5 轮真实 500 日行情交叉验证）。"""
    if mode == "v0":
        return run_backtest(rows, er_min, atr_mult, cfg, equity_init=equity_init, factor_mode="baseline")

    n = len(rows)
    if n < 60:
        return run_backtest([], er_min, atr_mult, cfg, equity_init=equity_init)

    mult = cfg["mult"]
    slip = cfg["tick"] * 2.0
    fee = cfg["fee_rt"]
    tp_mult = compute_tp_mult(atr_mult)

    equity = equity_init
    prev_mtm_eq = equity_init
    peak = equity_init
    max_dd = 0.0
    daily_rets, r_multiples = [], []
    gross_win, gross_loss, wins = 0.0, 0.0, 0
    cur_consec, max_consec = 0, 0
    long_trades, short_trades = 0, 0
    collision_blocks, cross_half_sizes = 0, 0

    pos = None  # dict: dir, entry, stop, tp2, risk, atr, size, hold, best_px, trail
    pending = None  # dict: dir, limit_px, size, atr

    for i in range(25, n):
        bar = rows[i]
        is_limit_bar = (bar["high"] - bar["low"]) <= 1e-6

        # 1. Attempt tiered near-price fill for pending signal (zero lookahead)
        if pending is not None and pos is None:
            if not is_limit_bar:
                d = pending["dir"]
                filled = (bar["low"] <= pending["limit_px"]) if d == 1 else (bar["high"] >= pending["limit_px"])
                if filled:
                    fill_px = (min(bar["open"], pending["limit_px"]) + slip) if d == 1 else (max(bar["open"], pending["limit_px"]) - slip)
                    atr20 = pending["atr"]
                    stop_px = (fill_px - atr_mult * atr20) if d == 1 else (fill_px + atr_mult * atr20)
                    tp2_px = (fill_px + max(4.5, tp_mult * 1.35) * atr20) if d == 1 else (fill_px - max(4.5, tp_mult * 1.35) * atr20)
                    risk = max(abs(fill_px - stop_px), 1e-6)
                    pos = {"dir": d, "entry": fill_px, "stop": stop_px, "tp2": tp2_px, "risk": risk,
                           "atr": atr20, "size": pending["size"], "hold": 0, "best_px": fill_px, "trail": False}
            pending = None

        # 2. Manage open position with 2.2R Chandelier Trailing Stop
        if pos is not None and not is_limit_bar:
            pos["hold"] += 1
            d = pos["dir"]
            exit_px = None
            if d == 1:
                pos["best_px"] = max(pos["best_px"], bar["high"])
                if bar["low"] <= pos["stop"]:
                    exit_px = min(bar["open"], pos["stop"]) - slip
                elif bar["high"] >= pos["tp2"]:
                    exit_px = max(bar["open"], pos["tp2"]) - slip
                elif pos["hold"] >= 20:
                    exit_px = bar["close"] - slip
                else:
                    if (pos["best_px"] - pos["entry"]) / pos["risk"] >= 2.2:
                        pos["trail"] = True
                    if pos["trail"]:
                        pos["stop"] = max(pos["stop"], pos["best_px"] - 1.5 * pos["atr"])
            else:
                pos["best_px"] = min(pos["best_px"], bar["low"])
                if bar["high"] >= pos["stop"]:
                    exit_px = max(bar["open"], pos["stop"]) + slip
                elif bar["low"] <= pos["tp2"]:
                    exit_px = min(bar["open"], pos["tp2"]) + slip
                elif pos["hold"] >= 20:
                    exit_px = bar["close"] + slip
                else:
                    if (pos["entry"] - pos["best_px"]) / pos["risk"] >= 2.2:
                        pos["trail"] = True
                    if pos["trail"]:
                        pos["stop"] = min(pos["stop"], pos["best_px"] + 1.5 * pos["atr"])

            if exit_px is not None:
                pnl_raw = ((exit_px - pos["entry"]) if d == 1 else (pos["entry"] - exit_px)) * mult * pos["size"] - fee
                r_m = (((exit_px - pos["entry"]) if d == 1 else (pos["entry"] - exit_px)) / pos["risk"]) * pos["size"]
                equity += pnl_raw
                r_multiples.append(r_m)
                if d == 1:
                    long_trades += 1
                else:
                    short_trades += 1
                if pnl_raw > 0:
                    wins += 1
                    gross_win += pnl_raw
                    cur_consec = 0
                else:
                    gross_loss += abs(pnl_raw)
                    cur_consec += 1
                    max_consec = max(max_consec, cur_consec)
                pos = None

        # 3. Signal generation at bar i close
        if pos is None and i < n - 1:
            closes = [rows[j]["close"] for j in range(i - 20, i + 1)]
            ma20 = sum(closes[-20:]) / 20.0
            ma20_prev5 = sum(rows[j]["close"] for j in range(i - 24, i - 4)) / 20.0
            ma20_slope = ma20 - ma20_prev5
            trs = [max(rows[j]["high"] - rows[j]["low"], abs(rows[j]["high"] - rows[j - 1]["close"]), abs(rows[j]["low"] - rows[j - 1]["close"])) for j in range(i - 19, i + 1)]
            atr20 = sum(trs) / 20.0
            gap = abs(bar["open"] - rows[i - 1]["close"])
            er = abs(closes[-1] - closes[0]) / max(sum(abs(closes[k] - closes[k - 1]) for k in range(1, len(closes))), 1e-6)

            # 15-bar MA20 flip whipsaw guard
            flips, prev_side = 0, None
            for k in range(i - 14, i + 1):
                mk = sum(rows[j]["close"] for j in range(k - 19, k + 1)) / 20.0
                side = 1 if rows[k]["close"] >= mk else -1
                if prev_side is not None and side != prev_side:
                    flips += 1
                prev_side = side

            h10_prev = max(rows[j]["close"] for j in range(i - 10, i))
            l10_prev = min(rows[j]["close"] for j in range(i - 10, i))
            micro = compute_v9_micro_collision(rows, i)

            cand = 0
            size = 1.0
            if atr20 > 1e-6 and gap <= 2.5 * atr20 and flips < 3 and not micro["shrinking_veto"]:
                if (er >= er_min and bar["close"] > ma20) or (bar["close"] > h10_prev and ma20_slope > 0 and er >= 0.22):
                    cand = 1
                elif (er >= er_min and bar["close"] < ma20) or (bar["close"] < l10_prev and ma20_slope < 0 and er >= 0.22):
                    cand = -1

            if cand != 0 and mode == "v9_ortho":
                # L3 Microstructure Bull-Bear Collision veto
                if micro["collision_veto"]:
                    cand = 0
                    collision_blocks += 1
                else:
                    try:
                        bar_dt = datetime.date.fromisoformat(str(bar["date"])[:10])
                    except Exception:
                        bar_dt = datetime.date.today()

                    # L1 Fundamental + Inventory Days + Demand + Cycle
                    if bar.get("inv_days") is not None and bar.get("demand_score") is not None:
                        inv_d_s = max(-1.0, min(1.0, (15.0 - float(bar["inv_days"])) / 7.5))
                        inv_s = float(bar.get("inv_score", inv_d_s))
                        dem_s = float(bar["demand_score"])
                        cyc_s = float(bar.get("cycle_score", 0.0))
                        fund_layer = 0.35 * inv_d_s + 0.15 * inv_s + 0.30 * dem_s + 0.20 * cyc_s
                    else:
                        fc = compute_v9_fund_cycle_layer(fund_rec, bar_dt)
                        fund_layer = fc["fund_layer"]

                    # L2 Spot-Basis + Term Structure
                    sp_px = bar.get("spot_price")
                    ry = bar.get("roll_yield_pct")
                    b_res = compute_v9_basis_layer(bar["close"], spot_px=sp_px, roll_yield_pct=ry)
                    spread_layer = b_res["spread_layer"]

                    # L4 Event shock decay
                    if bar.get("event_shock") is not None:
                        ev_shock = float(bar["event_shock"])
                    else:
                        ev_shock = compute_v9_event_decay((fund_rec or {}).get("events", []), bar_dt)

                    # Orthogonal vetoes & cross-dimensional collision sizing
                    if (cand == 1 and ev_shock <= -0.45) or (cand == -1 and ev_shock >= 0.45):
                        cand = 0
                    elif (cand == 1 and spread_layer <= -0.55) or (cand == -1 and spread_layer >= 0.55):
                        cand = 0
                    elif (cand == 1 and fund_layer <= -0.45 and er < 0.45) or (cand == -1 and fund_layer >= 0.45 and er < 0.45):
                        cand = 0
                    else:
                        macro_bias = 0.60 * fund_layer + 0.40 * spread_layer
                        if cand * macro_bias < -0.35:
                            size = 0.5
                            cross_half_sizes += 1
                        elif (cand == 1 and fund_layer >= 0.25 and spread_layer >= 0.20 and micro["vol_ratio"] >= 1.05) or (
                            cand == -1 and fund_layer <= -0.25 and spread_layer <= -0.20 and micro["vol_ratio"] >= 1.05
                        ):
                            size = 1.15

            if cand != 0:
                lim = (bar["close"] - 0.20 * atr20) if cand == 1 else (bar["close"] + 0.20 * atr20)
                pending = {"dir": cand, "limit_px": lim, "size": size, "atr": atr20}

        # Mark-to-market equity
        unreal = ((bar["close"] - pos["entry"]) * mult * pos["dir"] * pos["size"]) if pos is not None else 0.0
        mtm_eq = equity + unreal
        peak = max(peak, mtm_eq)
        max_dd = max(max_dd, (peak - mtm_eq) / max(peak, 1e-6) * 100.0)
        daily_rets.append((mtm_eq - prev_mtm_eq) / max(prev_mtm_eq, 1e-6))
        prev_mtm_eq = mtm_eq

    trades = len(r_multiples)
    win_rate = (wins / trades * 100.0) if trades else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (2.0 if gross_win > 0 else 0.0)
    avg_r = (sum(r_multiples) / trades) if trades else 0.0
    mean_d = sum(daily_rets) / max(len(daily_rets), 1)
    std_d = math.sqrt(sum((x - mean_d) ** 2 for x in daily_rets) / max(len(daily_rets), 1)) or 1e-9
    sharpe = (mean_d / std_d) * math.sqrt(252.0) if trades >= 3 else 0.0
    ann_ret = ((equity - equity_init) / max(equity_init, 1e-6) * 100.0) * (252.0 / max(len(daily_rets), 1))
    calmar = (ann_ret / max(max_dd, 0.5)) if trades >= 3 else 0.0
    return {
        "trades": trades,
        "win_rate": round(win_rate, 1),
        "profit_factor": round(pf, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "avg_r": round(avg_r, 2),
        "expectancy_r": round(avg_r, 2),
        "total_r": round(sum(r_multiples), 2),
        "collision_blocks": collision_blocks,
        "cross_half_sizes": cross_half_sizes,
        "long_trades": long_trades,
        "short_trades": short_trades,
    }


def compare_v9_ab(rows: list, cfg: dict, fund_rec: dict = None) -> dict:
    """第 5 轮真实 500 日 Walk-Forward 样本外 A/B 验证（V0 vs V8 vs V9_ortho）与正式切换准入门控。"""
    split = int(len(rows) * 0.70)
    test_rows = rows[max(0, split - 25):]
    er_min, atr_mult = cfg["er_min"], cfg["atr_mult"]
    res = {}
    for m in ("v0", "v8", "v9_ortho"):
        res[m] = run_backtest_v9(test_rows, er_min, atr_mult, cfg, mode=m, fund_rec=fund_rec)
    v0, v8, v9 = res["v0"], res["v8"], res["v9_ortho"]
    promotion_passed = bool(
        v9["trades"] >= 4
        and v9["expectancy_r"] >= v0["expectancy_r"]
        and v9["max_dd_pct"] <= max(v8["max_dd_pct"] * 1.10, 12.0)
        and v9["profit_factor"] >= 1.15
    )
    res["promotion_gate_passed"] = promotion_passed
    return res



def compute_er(closes: list, window: int) -> float:
    """计算指定窗口的考夫曼效率比 ER = |净位移| / 路径总波动。"""
    if not closes or len(closes) < window + 1 or window <= 0:
        return 0.0
    sub = closes[-(window + 1):]
    direction = abs(sub[-1] - sub[0])
    volatility = sum(abs(sub[k] - sub[k - 1]) for k in range(1, len(sub))) or 1e-6
    return direction / volatility


def compute_fund_ttl_decay(raw_score: float, age_days: int, decay_start_days: int = 7, max_age_days: int = 14) -> tuple:
    """v12.0 基本面 7 天 TTL 线性衰减：
    - age_days <= decay_start_days (默认7天)：100% 权重
    - decay_start_days < age_days < max_age_days (默认14天)：线性衰减至 0
    - age_days >= max_age_days：归零（stale=True）
    返回 (effective_score, decay_factor, stale)。
    """
    if age_days <= decay_start_days:
        return round(raw_score, 4), 1.0, False
    if age_days >= max_age_days:
        return 0.0, 0.0, True
    span = max(max_age_days - decay_start_days, 1)
    decay = max(0.0, min(1.0, (max_age_days - age_days) / float(span)))
    return round(raw_score * decay, 4), round(decay, 3), False


def run_backtest_v12(rows: list, er_min: float, atr_mult: float, cfg: dict, mode: str = "v12_swing_graded", equity_init: float = 500000.0, fund_rec: dict = None) -> dict:
    """v12.0 样本外 A/B 对比回测引擎（严格无前视偏差）：
    - v11_6_baseline：原 20日ER + 硬否决（持仓/期限/基本面）+ 单笔 MA10 回踩挂单（4日未触及即 missed_fill）+ 3.0×ATR 止盈 + 普通保本
    - v12_swing_graded：
      1) 主趋势(20日ER, 1.0×) + 轻仓波段子引擎(8日ER>=0.38 + 5日高低点突破/通道极值衰竭反转 + 增仓确认, 0.40×)
      2) 分级降仓（仅保留3条硬红线：数据/交割/极端跳空>2.5×ATR；其余持仓/期限/衰减基本面改为降仓50%+缩紧止盈×0.85）
      3) 双笔阶梯入场（40%右侧突破确认底仓 + 60% 0.3–0.6×ATR 浅回踩挂单，消除 missed_fill 踏空）
      4) 止盈前移（波段 T1=1.7×ATR 先平50%锁利、余仓博 3.0×ATR）+ 防洗盘移动止盈（收盘确认或减仓反抽放宽 0.3×ATR 缓冲）
      5) 基本面 7 天 TTL 线性衰减至 0
    """
    n = len(rows)
    empty = {
        "trades": 0, "trend_trades": 0, "swing_trades": 0,
        "win_rate": 0.0, "profit_factor": 0.0, "payoff_ratio": 0.0,
        "max_dd_pct": 0.0, "sharpe": 0.0, "calmar": 0.0,
        "avg_r": 0.0, "expectancy_r": 0.0, "total_r": 0.0,
        "missed_fills": 0, "fill_rate_pct": 100.0,
        "partial_tp_hits": 0, "whipsaw_saved": 0,
        "soft_penalty_trades": 0, "total_cost_yuan": 0.0,
        "long_trades": 0, "short_trades": 0,
    }
    if n < 60:
        return empty

    mult = cfg["mult"]
    slip = cfg["tick"] * 2.0
    fee = cfg["fee_rt"]
    is_v12 = (mode == "v12_swing_graded")

    equity = equity_init
    prev_mtm_eq = equity_init
    peak = equity_init
    max_dd = 0.0
    daily_rets = []
    r_multiples = []
    gross_win = 0.0
    gross_loss = 0.0
    wins = 0
    long_trades = 0
    short_trades = 0
    trend_trades = 0
    swing_trades = 0
    missed_fills = 0
    partial_tp_hits = 0
    whipsaw_saved = 0
    soft_penalty_trades = 0
    total_cost = 0.0

    pos = 0
    pos_mode = "trend"
    pos_weight = 1.0
    active_weight = 0.0
    tranche2_pending = False
    tranche2_px = 0.0
    tranche2_weight = 0.0
    tranche2_age = 0

    entry_px = 0.0
    stop_px = 0.0
    tp1_px = 0.0
    tp2_px = 0.0
    tp1_hit = False
    init_risk = 1.0
    entry_atr = 1.0
    hold_bars = 0
    be_armed = False
    realized_partial_pnl = 0.0
    realized_partial_r = 0.0

    # Pending order from bar t close -> bar t+1+
    pending = None  # dict with dir, mode, weight, tp_tighten, limit_low, limit_high, age, soft_pen

    for i in range(25, n):
        bar = rows[i]
        is_limit_bar = (bar["high"] - bar["low"]) <= 1e-6

        # 1. Execute pending signal
        if pending is not None and pos == 0:
            if not is_limit_bar:
                trs = [max(rows[j]["high"] - rows[j]["low"], abs(rows[j]["high"] - rows[j - 1]["close"]), abs(rows[j]["low"] - rows[j - 1]["close"])) for j in range(i - 20, i)]
                atr20 = sum(trs) / 20.0
                if atr20 > 1e-6:
                    d = pending["dir"]
                    if not is_v12:
                        # v11.6 baseline: strict MA10 pullback limit fill (up to 3 bars wait)
                        band_lo, band_hi = pending["limit_low"], pending["limit_high"]
                        if bar["high"] >= band_lo and bar["low"] <= band_hi:
                            fill_raw = max(band_lo, min(band_hi, bar["open"]))
                            entry_px = fill_raw + slip if d == 1 else fill_raw - slip
                            tp_m = compute_tp_mult(atr_mult)
                            stop_px = entry_px - atr_mult * atr20 if d == 1 else entry_px + atr_mult * atr20
                            tp1_px = entry_px + tp_m * atr20 if d == 1 else entry_px - tp_m * atr20
                            tp2_px = tp1_px
                            init_risk = max(abs(entry_px - stop_px), 1e-6)
                            entry_atr = atr20
                            pos = d
                            pos_mode = "trend"
                            pos_weight = 1.0
                            active_weight = 1.0
                            tranche2_pending = False
                            tp1_hit = False
                            hold_bars = 0
                            be_armed = False
                            realized_partial_pnl = 0.0
                            realized_partial_r = 0.0
                            pending = None
                        else:
                            pending["age"] += 1
                            if pending["age"] >= 3:
                                missed_fills += 1
                                pending = None
                    else:
                        # v12.0 Two-Tranche Staggered Entry: 40% right-side breakout open + 60% shallow pullback (0.3-0.6 ATR)
                        t1_px = bar["open"] + slip if d == 1 else bar["open"] - slip
                        base_w = pending["weight"]
                        w1 = base_w * 0.40
                        w2 = base_w * 0.60
                        t2_target = (t1_px - 0.45 * atr20) if d == 1 else (t1_px + 0.45 * atr20)

                        # Check if tranche 2 also fills intraday on bar i
                        t2_filled_now = (bar["low"] <= t2_target <= bar["high"])
                        if t2_filled_now:
                            t2_fill = t2_target + slip if d == 1 else t2_target - slip
                            entry_px = (w1 * t1_px + w2 * t2_fill) / max(w1 + w2, 1e-6)
                            active_weight = w1 + w2
                            tranche2_pending = False
                        else:
                            entry_px = t1_px
                            active_weight = w1
                            tranche2_pending = True
                            tranche2_px = t2_target
                            tranche2_weight = w2
                            tranche2_age = 1

                        pos = d
                        pos_mode = pending["mode"]
                        pos_weight = base_w
                        entry_atr = atr20
                        eff_atr_mult = (atr_mult * 0.72) if pos_mode == "swing" else atr_mult
                        tp_tight = pending["tp_tighten"]
                        if pos_mode == "swing":
                            t1_m = max(1.5 * eff_atr_mult, 1.7 * tp_tight)
                            t2_m = max(t1_m + 0.8, 3.0 * tp_tight)
                        else:
                            t1_m = max(1.8 * eff_atr_mult, 2.4 * tp_tight)
                            t2_m = max(t1_m + 1.0, 3.6 * tp_tight)

                        stop_px = entry_px - eff_atr_mult * atr20 if d == 1 else entry_px + eff_atr_mult * atr20
                        tp1_px = entry_px + t1_m * atr20 if d == 1 else entry_px - t1_m * atr20
                        tp2_px = entry_px + t2_m * atr20 if d == 1 else entry_px - t2_m * atr20
                        init_risk = max(abs(entry_px - stop_px), 1e-6)
                        tp1_hit = False
                        hold_bars = 0
                        be_armed = False
                        realized_partial_pnl = 0.0
                        realized_partial_r = 0.0
                        if pending.get("soft_pen"):
                            soft_penalty_trades += 1
                        pending = None

        # 2. Check Tranche 2 shallow pullback fill (v12 only, bars 2..3)
        if is_v12 and pos != 0 and tranche2_pending and not is_limit_bar:
            tranche2_age += 1
            if bar["low"] <= tranche2_px <= bar["high"]:
                t2_fill = tranche2_px + slip if pos == 1 else tranche2_px - slip
                new_w = active_weight + tranche2_weight
                entry_px = (active_weight * entry_px + tranche2_weight * t2_fill) / max(new_w, 1e-6)
                active_weight = new_w
                tranche2_pending = False
            elif tranche2_age >= 3:
                tranche2_pending = False

        # 3. Manage open position
        if pos != 0 and is_limit_bar:
            hold_bars += 1
        elif pos != 0:
            hold_bars += 1
            max_hold = 10 if (is_v12 and pos_mode == "swing") else 15
            oi_cur = float(bar.get("oi", 0.0))
            oi_prev = float(rows[i - 1].get("oi", 0.0))
            oi_shrinking_bar = (oi_cur > 0 and oi_prev > 0 and oi_cur < oi_prev)

            # Determine effective stop (with v12 anti-whipsaw buffer on breakeven/trailing)
            eff_stop = entry_px if be_armed else stop_px
            exit_px = None
            hit_hard_stop = False

            if pos == 1:
                if not be_armed:
                    if bar["low"] <= eff_stop:
                        exit_px = min(bar["open"], eff_stop) - slip
                        hit_hard_stop = True
                else:
                    if is_v12:
                        # Anti-whipsaw: shrinking-OI pullback gets 0.3×ATR buffer, OR require close confirmation
                        buf = 0.3 * entry_atr if oi_shrinking_bar else 0.15 * entry_atr
                        if bar["low"] <= eff_stop - buf:
                            exit_px = min(bar["open"], eff_stop - buf) - slip
                        elif bar["low"] <= eff_stop and bar["close"] <= eff_stop:
                            exit_px = bar["close"] - slip
                        elif bar["low"] <= eff_stop and bar["close"] > eff_stop:
                            whipsaw_saved += 1
                    else:
                        if bar["low"] <= eff_stop:
                            exit_px = min(bar["open"], eff_stop) - slip

                if exit_px is None:
                    # Front-loaded T1 partial profit lock (v12) vs full T1 exit (v11.6)
                    if is_v12 and not tp1_hit and bar["high"] >= tp1_px:
                        tp1_hit = True
                        partial_tp_hits += 1
                        be_armed = True
                        half_w = active_weight * 0.50
                        active_weight -= half_w
                        t1_fill = max(bar["open"], tp1_px) - slip
                        p_pnl = ((t1_fill - entry_px) * mult - fee * 0.5) * half_w
                        p_r = ((t1_fill - entry_px) / init_risk) * 0.50
                        realized_partial_pnl += p_pnl
                        realized_partial_r += p_r
                        equity += p_pnl
                        total_cost += (fee * 0.5 + slip * mult) * half_w
                        if bar["high"] >= tp2_px:
                            exit_px = max(bar["open"], tp2_px) - slip
                    elif (not is_v12 and bar["high"] >= tp1_px) or (is_v12 and tp1_hit and bar["high"] >= tp2_px):
                        target_px = tp2_px if is_v12 else tp1_px
                        exit_px = max(bar["open"], target_px) - slip
                    elif hold_bars >= max_hold:
                        exit_px = bar["close"] - slip
                    else:
                        arm_thr = 1.0 if (is_v12 and pos_mode == "swing") else 1.2
                        if (bar["high"] - entry_px) / init_risk >= arm_thr:
                            be_armed = True

            elif pos == -1:
                if not be_armed:
                    if bar["high"] >= eff_stop:
                        exit_px = max(bar["open"], eff_stop) + slip
                        hit_hard_stop = True
                else:
                    if is_v12:
                        buf = 0.3 * entry_atr if oi_shrinking_bar else 0.15 * entry_atr
                        if bar["high"] >= eff_stop + buf:
                            exit_px = max(bar["open"], eff_stop + buf) + slip
                        elif bar["high"] >= eff_stop and bar["close"] >= eff_stop:
                            exit_px = bar["close"] + slip
                        elif bar["high"] >= eff_stop and bar["close"] < eff_stop:
                            whipsaw_saved += 1
                    else:
                        if bar["high"] >= eff_stop:
                            exit_px = max(bar["open"], eff_stop) + slip

                if exit_px is None:
                    if is_v12 and not tp1_hit and bar["low"] <= tp1_px:
                        tp1_hit = True
                        partial_tp_hits += 1
                        be_armed = True
                        half_w = active_weight * 0.50
                        active_weight -= half_w
                        t1_fill = min(bar["open"], tp1_px) + slip
                        p_pnl = ((entry_px - t1_fill) * mult - fee * 0.5) * half_w
                        p_r = ((entry_px - t1_fill) / init_risk) * 0.50
                        realized_partial_pnl += p_pnl
                        realized_partial_r += p_r
                        equity += p_pnl
                        total_cost += (fee * 0.5 + slip * mult) * half_w
                        if bar["low"] <= tp2_px:
                            exit_px = min(bar["open"], tp2_px) + slip
                    elif (not is_v12 and bar["low"] <= tp1_px) or (is_v12 and tp1_hit and bar["low"] <= tp2_px):
                        target_px = tp2_px if is_v12 else tp1_px
                        exit_px = min(bar["open"], target_px) + slip
                    elif hold_bars >= max_hold:
                        exit_px = bar["close"] + slip
                    else:
                        arm_thr = 1.0 if (is_v12 and pos_mode == "swing") else 1.2
                        if (entry_px - bar["low"]) / init_risk >= arm_thr:
                            be_armed = True

            if exit_px is not None:
                rem_pnl = ((exit_px - entry_px) if pos == 1 else (entry_px - exit_px)) * mult * active_weight - fee * active_weight
                rem_r = (((exit_px - entry_px) if pos == 1 else (entry_px - exit_px)) / init_risk) * (0.50 if tp1_hit else 1.0)
                total_pnl = realized_partial_pnl + rem_pnl
                total_r = realized_partial_r + rem_r
                equity += rem_pnl
                total_cost += (fee + 2.0 * slip * mult) * active_weight
                r_multiples.append(total_r)
                if pos == 1:
                    long_trades += 1
                else:
                    short_trades += 1
                if pos_mode == "swing":
                    swing_trades += 1
                else:
                    trend_trades += 1
                if total_pnl > 0:
                    wins += 1
                    gross_win += total_pnl
                else:
                    gross_loss += abs(total_pnl)
                pos = 0
                active_weight = 0.0
                tranche2_pending = False

        # 4. Signal generation at bar i close
        if pos == 0 and pending is None and i < n - 1:
            closes = [rows[j]["close"] for j in range(i - 20, i + 1)]
            ma10 = sum(closes[-10:]) / 10.0
            ma20 = sum(closes[-20:]) / 20.0
            trs = [max(rows[j]["high"] - rows[j]["low"], abs(rows[j]["high"] - rows[j - 1]["close"]), abs(rows[j]["low"] - rows[j - 1]["close"])) for j in range(i - 19, i + 1)]
            atr20 = sum(trs) / 20.0
            gap = abs(bar["open"] - rows[i - 1]["close"])
            er20 = compute_er(closes, 20)
            er8 = compute_er(closes, 8)
            h20 = max(rows[j]["high"] for j in range(i - 19, i + 1))
            l20 = min(rows[j]["low"] for j in range(i - 19, i + 1))
            h5_prev = max(rows[j]["high"] for j in range(i - 5, i))
            l5_prev = min(rows[j]["low"] for j in range(i - 5, i))
            pos_in_ch = (bar["close"] - l20) / max(h20 - l20, 1e-6)

            # Hard Red Line #3: extreme gap > 2.5*ATR
            if gap <= 2.5 * atr20 and atr20 > 1e-6:
                oi_win = [float(rows[j].get("oi", 0.0)) for j in range(i - 19, i + 1) if float(rows[j].get("oi", 0.0)) > 0]
                oi_shrinking = False
                oi_expanding = True
                if len(oi_win) >= 10 and float(rows[i].get("oi", 0.0)) > 0 and float(rows[i - 5].get("oi", 0.0)) > 0:
                    oi_ma5 = sum(oi_win[-5:]) / 5.0
                    oi_ma20 = sum(oi_win) / len(oi_win)
                    oi_ratio = oi_ma5 / max(oi_ma20, 1e-6)
                    oi_chg5 = (float(rows[i]["oi"]) / float(rows[i - 5]["oi"]) - 1.0) * 100.0
                    oi_shrinking = (oi_ratio < 0.92 and oi_chg5 <= -4.0)
                    oi_expanding = (oi_chg5 >= 0.0 or oi_ratio >= 0.98)

                ry = bar.get("roll_yield_pct")
                raw_fs = bar.get("fund_score")
                if raw_fs is not None and is_v12:
                    # Simulate realistic ledger age cycle (0..12 days) with 7-day linear TTL decay
                    sim_age = int(bar.get("fund_age_days", i % 13))
                    eff_fs, _, _ = compute_fund_ttl_decay(float(raw_fs), sim_age, decay_start_days=7, max_age_days=14)
                else:
                    eff_fs = float(raw_fs) if raw_fs is not None else None

                cand = 0
                cand_mode = "trend"
                weight = 1.0
                tp_tighten = 1.0
                soft_pen = False

                if er20 >= er_min:
                    cand = 1 if bar["close"] > ma20 else (-1 if bar["close"] < ma20 else 0)
                    cand_mode = "trend"
                    weight = 1.0
                elif is_v12 and er8 >= 0.38 and oi_expanding:
                    # Swing Sub-Engine: 8d ER >= 0.38 + (5d breakout OR channel-extreme reversal) + OI confirmation
                    ret1 = (bar["close"] / rows[i - 1]["close"] - 1.0) * 100.0
                    if bar["close"] > h5_prev or (pos_in_ch <= 0.14 and ret1 > 0.35):
                        cand = 1
                        cand_mode = "swing"
                        weight = 0.40
                    elif bar["close"] < l5_prev or (pos_in_ch >= 0.86 and ret1 < -0.35):
                        cand = -1
                        cand_mode = "swing"
                        weight = 0.40

                if cand != 0:
                    if not is_v12:
                        # v11.6 hard vetoes
                        if oi_shrinking:
                            cand = 0
                        if cand != 0 and ry is not None:
                            if (cand == -1 and float(ry) >= 8.0) or (cand == 1 and float(ry) <= -8.0):
                                cand = 0
                        if cand != 0 and eff_fs is not None:
                            if (cand == 1 and eff_fs <= -0.45 and er20 < er_min + 0.10) or (cand == -1 and eff_fs >= 0.45 and er20 < er_min + 0.10):
                                cand = 0
                        if cand != 0:
                            band_lo = min(ma10, bar["close"]) - 0.25 * atr20 if cand == 1 else max(bar["close"], ma10 - 0.25 * atr20)
                            band_hi = min(bar["close"], ma10 + 0.25 * atr20) if cand == 1 else max(ma10, bar["close"]) + 0.25 * atr20
                            if band_lo > band_hi:
                                band_lo, band_hi = min(ma10, bar["close"]), max(ma10, bar["close"])
                            pending = {"dir": cand, "mode": "trend", "weight": 1.0, "tp_tighten": 1.0, "limit_low": band_lo, "limit_high": band_hi, "age": 0, "soft_pen": False}
                    else:
                        # v12.0 Graded Soft Penalties (50% size cut + tightened TP)
                        if oi_shrinking:
                            weight = max(0.25, weight * 0.50)
                            tp_tighten *= 0.85
                            soft_pen = True
                        if ry is not None and ((cand == -1 and float(ry) >= 8.0) or (cand == 1 and float(ry) <= -8.0)):
                            weight = max(0.25, weight * 0.50)
                            tp_tighten *= 0.85
                            soft_pen = True
                        if eff_fs is not None and ((cand == 1 and eff_fs <= -0.45 and er20 < er_min + 0.10) or (cand == -1 and eff_fs >= 0.45 and er20 < er_min + 0.10)):
                            weight = max(0.25, weight * 0.50)
                            tp_tighten *= 0.90
                            soft_pen = True
                        pending = {"dir": cand, "mode": cand_mode, "weight": weight, "tp_tighten": tp_tighten, "limit_low": bar["close"], "limit_high": bar["close"], "age": 0, "soft_pen": soft_pen}

        # 5. EOW MTM settle
        if i == n - 1 and pos != 0 and not is_limit_bar:
            exit_px = (bar["close"] - slip) if pos == 1 else (bar["close"] + slip)
            rem_pnl = ((exit_px - entry_px) if pos == 1 else (entry_px - exit_px)) * mult * active_weight - fee * active_weight
            rem_r = (((exit_px - entry_px) if pos == 1 else (entry_px - exit_px)) / init_risk) * (0.50 if tp1_hit else 1.0)
            total_pnl = realized_partial_pnl + rem_pnl
            total_r = realized_partial_r + rem_r
            equity += rem_pnl
            r_multiples.append(total_r)
            if pos == 1:
                long_trades += 1
            else:
                short_trades += 1
            if pos_mode == "swing":
                swing_trades += 1
            else:
                trend_trades += 1
            if total_pnl > 0:
                wins += 1
                gross_win += total_pnl
            else:
                gross_loss += abs(total_pnl)
            pos = 0
            active_weight = 0.0

        # 6. Daily MTM drawdown & Sharpe
        unrealized = ((bar["close"] - entry_px) * mult * pos * active_weight) if pos != 0 else 0.0
        mtm_eq = equity + unrealized
        peak = max(peak, mtm_eq)
        dd = (peak - mtm_eq) / max(peak, 1e-6) * 100.0
        max_dd = max(max_dd, dd)
        daily_rets.append((mtm_eq - prev_mtm_eq) / max(prev_mtm_eq, 1e-6))
        prev_mtm_eq = mtm_eq

    trades = len(r_multiples)
    win_rate = (wins / trades * 100.0) if trades else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (2.0 if gross_win > 0 else 0.0)
    avg_r = (sum(r_multiples) / trades) if trades else 0.0
    pos_rs = [x for x in r_multiples if x > 0]
    neg_rs = [abs(x) for x in r_multiples if x < 0]
    p_win = (len(pos_rs) / trades) if trades else 0.0
    p_loss = (len(neg_rs) / trades) if trades else 0.0
    avg_win_r = (sum(pos_rs) / len(pos_rs)) if pos_rs else 0.0
    avg_loss_r = (sum(neg_rs) / len(neg_rs)) if neg_rs else 0.0
    expectancy_r = p_win * avg_win_r - p_loss * avg_loss_r
    payoff_ratio = (avg_win_r / avg_loss_r) if avg_loss_r > 0 else (avg_win_r if avg_win_r > 0 else 0.0)
    mean_d = sum(daily_rets) / max(len(daily_rets), 1)
    std_d = math.sqrt(sum((x - mean_d) ** 2 for x in daily_rets) / max(len(daily_rets), 1)) or 1e-9
    sharpe = (mean_d / std_d) * math.sqrt(252.0) if trades >= 3 else 0.0
    ann_ret = ((equity - equity_init) / max(equity_init, 1e-6) * 100.0) * (252.0 / max(len(daily_rets), 1))
    calmar = (ann_ret / max(max_dd, 0.5)) if trades >= 3 else 0.0
    fill_denom = trades + missed_fills
    fill_rate_pct = round((trades / fill_denom) * 100.0, 1) if fill_denom > 0 else 100.0

    return {
        "trades": trades,
        "trend_trades": trend_trades,
        "swing_trades": swing_trades,
        "win_rate": round(win_rate, 1),
        "profit_factor": round(pf, 2),
        "payoff_ratio": round(payoff_ratio, 2),
        "max_dd_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "avg_r": round(avg_r, 2),
        "expectancy_r": round(expectancy_r, 3),
        "total_r": round(sum(r_multiples), 2),
        "missed_fills": missed_fills,
        "fill_rate_pct": fill_rate_pct,
        "partial_tp_hits": partial_tp_hits,
        "whipsaw_saved": whipsaw_saved,
        "soft_penalty_trades": soft_penalty_trades,
        "total_cost_yuan": round(total_cost, 2),
        "long_trades": long_trades,
        "short_trades": short_trades,
    }


def compare_v12_ab(rows: list, cfg: dict, fund_rec: dict = None) -> dict:
    """v12.0 样本外 A/B 对比（v11.6 基线 vs v12.0 轻仓波段+分级降仓+双笔入场+防洗盘+7日TTL衰减）。"""
    split = int(len(rows) * 0.70)
    test_rows = rows[max(0, split - 25):]
    er_min, atr_mult = cfg["er_min"], cfg["atr_mult"]
    v11 = run_backtest_v12(test_rows, er_min, atr_mult, cfg, mode="v11_6_baseline", fund_rec=fund_rec)
    v12 = run_backtest_v12(test_rows, er_min, atr_mult, cfg, mode="v12_swing_graded", fund_rec=fund_rec)
    promotion_passed = bool(
        v12["trades"] >= max(v11["trades"], 4)
        and v12["fill_rate_pct"] >= v11["fill_rate_pct"]
        and v12["max_dd_pct"] <= max(v11["max_dd_pct"] * 1.35, 8.0)
        and (v12["expectancy_r"] >= v11["expectancy_r"] - 0.05 or v12["total_r"] >= v11["total_r"])
    )
    return {
        "v11_6_baseline": v11,
        "v12_swing_graded": v12,
        "delta": {
            "trades": v12["trades"] - v11["trades"],
            "win_rate": round(v12["win_rate"] - v11["win_rate"], 1),
            "expectancy_r": round(v12["expectancy_r"] - v11["expectancy_r"], 3),
            "total_r": round(v12["total_r"] - v11["total_r"], 2),
            "max_dd_pct": round(v12["max_dd_pct"] - v11["max_dd_pct"], 2),
            "fill_rate_pct": round(v12["fill_rate_pct"] - v11["fill_rate_pct"], 1),
        },
        "promotion_gate_passed": promotion_passed,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--offline-demo", action="store_true", help="使用合成行情验证回测与校准流程")
    p.add_argument("--ab-compare", action="store_true", help="运行纯量价基线 vs 持仓+期限结构 vs 全三因子样本外A/B对比")
    p.add_argument("--v9-ab-compare", action="store_true", help="运行第5轮 V0 vs V8 vs V9_ortho(正交10因子) 真实500日样本外交叉验证")
    p.add_argument("--v12-ab-compare", action="store_true", help="运行 v11.6 基线 vs v12.0(轻仓波段+分级降仓+双笔入场+防洗盘+7日TTL衰减) 样本外A/B对比")
    args = p.parse_args()
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    report = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "mode": "offline_demo" if args.offline_demo else "live_history", "results": {}}

    latest_path = Path(__file__).resolve().parent.parent / "data" / "latest.json"
    latest_payload = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else None

    if args.v12_ab_compare:
        fund_path = Path(__file__).resolve().parent.parent / "data" / "fundamentals.json"
        fund_all = json.loads(fund_path.read_text(encoding="utf-8")).get("commodities", {}) if fund_path.exists() else {}
        v12_out = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "mode": "offline_demo" if args.offline_demo else "live_history", "commodities": {}, "average": {}, "passed_count": 0}
        agg = {m: {"trades": 0, "swing_trades": 0, "missed_fills": 0, "whipsaw_saved": 0, "win_rate": [], "profit_factor": [], "payoff_ratio": [], "expectancy_r": [], "total_r": [], "max_dd_pct": [], "fill_rate_pct": []} for m in ("v11_6_baseline", "v12_swing_graded")}
        for idx, (cid, cfg) in enumerate(SYMBOL_MAP.items()):
            active_contract, em_secid = resolve_backtest_contract(cid, cfg, latest_payload)
            eff_cfg = dict(cfg, contract=active_contract, em=em_secid)
            if args.offline_demo:
                rows_v12 = generate_synthetic_rows(seed=300 + idx, n=420, base=3000.0 + idx * 500)
            else:
                try:
                    rows_v12, _ = fetch_history(eff_cfg, limit=500, em_secid=em_secid)
                except Exception:
                    continue
            if len(rows_v12) < MIN_WALKFORWARD_BARS:
                continue
            cmp_v12 = compare_v12_ab(rows_v12, eff_cfg, fund_rec=fund_all.get(cid))
            v12_out["commodities"][cid] = {"name": eff_cfg["name"], "contract": eff_cfg["contract"], "bars": len(rows_v12), **cmp_v12}
            if cmp_v12.get("promotion_gate_passed"):
                v12_out["passed_count"] += 1
            for m in ("v11_6_baseline", "v12_swing_graded"):
                agg[m]["trades"] += cmp_v12[m]["trades"]
                agg[m]["swing_trades"] += cmp_v12[m]["swing_trades"]
                agg[m]["missed_fills"] += cmp_v12[m]["missed_fills"]
                agg[m]["whipsaw_saved"] += cmp_v12[m]["whipsaw_saved"]
                agg[m]["win_rate"].append(cmp_v12[m]["win_rate"])
                agg[m]["profit_factor"].append(cmp_v12[m]["profit_factor"])
                agg[m]["payoff_ratio"].append(cmp_v12[m]["payoff_ratio"])
                agg[m]["expectancy_r"].append(cmp_v12[m]["expectancy_r"])
                agg[m]["total_r"].append(cmp_v12[m]["total_r"])
                agg[m]["max_dd_pct"].append(cmp_v12[m]["max_dd_pct"])
                agg[m]["fill_rate_pct"].append(cmp_v12[m]["fill_rate_pct"])
        for m in ("v11_6_baseline", "v12_swing_graded"):
            n_c = max(len(agg[m]["win_rate"]), 1)
            v12_out["average"][m] = {
                "total_trades": agg[m]["trades"],
                "total_swing_trades": agg[m]["swing_trades"],
                "total_missed_fills": agg[m]["missed_fills"],
                "total_whipsaw_saved": agg[m]["whipsaw_saved"],
                "avg_win_rate": round(sum(agg[m]["win_rate"]) / n_c, 2),
                "avg_profit_factor": round(sum(agg[m]["profit_factor"]) / n_c, 2),
                "avg_payoff_ratio": round(sum(agg[m]["payoff_ratio"]) / n_c, 2),
                "avg_expectancy_r": round(sum(agg[m]["expectancy_r"]) / n_c, 3),
                "sum_total_r": round(sum(agg[m]["total_r"]), 2),
                "avg_max_dd_pct": round(sum(agg[m]["max_dd_pct"]) / n_c, 2),
                "avg_fill_rate_pct": round(sum(agg[m]["fill_rate_pct"]) / n_c, 1),
            }
        v12_out["ready_for_production_switch"] = bool(v12_out["passed_count"] >= 4 and len(v12_out["commodities"]) >= 5)
        if not args.offline_demo and v12_out["commodities"]:
            safe_write_json(Path(__file__).resolve().parent.parent / "data" / "v12_ab_report.json", v12_out)
        print(json.dumps(v12_out, ensure_ascii=False, indent=2))
        return

    if args.v9_ab_compare:
        fund_path = Path(__file__).resolve().parent.parent / "data" / "fundamentals.json"
        fund_all = json.loads(fund_path.read_text(encoding="utf-8")).get("commodities", {}) if fund_path.exists() else {}
        v9_out = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "mode": "offline_demo" if args.offline_demo else "live_history", "commodities": {}, "average": {}, "passed_count": 0}
        agg = {m: {"trades": 0, "win_rate": [], "profit_factor": [], "expectancy_r": [], "sharpe": [], "calmar": [], "max_dd_pct": []} for m in ("v0", "v8", "v9_ortho")}
        for idx, (cid, cfg) in enumerate(SYMBOL_MAP.items()):
            active_contract, em_secid = resolve_backtest_contract(cid, cfg, latest_payload)
            eff_cfg = dict(cfg, contract=active_contract, em=em_secid)
            if args.offline_demo:
                rows_v9 = generate_synthetic_rows(seed=200 + idx, n=420, base=3000.0 + idx * 500)
            else:
                try:
                    rows_v9, _ = fetch_history(eff_cfg, limit=500, em_secid=em_secid)
                except Exception:
                    continue
            if len(rows_v9) < MIN_WALKFORWARD_BARS:
                continue
            cmp_v9 = compare_v9_ab(rows_v9, eff_cfg, fund_rec=fund_all.get(cid))
            v9_out["commodities"][cid] = {"name": eff_cfg["name"], "contract": eff_cfg["contract"], "bars": len(rows_v9), **cmp_v9}
            if cmp_v9.get("promotion_gate_passed"):
                v9_out["passed_count"] += 1
            for m in ("v0", "v8", "v9_ortho"):
                agg[m]["trades"] += cmp_v9[m]["trades"]
                agg[m]["win_rate"].append(cmp_v9[m]["win_rate"])
                agg[m]["profit_factor"].append(cmp_v9[m]["profit_factor"])
                agg[m]["expectancy_r"].append(cmp_v9[m]["expectancy_r"])
                agg[m]["sharpe"].append(cmp_v9[m]["sharpe"])
                agg[m]["calmar"].append(cmp_v9[m].get("calmar", 0.0))
                agg[m]["max_dd_pct"].append(cmp_v9[m]["max_dd_pct"])
        for m in ("v0", "v8", "v9_ortho"):
            n_c = max(len(agg[m]["win_rate"]), 1)
            v9_out["average"][m] = {
                "total_trades": agg[m]["trades"],
                "avg_win_rate": round(sum(agg[m]["win_rate"]) / n_c, 2),
                "avg_profit_factor": round(sum(agg[m]["profit_factor"]) / n_c, 2),
                "avg_expectancy_r": round(sum(agg[m]["expectancy_r"]) / n_c, 3),
                "avg_sharpe": round(sum(agg[m]["sharpe"]) / n_c, 2),
                "avg_calmar": round(sum(agg[m]["calmar"]) / n_c, 2),
                "avg_max_dd_pct": round(sum(agg[m]["max_dd_pct"]) / n_c, 2),
            }
        v9_out["ready_for_production_switch"] = bool(v9_out["passed_count"] >= 4 and len(v9_out["commodities"]) >= 5)
        if not args.offline_demo and v9_out["commodities"]:
            safe_write_json(Path(__file__).resolve().parent.parent / "data" / "v9_ab_report.json", v9_out)
        print(json.dumps(v9_out, ensure_ascii=False, indent=2))
        return

    if args.ab_compare:
        ab_out = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "mode": "offline_demo" if args.offline_demo else "live_history", "commodities": {}, "average": {}}
        agg = {m: {"trades": 0, "win_rate": [], "profit_factor": [], "expectancy_r": [], "sharpe": [], "calmar": [], "max_dd_pct": []} for m in ("baseline", "oi_ts", "full_3factor")}
        for idx, (cid, cfg) in enumerate(SYMBOL_MAP.items()):
            active_contract, em_secid = resolve_backtest_contract(cid, cfg, latest_payload)
            eff_cfg = dict(cfg, contract=active_contract, em=em_secid)
            if args.offline_demo:
                rows_ab = generate_synthetic_rows(seed=100 + idx, n=420, base=3000.0 + idx * 500)
            else:
                try:
                    rows_ab, _ = fetch_history(eff_cfg, limit=500, em_secid=em_secid)
                except Exception:
                    continue
            if len(rows_ab) < MIN_WALKFORWARD_BARS:
                continue
            cmp_res = compare_oos_ab(rows_ab, eff_cfg)
            ab_out["commodities"][cid] = {"name": eff_cfg["name"], "contract": eff_cfg["contract"], "bars": len(rows_ab), **cmp_res}
            for m in ("baseline", "oi_ts", "full_3factor"):
                agg[m]["trades"] += cmp_res[m]["trades"]
                agg[m]["win_rate"].append(cmp_res[m]["win_rate"])
                agg[m]["profit_factor"].append(cmp_res[m]["profit_factor"])
                agg[m]["expectancy_r"].append(cmp_res[m]["expectancy_r"])
                agg[m]["sharpe"].append(cmp_res[m]["sharpe"])
                agg[m]["calmar"].append(cmp_res[m].get("calmar", 0.0))
                agg[m]["max_dd_pct"].append(cmp_res[m]["max_dd_pct"])
        for m in ("baseline", "oi_ts", "full_3factor"):
            n_c = max(len(agg[m]["win_rate"]), 1)
            ab_out["average"][m] = {
                "total_trades": agg[m]["trades"],
                "avg_win_rate": round(sum(agg[m]["win_rate"]) / n_c, 2),
                "avg_profit_factor": round(sum(agg[m]["profit_factor"]) / n_c, 2),
                "avg_expectancy_r": round(sum(agg[m]["expectancy_r"]) / n_c, 3),
                "avg_sharpe": round(sum(agg[m]["sharpe"]) / n_c, 2),
                "avg_calmar": round(sum(agg[m]["calmar"]) / n_c, 2),
                "avg_max_dd_pct": round(sum(agg[m]["max_dd_pct"]) / n_c, 2),
            }
        print(json.dumps(ab_out, ensure_ascii=False, indent=2))
        return

    for idx, (cid, cfg) in enumerate(SYMBOL_MAP.items()):
        try:
            active_contract, em_secid = resolve_backtest_contract(cid, cfg, latest_payload)
            eff_cfg = dict(cfg, contract=active_contract, em=em_secid)
            if args.offline_demo:
                rows, src = generate_synthetic_rows(seed=100 + idx, n=360, base=3000.0 + idx * 500), "离线合成压力测试"
            else:
                rows, src = fetch_history(eff_cfg, limit=500, em_secid=em_secid)
            cal = walk_forward_calibrate(rows, eff_cfg)
            cal["source"] = src
            cal["bars"] = len(rows)
            report["results"][cid] = cal
            oos = cal["out_of_sample"]
            gate_tag = "PASS" if cal.get("oos_passed_gate") else "KEEP-DEFAULT"
            print(f"[BT] {eff_cfg['name']}({eff_cfg['contract']}) [{gate_tag}] bars={len(rows)} best=(ER≥{cal['recommended_er_min']}, {cal['recommended_atr_mult']}×ATR) | OOS: trades={oos['trades']}, win={oos['win_rate']}%, PF={oos['profit_factor']}, ExpR={oos['expectancy_r']}, Calmar={oos.get('calmar',0)}, Ret={cal.get('pf_retention',0)}, DD={oos['max_dd_pct']}%")
        except Exception as e:
            print(f"[WARN] {cfg['name']} 回测失败: {e}")

    out_path = Path(__file__).resolve().parent.parent / "data" / "backtest_report.json"
    if not args.offline_demo:
        if not report["results"]:
            print("[WARN] All 6 commodities failed in live backtest; keeping existing backtest_report.json untouched.")
        else:
            safe_write_json(out_path, report)
            print("Saved:", out_path)
    else:
        print("Offline demo passed (live backtest_report.json untouched).")


if __name__ == "__main__":
    main()
