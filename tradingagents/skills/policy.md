---
name: policy
description: A-share policy analysis checklist
allowed-tools: [get_news, get_global_news, get_web_search, get_article_content, get_company_announcements, get_policy_documents]
---

- 区分政策方向、政策力度和落地时间，不要把“表态”当成“已落地”。
- 判断政策影响的产业链位置：直接受益、间接受益、成本上升或不受影响。
- 历史分析只使用分析日之前已经公布的政策和新闻。
- 官方政策/公告优先使用 `get_policy_documents` / `get_company_announcements`；`get_policy_documents` 已内置多关键词自动拆词重查和 gov.cn 官方新闻/会议通稿补充，无需手动拆词；搜索只作工具仍空/不可用时的补充线索，不把搜索摘要当作官方原文。
- `get_company_announcements` 默认 `include_full_text="auto"`，会提取前 3 条公告 PDF 正文；需要公告中的具体金额/比例/问答时引用正文，若状态为 scanned/download_failed/parser_unavailable 标 `[数据缺失: 公告正文未抽取]`，不得只凭标题推断。
- 政策文件库不收录会议通稿/新华社稿；搜索命中 gov.cn 或部委官网原文链接后必须调用 `get_article_content` 核实全文再引用。
- 区分“官方源可达但无结果（primary_empty，0 条为已核实事实，不扣缺失）”和“官方源不可用（primary_unavailable，标 `[数据缺失: 官方源不可用]`）”，不能写成“不存在相关政策”。
- 报告中的政策/公告条数只引用工具输出头部的 `# 共 N 条` / `共 N 条`，不自行估算。
- 引用证据时保留 `[eN]`，并标注政策/公告发布日期。
