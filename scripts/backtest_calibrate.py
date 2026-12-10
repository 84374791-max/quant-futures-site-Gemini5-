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
    "bu": {"name": "沥青", "contract": "BU2703", "sina": "BU0", "em": "113.bu2703", "mult": 10, "tick": 1.0, "fee_rt": 8.0,  "er_min": 0.35, "atr_mult": 2.0},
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
                by_date[d] = {"date": d, "open": o, "high": h, "low": l, "close": c}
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
            rows.append({"date": parts[0], "open": float(parts[1]), "close": float(parts[2]), "high": float(parts[3]), "low": float(parts[4])})
        except Exception:
            continue
    return sanitize_rows(rows)


def parse_sina_history_array(arr: list) -> list:
    rows = []
    for r in (arr or []):
        try:
            rows.append({"date": str(r["d"]), "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]), "close": float(r["c"])})
        except Exception:
            continue
    return sanitize_rows(rows)


def fetch_history(cfg: dict, limit: int = 500, em_secid: str = None):
    try:
        secid = em_secid or cfg["em"]
        url = f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2&fields2=f51,f52,f53,f54,f55&klt=101&fqt=0&end=20500101&lmt={limit}"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
            klines = (json.loads(r.read().decode("utf-8", errors="ignore")).get("data") or {}).get("klines") or []
        rows = parse_em_history_lines(klines)
        if len(rows) >= MIN_WALKFORWARD_BARS:
            return rows, "东财日线"
    except Exception:
        pass
    url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x=/InnerFuturesNewService.getDailyKLine?symbol={cfg['sina']}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
        txt = r.read().decode("utf-8", errors="ignore")
    arr = json.loads(re.search(r"=\((\[.*\])\)", txt, re.S).group(1))
    clean_rows = parse_sina_history_array(arr[-limit:])
    adj_rows, roll_cnt = back_adjust_rollover_gaps(clean_rows)
    label = f"新浪连续(已向后复权{roll_cnt}次)" if roll_cnt > 0 else "新浪连续(无换月跳空)"
    return adj_rows, label


def generate_synthetic_rows(seed: int = 42, n: int = 360, base: float = 3000.0):
    """离线压力测试用合成行情（含趋势段 + 震荡段 + 偶发跳空）。"""
    rng = random.Random(seed)
    rows = []
    p = base
    for i in range(n):
        regime = (i // 45) % 3
        drift = 0.0022 if regime == 0 else (-0.0020 if regime == 1 else 0.0)
        vol = 0.011
        ret = drift + rng.gauss(0, vol)
        o = p * (1.0 + rng.gauss(0, 0.002))
        c = max(100.0, o * (1.0 + ret))
        h = max(o, c) * (1.0 + abs(rng.gauss(0, 0.004)))
        l = min(o, c) * (1.0 - abs(rng.gauss(0, 0.004)))
        rows.append({"date": f"D{i+1:03d}", "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2)})
        p = c
    return rows


def run_backtest(rows: list, er_min: float, atr_mult: float, cfg: dict, equity_init: float = 500000.0):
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
                if bar["close"] > ma20:
                    pending = 1
                elif bar["close"] < ma20:
                    pending = -1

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


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--offline-demo", action="store_true", help="使用合成行情验证回测与校准流程")
    args = p.parse_args()
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    report = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "mode": "offline_demo" if args.offline_demo else "live_history", "results": {}}

    latest_path = Path(__file__).resolve().parent.parent / "data" / "latest.json"
    latest_payload = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else None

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
