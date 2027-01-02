#!/usr/bin/env python3
"""独立数理量化期货自动更新引擎 v12.0（主趋势+轻仓波段双引擎 + 分级降仓 + 双笔阶梯入场 + 防洗盘移动止盈 + 7日TTL衰减 + 主力代理映射）
v11.6 新增能力：
1. 主力合约自动换月识别（按交易所主力月份轮动 + 剔除临近交割月合约 + 持仓/成交流动性择优）
2. 换月自动冷却保护（检测到主力切换时标记换月提醒，避免跨月价差污染信号）
3. HTTP 指数退避重试 + 行情新鲜度校验（防止过期 K 线静默误报）
4. 新浪/东财同合约真双源交叉校验（偏差 >0.5% 自动熔断观望）
"""
import argparse, datetime, json, math, os, re, ssl, time, urllib.request
from pathlib import Path

CN_HOLIDAYS = {
    "2026-01-01","2026-01-02","2026-01-03","2026-02-16","2026-02-17","2026-02-18","2026-02-19","2026-02-20",
    "2026-04-04","2026-04-05","2026-04-06","2026-05-01","2026-05-02","2026-05-03","2026-05-04","2026-05-05",
    "2026-06-19","2026-06-20","2026-06-21","2026-09-25","2026-09-26","2026-09-27",
    "2026-10-01","2026-10-02","2026-10-03","2026-10-04","2026-10-05","2026-10-06","2026-10-07",
    "2027-01-01","2027-01-02","2027-01-03",
    "2027-02-05","2027-02-06","2027-02-07","2027-02-08","2027-02-09","2027-02-10","2027-02-11","2027-02-12",
}
MORNING_IDS = ["lh", "jd"]
EVENING_IDS = ["jm", "rb", "bu", "p"]

SYMBOL_MAP = {
    "jm": {"prefix": "JM", "em_mkt": "114", "contract": "JM2705", "roll_months": [1, 5, 9],          "decimals": 1, "mult": 60, "tick": 0.5, "margin_rate": 0.16, "er_min": 0.35, "atr_mult": 2.0, "unit": "元/吨"},
    "rb": {"prefix": "RB", "em_mkt": "113", "contract": "RB2705", "roll_months": [1, 5, 10],         "decimals": 0, "mult": 10, "tick": 1.0, "margin_rate": 0.12, "er_min": 0.35, "atr_mult": 2.0, "unit": "元/吨"},
    "bu": {"prefix": "BU", "em_mkt": "113", "contract": "BU2703", "roll_months": [1, 3, 4, 6, 9, 12],   "decimals": 0, "mult": 10, "tick": 1.0, "margin_rate": 0.18, "er_min": 0.35, "atr_mult": 2.0, "unit": "元/吨"},
    "p":  {"prefix": "P",  "em_mkt": "114", "contract": "P2705",  "roll_months": [1, 5, 9],          "decimals": 0, "mult": 10, "tick": 2.0, "margin_rate": 0.12, "er_min": 0.35, "atr_mult": 2.2, "unit": "元/吨"},
    "lh": {"prefix": "LH", "em_mkt": "114", "contract": "LH2703", "roll_months": [1, 3, 5, 7, 9, 11],"decimals": 0, "mult": 16, "tick": 5.0, "margin_rate": 0.14, "er_min": 0.32, "atr_mult": 1.8, "unit": "元/吨", "sub_contract": "LH2705", "sub_breakout_band": [9750, 9800]},
    "jd": {"prefix": "JD", "em_mkt": "114", "contract": "JD2703", "roll_months": [1, 3, 5, 6, 9],    "decimals": 0, "mult": 10, "tick": 1.0, "margin_rate": 0.12, "er_min": 0.32, "atr_mult": 1.8, "unit": "元/500kg"},
}
CRUDE_CFG = {"prefix": "SC", "em_mkt": "142", "contract": "SC2702", "roll_months": list(range(1, 13))}
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"}



def safe_write_json(target_path: Path, payload: dict):
    """严格 RFC-8259 原子写入（禁止 NaN/Infinity 破坏前端 JSON.parse，防半写损坏）。"""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    tmp_path.replace(target_path)


def is_trading_day(dt: datetime.date) -> bool:
    return dt.weekday() < 5 and dt.strftime("%Y-%m-%d") not in CN_HOLIDAYS



def is_evening_session_active(dt: datetime.date) -> bool:
    """判断当日晚盘是否正常开市（排除非交易日以及次日为法定节假日的“节前无夜盘”日）。"""
    if not is_trading_day(dt):
        return False
    tomorrow = (dt + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    return tomorrow not in CN_HOLIDAYS


def next_trading_day(dt: datetime.date) -> datetime.date:
    """返回 dt 之后的下一个中国国内期货交易日（用于将 21:00 后夜盘准确归属至下一交易日，不覆盖当日15:00官方收盘）。"""
    cur = dt + datetime.timedelta(days=1)
    for _ in range(15):
        if is_trading_day(cur):
            return cur
        cur += datetime.timedelta(days=1)
    return dt + datetime.timedelta(days=1)


def http_get_retry(url: str, retries: int = 2, timeout: int = 12, encoding: str = "utf-8") -> str:
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
                return r.read().decode(encoding, errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.8 * (attempt + 1))
    raise last_err


def generate_candidate_contracts(cfg: dict, ref_date: datetime.date, count: int = 3, min_days_to_delivery: int = 35) -> list:
    """生成未来有效的候选主力合约代码，自动跳过距离交割月首日 ≤min_days_to_delivery 天的临近交割合约。"""
    cands = []
    cutoff = ref_date + datetime.timedelta(days=min_days_to_delivery)
    y = ref_date.year
    for year_offset in (0, 1, 2):
        yr = y + year_offset
        for m in cfg["roll_months"]:
            first_of_delivery = datetime.date(yr, m, 1)
            if first_of_delivery > cutoff:
                code = f"{cfg['prefix']}{yr % 100:02d}{m:02d}"
                cands.append(code)
                if len(cands) >= count:
                    return cands
    return cands or [cfg["contract"]]


def _safe_float(val, default: float = 0.0) -> float:
    """安全解析行情接口数值：兼容东财盘前返回的 '-' / '--' / None / NaN，避免误丢有效持仓合约。"""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, str):
        s = val.strip()
        if not s or s in ("-", "--", "null", "None", "NaN"):
            return default
        val = s
    try:
        num = float(val)
        return num if math.isfinite(num) else default
    except Exception:
        return default


def parse_em_liquidity_payload(data: dict) -> float:
    """从东财单合约行情载荷中安全提取综合流动性分值（OI×1.5 + Vol）。"""
    if not isinstance(data, dict):
        return 0.0
    vol = max(0.0, _safe_float(data.get("f47"), 0.0))
    oi = max(0.0, _safe_float(data.get("f133"), 0.0))
    return oi * 1.5 + vol


def _fetch_em_liquidity(em_mkt: str, contract: str) -> float:
    """获取东财单合约持仓量与成交量综合流动性分值。"""
    secid = f"{em_mkt}.{contract.lower()}"
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields=f47,f133"
    data = (json.loads(http_get_retry(url, retries=1, timeout=8)).get("data") or {})
    return parse_em_liquidity_payload(data)


def parse_sina_liquidity_text(txt: str) -> float:
    """解析新浪期货实时行情响应中的持仓量(索引13)与成交量(索引14)，输出综合流动性分值（OI×1.5 + Vol）。"""
    if not isinstance(txt, str) or '"' not in txt:
        return 0.0
    m = re.search(r'"([^"]+)"', txt)
    if not m:
        return 0.0
    parts = m.group(1).split(",")
    if len(parts) <= 14:
        return 0.0
    oi = max(0.0, _safe_float(parts[13], 0.0))
    vol = max(0.0, _safe_float(parts[14], 0.0))
    return oi * 1.5 + vol


def _fetch_sina_liquidity(contract: str) -> float:
    """获取新浪单合约实时持仓与成交量综合流动性分值，作为东财接口降级备源。"""
    url = f"https://hq.sinajs.cn/list=nf_{contract.upper()}"
    return parse_sina_liquidity_text(http_get_retry(url, retries=1, timeout=8, encoding="gb18030"))


def _fetch_contract_liquidity(em_mkt: str, contract: str) -> float:
    """双源容错流动性查询：优先东财，异常或归零时自动降级新浪实时合约接口。"""
    try:
        liq = _fetch_em_liquidity(em_mkt, contract)
        if liq > 0:
            return liq
    except Exception:
        pass
    try:
        return _fetch_sina_liquidity(contract)
    except Exception:
        return 0.0


def _contract_yymm(code: str) -> int:
    m = re.search(r"(\d{4})$", str(code or "").strip())
    return int(m.group(1)) if m else 0


def should_rollover(prev_contract: str, best_code: str, liq_map: dict, valid_cands: list, hysteresis: float = 1.15) -> bool:
    """换月防抖滞回判断：旧合约进入35天交割禁区时强制换月；严禁向旧月份倒退换月；瞬时零流动性防误切；新合约流动性需领先 ≥15% 才切换。"""
    if not prev_contract or prev_contract == best_code:
        return False
    if prev_contract not in valid_cands:
        return True
    # 严禁从已切换的远月主力倒退回旧月份合约
    prev_ym, best_ym = _contract_yymm(prev_contract), _contract_yymm(best_code)
    if prev_ym > 0 and best_ym > 0 and best_ym < prev_ym:
        return False
    prev_liq = float(liq_map.get(prev_contract, 0.0))
    best_liq = float(liq_map.get(best_code, 0.0))
    if prev_liq <= 0:
        return best_liq >= 5000.0
    return best_liq >= prev_liq * hysteresis


def resolve_active_contract(cfg: dict, prev_contract: str, ref_date: datetime.date, early_roll_ratio: float = 0.70, min_days_to_delivery: int = 40) -> tuple:
    """自动识别主力合约并提前 5-10 天换月：距交割月 ≤40 天强制切换，或次主力流动性达当前主力 70%（且 ≥5万）时提前顺延换月。"""
    cands = generate_candidate_contracts(cfg, ref_date, count=3, min_days_to_delivery=min_days_to_delivery)
    liq_map = {}
    best_code = cands[0]
    best_liq = -1.0
    for code in cands:
        try:
            liq = _fetch_contract_liquidity(cfg["em_mkt"], code)
            liq_map[code] = liq
            if liq > best_liq:
                best_liq = liq
                best_code = code
        except Exception:
            continue
    if best_liq <= 0:
        best_code = prev_contract if prev_contract in cands else cands[0]
        return best_code, bool(prev_contract and prev_contract != best_code)
    if prev_contract in cands:
        prev_ym = _contract_yymm(prev_contract)
        prev_liq = float(liq_map.get(prev_contract, 0.0))
        later_cands = [c for c in cands if _contract_yymm(c) > prev_ym]
        if later_cands and prev_liq > 0:
            next_best = max(later_cands, key=lambda c: float(liq_map.get(c, 0.0)))
            next_liq = float(liq_map.get(next_best, 0.0))
            if next_liq >= max(50000.0, prev_liq * early_roll_ratio):
                return next_best, True
        if not should_rollover(prev_contract, best_code, liq_map, cands):
            return prev_contract, False
    return best_code, bool(prev_contract and prev_contract != best_code)


def parse_sina_kline_array(arr: list) -> list:
    """逐行容错解析新浪 K 线数组：单根异常 K 线跳过而不导致整段拉取失败。"""
    rows = []
    for r in (arr or []):
        try:
            rec = {"date": str(r["d"]), "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]), "close": float(r["c"])}
            vol = _safe_float(r.get("v"), 0.0)
            oi = _safe_float(r.get("p"), 0.0)
            if vol > 0:
                rec["volume"] = vol
            if oi > 0:
                rec["oi"] = oi
            rows.append(rec)
        except Exception:
            continue
    return sanitize_rows(rows)


def parse_em_kline_lines(klines: list) -> list:
    """逐行容错解析东财 K 线文本：单根异常 K 线跳过而不导致整段拉取失败。"""
    rows = []
    for line in (klines or []):
        try:
            parts = str(line).split(",")
            rows.append({"date": parts[0], "open": float(parts[1]), "close": float(parts[2]), "high": float(parts[3]), "low": float(parts[4])})
        except Exception:
            continue
    return sanitize_rows(rows)


def _fetch_sina(symbol: str):
    txt = http_get_retry(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x=/InnerFuturesNewService.getDailyKLine?symbol={symbol}")
    m = re.search(r"=\((\[.*\])\)", txt, re.S)
    if not m:
        return None
    arr = json.loads(m.group(1))
    rows = parse_sina_kline_array(arr[-70:])
    return rows if len(rows) >= 21 else None


def _fetch_em(em_mkt: str, contract: str):
    secid = f"{em_mkt}.{contract.lower()}"
    txt = http_get_retry(f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={secid}&fields1=f1,f2&fields2=f51,f52,f53,f54,f55&klt=101&fqt=0&end=20500101&lmt=70")
    klines = (json.loads(txt).get("data") or {}).get("klines") or []
    rows = parse_em_kline_lines(klines)
    return rows if len(rows) >= 21 else None


def parse_tencent_kline_array(arr: list) -> list:
    """逐行容错解析腾讯财经期货日K数组（[date, open, close, high, low, ...]），作为第三独立权威备源。"""
    rows = []
    for item in (arr or []):
        try:
            if not isinstance(item, (list, tuple)) or len(item) < 5:
                continue
            rows.append({
                "date": str(item[0])[:10],
                "open": float(item[1]),
                "close": float(item[2]),
                "high": float(item[3]),
                "low": float(item[4]),
            })
        except Exception:
            continue
    return sanitize_rows(rows)


def _fetch_tencent(contract: str):
    """第三独立备源：拉取腾讯财经单合约期货日K线，解决海外 Runner 东财限流导致的单源降级。"""
    sym = f"nf_{contract.upper()}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,70,qfq"
    data = (json.loads(http_get_retry(url, retries=1, timeout=10)).get("data") or {}).get(sym) or {}
    arr = data.get("day") or data.get("qfqday") or []
    rows = parse_tencent_kline_array(arr)
    return rows if len(rows) >= 21 else None




def infer_session_label(now_dt: datetime.datetime, has_night_session: bool = True) -> str:
    """根据当前北京时间与品种是否有夜盘，返回准确的盘次标签（确保夜盘结束/日盘收盘/午盘节点清晰可辨）。"""
    hm = now_dt.hour * 60 + now_dt.minute
    if hm >= 23 * 60:
        return "夜盘收" if has_night_session else "15:00 日盘收"
    if hm >= 21 * 60:
        return "夜盘实时" if has_night_session else "15:00 日盘收"
    if hm >= 15 * 60:
        return "15:00 日盘收"
    if hm >= 13 * 60 + 30:
        return "午后实时"
    if hm >= 11 * 60 + 30:
        return "午盘收"
    if hm >= 9 * 60:
        return "早盘实时"
    return "隔夜夜盘收" if has_night_session else "前日收盘"


def parse_sina_realtime_quote(txt: str) -> dict:
    """解析新浪期货实时快照（hq.sinajs.cn/list=nf_<CODE>），提取最新价、开高低与交易日期/时间。"""
    m = re.search(r'"([^"]+)"', txt or "")
    if not m:
        return None
    parts = m.group(1).split(",")
    if len(parts) < 18:
        return None
    o = _safe_float(parts[2], 0.0)
    h = _safe_float(parts[3], 0.0)
    l = _safe_float(parts[4], 0.0)
    c = _safe_float(parts[8], 0.0)
    if c <= 0:
        c = _safe_float(parts[6], 0.0)
    if c <= 0 or not math.isfinite(c):
        return None
    if o <= 0:
        o = c
    if h <= 0:
        h = max(o, c)
    if l <= 0:
        l = min(o, c)
    trade_date = str(parts[17]).strip()[:10] if len(parts) > 17 else ""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", trade_date):
        trade_date = ""
    raw_t = str(parts[1]).strip() if len(parts) > 1 else ""
    qtime = f"{raw_t[:2]}:{raw_t[2:4]}:{raw_t[4:6]}" if re.match(r"^\d{6}$", raw_t) else raw_t
    oi = max(0.0, _safe_float(parts[13], 0.0)) if len(parts) > 13 else 0.0
    vol = max(0.0, _safe_float(parts[14], 0.0)) if len(parts) > 14 else 0.0
    out = {"date": trade_date, "open": o, "high": max(h, o, c), "low": min(l, o, c), "close": c, "quote_time": qtime, "source": "新浪实时"}
    if oi > 0:
        out["oi"] = oi
    if vol > 0:
        out["volume"] = vol
    return out


def parse_em_realtime_quote(data: dict) -> dict:
    """解析东方财富期货实时快照（需带 fltt=2 返回真实浮点价，避免小数位放大10倍错价）。"""
    d = (data or {}).get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        return None
    c = _safe_float(d.get("f43"), 0.0)
    if c <= 0 or not math.isfinite(c):
        return None
    o = _safe_float(d.get("f46"), c)
    h = _safe_float(d.get("f44"), max(o, c))
    l = _safe_float(d.get("f45"), min(o, c))
    if o <= 0:
        o = c
    if h <= 0:
        h = max(o, c)
    if l <= 0:
        l = min(o, c)
    oi = max(0.0, _safe_float(d.get("f133"), 0.0))
    vol = max(0.0, _safe_float(d.get("f47"), 0.0))
    out = {"date": "", "open": o, "high": max(h, o, c), "low": min(l, o, c), "close": c, "quote_time": "", "source": "东财实时"}
    if oi > 0:
        out["oi"] = oi
    if vol > 0:
        out["volume"] = vol
    return out


def parse_tencent_realtime_quote(txt: str) -> dict:
    """解析腾讯财经期货实时快照（qt.gtimg.cn/q=nf_<CODE>）：完整18+字段取 parts[8] 最新价与 parts[17] 日期，严防误取 parts[5] 昨收。"""
    m = re.search(r'"([^"]+)"', txt or "")
    if not m:
        return None
    parts = m.group(1).split("~")
    if len(parts) < 12:
        return None
    if len(parts) >= 18 and _safe_float(parts[8], 0.0) > 0:
        c = _safe_float(parts[8], 0.0)
        trade_date = str(parts[17]).strip()[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", trade_date):
            trade_date = ""
        raw_t = str(parts[1]).strip()
        qtime = f"{raw_t[:2]}:{raw_t[2:4]}:{raw_t[4:6]}" if re.match(r"^\d{6}$", raw_t) else raw_t
    else:
        c = _safe_float(parts[5], 0.0)
        trade_date = ""
        qtime = ""
    if c <= 0 or not math.isfinite(c):
        return None
    o = _safe_float(parts[2], c)
    h = _safe_float(parts[3], max(o, c))
    l = _safe_float(parts[4], min(o, c))
    if o <= 0:
        o = c
    if h <= 0:
        h = max(o, c)
    if l <= 0:
        l = min(o, c)
    return {"date": trade_date, "open": o, "high": max(h, o, c), "low": min(l, o, c), "close": c, "quote_time": qtime, "source": "腾讯实时"}


def reconcile_realtime_quotes(quotes: list) -> dict:
    """多源实时盘口交叉校验：>=2源一致(<=0.5%)才标记 rt_verified=True；冲突(>0.5%)直接拒收绝不静默污染。"""
    valid = [q for q in (quotes or []) if isinstance(q, dict) and q.get("close", 0) > 0]
    if not valid:
        return None
    if len(valid) == 1:
        out = dict(valid[0])
        out["rt_verified"] = False
        out["rt_conflict"] = False
        return out
    agree_pairs = []
    for i in range(len(valid)):
        for j in range(i + 1, len(valid)):
            c1, c2 = float(valid[i]["close"]), float(valid[j]["close"])
            diff_pct = abs(c1 - c2) / max(c1, c2, 1e-6) * 100.0
            if diff_pct <= 0.5:
                agree_pairs.append((i, j, diff_pct))
    if agree_pairs:
        idxs = sorted({k for p in agree_pairs for k in (p[0], p[1])})
        agreed = [valid[k] for k in idxs]
        # 优先采用带显式交易日期的源（如新浪/腾讯完整格式）
        chosen = next((q for q in agreed if q.get("date")), agreed[0])
        out = dict(chosen)
        out["source"] = "+".join(q.get("source", "实时") for q in agreed)
        out["rt_verified"] = True
        out["rt_conflict"] = False
        return out
    # 所有可用实时源价格冲突 >0.5%，严禁合并
    desc = " / ".join(f"{q.get('source','实时')}({q['close']})" for q in valid)
    return {"close": 0.0, "rt_verified": False, "rt_conflict": True, "conflict_detail": f"实时快照多源冲突({desc})，已拒收"}


def fetch_realtime_quote(cfg: dict, contract: str) -> dict:
    """三源实时盘口交叉校验拉取（新浪 + 东财fltt=2 + 腾讯）：双源一致才放行，冲突自动拒收。"""
    quotes = []
    for fn in (
        lambda: parse_sina_realtime_quote(http_get_retry(f"https://hq.sinajs.cn/list=nf_{contract.upper()}", retries=1, timeout=8, encoding="gb18030")),
        lambda: parse_em_realtime_quote(json.loads(http_get_retry(f"https://push2.eastmoney.com/api/qt/stock/get?secid={cfg['em_mkt']}.{contract.lower()}&fltt=2&invt=2&fields=f43,f44,f45,f46,f47,f60,f133", retries=1, timeout=8))),
        lambda: parse_tencent_realtime_quote(http_get_retry(f"https://qt.gtimg.cn/q=nf_{contract.upper()}", retries=1, timeout=8, encoding="gb18030")),
    ):
        try:
            q = fn()
            if q and q.get("close", 0) > 0:
                quotes.append(q)
        except Exception:
            continue
    return reconcile_realtime_quotes(quotes)


def should_record_official_history(session_label: str, bar_date: str, today_str: str) -> bool:
    """仅当 K 线为已完整收盘的官方日线（15:00 日盘收或历史完整交易日）时，才写入/结算 signal_history.json，防止午盘/夜盘半截K线污染样本外账本。"""
    if session_label == "15:00 日盘收":
        return True
    if bar_date and today_str and bar_date < today_str:
        return True
    return False


def merge_realtime_bar(rows: list, rt_quote: dict, now_dt: datetime.datetime, has_night_session: bool = True) -> tuple:
    """将实时/夜盘收盘快照安全并入历史日K序列（严防假K线、错价、跨日混算）：
    - 无夜盘品种在09:00开盘前绝不伪造当日新K线；
    - 多源冲突快照或跳变>35%错价直接拒收；
    - 21:00后有效夜盘自动归属下一交易日，完整保留当日15:00官方日盘收盘，确保涨跌幅与ATR不失真。
    """
    session_lbl = infer_session_label(now_dt, has_night_session=has_night_session)
    if not rows:
        return rows, {"merged": False, "session_label": session_lbl, "bar_date": "", "quote_time": ""}
    merged = [dict(r) for r in rows]
    last = merged[-1]
    if not rt_quote or rt_quote.get("rt_conflict") or rt_quote.get("close", 0) <= 0:
        return merged, {
            "merged": False,
            "rt_conflict": bool((rt_quote or {}).get("rt_conflict")),
            "conflict_detail": (rt_quote or {}).get("conflict_detail", ""),
            "session_label": session_lbl,
            "bar_date": last["date"],
            "quote_time": "",
        }
    # 无夜盘品种（生猪/鸡蛋）在早盘 09:00 开盘前禁止并入当日新K线，防昨日旧价伪造0.00%假K线
    if not has_night_session and now_dt.hour < 9:
        return merged, {"merged": False, "reason": "pre_open_no_night", "session_label": session_lbl, "bar_date": last["date"], "quote_time": rt_quote.get("quote_time", "")}

    rc = float(rt_quote["close"])
    ro = float(rt_quote.get("open") or rc)
    rh = max(float(rt_quote.get("high") or rc), ro, rc)
    rl = min(float(rt_quote.get("low") or rc), ro, rc)
    # 物理涨跌停防错价保护（偏离上一根收盘>35%直接拒收）
    if last["close"] > 0 and abs(rc - last["close"]) / last["close"] > 0.35:
        return merged, {"merged": False, "reason": "spike_rejected", "session_label": session_lbl, "bar_date": last["date"], "quote_time": ""}

    qdate = rt_quote.get("date") or ""
    today_str = now_dt.strftime("%Y-%m-%d")
    is_night_now = has_night_session and (now_dt.hour >= 21) and is_evening_session_active(now_dt.date())
    eff_date = qdate if qdate else today_str
    if not _is_not_future_corrupted(eff_date, now_dt.date(), max_future_days=4):
        eff_date = today_str

    # 若快照无显式日期且价格完全僵死等于昨收（未开盘静态值），严禁伪造新日期K线
    is_flat_stale = (not qdate) and abs(rc - last["close"]) < 1e-6 and abs(ro - last["close"]) < 1e-6 and abs(rh - rl) < 1e-6
    if eff_date > last["date"] and is_flat_stale:
        return merged, {"merged": False, "reason": "flat_stale_no_date", "session_label": session_lbl, "bar_date": last["date"], "quote_time": ""}

    rt_verified = bool(rt_quote.get("rt_verified", False))
    # 21:00后夜盘且当日15:00官方日线已在序列末尾：归属至下一交易日，绝不覆盖15:00官方收盘
    if is_night_now and eff_date == last["date"] == today_str:
        if abs(rc - last["close"]) <= 1e-6:
            return merged, {"merged": False, "reason": "night_unchanged", "session_label": session_lbl, "bar_date": last["date"], "quote_time": rt_quote.get("quote_time", "")}
        next_td = next_trading_day(now_dt.date()).strftime("%Y-%m-%d")
        nb = {"date": next_td, "open": ro, "high": rh, "low": rl, "close": rc}
        if _safe_float(rt_quote.get("oi"), 0.0) > 0:
            nb["oi"] = float(rt_quote["oi"])
        if _safe_float(rt_quote.get("volume"), 0.0) > 0:
            nb["volume"] = float(rt_quote["volume"])
        merged.append(nb)
        return merged, {"merged": True, "action": "night_appended", "rt_verified": rt_verified, "session_label": session_lbl, "bar_date": next_td, "quote_time": rt_quote.get("quote_time", ""), "rt_source": rt_quote.get("source", "")}

    if eff_date > last["date"]:
        nb = {"date": eff_date, "open": ro, "high": rh, "low": rl, "close": rc}
        if _safe_float(rt_quote.get("oi"), 0.0) > 0:
            nb["oi"] = float(rt_quote["oi"])
        if _safe_float(rt_quote.get("volume"), 0.0) > 0:
            nb["volume"] = float(rt_quote["volume"])
        merged.append(nb)
        return merged, {"merged": True, "action": "appended", "rt_verified": rt_verified, "session_label": session_lbl, "bar_date": eff_date, "quote_time": rt_quote.get("quote_time", ""), "rt_source": rt_quote.get("source", "")}
    if eff_date == last["date"]:
        if abs(rc - last["close"]) <= 1e-6 and rh <= last["high"] and rl >= last["low"]:
            return merged, {"merged": False, "reason": "identical_bar", "session_label": session_lbl, "bar_date": last["date"], "quote_time": rt_quote.get("quote_time", "")}
        last["close"] = rc
        last["high"] = max(last["high"], rh)
        last["low"] = min(last["low"], rl)
        return merged, {"merged": True, "action": "updated", "rt_verified": rt_verified, "session_label": session_lbl, "bar_date": eff_date, "quote_time": rt_quote.get("quote_time", ""), "rt_source": rt_quote.get("source", "")}
    return merged, {"merged": False, "session_label": session_lbl, "bar_date": last["date"], "quote_time": rt_quote.get("quote_time", "")}


def filter_spike_outliers(rows: list, max_jump_ratio: float = 0.35, max_intraday_ratio: float = 1.45) -> list:
    """剔除超越国内期货物理涨跌停上限的孤立错价/小数点错位脏K线（单日跳变>35%或日内高低比>1.45）。"""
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
    """清洗异常 K 线：剔除零价/负价/高低倒挂/OHLC越界及极端小数点错位脏数据，按日期去重并严格升序排列。"""
    by_date = {}
    for r in (rows or []):
        try:
            d = str(r["date"])[:10]
            o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
            if d and o > 0 and h > 0 and l > 0 and c > 0 and h >= max(o, c) and l <= min(o, c):
                rec = {"date": d, "open": o, "high": h, "low": l, "close": c}
                oi = _safe_float(r.get("oi"), 0.0)
                vol = _safe_float(r.get("volume"), 0.0)
                if oi > 0:
                    rec["oi"] = oi
                if vol > 0:
                    rec["volume"] = vol
                by_date[d] = rec
        except Exception:
            continue
    ordered = [by_date[k] for k in sorted(by_date.keys())]
    return filter_spike_outliers(ordered)


def check_freshness(last_date_str: str, ref_date: datetime.date, max_stale_days: int = 6, max_future_days: int = 3) -> bool:
    """校验K线日期新鲜度（fail-closed）：拒绝过期(>6天)、异常未来日期(>3天，兼容周五夜盘跨周末)与无法解析的日期。"""
    try:
        dt = datetime.date.fromisoformat(str(last_date_str)[:10])
        delta_stale = (ref_date - dt).days
        delta_future = (dt - ref_date).days
        return delta_stale <= max_stale_days and delta_future <= max_future_days
    except Exception:
        return False


def _is_not_future_corrupted(last_date_str: str, ref_date: datetime.date, max_future_days: int = 3) -> bool:
    try:
        dt = datetime.date.fromisoformat(str(last_date_str)[:10])
        return (dt - ref_date).days <= max_future_days
    except Exception:
        return False


def reconcile_dual_sources(sina_rows, em_rows, contract: str, ref_date: datetime.date):
    """按交易日期对齐双源 K 线：先剔除异常未来时间戳污染源；同日交叉校验，异日择新并核验重叠日口径，防单边延迟误熔断。"""
    if sina_rows and not _is_not_future_corrupted(sina_rows[-1]["date"], ref_date):
        sina_rows = None
    if em_rows and not _is_not_future_corrupted(em_rows[-1]["date"], ref_date):
        em_rows = None
    if sina_rows and em_rows:
        d_s, d_e = sina_rows[-1]["date"], em_rows[-1]["date"]
        if d_s == d_e:
            c_s, c_e = sina_rows[-1]["close"], em_rows[-1]["close"]
            diff_pct = abs(c_s - c_e) / max(c_e, 1e-6) * 100.0
            if not check_freshness(d_e, ref_date):
                return em_rows, {"status": "dual_mismatch", "label": "行情过期", "detail": f"{contract} 最新K线日期 {d_e} 已过期，触发安全熔断", "src": "过期熔断"}
            if diff_pct > 0.5:
                return em_rows, {
                    "status": "dual_mismatch",
                    "label": f"双源偏差 {diff_pct:.2f}%",
                    "detail": f"新浪({c_s})与东财({c_e})同合约 {contract} 同日({d_e})收盘偏差 {diff_pct:.2f}% > 0.5%，触发熔断观望",
                    "src": "双源熔断"
                }
            preferred = sina_rows if len(sina_rows) > len(em_rows) else em_rows
            return preferred, {
                "status": "dual_ok",
                "label": "双源一致",
                "detail": f"新浪({c_s})与东财({c_e})同合约 {contract} 核对一致（偏差 {diff_pct:.2f}%，采用 {len(preferred)} 日深度序列）",
                "src": "新浪+东财双源",
                "bars": len(preferred),
            }
        # 双源最新日期错位：自动采用日期更新的一方，并在最近重叠交易日交叉核验口径
        if d_e > d_s:
            lead_rows, lead_name, lead_date, lag_name, lag_date = em_rows, "东财", d_e, "新浪", d_s
        else:
            lead_rows, lead_name, lead_date, lag_name, lag_date = sina_rows, "新浪", d_s, "东财", d_e
        if not check_freshness(lead_date, ref_date):
            return lead_rows, {"status": "dual_mismatch", "label": "行情过期", "detail": f"{contract} 最新K线日期 {lead_date} 已过期，触发安全熔断", "src": "过期熔断"}
        s_map = {r["date"]: r["close"] for r in sina_rows}
        e_map = {r["date"]: r["close"] for r in em_rows}
        common_dates = sorted(set(s_map.keys()) & set(e_map.keys()))
        if common_dates:
            cd = common_dates[-1]
            ov_diff = abs(s_map[cd] - e_map[cd]) / max(e_map[cd], 1e-6) * 100.0
            if ov_diff > 0.5:
                return lead_rows, {
                    "status": "dual_mismatch",
                    "label": f"口径偏差 {ov_diff:.2f}%",
                    "detail": f"{contract} 重叠日({cd})新浪({s_map[cd]})与东财({e_map[cd]})偏差 {ov_diff:.2f}% > 0.5%，触发熔断",
                    "src": "双源熔断"
                }
            return lead_rows, {
                "status": "single_fallback",
                "label": f"{lead_name}领先",
                "detail": f"{lead_name}已更新至 {lead_date}，{lag_name}滞后于 {lag_date}（重叠日 {cd} 核对一致，偏差 {ov_diff:.2f}%）",
                "src": f"{lead_name}领先(单源)"
            }
        return lead_rows, {
            "status": "single_fallback",
            "label": f"{lead_name}领先",
            "detail": f"{lead_name}已更新至 {lead_date}，{lag_name}滞后于 {lag_date}（无重叠日待复核）",
            "src": f"{lead_name}领先(单源)"
        }
    chosen = em_rows or sina_rows
    src_name = "东财单源" if em_rows else "新浪单源"
    if chosen:
        if not check_freshness(chosen[-1]["date"], ref_date):
            return chosen, {"status": "dual_mismatch", "label": "行情过期", "detail": f"{contract} 最新K线日期 {chosen[-1]['date']} 已过期，触发安全熔断", "src": "过期熔断"}
        return chosen, {"status": "single_fallback", "label": "单源降级", "detail": f"仅{src_name}返回 {contract} 有效数据（待复核）", "src": src_name}
    raise RuntimeError(f"{contract} 新浪与东财双源均拉取失败")


def reconcile_multi_sources(source_map: dict, contract: str, ref_date: datetime.date):
    """三源（新浪/东财/腾讯）2/3 多数共识核验：任意两源同日收盘一致(≤0.5%)即通过并隔离异常源；全冲突或过期一律熔断不硬凑。"""
    valid = {}
    for name, rows in (source_map or {}).items():
        if rows and _is_not_future_corrupted(rows[-1]["date"], ref_date):
            valid[name] = rows
    if not valid:
        raise RuntimeError(f"{contract} 多源（新浪/东财/腾讯）均拉取失败或日期异常")
    if len(valid) == 2 and set(valid.keys()) == {"新浪", "东财"}:
        return reconcile_dual_sources(valid["新浪"], valid["东财"], contract, ref_date)

    latest_date = max(r[-1]["date"] for r in valid.values())
    if not check_freshness(latest_date, ref_date):
        any_rows = next(iter(valid.values()))
        return any_rows, {"status": "dual_mismatch", "label": "行情过期", "detail": f"{contract} 最新K线日期 {latest_date} 已过期，暂停分析", "src": "过期熔断"}

    at_latest = {k: v for k, v in valid.items() if v[-1]["date"] == latest_date}
    names = list(at_latest.keys())
    if len(names) >= 2:
        agree_pairs = []
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                n1, n2 = names[i], names[j]
                c1, c2 = at_latest[n1][-1]["close"], at_latest[n2][-1]["close"]
                diff_pct = abs(c1 - c2) / max(c1, c2, 1e-6) * 100.0
                if diff_pct <= 0.5:
                    agree_pairs.append((n1, n2, diff_pct))
        if agree_pairs:
            agreed_names = sorted({n for p in agree_pairs for n in (p[0], p[1])})
            outliers = [n for n in names if n not in agreed_names]
            preferred_name = max(agreed_names, key=lambda n: len(at_latest[n]))
            preferred = at_latest[preferred_name]
            max_diff = max(p[2] for p in agree_pairs)
            src_str = "+".join(agreed_names)
            lbl = "三源一致" if len(agreed_names) >= 3 else "双源一致"
            outlier_note = f"（已隔离异常源：{'、'.join(outliers)}）" if outliers else ""
            return preferred, {
                "status": "dual_ok",
                "label": lbl,
                "detail": f"{src_str}同合约 {contract} 同日({latest_date})核对一致（最大偏差 {max_diff:.2f}%，采用 {len(preferred)} 日深度序列）{outlier_note}",
                "src": src_str,
                "bars": len(preferred),
                "outliers": outliers,
            }
        # 同日多源全部冲突，严格熔断
        closes_txt = " / ".join(f"{n}({at_latest[n][-1]['close']})" for n in names)
        first_rows = at_latest[names[0]]
        return first_rows, {
            "status": "dual_mismatch",
            "label": "多源冲突",
            "detail": f"{contract} 同日({latest_date})多源价格冲突：{closes_txt}，触发熔断暂停分析",
            "src": "多源熔断",
        }

    # 仅单一源更新到最新日：仍须与其余滞后源在最近重叠交易日交叉核验口径，防错合约/错缩放静默放行
    lead_name = names[0]
    lead_rows = at_latest[lead_name]
    lead_map = {r["date"]: r["close"] for r in lead_rows}
    for lag_name, lag_rows in valid.items():
        if lag_name == lead_name:
            continue
        lag_map = {r["date"]: r["close"] for r in lag_rows}
        common = sorted(set(lead_map.keys()) & set(lag_map.keys()))
        if common:
            cd = common[-1]
            ov_diff = abs(lead_map[cd] - lag_map[cd]) / max(lead_map[cd], lag_map[cd], 1e-6) * 100.0
            if ov_diff > 0.5:
                return lead_rows, {
                    "status": "dual_mismatch",
                    "label": f"口径偏差 {ov_diff:.2f}%",
                    "detail": f"{contract} 重叠日({cd}){lead_name}({lead_map[cd]})与{lag_name}({lag_map[cd]})偏差 {ov_diff:.2f}% > 0.5%，触发熔断隔离",
                    "src": "多源熔断",
                }
    return lead_rows, {
        "status": "single_fallback",
        "label": "单源降级",
        "detail": f"仅 {lead_name} 返回 {contract} 最新日期({latest_date})有效数据（已核验历史重叠日口径一致），请留意数据源变动",
        "src": f"{lead_name}单源",
    }


def fetch_kline_verified(cfg: dict, contract: str, ref_date: datetime.date):
    source_map = {}
    for name, fn in (
        ("新浪", lambda: _fetch_sina(contract)),
        ("东财", lambda: _fetch_em(cfg["em_mkt"], contract)),
        ("腾讯", lambda: _fetch_tencent(contract)),
    ):
        try:
            r = fn()
            if r:
                source_map[name] = r
        except Exception:
            continue
    if set(source_map.keys()) <= {"新浪", "东财"}:
        return reconcile_dual_sources(source_map.get("新浪"), source_map.get("东财"), contract, ref_date)
    return reconcile_multi_sources(source_map, contract, ref_date)


def detect_source_changes(prev_map: dict, commodities: list, failed: list) -> dict:
    """检测本轮各品种数据源是否发生切换、降级或采集失败，生成显式预警供网页横幅与 Webhook 推送。"""
    changed, degraded, failed_ids = [], [], [x.get("id") for x in (failed or [])]
    for c in (commodities or []):
        cid = c.get("id")
        curr_src = c.get("dataSource") or c.get("dataQualityLabel") or ""
        curr_dq = c.get("dataQuality") or "dual_ok"
        prev_src = (prev_map or {}).get(cid)
        if prev_src and curr_src and prev_src != curr_src:
            changed.append(f"{c.get('name', cid)}({prev_src}→{curr_src})")
        if curr_dq != "dual_ok":
            degraded.append(f"{c.get('name', cid)}({c.get('dataQualityLabel', curr_dq)})")
    lagging = []
    valid_dates = []
    for c in (commodities or []):
        bd = str(c.get("barDate") or c.get("priceDate") or "")[:10]
        try:
            valid_dates.append((c, datetime.date.fromisoformat(bd)))
        except Exception:
            continue
    if valid_dates:
        max_d = max(d for _, d in valid_dates)
        for c, d in valid_dates:
            if (max_d - d).days > 1:
                lagging.append(f"{c.get('name', c.get('id'))}({d.isoformat()})")
    has_alert = bool(changed or degraded or failed_ids or lagging)
    parts = []
    if changed:
        parts.append("数据源变动：" + "、".join(changed))
    if degraded:
        parts.append("非双源状态：" + "、".join(degraded))
    if lagging:
        parts.append("品种日期滞后：" + "、".join(lagging))
    if failed_ids:
        parts.append("采集失败已暂停分析：" + "、".join(failed_ids))
    return {
        "has_alert": has_alert,
        "changed": changed,
        "degraded": degraded,
        "lagging": lagging,
        "failed": failed_ids,
        "summary": "；".join(parts) if parts else "全部品种数据源稳定一致",
    }


def fetch_crude_context(ref_date: datetime.date):
    """获取经过双源校验的原油主力联动上下文：拒收 dual_mismatch 脏数据，主合约异常时自动降级下一顺位合法合约。"""
    cands = []
    try:
        primary, _ = resolve_active_contract(CRUDE_CFG, CRUDE_CFG["contract"], ref_date)
        cands.append(primary)
    except Exception:
        pass
    for c in generate_candidate_contracts(CRUDE_CFG, ref_date, count=3):
        if c not in cands:
            cands.append(c)
    for sc_code in cands:
        try:
            rows, v_info = fetch_kline_verified(CRUDE_CFG, sc_code, ref_date)
            if not rows or len(rows) < 4:
                continue
            if (v_info or {}).get("status") == "dual_mismatch":
                continue
            try:
                now_bj = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
                if now_bj.date() == ref_date:
                    rt_sc = fetch_realtime_quote(CRUDE_CFG, sc_code)
                    if rt_sc and not rt_sc.get("rt_conflict"):
                        rows, _ = merge_realtime_bar(rows, rt_sc, now_bj, has_night_session=True)
            except Exception:
                pass
            ret1 = (rows[-1]["close"] / rows[-2]["close"] - 1.0) * 100.0
            ret3 = (rows[-1]["close"] / rows[-4]["close"] - 1.0) * 100.0
            return {
                "contract": sc_code,
                "close": rows[-1]["close"],
                "ret1": ret1,
                "ret3": ret3,
                "date": rows[-1]["date"],
                "verify_status": (v_info or {}).get("status", "dual_ok"),
            }
        except Exception:
            continue
    return None



def round_to_tick(val: float, tick: float, dec: int) -> float:
    """按交易所最小变动价位取整（如生猪5元、棕榈油2元、焦煤0.5元），拒绝 NaN/Inf 污染。"""
    v = float(val)
    if not math.isfinite(v):
        raise ValueError(f"Non-finite price value: {val}")
    if tick <= 0:
        return round(v, dec)
    return round(round(v / tick) * tick, dec)




def normalize_entry_band(a: float, b: float, tick: float, dec: int) -> tuple:
    """将两条候选入手边界按最小变动价位取整并严格升序排列，彻底杜绝回踩/反抽越过 MA10 时的区间倒挂。"""
    p1 = round_to_tick(a, tick, dec)
    p2 = round_to_tick(b, tick, dec)
    return (p1, p2) if p1 <= p2 else (p2, p1)



def compute_momentum_pullback_band(direction: str, c: float, entry_low: float, entry_high: float, atr20: float, er: float, er_min: float, tick: float, dec: int) -> tuple:
    """高动量趋势防踏空修正：当 ER 显著高于阈值（>=er_min+0.10）且常规 MA10 回踩区距现价超 1.2×ATR 时，收紧至 0.3–0.9×ATR 轻回踩区（仍不追市价）。"""
    if er < er_min + 0.10 or atr20 <= 1e-6:
        return entry_low, entry_high
    if direction == "bull" and (c - entry_high) > 1.2 * atr20:
        return normalize_entry_band(c - 0.9 * atr20, c - 0.3 * atr20, tick, dec)
    if direction == "bear" and (entry_low - c) > 1.2 * atr20:
        return normalize_entry_band(c + 0.3 * atr20, c + 0.9 * atr20, tick, dec)
    return entry_low, entry_high


def validate_trade_levels(direction: str, entry_low: float, entry_high: float, stop: float, t1: float, t2: float) -> bool:
    """校验取整后的入手/止损/止盈点位为有限正数且严格单调有序，杜绝零负价/NaN/止损倒挂。"""
    vals = (entry_low, entry_high, stop, t1, t2)
    if not all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in vals):
        return False
    if entry_low > entry_high:
        return False
    if direction == "bull":
        return stop < entry_low and entry_high < t1 < t2
    if direction == "bear":
        return t2 < t1 < entry_low and entry_high < stop
    return False


def _clamp_score(val: float) -> int:
    return int(max(5, min(95, round(val))))



def evaluate_oi_confirmation(rows: list) -> dict:
    """持仓量(OI)共振评估：对比近5日均持仓与20日均持仓及5日变动率。
    - 增仓突破（oi_ratio >= 1.03 或 5日增仓 >= +3%）：真突破确认；
    - 显著减仓（oi_ratio < 0.92 且 5日减仓 <= -4%）：虚破/空头回补风险，触发观望熔断；
    - 无有效持仓数据时自动中性降级，不阻断行情展示。
    """
    ois = [_safe_float(r.get("oi"), 0.0) for r in (rows or [])[-20:]]
    valid_ois = [x for x in ois if x > 0]
    if len(valid_ois) < 10 or len(ois) < 6 or ois[-1] <= 0 or ois[-6] <= 0:
        return {
            "available": False,
            "score": 50,
            "oi_ratio": None,
            "oi_chg5_pct": None,
            "shrinking_veto": False,
            "expanding_confirm": False,
            "regime": "数据缺省(中性)",
            "note": "当前数据源未返回完整20日持仓量序列，持仓因子自动中性降级。",
        }
    oi_ma5 = sum(valid_ois[-5:]) / len(valid_ois[-5:])
    oi_ma20 = sum(valid_ois) / len(valid_ois)
    oi_ratio = oi_ma5 / max(oi_ma20, 1e-6)
    oi_chg5_pct = (ois[-1] / ois[-6] - 1.0) * 100.0
    shrinking_veto = (oi_ratio < 0.92) and (oi_chg5_pct <= -4.0)
    expanding_confirm = (oi_ratio >= 1.03) or (oi_chg5_pct >= 3.0)
    score = int(round(max(10, min(95, 50 + (oi_ratio - 1.0) * 180.0))))
    if shrinking_veto:
        regime = "显著减仓(虚破风险)"
        note = f"5日/20日持仓比 {oi_ratio:.2f}（5日变动 {oi_chg5_pct:+.1f}%），资金撤离主导价格波动，触发减仓虚破过滤。"
    elif expanding_confirm:
        regime = "增仓共振(真趋势)"
        note = f"5日/20日持仓比 {oi_ratio:.2f}（5日变动 {oi_chg5_pct:+.1f}%），增量资金进场与趋势共振，确认度高。"
    else:
        regime = "持仓平稳(中性)"
        note = f"5日/20日持仓比 {oi_ratio:.2f}（5日变动 {oi_chg5_pct:+.1f}%），仓位变化温和，未见资金背离。"
    return {
        "available": True,
        "score": score,
        "oi_ratio": round(oi_ratio, 3),
        "oi_chg5_pct": round(oi_chg5_pct, 2),
        "shrinking_veto": shrinking_veto,
        "expanding_confirm": expanding_confirm,
        "regime": regime,
        "note": note,
    }


def contract_month_gap(near_code: str, far_code: str) -> int:
    """计算近远月合约间隔月数（如 JM2705 vs JM2709 -> 4）。"""
    m1 = re.search(r"(\d{2})(\d{2})$", str(near_code or "").strip())
    m2 = re.search(r"(\d{2})(\d{2})$", str(far_code or "").strip())
    if not m1 or not m2:
        return 4
    y1, mo1 = int(m1.group(1)), int(m1.group(2))
    y2, mo2 = int(m2.group(1)), int(m2.group(2))
    gap = (y2 - y1) * 12 + (mo2 - mo1)
    return gap if gap > 0 else 4


def compute_term_structure(near_price: float, far_price: float, month_gap: int, near_code: str = "", far_code: str = "") -> dict:
    """期限结构（近远月价差与年化展期收益率）量化评估：
    roll_yield_pct = (near - far) / far * (12 / month_gap) * 100
    - >= +8.0%：深度 Back（近强远弱/现货紧缺），禁止逆贴水追空；
    - <= -8.0%：深度 Contango（近弱远强/现货过剩），禁止逆展期追多。
    """
    if near_price is None or far_price is None or near_price <= 0 or far_price <= 0 or month_gap <= 0:
        return {
            "available": False,
            "score": 50,
            "near_code": near_code,
            "far_code": far_code,
            "spread": None,
            "roll_yield_pct": None,
            "veto_dir": None,
            "regime": "数据缺省(中性)",
            "note": "未获取到有效远月次主力报价，期限结构因子自动中性降级。",
        }
    spread = near_price - far_price
    roll_yield_pct = (spread / far_price) * (12.0 / float(month_gap)) * 100.0
    score = int(round(max(10, min(95, 50 + roll_yield_pct * 3.0))))
    veto_dir = None
    if roll_yield_pct >= 8.0:
        regime = "深度Back(强贴水)"
        veto_dir = "bear"
        note = f"{near_code or '近月'}({near_price:.1f}) - {far_code or '远月'}({far_price:.1f}) = {spread:+.1f}，年化展期 {roll_yield_pct:+.1f}%，现货紧缺禁止逆势追空。"
    elif roll_yield_pct <= -8.0:
        regime = "深度Contango(强升水)"
        veto_dir = "bull"
        note = f"{near_code or '近月'}({near_price:.1f}) - {far_code or '远月'}({far_price:.1f}) = {spread:+.1f}，年化展期 {roll_yield_pct:+.1f}%，远月高升水展期损耗大，禁止逆势追多。"
    elif roll_yield_pct >= 2.0:
        regime = "温和Back(偏多)"
        note = f"{near_code or '近月'}较{far_code or '远月'}升水 {spread:+.1f}（年化展期 {roll_yield_pct:+.1f}%），正展期收益支撑多头结构。"
    elif roll_yield_pct <= -2.0:
        regime = "温和Contango(偏空)"
        note = f"{near_code or '近月'}较{far_code or '远月'}贴水 {spread:+.1f}（年化展期 {roll_yield_pct:+.1f}%），负展期结构偏向空头保护。"
    else:
        regime = "平水结构(中性)"
        note = f"{near_code or '近月'}与{far_code or '远月'}价差 {spread:+.1f}（年化展期 {roll_yield_pct:+.1f}%），期限结构平水。"
    return {
        "available": True,
        "score": score,
        "near_code": near_code,
        "far_code": far_code,
        "month_gap": month_gap,
        "spread": round(spread, 2),
        "roll_yield_pct": round(roll_yield_pct, 2),
        "veto_dir": veto_dir,
        "regime": regime,
        "note": note,
    }


def fetch_term_structure(cfg: dict, active_contract: str, near_price: float, ref_date: datetime.date) -> dict:
    """抓取下一活跃远月合约报价并计算实时期限结构（单边异常自动降级中性，不阻断主流程）。"""
    try:
        cands = generate_candidate_contracts(cfg, ref_date, count=4)
        act_ym = _contract_yymm(active_contract)
        far_cands = [c for c in cands if _contract_yymm(c) > act_ym]
        if not far_cands:
            return compute_term_structure(near_price, 0.0, 4, active_contract, "")
        far_code = far_cands[0]
        gap = contract_month_gap(active_contract, far_code)
        far_px = 0.0
        q = fetch_realtime_quote(cfg, far_code)
        if q and not q.get("rt_conflict") and q.get("close", 0) > 0:
            far_px = float(q["close"])
        if far_px <= 0:
            for fn in (lambda: _fetch_sina(far_code), lambda: _fetch_em(cfg["em_mkt"], far_code)):
                try:
                    rs = fn()
                    if rs and rs[-1].get("close", 0) > 0:
                        far_px = float(rs[-1]["close"])
                        break
                except Exception:
                    continue
        return compute_term_structure(near_price, far_px, gap, active_contract, far_code)
    except Exception:
        return compute_term_structure(near_price, 0.0, 4, active_contract, "")


def compute_er(closes: list, window: int) -> float:
    """计算指定窗口考夫曼效率比 ER = |净位移| / 路径总波动。"""
    if not closes or len(closes) < window + 1 or window <= 0:
        return 0.0
    sub = closes[-(window + 1):]
    direction = abs(sub[-1] - sub[0])
    volatility = sum(abs(sub[k] - sub[k - 1]) for k in range(1, len(sub))) or 1e-6
    return direction / volatility


def map_proxy_levels(trade_params: dict, proxy_close: float, target_close: float, tick: float, dec: int, proxy_code: str, target_code: str) -> dict:
    """v12.0 双轨主力代理映射：将主力合约（如 BU2703/JD2702）测算出的三线按价差平移至指定合约（BU2706/JD2706），保持 R:R 与单调顺序不变。"""
    if not isinstance(trade_params, dict) or proxy_close <= 0 or target_close <= 0:
        return trade_params
    spread = target_close - proxy_close
    fmt = (lambda v: f"{v:,.0f}") if dec == 0 else (lambda v: f"{v:,.{dec}f}")
    out = dict(trade_params)
    bar = dict(trade_params.get("bar") or {})
    if bar:
        el = round_to_tick(float(bar["entryLow"]) + spread, tick, dec)
        eh = round_to_tick(float(bar["entryHigh"]) + spread, tick, dec)
        sl = round_to_tick(float(bar["stop"]) + spread, tick, dec)
        tp1 = round_to_tick(float(bar["tp"]) + spread, tick, dec)
        bmin = round_to_tick(float(bar["min"]) + spread, tick, dec)
        bmax = round_to_tick(float(bar["max"]) + spread, tick, dec)
        curr = round_to_tick(target_close, tick, dec)
        bar.update({"entryLow": el, "entryHigh": eh, "stop": sl, "tp": tp1, "min": min(bmin, sl, tp1, el), "max": max(bmax, sl, tp1, eh), "curr": curr})
        out["bar"] = bar
        out["entry"] = f"{fmt(el)} – {fmt(eh)}"
        out["stopLoss"] = f"{fmt(sl)}"
        t2_est = round_to_tick(float(bar["max"] if bar.get("dir") == "bull" else bar["min"]), tick, dec)
        out["takeProfit"] = f"{fmt(tp1)} / {fmt(t2_est)}"
    if isinstance(out.get("tranchePlan"), dict):
        tp_plan = dict(out["tranchePlan"])
        tp_plan["tranche1Px"] = round_to_tick(float(tp_plan["tranche1Px"]) + spread, tick, dec)
        tp_plan["tranche2Low"] = round_to_tick(float(tp_plan["tranche2Low"]) + spread, tick, dec)
        tp_plan["tranche2High"] = round_to_tick(float(tp_plan["tranche2High"]) + spread, tick, dec)
        out["tranchePlan"] = tp_plan
    out["proxyMapped"] = {
        "proxyContract": proxy_code,
        "targetContract": target_code,
        "proxyClose": round_to_tick(proxy_close, tick, dec),
        "targetClose": round_to_tick(target_close, tick, dec),
        "spread": round_to_tick(spread, tick, dec),
    }
    return out


def evaluate_sub_contract_signal(sub_contract: str, sub_rows: list, primary_close: float, spot_price: float = None, breakout_band: list = None) -> dict:
    """v12.0 副信号引擎（专用于生猪 LH2705）：计算 8日/20日 ER、突破区间与较主合约/现货价差，纳入结构化副信号输出。"""
    band_lo, band_hi = (breakout_band[0], breakout_band[1]) if (breakout_band and len(breakout_band) == 2) else (9750.0, 9800.0)
    if not sub_rows or len(sub_rows) < 10:
        return {"contract": sub_contract, "available": False, "signal": "watch", "label": "⏸ 副引擎样本不足"}
    last = sub_rows[-1]
    c = float(last["close"])
    closes = [float(r["close"]) for r in sub_rows]
    er8 = compute_er(closes, 8)
    er20 = compute_er(closes, 20) if len(closes) >= 21 else 0.0
    spread_vs_primary = round(c - float(primary_close), 1) if primary_close else None
    spread_vs_spot = round(c - float(spot_price), 1) if spot_price else None
    dist_to_breakout = round(band_lo - c, 1)
    if c >= band_hi and er8 >= 0.38:
        sig, lbl = "bull", f"▲ 右侧突破确认（站稳 {band_hi:.0f} 上方）"
    elif c >= band_lo:
        sig, lbl = "watch", f"⚡ 逼近突破区（{band_lo:.0f}–{band_hi:.0f} 观察）"
    else:
        sig, lbl = "watch", f"⏸ 距 {band_lo:.0f}–{band_hi:.0f} 突破区尚差 {dist_to_breakout:.0f} 点"
    return {
        "contract": sub_contract,
        "available": True,
        "close": round(c, 1),
        "er8": round(er8, 2),
        "er20": round(er20, 2),
        "spreadVsPrimary": spread_vs_primary,
        "spreadVsSpot": spread_vs_spot,
        "breakoutBand": [band_lo, band_hi],
        "signal": sig,
        "label": lbl,
    }


def load_fundamental_factor(fund_path: Path, cid: str, ref_date: datetime.date) -> dict:
    """v12.0 基本面台账加载器（库存0.40 + 供给/政策0.35 + 需求/利润0.25）+ 7 天 TTL 线性衰减：
    - age_days <= decay_start_days (默认7天)：100% 权重
    - 7 < age_days < max_age_days (默认14天)：线性衰减至 0，防陈旧数据误杀盘面信号
    - age_days >= max_age_days：归零（stale=True）
    """
    default_neutral = {
        "available": False,
        "stale": False,
        "raw_score": 0.0,
        "effective_score": 0.0,
        "decay_factor": 1.0,
        "decay_start_days": 7,
        "score": 50,
        "regime": "未配置(中性)",
        "updated_at": "",
        "summary": "未加载到有效基本面台账，基本面因子自动中性处理。",
    }
    try:
        if not fund_path or not Path(fund_path).exists():
            return default_neutral
        data = json.loads(Path(fund_path).read_text(encoding="utf-8"))
        rec = (data.get("commodities") or {}).get(cid)
        if not isinstance(rec, dict):
            return default_neutral
        w = data.get("weights") or {}
        w_inv = _safe_float(w.get("inventory_score"), 0.40)
        w_sup = _safe_float(w.get("supply_policy_score"), 0.35)
        w_dem = _safe_float(w.get("demand_margin_score"), 0.25)
        w_sum = max(w_inv + w_sup + w_dem, 1e-6)
        inv = max(-1.0, min(1.0, _safe_float(rec.get("inventory_score"), 0.0)))
        sup = max(-1.0, min(1.0, _safe_float(rec.get("supply_policy_score"), 0.0)))
        dem = max(-1.0, min(1.0, _safe_float(rec.get("demand_margin_score"), 0.0)))
        raw_score = (inv * w_inv + sup * w_sup + dem * w_dem) / w_sum
        upd_str = str(rec.get("updated_at") or data.get("updated_at") or "")[:10]
        decay_start = int(_safe_float(rec.get("ttl_decay_start_days"), _safe_float(data.get("ttl_decay_start_days"), 7)))
        max_age = int(_safe_float(rec.get("max_age_days"), _safe_float(data.get("default_max_age_days"), 14)))
        if max_age <= decay_start:
            max_age = decay_start + 7
        stale = False
        age_days = 0
        decay_factor = 1.0
        if upd_str:
            try:
                age_days = (ref_date - datetime.date.fromisoformat(upd_str)).days
                if age_days >= max_age:
                    stale = True
                    decay_factor = 0.0
                elif age_days > decay_start:
                    decay_factor = max(0.0, min(1.0, (max_age - age_days) / float(max_age - decay_start)))
            except Exception:
                stale = True
                decay_factor = 0.0
        eff_score = 0.0 if stale else (raw_score * decay_factor)
        score_100 = int(round(max(5, min(95, 50 + eff_score * 45.0))))
        if stale:
            regime = f"台账过期({age_days}天，已归零)"
        elif decay_factor < 1.0:
            regime = f"TTL衰减({age_days}天·权重{int(round(decay_factor*100))}%)"
        elif eff_score >= 0.45:
            regime = "基本面偏多"
        elif eff_score <= -0.45:
            regime = "基本面偏空"
        elif eff_score >= 0.15:
            regime = "中性偏多"
        elif eff_score <= -0.15:
            regime = "中性偏空"
        else:
            regime = "基本面中性"
        summary = str(rec.get("summary") or "").strip()
        if stale:
            summary = f"基本面台账更新于 {upd_str}（已超 {max_age} 天有效期），自动衰减归零不参与拦截。"
        elif decay_factor < 1.0:
            summary = f"[7日TTL线性衰减：第{age_days}天权重{int(round(decay_factor*100))}%] " + summary
        return {
            "available": not stale,
            "stale": stale,
            "raw_score": round(raw_score, 3),
            "effective_score": round(eff_score, 3),
            "decay_factor": round(decay_factor, 3),
            "decay_start_days": decay_start,
            "score": score_100,
            "regime": regime,
            "updated_at": upd_str,
            "age_days": age_days,
            "sub_scores": {"inventory": inv, "supply_policy": sup, "demand_margin": dem},
            "summary": summary,
        }
    except Exception:
        return default_neutral

def quant_evaluate(item: dict, rows: list, verify_info: dict, cfg: dict, crude_ctx: dict = None, active_contract: str = None, rolled_from: str = None, term_ctx: dict = None, fund_ctx: dict = None, proxy_ctx: dict = None, sub_ctx: dict = None):
    contract = active_contract or cfg["contract"]
    dec = cfg["decimals"]
    mult = cfg["mult"]
    tick = cfg.get("tick", 1.0)
    er_min = cfg["er_min"]
    atr_mult = cfg["atr_mult"]
    fmt = (lambda v: f"{v:,.0f}") if dec == 0 else (lambda v: f"{v:,.{dec}f}")

    if not rows or len(rows) < 21:
        item["code"] = contract
        item["mainSignal"] = "watch"
        item["mainLabel"] = "⏸ 观望"
        item["dataQuality"] = "dual_mismatch"
        item["dataQualityLabel"] = "样本不足"
        item["quickTip"] = f"{contract} 有效K线不足 21 日（仅 {len(rows or [])} 日），安全观望"
        item["actionSummary"] = f"新换月或异常合约 {contract} 有效日线不足 21 根，无法计算 20 日 ER 与 ATR20，强制空仓等待样本补齐。"
        item["tradeParams"] = None
        item["watchLines"] = {
            "entry": "暂不入场（等待有效K线满 21 日）",
            "stopLoss": f"触发后按 {atr_mult}×ATR 吊灯止损",
            "takeProfit": "需满足盈亏比 R:R ≥ 1.8:1（波段子引擎 ≥ 1.5:1）"
        }
        item["watchReason"] = {
            "whyNot": f"{contract} 当前有效样本仅 {len(rows or [])} 日，不足以稳定测算动量效率与波动率。",
            "trigger": "待数据源补齐至少 21 根有效日线后自动恢复量化评估。"
        }
        return item

    last, prev = rows[-1], rows[-2]
    c, o = last["close"], last["open"]
    ret = (c / prev["close"] - 1.0) * 100.0
    gap = abs(o - prev["close"])
    day_move = abs(c - prev["close"])

    trs = [
        max(rows[i]["high"] - rows[i]["low"], abs(rows[i]["high"] - rows[i-1]["close"]), abs(rows[i]["low"] - rows[i-1]["close"]))
        for i in range(1, len(rows))
    ]
    atr20 = sum(trs[-20:]) / 20.0
    atr60 = sum(trs[-min(60, len(trs)):]) / min(60, len(trs))
    vol_ratio = atr20 / max(atr60, 1e-6)

    closes = [r["close"] for r in rows]
    ma10 = sum(closes[-10:]) / 10.0
    ma20 = sum(closes[-20:]) / 20.0
    ma60 = sum(closes[-min(60, len(closes)):]) / min(60, len(closes))

    er = compute_er(closes, 20)
    er8 = compute_er(closes, 8)

    h20 = max(r["high"] for r in rows[-20:])
    l20 = min(r["low"] for r in rows[-20:])
    h5_prev = max(r["high"] for r in rows[-6:-1])
    l5_prev = min(r["low"] for r in rows[-6:-1])
    pos_in_ch = (c - l20) / max(h20 - l20, 1e-6)

    item["code"] = contract
    item["priceDate"] = str(last["date"])[:10]
    item["calibParams"] = {"er_min": er_min, "er8_min": 0.38, "atr_mult": atr_mult, "mult": mult, "unit": cfg["unit"], "source": cfg.get("calib_source", "默认分层参数")}
    item["price"] = fmt(c)
    item["changePct"] = f"{ret:+.2f}%"
    item["changeDir"] = "up" if ret >= 0 else "down"
    item["dataQuality"] = verify_info["status"]
    item["dataQualityLabel"] = verify_info["label"]
    item["dataSource"] = verify_info.get("src", verify_info["label"])
    item["rolloverNotice"] = f"主力自动换月：{rolled_from} → {contract}（本日切换冷却保护）" if rolled_from else None
    item["basisNote"] = f"{last['date'][5:]} 收盘（{verify_info['src']} · ER20={er:.2f} · ER8={er8:.2f} · ATR20={atr20:.1f}）"

    short_dir = "bull" if (c > ma10 and ret > -0.8) else ("bear" if (c < ma10 and ret < 0.8) else "watch")
    short_txt = "▲ 站上MA10" if short_dir == "bull" else ("▼ 承压MA10" if short_dir == "bear" else "⏸ 短期震荡")
    med_dir = "bull" if (er >= er_min and c > ma20) else ("bear" if (er >= er_min and c < ma20) else "watch")
    med_txt = "▲ 趋势偏多" if med_dir == "bull" else ("▼ 趋势偏空" if med_dir == "bear" else "⏸ 震荡无势")
    long_dir = "bull" if (len(closes) >= 55 and c > ma60 * 1.015) else ("bear" if (len(closes) >= 55 and c < ma60 * 0.985) else "insuff")
    long_txt = "▲ 站稳MA60" if long_dir == "bull" else ("▼ 跌破MA60" if long_dir == "bear" else "⏸ 待确认")
    item["timeframes"] = {
        "short": {"dir": short_dir, "text": short_txt},
        "medium": {"dir": med_dir, "text": med_txt},
        "long": {"dir": long_dir, "text": long_txt},
    }

    trend_bias = 50 + (c - ma20) / max(atr20, 1e-6) * 15
    er_score = 50 + (er - 0.25) * (60 if c >= ma20 else -60)
    vol_score = _clamp_score(50 + (vol_ratio - 1.0) * 35)
    rr_score = 35

    # v12.0 硬否决仅保留 3 条真正红线（数据异常/交割换月流动性/极端跳空>2.5×ATR）+ 原油方向性逆势否决
    veto_reason = None
    crude_aligned_soft = False
    if verify_info["status"] == "dual_mismatch":
        veto_reason = ("⏸ 观望", "数据源异常或过期，暂不入场", verify_info["detail"], "等新浪与东财恢复一致且行情有效")
    elif rolled_from:
        veto_reason = (
            "⏸ 观望",
            f"主力已换月（{rolled_from}→{contract}），切换日冷却",
            f"系统检测到主力合约已从 {rolled_from} 切换至 {contract}，换月首日暂停开新仓，防止移仓换月波动失真。",
            f"次日按 {contract} 独立 K 线重新评估信号"
        )
    elif atr20 <= 1e-6 or h20 <= l20:
        veto_reason = (
            "⏸ 观望",
            "合约流动性异常（零波动），暂不入场",
            f"{contract} 近 20 日波幅归零或行情停滞，触发流动性异常熔断。",
            "等待正常连续成交恢复后再评估"
        )
    elif last["high"] == last["low"] and abs(ret) >= 3.5:
        veto_reason = (
            "⏸ 观望",
            "一字涨跌停封板，无法正常成交冷却",
            f"{contract} 最新交易日出现一字板封停（涨跌 {ret:+.2f}%），存在极端流动性与滑点风险，强制观望。",
            "等待开板并恢复正常日内波动后再评估"
        )
    elif gap > 2.5 * atr20 or day_move > 3.0 * atr20:
        veto_reason = (
            "⏸ 观望",
            "单日异常跳空，强制冷却避险",
            f"最新跳空({gap:.1f})或波幅({day_move:.1f})超限（ATR20={atr20:.1f}），防止极端行情误触发。",
            "等连续 2 日波幅回归正常后重评"
        )
    elif item["id"] in ("bu", "p") and crude_ctx is not None:
        r1_thr, r3_thr = (2.5, 3.5) if item["id"] == "bu" else (3.0, 5.0)
        cname = "沥青" if item["id"] == "bu" else "棕榈油"
        sc_surge = (crude_ctx["ret3"] > r3_thr or crude_ctx["ret1"] > r1_thr)
        sc_plunge = (crude_ctx["ret3"] < -r3_thr or crude_ctx["ret1"] < -r1_thr)
        if sc_surge and c < ma20:
            veto_reason = (
                "⏸ 观望",
                "原油强势脉冲，暂禁逆势做空",
                f"{crude_ctx.get('contract','SC')} 拉升（1日 {crude_ctx['ret1']:+.2f}% / 3日 {crude_ctx['ret3']:+.2f}%），量化否决逆原油空{cname}。",
                f"等原油转跌且{cname}破 {fmt(ma10)}"
            )
        elif sc_plunge and c > ma20:
            veto_reason = (
                "⏸ 观望",
                "原油急跌冲击，暂禁逆势做多",
                f"{crude_ctx.get('contract','SC')} 下挫（1日 {crude_ctx['ret1']:+.2f}% / 3日 {crude_ctx['ret3']:+.2f}%），量化否决逆原油多{cname}。",
                f"等原油企稳且{cname}破 {fmt(h20)}"
            )
        elif (sc_plunge and c < ma20) or (sc_surge and c > ma20):
            # v12.0 原油方向性门控：顺势方向放行并降仓 50%
            crude_aligned_soft = True

    oi_res = evaluate_oi_confirmation(rows)
    ts_res = term_ctx if isinstance(term_ctx, dict) else compute_term_structure(c, 0.0, 4, contract, "")
    fund_res = fund_ctx if isinstance(fund_ctx, dict) else {
        "available": False, "stale": False, "raw_score": 0.0, "effective_score": 0.0,
        "decay_factor": 1.0, "score": 50, "regime": "未配置(中性)", "updated_at": "", "summary": "未传入基本面台账，默认中性。"
    }

    # v12.0 双引擎判定：主趋势引擎(20日ER>=er_min) + 轻仓波段子引擎(8日ER>=0.38 + 5日突破/通道极值反转 + 非减仓)
    cand_dir = None
    signal_mode = "trend"
    base_size_mult = 1.0
    swing_trigger_note = ""

    if not veto_reason:
        if er >= er_min and c > ma20:
            cand_dir = "bull"
            signal_mode = "trend"
            base_size_mult = 1.0
        elif er >= er_min and c < ma20:
            cand_dir = "bear"
            signal_mode = "trend"
            base_size_mult = 1.0
        elif er8 >= 0.38 and not (oi_res.get("available") and oi_res.get("shrinking_veto")):
            if c > h5_prev or (pos_in_ch <= 0.14 and ret > 0.35):
                cand_dir = "bull"
                signal_mode = "swing"
                base_size_mult = 0.40
                swing_trigger_note = "5日高点突破" if c > h5_prev else "20日通道下沿衰竭反抽"
            elif c < l5_prev or (pos_in_ch >= 0.86 and ret < -0.35):
                cand_dir = "bear"
                signal_mode = "swing"
                base_size_mult = 0.40
                swing_trigger_note = "5日低点跌破" if c < l5_prev else "20日通道上沿衰竭回落"

    # v12.0 分级降仓软惩罚（不再一刀切硬否决）
    size_mult = base_size_mult
    tp_tighten = 1.0
    soft_penalties = []
    if not veto_reason and cand_dir in ("bull", "bear"):
        if crude_aligned_soft:
            size_mult = max(0.25, size_mult * 0.50)
            soft_penalties.append("原油顺势脉冲降仓50%")
        if oi_res.get("available") and oi_res.get("shrinking_veto"):
            size_mult = max(0.25, size_mult * 0.50)
            tp_tighten *= 0.85
            soft_penalties.append(f"持仓量缩减降仓50%({oi_res['regime']})")
        if ts_res.get("available") and ts_res.get("veto_dir") == cand_dir:
            size_mult = max(0.25, size_mult * 0.50)
            tp_tighten *= 0.85
            soft_penalties.append(f"期限结构逆势降仓50%+缩盈({ts_res['regime']})")
        if fund_res.get("available") and not fund_res.get("stale"):
            f_eff = float(fund_res.get("effective_score", 0.0))
            if (cand_dir == "bull" and f_eff <= -0.45 and er < er_min + 0.10) or (cand_dir == "bear" and f_eff >= 0.45 and er < er_min + 0.10):
                size_mult = max(0.25, size_mult * 0.50)
                tp_tighten *= 0.90
                soft_penalties.append(f"基本面背离降仓50%({fund_res['regime']})")

    rr_val = None
    min_rr_gate = 1.5 if signal_mode == "swing" else 1.8
    eff_atr_mult = round(atr_mult * 0.72, 2) if signal_mode == "swing" else atr_mult
    size_pct = int(round(size_mult * 100))
    pen_suffix = f"（软降仓：{'；'.join(soft_penalties)}）" if soft_penalties else ""

    if not veto_reason and cand_dir == "bull":
        # v12.0 双笔阶梯入场：首笔40%右侧突破确认 + 次笔60% 0.3–0.6×ATR 浅回踩区
        t1_entry = round_to_tick(c, tick, dec)
        t2_lo = round_to_tick(max(ma20 if signal_mode == "trend" else l20, c - 0.60 * atr20), tick, dec)
        t2_hi = round_to_tick(max(t2_lo, c - 0.30 * atr20), tick, dec)
        entry_low, entry_high = normalize_entry_band(t2_lo, t1_entry, tick, dec)
        entry_mid = 0.40 * t1_entry + 0.60 * ((t2_lo + t2_hi) / 2.0)

        raw_stop = (h20 - eff_atr_mult * atr20) if signal_mode == "trend" else (entry_mid - eff_atr_mult * atr20)
        stop = round_to_tick(min(raw_stop, entry_mid - (1.0 if signal_mode == "swing" else 1.2) * atr20), tick, dec)
        risk_pts = max(entry_mid - stop, 1e-6)
        raw_t1_mult = (1.7 if signal_mode == "swing" else 3.0) * tp_tighten
        t1_dist = max(raw_t1_mult * atr20, (min_rr_gate + 0.05) * risk_pts)
        t2_dist = max((3.0 if signal_mode == "swing" else 4.5) * atr20, t1_dist + 0.8 * atr20)
        t1 = round_to_tick(entry_mid + t1_dist, tick, dec)
        t2 = round_to_tick(entry_mid + t2_dist, tick, dec)
        rr_val = (t1 - entry_mid) / risk_pts

        if rr_val < min_rr_gate or not validate_trade_levels("bull", entry_low, entry_high, stop, t1, t2):
            veto_reason = ("⏸ 观望", f"多头信号但盈亏比仅 {rr_val:.1f}:1，不追高", f"虽满足多头条件（ER20={er:.2f}/ER8={er8:.2f}），但赔率低于 {min_rr_gate:.1f}:1 门槛。", f"等回踩 {fmt(t2_lo)}–{fmt(t2_hi)} 再试多")
        else:
            risk_lot = round(risk_pts * mult)
            rr_score = _clamp_score(55 + (rr_val - 1.5) * 20)
            item["mainSignal"] = "bull"
            item["mainLabel"] = f"▲ 波段轻多({size_pct}%)" if signal_mode == "swing" else (f"▲ 轻仓看涨({size_pct}%)" if size_pct < 100 else "▲ 看涨")
            item["quickTip"] = f"{'轻仓波段多' if signal_mode == 'swing' else '趋势偏多'}（{size_pct}%仓·R:R {rr_val:.1f}:1），40%底仓+60%浅回踩"
            item["actionSummary"] = (
                f"{'波段子引擎触发（8日ER=' + f'{er8:.2f}≥0.38·{swing_trigger_note}）' if signal_mode == 'swing' else f'主趋势引擎（20日ER={er:.2f}≥{er_min}且站稳MA20={fmt(ma20)}）'}，"
                f"双笔阶梯入场（40%右侧 {fmt(t1_entry)} + 60%浅回踩 {fmt(t2_lo)}–{fmt(t2_hi)}），T1 先平半仓锁利（R:R {rr_val:.2f}:1）{pen_suffix}。"
            )
            item["tradeParams"] = {
                "signalMode": signal_mode,
                "sizeMult": round(size_mult, 2),
                "softPenalties": soft_penalties,
                "entry": f"{fmt(entry_low)} – {fmt(entry_high)}",
                "entrySub": f"双笔阶梯（40%右侧{fmt(t1_entry)}+60%回踩{fmt(t2_lo)}–{fmt(t2_hi)}）",
                "tranchePlan": {"tranche1Pct": 40, "tranche1Px": t1_entry, "tranche2Pct": 60, "tranche2Low": t2_lo, "tranche2High": t2_hi},
                "stopLoss": f"{fmt(stop)}",
                "stopLossSub": f"{eff_atr_mult}×ATR + 防洗盘收盘/0.3ATR缓冲 · 风险约{risk_lot:,}元/手",
                "takeProfit": f"{fmt(t1)} / {fmt(t2)}",
                "takeProfitSub": f"T1平半仓锁利(R:R {rr_val:.1f}:1) · 余仓博T2",
                "sizing": f"建议仓位 {size_pct}% · 单手风险约 {risk_lot:,} 元（≤1%权益）",
                "riskPerLot": risk_lot,
                "marginPerLot": round(c * mult * cfg["margin_rate"]),
                "rrRatio": round(rr_val, 2),
                "bar": {"min": stop, "max": t2, "curr": c, "entryLow": entry_low, "entryHigh": entry_high, "stop": stop, "tp": t1, "dir": "bull"}
            }
            item["watchLines"] = None
            item["watchReason"] = None
    elif not veto_reason and cand_dir == "bear":
        t1_entry = round_to_tick(c, tick, dec)
        t2_lo = round_to_tick(c + 0.30 * atr20, tick, dec)
        t2_hi = round_to_tick(min(ma20 if signal_mode == "trend" else h20, c + 0.60 * atr20), tick, dec)
        if t2_hi < t2_lo:
            t2_hi = round_to_tick(c + 0.60 * atr20, tick, dec)
        entry_low, entry_high = normalize_entry_band(t1_entry, t2_hi, tick, dec)
        entry_mid = 0.40 * t1_entry + 0.60 * ((t2_lo + t2_hi) / 2.0)

        raw_stop = (l20 + eff_atr_mult * atr20) if signal_mode == "trend" else (entry_mid + eff_atr_mult * atr20)
        stop = round_to_tick(max(raw_stop, entry_mid + (1.0 if signal_mode == "swing" else 1.2) * atr20), tick, dec)
        risk_pts = max(stop - entry_mid, 1e-6)
        raw_t1_mult = (1.7 if signal_mode == "swing" else 3.0) * tp_tighten
        t1_dist = max(raw_t1_mult * atr20, (min_rr_gate + 0.05) * risk_pts)
        t2_dist = max((3.0 if signal_mode == "swing" else 4.5) * atr20, t1_dist + 0.8 * atr20)
        t1 = round_to_tick(entry_mid - t1_dist, tick, dec)
        t2 = round_to_tick(entry_mid - t2_dist, tick, dec)
        rr_val = (entry_mid - t1) / risk_pts

        if rr_val < min_rr_gate or not validate_trade_levels("bear", entry_low, entry_high, stop, t1, t2):
            veto_reason = ("⏸ 观望", f"空头信号但盈亏比仅 {rr_val:.1f}:1，不追空", f"虽满足空头条件（ER20={er:.2f}/ER8={er8:.2f}），但赔率低于 {min_rr_gate:.1f}:1 门槛。", f"等反抽 {fmt(t2_lo)}–{fmt(t2_hi)} 再试空")
        else:
            risk_lot = round(risk_pts * mult)
            rr_score = _clamp_score(55 + (rr_val - 1.5) * 20)
            item["mainSignal"] = "bear"
            item["mainLabel"] = f"▼ 波段轻空({size_pct}%)" if signal_mode == "swing" else (f"▼ 轻仓看空({size_pct}%)" if size_pct < 100 else "▼ 看空")
            item["quickTip"] = f"{'轻仓波段空' if signal_mode == 'swing' else '趋势偏空'}（{size_pct}%仓·R:R {rr_val:.1f}:1），40%底仓+60%浅反抽"
            item["actionSummary"] = (
                f"{'波段子引擎触发（8日ER=' + f'{er8:.2f}≥0.38·{swing_trigger_note}）' if signal_mode == 'swing' else f'主趋势引擎（20日ER={er:.2f}≥{er_min}且承压MA20={fmt(ma20)}）'}，"
                f"双笔阶梯入场（40%右侧 {fmt(t1_entry)} + 60%浅反抽 {fmt(t2_lo)}–{fmt(t2_hi)}），T1 先平半仓锁利（R:R {rr_val:.2f}:1）{pen_suffix}。"
            )
            item["tradeParams"] = {
                "signalMode": signal_mode,
                "sizeMult": round(size_mult, 2),
                "softPenalties": soft_penalties,
                "entry": f"{fmt(entry_low)} – {fmt(entry_high)}",
                "entrySub": f"双笔阶梯（40%右侧{fmt(t1_entry)}+60%反抽{fmt(t2_lo)}–{fmt(t2_hi)}）",
                "tranchePlan": {"tranche1Pct": 40, "tranche1Px": t1_entry, "tranche2Pct": 60, "tranche2Low": t2_lo, "tranche2High": t2_hi},
                "stopLoss": f"{fmt(stop)}",
                "stopLossSub": f"{eff_atr_mult}×ATR + 防洗盘收盘/0.3ATR缓冲 · 风险约{risk_lot:,}元/手",
                "takeProfit": f"{fmt(t1)} / {fmt(t2)}",
                "takeProfitSub": f"T1平半仓锁利(R:R {rr_val:.1f}:1) · 余仓博T2",
                "sizing": f"建议仓位 {size_pct}% · 单手风险约 {risk_lot:,} 元（≤1%权益）",
                "riskPerLot": risk_lot,
                "marginPerLot": round(c * mult * cfg["margin_rate"]),
                "rrRatio": round(rr_val, 2),
                "bar": {"min": t2, "max": stop, "curr": c, "entryLow": entry_low, "entryHigh": entry_high, "stop": stop, "tp": t1, "dir": "bear"}
            }
            item["watchLines"] = None
            item["watchReason"] = None
    elif not veto_reason:
        veto_reason = ("⏸ 观望", f"震荡无势（ER20={er:.2f} / ER8={er8:.2f}），暂不入场", f"20日ER={er:.2f}(<{er_min}) 且 8日波段ER={er8:.2f}(未达0.38突破门槛)，位于 20 日通道 {pos_in_ch*100:.0f}% 分位。", f"▲ 破 {fmt(h5_prev)} 触发波段多 / ▼ 破 {fmt(l5_prev)} 触发波段空")

    if veto_reason:
        item["mainSignal"] = "watch"
        item["mainLabel"] = veto_reason[0]
        item["quickTip"] = veto_reason[1]
        item["actionSummary"] = veto_reason[2]
        item["tradeParams"] = None
        item["watchLines"] = {
            "entry": f"暂不入场（{veto_reason[3]}）",
            "stopLoss": f"触发后按 {atr_mult}×ATR（≈{atr_mult*atr20:.0f}点）设止损",
            "takeProfit": "主趋势 R:R ≥ 1.8:1 / 波段子引擎 R:R ≥ 1.5:1",
            "channelBar": {"low": round_to_tick(l20, tick, dec), "high": round_to_tick(h20, tick, dec), "curr": round_to_tick(c, tick, dec), "ma20": round_to_tick(ma20, tick, dec)}
        }
        item["watchReason"] = {"whyNot": veto_reason[2], "trigger": veto_reason[3]}

    # v12.0 主力代理双轨映射（如 BU2706 / JD2706）：无论观望或出信号，价格/涨跌幅/通道条均严格还原至指定合约
    if proxy_ctx and isinstance(proxy_ctx, dict):
        p_close = float(proxy_ctx["proxy_close"])
        t_close = float(proxy_ctx["target_close"])
        if item.get("tradeParams") is not None:
            item["tradeParams"] = map_proxy_levels(
                item["tradeParams"],
                proxy_close=p_close,
                target_close=t_close,
                tick=tick,
                dec=dec,
                proxy_code=proxy_ctx["proxy_code"],
                target_code=contract,
            )
        elif isinstance(item.get("watchLines"), dict) and isinstance(item["watchLines"].get("channelBar"), dict):
            spread = t_close - p_close
            cb = item["watchLines"]["channelBar"]
            item["watchLines"]["channelBar"] = {
                "low": round_to_tick(float(cb["low"]) + spread, tick, dec),
                "high": round_to_tick(float(cb["high"]) + spread, tick, dec),
                "curr": round_to_tick(t_close, tick, dec),
                "ma20": round_to_tick(float(cb["ma20"]) + spread, tick, dec),
            }
        item["price"] = fmt(t_close)
        t_prev = proxy_ctx.get("target_prev_close")
        if t_prev and float(t_prev) > 0:
            t_ret = (t_close / float(t_prev) - 1.0) * 100.0
            item["changePct"] = f"{t_ret:+.2f}%"
            item["changeDir"] = "up" if t_ret >= 0 else "down"

    if sub_ctx and isinstance(sub_ctx, dict):
        item["subContractSignal"] = sub_ctx

    item["quantScores"] = [
        {"label": f"动量效率 (20日ER={er:.2f} / 8日ER={er8:.2f})", "score": _clamp_score(er_score), "note": f"主趋势ER20={er:.2f}(门槛{er_min}) · 波段ER8={er8:.2f}(门槛0.38)"},
        {"label": "均线结构 (MA10 / MA20 / MA60)", "score": _clamp_score(trend_bias), "note": f"MA10={fmt(ma10)} · MA20={fmt(ma20)} · MA60={fmt(ma60)}"},
        {"label": "波动率状态 (ATR20 / ATR60)", "score": vol_score, "note": f"ATR20={atr20:.1f}（相对 60 日均波 {vol_ratio:.2f}×）"},
        {"label": f"统计赔率 ({'波段R:R≥1.5' if signal_mode=='swing' else '主趋势R:R≥1.8'})", "score": rr_score, "note": (f"实时盈亏比 {rr_val:.2f}:1，{'达标放行' if (rr_val >= min_rr_gate and not veto_reason) else '低于门槛'}" if rr_val is not None else "未触发有效趋势/波段或已由红线风控否决")},
        {"label": f"持仓量共振 ({oi_res['regime']})", "score": oi_res["score"], "note": oi_res["note"]},
        {"label": f"期限结构 ({ts_res['regime']})", "score": ts_res["score"], "note": ts_res["note"]},
        {"label": f"基本面量化 ({fund_res['regime']})", "score": fund_res["score"], "note": fund_res.get("summary") or "基本面因子中性。"},
    ]
    item["factorSignals"] = {
        "oi": oi_res,
        "term_structure": ts_res,
        "fundamentals": fund_res,
        "signal_mode": signal_mode,
        "er8": round(er8, 3),
        "size_mult": round(size_mult, 2),
        "soft_penalties": soft_penalties,
    }
    item["modelDiff"] = f"v12.0 双引擎+分级降仓+双笔阶梯入场：{verify_info['detail']}。融合 20日主趋势 + 8日轻仓波段、3红线/软降仓门控、7日基本面TTL衰减与防洗盘移动止盈。"
    item["facts"] = [
        f"{last['date']} {contract} 最新收盘 {fmt(c)} {cfg['unit']}（日涨跌 {ret:+.2f}%，开 {fmt(o)} / 高 {fmt(last['high'])} / 低 {fmt(last['low'])}）。",
        f"20 日通道 [{fmt(l20)}, {fmt(h20)}]，当前位于 {pos_in_ch*100:.0f}% 分位，MA20={fmt(ma20)}，ATR20={atr20:.1f}，ER20={er:.2f} / ER8={er8:.2f}。",
        f"数据质量校验：{verify_info['detail']}；合约乘数 {mult} 单位/手。"
    ]
    if rolled_from:
        item["facts"].insert(0, f"主力合约自动换月提醒：由 {rolled_from} 切换至 {contract}，切换日自动进入冷却观望。")
    if item["id"] in ("bu", "p") and crude_ctx is not None:
        item["facts"].append(f"关联原油 {crude_ctx.get('contract','SC')}（{crude_ctx['date']}）收盘 {crude_ctx['close']}，1日 {crude_ctx['ret1']:+.2f}% / 3日 {crude_ctx['ret3']:+.2f}%。")
    return item


def record_and_score_history(hist_path: Path, item: dict, last_bar: dict, now_str: str, strict_limit_fill: bool = False):
    """自动记录当日信号并按次日高低收盘价结算此前未平仓方向信号（无前视偏差）。"""
    if hist_path.exists():
        hist = json.loads(hist_path.read_text(encoding="utf-8"))
    else:
        hist = {"updated_at": now_str, "summary": {}, "records": []}
    records = hist.get("records") or []
    cid = item["id"]
    contract = item["code"]
    bar_date = str(last_bar["date"])[:10]
    op = float(last_bar.get("open") or last_bar["close"])
    hi, lo, cl = float(last_bar["high"]), float(last_bar["low"]), float(last_bar["close"])

    # 1. 结算该品种此前的 open 方向信号（若当日为 dual_mismatch 隔离脏数据，严禁用来结算历史持仓）
    is_quarantined_bar = (item.get("dataQuality") == "dual_mismatch")
    for rec in ([] if is_quarantined_bar else records):
        if rec.get("id") == cid and rec.get("contract") != contract and rec.get("outcome") == "open" and rec.get("date") < bar_date:
            mtm = float(rec.get("mtm_r") or 0.0)
            rec["outcome"] = "rollover_exit"
            rec["r_multiple"] = round(mtm, 2)
            rec["note"] = f"{bar_date} 主力换月至 {contract}，旧合约按最后浮盈结算（{mtm:+.2f}R）"
            continue
        if rec.get("id") == cid and rec.get("contract") == contract and rec.get("outcome") == "open" and rec.get("date") < bar_date:
            e = rec.get("entry_mid")
            sl = rec.get("stop")
            tp = rec.get("tp1")
            if e and sl and tp:
                age_days = 0
                try:
                    age_days = (datetime.date.fromisoformat(bar_date) - datetime.date.fromisoformat(rec["date"][:10])).days
                except Exception:
                    pass
                e_lo = rec.get("entry_low")
                e_hi = rec.get("entry_high")
                if e_lo is not None and e_hi is not None and not rec.get("entry_touched"):
                    band_lo, band_hi = min(float(e_lo), float(e_hi)), max(float(e_lo), float(e_hi))
                    if hi >= band_lo and lo <= band_hi:
                        rec["entry_touched"] = True
                        rec["touched_date"] = bar_date
                enforce_fill = bool(strict_limit_fill or rec.get("limit_order"))
                if enforce_fill and e_lo is not None and e_hi is not None and not rec.get("entry_touched"):
                    if age_days >= 4:
                        rec["outcome"] = "missed_fill"
                        rec["r_multiple"] = None
                        rec["note"] = f"{bar_date} 连续未触及入手区 [{min(float(e_lo), float(e_hi))}, {max(float(e_lo), float(e_hi))}]，挂单失效（踏空）"
                    else:
                        rec["note"] = f"{bar_date} 尚未触及入手区，挂单继续等待回抽"
                    continue
                if rec["signal"] == "bull":
                    risk = max(e - sl, 1e-6)
                    eff_sl = e if rec.get("breakeven_armed") else sl
                    be_whipsaw_buf = 0.3 * (risk / 1.8) if rec.get("breakeven_armed") else 0.0
                    be_triggered = (lo <= eff_sl - be_whipsaw_buf) or (lo <= eff_sl and cl <= eff_sl) if rec.get("breakeven_armed") else (lo <= eff_sl)
                    if rec.get("breakeven_armed") and lo <= eff_sl and not be_triggered:
                        rec["whipsaw_saved"] = int(rec.get("whipsaw_saved") or 0) + 1
                        rec["note"] = f"{bar_date} 下影线虚破保本位但收盘站回（防洗盘缓冲保护）"
                    if be_triggered:
                        exit_px = min(op, eff_sl) if op > 0 else eff_sl
                        r_val = round((exit_px - e) / risk, 2)
                        gapped = exit_px < eff_sl - 1e-6
                        if rec.get("breakeven_armed"):
                            rec["outcome"] = "breakeven_exit"
                            rec["r_multiple"] = min(0.0, r_val)
                            rec["note"] = f"{bar_date} {'跳空穿透保本位 ' + str(exit_px) if gapped else '收盘确认触发保本移动止损 ' + str(e)}（{rec['r_multiple']:+.2f}R）"
                        else:
                            rec["outcome"] = "hit_sl"
                            rec["r_multiple"] = min(-1.0, r_val)
                            rec["note"] = f"{bar_date} {'跳空穿透止损 ' + str(exit_px) if gapped else '触及止损线 ' + str(sl)}（{rec['r_multiple']:+.2f}R）"
                    elif hi >= tp:
                        rec["outcome"] = "hit_tp"
                        rec["r_multiple"] = round((tp - e) / risk, 2)
                        rec["note"] = f"{bar_date} 触及第一止盈目标 {tp}（+{rec['r_multiple']}R）"
                    elif age_days >= 21:
                        rec["outcome"] = "time_exit"
                        rec["r_multiple"] = round((cl - e) / risk, 2)
                        rec["note"] = f"{bar_date} 满 15 个交易日时间平仓（{rec['r_multiple']:+.2f}R）"
                    else:
                        if (hi - e) / risk >= 1.2:
                            rec["breakeven_armed"] = True
                        rec["mtm_r"] = round((cl - e) / risk, 2)
                elif rec["signal"] == "bear":
                    risk = max(sl - e, 1e-6)
                    eff_sl = e if rec.get("breakeven_armed") else sl
                    be_whipsaw_buf = 0.3 * (risk / 1.8) if rec.get("breakeven_armed") else 0.0
                    be_triggered = (hi >= eff_sl + be_whipsaw_buf) or (hi >= eff_sl and cl >= eff_sl) if rec.get("breakeven_armed") else (hi >= eff_sl)
                    if rec.get("breakeven_armed") and hi >= eff_sl and not be_triggered:
                        rec["whipsaw_saved"] = int(rec.get("whipsaw_saved") or 0) + 1
                        rec["note"] = f"{bar_date} 上影线虚破保本位但收盘回落（防洗盘缓冲保护）"
                    if be_triggered:
                        exit_px = max(op, eff_sl) if op > 0 else eff_sl
                        r_val = round((e - exit_px) / risk, 2)
                        gapped = exit_px > eff_sl + 1e-6
                        if rec.get("breakeven_armed"):
                            rec["outcome"] = "breakeven_exit"
                            rec["r_multiple"] = min(0.0, r_val)
                            rec["note"] = f"{bar_date} {'跳空穿透保本位 ' + str(exit_px) if gapped else '收盘确认触发保本移动止损 ' + str(e)}（{rec['r_multiple']:+.2f}R）"
                        else:
                            rec["outcome"] = "hit_sl"
                            rec["r_multiple"] = min(-1.0, r_val)
                            rec["note"] = f"{bar_date} {'跳空穿透止损 ' + str(exit_px) if gapped else '触及止损线 ' + str(sl)}（{rec['r_multiple']:+.2f}R）"
                    elif lo <= tp:
                        rec["outcome"] = "hit_tp"
                        rec["r_multiple"] = round((e - tp) / risk, 2)
                        rec["note"] = f"{bar_date} 触及第一止盈目标 {tp}（+{rec['r_multiple']}R）"
                    elif age_days >= 21:
                        rec["outcome"] = "time_exit"
                        rec["r_multiple"] = round((e - cl) / risk, 2)
                        rec["note"] = f"{bar_date} 满 15 个交易日时间平仓（{rec['r_multiple']:+.2f}R）"
                    else:
                        if (e - lo) / risk >= 1.2:
                            rec["breakeven_armed"] = True
                        rec["mtm_r"] = round((e - cl) / risk, 2)

    # 2. 写入或覆盖当日快照（按 date+id+contract 去重）
    tp_obj = item.get("tradeParams")
    bar_meta = (tp_obj or {}).get("bar") or {}
    has_band = ("entryLow" in bar_meta and "entryHigh" in bar_meta)
    entry_low_v = round(min(float(bar_meta["entryLow"]), float(bar_meta["entryHigh"])), 2) if has_band else None
    entry_high_v = round(max(float(bar_meta["entryLow"]), float(bar_meta["entryHigh"])), 2) if has_band else None
    entry_mid = round((entry_low_v + entry_high_v) / 2.0, 2) if has_band else None
    new_rec = {
        "date": bar_date,
        "id": cid,
        "contract": contract,
        "signal": item["mainSignal"],
        "label": item["mainLabel"],
        "ref_price": cl,
        "entry_low": entry_low_v,
        "entry_high": entry_high_v,
        "entry_mid": entry_mid,
        "entry_touched": False if item["mainSignal"] in ("bull", "bear") else None,
        "stop": bar_meta.get("stop"),
        "tp1": bar_meta.get("tp"),
        "outcome": "open" if item["mainSignal"] in ("bull", "bear") else "watch",
        "r_multiple": None,
        "note": item.get("quickTip") or item.get("actionSummary", "")[:48]
    }
    prev_same = next((r for r in records if r.get("date") == bar_date and r.get("id") == cid and r.get("contract") == contract), None)
    if prev_same and prev_same.get("signal") == new_rec["signal"]:
        if prev_same.get("entry_touched"):
            new_rec["entry_touched"] = True
            if prev_same.get("touched_date"):
                new_rec["touched_date"] = prev_same["touched_date"]
        if prev_same.get("breakeven_armed"):
            new_rec["breakeven_armed"] = True
    records = [r for r in records if not (r.get("date") == bar_date and r.get("id") == cid and r.get("contract") == contract)]
    records.insert(0, new_rec)
    records = records[:180]

    closed_rs = [float(r["r_multiple"]) for r in records if r.get("r_multiple") is not None]
    wins = sum(1 for r in records if r.get("outcome") in ("hit_tp", "dir_correct") or (r.get("outcome") in ("time_exit", "rollover_exit") and (r.get("r_multiple") or 0) > 0))
    losses = sum(1 for r in records if r.get("outcome") == "hit_sl" or (r.get("outcome") in ("time_exit", "rollover_exit") and (r.get("r_multiple") or 0) < 0))
    breakevens = sum(1 for r in records if r.get("outcome") == "breakeven_exit" or (r.get("outcome") in ("time_exit", "rollover_exit") and (r.get("r_multiple") or 0) == 0))
    denom = wins + losses + breakevens
    missed_fills = sum(1 for r in records if r.get("outcome") == "missed_fill")
    fill_denom = denom + missed_fills
    fill_rate_pct = round((denom / fill_denom) * 100.0, 1) if fill_denom > 0 else 100.0
    pos_rs = [x for x in closed_rs if x > 0]
    neg_rs = [abs(x) for x in closed_rs if x < 0]
    pos_r_sum = sum(pos_rs)
    neg_r_sum = sum(neg_rs)
    pf = round(pos_r_sum / neg_r_sum, 2) if neg_r_sum > 0 else (round(pos_r_sum, 2) if pos_r_sum > 0 else 0.0)
    if closed_rs:
        p_w = len(pos_rs) / len(closed_rs)
        p_l = len(neg_rs) / len(closed_rs)
        avg_w = (pos_r_sum / len(pos_rs)) if pos_rs else 0.0
        avg_l = (neg_r_sum / len(neg_rs)) if neg_rs else 0.0
        expectancy_r = round(p_w * avg_w - p_l * avg_l, 2)
    else:
        expectancy_r = 0.0
    # 按时间正序计算已实现累计 R 曲线的最大回撤（max_drawdown_r）与连续亏损统计
    cum_r, peak_r, max_dd_r = 0.0, 0.0, 0.0
    cur_loss_streak, max_consec_losses = 0, 0
    for r_item in reversed(records):
        if r_item.get("r_multiple") is not None:
            rv = float(r_item["r_multiple"])
            cum_r += rv
            peak_r = max(peak_r, cum_r)
            max_dd_r = max(max_dd_r, peak_r - cum_r)
            if rv < 0:
                cur_loss_streak += 1
                max_consec_losses = max(max_consec_losses, cur_loss_streak)
            elif rv > 0:
                cur_loss_streak = 0
    max_drawdown_r = round(max_dd_r, 2)
    by_comm = {}
    for sym_id in SYMBOL_MAP.keys():
        s_recs = [r for r in records if r.get("id") == sym_id]
        s_rs = [float(r["r_multiple"]) for r in s_recs if r.get("r_multiple") is not None]
        s_wins = sum(1 for r in s_recs if r.get("outcome") in ("hit_tp", "dir_correct") or (r.get("outcome") in ("time_exit", "rollover_exit") and (r.get("r_multiple") or 0) > 0))
        s_closed = len(s_rs)
        s_pos = [x for x in s_rs if x > 0]
        s_neg = [abs(x) for x in s_rs if x < 0]
        s_pf = round(sum(s_pos) / sum(s_neg), 2) if sum(s_neg) > 0 else (round(sum(s_pos), 2) if s_pos else 0.0)
        if s_closed:
            s_exp = round((len(s_pos) / s_closed) * (sum(s_pos) / len(s_pos) if s_pos else 0.0) - (len(s_neg) / s_closed) * (sum(s_neg) / len(s_neg) if s_neg else 0.0), 2)
        else:
            s_exp = 0.0
        by_comm[sym_id] = {
            "total": len(s_recs),
            "open": sum(1 for r in s_recs if r.get("outcome") == "open"),
            "closed": s_closed,
            "missed_fills": sum(1 for r in s_recs if r.get("outcome") == "missed_fill"),
            "win_rate_pct": round((s_wins / s_closed) * 100.0, 1) if s_closed else 0.0,
            "avg_r": round(sum(s_rs) / s_closed, 2) if s_closed else 0.0,
            "profit_factor": s_pf,
            "expectancy_r": s_exp,
        }
    hist["updated_at"] = now_str
    hist["summary"] = {
        "total_records": len(records),
        "directional_trades": sum(1 for r in records if r.get("signal") in ("bull", "bear")),
        "watch_vetoes": sum(1 for r in records if r.get("signal") == "watch"),
        "closed_wins": wins,
        "closed_losses": losses,
        "closed_breakevens": breakevens,
        "win_rate_pct": round((wins / denom) * 100.0, 1) if denom else 0.0,
        "avg_r": round(sum(closed_rs) / len(closed_rs), 2) if closed_rs else 0.0,
        "expectancy_r": expectancy_r,
        "profit_factor": pf,
        "missed_fills": missed_fills,
        "fill_rate_pct": fill_rate_pct,
        "max_drawdown_r": max_drawdown_r,
        "max_consec_losses": max_consec_losses,
        "current_loss_streak": cur_loss_streak,
        "by_commodity": by_comm,
    }
    hist["records"] = records
    safe_write_json(hist_path, hist)
    return hist



SECTOR_GROUPS = {
    "黑色系(焦煤/螺纹)": {"jm", "rb"},
    "原油联动(沥青/棕榈)": {"bu", "p"},
    "农畜系(生猪/鸡蛋)": {"lh", "jd"},
}




def load_calibrated_overrides(bt_report: dict, cid: str, base_cfg: dict, ref_date: datetime.date = None, max_age_days: int = 21) -> dict:
    """带严格样本外门禁与时效保护的参数回写：仅当真实历史回测未超期且 OOS 达标时才在安全边界内覆盖 ER/ATR。"""
    cfg = dict(base_cfg)
    cfg["calib_source"] = "默认分层参数"
    if not isinstance(bt_report, dict) or bt_report.get("mode") != "live_history":
        return cfg
    if ref_date is not None and bt_report.get("generated_at"):
        try:
            gen_d = datetime.date.fromisoformat(str(bt_report["generated_at"])[:10])
            if (ref_date - gen_d).days > max_age_days:
                cfg["calib_source"] = f"默认分层参数（回测已超{max_age_days}天过期）"
                return cfg
        except Exception:
            cfg["calib_source"] = "默认分层参数（回测时间戳异常）"
            return cfg
    rec = (bt_report.get("results") or {}).get(cid)
    if not rec:
        return cfg
    if rec.get("oos_passed_gate") is False or rec.get("insufficient_bars") is True or rec.get("beats_baseline") is False:
        cfg["calib_source"] = "默认分层参数（OOS门禁/样本量/基线对比未通过）"
        return cfg
    oos = rec.get("out_of_sample") or {}
    exp_r = oos.get("expectancy_r")
    exp_ok = True if exp_r is None else (float(exp_r) > 0.0)
    if (oos.get("trades", 0) >= 4
            and oos.get("profit_factor", 0.0) >= 1.25
            and oos.get("max_dd_pct", 99.0) <= 15.0
            and exp_ok):
        er_c = float(rec.get("recommended_er_min", cfg["er_min"]))
        atr_c = float(rec.get("recommended_atr_mult", cfg["atr_mult"]))
        cfg["er_min"] = round(max(0.28, min(0.42, er_c)), 2)
        cfg["atr_mult"] = round(max(1.6, min(2.5, atr_c)), 2)
        cfg["calib_source"] = f"Walk-Forward OOS校准(PF={oos['profit_factor']})"
    return cfg


def _parse_event_bj_dt(iso_str: str) -> datetime.datetime:
    bj = datetime.timezone(datetime.timedelta(hours=8))
    s = str(iso_str or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    return dt.replace(tzinfo=bj) if dt.tzinfo is None else dt.astimezone(bj)


def check_event_window(events_list: list, cid: str, now_dt: datetime.datetime, hours_ahead: int = 24):
    """检测未来 24 小时内是否有针对该品种的高危宏观/供需事件，输出事件风控提醒（兼容无时区与 Z 后缀时间）。"""
    bj = datetime.timezone(datetime.timedelta(hours=8))
    now_aware = now_dt.replace(tzinfo=bj) if now_dt.tzinfo is None else now_dt.astimezone(bj)
    hits = []
    for ev in (events_list or []):
        if ev.get("archived") or ev.get("impact") != "high":
            continue
        aff_ids = {a.get("id") for a in (ev.get("affected") or [])}
        if cid not in aff_ids:
            continue
        try:
            ev_dt = _parse_event_bj_dt(ev["timeISO"])
            delta_h = (ev_dt - now_aware).total_seconds() / 3600.0
            if 0 < delta_h <= hours_ahead:
                hits.append(f"{ev['title']}（约 {delta_h:.1f} 小时后）")
        except Exception:
            continue
    if hits:
        return f"24小时高危事件窗口：{'；'.join(hits)}，建议减半仓或避免隔夜裸露头寸"
    return None


def compute_portfolio_risk(commodities: list) -> dict:
    """计算 6 品种组合总风险暴露、同板块相关性重叠与 24h 高危事件窗口半仓风控预警。"""
    active = [c for c in commodities if c.get("mainSignal") in ("bull", "bear")]
    active_cnt = len(active)
    same_sector_alerts = []
    for sec_name, ids in SECTOR_GROUPS.items():
        dirs = [c["mainSignal"] for c in active if c.get("id") in ids]
        if len(dirs) >= 2 and len(set(dirs)) == 1:
            d_txt = "同向看涨" if dirs[0] == "bull" else "同向看空"
            same_sector_alerts.append(f"{sec_name}{d_txt}，建议合并风控 ≤1.5% 权益")

    event_flagged = [c for c in active if c.get("eventAlert")]
    all_alerts = list(same_sector_alerts)
    if event_flagged:
        ev_names = "、".join(c.get("name") or c.get("id", "") for c in event_flagged)
        all_alerts.append(f"24h高危事件窗口（{ev_names}），建议单笔风险减半至 ≤0.5%")

    raw_risk_pct = round(active_cnt * 1.0, 1)
    effective_cap = 3.0
    if active_cnt == 0:
        rec_per_trade = 1.0
    elif same_sector_alerts:
        rec_per_trade = round(min(0.75, effective_cap / active_cnt), 2)
    elif raw_risk_pct > effective_cap:
        rec_per_trade = round(effective_cap / active_cnt, 2)
    else:
        rec_per_trade = 1.0
    if event_flagged:
        rec_per_trade = round(min(rec_per_trade, 0.5), 2)

    if same_sector_alerts or event_flagged:
        status = "warn"
        summary = f"组合敞口 {active_cnt} 个（理论风险 {raw_risk_pct:.1f}%，建议单笔降至 ≤{rec_per_trade}%）· 风险提示：{'；'.join(all_alerts)}"
    elif raw_risk_pct > effective_cap:
        status = "warn"
        summary = f"组合敞口 {active_cnt} 个（理论风险 {raw_risk_pct:.1f}% > 3.0% 上限），建议等比缩仓至单笔 ≤{rec_per_trade}%"
    elif active_cnt == 0:
        status = "idle"
        summary = "当前 0 个方向敞口（全品种观望）· 组合风险 0.0% · 现金等待高赔率突破"
    else:
        status = "healthy"
        summary = f"组合健康 · 当前 {active_cnt} 个方向敞口（单笔风险 ≤{rec_per_trade}%，总风险 ≤{raw_risk_pct:.1f}%）· 无同板块相关性重叠"
    return {
        "status": status,
        "active_count": active_cnt,
        "raw_risk_pct": raw_risk_pct,
        "recommended_risk_per_trade_pct": rec_per_trade,
        "same_sector_warning": bool(same_sector_alerts),
        "event_window_count": len(event_flagged),
        "alerts": all_alerts,
        "summary": summary
    }



def write_run_status(status_path: Path, batch: str, succeeded: list, failed: list, duration_ms: int, now_str: str, mismatch_ids: list = None):
    """记录自动更新执行遥测（成功/失败/双源冲突品种列表与耗时），杜绝全冲突却显示 healthy=True 的静默误报。"""
    mm = list(mismatch_ids or [])
    payload = {
        "last_run_at": now_str,
        "batch": batch,
        "succeeded": succeeded,
        "failed": failed,
        "mismatch_ids": mm,
        "duration_ms": int(max(0, duration_ms)),
        "healthy": (len(failed) == 0 and len(mm) == 0)
    }
    safe_write_json(status_path, payload)
    return payload



def build_webhook_alert_payload(payload: dict, rolled_items: list, failed: list, now_str: str, webhook_url: str = ""):
    """仅当存在可出手方向信号、主力换月或采集故障时构造极简 Webhook 告警载荷（全观望无异常返回 None，零打扰）。"""
    actionable = [c for c in (payload.get("commodities") or []) if c.get("mainSignal") in ("bull", "bear")]
    src_mon = payload.get("source_monitor") or {}
    src_alert = bool(src_mon.get("has_alert"))
    if not actionable and not rolled_items and not failed and not src_alert:
        return None
    lines = [f"【期货报告 · 独立量化 v11.6】{now_str}"]
    if actionable:
        lines.append(f"活跃方向信号（{len(actionable)}）：")
        for c in actionable:
            tp = c.get("tradeParams") or {}
            lines.append(f"- {c['name']}({c['code']}) {c['mainLabel']} | 现价 {c['price']} | 入手 {tp.get('entry','—')} | 止损 {tp.get('stopLoss','—')} | 止盈 {tp.get('takeProfit','—')}")
    if rolled_items:
        lines.append("主力换月：" + "，".join(rolled_items))
    if src_alert and src_mon.get("summary"):
        lines.append("⚠️ 数据源预警：" + str(src_mon["summary"]))
    if failed:
        lines.append("采集异常（已暂停输出，绝不硬凑）：" + "，".join(f"{x.get('id')}({x.get('error','')[:24]})" for x in failed))
    text = "\n".join(lines)
    u = str(webhook_url or "").lower()
    if "feishu" in u or "larksuite" in u:
        return {"msg_type": "text", "content": {"text": text}}
    return {"msgtype": "text", "text": {"content": text}}


def send_webhook_alert(webhook_url: str, body: dict, timeout: int = 8) -> bool:
    """安全发送可选 Webhook 推送：空 URL/空载荷自动跳过，任何网络异常均静默降级不影响主流程。"""
    if not webhook_url or not body:
        return False
    try:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(webhook_url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:
        return False


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--batch", choices=["morning", "evening", "all"], required=True)
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="仅拉取与测算信号，不写回磁盘JSON")
    args = p.parse_args()
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    if not args.force and not is_trading_day(now.date()):
        print("非交易日，跳过。")
        return
    if not args.force and args.batch == "evening" and not is_evening_session_active(now.date()):
        print("节前无夜盘，跳过晚班更新。")
        return
    data_dir = Path(__file__).resolve().parent.parent / "data"
    f = data_dir / "latest.json"
    hist_path = data_dir / "signal_history.json"
    ev_path = data_dir / "events.json"
    events_list = (json.loads(ev_path.read_text(encoding="utf-8")).get("events") if ev_path.exists() else [])
    bt_path = data_dir / "backtest_report.json"
    bt_report = (json.loads(bt_path.read_text(encoding="utf-8")) if bt_path.exists() else {})
    payload = json.loads(f.read_text(encoding="utf-8"))
    targets = set(MORNING_IDS if args.batch == "morning" else (EVENING_IDS if args.batch == "evening" else MORNING_IDS + EVENING_IDS))
    t0 = time.time()
    prev_src_map = {c.get("id"): (c.get("dataSource") or c.get("dataQualityLabel") or "") for c in (payload.get("commodities") or [])}
    succeeded, failed, rolled_items = [], [], []
    crude_ctx = fetch_crude_context(now.date()) if ({"bu", "p"} & targets) else None
    for item in payload["commodities"]:
        if item["id"] in targets:
            cfg = load_calibrated_overrides(bt_report, item["id"], SYMBOL_MAP[item["id"]], ref_date=now.date())
            prev_contract = item.get("code", cfg["contract"])
            try:
                active_code, rolled = resolve_active_contract(cfg, prev_contract, now.date())
                rows, verify_info = fetch_kline_verified(cfg, active_code, now.date())
                has_night = item["id"] in EVENING_IDS
                rt_quote = fetch_realtime_quote(cfg, active_code)
                rows, rt_info = merge_realtime_bar(rows, rt_quote, now, has_night_session=has_night)
                if rt_info.get("rt_conflict"):
                    verify_info["detail"] = f"{verify_info.get('detail', '')} · {rt_info.get('conflict_detail', '实时快照冲突已拒收')}"
                elif rt_info.get("merged"):
                    if not rt_info.get("rt_verified") and verify_info.get("status") == "dual_ok":
                        verify_info["status"] = "single_fallback"
                        verify_info["label"] = "实时单源"
                        verify_info["src"] = f"{rt_info.get('rt_source', '实时')}(单源)"
                    verify_info["detail"] = f"{verify_info.get('detail', '')} · 已合并{rt_info.get('rt_source', '实时')}({rt_info.get('session_label', '')})"
                term_ctx = fetch_term_structure(cfg, active_code, rows[-1]["close"], now.date())
                fund_ctx = load_fundamental_factor(data_dir / "fundamentals.json", item["id"], now.date())
                target_rows = rows
                proxy_ctx = None
                if cfg.get("proxy_candidates") and active_code == cfg["contract"]:
                    for p_code in cfg["proxy_candidates"]:
                        try:
                            p_rows, _ = fetch_kline_verified(cfg, p_code, now.date())
                            if p_rows and len(p_rows) >= 21:
                                proxy_ctx = {
                                    "proxy_code": p_code,
                                    "proxy_close": p_rows[-1]["close"],
                                    "target_close": target_rows[-1]["close"],
                                    "target_prev_close": target_rows[-2]["close"] if len(target_rows) >= 2 else None,
                                }
                                rows = p_rows
                                break
                        except Exception:
                            continue
                sub_ctx = None
                if cfg.get("sub_contract"):
                    try:
                        s_rows, _ = fetch_kline_verified(cfg, cfg["sub_contract"], now.date())
                        spot_px = None
                        try:
                            f_json = json.loads((data_dir / "fundamentals.json").read_text(encoding="utf-8"))
                            spot_px = (f_json.get("commodities", {}).get(item["id"]) or {}).get("spot_price")
                        except Exception:
                            spot_px = None
                        sub_ctx = evaluate_sub_contract_signal(cfg["sub_contract"], s_rows, rows[-1]["close"], spot_price=spot_px, breakout_band=cfg.get("sub_breakout_band"))
                    except Exception:
                        sub_ctx = None
                quant_evaluate(item, rows, verify_info, cfg, crude_ctx=crude_ctx, active_contract=active_code, rolled_from=(prev_contract if rolled else None), term_ctx=term_ctx, fund_ctx=fund_ctx, proxy_ctx=proxy_ctx, sub_ctx=sub_ctx)
                sess_item = rt_info.get("session_label") or infer_session_label(now, has_night_session=has_night)
                item["dataSession"] = sess_item
                item["barDate"] = rows[-1]["date"]
                item["eventAlert"] = check_event_window(events_list, item["id"], now, hours_ahead=24)
                if not args.dry_run and should_record_official_history(sess_item, target_rows[-1]["date"], now.strftime("%Y-%m-%d")):
                    record_and_score_history(hist_path, item, target_rows[-1], now.strftime("%Y-%m-%d %H:%M:%S"))
                succeeded.append(item["id"])
                if rolled:
                    rolled_items.append(f"{item['name']}({prev_contract}->{active_code})")
                print(f"[OK] {item['name']}({active_code}{'*ROLL' if rolled else ''}) -> {item['price']} | {verify_info['label']} | {item['mainLabel']}")
            except Exception as e:
                failed.append({"id": item["id"], "error": str(e)})
                item["dataQuality"] = "dual_mismatch"
                item["dataQualityLabel"] = "数据源异常"
                item["dataSource"] = "采集失败"
                item["mainSignal"] = "watch"
                item["mainLabel"] = "⚠️ 暂停分析"
                item["tradeParams"] = None
                item["quickTip"] = "数据源采集失败，暂停输出方向与点位（绝不硬凑）"
                print(f"[WARN] {item['name']} 失败: {e}")
    payload["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    if succeeded:
        bar_dates = [c.get("barDate") for c in payload["commodities"] if c.get("barDate")]
        latest_bd = max(bar_dates) if bar_dates else now.strftime("%Y-%m-%d")
        sess_lbl = infer_session_label(now, has_night_session=True)
        payload["latest_bar_date"] = latest_bd
        payload["session_label"] = sess_lbl
        now_date_str = now.strftime("%Y-%m-%d")
        if latest_bd != now_date_str:
            payload["updated_date"] = f"{latest_bd} 交易日 · {now.strftime('%m-%d %H:%M')} {sess_lbl}"
        else:
            payload["updated_date"] = f"{latest_bd} {now.strftime('%H:%M')} {sess_lbl}"
    payload["portfolio_risk"] = compute_portfolio_risk(payload["commodities"])
    payload["source_monitor"] = detect_source_changes(prev_src_map, payload["commodities"], failed)
    payload["model_version"] = "v12.0"
    if args.dry_run:
        print("[DRY-RUN] 测算完成，未写入磁盘文件。")
    else:
        safe_write_json(f, payload)
        mismatch_ids = [c.get("id") for c in payload["commodities"] if c.get("dataQuality") == "dual_mismatch"]
        write_run_status(data_dir / "run_status.json", args.batch, succeeded, failed, int((time.time() - t0) * 1000), now.strftime("%Y-%m-%d %H:%M:%S"), mismatch_ids=mismatch_ids)
        wh_url = os.environ.get("QUANT_WEBHOOK_URL", "").strip()
        if wh_url:
            wh_body = build_webhook_alert_payload(payload, rolled_items, failed, now.strftime("%Y-%m-%d %H:%M:%S"), wh_url)
            if wh_body:
                send_webhook_alert(wh_url, wh_body)


if __name__ == "__main__":
    main()
