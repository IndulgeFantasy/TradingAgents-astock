# Phase 0：信号评估首评（2026-12-10）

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

## 结果

| horizon | direction accuracy | signal alpha (signed) | stock alpha | always-long baseline |
|---|---:|---:|---:|---:|
| 5d | 31.3% [19.7, 41.7] | **-2.0%** [-3.5, -0.7] | +1.8% | 60.5% |
| 20d | 19.4% [11.6, 26.9] | **-4.0%** [-5.4, -2.5] | +3.5% | 77.9% |
| 60d | 27.0% [17.5, 37.5] | **-7.6%** [-10.5, -4.9] | +7.6% | 72.8% |

置信区间按**日期**做 cluster bootstrap（34 / 34 / 31 个日期簇），
不是把同一天的多个决策当成独立样本。

verdict：三个 horizon 均为 `negative_edge`。

## 怎么读

- `signal alpha` 按评级方向取符号：Sell 的股票跑赢基准记为**负**。
  因此“股票涨了”不等于“Sell 对了”。
- `stock alpha` 是未取符号的股票超额收益，用来看评级分组本身的表现。
- 这批报告明显偏空（Underweight + Sell = 58/86），而样本期市场上涨：
  always-long 在 20 日的命中率是 77.9%。跟随这批评级的方向性 alpha 为负。
- 评级单调性为 false；Buy 样本只有 2 条，Overweight 7 条，分组结论不可靠。

## 限制

1. **旧版本输出**：这些报告是历史运行产生的，不一定等于当前 HEAD 的提示词/模型/
   数据层；它评估的是“已保存的判断”，不是“现在这套代码”。
2. **单一 regime**：2026-07..09 是单边上涨样本；负 alpha 可能部分是“熊市偏见
   遇到牛市”，不能直接外推到震荡/下跌市。
3. **重叠窗口**：同一股票在相近日期多次决策，5/20/60 日收益高度重叠；
   cluster bootstrap 已缓解，但有效样本仍小于 86。
4. **非可交易回测**：没有成本、滑点、仓位、T+1、涨跌停执行约束；
   `signal alpha` 是研究信号，不是策略 PnL。
5. **幸存者偏差**：22 只都是当前可交易的股票；已退市/长期停牌的样本不在内。

## 复现

```bash
# 零 LLM：评分已保存报告
python scripts/evaluate_signals.py --from-logs --price-source sina \
  --eval-id phase0-saved-20261210-v3 --horizons 5,20,60 --bars 800

# 当前管线的精简评估（会调用模型，先 --plan 看成本）
python scripts/evaluate_signals.py --plan --start 2026-01-01 --end 2026-06-30 \
  --tickers 600519,300750,601318,600036,000858,002594,688981,600900 \
  --provider deepseek --quick-model deepseek-v4-flash \
  --deep-model deepseek-v4-flash --pricing 0.14,0.28 --max-runs 8
```

报告与逐条结果在 `~/.tradingagents/evals/<eval-id>/`：

```text
report.md
summary.json
results.jsonl
prices/<ticker>.json
```

## 下一步

- 用当前 HEAD 跑一个新的日期网格（至少覆盖上涨/震荡/下跌三种 regime）。
- 把 `signal alpha` 与 always-long、20 日动量、以及“只做 Buy/Overweight”的
  长仓基线对比；当前 always-long 基线已经明显更强。
- 如果多个 regime 仍是负/零 edge，定位为研究工作台；如果有候选 edge，
  再投入结构化记忆、置信度校准和组合层。
