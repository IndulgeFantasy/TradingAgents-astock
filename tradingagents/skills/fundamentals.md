---
name: fundamentals
description: A-share fundamental analysis checklist
allowed-tools: [get_fundamentals, get_balance_sheet, get_cashflow, get_income_statement, get_profit_forecast, get_industry_comparison, get_financial_quarterly, get_historical_valuation, get_stock_homepage, get_stock_industry_peers, get_company_events, get_stock_holder, get_stock_dividend, verify_stock_valuation]
---

- 历史日期下 `get_fundamentals` 的 PE/PB 会被略去；先调用 `get_historical_valuation(code, curr_date)` 拿基于已披露财报和当日未复权收盘价的 PE(TTM)/PB，再做估值判断。
- 先看现金流和 ROE 的质量，再看 PE/PB 等估值倍数。
- 区分同比、环比和单季度数据；报告期与公告日不一致时说明口径。
- 对异常高增长、异常低估值先排查一次性损益、会计变更和基数效应。
- 引用证据时保留 `[eN]`，并注明报告期和数据来源。
