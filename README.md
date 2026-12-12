# 🏦 庄家收筹雷达 (Accumulation Radar)

扫描加密货币合约市场的疑似收筹信号：横盘吸筹检测 + 方向化OI监控 + 三策略评分。纯Python，零AI成本，Telegram推送，并把每次信号落库用于后续收益验证。

> 这是候选标的雷达，不是自动交易系统。它不连接交易账户、不下单，也不保证收益。

## 核心理念

> 长期横盘+低量可能是收筹 → OI持仓数量与价格行为共振 → 才进入交易候选

- OI 美元值上涨可能只是价格变化，核心看 OI 持仓数量是否增长
- 负费率可能来自空头，也可能来自现货多/合约空的套利，必须结合价格和 OI
- 低流动性不是免费期权：成交额、点差和FDV稀释会先过滤不可交易标的
- 所有策略分数只代表排序，必须经过样本外收益验证后才能提高仓位

## 三策略独立评分

### 🔥 追多 — 负费率趋势（短线轧空）
| 指标 | 含义 |
|------|------|
| 费率负值 | 越负=空头越拥挤，但不是单独做多理由 |
| 🔥加速 | 费率比上期更负，空头还在加仓 |
| ⬇️变负 | 费率从正转负，刚有人做空 |
| ⬆️回升 | 空头在减少，燃料变少，不进入追多榜 |

前提条件：涨>3% + 8小时等效费率为负 + 成交额≥$3M + 点差≤60bps。排序使用年化费率。

### 📊 综合 — 四维均衡（各25分=100分）
| 图标 | 维度 | 满分 |
|------|------|------|
| 🧊 | 费率（越负越好） | 25 |
| 💎 | 市值（越低越好） | 25 |
| 💤 | 横盘天数（越久越好） | 25 |
| ⚡ | OI持仓数量增长（只奖励增长） | 25 |

### 🎯 埋伏 — 提前布局（中长线）
| 维度 | 权重 | 逻辑 |
|------|------|------|
| 💎市值 | **35** | <$50M满分，低市值=大空间 |
| ⚡OI | 30 | OI数量增长+同周期价格行为确认 |
| 💤横盘 | 20 | ≥120天满分，收筹时间 |
| 🧊费率 | 15 | 有负费率是bonus |

前提条件：收筹池数据未过期 + 可交易 + 已知市值 + 涨幅<50%

### 🛡️ 可交易过滤

以下条件不满足的标的可以继续观察，但不会进入三张策略榜：

- 24小时成交额 ≥ $3M
- 买卖盘口点差 ≤ 60bps
- 盘口数据完整、价格有效
- 收筹池最后更新时间 ≤ 3天
- 市值未知、FDV稀释过大、上市时间过短会进入风险标记

### 💡 值得关注（自动提醒）
- 🔥 费率加速恶化 — 空头疯狂涌入
- ⭐ 双榜上榜 — 多维度共振
- 🎯 暗流 — OI变但价没动（最经典庄家收筹信号）
- 💎 低市值+OI异动 — 埋伏首选

## 数据源

全部免费公开API，无需API Key：

| 数据 | 接口 | 说明 |
|------|------|------|
| 真实流通市值 | 币安现货 `bapi/composite/v1/public/marketing/symbol/list` | 一次请求全量市值与FDV |
| K线/行情 | 币安合约 `/fapi/v1/klines`, `/fapi/v1/ticker/24hr` | 历史K线+24h行情 |
| OI历史 | 币安合约 `/futures/data/openInterestHist` | 含CMC流通量(备用) |
| 资金费率 | 币安合约 `/fapi/v1/premiumIndex`, `/fapi/v1/fundingInfo` | 当前费率+结算周期标准化 |
| 盘口 | 币安合约 `/fapi/v1/ticker/bookTicker` | 全市场买卖价与点差过滤 |
| 热度 | CoinGecko Trending + 成交量放大 | 只做关注度，不直接计分 |

**市值Fallback**：币安现货API → 合约OI接口CMCCirculatingSupply×价格 → 未知记0分，不再用成交额伪造市值。

## 安装 & 配置

```bash
git clone https://github.com/ZhangTao880414/accumulation-radar.git
cd accumulation-radar

# Python 3.8+ 即可，唯一依赖是 requests
pip install requests

# 配置 Telegram 推送（可选）
cp .env.example .env.oi
# 编辑 .env.oi，填入你的 TG_BOT_TOKEN 和 TG_CHAT_ID
```

### 创建 Telegram Bot
1. 找 [@BotFather](https://t.me/BotFather)，发 `/newbot`
2. 获得 Bot Token
3. 给 bot 发条消息，然后访问 `https://api.telegram.org/bot<TOKEN>/getUpdates` 获取你的 Chat ID

## 使用

```bash
# 每天跑一次：全市场535合约扫描收筹标的池
python3 accumulation_radar.py pool

# 每小时跑一次：三策略评分 + OI异动监控
python3 accumulation_radar.py oi

# 全部都跑（pool + oi + evaluate）
python3 accumulation_radar.py full

# 补充到期信号的24h/72h/168h收益并推送验证报告
python3 accumulation_radar.py evaluate
```

`oi` 会扫描完整收筹池，并补充24小时成交额前100的合约，避免只监控已经开始放量的旧池标的。

### 推荐 Crontab 配置

```crontab
# 每天10:00更新收筹标的池
0 10 * * *  cd /path/to/accumulation-radar && python3 accumulation_radar.py pool >> accumulation.log 2>&1

# 每小时:30扫描OI异动+三策略评分
30 * * * *  cd /path/to/accumulation-radar && python3 accumulation_radar.py oi >> accumulation_oi.log 2>&1

# 每天11:00计算到期信号表现
0 11 * * *  cd /path/to/accumulation-radar && python3 accumulation_radar.py evaluate >> accumulation_eval.log 2>&1
```

## 信号验证

每次 `oi/full` 会把三策略前10名写入 `signal_snapshots`。`evaluate` 模式随后计算：

- 信号后 24h / 72h / 168h 收益
- 期间最大有利波动 MFE
- 期间最大不利波动 MAE
- 相对 BTC 同周期的超额收益
- 各策略胜率与平均收益

样本少于30条时只能观察，不能用于调参或提高仓位。这样先验证策略是否真的优于随机选币，再决定是否继续增加指标。已下架或缺少历史K线的标的仍可能造成验证样本偏差。

## 推送示例

```
🏦 庄家雷达 三策略
⏰ 2026-04-24 09:51 CST

🔥 追多 (按费率排名)
  RED     费率-1.003% 🔥加速 | 涨+17% | ~$57M
  KAT     费率-0.627% 🔥加速 | 涨+45% | ~$36M
  MOVR    费率-0.146% 🔥加速 | 涨+56% | ~$30M

📊 综合 (费率+市值+横盘+OI 各25)
  MOVR    86分 | 🧊-0.15% 💎$30M 💤71天 ⚡OI+8%
  KAT     75分 | 🧊-0.63% 💎$36M ⚡OI+33%

🎯 埋伏 (市值35+OI30+横盘20+费率15)
  RARE    82分 | ~$18M OI+6% 横盘75天
  SAGA    74分 | ~$15M OI+4% 🎯暗流 横盘77天

💡 值得关注
  🔥 RED 费率-1.003%加速恶化，空头涌入中
  🎯 SAGA 暗流！OI+4%但价格没动，市值仅$15M

📖 图例
  费率负=空头多(燃料) | 🔥加速/⬇️变负/⬆️回升=费率趋势
  💎市值 | 💤横盘天数(收筹时长) | ⚡OI数量变化(资金异动)
  🎯暗流=OI动但价没动(收筹信号)
```

## OI异动信号解读

| OI | 价格 | 信号 | 含义 |
|----|------|------|------|
| ↑ | ↑ | 🟢主动加仓做多 | 趋势确立 |
| ↑ | ↓ | 🔴主动加仓做空 | 空头建仓 |
| ↑ | 平 | ⚡暗流涌动 | **最佳埋伏时机** |
| ↓ | ↑ | 💪Squeeze | 空头爆仓 |
| ↓ | ↓ | 💨平仓潮 | 多头止损 |

策略只奖励 OI 数量增长；OI 下降即使价格波动很大，也不会获得多头资金分。

## 成本

- **$0/月** — 纯Python + 公开API
- 无AI调用，无付费API Key
- 币安API免费，限速宽松

## 测试

```bash
python -m unittest -v test_accumulation_radar.py
```

Windows 可直接运行 `04_start_evaluate.bat` 补充信号表现。

## License

MIT
