# Phase 0：信号评估首评（2026-12-11）

> 这是一次 **point-in-time 信号评估**，不是可交易回测。没有交易成本、滑点、
> 仓位限制、T+1 执行细节和幸存者偏差修正；结论只说明“这些评级在本次样本里
> 有没有信息量”，不是收益承诺。
>
> ⚠️ **口径变更（v0.5.33）**：后验收益入场改为「分析日之后首个共同交易日开盘价」，
> 退出为持有 N 个基准交易日的收盘价（旧口径用分析日/首个共同交易日收盘价入场）。
> 本文件中的历史数字产生于旧口径，不能与新口径结果直接比较；请用新版
> `scripts/evaluate_signals.py` 重算。新评估还会输出 Brier/ECE 校准、置信度分层、
> 预期收益误差、成本敏感性与日期级组合代理。
>
> **新口径复评（2026-01-01/02，86 条旧日志，`phase0-next-open-86`）**：0 errors /
> 0 partial；5/20/60d 相对方向 31.3%/16.4%/25.4%，signal alpha
> -2.37%/-4.74%/-8.20%，signal raw -1.46%/-3.24%/+0.41%；5d/20d 相对+绝对
> `negative_edge`，60d 相对 `negative_edge`、绝对 `no_edge_detected`。换开盘入场后
> 负 edge 结论不变。in-sample 76 / OOS 10（`--oos-start 2026-09-01`）。
>
> **新链路 4-run 冒烟（`phase1-next-open-smoke-4-b700`，2026-08-24/09-21 ×
> 600519/601318，opencodego/deepseek-v4.1-flash）**：4/4 complete，tokens
> 51.7-59.6 万/run；**`--token-budget 450000` 时 4/4 因 token 预算被标 PARTIAL，
> 默认已上调为 700000**。4 条记录 `schema_version=2`、`regime/quality_grades/
> analyst_summaries/confidence_score/prob_up/scenario/expected_return/invalidation`
> 全部落盘；entry_date 均为下一交易日（08-24→08-25，09-21→09-22）。样本仅 4 条，
> 统计结果不具备推断意义，只验证链路。
>
> **预注册 8-run 样本外评估（`phase1-oos-8-20270102`，2027-01-02）**：
> 固定网格 `2025-12-15`（in-sample）/ `2026-04-20`（OOS，`--oos-start 2026-01-01`）
> × `600519/300750/601318/600036`，`workers=4`，8/8 complete、0 error、0 partial，
> tokens 40.7-65.9 万/run。剔除 2 条 Hold 后方向样本 n=6：5/20/60d 方向
> **50.0%/33.3%/50.0%**，signal alpha **+0.11%/-2.62%/-1.66%**，signal raw
> +0.34%/-2.56%/-2.36%；20d/60d 在 in-sample 与 OOS 两半均为负 alpha；成本 20/50bps
> 后 20d alpha -2.82%/-3.12%。Calibration n=7（1 条 2025-12-15 300750 因 PM
> structured-output 被 max_tokens=16384 截断回退自由文本，schema_version=1 缺校准字段）：
> 20d Brier 0.208 / ECE 0.306，60d Brier 0.285 / ECE 0.359；预测上涨概率 45%~50% vs
> 实际 14% 上涨率（样本极小）。confidence 全部落在 medium（C 级质量约束上限 0.50），
> 无法检验单调性。**结论：无稳定 edge 证据、校准偏差明显、样本远不足下结论；
> 不据此扩大规则/prompt 改动。** 期间发现并修复：eval 默认 `max_tokens` 16k→32k；
> 指数历史回退 Sina 只取 120 根导致 2026-04-20 regime 缺失 → 改为 800 根并验证
> 仍为 `range/neutral/medium`。

## 数据

- 来源：`~/.tradingagents/logs` 中已保存的 `full_states_log_*.json`（零 LLM 重跑）
- 记录：86 条已结算决策
- 日期：2026-07-04 .. 2026-09-28，41 个交易日
- 股票：22 只（000425, 000524, 001236, 002644, 002714, 002797, 300750,
  600031, 600196, 600215, 600360, 600575, 600600, 600684, 600795, 600887,
  600941, 600999, 601898, 603363, 603833, 603999）
- 评级分布：Underweight 36、Sell 22、Hold 19、Overweight 7、Buy 2
- 基准：沪深300；前向窗口：5 / 20 / 60 个基准交易日
- 行情源：playwright_service（东财增强 K 线）；同一批数据用 Sina HTTP 兜底复算，
  逐项结果一致
- ⚠️ **这两批结果都产生于 2026-12-11 的修复之前**：新闻工具没有按发布日期截断，
  且行情源使用未复权价格（Sina 日线本身不复权；playwright 在超过页面约 120 根
  K 线窗口时以 `fqt=0` 重取）。跨除权日的 5/20/60 日收益会被污染，历史分析还可能
  读到分析日之后的新闻。下面的数字只能当作“旧版本、旧数据层”的记录，不能当作
  当前代码的样本外证据；修复后需要重跑。

## 市场环境

沪深300 从 2026-07-06 的 4841.998 跌到 2026-09-28 的 4340.755，
**区间下跌 10.35%**。但样本内多数个股跑赢这个下跌的基准
（always-long 的 alpha 命中率 5/20/60d = 60.5% / 77.9% / 72.8%）。

## 结果（双口径）

`signal alpha` / `signal raw` 都按评级方向取符号：Sell 的股票跑赢（alpha）或上涨（raw）
记为负。置信区间按**日期**做 cluster bootstrap（34 / 34 / 31 个日期簇）。

| horizon | 相对方向正确率 | 绝对方向正确率 | signal alpha | signal raw return | always-long alpha / raw |
|---|---:|---:|---:|---:|---:|
| 5d | 31.3% [19.7, 41.7] | 40.3% [30.0, 49.2] | **-2.0%** [-3.5, -0.7] | **-1.2%** [-2.4, -0.2] | 60.5% / 57.0% |
| 20d | 19.4% [11.6, 26.9] | 26.9% [17.9, 37.7] | **-4.0%** [-5.4, -2.5] | **-2.7%** [-3.8, -1.4] | 77.9% / 65.1% |
| 60d | 27.0% [17.5, 37.5] | 49.2% [39.0, 60.0] | **-7.6%** [-10.5, -4.9] | +1.0% [-2.5, +4.4] | 72.8% / 44.4% |

| horizon | 相对 verdict | 绝对 verdict |
|---|---|---|
| 5d | `negative_edge` | `negative_edge` |
| 20d | `negative_edge` | `negative_edge` |
| 60d | `negative_edge` | `no_edge_detected` |

## 怎么读

- **5d / 20d：绝对和相对都亏。** 这批评级整体偏空（Underweight + Sell = 58/86），
  但样本股票在 5/20 日并没有下跌，跟随评级做空/低配在绝对收益上也是负的。
- **60d：绝对不亏，相对明显亏。** 沪深300 跌得更多，偏空评级在绝对收益上略微为正
  （+1.0%），但置信区间跨 0；相对基准则输了 7.6%。
- 评级单调性为 false；Buy 只有 2 条、Overweight 7 条，分组结论不可靠。
- 这不是“熊市偏见遇到牛市”这么简单：指数是跌的，但样本股票比指数抗跌；
  系统在 60 日“方向大致对”，却没有跑赢一个下跌的基准。

## 限制

1. **旧版本输出**：这些报告是历史运行产生的，不一定等于当前 HEAD 的提示词/模型/
   数据层；它评估的是“已保存的判断”，不是“现在这套代码”。
2. **单一 regime**：2026-07..09 是下跌但个股相对抗跌的样本；不能外推到上涨/震荡市。
3. **重叠窗口**：同一股票在相近日期多次决策，5/20/60 日收益高度重叠；
   cluster bootstrap 已缓解，但有效样本仍小于 86。
4. **非可交易回测**：没有成本、滑点、仓位、T+1、涨跌停执行约束；
   signal return 是研究信号，不是策略 PnL。
5. **幸存者偏差**：22 只都是当前可交易的股票；已退市/长期停牌的样本不在内。

## 行情源：playwright_service 与 Sina 对照（已过时）

首评最初因 playwright_service 未启动而使用 Sina 兜底。随后启动 Chrome CDP 与
`worktrade2` 服务，预热后重跑同一批 86 条决策，逐条结果完全一致。

⚠️ **这个“一致”不能证明行情正确**：当时两边都是未复权价格。Sina 的
`getKLineData` 返回不复权日线；playwright 在请求超过页面约 120 根 K 线窗口时
默认 `fqt=0` 重取。两者一致只说明复权口径相同，跨除权日仍会制造假涨跌。

2026-12-11 起：

- `graph/returns.py`、`PlaywrightPriceSource`、`get_stock_kline_full`、
  `analyze_pattern` 显式传 `fqt=1`（前复权）；
- `--price-source sina` 保留为兼容别名，HTTP 兜底改用腾讯 `qfq` 日线
  （`_tencent_qfq_kline`），因为 Sina 日线不支持复权；
- 价格缓存文件名改为 `<ticker>-qfq.json`，旧的不复权缓存不会被静默复用。

注意：playwright_service 冷启动的第一次 K 线请求可能因页面未预热而失败，并把失败
缓存约 15 秒。`PlaywrightPriceSource` 现在会在首次失败后等待 16 秒重试一次，
避免 `auto` 过早回退到 HTTP 源。

用腾讯 qfq 复算同一批 86 条决策（`--price-source tencent`）：

| horizon | 相对方向正确率 | 绝对方向正确率 | signal alpha | signal raw |
|---|---:|---:|---:|---:|
| 5d | 31.3% | 43.3% | **-2.1%** | **-1.3%** |
| 20d | 17.9% | 26.9% | **-4.2%** | **-2.9%** |
| 60d | 27.0% | 47.6% | **-8.1%** | +0.5% |

verdict 与未复权版本相同（5/20d 相对+绝对 `negative_edge`，60d 相对
`negative_edge`、绝对 `no_edge_detected`）。复权修正对这批样本的**收益数字**影响
有限，但报告本身仍是旧新闻工具生成的，前视偏差没有被这次复算修掉；不能把上表
当成修复后的最终证据。

## 当前 HEAD 的 8 次精简评估（2026-12-11）

为了确认“旧报告”是否代表当前代码，跑了一个小网格：

```text
2 个日期（2026-01-05 / 2026-04-01）× 4 只票（600519 / 300750 / 601318 / 600036）
pipeline: market + fundamentals + news，2 轮工具
model: opencodego / deepseek-v4.1-flash
8 runs，总耗时 5462.7s（约 91 分钟），估算成本约 $0.29
```

结果：

| horizon | 相对方向正确率 | 绝对方向正确率 | signal alpha | signal raw |
|---|---:|---:|---:|---:|
| 5d | 12.5% | 25.0% | **-3.5%** [-5.0, -1.9] | **-2.3%** [-3.5, -1.1] |
| 20d | 25.0% | 37.5% | **-5.0%** [-6.1, -4.0] | **-3.1%** [-6.4, +0.1] |
| 60d | 25.0% | 25.0% | **-11.8%** [-21.6, -1.9] | **-8.3%** [-12.1, -4.5] |

- **8 条评级全部是 Overweight**，没有 Hold/Underweight/Sell；
- 因此 always-long 基线与模型完全相同（5/20/60d = 12.5% / 25% / 25%）；
- 20 日动量基线反而有 62.5% 的 alpha 命中率；
- verdict 都是 `insufficient_sample`（只有 2 个日期簇），但方向和幅度一致偏负。

**这不是一次干净的评估**：

- `mootdx` TCP 7709 不可用，每次首轮探测 14 台服务器约 220–300 秒；
- 东财 push2 个股信息被远端断开，F10/季频走 playwright，部分基本面字段缺失；
- 报告多次触发“分析预算已用尽”，且 `max_tokens=16384` 导致
  `finish_reason=length` 截断；
- 精简管线（3 分析师、2 轮工具）不等同于完整 7 分析师流程。

结论：当前精简管线在这 8 条样本里表现为**强多头偏向 + 负 alpha**，与 86 条旧报告的
“偏空”相反。说明问题不是固定看空/看多，而是**评级分布和校准都不稳定**。
样本太小，不能外推；但“全 Overweight”本身已经是一个需要解释的信号。

## 提速实测（2026-12-11）

已做三项：

1. **评估默认禁用 mootdx**（`TRADINGAGENTS_DISABLE_MOOTDX=1`），避免首轮探测
   14 台 TCP 7709 服务器；`--allow-mootdx` 可恢复。
2. **V4 系列全局默认 `max_tokens=32768`**，避免 V4.1 在 16384 处
   `finish_reason=length`；V4.1 的模型上限是 384k 输出。非 V4 模型仍用各自
   provider/capability 默认，避免把 32k 强加给只支持 8k 的模型。
3. **工具结果缓存**（`TRADINGAGENTS_TOOL_CACHE_DIR`），按 tool + args 落盘；
   首次运行 19 条缓存，重复相同 as-of 调用直接复用。**只在评估中启用**。

实测 1 次 run：

```text
wall_time         563.9s
llm_calls         9
avg LLM latency   58.7s
max LLM latency   163.8s
LLM time          ~528s（约 94%）
evidence          19
tokens            135,771
cost              ~$0.0263
```

结论：**当前瓶颈是 LLM 推理延迟，不是数据源**。禁用 mootdx、缓存工具结果对总耗时
帮助有限；下一阶段要减少节点/调用次数（例如跳过 bull/bear + 风控辩论，或只用
market + fundamentals），或降低 reasoning effort。单纯再优化 K 线/数据抓取不会
把 30 条样本从 5 小时降到可接受范围。

## 2026-12-11 修复：历史新闻前视偏差

新闻类工具此前有三类问题：

1. `get_global_news(curr_date, ...)` 计算了 `start_date`，但只把它写进标题，
   没有按发布时间过滤当前快讯；
2. `get_stock_news(limit)`、`get_f10_news(code, limit)`、`get_web_search(query, ...)`、
   `get_article_content(url, ...)` 没有 `curr_date` 参数，历史分析会返回当前网页；
3. 夸克搜索的 AI 总结基于当前结果，无法回溯到分析日。

现在：

- 上述 5 个工具都接收 `curr_date`；
- 历史日期按发布日期保留 `[curr_date - look_back, curr_date]` 内的条目，
  无日期条目直接略去；
- `get_web_search` 历史分析不返回 AI 总结，并且不再把 Bing `freshness=week`
  （相对今天）当作历史窗口；
- `get_article_content` 在历史分析中只返回发布日期可确认且不晚于分析日的正文，
  否则只返回拒绝原因；
- 过滤逻辑集中在 `tradingagents/dataflows/news_time.py`，并附 `as_of_notice`
  告诉模型略去了多少条；
- `get_news(ticker, start_date, end_date)` 也改用同一解析器。旧实现用
  `strptime(pub_time[:10], "%Y-%m-%d")`，遇到 `"MM-DD HH:MM"` 会解析失败并在
  `except` 里静默放行，等于把未来新闻当成了窗口内新闻。

`tests/test_news_time.py` 锁定窗口、跨年、中文日期、相对时间、工具级过滤和
“拒绝未来正文”的行为。

## 预算、partial 与并发（2026-12-12）

评估现在把“完整 run”和“partial run”分开统计：

- `results.jsonl` 每条记录带 `partial`、`budget_limits_hit`、`partial_reports`、
  `debate_complete`、`risk_complete`、`final_complete`；
- `report.md` / `summary.json` 的主统计只含 `partial=false`，partial 列表单独列出；
- resume 会重跑 partial 的 `(date, ticker)`，不会把截断决策当成完成；
- 旧 saved log 没有这些字段时视为 unknown（仍可评分），只有显式
  `partial=true` 才剔除。

预算语义：

- `--timeout` 是整次硬墙；`--reserve-seconds`（默认 240）留给最终决策；
- 研究截止 = `timeout - reserve`；到点后停止开新工具/辩论，最终决策仍有窗口；
- `llm_timeout`（评估默认 300s）是单请求超时；它才是真正能中断挂起 HTTP 调用的
  保险丝。只在每次调用前检查 deadline 无法中断已经在途的调用；
- `llm_max_retries=1`（评估默认）把最坏等待限制在约两个 `llm_timeout`；
- `--reasoning-effort low` 现在会透传给所有 OpenAI-compatible provider
  （opencodego / deepseek / qwen / glm 等），不再只对 `provider=openai` 生效；
  之前 opencodego 上会被静默忽略，模型可能长时间思考；
- ⚠️ 流式响应下 provider 可能持续发送 chunk，Python 侧无法强制 kill 一个已经在途的
  调用；如果某条 run 超过硬墙仍在跑，需要进程级看门狗，而不是再加一个 `if`。
- 一旦 PM 开始，不再开新研究；不要在 PM 调用中间杀进程。

输出预算（`default_config`）：

```text
report_char_limit    3000
debate_char_limit    1800
decision_char_limit  1800
```

上下文预算修复：

- `ContextBudget._shorten` 之前把 `MIN_TRUNCATED_CHARS=240` 当成每条工具结果的
  上限，导致 323k 字符的请求被压到 6k，模型几乎看不到工具数据；
- 现在每条消息按窗口份额裁剪（`target // 超限消息数`），240 只在最后兜底；
- 日志里的 `context budget: shortened ... to ...` 应接近 target，而不是几千字符。

并发：

- `--workers N` 用独立进程跑不同 `(date, ticker)`，默认 1；
- 4 并发时 CLI 自动把 `EM_MIN_INTERVAL` 设为 `workers` 秒（4 并发 = 4s/进程，
  4 个进程合计约 1 req/s）；也可手动调到 2–3s/进程；
- 自定义 `graph_factory`（测试）自动退回串行：`set_config` 是进程级全局状态，
  同进程多 graph 会互相覆盖 `data_cache_dir` / `evidence_run_id`。

推荐评估命令：

```bash
python scripts/evaluate_signals.py --run \
  --eval-id phase0-clean-20261212 --workers 4 \
  --dates 2026-01-05,2026-04-01,2026-07-01 \
  --tickers 600519,300750,601318,600036,000858,002594,688981,600900 \
  --analysts market,fundamentals,news \
  --timeout 1800 --reserve-seconds 240 --token-budget 700000 --tool-rounds 12 \
  --llm-timeout 300 --llm-max-retries 1 --reasoning-effort low --max-tokens 32768 \
  --provider opencodego --quick-model deepseek-v4.1-flash \
  --deep-model deepseek-v4.1-flash --price-source playwright
```

### 30–50 条 clean sample 的网格

用 benchmark 会话采样，而不是硬编码节假日：

```bash
--start 2025-06-01 --end 2026-08-31 --every 60 --max-dates 5 \
--tickers 600519,300750,601318,600036,000858,002594,688981,600900 \
--max-runs 0 --workers 4
```

5 个日期 × 8 只票 = 40 条；`every=60` 约每 3 个月一个点，覆盖约一年。
partial 会被主统计剔除，resume 会重跑。

## 复现
```bash
# 启动服务（worktrade2 环境）
# Chrome 需带 --remote-debugging-port=9222
conda activate worktrade2
python playwright_service/server.py --port 8765

# 零 LLM：评分已保存报告
python scripts/evaluate_signals.py --from-logs --price-source playwright \
  --eval-id phase0-saved-20261211-playwright --horizons 5,20,60 --bars 800
```

报告与逐条结果在 `~/.tradingagents/evals/<eval-id>/`：

```text
report.md
summary.json
prices/<ticker>-qfq.json
```

## 40 条 clean sample（2026-12-12）

```text
eval id      phase0-clean-40-20261212
dates        2025-08-26 / 2025-11-26 / 2026-03-02 / 2026-05-29 / 2026-08-24
tickers      600519 300750 601318 600036 000858 002594 688981 600900
pipeline     market + fundamentals + news
model        opencodego / deepseek-v4.1-flash
workers      4
wall         7,058.8s（约 118 分钟）
tokens       11,753,207
records      40（39 complete / 1 partial / 0 error）
```

评级分布：

| rating | n |
|---|---:|
| Buy | 0 |
| Overweight | 6 |
| Hold | 5 |
| Underweight | 28 |
| Sell | 1 |

核心指标（partial 已剔除，n=34 为剔除 Hold 后的方向样本）：

| horizon | 相对方向正确率 | signal alpha | signal raw | 绝对方向正确率 | verdict |
|---|---:|---:|---:|---:|---|
| 5d | 58.8% [38.2, 79.4] | -0.08% [-1.7, +1.5] | +0.17% | 55.9% | insufficient_sample |
| 20d | 47.1% [29.4, 62.9] | -1.91% [-6.2, +2.6] | -1.60% | 47.1% | insufficient_sample |
| 60d | 50.0% [37.1, 62.9] | -2.76% [-6.5, +1.0] | -0.94% | 52.9% | insufficient_sample |

解释：

- 5d 相对方向 58.8% 看起来高于 50%，但置信区间很宽，signal alpha 约 0；
  不能据此说有 edge。
- 20/60d 方向接近 50%，signal alpha 为负：`stock alpha (directional)` 是
  +0.5% / +2.8%，说明这 8 只票整体跑赢沪深300，而模型 70% 给了 Underweight，
  看空方向在样本里是逆风的。
- 评级分布从旧 8 条的“全 Overweight”变成 70% Underweight，说明当前模型
  **评级分布不稳定/可能过空**，不是“稳定看空”。
- 27 条 Underweight 的 60d **unsigned stock alpha 是 +3.8%**：这些被看空的票
  平均跑赢沪深300，方向判断整体逆风；这也是整体 signal alpha 为负的来源。
  报告里的 per-rating `avg stock alpha` 是未按评级取符号的，Underweight/Sell
  的正值代表“看错了”。
- 只有 5 个日期簇，`insufficient_sample` 是正确结论；cluster bootstrap 需要更多
  日期，而不是同一日期堆更多票。

数据限制：

- 并发下 playwright qfq K 线多次超时，`qfq_daily` 回退到腾讯 qfq；收益计算仍用
  前复权，但部分分析 K 线可能来自兜底源。
- CLS / 东财全球新闻在并发下多次超时，news 报告可能含 `[数据缺失]`。
- 1 条 partial：`2026-08-24 300750`，tokens 476,916 超过 450k，risk 未完成；
  已从主统计剔除。

## 偏差来源诊断（2026-12-12）

40 条样本 70% Underweight，先排查“模型稳定看空”还是“数据上下文缺失”。

### 报告里的缺口（逐条统计）

| 缺口 | 比例 |
|---|---:|
| `market_report` 写“大盘数据缺失” | **40/40** |
| `fundamentals_report` 写 PE/估值缺失 | **39/40** |
| `news_report` 写结构化新闻“0 条” | **36/40** |
| `news_report` 提到超时 | **19/40** |
| `data_quality_summary` 为空 | **40/40** |

历史分析里 `get_market_context`、`get_fundamentals`、`get_profit_forecast`、
`get_stock_levels`、`get_industry_hotmap` 都只返回“当前快照已略去”的告警。
模型能看到个股绝对 K 线、已披露财报和部分网页新闻，但看不到：
沪深300 同期走势、历史 PE/PB、一致预期、行业热度、支撑压力快照。

### 一个直接例子

`600519 2026-08-24`：

```text
沪深300 60日: -6.72%
600519 60日: +0.51%
相对收益:   +7.24%
baseline 评级: Underweight
```

模型看到“股价低于 200SMA、MACD 走弱”，但不知道它跑赢沪深300 7.24pct。
评级是绝对视角，评估按相对 alpha 打分，这是结构性错配。

### A/B：加入相对基准后

新增 `get_benchmark_context(code, curr_date)` 后，对 8 条样本做 A/B
（4 个日期 × 600519/300750）：

| 日期 | 代码 | baseline | treatment | treatment partial | 变化 |
|---|---|---|---:|---:|---|
| 2025-08-26 | 600519 | Underweight | Hold | no | 变 |
| 2025-08-26 | 300750 | Underweight | Hold | no | 变 |
| 2026-03-02 | 600519 | Hold | Overweight | no | 变 |
| 2026-03-02 | 300750 | Underweight | Underweight | no | 不变 |
| 2026-05-29 | 600519 | Underweight | Underweight | no | 不变 |
| 2026-05-29 | 300750 | Underweight | Underweight | no | 不变 |
| 2026-08-24 | 300750 | Underweight | Underweight | no | 不变 |
| 2026-08-24 | 600519 | Underweight | Underweight | no | 不变 |

最终 8 条全部 complete，3/8 评级发生变化。treatment 的
`2026-03-02 600519` market_report 明确写：
“20日 +7.88%，相对 **+7.32%**，大幅跑赢；不宜因单日或5日下跌就给出卖出评级”，
最终评级从 Hold 变成 Overweight。`2026-08-24 300750` 早先那条
Overweight 是 tokens/risk 截断的 partial 结果；用 1800s/600k 补跑后
回到 Underweight，说明 partial run 不能当作有效对照。

A/B 的完整 8 条（2 条 Hold 不计入方向）只有 **6 个方向样本、4 个日期簇**，
5/20d 相对方向 66.7%/83.3%，60d 33.3%；signal alpha
+1.19%/+3.31%/-6.32%；仍然是 `insufficient_sample`，不能据此说工具带来了 edge。

结论：

- **相对基准缺失是已确认的偏差源**：3/8 评级发生变化，treatment 的
  market_report 明确写出“相对沪深300 +0.73%/+0.28%/-1.49%，
  个股下跌主要是跟随大盘，不宜单凭绝对跌幅给卖出”。
- 但工具不是万灵药：`2026-08-24 300750` 改成 Overweight 后，60d 前向
  stock alpha 是 **-28.2%**，这次改错了。它修正的是“绝对 vs 相对”的推理，
  不保证 alpha。
- **估值/一致预期缺失是第二偏差源**：39/40 报告写 PE/PB 缺失，模型只能用
  财报和回购价推算估值，容易过度惩罚。
- **新闻缺口是第三偏差源**：36/40 结构化新闻为 0，19/40 超时；漏掉正向催化。
- **3 分析师管线是结构性因素**：缺 policy/hot_money/lockup，A 股的正向政策/
  资金/解禁视角没有进入辩论。
- 输出预算/ContextBudget 不是主因：报告 2–3k 字符、证据 id 完整、context
  已从 6k 提升到 50–80k；评级变化由相对基准触发，不是截断触发。

### 历史 PE/PB 已实现

新增 `get_historical_valuation(code, curr_date)`：

- 用新浪财报的**实际公布/入库日期**判断“分析日已可见”的最新报告期；
- 用当日**未复权收盘价**计算 PE(TTM)/PB；
- TTM = 上年年报 + 本期累计 - 上年同期；TTM 不可用时降级到最近年报并明确标注；
- 附最近几期“期末未复权收盘”的 PE/PB，便于看估值分位；
- 未复权价只用于估值，收益/形态仍用 qfq。

实测 `600519`：

```text
2026-08-24: 最新可见 2026H1 | PE(TTM) 20.05 | PB 6.23 | TTM EPS 65.07
2025-08-26: 最新可见 2025H1 | PE(TTM) 20.67 | PB 7.46 | TTM EPS 71.67
```

注意：F10 季频接口按**法定披露截止日**过滤，2026H1（8/15 公布）要到 8/31
才可见，所以此前基于 F10 的 PE 会滞后一个季度；新浪按实际公布日期，能正确
在 8/24 看到 H1。

正在用同一 8 条样本做 **benchmark + valuation** 的 A/B，确认评级是否进一步
校准；结果出来后再决定是否扩到 12 个日期簇。

### A/B：benchmark + valuation

在同一 8 条样本上再加 `get_historical_valuation`（历史 PE/PB）：

| 日期 | 代码 | baseline | benchmark-only | +valuation |
|---|---|---|---:|---:|
| 2025-08-26 | 600519 | Underweight | Hold | **Underweight** |
| 2025-08-26 | 300750 | Underweight | Hold | **Underweight** |
| 2026-03-02 | 600519 | Hold | Overweight | **Underweight** |
| 2026-03-02 | 300750 | Underweight | Underweight | **Underweight** |
| 2026-05-29 | 600519 | Underweight | Underweight | **Underweight** |
| 2026-05-29 | 300750 | Underweight | Underweight | **Sell** |
| 2026-08-24 | 600519 | Underweight | Underweight | **Underweight** |
| 2026-08-24 | 300750 | Underweight | Underweight | Overweight（partial，648k tokens） |

7 条 complete：5/20/60d 相对方向 71.4%/57.1%/42.9%，signal alpha
-0.42%/-4.68%/-9.65%；仍是 `insufficient_sample`。

关键结论：

- 历史 PE/PB 没有消除 Underweight，反而把 benchmark-only 的 2 个 Hold、
  1 个 Overweight 拉回 Underweight，并把 `2026-05-29 300750` 降到 Sell。
- 这说明 70% Underweight **不只是“看不到大盘/估值”**。模型拿到 PE 20x、
  PB 6–8x、增速走弱、合同负债下降这些证据后，仍然选择看空。
- 相对基准修正的是“绝对 vs 相对”的推理；最终评级仍由**绝对估值/基本面**
  主导。评估按相对 alpha 打分，存在风格/期限错配。
- 旧 8 条全 Overweight 是前视污染；新 70% Underweight 更接近真实的谨慎观点，
  但评级分布仍不稳定（benchmark-only 会翻多，valuation 又翻空），校准不足。

### 行业画像 + 估值框架

不用手写“行业→PE”模板，直接复用现有 F10 行业分类：

- `get_industry_profile(code, curr_date)`：
  - 返回行业路径（如“食品饮料 -- 白酒Ⅱ -- 白酒Ⅲ”）、公司排名、同行代码/名称；
  - 历史模式只保留分类与同行身份，不返回当前 EPS/BPS/ROE；
  - 行业分类是当前 F10 口径，不是历史成分，只用于选估值原型。
- `set_valuation_framework`：
  - LLM 自己选 `business_archetype` / `primary_multiple` / `secondary_multiples` /
    `cycle_position` / `earnings_quality` / `peg_applicable` / `g_basis` / `peer_logic`；
  - 代码只校验逻辑：
    - PEG 只适用于 stable_growth/high_growth；
    - 银行/保险/周期/亏损公司不能用 PE/PEG 作主倍数；
    - 周期股用 PE/PEG 时必须给 PB/EV_EBITDA/正常化盈利；
    - PEG 必须给 g 来源，g > 25% 要解释；
    - 盈利质量 low、周期 trough/peak、缺少同行逻辑会给出警告。
  - 返回“估值框架备忘录”：自洽则 ✅，否则 ⚠️ 需要修正，要求模型先改框架再写报告。
- `get_industry_valuation(code, curr_date, max_peers=5)`：
  - 用 F10 同行代码，对每家算同一分析日的 PE(TTM)/PB；
  - 输出行业 median、目标溢价/折价、目标分位；
  - 按 `(code, date, max_peers)` 缓存；
  - 行业分类/同行列表是当前 F10 口径，不是历史成分，标注为近似历史分位。

实测 `600519 2026-08-24, max_peers=3`（约 63s，未命中缓存）：

```text
目标: PE(TTM) 20.05 | PB 6.50
同行: 600809 PE 13.02/PB 3.17 | 000596 PE 16.95/PB 1.83 | 000568 PE 12.65/PB 2.44
行业 median: PE 13.02 | PB 2.44
目标 vs median: PE +54.06% | PB +166.47%
目标分位: PE 100% | PB 100%
```

注意：同行最新报告期可能不同（例如 Q1 vs H1），表里已逐家标注；这个分位
是当前 F10 行业成分的近似值，不能当成严格 point-in-time 行业分位。

实测 `601318 2026-08-24, max_peers=4`：

```text
目标: PE(TTM) 6.08 | PB 0.77
同行: 新华 PE 5.03/PB 1.50 | 太保 PE 5.55/PB 0.88 |
      国寿 PE 7.43/PB 1.79 | 人保 PE 7.35/PB 0.97
行业 median: PE 6.45 | PB 1.24
目标 vs median: PE -5.73% | PB -38.16%
目标分位: PE 60% | PB 20%
```

保险同行的 playwright 未复权 K 线在并发下可能超时；已加腾讯 `bfq` 兜底，
否则会出现“4 家同行全 N/A”的假缺失。

这样行业判断交给模型，代码只挡“银行用 PEG”“周期股用当期 PE”这类逻辑错误。

4 条 smoke（600519 消费 / 601318 保险 × 2 个日期）已跑完：

```text
4/4 complete，无 partial
5/20/60d 相对方向 50.0%/50.0%/50.0%
signal alpha +0.32%/+1.10%/-2.52%
```

4 条都实际调用了 `get_industry_profile`、`set_valuation_framework`、
`get_historical_valuation`。框架备忘录符合预期：

- 600519：`stable_growth`，主倍数 PE，股息率/PB 辅助；
  - 2026-03-02：PEG 适用，g=8%（保守，低于历史 CAGR）；
  - 2026-08-24：因营收/净利转负，PEG 不适用，明确写“增速接近 0 且可能负增长”。
- 601318：`insurer`，主倍数 P/EV 或 PB，PE 仅辅助，PEG 不适用；
  - 质量标记含 `one_off`、`cyclical`、`cfo_np_low`；
  - 同行取新华/太保/国寿/人保，明确“PE 受投资收益扰动，不适合主倍数”。

评级仍然是 4/4 Underweight。这说明：

- 框架校验解决的是“行业用错倍数/机械 PEG”的问题，不保证评级翻多；
- 当前 Underweight 是模型在拿到行业、估值、相对强弱后的**基本面判断**，
  不是单纯的模板错误；
- 但报告现在能审计“为什么用这个倍数”，比之前黑箱式 PE/PEG 更可校准。

### Smoke2：行业分位让评级分化（2026-08-24）

600519 / 601318 各 1 条，2 workers，均 complete：

| 代码 | 行业 median | 目标 vs median | 目标分位 | 评级 |
|---|---|---|---:|---:|
| 600519 | PE 14.10 / PB 2.17（5/5 同行） | PE +42.21% / PB +199.80% | PE 83% / PB 100% | **Underweight** |
| 601318 | PE 6.45 / PB 1.24（4/4 同行） | PE -5.73% / PB -38.16% | PE 60% / PB 20% | **Overweight** |

5/20/60d signal alpha +1.03%/+2.03%/-5.08%，n=2，insufficient_sample。

这是同一日期第一次出现方向分化：

- 深 PB 折价的保险 → Overweight；
- PE/PB 双双高溢价的消费 → Underweight。

不是 edge 证明，但说明“行业画像 → 框架备忘录 → 同日行业分位”这条链能把
之前“PE/PEG 一刀切”拆开。

### 双观点 smoke（2026-08-24）

`600519` / `601318` 各 1 条，2 workers，2/2 complete，`views=dual`：

| 代码 | 仓位评级 | 绝对观点 | 相对 20d | 相对 60d | Conflict |
|---|---|---|---:|---:|---|
| 601318 | Overweight | Overweight | Outperform | Outperform | No |
| 600519 | Underweight | Underweight | Outperform | Neutral | **Yes** |

`600519` 的 PM 明确写了：

```text
绝对：Q2 营收 -5.23%、归母 -6.91%，PE 20.05x，行业 PE 中位 14.10、
      PB 中位 2.17，PE/PB 溢价 +42%/+200%
相对：5/20/60 日超额 +4.65/+4.14/+7.24pct，相对强势
Position：Trim 1/3，保留 0.5–0.6x 底仓
```

这是第一次在同一天同时出现：

- 绝对看空 + 相对跑赢 → 仓位 Trim，不追空；
- 绝对看多 + 相对跑赢 → 仓位 Add。

评估已按视图拆分：

```text
Relative 20d: direction 50.0%, alpha -1.4%, n=2
Relative 60d: direction 100.0%, alpha +14.9%, n=1
Absolute 60d: direction 50.0%, raw -5.1%, n=2
5d relative: N/A（按设计不评）
View modes: dual=2
```

`600519` 的 `Conflict=Yes` 已正确解析；rescore 后 PM flagged conflict=1，
sign conflict rate=50%。这说明“绝对/相对冲突”不再被单评级吞掉。

剩余质量问题（已修）：`600519` 的 `Absolute Thesis` / `Relative Thesis` 字段为空，
模型把论证都写进了 `Investment Thesis`。`PortfolioDecision` 已把两个字段改为必填
（`min_length` + validator），PM prompt 也明确“不能为空、不能只写在 Investment Thesis”。
复跑同日期同代码，2/2 complete、`views=dual`，两个字段都非空：

| 代码 | 绝对观点 | 相对 20d | 相对 60d | 仓位评级 | Conflict |
|---|---|---:|---:|---|---|
| 601318 | Hold | Neutral | Outperform | Underweight | **Yes** |
| 600519 | Underweight | Outperform | Neutral | Underweight | **Yes** |

```text
Relative 20d: direction 0.0%, alpha -3.5%, n=1（Neutral 不计入方向）
Relative 60d: direction 100.0%, alpha +14.9%, n=1
Absolute 60d: direction 0.0%, raw -11.9%, n=1
PM flagged conflict=2，可用方向冲突=1（absolute=Hold 的那条不进分子）
```

⚠️ **同一输入不可复现**：601318 在两次 smoke 里从 Overweight/Add 翻成
Underweight/Trim，绝对观点从 Overweight 落到 Hold；模型、日期、数据管道一致，
reasoning-effort 都是 low。拆开双观点后冲突解释是自洽的（“绝对不贵但不值得追，
相对 60d 有 13pct alpha，所以减战术仓留核心仓”），但**仓位评级在低推理预算下不稳定**。
后续 A/B 每条至少重复 2–3 次，或提高 reasoning effort，再谈 edge。

### 双 horizon 仓位评级（Phase 2）

`PortfolioDecision` 现在同时输出两套仓位观点：

```text
position_rating_20d / position_action_20d / position_size_20d   # 战术
position_rating_60d / position_action_60d / position_size_60d   # 中期
rating / position_action                                        # 60d 兼容别名
```

- 20d 只用 20d 收益评估，60d 只用 60d 收益评估；
- 5d 只报 raw/alpha，不报方向正确率（没有 5d 仓位评级）；
- 报告同时给两个 verdict，**不按结果选一个 primary**；
- 旧记录没有 `Position Rating (20d/60d)` → `position_horizons=legacy`，
  继续走旧单评级表；
- `decision_char_limit` 提到 4000，避免双 horizon + 双 thesis 被截断。

记忆/绩效已接双 horizon：

- Markdown 日志写 `20d:` / `60d:` 两条 pending，各自结算；
- 结构化记忆按 horizon 记录 outcome，20d 先到先结算，60d 到期后结算；
- `tradingagents performance` 新增 `by_horizon` 分组；
- 旧记录没有 horizon → `legacy`，继续按旧单评级统计，不硬拆。

首条双 horizon smoke（2026-08-24，600519 / 601318，2/2 complete）：

| 代码 | 20d 战术 | 60d 中期 | 旧 rating | Conflict | 决策字符 |
|---|---|---|---|---:|---:|
| 601318 | Hold | Overweight | Overweight | Yes | 3,705 |
| 600519 | Underweight | Underweight | Underweight | Yes | 3,272 |

- `position_horizons=dual` 2/2；
- 601318 首次出现“20d 不追、60d 加仓”的显式分化；
- 两条都低于 `decision_char_limit=4000`；
- 评估：20d tactical n=1（601318 Hold 不计方向）raw +4.0%；
  60d medium n=2 raw -5.1%、direction 50.0%；
- 本批 Research Manager 有一次 structured-output 返回 `None`，已按设计回退
  自由文本；不影响最终决策，但属于 provider 稳定性问题，需在重复 run 中观察。

## 下一步

- **双观点评级 Phase 1 已落地**：`rating` 仍是仓位评级，新增
  `absolute_rating`（5 档）和 `relative_rating_20d/60d`（3 档）。
  评估用相对评级算 alpha、绝对评级算 raw；5d 不评相对，60d 为主、20d 辅助。
  两条 smoke 均 `views=dual`，thesis 必填后不再出现空段。
- **评级可复现性**：同日期同代码在 low reasoning 下会翻转
  （601318 Overweight→Underweight）。下一批 A/B 先固定重复次数，
  不要用单次评级判断 edge。
- **7 分析师对照**：benchmark-only 会把评级翻多，valuation 又翻空，
  说明当前 3 分析师对“绝对估值/基本面”与“相对强弱”的权重没有稳定口径。
  不要再直接扩日期簇，否则只是重复同一个权重问题。
- 校准评级分布：当前 70% Underweight，而样本内股票整体跑赢沪深300；
  检查 PEG/PE 阈值是否被过度使用，以及 policy/hot_money/lockup 是否提供了
  被 3 分析师漏掉的正向证据。
- 把 5d 的 58.8% 方向单独拿出来做样本外验证；在 alpha 约 0 的情况下，
  方向正确率不能单独作为 edge 证据。
- 对数据失败做分层：把“news 超时/缺数据”的 run 与干净 run 分开统计，
  确认负 alpha 不是数据缺失造成的。
- 如果多个 regime 仍是负/零 edge，定位为研究工作台；如果有候选 edge，
  再投入结构化记忆、置信度校准和组合层。
