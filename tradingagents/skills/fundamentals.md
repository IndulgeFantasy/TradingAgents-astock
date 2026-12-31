---
name: fundamentals
description: A-share fundamental analysis checklist
allowed-tools: [get_fundamentals, get_balance_sheet, get_cashflow, get_income_statement, get_profit_forecast, get_industry_comparison, get_financial_quarterly, get_f10_metrics, get_historical_valuation, get_stock_homepage, get_stock_industry_peers, get_industry_profile, get_industry_valuation, set_valuation_framework, get_company_events, get_stock_holder, get_stock_dividend, verify_stock_valuation]
---

- 估值前先 `get_industry_profile(code, curr_date)`，按行业路径选业务原型；不要因为行业名就直接套固定 PE/PEG。
- 需要行业分位时调用 `get_industry_valuation(code, curr_date, max_peers=5)`；它给的是当前 F10 行业成分的近似分位，数据不足时不要硬报分位。
- F10 专项指标不在固定三表里时用 `get_f10_metrics(code, curr_date, query=..., page=...)` 动态查。`page` 只选页面入口：`finance`（财务/保险 EV/NBV）、`operate`（经营分析/主营构成）、`worth`（盈利预测/研报评级，结构化预测优先用 `get_profit_forecast`；`query="目标价"` 会从研报摘要提取原文目标价并按实际报告日期截断）、`holder`（股东研究，优先 `get_stock_holder`）、`company`（公司资料）、`event`（公司大事）、`position`（主力持仓）、`news`（资讯）、`concept`（概念题材），或 `all` 跨页搜索。留空 query 列出该页所有 tab/指标名。不要因为 `get_financial_quarterly` 没返回就断言数据不存在。
- 调 `set_valuation_framework(...)` 写清原型/主倍数/PEG 适用性/g 口径/同行逻辑；出现“需要修正”先改框架再取数。
- PEG 只在稳定正增长、非周期、非一次性时使用；g 取 3 年 CAGR/一致预期/可持续增长中保守值，并注明来源。
- 银行/保险/周期/亏损公司不要用 PE/PEG 作主倍数；银行看 PB/ROE，保险看 P/EV/PB，周期看 PB/EV-EBITDA/正常化盈利。保险用 P/EV 前必须先用 `get_f10_metrics(code, curr_date, query="内含价值|EV")` 确认分析日可见 EV，并在 `set_valuation_framework(..., ev_available=true, ev_period="YYYY-MM-DD")` 里注明；EV 不可用时改 PB/ROE，不要用未来披露的 EV。
- 历史日期下 `get_fundamentals` 与 `get_historical_valuation(code, curr_date)` 共用同一估值引擎：按分析日当时已知的未复权收盘价、总股本和已披露财报重算收盘价/总市值/PB（MRQ）/PE（TTM）/PE（静）。`[数据缺失: ...]` 才表示缺数据；亏损、净利为零或普通股权益为负写「不适用」。不要用当前快照替代，也不要把单季 EPS 年化冒充 TTM。
- 先看现金流和 ROE 的质量，再看 PE/PB 等估值倍数。
- 区分同比、环比和单季度数据；报告期与公告日不一致时说明口径。
- 对异常高增长、异常低估值先排查一次性损益、会计变更和基数效应。
- 引用证据时保留 `[eN]`，并注明报告期和数据来源。
