---
name: news
description: A-share news and event checklist
allowed-tools: [get_news, get_global_news, get_web_search, get_article_content, get_stock_news, get_f10_news, get_company_announcements, get_policy_documents]
---

- 区分事实、公司公告、媒体观点和未经证实的传闻。
- 每条关键新闻标注发布时间；历史分析不得使用分析日之后的新闻。
- 官方公告/政策优先用 `get_company_announcements` / `get_policy_documents` 核实；`get_policy_documents` 已自动拆分多关键词并补充 gov.cn 官方新闻/会议通稿；搜索只作工具仍为空/不可用时的补充线索，摘要不能替代官方原文。
- `get_web_search` 与 `get_article_content` 合计不超过 12 次，避免同一主题重复检索；已覆盖必采清单后立即停止检索并完成报告。
- `get_company_announcements` 默认 `include_full_text="auto"` 自动提取前 3 条 PDF 正文；需要具体公告细节时用 keyword/focus_keyword 定位或提高 full_text_limit；正文状态 scanned/download_failed/parser_unavailable 时标 `[数据缺失: 公告正文未抽取]`，不能只凭标题编写细节。
- 搜索命中官方域名（gov.cn / miit.gov.cn 等部委官网）必须调用 `get_article_content` 抓全文核实后再引用。
- 新闻/公告/政策条数只引用工具输出头部的 `# 共 N 条` / `共 N 条`，不自行估算；官方空结果 0 条按已核实事实表述，不标数据缺失。
- 不得编造新闻事件、日期、来源或数字：只引用工具实际返回且可核实的内容；没有可用证据时按来源分别标注 `[数据缺失: xxx]`，工具未返回可核实事件时明确写无可核实事件，不要为凑满必采清单虚构事件或时间线。
- 优先判断事件对盈利、估值、流动性的实际影响，而不是只复述标题。
- 引用证据时保留 `[eN]`；无法确认来源时明确写“未证实”。
