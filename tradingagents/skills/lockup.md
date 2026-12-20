---
name: lockup
description: A-share lockup expiry and shareholder-reduction checklist
allowed-tools: [get_company_events, get_news, get_company_announcements, get_lockup_expiry, get_stock_basic, get_stock_holder, get_stock_equity_history, get_historical_valuation, get_stock_dividend, get_income_statement]
---

- 区分解禁、减持、质押和回购，四者对供需的影响不同。
- 关注解禁比例、解禁市值、股东类型和减持计划，不只看解禁日期。
- 历史分析只使用分析日之前已经公告的解禁/减持信息。
- 解禁、减持预披露、质押等优先用 `get_company_announcements` 查巨潮官方公告；默认 auto 自动提取前 3 条 PDF 正文，可传 keyword/focus_keyword/full_text_limit；无公告不能等同于没有减持计划，正文状态 scanned/download_failed/parser_unavailable 时标 `[数据缺失: 公告正文未抽取]`，不能仅凭标题反推数量。
- 股本/流通股/限售股只能引用 `get_stock_basic` / `get_stock_equity_history`，不得用股东持股比例或占流通比反推。
- 股价必须使用 `get_historical_valuation` 给出的分析日未复权收盘价，不得用大宗交易价或其他日期价格冒充分析日现价。
- 持股低于 5% 的股东不得套用 5% 以上大股东的预披露及 1% 集中竞价减持上限表述。
- 未来股权激励等解禁没有公告时只能写“待公告/待确认”，并按“公告已确认事实”与“按历史节奏推算”分栏，不把推算当确定事件。
- 分红/净利润约束用 `get_stock_dividend` 与 `get_income_statement` 核对；引用证据时保留 `[eN]`，并注明公告日期。
