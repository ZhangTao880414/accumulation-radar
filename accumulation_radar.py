#!/usr/bin/env python3
"""
庄家收筹雷达 v2 — 横盘吸筹 + 方向化OI + 可验证信号

核心逻辑：
1. 庄家拉盘前必须先收筹 → 长期横盘+低量 = 收筹中
2. OI数量增长必须和价格变化联合解释，OI美元值上涨可能只是价格影响
3. 所有候选先通过成交额和盘口点差过滤，再进入策略排序
4. 每次榜单落库，并在24h/72h/168h后计算相对BTC的超额收益

模块：
A. 横盘收筹标的池（每天扫一次）→ 找正在被庄家收筹的币
B. 三策略扫描（每小时）→ 方向化OI、费率、横盘、市值联合评分
C. 信号验证 → 自动补充后续收益、MFE、MAE和BTC超额

数据源：币安合约API（免费公开，零成本）
"""

import json
import math
import os
import sys
import time
import requests
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path

# Windows GBK控制台不应因为emoji日志中断扫描或数据库写入。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass

# === 加载 .env ===
env_file = Path(__file__).parent / ".env.oi"
if env_file.exists():
    with open(env_file, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

# === 配置 ===
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
FAPI = "https://fapi.binance.com"
DB_PATH = Path(__file__).parent / "accumulation.db"
HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "accumulation-radar/2.0",
    "Accept": "application/json",
})

# 收筹标的池参数
MIN_SIDEWAYS_DAYS = 45        # 至少横盘45天
MAX_RANGE_PCT = 80            # 横盘期价格波动<80%（宽松点，庄家盘波动可以大）
MAX_AVG_VOL_USD = 20_000_000  # 日均成交<$20M（低量才是收筹）
MIN_DATA_DAYS = 50            # 至少50天数据

# OI异动参数
MIN_OI_DELTA_PCT = 3.0        # OI变化至少3%
MIN_OI_USD = 2_000_000        # 最低OI门槛 $2M

# 可交易性参数
MIN_TRADABLE_VOL_USD = 3_000_000
MAX_TRADABLE_SPREAD_BPS = 60
MAX_DILUTION_RATIO = 5.0
MAX_POOL_AGE_DAYS = 3

# 信号快照与验证
SIGNAL_HORIZONS_HOURS = (24, 72, 168)
MAX_SIGNALS_PER_STRATEGY = 10

# 放量突破参数
VOL_BREAKOUT_MULT = 3.0       # 当日Vol > 3x均值 = 放量


def http_get_json(url, params=None, timeout=10, retries=3):
    """带有限速和5xx重试的JSON请求。"""
    for attempt in range(retries):
        try:
            resp = HTTP.get(url, params=params, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (418, 429):
                retry_after = float(resp.headers.get("Retry-After", 2))
                time.sleep(min(max(retry_after, 1), 10))
                continue
            if resp.status_code >= 500 and attempt < retries - 1:
                time.sleep(attempt + 1)
                continue
            if resp.status_code >= 400:
                print(f"[API] {resp.status_code} {url}")
                return None
        except (requests.RequestException, ValueError) as exc:
            print(f"[API] {type(exc).__name__}: {url}")
            if attempt < retries - 1:
                time.sleep(attempt + 1)
    return None


def api_get(endpoint, params=None):
    """币安API请求"""
    return http_get_json(f"{FAPI}{endpoint}", params=params)


def safe_float(value, default=0.0):
    try:
        if value is None or value == "":
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def pct_change(current, previous):
    if not previous:
        return 0.0
    return (current - previous) / previous * 100.0


def spread_bps(bid, ask):
    if bid <= 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid * 10_000 if mid > 0 else None


def closed_klines(klines):
    """只保留已经收盘的K线，避免把当前未完成日线当成全天数据。"""
    now_ms = int(time.time() * 1000)
    result = []
    for row in klines or []:
        if not isinstance(row, list) or len(row) < 8:
            continue
        close_time = safe_float(row[6], now_ms + 1)
        if close_time < now_ms:
            result.append(row)
    return result


def parse_datetime(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).replace(
                tzinfo=timezone(timedelta(hours=8))
            )
        except (TypeError, ValueError):
            continue
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
        return parsed
    except (TypeError, ValueError):
        return None


def init_db():
    """初始化数据库"""
    conn = sqlite3.connect(str(DB_PATH))
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS watchlist (
        symbol TEXT PRIMARY KEY,
        coin TEXT,
        added_date TEXT,
        sideways_days INT,
        range_pct REAL,
        avg_vol REAL,
        low_price REAL,
        high_price REAL,
        current_price REAL,
        score REAL,
        status TEXT DEFAULT 'watching',
        last_oi_alert TEXT,
        notes TEXT
    )""")
    columns = {row[1] for row in c.execute("PRAGMA table_info(watchlist)").fetchall()}
    if "updated_at" not in columns:
        c.execute("ALTER TABLE watchlist ADD COLUMN updated_at TEXT")
    c.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT,
        alert_type TEXT,
        alert_time TEXT,
        price REAL,
        oi_delta_pct REAL,
        vol_ratio REAL,
        details TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS signal_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_ts INTEGER NOT NULL,
        signal_time TEXT NOT NULL,
        strategy TEXT NOT NULL,
        symbol TEXT NOT NULL,
        rank INTEGER,
        score REAL,
        price REAL,
        px_chg_24h REAL,
        px_chg_6h REAL,
        funding_pct REAL,
        annual_funding_pct REAL,
        oi_usd REAL,
        oi_qty_delta_6h REAL,
        oi_value_delta_6h REAL,
        market_cap REAL,
        fdv REAL,
        vol_24h REAL,
        spread_bps REAL,
        details TEXT,
        UNIQUE(signal_ts, strategy, symbol)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS signal_outcomes (
        signal_id INTEGER NOT NULL,
        horizon_hours INTEGER NOT NULL,
        return_pct REAL,
        mfe_pct REAL,
        mae_pct REAL,
        benchmark_return_pct REAL,
        evaluated_at TEXT NOT NULL,
        PRIMARY KEY (signal_id, horizon_hours)
    )""")
    conn.commit()
    return conn


def get_all_perp_symbols():
    """获取所有USDT永续合约"""
    info = api_get("/fapi/v1/exchangeInfo")
    if not isinstance(info, dict) or not isinstance(info.get("symbols"), list):
        return []
    return [s["symbol"] for s in info["symbols"]
            if s["quoteAsset"] == "USDT" 
            and s["contractType"] == "PERPETUAL"
            and s["status"] == "TRADING"]


def fetch_funding_intervals():
    """资金费率结算周期；接口不可用时按主流8小时处理。"""
    rows = api_get("/fapi/v1/fundingInfo") or []
    if not isinstance(rows, list):
        return {}
    intervals = {}
    for row in rows:
        symbol = row.get("symbol")
        hours = safe_float(row.get("fundingIntervalHours"), 8)
        if symbol and hours > 0:
            intervals[symbol] = hours
    return intervals


def annualized_funding_pct(funding_pct, interval_hours=8):
    """把单次结算费率折算成年化费率，便于跨合约比较。"""
    interval = interval_hours if interval_hours > 0 else 8
    return funding_pct * (24.0 / interval) * 365.0


def normalized_funding_pct(funding_pct, interval_hours=8):
    """折算成8小时等效费率，避免1h/4h/8h合约被混在一起打分。"""
    interval = interval_hours if interval_hours > 0 else 8
    return funding_pct * (8.0 / interval)


def funding_trend(current_pct, previous_pct):
    """区分真正转负、继续恶化和空头回补。"""
    delta = current_pct - previous_pct
    if previous_pct >= 0 and current_pct < 0:
        return "转负", delta
    if delta <= -0.01:
        return "加速", delta
    if delta >= 0.01:
        return "回升", delta
    return "平稳", delta


def compute_oi_metrics(oi_hist, current_price):
    """计算OI数量与名义值变化。数量变化才是新增/退出仓位的核心。"""
    points = []
    for row in oi_hist or []:
        ts = int(safe_float(row.get("timestamp"), 0))
        quantity = safe_float(row.get("sumOpenInterest"))
        value = safe_float(row.get("sumOpenInterestValue"))
        supply = safe_float(row.get("CMCCirculatingSupply"))
        if ts > 0 and quantity > 0:
            points.append({
                "ts": ts,
                "quantity": quantity,
                "value": value,
                "supply": supply,
            })
    if not points:
        return {}

    points.sort(key=lambda item: item["ts"])
    latest = points[-1]

    def delta_for_hours(hours):
        target_ts = latest["ts"] - hours * 3_600_000
        baseline = min(points, key=lambda item: abs(item["ts"] - target_ts))
        max_gap = max(90 * 60_000, int(hours * 0.5 * 3_600_000))
        if abs(baseline["ts"] - target_ts) > max_gap:
            return 0.0, 0.0
        qty_delta = pct_change(latest["quantity"], baseline["quantity"])
        value_delta = pct_change(latest["value"], baseline["value"])
        return qty_delta, value_delta

    d1_qty, d1_value = delta_for_hours(1)
    d6_qty, d6_value = delta_for_hours(6)
    d24_qty, d24_value = delta_for_hours(24)
    oi_usd = latest["value"]
    if oi_usd <= 0 and current_price > 0:
        oi_usd = latest["quantity"] * current_price

    return {
        "oi_qty": latest["quantity"],
        "oi_usd": oi_usd,
        "circ_supply": latest["supply"],
        "d1h_qty": d1_qty,
        "d1h_value": d1_value,
        "d6h_qty": d6_qty,
        "d6h_value": d6_value,
        "d24h_qty": d24_qty,
        "d24h_value": d24_value,
    }


def price_changes_from_klines(klines, current_price):
    """使用1小时K线计算与OI窗口一致的1h/6h/24h价格变化。"""
    rows = [row for row in klines or [] if isinstance(row, list) and len(row) >= 5]
    if not rows or current_price <= 0:
        return {"d1h": 0.0, "d6h": 0.0, "d24h": 0.0}

    def change_for_hours(hours):
        index = max(0, len(rows) - hours - 1)
        anchor = safe_float(rows[index][4])
        return pct_change(current_price, anchor)

    return {
        "d1h": change_for_hours(1),
        "d6h": change_for_hours(6),
        "d24h": change_for_hours(24),
    }


def classify_oi_regime(oi_delta_pct, price_delta_pct):
    """结合持仓数量与同周期价格变化解释资金行为。"""
    threshold = MIN_OI_DELTA_PCT
    price_flat = 3.0
    if oi_delta_pct >= threshold and abs(price_delta_pct) < price_flat:
        return {"code": "dark_flow", "label": "暗流吸筹", "scoreable": True}
    if oi_delta_pct >= threshold and price_delta_pct >= price_flat:
        return {"code": "long_build", "label": "多头加仓", "scoreable": True}
    if oi_delta_pct >= threshold and price_delta_pct <= -price_flat:
        return {"code": "short_build", "label": "空头加仓", "scoreable": False}
    if oi_delta_pct <= -threshold and price_delta_pct >= price_flat:
        return {"code": "short_squeeze", "label": "空头挤压", "scoreable": False}
    if oi_delta_pct <= -threshold and price_delta_pct <= -price_flat:
        return {"code": "deleveraging", "label": "去杠杆下跌", "scoreable": False}
    return {"code": "neutral", "label": "中性", "scoreable": False}


def score_negative_funding(funding_pct, max_points):
    """负费率越高分，但正费率不再获得任何多头燃料分。"""
    if funding_pct >= 0:
        return 0.0
    if funding_pct < -0.5:
        return float(max_points)
    if funding_pct < -0.1:
        return max_points * 0.88
    if funding_pct < -0.05:
        return max_points * 0.72
    if funding_pct < -0.03:
        return max_points * 0.56
    if funding_pct < -0.01:
        return max_points * 0.36
    return max_points * 0.18


def score_market_cap(market_cap, max_points, dilution_ratio=0.0):
    """未知市值得0分，避免旧版把0误判成低市值满分。"""
    if market_cap <= 0:
        return 0.0
    if market_cap < 50e6:
        score = max_points
    elif market_cap < 100e6:
        score = max_points * 0.88
    elif market_cap < 200e6:
        score = max_points * 0.72
    elif market_cap < 300e6:
        score = max_points * 0.58
    elif market_cap < 500e6:
        score = max_points * 0.42
    elif market_cap < 1e9:
        score = max_points * 0.24
    else:
        score = 0.0
    if dilution_ratio > MAX_DILUTION_RATIO:
        score *= 0.7
    return score


def score_sideways(sideways_days, max_points):
    if sideways_days >= 120:
        return float(max_points)
    if sideways_days >= 90:
        return max_points * 0.88
    if sideways_days >= 75:
        return max_points * 0.72
    if sideways_days >= 60:
        return max_points * 0.52
    if sideways_days >= 45:
        return max_points * 0.32
    return 0.0


def score_positive_oi(oi_delta_pct, max_points):
    """只奖励OI数量增长；OI下降代表减仓/去杠杆，不再获得正向分。"""
    if oi_delta_pct <= 0:
        return 0.0
    if oi_delta_pct >= 15:
        return float(max_points)
    if oi_delta_pct >= 8:
        return max_points * 0.9
    if oi_delta_pct >= 5:
        return max_points * 0.76
    if oi_delta_pct >= 3:
        return max_points * 0.6
    if oi_delta_pct >= 2:
        return max_points * 0.4
    if oi_delta_pct >= 1:
        return max_points * 0.18
    return 0.0


def score_oi_accumulation(oi_delta_pct, regime_code, max_points):
    """只有OI增长且价格行为不是反向建空时才给吸筹分。"""
    base = score_positive_oi(oi_delta_pct, max_points)
    if regime_code == "dark_flow":
        return min(base * 1.1, max_points)
    if regime_code == "long_build":
        return base * 0.8
    return 0.0


def fetch_market_metadata():
    """一次拉取真实流通市值、FDV和上市时间。"""
    payload = http_get_json(
        "https://www.binance.com/bapi/composite/v1/public/marketing/symbol/list",
        timeout=15,
    )
    metadata = {}
    if not payload:
        return metadata
    items = payload.get("data", [])
    if not isinstance(items, list):
        return metadata
    for item in items:
        coin = str(item.get("name", "")).upper()
        if not coin:
            continue
        market_cap = safe_float(item.get("marketCap"))
        fdv = safe_float(item.get("fullyDilutedMarketCap"))
        listing_ms = int(safe_float(item.get("listingTime"), 0))
        metadata[coin] = {
            "market_cap": market_cap,
            "fdv": fdv,
            "circulating_supply": safe_float(item.get("circulatingSupply")),
            "total_supply": safe_float(item.get("totalSupply")),
            "listing_ms": listing_ms,
        }
    return metadata


def fetch_heat_data(ticker_map):
    """热搜与成交量放大只作为关注度层，不直接进入策略分。"""
    heat_map = {}
    trending = set()
    volume_surge = set()

    payload = http_get_json(
        "https://api.coingecko.com/api/v3/search/trending",
        timeout=15,
    )
    if payload:
        for item in payload.get("coins", []):
            coin = str(item.get("item", {}).get("symbol", "")).upper()
            rank = int(safe_float(item.get("item", {}).get("score"), 99))
            if coin:
                trending.add(coin)
                heat_map[coin] = heat_map.get(coin, 0) + max(50 - rank * 3, 10)

    candidates = sorted(
        ticker_map.items(),
        key=lambda item: item[1]["vol"],
        reverse=True,
    )[:150]
    for index, (symbol, ticker) in enumerate(candidates):
        if ticker["vol"] <= 20_000_000:
            continue
        rows = closed_klines(api_get("/fapi/v1/klines", {
            "symbol": symbol, "interval": "1d", "limit": 7,
        }))
        if len(rows) >= 5:
            prior = rows[-6:-1] if len(rows) >= 6 else rows[-5:]
            avg_vol = sum(safe_float(row[7]) for row in prior) / len(prior)
            if avg_vol > 0:
                ratio = ticker["vol"] / avg_vol
                if ratio >= 2.5:
                    coin = symbol.replace("USDT", "")
                    volume_surge.add(coin)
                    heat_map[coin] = heat_map.get(coin, 0) + min(ratio * 10, 50)
        if (index + 1) % 10 == 0:
            time.sleep(0.2)

    dual = trending & volume_surge
    for coin in dual:
        heat_map[coin] = heat_map.get(coin, 0) + 20
    return {
        "heat_map": heat_map,
        "trending": trending,
        "volume_surge": volume_surge,
        "dual": dual,
    }


def analyze_accumulation(symbol, klines):
    """分析单个币的收筹特征"""
    klines = closed_klines(klines)
    if len(klines) < MIN_DATA_DAYS:
        return None
    
    data = []
    for k in klines:
        data.append({
            "ts": k[0],
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "vol": float(k[7]),  # quote volume (USDT)
        })
    
    coin = symbol.replace("USDT", "")
    
    # === 排除稳定币和指数 ===
    EXCLUDE = {"USDC", "USDP", "TUSD", "FDUSD", "BTCDOM", "DEFI", "USDM"}
    if coin in EXCLUDE:
        return None
    
    # === 排除已经暴涨过+崩盘的币 ===
    # 最近7天vs之前的均价，如果已经涨>300%就跳过（来不及了）
    recent_7d = data[-7:]
    prior = data[:-7]
    if not prior:
        return None
    
    recent_avg_px = sum(d["close"] for d in recent_7d) / len(recent_7d)
    prior_avg_px = sum(d["close"] for d in prior) / len(prior)
    
    if prior_avg_px > 0 and ((recent_avg_px - prior_avg_px) / prior_avg_px) > 3.0:
        return None  # 已经涨了300%+，来不及了
    
    # === 寻找横盘区间 ===
    # 从最近往回找，找最长的横盘期（价格波动<MAX_RANGE_PCT%）
    # 关键：必须是真横盘（斜率接近零），阴跌不算横盘！
    best_sideways = 0
    best_range = 0
    best_low = 0
    best_high = 0
    best_avg_vol = 0
    best_slope_pct = 0
    
    # 用滑动窗口从60天到全部
    for window in range(MIN_SIDEWAYS_DAYS, len(prior) + 1):
        window_data = prior[-window:]
        lows = [d["low"] for d in window_data]
        highs = [d["high"] for d in window_data]
        
        w_low = min(lows)
        w_high = max(highs)
        
        if w_low <= 0:
            continue
        
        range_pct = ((w_high - w_low) / w_low) * 100
        
        if range_pct <= MAX_RANGE_PCT:
            avg_vol = sum(d["vol"] for d in window_data) / len(window_data)
            if avg_vol <= MAX_AVG_VOL_USD:
                # 线性回归算斜率：阴跌/暴涨不算横盘
                closes = [d["close"] for d in window_data]
                n = len(closes)
                x_mean = (n - 1) / 2.0
                y_mean = sum(closes) / n
                num = sum((i - x_mean) * (c - y_mean) for i, c in enumerate(closes))
                den = sum((i - x_mean) ** 2 for i in range(n))
                slope = num / den if den > 0 else 0
                # 累计变化占起始价的百分比
                slope_pct = (slope * n / closes[0] * 100) if closes[0] > 0 else 0
                
                # 斜率过滤：累计变化超过±20%不算横盘
                if abs(slope_pct) > 20:
                    continue
                
                if window > best_sideways:
                    best_sideways = window
                    best_range = range_pct
                    best_low = w_low
                    best_high = w_high
                    best_avg_vol = avg_vol
                    best_slope_pct = slope_pct
    
    if best_sideways < MIN_SIDEWAYS_DAYS:
        return None
    
    # === 计算收筹评分 ===
    # 横盘越久越好（庄家需要时间吸筹）
    days_score = min(best_sideways / 90, 1.0) * 25  # 90天满分25
    
    # 区间越窄越好（控盘紧）
    range_score = max(0, (1 - best_range / MAX_RANGE_PCT)) * 20  # 越窄越高，满分20
    
    # 成交量越低越好（死水一潭 = 筹码集中）
    vol_score = max(0, (1 - best_avg_vol / MAX_AVG_VOL_USD)) * 20  # 越低越高，满分20
    
    # 最近是否开始放量？（放量是启动信号）
    recent_vol = sum(d["vol"] for d in recent_7d) / len(recent_7d)
    vol_breakout = recent_vol / best_avg_vol if best_avg_vol > 0 else 0
    breakout_score = min(vol_breakout / VOL_BREAKOUT_MULT, 1.0) * 15  # 放量加分，满分15
    
    # 市值越低空间越大（核心！Patrick: 低市值=大空间）
    # 用当前价格*日均成交量/换手率来粗估市值排名
    # 实际市值在推送时用CoinGecko补充
    est_mcap = data[-1]["close"] * best_avg_vol * 30  # 粗略估算
    if est_mcap > 0 and est_mcap < 50_000_000:
        mcap_score = 20  # <$50M 满分
    elif est_mcap < 100_000_000:
        mcap_score = 15
    elif est_mcap < 200_000_000:
        mcap_score = 10
    elif est_mcap < 500_000_000:
        mcap_score = 5
    else:
        mcap_score = 0
    
    total_score = days_score + range_score + vol_score + breakout_score + mcap_score
    
    # 横盘质量加分：斜率越接近零越好（真横盘bonus，满分+5）
    flatness_bonus = max(0, (1 - abs(best_slope_pct) / 20)) * 5
    total_score += flatness_bonus
    
    # 状态判断
    if vol_breakout >= VOL_BREAKOUT_MULT:
        status = "🔥放量启动"
    elif vol_breakout >= 1.5:
        status = "⚡开始放量"
    else:
        status = "💤收筹中"
    
    return {
        "symbol": symbol,
        "coin": coin,
        "sideways_days": best_sideways,
        "range_pct": best_range,
        "slope_pct": best_slope_pct,
        "low_price": best_low,
        "high_price": best_high,
        "avg_vol": best_avg_vol,
        "current_price": data[-1]["close"],
        "recent_vol": recent_vol,
        "vol_breakout": vol_breakout,
        "score": total_score,
        "status": status,
        "data_days": len(data),
    }


def scan_accumulation_pool():
    """扫描全市场，找正在被收筹的币"""
    print("📊 扫描全市场收筹标的...")
    
    symbols = get_all_perp_symbols()
    print(f"  共 {len(symbols)} 个合约")
    
    results = []
    successful = 0
    
    for i, sym in enumerate(symbols):
        klines = api_get("/fapi/v1/klines", {
            "symbol": sym, "interval": "1d", "limit": 180
        })
        
        if isinstance(klines, list):
            successful += 1
            r = analyze_accumulation(sym, klines)
            if r:
                results.append(r)
        
        if (i + 1) % 10 == 0:
            time.sleep(0.5)
        if (i + 1) % 100 == 0:
            print(f"  进度: {i+1}/{len(symbols)}... 已发现{len(results)}个")
    
    results.sort(key=lambda x: x["score"], reverse=True)
    print(f"  ✅ 发现 {len(results)} 个收筹标的")
    complete = bool(symbols) and successful >= len(symbols) * 0.8
    return results, {
        "requested": len(symbols),
        "successful": successful,
        "complete": complete,
    }


def scan_oi_changes(watchlist_symbols):
    """对标的池内的币扫描OI异动"""
    print(f"📊 扫描OI异动（{len(watchlist_symbols)}个标的）...")
    
    alerts = []
    
    for sym in watchlist_symbols:
        # OI历史
        oi_hist = api_get("/futures/data/openInterestHist", {
            "symbol": sym, "period": "1h", "limit": 3
        })
        
        if not oi_hist or len(oi_hist) < 2:
            continue
        
        prev_oi = float(oi_hist[-2]["sumOpenInterestValue"])
        curr_oi = float(oi_hist[-1]["sumOpenInterestValue"])
        
        if prev_oi <= 0 or curr_oi < MIN_OI_USD:
            continue
        
        delta_pct = ((curr_oi - prev_oi) / prev_oi) * 100
        
        if abs(delta_pct) >= MIN_OI_DELTA_PCT:
            # 拿当前价格
            ticker = api_get("/fapi/v1/ticker/24hr", {"symbol": sym})
            if not ticker:
                continue
            
            price = float(ticker["lastPrice"])
            vol_24h = float(ticker["quoteVolume"])
            px_chg = float(ticker["priceChangePercent"])
            
            # 拿费率
            funding = api_get("/fapi/v1/fundingRate", {"symbol": sym, "limit": 1})
            fr = float(funding[0]["fundingRate"]) if funding else 0
            
            coin = sym.replace("USDT", "")
            
            alerts.append({
                "symbol": sym,
                "coin": coin,
                "price": price,
                "oi_usd": curr_oi,
                "oi_delta_pct": delta_pct,
                "oi_delta_usd": curr_oi - prev_oi,
                "vol_24h": vol_24h,
                "px_chg_pct": px_chg,
                "funding_rate": fr,
            })
        
        time.sleep(0.3)
    
    alerts.sort(key=lambda x: abs(x["oi_delta_pct"]), reverse=True)
    print(f"  ✅ 发现 {len(alerts)} 个OI异动")
    return alerts


def format_usd(v):
    if v >= 1e9: return f"${v/1e9:.1f}B"
    if v >= 1e6: return f"${v/1e6:.1f}M"
    if v >= 1e3: return f"${v/1e3:.0f}K"
    return f"${v:.0f}"


def build_pool_report(results, top_n=25):
    """生成收筹标的池报告"""
    if not results:
        return ""
    
    now = datetime.now(timezone(timedelta(hours=8)))
    
    lines = [
        f"🏦 **庄家收筹雷达** — 标的池更新",
        f"⏰ {now.strftime('%Y-%m-%d %H:%M')} CST",
        f"━━━━━━━━━━━━━━━━━━",
        f"扫描 {len(results)} 个合约，发现标的：",
        "",
    ]
    
    # 分组：放量启动 > 开始放量 > 收筹中
    firing = [r for r in results if "放量启动" in r["status"]]
    warming = [r for r in results if "开始放量" in r["status"]]
    sleeping = [r for r in results if "收筹中" in r["status"]]
    
    if firing:
        lines.append(f"🔥 **放量启动** ({len(firing)}个) — 最高优先级！")
        for r in firing[:10]:
            lines.append(
                f"  🔥 **{r['coin']}** | 分:{r['score']:.0f} | "
                f"横盘{r['sideways_days']}天 | 波动{r['range_pct']:.0f}% | "
                f"Vol放大{r['vol_breakout']:.1f}x"
            )
            lines.append(
                f"     ${r['current_price']:.6f} | "
                f"区间: ${r['low_price']:.6f}~${r['high_price']:.6f} | "
                f"日均Vol: {format_usd(r['avg_vol'])}"
            )
        lines.append("")
    
    if warming:
        lines.append(f"⚡ **开始放量** ({len(warming)}个) — 关注中")
        for r in warming[:10]:
            lines.append(
                f"  ⚡ {r['coin']} | 分:{r['score']:.0f} | "
                f"横盘{r['sideways_days']}天 | 波动{r['range_pct']:.0f}% | "
                f"Vol{r['vol_breakout']:.1f}x"
            )
        lines.append("")
    
    if sleeping:
        lines.append(f"💤 **收筹中** ({len(sleeping)}个) — 持续监控")
        for r in sleeping[:15]:
            lines.append(
                f"  💤 {r['coin']} | 分:{r['score']:.0f} | "
                f"横盘{r['sideways_days']}天 | 波动{r['range_pct']:.0f}% | "
                f"日均Vol {format_usd(r['avg_vol'])}"
            )
    
    return "\n".join(lines)


def build_oi_alert_report(alerts, watchlist_coins):
    """生成OI异动报告（只报标的池内的）"""
    if not alerts:
        return ""
    
    now = datetime.now(timezone(timedelta(hours=8)))
    
    # 区分：池内 vs 池外
    in_pool = [a for a in alerts if a["symbol"] in watchlist_coins]
    out_pool = [a for a in alerts if a["symbol"] not in watchlist_coins]
    
    lines = [
        f"📊 **OI异动扫描** [收筹池]",
        f"⏰ {now.strftime('%Y-%m-%d %H:%M')} CST",
        f"━━━━━━━━━━━━━━━━━━",
        "",
    ]
    
    if in_pool:
        lines.append(f"🎯 **收筹池内异动** ({len(in_pool)}个) ⚠️ 重点关注!")
        for a in in_pool[:10]:
            emoji = "🟢" if a["oi_delta_pct"] > 0 else "🔴"
            lines.append(
                f"  {emoji} **{a['coin']}** | OI: {a['oi_delta_pct']:+.1f}% "
                f"({format_usd(a['oi_usd'])}) | 价格: {a['px_chg_pct']:+.1f}%"
            )
            # 信号解读
            if a["oi_delta_pct"] > 0 and abs(a["px_chg_pct"]) < 3:
                lines.append(f"     ⚡ 暗流涌动！OI涨但价格平 = 庄家建仓中")
            elif a["oi_delta_pct"] > 0 and a["px_chg_pct"] > 3:
                lines.append(f"     🚀 放量拉升！OI+价格同涨 = 启动中")
        lines.append("")
    
    if out_pool:
        lines.append(f"📋 池外异动 ({len(out_pool)}个)")
        for a in out_pool[:8]:
            emoji = "🟢" if a["oi_delta_pct"] > 0 else "🔴"
            lines.append(
                f"  {emoji} {a['coin']} | OI: {a['oi_delta_pct']:+.1f}% | "
                f"价格: {a['px_chg_pct']:+.1f}%"
            )
    
    return "\n".join(lines)


def send_telegram(text):
    """发送TG消息"""
    if not TG_BOT_TOKEN:
        print("\n[TG] No token, stdout:\n")
        print(text)
        return True
    
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    
    # 分段发送（TG限制4096字）
    chunks = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 > 3800:
            chunks.append(current)
            current = line
        else:
            current += "\n" + line if current else line
    if current:
        chunks.append(current)
    
    all_ok = True
    for chunk in chunks:
        chunk_ok = False
        try:
            resp = requests.post(url, json={
                "chat_id": TG_CHAT_ID,
                "text": chunk,
                "parse_mode": "Markdown"
            }, timeout=10)
            if resp.status_code == 200:
                print(f"[TG] Sent ✓ ({len(chunk)} chars)")
                chunk_ok = True
            else:
                # Markdown失败就用纯文本
                resp2 = requests.post(url, json={
                    "chat_id": TG_CHAT_ID,
                    "text": chunk.replace("*", "").replace("_", ""),
                }, timeout=10)
                print(f"[TG] Sent plain ({'✓' if resp2.status_code == 200 else '✗'})")
                chunk_ok = resp2.status_code == 200
        except Exception as e:
            print(f"[TG] Error: {e}")
        if not chunk_ok:
            all_ok = False
        time.sleep(0.5)
    return all_ok


def save_watchlist(conn, results):
    """保存标的池到数据库"""
    c = conn.cursor()
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    
    # 全市场扫描完整时才清理旧标的；部分API失败不会误删有效池。
    c.execute("UPDATE watchlist SET status = 'removed', updated_at = ? WHERE status != 'removed'", (now,))
    for r in results:
        c.execute("""INSERT INTO watchlist
            (symbol, coin, added_date, sideways_days, range_pct, avg_vol, 
             low_price, high_price, current_price, score, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                coin = excluded.coin,
                sideways_days = excluded.sideways_days,
                range_pct = excluded.range_pct,
                avg_vol = excluded.avg_vol,
                low_price = excluded.low_price,
                high_price = excluded.high_price,
                current_price = excluded.current_price,
                score = excluded.score,
                status = excluded.status,
                updated_at = excluded.updated_at""",
            (r["symbol"], r["coin"], now, r["sideways_days"], r["range_pct"],
             r["avg_vol"], r["low_price"], r["high_price"], r["current_price"],
             r["score"], r["status"], now))
    
    conn.commit()
    print(f"  💾 保存 {len(results)} 个标的到数据库")


def load_watchlist_symbols(conn):
    """从数据库加载标的池"""
    c = conn.cursor()
    c.execute("SELECT symbol FROM watchlist WHERE status != 'removed'")
    return [row[0] for row in c.fetchall()]


def load_pool_map(conn):
    """读取收筹池，并附带最后更新时间与池龄。"""
    c = conn.cursor()
    c.execute("""SELECT symbol, score, sideways_days, range_pct, avg_vol, status,
                        added_date, updated_at
                 FROM watchlist WHERE status != 'removed'""")
    now = datetime.now(timezone(timedelta(hours=8)))
    result = {}
    for row in c.fetchall():
        updated = parse_datetime(row[7] or row[6])
        age_days = max((now - updated).total_seconds() / 86400, 0) if updated else None
        result[row[0]] = {
            "pool_score": safe_float(row[1]),
            "sideways_days": int(safe_float(row[2])),
            "range_pct": safe_float(row[3]),
            "avg_vol": safe_float(row[4]),
            "status": row[5],
            "added_date": row[6],
            "updated_at": row[7],
            "age_days": age_days,
        }
    return result


def load_market_context():
    """拉取行情、费率、盘口、市值和热度数据。"""
    tickers_raw = api_get("/fapi/v1/ticker/24hr")
    premiums_raw = api_get("/fapi/v1/premiumIndex")
    books_raw = api_get("/fapi/v1/ticker/bookTicker")
    if not isinstance(tickers_raw, list) or not isinstance(premiums_raw, list):
        return None

    ticker_map = {}
    for item in tickers_raw:
        symbol = item.get("symbol", "")
        if not symbol.endswith("USDT"):
            continue
        ticker_map[symbol] = {
            "px_chg": safe_float(item.get("priceChangePercent")),
            "vol": safe_float(item.get("quoteVolume")),
            "price": safe_float(item.get("lastPrice")),
        }

    funding_map = {
        item["symbol"]: safe_float(item.get("lastFundingRate"))
        for item in premiums_raw
        if item.get("symbol", "").endswith("USDT")
    }
    book_map = {}
    for item in books_raw if isinstance(books_raw, list) else []:
        symbol = item.get("symbol", "")
        if not symbol.endswith("USDT"):
            continue
        bid = safe_float(item.get("bidPrice"))
        ask = safe_float(item.get("askPrice"))
        book_map[symbol] = {
            "bid": bid,
            "ask": ask,
            "spread_bps": spread_bps(bid, ask),
        }

    metadata = fetch_market_metadata()
    if metadata:
        print(f"✅ 拉到 {len(metadata)} 个币的市值/FDV数据")
    else:
        print("⚠️ 市值API失败，相关维度记0分")

    heat_data = fetch_heat_data(ticker_map)
    print(
        f"🔥 热度数据: CG {len(heat_data['trending'])}个, "
        f"放量 {len(heat_data['volume_surge'])}个"
    )
    return {
        "ticker_map": ticker_map,
        "funding_map": funding_map,
        "funding_intervals": fetch_funding_intervals(),
        "book_map": book_map,
        "metadata": metadata,
        "heat": heat_data,
    }


def scan_oi_metrics(scan_symbols, ticker_map):
    """扫描同步的1h/6h/24h OI数量变化和价格变化。"""
    oi_map = {}
    symbols = sorted(scan_symbols)
    for index, symbol in enumerate(symbols):
        history = api_get("/futures/data/openInterestHist", {
            "symbol": symbol, "period": "1h", "limit": 25,
        })
        current_price = ticker_map.get(symbol, {}).get("price", 0)
        metrics = compute_oi_metrics(history, current_price)
        if metrics:
            hourly = api_get("/fapi/v1/klines", {
                "symbol": symbol, "interval": "1h", "limit": 25,
            }) or []
            price_changes = price_changes_from_klines(hourly, current_price)
            metrics.update(price_changes)
            metrics["oi_regime"] = classify_oi_regime(
                metrics["d6h_qty"], price_changes["d6h"]
            )
            oi_map[symbol] = metrics
        if (index + 1) % 10 == 0:
            time.sleep(0.5)
    return oi_map


def build_coin_data(
    pool_map,
    oi_map,
    ticker_map,
    funding_map,
    funding_intervals,
    metadata,
    heat_data,
):
    """把各数据源合并成统一的交易候选数据集。"""
    coin_data = {}
    now = datetime.now(timezone(timedelta(hours=8)))
    all_symbols = set(pool_map) | set(oi_map)

    for symbol in all_symbols:
        ticker = ticker_map.get(symbol)
        if not ticker:
            continue
        pool = pool_map.get(symbol, {})
        oi = oi_map.get(symbol, {})
        coin = symbol.replace("USDT", "")
        market = metadata.get(coin, {})
        funding_raw = funding_map.get(symbol, 0.0)
        funding_pct = funding_raw * 100
        interval_hours = funding_intervals.get(symbol, 8)
        annual_funding = annualized_funding_pct(funding_pct, interval_hours)
        funding_8h = normalized_funding_pct(funding_pct, interval_hours)

        price = ticker["price"]
        market_cap = safe_float(market.get("market_cap"))
        if market_cap <= 0:
            supply = safe_float(oi.get("circ_supply"))
            if supply > 0 and price > 0:
                market_cap = supply * price
        fdv = safe_float(market.get("fdv"))
        dilution = fdv / market_cap if market_cap > 0 and fdv > 0 else 0.0

        listing_ms = int(safe_float(market.get("listing_ms"), 0))
        listing_days = None
        if listing_ms > 0:
            listing_days = max((now.timestamp() - listing_ms / 1000) / 86400, 0)

        coin_data[symbol] = {
            "coin": coin,
            "sym": symbol,
            "price": price,
            "px_chg": ticker["px_chg"],
            "px_chg_1h": oi.get("d1h", 0.0),
            "px_chg_6h": oi.get("d6h", 0.0),
            "px_chg_24h_aligned": oi.get("d24h", ticker["px_chg"]),
            "vol": ticker["vol"],
            "fr_pct": funding_pct,
            "fr_8h_pct": funding_8h,
            "funding_interval_hours": interval_hours,
            "annual_funding_pct": annual_funding,
            "oi_usd": safe_float(oi.get("oi_usd")),
            "oi_qty": safe_float(oi.get("oi_qty")),
            "oi_d1h": safe_float(oi.get("d1h_qty")),
            "oi_d6h": safe_float(oi.get("d6h_qty")),
            "oi_d24h": safe_float(oi.get("d24h_qty")),
            "oi_value_d6h": safe_float(oi.get("d6h_value")),
            "has_oi": bool(oi),
            "oi_regime": oi.get("oi_regime", {
                "code": "no_data", "label": "OI待确认", "scoreable": False,
            }),
            "market_cap": market_cap,
            "fdv": fdv,
            "dilution_ratio": dilution,
            "listing_days": listing_days,
            "sw_days": int(safe_float(pool.get("sideways_days"))),
            "pool_sc": safe_float(pool.get("pool_score")),
            "pool_status": pool.get("status", ""),
            "pool_age_days": pool.get("age_days"),
            "in_pool": bool(pool),
            "pool_fresh": bool(pool),
            "heat": heat_data["heat_map"].get(coin, 0),
            "in_cg": coin in heat_data["trending"],
            "vol_surge": coin in heat_data["volume_surge"],
            "spread_bps": None,
            "tradeable": False,
            "risk_flags": [],
        }

    return coin_data


def apply_tradability(coin_data, book_map):
    """统一计算点差与可交易性，低流动性标的只保留观察价值。"""
    for symbol, item in coin_data.items():
        book = book_map.get(symbol, {})
        item["spread_bps"] = book.get("spread_bps")
        flags = item["risk_flags"]
        if item["vol"] < MIN_TRADABLE_VOL_USD:
            flags.append("24h成交额不足")
        if item["spread_bps"] is None:
            flags.append("盘口数据缺失")
        elif item["spread_bps"] > MAX_TRADABLE_SPREAD_BPS:
            flags.append("点差过宽")
        if item["market_cap"] <= 0:
            flags.append("市值未知")
        if item["dilution_ratio"] > MAX_DILUTION_RATIO:
            flags.append("FDV稀释过大")
        if item.get("has_oi") and item["oi_usd"] < MIN_OI_USD:
            flags.append("OI名义值不足")
        if item["listing_days"] is not None and item["listing_days"] < 30:
            flags.append("上市不足30天")
        if item["pool_age_days"] is not None and item["pool_age_days"] > MAX_POOL_AGE_DAYS:
            flags.append("收筹池数据过期")

        item["pool_fresh"] = (
            item.get("in_pool", False)
            and (
                item.get("pool_age_days") is None
                or item["pool_age_days"] <= MAX_POOL_AGE_DAYS
            )
        )
        item["tradeable"] = (
            item["price"] > 0
            and item["vol"] >= MIN_TRADABLE_VOL_USD
            and item["spread_bps"] is not None
            and item["spread_bps"] <= MAX_TRADABLE_SPREAD_BPS
        )
    return coin_data


def build_strategies(coin_data):
    """生成三策略。所有榜单先经过可交易性门槛。"""
    chase = []
    for symbol, item in coin_data.items():
        if not item["tradeable"]:
            continue
        if not (
            item["px_chg"] > 3
            and item["fr_pct"] < -0.005
            and item["vol"] > 1_000_000
        ):
            continue

        history = api_get("/fapi/v1/fundingRate", {
            "symbol": symbol, "limit": 5,
        }) or []
        history = sorted(
            history,
            key=lambda row: int(safe_float(row.get("fundingTime"), 0)),
        )
        rates = [
            safe_float(row.get("fundingRate")) * 100
            for row in history
            if row.get("fundingRate") is not None
        ]
        current = rates[-1] if rates else item["fr_pct"]
        previous = rates[-2] if len(rates) >= 2 else current
        trend, delta = funding_trend(current, previous)
        if trend == "回升":
            continue

        annual_funding = annualized_funding_pct(
            current, item["funding_interval_hours"]
        )
        chase.append({
            **item,
            "fr_pct": current,
            "annual_funding_pct": annual_funding,
            "fr_prev": previous,
            "fr_delta": delta,
            "fr_trend": trend,
            "rates": rates[-3:],
            "score": abs(min(annual_funding, 0)),
        })
        time.sleep(0.2)
    chase.sort(key=lambda item: item["annual_funding_pct"])

    combined = []
    for item in coin_data.values():
        if not item["tradeable"]:
            continue
        if item["has_oi"] and item["oi_usd"] < MIN_OI_USD:
            continue
        f_sc = score_negative_funding(item["fr_8h_pct"], 25)
        m_sc = score_market_cap(
            item["market_cap"], 25, item["dilution_ratio"]
        )
        s_sc = score_sideways(item["sw_days"], 25) if item["pool_fresh"] else 0.0
        o_sc = score_oi_accumulation(
            item["oi_d6h"], item["oi_regime"]["code"], 25
        )
        total = f_sc + m_sc + s_sc + o_sc
        if total < 30:
            continue
        combined.append({
            **item,
            "total": total,
            "f_sc": f_sc,
            "m_sc": m_sc,
            "s_sc": s_sc,
            "o_sc": o_sc,
        })
    combined.sort(key=lambda item: item["total"], reverse=True)

    ambush = []
    for item in coin_data.values():
        if not item["pool_fresh"] or not item["tradeable"]:
            continue
        if (
            item["px_chg"] > 50
            or item["market_cap"] <= 0
            or not item["has_oi"]
            or item["oi_usd"] < MIN_OI_USD
        ):
            continue

        m_sc = score_market_cap(
            item["market_cap"], 35, item["dilution_ratio"]
        )
        o_sc = score_oi_accumulation(
            item["oi_d6h"], item["oi_regime"]["code"], 30
        )
        s_sc = score_sideways(item["sw_days"], 20)
        f_sc = score_negative_funding(item["fr_8h_pct"], 15)
        total = m_sc + o_sc + s_sc + f_sc
        if total < 25:
            continue
        ambush.append({
            **item,
            "total": total,
            "m_sc": m_sc,
            "o_sc": o_sc,
            "s_sc": s_sc,
            "f_sc": f_sc,
        })
    ambush.sort(key=lambda item: item["total"], reverse=True)
    return chase, combined, ambush


def format_mcap(value):
    if value <= 0:
        return "未知"
    if value >= 1e9:
        return f"${value/1e9:.1f}B"
    if value >= 1e6:
        return f"${value/1e6:.0f}M"
    if value >= 1e3:
        return f"${value/1e3:.0f}K"
    return f"${value:.0f}"


def alert_is_new(conn, symbol, alert_type, cooldown_hours=6):
    cutoff = datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=cooldown_hours)
    row = conn.execute(
        """SELECT 1 FROM alerts
           WHERE symbol = ? AND alert_type = ? AND alert_time >= ?
           LIMIT 1""",
        (symbol, alert_type, cutoff.strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchone()
    return row is None


def record_alert(conn, symbol, alert_type, price, oi_delta_pct, details):
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """INSERT INTO alerts
           (symbol, alert_type, alert_time, price, oi_delta_pct, details)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (symbol, alert_type, now, price, oi_delta_pct, details),
    )


def record_signal_snapshots(conn, chase, combined, ambush):
    signal_ts = int(time.time())
    signal_time = datetime.now(timezone(timedelta(hours=8))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    groups = (
        ("chase", chase, lambda item: item["score"]),
        ("combined", combined, lambda item: item["total"]),
        ("ambush", ambush, lambda item: item["total"]),
    )
    saved = 0
    for strategy, rows, score_getter in groups:
        for rank, item in enumerate(rows[:MAX_SIGNALS_PER_STRATEGY], start=1):
            details = {
                "oi_regime": item["oi_regime"]["code"],
                "risk_flags": item["risk_flags"],
                "pool_status": item["pool_status"],
                "pool_score": item.get("pool_sc", 0),
                "heat": item.get("heat", 0),
                "in_cg": item.get("in_cg", False),
                "vol_surge": item.get("vol_surge", False),
                "funding_trend": item.get("fr_trend", ""),
                "oi_d1h": item.get("oi_d1h", 0),
                "oi_d24h": item.get("oi_d24h", 0),
                "px_chg_1h": item.get("px_chg_1h", 0),
                "px_chg_24h_aligned": item.get("px_chg_24h_aligned", 0),
                "dilution_ratio": item.get("dilution_ratio", 0),
                "listing_days": item.get("listing_days"),
            }
            cursor = conn.execute(
                """INSERT OR IGNORE INTO signal_snapshots
                   (signal_ts, signal_time, strategy, symbol, rank, score,
                    price, px_chg_24h, px_chg_6h, funding_pct,
                    annual_funding_pct, oi_usd, oi_qty_delta_6h,
                    oi_value_delta_6h, market_cap, fdv, vol_24h,
                    spread_bps, details)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    signal_ts, signal_time, strategy, item["sym"], rank,
                    score_getter(item), item["price"], item["px_chg"],
                    item["px_chg_6h"], item["fr_pct"],
                    item["annual_funding_pct"], item["oi_usd"],
                    item["oi_d6h"], item["oi_value_d6h"],
                    item["market_cap"], item["fdv"], item["vol"],
                    item["spread_bps"], json.dumps(details, ensure_ascii=False),
                ),
            )
            saved += max(cursor.rowcount, 0)
    conn.commit()
    print(f"  💾 新增 {saved} 条可验证信号快照")


def build_strategy_report(conn, coin_data, chase, combined, ambush, heat_data):
    now = datetime.now(timezone(timedelta(hours=8)))
    lines = [
        "🏦 **庄家雷达** 三策略+热度",
        f"⏰ {now.strftime('%Y-%m-%d %H:%M')} CST",
        f"可交易过滤: 24h成交额≥{format_usd(MIN_TRADABLE_VOL_USD)}"
        f" | 点差≤{MAX_TRADABLE_SPREAD_BPS}bps",
    ]

    hot_coins = sorted(
        [item for item in coin_data.values() if item["heat"] > 0],
        key=lambda item: item["heat"],
        reverse=True,
    )
    if hot_coins:
        lines.append("\n🔥 **热度榜** (只做关注度，不进入策略分)")
        for item in hot_coins[:8]:
            tags = []
            if item["in_cg"]:
                tags.append("CG热搜")
            if item["vol_surge"]:
                tags.append("放量")
            if abs(item["oi_d6h"]) >= 3:
                tags.append(f"OI数量{item['oi_d6h']:+.0f}%")
            if item["in_pool"]:
                tags.append(f"池{item['sw_days']}天")
            if not item["tradeable"]:
                tags.append("流动性不合格")
            lines.append(
                f"  {item['coin']:<8} {format_mcap(item['market_cap'])} "
                f"涨{item['px_chg']:+.0f}% | {' '.join(tags)}"
            )

    lines.append("\n🔥 **追多** (负费率+同步不回升，按年化费率排名)")
    if chase:
        for item in chase[:8]:
            lines.append(
                f"  {item['coin']:<7} 费率{item['fr_pct']:+.3f}% "
                f"({item['fr_trend']}) 年化{item['annual_funding_pct']:+.1f}%"
                f" | 涨{item['px_chg']:+.0f}% | {format_mcap(item['market_cap'])}"
            )
    else:
        lines.append("  暂无（涨幅、负费率、流动性和费率趋势未同时满足）")

    lines.append("\n📊 **综合** (费率+市值+横盘+OI数量增长)")
    for item in combined[:8]:
        dims = []
        if item["f_sc"] >= 5:
            dims.append(f"费率8h{item['fr_8h_pct']:.2f}%")
        if item["m_sc"] >= 8:
            dims.append(format_mcap(item["market_cap"]))
        if item["s_sc"] >= 5:
            dims.append(f"横盘{item['sw_days']}天")
        if item["o_sc"] >= 5:
            dims.append(f"OI{item['oi_d6h']:+.0f}%")
        dims.append(f"点差{item['spread_bps']:.1f}bps")
        if item["risk_flags"]:
            dims.append(f"风险:{item['risk_flags'][0]}")
        lines.append(
            f"  {item['coin']:<7} {item['total']:.0f}分 | {' '.join(dims)}"
        )
    if not combined:
        lines.append("  暂无可交易候选")

    lines.append("\n🎯 **埋伏** (市值35+OI30+横盘20+费率15)")
    for item in ambush[:8]:
        tags = [format_mcap(item["market_cap"])]
        if item["oi_d6h"] > 0:
            tags.append(f"OI{item['oi_d6h']:+.0f}%")
        if item["oi_regime"]["code"] == "dark_flow":
            tags.append("暗流")
        if item["sw_days"] >= 45:
            tags.append(f"横盘{item['sw_days']}天")
        if item["fr_pct"] < -0.01:
            tags.append(f"费率8h{item['fr_8h_pct']:.2f}%")
        if item["risk_flags"]:
            tags.append(f"风险:{item['risk_flags'][0]}")
        lines.append(
            f"  {item['coin']:<7} {item['total']:.0f}分 | {' '.join(tags)}"
        )
    if not ambush:
        lines.append("  暂无可交易候选")

    highlight_events = []
    seen = set()

    def add_highlight(alert_type, item, text, cooldown_hours=6):
        key = (alert_type, item["sym"])
        if key in seen:
            return
        seen.add(key)
        if not alert_is_new(conn, item["sym"], alert_type, cooldown_hours):
            return
        highlight_events.append({
            "type": alert_type,
            "symbol": item["sym"],
            "price": item["price"],
            "oi_delta": item["oi_d6h"],
            "text": text,
        })

    hot_pool = [
        item for item in coin_data.values()
        if item["heat"] > 0 and item["in_pool"] and item["tradeable"]
    ]
    for item in sorted(hot_pool, key=lambda row: row["heat"], reverse=True)[:2]:
        add_highlight(
            "heat_pool",
            item,
            f"🔥💤 {item['coin']} 热度+收筹{item['sw_days']}天，等待同周期OI确认",
        )

    hot_oi = [
        item for item in coin_data.values()
        if item["heat"] > 0
        and item["tradeable"]
        and item["oi_regime"]["code"] in ("dark_flow", "long_build")
    ]
    for item in sorted(hot_oi, key=lambda row: row["oi_d6h"], reverse=True)[:2]:
        add_highlight(
            "heat_oi",
            item,
            f"🔥⚡ {item['coin']} 热度+OI数量{item['oi_d6h']:+.0f}%共振",
        )

    for item in [row for row in chase[:5] if row["fr_trend"] == "加速"][:2]:
        add_highlight(
            "funding_acceleration",
            item,
            f"🔥 {item['coin']} 负费率继续恶化，空头拥挤度上升",
        )

    overlap = {row["sym"] for row in chase[:10]} & {
        row["sym"] for row in combined[:10]
    }
    for symbol in list(overlap)[:2]:
        item = coin_data[symbol]
        add_highlight("dual_rank", item, f"⭐ {item['coin']} 追多+综合双榜")

    dark_flow = [
        item for item in coin_data.values()
        if item["in_pool"]
        and item["tradeable"]
        and item["oi_regime"]["code"] == "dark_flow"
    ]
    for item in sorted(dark_flow, key=lambda row: row["oi_d6h"], reverse=True)[:2]:
        add_highlight(
            "dark_flow",
            item,
            f"🎯 {item['coin']} 暗流：OI数量{item['oi_d6h']:+.0f}%"
            f"，6h价格{item['px_chg_6h']:+.1f}%",
            cooldown_hours=12,
        )

    low_cap_oi = [
        item for item in coin_data.values()
        if item["tradeable"]
        and 0 < item["market_cap"] < 100e6
        and item["oi_d6h"] >= 3
        and item["oi_regime"]["code"] in ("dark_flow", "long_build")
    ]
    for item in sorted(low_cap_oi, key=lambda row: row["oi_d6h"], reverse=True)[:2]:
        add_highlight(
            "low_cap_oi",
            item,
            f"💎 {item['coin']} 市值{format_mcap(item['market_cap'])}"
            f"+OI数量{item['oi_d6h']:+.0f}%",
        )

    if highlight_events:
        lines.append("\n💡 **值得关注**")
        for event in highlight_events[:7]:
            lines.append(f"  {event['text']}")

    lines.append("\n📖 **口径**")
    lines.append("  OI只使用持仓数量变化；美元OI变化会混入价格影响")
    lines.append("  暗流=OI数量增加且同周期6h价格变化<3%")
    lines.append("  榜单信号仅代表候选，历史胜率见 evaluate 模式")
    return "\n".join(lines), highlight_events


def outcome_from_klines(klines, entry_price, target_ms):
    usable = [
        row for row in klines or []
        if isinstance(row, list)
        and len(row) >= 7
        and int(safe_float(row[0])) <= target_ms
        and int(safe_float(row[6])) <= int(time.time() * 1000)
    ]
    if not usable or entry_price <= 0:
        return None
    highs = [safe_float(row[2]) for row in usable]
    lows = [safe_float(row[3]) for row in usable]
    last_close = safe_float(usable[-1][4])
    return {
        "return_pct": pct_change(last_close, entry_price),
        "mfe_pct": pct_change(max(highs), entry_price),
        "mae_pct": pct_change(min(lows), entry_price),
        "last_close": last_close,
    }


def evaluate_signal_outcomes(conn, limit=30):
    """为新产生的信号补充24h/72h/168h后的收益与路径风险。"""
    now_ts = int(time.time())
    signals = conn.execute(
        """SELECT s.id, s.signal_ts, s.symbol, s.price
           FROM signal_snapshots s
           WHERE s.signal_ts <= ?
             AND (
                 SELECT COUNT(*) FROM signal_outcomes o
                 WHERE o.signal_id = s.id
             ) < ?
           ORDER BY s.signal_ts ASC LIMIT ?""",
        (
            now_ts - min(SIGNAL_HORIZONS_HOURS) * 3600,
            len(SIGNAL_HORIZONS_HOURS),
            limit * 4,
        ),
    ).fetchall()
    evaluated = 0
    btc_cache = {}

    for signal_id, signal_ts, symbol, entry_price in signals:
        existing = {
            row[0] for row in conn.execute(
                "SELECT horizon_hours FROM signal_outcomes WHERE signal_id = ?",
                (signal_id,),
            ).fetchall()
        }
        pending = [
            hours for hours in SIGNAL_HORIZONS_HOURS
            if hours not in existing and now_ts >= signal_ts + hours * 3600
        ]
        if not pending:
            continue

        end_ts = signal_ts + max(pending) * 3600
        klines = api_get("/fapi/v1/klines", {
            "symbol": symbol,
            "interval": "1h",
            "startTime": signal_ts * 1000,
            "endTime": min(end_ts, now_ts) * 1000,
            "limit": 500,
        }) or []
        btc_key = (signal_ts, max(pending))
        if btc_key not in btc_cache:
            btc_cache[btc_key] = api_get("/fapi/v1/klines", {
                "symbol": "BTCUSDT",
                "interval": "1h",
                "startTime": (signal_ts - 3600) * 1000,
                "endTime": min(end_ts, now_ts) * 1000,
                "limit": 500,
            }) or []
        btc_rows = btc_cache[btc_key]
        btc_entry_rows = [
            row for row in btc_rows
            if isinstance(row, list) and int(safe_float(row[0])) <= signal_ts * 1000
        ]
        btc_entry = safe_float(btc_entry_rows[-1][4]) if btc_entry_rows else 0

        for horizon in pending:
            target_ms = (signal_ts + horizon * 3600) * 1000
            outcome = outcome_from_klines(klines, entry_price, target_ms)
            if not outcome:
                continue
            benchmark = outcome_from_klines(btc_rows, btc_entry, target_ms)
            benchmark_return = benchmark["return_pct"] if benchmark else 0.0
            conn.execute(
                """INSERT OR REPLACE INTO signal_outcomes
                   (signal_id, horizon_hours, return_pct, mfe_pct, mae_pct,
                    benchmark_return_pct, evaluated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    signal_id, horizon, outcome["return_pct"],
                    outcome["mfe_pct"], outcome["mae_pct"], benchmark_return,
                    datetime.now(timezone(timedelta(hours=8))).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                ),
            )
            evaluated += 1
        if evaluated >= limit:
            break
    conn.commit()
    print(f"  ✅ 新增 {evaluated} 条前瞻验证结果")
    return evaluated


def build_validation_report(conn):
    rows = conn.execute(
        """SELECT s.strategy, o.horizon_hours, COUNT(*),
                  AVG(o.return_pct), AVG(CASE WHEN o.return_pct > 0 THEN 1.0 ELSE 0.0 END),
                  AVG(o.mfe_pct), AVG(o.mae_pct),
                  AVG(o.return_pct - o.benchmark_return_pct)
           FROM signal_snapshots s
           JOIN signal_outcomes o ON o.signal_id = s.id
           GROUP BY s.strategy, o.horizon_hours
           ORDER BY s.strategy, o.horizon_hours"""
    ).fetchall()
    if not rows:
        return "📈 **信号验证**\n暂无到期样本。持续运行 oi/full，并定期执行 evaluate。"

    lines = ["📈 **信号验证**", "策略 | 周期 | 样本 | 平均收益 | 胜率 | MFE | MAE | 超额"]
    for strategy, horizon, count, avg_ret, win_rate, mfe, mae, excess in rows:
        lines.append(
            f"{strategy} | {horizon}h | {count} | {avg_ret:+.2f}% | "
            f"{win_rate*100:.0f}% | {mfe:+.1f}% | {mae:+.1f}% | {excess:+.2f}%"
        )
    lines.append(
        "说明: 超额=相对BTC同期；样本<30时只能观察，不能据此调参或加仓。"
    )
    return "\n".join(lines)


def scan_short_fuel():
    """策略2: 空头燃料 — 涨了+费率负+OI大 = 庄家拉盘爆空单"""
    print("📊 扫描空头燃料（费率为负+在涨的币）...")
    
    tickers = api_get("/fapi/v1/ticker/24hr")
    premiums = api_get("/fapi/v1/premiumIndex")
    
    if not tickers or not premiums:
        return [], []
    
    funding_map = {p["symbol"]: float(p["lastFundingRate"]) 
                   for p in premiums if p["symbol"].endswith("USDT")}
    
    fuel_targets = []     # 已在涨+费率负 = 正在squeeze
    squeeze_targets = []  # 费率极负+还没大涨 = 潜在squeeze
    
    for t in tickers:
        sym = t["symbol"]
        if not sym.endswith("USDT"):
            continue
        
        px_chg = float(t["priceChangePercent"])
        vol = float(t["quoteVolume"])
        fr = funding_map.get(sym, 0)
        coin = sym.replace("USDT", "")
        price = float(t["lastPrice"])
        
        item = {
            "coin": coin, "symbol": sym,
            "px_chg": px_chg, "funding": fr,
            "vol": vol, "price": price,
        }
        
        # 正在squeeze: 涨>5% + 费率负 + Vol>$5M
        if px_chg > 5 and fr < -0.0003 and vol > 5_000_000:
            item["fuel_score"] = abs(fr) * 10000 * px_chg
            fuel_targets.append(item)
        
        # 潜在squeeze: 费率很负 + 还没大涨(<10%) + Vol>$2M
        elif fr < -0.0005 and px_chg < 10 and vol > 2_000_000:
            item["fuel_score"] = abs(fr) * 10000
            squeeze_targets.append(item)
    
    fuel_targets.sort(key=lambda x: x["fuel_score"], reverse=True)
    squeeze_targets.sort(key=lambda x: x["fuel_score"], reverse=True)
    
    print(f"  ✅ 正在squeeze: {len(fuel_targets)}个, 潜在squeeze: {len(squeeze_targets)}个")
    return fuel_targets, squeeze_targets


def build_fuel_report(fuel_targets, squeeze_targets):
    """生成空头燃料报告"""
    if not fuel_targets and not squeeze_targets:
        return ""
    
    now = datetime.now(timezone(timedelta(hours=8)))
    lines = [
        f"🔥 **空头燃料扫描**",
        f"⏰ {now.strftime('%Y-%m-%d %H:%M')} CST",
        f"━━━━━━━━━━━━━━━━━━",
        f"逻辑：费率负=大量做空，庄家拉盘爆空单+收资金费",
        "",
    ]
    
    if fuel_targets:
        lines.append(f"🚀 **正在Squeeze** ({len(fuel_targets)}个) — 涨了+空头还在扛")
        for t in fuel_targets[:8]:
            fr_pct = t["funding"] * 100
            flag = "🎯极度!" if fr_pct < -0.1 else "⚠️"
            lines.append(
                f"  {flag} **{t['coin']}** | 涨{t['px_chg']:+.1f}% | "
                f"费率🧊{fr_pct:.4f}% | Vol {format_usd(t['vol'])}"
            )
        lines.append("")
    
    if squeeze_targets:
        lines.append(f"🎯 **潜在Squeeze** ({len(squeeze_targets)}个) — 费率极负+还没大涨")
        for t in squeeze_targets[:8]:
            fr_pct = t["funding"] * 100
            lines.append(
                f"  🧊 {t['coin']} | 价格{t['px_chg']:+.1f}% | "
                f"费率{fr_pct:.4f}% | Vol {format_usd(t['vol'])}"
            )
    
    return "\n".join(lines)


def main_legacy():
    mode = sys.argv[1] if len(sys.argv) > 1 else "full"
    
    print(f"🏦 庄家收筹雷达 v1 — {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"   模式: {mode}\n")
    
    conn = init_db()
    
    if mode in ("full", "pool"):
        # === 模块A: 更新收筹标的池 ===
        results = scan_accumulation_pool()
        
        if results:
            save_watchlist(conn, results)
            report = build_pool_report(results)
            if report:
                send_telegram(report)
    
    if mode in ("full", "oi"):
        # === 综合扫描：OI + 费率 + 收筹 三维合一 ===
        watchlist = load_watchlist_symbols(conn)
        watchlist_set = set(watchlist)
        
        if not watchlist:
            print("⚠️ 标的池为空，先运行 pool 模式")
            conn.close()
            return
        
        # 1. 拿全市场费率+行情
        tickers_raw = api_get("/fapi/v1/ticker/24hr")
        premiums_raw = api_get("/fapi/v1/premiumIndex")
        
        if not tickers_raw or not premiums_raw:
            print("❌ API失败")
            conn.close()
            return
        
        ticker_map = {}
        for t in tickers_raw:
            if t["symbol"].endswith("USDT"):
                ticker_map[t["symbol"]] = {
                    "px_chg": float(t["priceChangePercent"]),
                    "vol": float(t["quoteVolume"]),
                    "price": float(t["lastPrice"]),
                }
        
        funding_map = {}
        for p in premiums_raw:
            if p["symbol"].endswith("USDT"):
                funding_map[p["symbol"]] = float(p["lastFundingRate"])
        
        # 1.5 拉真实流通市值（币安现货API，一次全量）
        mcap_map = {}  # coin名 -> marketCap
        try:
            import requests as _req
            _r = _req.get("https://www.binance.com/bapi/composite/v1/public/marketing/symbol/list", timeout=10)
            if _r.status_code == 200:
                for item in _r.json().get("data", []):
                    name = item.get("name", "")
                    mc = item.get("marketCap", 0)
                    if name and mc:
                        mcap_map[name] = float(mc)
                print(f"✅ 拉到 {len(mcap_map)} 个币的真实市值")
        except Exception as e:
            print(f"⚠️ 市值API失败，走fallback: {e}")
        
        # 2. 拉热度数据（CoinGecko Trending + 成交量暴增）
        heat_map = {}  # coin名 -> heat_score (0-100)
        cg_trending = set()
        try:
            import requests as _req
            _r = _req.get("https://api.coingecko.com/api/v3/search/trending", timeout=10)
            if _r.status_code == 200:
                for item in _r.json().get("coins", []):
                    sym = item["item"]["symbol"].upper()
                    rank = item["item"].get("score", 99)
                    cg_trending.add(sym)
                    heat_map[sym] = heat_map.get(sym, 0) + max(50 - rank * 3, 10)  # top1=50分, top10=20分
                print(f"🔥 CoinGecko Trending: {len(cg_trending)}个币")
        except Exception as e:
            print(f"⚠️ CG Trending失败: {e}")
        
        # 成交量暴增检测（24hVol vs 5日均Vol）
        vol_surge_coins = set()
        for sym, tk in ticker_map.items():
            coin = sym.replace("USDT", "")
            vol_24h = tk["vol"]
            # 快速拿5天均量（用ticker的数据粗估，精确版在后面OI扫描时补充）
            # 这里先标记vol > $20M的为候选
            if vol_24h > 20_000_000:
                kl = api_get("/fapi/v1/klines", {"symbol": sym, "interval": "1d", "limit": 6})
                if kl and len(kl) >= 5:
                    avg_5d = sum(float(k[7]) for k in kl[:-1]) / (len(kl)-1)
                    if avg_5d > 0:
                        ratio = vol_24h / avg_5d
                        if ratio >= 2.5:  # 成交量放大2.5倍以上
                            vol_surge_coins.add(coin)
                            heat_map[coin] = heat_map.get(coin, 0) + min(ratio * 10, 50)  # 最高50分
                    import time; time.sleep(0.05)
        
        print(f"📈 成交量暴增(≥2.5x): {len(vol_surge_coins)}个币")
        # 双重热度
        dual_heat = cg_trending & vol_surge_coins
        if dual_heat:
            for coin in dual_heat:
                heat_map[coin] = heat_map.get(coin, 0) + 20  # 双重信号bonus
            print(f"🔥🔥 双重热度: {dual_heat}")
        
        # 3. 从DB读收筹数据
        c2 = conn.cursor()
        c2.execute("SELECT symbol, score, sideways_days, range_pct, avg_vol, status FROM watchlist")
        pool_map = {}
        for row in c2.fetchall():
            pool_map[row[0]] = {"pool_score": row[1], "sideways_days": row[2], "range_pct": row[3], "avg_vol": row[4], "status": row[5]}
        
        # 3. 扫OI（标的池中放量的 + Top100）
        scan_syms = set()
        for sym, pd in pool_map.items():
            if "放量" in pd.get("status", "") or "开始" in pd.get("status", ""):
                scan_syms.add(sym)
        top_by_vol = sorted(ticker_map.items(), key=lambda x: x[1]["vol"], reverse=True)[:100]
        for sym, _ in top_by_vol:
            scan_syms.add(sym)
        
        oi_map = {}
        for i, sym in enumerate(scan_syms):
            oi_hist = api_get("/futures/data/openInterestHist", {"symbol": sym, "period": "1h", "limit": 6})
            if oi_hist and len(oi_hist) >= 2:
                curr = float(oi_hist[-1]["sumOpenInterestValue"])
                prev_1h = float(oi_hist[-2]["sumOpenInterestValue"])
                prev_6h = float(oi_hist[0]["sumOpenInterestValue"])
                d1h = ((curr - prev_1h) / prev_1h * 100) if prev_1h > 0 else 0
                d6h = ((curr - prev_6h) / prev_6h * 100) if prev_6h > 0 else 0
                circ_supply = float(oi_hist[-1].get("CMCCirculatingSupply", 0))
                oi_map[sym] = {"oi_usd": curr, "d1h": d1h, "d6h": d6h, "circ_supply": circ_supply}
            if (i+1) % 10 == 0:
                import time; time.sleep(0.5)
        
        # 4. 三策略独立评分
        
        # 共用数据预处理
        all_syms = set(list(pool_map.keys()) + list(oi_map.keys()))
        coin_data = {}
        for sym in all_syms:
            tk = ticker_map.get(sym, {})
            if not tk: continue
            pool = pool_map.get(sym, {})
            oi = oi_map.get(sym, {})
            fr = funding_map.get(sym, 0)
            coin = sym.replace("USDT", "")
            
            d6h = oi.get("d6h", 0)
            fr_pct = fr * 100
            oi_usd = oi.get("oi_usd", 0)
            # 真实流通市值：优先现货API，fallback合约OI接口的CMC数据，最后粗估
            if coin in mcap_map:
                est_mcap = mcap_map[coin]
            else:
                circ_supply = oi.get("circ_supply", 0)
                price = tk.get("price", 0) if isinstance(tk, dict) else 0
                if circ_supply > 0 and price > 0:
                    est_mcap = circ_supply * price
                else:
                    est_mcap = max(tk["vol"] * 0.3, oi_usd * 2) if oi_usd > 0 else tk["vol"] * 0.3
            sw_days = pool.get("sideways_days", 0) if pool else 0
            pool_sc = pool.get("pool_score", 0) if pool else 0
            
            heat = heat_map.get(coin, 0)
            
            coin_data[sym] = {
                "coin": coin, "sym": sym,
                "px_chg": tk["px_chg"], "vol": tk["vol"],
                "fr_pct": fr_pct, "d6h": d6h,
                "oi_usd": oi_usd, "est_mcap": est_mcap,
                "sw_days": sw_days, "pool_sc": pool_sc,
                "in_pool": bool(pool), "heat": heat,
                "in_cg": coin in cg_trending,
                "vol_surge": coin in vol_surge_coins,
            }
        
        # ═══════════════════════════════════════
        # 策略1: 追多 — 纯费率排名
        # ═══════════════════════════════════════
        chase = []
        for sym, d in coin_data.items():
            if d["px_chg"] > 3 and d["fr_pct"] < -0.005 and d["vol"] > 1_000_000:
                # 查费率趋势
                fr_hist = api_get("/fapi/v1/fundingRate", {"symbol": sym, "limit": 5})
                fr_rates = [float(f["fundingRate"]) * 100 for f in fr_hist] if fr_hist else [d["fr_pct"]]
                fr_prev = fr_rates[-2] if len(fr_rates) >= 2 else d["fr_pct"]
                fr_delta = d["fr_pct"] - fr_prev
                
                trend = "🔥加速" if fr_delta < -0.05 else "⬇️变负" if fr_delta < -0.01 else "➡️" if abs(fr_delta) < 0.01 else "⬆️回升"
                
                chase.append({**d, "fr_delta": fr_delta, "trend": trend,
                              "rates": " → ".join([f"{x:.3f}" for x in fr_rates[-3:]])})
                import time; time.sleep(0.2)
        
        # 纯按费率绝对值排序（越负越前）
        chase.sort(key=lambda x: x["fr_pct"])
        
        # ═══════════════════════════════════════
        # 策略2: 综合 — 各维度均衡(各25分)
        # ═══════════════════════════════════════
        combined = []
        for sym, d in coin_data.items():
            # 费率分(25) — 越负越好
            fr = d["fr_pct"]
            if fr < -0.5: f_sc = 25
            elif fr < -0.1: f_sc = 22
            elif fr < -0.05: f_sc = 18
            elif fr < -0.03: f_sc = 14
            elif fr < -0.01: f_sc = 10
            elif fr < 0: f_sc = 5
            else: f_sc = 0
            
            # 市值分(25) — 用真实流通市值
            mc = d["est_mcap"]
            if mc > 0 and mc < 50e6: m_sc = 25
            elif mc < 100e6: m_sc = 22
            elif mc < 200e6: m_sc = 20
            elif mc < 300e6: m_sc = 17
            elif mc < 500e6: m_sc = 12
            elif mc < 1e9: m_sc = 7
            else: m_sc = 0
            
            # 横盘分(25)
            sw = d["sw_days"]
            if sw >= 120: s_sc = 25
            elif sw >= 90: s_sc = 22
            elif sw >= 75: s_sc = 18
            elif sw >= 60: s_sc = 14
            elif sw >= 45: s_sc = 10
            else: s_sc = 0
            
            # OI分(25)
            abs6 = abs(d["d6h"])
            if abs6 >= 15: o_sc = 25
            elif abs6 >= 8: o_sc = 22
            elif abs6 >= 5: o_sc = 18
            elif abs6 >= 3: o_sc = 14
            elif abs6 >= 2: o_sc = 10
            else: o_sc = 0
            
            total = f_sc + m_sc + s_sc + o_sc
            if total < 25: continue
            
            combined.append({**d, "total": total,
                            "f_sc": f_sc, "m_sc": m_sc, "s_sc": s_sc, "o_sc": o_sc})
        
        combined.sort(key=lambda x: x["total"], reverse=True)
        
        # ═══════════════════════════════════════
        # 策略3: 埋伏 — 市值>OI>横盘>费率
        # ═══════════════════════════════════════
        ambush = []
        for sym, d in coin_data.items():
            if not d["in_pool"]: continue  # 必须在收筹池
            if d["px_chg"] > 50: continue  # 已经暴涨的排除
            
            # 1.市值(35分) — 核心！越低越好（真实流通市值）
            mc = d["est_mcap"]
            if mc > 0 and mc < 50e6: m_sc = 35
            elif mc < 100e6: m_sc = 32
            elif mc < 150e6: m_sc = 28
            elif mc < 200e6: m_sc = 25
            elif mc < 300e6: m_sc = 20
            elif mc < 500e6: m_sc = 12
            elif mc < 1e9: m_sc = 5
            else: m_sc = 0
            
            # 2.OI异动(30分) — OI涨+市值低=极好
            abs6 = abs(d["d6h"])
            if abs6 >= 10: o_sc = 30
            elif abs6 >= 5: o_sc = 25
            elif abs6 >= 3: o_sc = 20
            elif abs6 >= 2: o_sc = 14
            elif abs6 >= 1: o_sc = 8
            else: o_sc = 0
            # 暗流加分：OI涨但价格平
            if d["d6h"] > 2 and abs(d["px_chg"]) < 5:
                o_sc = min(o_sc + 5, 30)
            
            # 3.横盘(20分)
            sw = d["sw_days"]
            if sw >= 120: s_sc = 20
            elif sw >= 90: s_sc = 17
            elif sw >= 75: s_sc = 14
            elif sw >= 60: s_sc = 10
            elif sw >= 45: s_sc = 6
            else: s_sc = 0
            
            # 4.负费率(15分) — 有负费率是bonus
            fr = d["fr_pct"]
            if fr < -0.1: f_sc = 15
            elif fr < -0.05: f_sc = 12
            elif fr < -0.03: f_sc = 9
            elif fr < -0.01: f_sc = 6
            elif fr < 0: f_sc = 3
            else: f_sc = 0
            
            total = m_sc + o_sc + s_sc + f_sc
            if total < 20: continue
            
            ambush.append({**d, "total": total,
                          "m_sc": m_sc, "o_sc": o_sc, "s_sc": s_sc, "f_sc": f_sc})
        
        ambush.sort(key=lambda x: x["total"], reverse=True)
        
        # ═══════════════════════════════════════
        # 5. 生成推送 + 值得关注提醒
        # ═══════════════════════════════════════
        def mcap_str(v):
            if v >= 1e6: return f"${v/1e6:.0f}M"
            if v >= 1e3: return f"${v/1e3:.0f}K"
            return f"${v:.0f}"
        
        now = datetime.now(timezone(timedelta(hours=8)))
        lines = [
            f"🏦 **庄家雷达** 三策略+热度",
            f"⏰ {now.strftime('%Y-%m-%d %H:%M')} CST",
        ]
        
        # 表0: 热度榜（最重要，放最前面）
        hot_coins = sorted(
            [d for d in coin_data.values() if d["heat"] > 0],
            key=lambda x: x["heat"], reverse=True
        )
        if hot_coins:
            lines.append(f"\n🔥 **热度榜** (CG趋势+成交量暴增)")
            for s in hot_coins[:8]:
                tags = []
                if s["in_cg"]: tags.append("🌐CG热搜")
                if s["vol_surge"]: tags.append("📈放量")
                oi_tag = f"OI{s['d6h']:+.0f}%" if abs(s["d6h"]) >= 3 else ""
                if oi_tag: tags.append(f"⚡{oi_tag}")
                if s["in_pool"]: tags.append(f"💤池{s['sw_days']}天")
                fr_tag = f"🧊{s['fr_pct']:.2f}%" if s["fr_pct"] < -0.03 else ""
                if fr_tag: tags.append(fr_tag)
                lines.append(
                    f"  {s['coin']:<8} ~{mcap_str(s['est_mcap'])} 涨{s['px_chg']:+.0f}% | {' '.join(tags)}"
                )
        
        # 表1: 追多
        lines.append(f"\n🔥 **追多** (按费率排名)")
        if chase:
            for s in chase[:8]:
                lines.append(
                    f"  {s['coin']:<7} 费率{s['fr_pct']:+.3f}% {s['trend']}"
                    f" | 涨{s['px_chg']:+.0f}% | ~{mcap_str(s['est_mcap'])}"
                )
        else:
            lines.append("  暂无（需涨>3%+费率负）")
        
        # 表2: 综合
        lines.append(f"\n📊 **综合** (费率+市值+横盘+OI 各25)")
        for s in combined[:8]:
            dims = []
            if s["f_sc"] >= 10: dims.append(f"🧊{s['fr_pct']:.2f}%")
            if s["m_sc"] >= 12: dims.append(f"💎{mcap_str(s['est_mcap'])}")
            if s["s_sc"] >= 10: dims.append(f"💤{s['sw_days']}天")
            if s["o_sc"] >= 10: dims.append(f"⚡OI{s['d6h']:+.0f}%")
            lines.append(
                f"  {s['coin']:<7} {s['total']}分 | {' '.join(dims)}"
            )
        
        # 表3: 埋伏
        lines.append(f"\n🎯 **埋伏** (市值35+OI30+横盘20+费率15)")
        for s in ambush[:8]:
            tags = [f"~{mcap_str(s['est_mcap'])}"]
            if abs(s["d6h"]) >= 2: tags.append(f"OI{s['d6h']:+.0f}%")
            if s["d6h"] > 2 and abs(s["px_chg"]) < 5: tags.append("🎯暗流")
            if s["sw_days"] >= 45: tags.append(f"横盘{s['sw_days']}天")
            if s["fr_pct"] < -0.01: tags.append(f"费率{s['fr_pct']:.2f}%")
            lines.append(
                f"  {s['coin']:<7} {s['total']}分 | {' '.join(tags)}"
            )
        
        # ═══ 值得关注提醒 ═══
        highlights = []
        
        # 热度+收筹池重叠 = 最强信号（放最前面！热度领先OI）
        hot_pool = [d for d in coin_data.values() if d["heat"] > 0 and d["in_pool"]]
        for s in sorted(hot_pool, key=lambda x: x["heat"], reverse=True)[:2]:
            tags = []
            if s["in_cg"]: tags.append("CG热搜")
            if s["vol_surge"]: tags.append("放量")
            highlights.append(f"🔥💤 {s['coin']} 热度({'+'.join(tags)})+收筹{s['sw_days']}天=OI将涨")
        
        # 热度+OI已经在涨 = 正在发生
        hot_oi = [d for d in coin_data.values() if d["heat"] > 0 and d["d6h"] > 5]
        for s in sorted(hot_oi, key=lambda x: x["d6h"], reverse=True)[:2]:
            if s["coin"] not in " ".join(highlights):
                highlights.append(f"🔥⚡ {s['coin']} 热度+OI{s['d6h']:+.0f}%双涨！")
        
        # 追多里费率加速恶化的前2
        chase_fire = [s for s in chase[:5] if "加速" in s.get("trend", "")]
        for s in chase_fire[:2]:
            highlights.append(f"🔥 {s['coin']} 费率{s['fr_pct']:.3f}%加速恶化，空头涌入中")
        
        # 三个表都出现的币
        chase_coins = set(s["coin"] for s in chase[:10])
        combined_coins = set(s["coin"] for s in combined[:10])
        ambush_coins = set(s["coin"] for s in ambush[:10])
        
        # 追多+综合都出现
        overlap_2 = chase_coins & combined_coins
        if overlap_2:
            for c in list(overlap_2)[:2]:
                highlights.append(f"⭐ {c} 追多+综合双榜上榜")
        
        # 埋伏里OI暗流涌动的
        ambush_dark = [s for s in ambush[:10] if s["d6h"] > 2 and abs(s["px_chg"]) < 5]
        for s in ambush_dark[:2]:
            highlights.append(f"🎯 {s['coin']} 暗流！OI{s['d6h']:+.0f}%但价格没动，市值仅{mcap_str(s['est_mcap'])}")
        
        # 埋伏里市值极低+OI异动的
        ambush_gem = [s for s in ambush[:10] if s["est_mcap"] < 100e6 and abs(s["d6h"]) >= 3]
        for s in ambush_gem[:2]:
            if s["coin"] not in [h.split(" ")[1] for h in highlights]:
                highlights.append(f"💎 {s['coin']} 低市值{mcap_str(s['est_mcap'])}+OI{s['d6h']:+.0f}%，埋伏首选")
        
        if highlights:
            lines.append(f"\n💡 **值得关注**")
            for h in highlights[:7]:
                lines.append(f"  {h}")
        
        # 图例说明
        lines.append(f"\n📖 **图例**")
        lines.append("  🔥热度=CG热搜+成交量暴增(OI领先指标)")
        lines.append("  费率负=空头燃料 | 💎市值 | 💤横盘(收筹)")
        lines.append("  🔥💤热度+收筹=最强预判 | 🔥⚡热度+OI=正在发生")
        
        report = "\n".join(lines)
        send_telegram(report)
    
    conn.close()
    print("\n✅ 完成")


def run_pool_mode(conn):
    results, stats = scan_accumulation_pool()
    if not results:
        print("⚠️ 本次未发现收筹标的")
        return
    if not stats["complete"]:
        print(
            f"⚠️ K线请求成功率不足 "
            f"({stats['successful']}/{stats['requested']})，跳过数据库替换和推送"
        )
        return
    save_watchlist(conn, results)
    report = build_pool_report(results)
    if report:
        send_telegram(report)


def run_oi_mode(conn):
    watchlist = load_watchlist_symbols(conn)
    if not watchlist:
        print("⚠️ 标的池为空，先运行 pool 模式")
        return False

    context = load_market_context()
    if not context:
        print("❌ 行情或费率API失败")
        return False

    pool_map = load_pool_map(conn)
    ticker_map = context["ticker_map"]
    top_liquid = sorted(
        ticker_map.items(),
        key=lambda item: item[1]["vol"],
        reverse=True,
    )[:100]
    scan_symbols = set(pool_map)
    scan_symbols.update(symbol for symbol, _ in top_liquid)
    scan_symbols.intersection_update(ticker_map)
    print(f"📡 OI扫描范围: 收筹池{len(pool_map)}个 + 成交额Top100")

    oi_map = scan_oi_metrics(scan_symbols, ticker_map)
    coin_data = build_coin_data(
        pool_map,
        oi_map,
        ticker_map,
        context["funding_map"],
        context["funding_intervals"],
        context["metadata"],
        context["heat"],
    )
    apply_tradability(coin_data, context["book_map"])

    chase, combined, ambush = build_strategies(coin_data)
    record_signal_snapshots(conn, chase, combined, ambush)
    report, highlight_events = build_strategy_report(
        conn, coin_data, chase, combined, ambush, context["heat"]
    )
    sent = send_telegram(report)
    if sent and highlight_events:
        for event in highlight_events:
            record_alert(
                conn, event["symbol"], event["type"], event["price"],
                event["oi_delta"], event["text"],
            )
        conn.commit()
    return True


def run_evaluate_mode(conn, limit=30):
    evaluate_signal_outcomes(conn, limit=limit)
    send_telegram(build_validation_report(conn))


def main():
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else "full"
    if mode not in ("full", "pool", "oi", "evaluate"):
        print("用法: accumulation_radar.py [full|pool|oi|evaluate]")
        return 2

    print(
        f"🏦 庄家收筹雷达 v2 — "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    )
    print(f"   模式: {mode}\n")

    conn = init_db()
    try:
        if mode in ("full", "pool"):
            run_pool_mode(conn)
        if mode in ("full", "oi"):
            run_oi_mode(conn)
        if mode in ("full", "evaluate"):
            run_evaluate_mode(conn)
    finally:
        conn.close()
    print("\n✅ 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
