# Phase 0：信号评估首评（2026-12-11）

> 这是一次 **point-in-time 信号评估**，不是可交易回测。没有交易成本、滑点、
> 仓位限制、T+1 执行细节和幸存者偏差修正；结论只说明“这些评级在本次样本里
> 有没有信息量”，不是收益承诺。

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

## 行情源：playwright_service 与 Sina 对照

首评最初因 playwright_service 未启动而使用 Sina 兜底。随后启动 Chrome CDP 与
`worktrade2` 服务，预热后重跑同一批 86 条决策：

- playwright_service 与 Sina 的逐条 outcomes、方向正确率、signal alpha/raw 完全一致；
- 结论不是 K 线源差异造成的。

注意：playwright_service 冷启动的第一次 K 线请求可能因页面未预热而失败，并把失败
缓存约 15 秒。`PlaywrightPriceSource` 现在会在首次失败后等待 16 秒重试一次，
避免 `auto` 过早回退到 Sina。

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
prices/<ticker>.json
```

## 下一步

- 用当前 HEAD 跑一个新的日期网格（至少覆盖上涨/震荡/下跌三种 regime）。
- 同时看绝对与相对 verdict；如果绝对正、相对负，说明 beta/风格暴露错了，
  不是选股完全无效。
- 如果多个 regime 仍是负/零 edge，定位为研究工作台；如果有候选 edge，
  再投入结构化记忆、置信度校准和组合层。
