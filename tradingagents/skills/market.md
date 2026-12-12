---
name: market
description: A-share technical analysis checklist
allowed-tools: [get_stock_kline_full, get_indicators, get_market_context, get_benchmark_context, get_stock_levels, get_chip_distribution, get_industry_hotmap, analyze_pattern]
---

- 先调用 `get_benchmark_context(code, curr_date)` 获取沪深300同期走势和个股相对收益；结论要区分“个股绝对涨跌”和“相对沪深300强弱”。
- 先判断趋势方向，再看量价配合，最后用形态/指标做辅助确认。
- 关键支撑/压力位必须给出依据（前高、前低、成交密集区），不要只给数字。
- 指标之间冲突时明确说明冲突，不要强行拼成单边结论。
- 历史日期分析只使用该日及之前的 K 线；引用证据时保留 `[eN]`。
