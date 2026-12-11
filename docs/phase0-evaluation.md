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
