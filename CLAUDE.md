# TradingAgents-Astock

## 项目概述
基于 [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents)（65K Stars）的 A 股深度特化 fork。多 Agent 投研框架，7 个 Analyst 角色通过 Bull/Bear 辩论 + 三方风险辩论生成投资报告。

- **仓库**: https://github.com/simonlin1212/TradingAgents-astock
- **协议**: Apache 2.0
- **Python**: >=3.12
- **当前版本**: 0.5.33（2027-01-02）
  ⚠️ 改版本号时**三处要一起改**：`pyproject.toml` / `CHANGELOG.md` / 这一行。漏了这行会让后续 agent 和发版流程读到旧版本（`tests/test_version_consistency.py` 会拦）。

## 架构

### 数据层（v0.2.5 全部直连 HTTP，零第三方数据库依赖）
| 来源 | 协议 | 数据 |
|------|------|------|
| mootdx | TCP 7709 | OHLCV K线、财务快照、F10 文本 |
| 腾讯财经 | HTTP (qt.gtimg.cn) | PE/PB/市值/换手率 |
| 东方财富 datacenter | HTTP (datacenter-web) | 龙虎榜、限售解禁、板块行情 |
| 东方财富 push2/push2his | HTTP (push2.eastmoney) | 实时行情、个股信息、板块列表、资金流(分钟+日级)、筹码分布(CYQ) |
| 东方财富 push2ex | HTTP (push2ex.eastmoney) | 涨停池/连板梯队 |
| 东方财富 np-weblist | HTTP | 滚动新闻 |
| 新浪财经 | HTTP (money.finance.sina) | K线历史、财报三表 |
| 同花顺 10jqka | HTTP/playwright | EPS 一致预期、热股题材、F10 股本/股东/财务 |
| 问财 (iwencai) | playwright | 概念归属、资金流时序、支撑位/压力位 |
| 财联社 cls.cn | HTTP | 全球财经快讯 |
| 百度股市通 | HTTP (gushitong.baidu) | 概念板块归属（资金流已迁移至东财push2） |

### playwright_service 数据服务（独立 HTTP 服务，worktrade2 环境）
- 独立 conda 环境运行，通过 Chrome CDP 抓取同花顺F10/问财/东财页面
- 主程序通过 `PlaywrightClient` HTTP 调用，不直接依赖 playwright 库
- 熔断器保护（5次连续失败后熔断60秒，`threading.Lock` 线程安全）
- 16 个 API 端点：股本结构/首页综合/股东研究/股本历史/行业对标/大盘概览/主力持仓/增强K线/季频财务/概念归属/支撑压力/问财全数据/EPS预测/资金流/涨停池/筹码分布

### 技术分析能力
- **市场状态基线**（v0.5.33+）：`compute/market_regime.py` 纯计算趋势/风险偏好/波动率/流动性/广度/风格；`dataflows/market_regime.py` 按分析日截断取指数日线并复用同日 PIT `market_overview` extras（广度/成交额等），`agents/market_regime.py` 作为图起点 `Market Regime` 节点写入 `state["market_regime"]` 注入 7 个分析师、多空、RM/Trader/风控/PM。缺失字段一律显式 `None` + `[数据缺失]`，不得用当前值补历史；当前日结果保存到 PIT namespace `market_regime`，历史日期只复用同日快照或由指数日K重建。
- **K线形态识别**（`analysis_tools.py`）：12种形态（十字星/锤子线/吞没/早晨之星/双底/放量突破/箱体震荡等），纯函数零依赖
- **筹码分布**（`a_stock.py`）：Python CYQ算法（150价格桶+换手率衰减+三角形分布），计算获利比例/平均成本/90%/70%集中度
- **涨停池连板梯队**（`a_stock.py`）：东财push2ex直连，连板数/封板资金/炸板次数/所属行业
- **精确十进制计算**（`financial_rigor.py`）：Decimal精确PE/PB/ROE验算、市值验算、多源交叉验证、Benford造假检测、三情景估值

### Agent 角色（7 个）
原版 4 个（市场/情绪/新闻/基本面）+ A 股特化 3 个（政策分析师/游资追踪/解禁监控）

### 质量门禁
- **Quality Gate 节点**（`quality_gate.py`）：分析师产出后、辩论前的强制关卡。Layer 1 硬检查（空报告/长度/失败标记/数据缺失，A-F评级），Layer 2 LLM 复审（数据时效/缺失项/可信度）
- **分析师结构化小结**（v0.5.33+）：7 个分析师报告末尾按提示词附加 `<!-- analyst_summary -->` JSON（stance_20d/60d、view、confidence、key_evidence_ids、key_risks、invalidation_conditions），由 `agents/utils/analyst_summary.py` 解析；只对真实证据 ID 审计（未知 ID 降级并在硬检查备注），PM 报告摘要与下游 quality_context 会带一行结构化小结。旧报告/缺块不扣分。
- **决策 schema 扩展**（v0.5.33+）：`ResearchPlan` 可选 `absolute_rating`/`relative_rating_20d`/`relative_rating_60d`/`thesis`；`TraderProposal` 可选 `horizon_20d_action`/`horizon_60d_action`（legacy `action` 镜像 60d）；`PortfolioDecision` 可选 `confidence_score`、`prob_up_20d/60d`、`scenario_*_prob`、`expected_return_20d/60d_pct`、`invalidation_conditions`。概率字段接受 0-1 或百分数并收敛，`model_validator` 自动检测绝对/相对或 20d/60d 分歧并补 `conflict_note`。
- **决策质量硬约束**（`agents/utils/decision_guard.py`）：PM 输出后解析质量门控硬检查等级；market/fundamentals/news 关键报告为 D/F 时极端评级降一档、Action Exit/Avoid→Trim、数值置信度≤0.30、定性置信度 low 并写系统说明；C 时保留评级但置信度≤0.50。free-text 回退路径追加同一系统提示。
- **结构化输出校验**（`schemas.py`）：Pydantic BaseModel + Enum 强制 5 档评级（Buy/Overweight/Hold/Underweight/Sell）
- **确定性评级解析**（`rating.py`）：零 LLM 调用的启发式解析，集中定义避免漂移

### 关键路径
- `tradingagents/contracts/limits.py` - 工程边界单一来源（上下文估算/证据长度/限流/递归/LLM 超时）
- `tradingagents/contracts/tools.py` - `Provenance` / `ToolResult`（content_and_artifact）
- `tradingagents/compute/` - 纯计算（K线形态 / Decimal 验算 / CYQ），不依赖 agents/dataflows
- `tradingagents/evaluation/` + `scripts/evaluate_signals.py` - Phase 0 信号评估
- `tradingagents/config/paths.py` - `Paths` / `resolve_paths()`，所有应用文件一次解析
- `tradingagents/dataflows/a_stock.py` - A 股数据 vendor，所有数据获取入口（含 `_em_get` 线程安全限流）
- `tradingagents/dataflows/historical_valuation.py` - 历史估值单一引擎（未复权收盘/股本/已公布财报 → 收盘价、总市值、PB、PE）
- `tradingagents/dataflows/interface.py` - VENDOR_METHODS 路由表（19个方法）
- `tradingagents/dataflows/errors.py` - `DataError` / `ErrorKind` / `classify_error()`
- `tradingagents/dataflows/utils.py` - `safe_ticker_component` 路径安全校验 + 中文 ticker 自动解析
- `tradingagents/dataflows/field_parsers/` - K线/财报三表/资金流/龙虎榜/解禁字段级解析
- `tradingagents/utils/prompt_safety.py` - 外部文本“数据非指令”边界与注入扫描
- `tradingagents/tool_catalog.py` - 7 个分析师工具名/标签单一事实源
- `tradingagents/dataflows/playwright_vendor.py` - data 层 playwright vendor 实现
- `tradingagents/services/missing_retry.py` - 重试工具解析（service 层，避免 dataflows→agents）
- `tradingagents/utils/stats_handler.py` - CLI/Web 共享 LLM 统计回调
- `tradingagents/observability.py` - 运行级 token/成本/延迟指标与预算 registry
- `tradingagents/agents/utils/agent_utils.py` - 工具聚合导入
- `tradingagents/agents/utils/prompt_library.py` - 分析师提示词/技能 Markdown 加载
- `tradingagents/prompts/analysts/` - 7 个分析师内置提示词（改提示词不用改 Python）
- `tradingagents/skills/` - 7 个分析师 Markdown 检查清单覆盖层
- `tradingagents/agents/utils/analysis_tools.py` - K线形态识别 @tool
- `tradingagents/agents/utils/financial_rigor.py` - 精确十进制计算 @tool
- `tradingagents/agents/utils/playwright_tools.py` - playwright_service 工具入口
- `tradingagents/agents/quality_gate.py` - 质量门禁节点
- `tradingagents/agents/` - 7 个 Analyst + Bull/Bear 辩论逻辑
- `tradingagents/graph/trading_graph.py` - 图编排 + ToolNode 注册
- `tradingagents/graph/propagation.py` - 初始 state 创建
- `tradingagents/web_worker.py` - Web 分析子进程入口（状态文件 + 事件 + 父进程 watchdog）
- `web/runner.py` - 启动/监控/终止分析子进程，刷新后重新挂接
- `web/runs.py` - 运行状态文件、PID 检查、进程树终止、终态事件
- `web/position_views.py` - 20日/60日仓位视图解析与摘要（Web/PDF/Markdown 共用）
- `web/progress.py` - `ProgressTracker`（含 worker 状态快照合并）
- `web/` - Streamlit Web UI
- `cli/` - CLI 入口

### 中文股票名解析链路
用户/LLM 输入 -> `safe_ticker_component` 检测中文 -> `resolve_ticker()` -> `_build_name_code_map()`（mootdx 全市场映射，缓存）-> 返回 6 位代码

### 后验反思闭环
`_fetch_returns()` 走 playwright_service 的 K 线通道（东财页面），以沪深300为交易日历：
入场=**分析日之后**第一个个股也交易的基准交易日**开盘价**（下一交易日/首个共同交易日开盘），退出=其后 `holding_days` 个基准交易日**收盘价**（`next_common_open_to_close`，v0.5.33 起）；`evaluation/outcomes.py` 与 `graph/returns.py` 口径一致，旧“分析日收盘入场”结果不可直接对比。
停牌按窗口内最后收盘标记，窗口按个股最后收盘裁剪；分析日与首个共同交易日相隔超过 15 天
视为暂无数据、下次运行重试；缺入场 open 不拿 close 兜底（返回缺失/重试）。
⚠️ **不要按个股/基准各自 K 线行号偏移**——停牌会让两边窗口错位，alpha 不可比。

### 信号评估（Phase 0，v0.5.23）
`tradingagents/evaluation/` + `scripts/evaluate_signals.py`：
- `--from-logs` 零 LLM 评分已保存的 `full_states_log_*.json`；`--plan` 只打印网格/
  成本；`--run` 跑精简管线（默认 market/fundamentals/news，1 轮辩论、1 轮风控）。
- 前向收益用沪深300交易日历，支持 5/20/60 sessions；**入场=分析日之后首个共同交易日开盘，退出=持有 N 个基准交易日收盘**（v0.5.33 起；20d momentum 基线在分析日收盘计算，避免跨入入场日）；停牌/数据不足/缺 open 标记为 None，**不填 0**；`signal alpha` / `signal raw` 都按评级方向取符号（Sell 的股票跑赢/上涨记为负）。
- 统计：按**日期**做 cluster bootstrap；always-long / 20d momentum 基线；
  同时输出相对（alpha）与绝对（raw）两个 verdict；`negative_edge` 表示对应口径的
  收益置信区间显著低于 0。v0.5.33 起新增：Brier/ECE 概率校准（`prob_up_20d/60d`）、置信度分层（`confidence_score`）、预期收益偏差、成本敏感性（0/10/20/50 bps）、日期级组合代理（非回测，含最大回撤/胜率）、regime/波动率切片、分析师结构化 stance 归因；记录带 `schema_version` / `prompt_version` / `price_convention` / `regime` / `quality_grades` / `analyst_summaries`，`--oos-start` 可标记 in-sample/OOS 并分别汇总；`entry_locked`/`entry_gap_pct` 标记一字板/跳空开盘。旧的 Phase 0 数字基于旧收盘入场口径，不能与新口径直接比较。
- 价格源 `auto` 先 playwright_service，失败回退 Sina HTTP（指数用 `sh` 前缀）；
  playwright 冷启动首次请求可能失败并缓存约 15s，`PlaywrightPriceSource` 会重试一次
  （16s）；`--refresh-prices` 强制刷新。
- 评估默认禁用 mootdx（`TRADINGAGENTS_DISABLE_MOOTDX=1`），否则首轮要探测 14 台
  TCP 7709 服务器；V4 系列全局默认 `max_tokens=32768`（V4.1 支持 384k 输出；
  非 V4 模型仍用各自 provider/capability 默认，不强行套 32k）；
  默认启用工具结果缓存（`TRADINGAGENTS_TOOL_CACHE_DIR`），只用于 point-in-time 评估。
- 成本：`--max-runs`（默认 8）、`--token-budget`（默认 **700000**；新结构化小结/市场状态/校准字段实测 51.7-59.6 万 tokens/run，450000 会让全部 run 标 PARTIAL）、`--cost-budget`、`--max-total-cost`（需 `--pricing`）。
⚠️ 实测单 run 564s，其中 9 次 LLM 调用平均 58.7s（合计约 528s）——**当前瓶颈是
LLM 延迟，不是数据源**。继续提速要减少调用次数/降低 reasoning effort，而不是再优化 K 线。
⚠️ 这是 point-in-time 信号评估，不是回测；没有交易成本/滑点/仓位/T+1。
首评（2026-12-11，86 条已保存报告，2026-07..09，沪深300 区间 -10.35%）：
5/20/60d 相对方向正确率 31.3%/19.4%/27.0%，signal alpha -2.0%/-4.0%/-7.6%；
绝对方向正确率 40.3%/26.9%/49.2%，signal raw -1.2%/-2.7%/+1.0%。
5/20d 绝对+相对均 `negative_edge`；60d 相对 `negative_edge`、绝对
`no_edge_detected`。playwright_service 与 Sina 逐条一致；旧版本报告、单一下跌
regime，不能外推。详见 `docs/phase0-evaluation.md`。

## 已知问题与注意事项

### 依赖冲突（v0.2.6 已缓解）
mootdx 钉死 `httpx>=0.25,<0.26`，与 langchain-google-genai 所需的 `httpx>=0.28.1` **结构性冲突**（该区间内每个 google-genai 版本都要 0.28.1，无解）。

**v0.3.1 起 `[google]` extra 已移除**（#87）：uv 构建覆盖所有 extra 的 universal lock，extra 存在就让**所有人**的 `uv sync` 失败。留空更糟（`pip install .[google]` 静默装空）。需要 Gemini 时显式装 `pip install --no-deps "langchain-google-genai>=4.0.0"` + `pip install "google-genai>=1.53.0" "httpx>=0.28.1"`；`google_client.py` 导入失败会打印这两条命令。⚠️ 新增依赖后务必跑 `uv lock --dry-run` 验证——**pip 能装通不代表 uv 能锁**。

### akshare 已移除（v0.2.5）
v0.2.5 起完全移除 akshare 依赖，所有数据通过直连 HTTP API 或 playwright_service 获取。

### 百度 PAE 资金流接口已下线（v0.2.7 已修复）
`fundsortlist` 和 `fundflow` 两个接口返回空（2026-05-19 确认）。v0.2.7 已替换为东财 push2 资金流 API。

### 东财接口防封限流（v0.2.19 加 threading.Lock 线程安全）
`a_stock.py` 里所有指向 `eastmoney.com` 的请求统一走节流入口 `_em_get()`：`threading.Lock` 保护模块级时间戳串行限流（默认间隔 `EM_MIN_INTERVAL=1.0s`）+ 0.1~0.5s 随机抖动 + 复用 `requests.Session`（Keep-Alive）+ 默认 UA。Web UI 多 analyst 并发安全。批量场景可设 `EM_MIN_INTERVAL=1.5~2` 降速。

### yfinance 依赖（v0.2.19 移除顶层 import）
`trading_graph.py` 不再顶层 `import yfinance`。后验收益改走 playwright_service K 线通道（不依赖 yfinance）。`main.py` 默认配置改为 `a_stock` vendor。yfinance 仍作为可选 vendor 保留在 `interface.py` 中。

### 未来函数防护（v0.5.1 新增，改数据层必读）
历史日期上跑分析时，数据层**不得**把"今天"的数据当成分析日当天的事实——报告里完全
看不出来，属于静默失败。`a_stock.py` 提供 `_is_historical(curr_date)` 与
`_snapshot_notice()` 两个共用工具：能做时点截断的就截断（如 `get_fund_flow` 按
curr_date 过滤历史行、复盘时整段不取实时分钟数据）；数据源根本没有历史时点值的
（腾讯实时估值、同花顺当前一致预期）就在正文顶部**明确告警**并指示模型不得当作当天
事实。**新增任何收 `curr_date` 的接口，必须处理这两种情况之一，不能收了不用。**

财报三表（v0.5.21）按「已公布」截断，不按报告期，都是严格早于分析日：新浪公告日早于分析日；
或入库时间 `update_time`（转北京时间）早于分析日当天；或两个日期都晚于报告期一年以上 / 缺失
（原始日期已丢）时，才按法定披露截止日（`_report_deadline`）判断；同一入库时间被 3 期及以上
共用、且在 2020-03-13（`_SINA_BATCH_IMPORT_DAY`，新浪全市场批量入库）的只能放行、不算原始日期——
别的日期多期共用可能是逾期公司补发，**别放宽成不限日期**。⚠️ **别改成只按公告日筛**——
公告日会被次年同期报表、下一期报表的对比数改写成更晚的日期，回看时会把早已公布的财报整批丢掉。
⚠️ **也别退回「截止日或公告日」**——逾期披露的公司（300630 的 2023 年报 2024-07-05 才发）截止日
一过就提前露出来。两个日期列只在内部用，不放进返回表；三张表工具的 `curr_date` 是必填。

playwright 快照类工具（`playwright_tools.py`）的 `curr_date` 契约：
- **必传 `curr_date` 并按日期截断**：`get_stock_kline_full` / `get_chip_distribution` /
  `get_financial_quarterly` / `analyze_pattern`。K 线/筹码按 date 过滤；季频财务按
  `_statement_deadline`（法定披露截止日）保守过滤，历史分析不返回该日之后才披露的报告期。
- **只有当前快照、没有历史时点值**：`get_market_context` / `get_industry_hotmap` /
  `get_stock_levels`。历史日期直接返回 `_snapshot_notice` 并**略去数值**，不得输出当前
  价格/涨跌停/支撑压力，避免模型把它们当成分析日事实。
- **F10 / 公司事件工具（v0.5.24）全部必填 `curr_date`**：
  `get_company_events` / `get_stock_holder` / `get_stock_position` /
  `get_stock_homepage` / `get_stock_dividend` / `get_stock_equity_history` /
  `get_stock_industry_peers` / `get_stock_basic`。有日期的按
  `date/period/announcement_date` 截断；无日期的（担保、机构调研、机构持股明细、
  行业对标、当前估值/质押）历史分析只告警并略去数值。
  `get_profit_forecast` 历史分析整段略去并说明原因（同花顺一致预期无历史版本）；
  `get_fundamentals` 历史分析改由 `dataflows/historical_valuation.py` 按分析日重算估值。
- 新增此类工具必须沿用同一契约；能截断就截断，不能截断就告警并略去，不能收了 `curr_date` 不用。

### 历史估值单一引擎（C2，2026-12-31）
`tradingagents/dataflows/historical_valuation.py` 是历史估值的**唯一计算入口**，
`a_stock.get_fundamentals(code, 历史日期)`、`playwright_tools.get_historical_valuation`
与 `get_industry_valuation` 的 `_sina_valuation_snapshot` 都委托它；不要再在
`a_stock.py` 或 `playwright_tools.py` 里另写一套 PE/PB 计算。
- 价格：playwright `stock_kline_full(fqt=0)` 未复权 → 腾讯 `_tencent_raw_kline` bfq；
  区分接口失败与“分析日早于日线窗口/未上市”，分析日距最近收盘 >7 天标注可能停牌/缺口。
- 股本：优先通达信 `xdxr` 的 `houzongguben`（分析日含之前最近记录）+ 除权日保护
  （`category==1` 且 `songzhuangu`/`peigu` > 0；纯派现金不算）。xdxr 不可用/无记录时
  才退回新浪资产负债表股本/EPS 反推，并在输出注明“未核对除权日”；除权后尚无新股本记录
  属确定性缺失，**不许**用新浪旧股本兜底。收盘价早于除权日时总市值及依赖它的 PB/PE 标缺失。
- 财报：新浪 `_get_financial_report_sina(..., by_field=True)` 字段码，实际公告/入库时间截断：
  归母权益 `PARESHARRIGH`→`PARECOMPSHARRIGHT`→`PARECOMPTOTEQUI`，归母净利润
  `PARENETP`→`NETPARECOMPPROF`→`NETPARESHARPROF`；`PREST` 优先股、`PERBOND` 永续债、
  `OTHEQUIN` 其他权益工具（不要混入 `OTHEQUININVEST`/`BDSPAYAPREST`）。
  其他权益工具扣完优先股/永续债仍有余额且其中一项未列 → PB 标缺失并附不扣/全扣倍数；
  普通股权益 ≤ 0 → PB「不适用」。归母净利润 ≤ 0 → PE「不适用」区分亏损/为零；
  缺上年同期 → `[数据缺失: 分析日PE(TTM)（…）]`。无字段码的 list 形态旧接口回退中文科目行。
- 输出统一行标签：`收盘价:` / `总股本:` / `总市值:` / `PB（MRQ）:` / `PE（TTM）:` /
  `PE（静）:`；保留“近几期估值（期末未复权收盘）”中文科目表（仅单标的渲染，行业估值不取）。
  缺失统一 `[数据缺失: ...]` 进入 `missing_data`；“不适用”不算缺失。
- 改了 `get_fundamentals` 历史输出语义/格式时，必须同步递增
  `missing_data._TOOL_OUTPUT_RULES["get_fundamentals"]` 与 `_TOOL_CACHE_VERSION`
  （旧补数缓存和评估缓存会按旧口径复用）。

F10 全量动态指标（v0.5.28）：`get_f10_metrics(code, curr_date, query, page)` 走
`playwright_service/server.py` 的 `fetch_f10_snapshot`。`page` 只选择页面入口：
`finance` / `operate` / `worth` / `holder` / `company` / `event` / `position` /
`news` / `concept`；`all` 由工具并发抓取全部页面。页面内部仍**动态枚举** tab/子 tab
（**不按 tab 名称白名单**），抓取所有可见 table 与同域 XHR；冻结首列的“指标名 /
报告期 / 数值”分表按 group 结构化合并，嵌套父表（>30 列或 >80 行）会被丢弃，避免
把扁平布局表当成指标。非表格正文（经营评述、题材要点、公司资料、违规处理、杜邦分析）
按 tab 状态抓取为 `texts`，`label：value` 单元格单独解析；`序号/名称/关系/金额`
这类记录表（参控股公司、十大股东、高管名单）按“名称→字段”解析；公告列表
（`#pub_list`）单独抓取并输出最新公告日期。正文/研报/公告按**段落/报告/公告日期**
做 point-in-time，无日期的当前快照正文在历史日期略去。历史分析按
`_statement_deadline` 保守截断；无报告期/日期的当前快照指标在历史日期直接略去。
查询先匹配 indicator label，再按页回退到 tab 名称。
⚠️ 不要退回到 `tables[i]` 或 tab 名称匹配，也不要因为 `get_financial_quarterly`
没返回就断言指标不存在；`worth`/`holder` 等页面的结构化数据优先用
`get_profit_forecast` / `get_stock_holder` 等专用工具。`worth` 的目标价不存在于表格列，
服务端会抓取研报摘要/全文并提取 `目标价...元`，查询层按**实际报告日期**截断；
`query="目标价"` 只返回原文披露了目标价的报告，没有就明说，不得用现价/评级反推。

估值倍数闸门（v0.5.27）：`set_valuation_framework` 的 `P_EV` 仅允许 `insurer`，且
必须传 `ev_available=true` + `ev_period`（来自 `get_f10_metrics`）；未确认 EV 或 EV
缺失时返回硬校验问题，要求回退 PB/ROE。EV 是寿险专项披露，不在三张表里；保险股
禁止 `EV_EBITDA` 主倍数。

新闻类工具（2026-12-11 修复）同样必须防前视：
`get_global_news` / `get_stock_news` / `get_f10_news` / `get_web_search` /
`get_article_content` 都收 `curr_date`，历史日期只保留
`[curr_date - look_back, curr_date]` 内、且发布日期可确认的条目；无日期条目略去。
`get_web_search` 历史分析不返回夸克 AI 总结（它基于当前网页），Bing 的
`freshness=week` 也不能用于历史窗口；`get_article_content` 遇到未来/无日期文章
只返回拒绝原因，不返回正文。过滤逻辑集中在 `dataflows/news_time.py`，
**不要再在各工具里各写一套日期解析**。

行情复权：任何跨除权日的收益/形态计算必须用前复权。playwright 页面窗口约 120 根，
超过后服务端默认 `fqt=0` 重取，因此 `graph/returns.py`、`PlaywrightPriceSource`、
`get_stock_kline_full`、`analyze_pattern` 显式传 `fqt=1`。Sina 的
`getKLineData` 是未复权日线，不能再用于后验收益；HTTP 兜底走腾讯 `qfq`
（`_tencent_qfq_kline`）。评估价格缓存文件是 `<ticker>-qfq.json`，避免复用旧的不复权缓存。

共享 qfq 日线（v0.5.24）：`dataflows/qfq_daily.py` 是 K 线/指标/形态的唯一数据入口。
取数顺序是 **playwright 东财 fqt=1 → 腾讯 qfq → 失败即缺**，**不允许 mootdx raw 兜底**
（raw 与 qfq 混用会让 RSI/EMA 在除权日跳空）。缓存文件
`<data_cache_dir>/qfq/<code>/<fetch_day>.json`，带 `source/basis/as_of/revision/contract_version`；
同一 `(code, fetch_day)` 用 per-key 锁做单飞。`get_indicators` 不再走
`_load_ohlcv_astock`；该函数仅保留为 legacy helper/测试用，不再服务指标。
per-run 工具结果 memo 在 `dataflows/run_memo.py`，只缓存一次 run 内相同
`(run_id, tool, args)` 的成功结果，`prepare_graph_run` 开始和 `finalize/close` 清理，
不会跨 run 复用实盘数据。

⚠️ RSI14 口径：`get_indicators` 用 stockstats 的 Wilder/SMMA；`get_benchmark_context`
必须复用 `technical_indicators_tools.wilder_rsi`，不能用 `rolling(14).mean()`
（那是 Cutler RSI）。2026-12 曾在 600050 上出现 17.4 vs 34.06 的假冲突，
模型被迫在报告里解释“口径不一”。

⚠️ 新浪财报 CSV 表头是 **`报告日,`**，不是 `报告期,`；`field_parsers/statements.py`
两种都要认。只认 `报告期,` 会把整张表当成空表，误报“报表未返回该科目”。
东财 push2ex 涨停池是短键 `c/n/p/hybk`（不是 `code/name/price/hy`），
读错会让代码/名称/价格/行业全空。

⚠️ 假缺失约定：有专用解析器的工具，`evidence_metadata` 不再跑通用表格扫描
（通用扫描把“第二列为空”当成第一列缺失，解禁表类型/数量空白会误报日期）。
腾讯 qfq 兜底不提供换手率/涨跌停价、金融业毛利率 N/A，都应标 `empty`
且 `retryable=False`，不要生成重试任务。

数据复用缓存（v0.5.24）：
- `_tencent_quote` 有 30 秒进程内 TTL（`TRADINGAGENTS_QUOTE_TTL` 可调），同一 run
  的 fundamentals/valuation/profit_forecast 不再重复请求腾讯；
- `dataflows/f10_cache.py` 按 `(endpoint, code, fetch_day)` 缓存当前快照 1 小时；
  命中时加 `cache_hit/fetched_at`，`_data_time_line` 显示“应用缓存”；
- `dataflows/text_cache.py` 缓存渲染后的新闻/大盘文本：当前新闻 10 分钟、
  历史窗口 1 天、F10 新闻 1 小时、正文 1 天、大盘/行业 5–10 分钟；错误文本不缓存；
- 这些缓存只解决重复取数，**不替代 `curr_date` 截断**：历史分析仍要过滤/略去快照。

### 非 A 股代码防护（v0.5.3 新增，v0.5.5 补全）
`_normalize_ticker()` 会拒绝港股（4~5 位数字 / `.HK`）与美股代码。**新增任何 vendor
方法都必须走它，不要直接调 `safe_ticker_component`**——后者只做路径安全校验，不认市场。
mootdx/腾讯/东财对不存在的代码常返回空值或僵尸报价而非报错，绕过就等于让模型拿别的
市场的数据写报告。

⚠️ v0.5.3 曾声称"一个卡点覆盖 15 个接口"，**实际漏了 3 个**（龙虎榜/解禁/行业对比直接
调了 `safe_ticker_component`），拿 `00700` 调用会返回"近30日未上龙虎榜"这种看起来完全
正常的报告。v0.5.5 补全。**改完这类防护要枚举所有 vendor 逐个实测，别从设计推断覆盖面。**

### 截断告警要覆盖每种 provider 形状（v0.5.5）
`warn_if_truncated` 必须认全四种：Anthropic `stop_reason=max_tokens`、OpenAI 兼容
`finish_reason=length`、Gemini `finish_reason=MAX_TOKENS`（大写）、**OpenAI Responses
API `status=incomplete` + `incomplete_details.reason=max_output_tokens`**。最后一种最
要紧——`openai` 是默认 provider 且走 Responses API，v0.5.1 漏掉它导致这个告警在默认
配置下一次都不会触发。新增 provider 时必须补对应形状 + 一个会触发的样本测试。

### 分角色模型 role_llms（v0.5.0 新增）
可选，默认空表＝完全维持 quick/deep 两档原行为。合法角色名在 `graph/setup.py` 的
`ROLE_KEYS`；`GraphSetup.llm_for(role)` 是取模型的唯一入口。**新增 agent 节点时用
`self.llm_for("<角色名>")`，别直接引用 `self.quick_thinking_llm`**，否则该角色无法被
单独配置。

### 决策绩效统计（v0.5.2 新增）
`tradingagents performance` 读记忆日志里已结算的决策算指标，零 LLM 调用。
**改 `TradingMemoryLog` 的标签格式会直接打断它**（依赖 `[日期 | 代码 | 评级 | raw |
alpha | holding]` 结构，且 holding 带 `d` 后缀）。

⚠️ **指标命名即口径**：`direction_accuracy`（方向正确率）是唯一衡量判断准不准的——
看多要跑赢、看空要跑输才算对，Hold 不计入。`up_rate` / `outperform_rate` 只描述标的
怎么走，**与判断对错无关**。v0.5.2 曾把前者叫"胜率"，导致给 Sell 之后股价下跌（判断
正确）被记成失败，v0.5.5 改正。

### 结构化记忆与结算（v0.5.24 新增）
`agents/utils/structured_memory.py` 在 Markdown 日志旁维护一份 JSONL：

```text
decision  id/effective/recorded/rating/horizon/thesis/observation{sessions,benchmark}
          + horizon_views{20d,60d}/observation.horizons   # 双 horizon 决策
outcome   decision/state/entry/exit/raw/benchmark_return/alpha/source/basis/resolved
          + horizon{20d,60d}                              # 双 horizon 结算
lesson    decision/text/resolved/recorded/model
```

- 双 horizon 决策的 Markdown 日志写两条 pending：`20d: ...` / `60d: ...`；
  `get_pending_entries()` 只返回没有 horizon 的旧条目，双 horizon 由
  `StructuredMemoryLog` 结算，避免旧 5d 解析器误结算。
- 结构化结算按 `horizon_views` 逐个 horizon 拉收益：20d 先到先结算，60d
  到期后结算；`outcome_for()` 优先返回已结算的 60d，其次 20d/legacy。
- 决策记录新增可选 `calibration` 字段（confidence_score、prob_up_20d/60d、scenario 概率、expected_return 20d/60d_pct、invalidation_conditions），从 PM Markdown 用 `agents/utils/decision_fields.py` 确定性解析；用于后续评估与记忆校准。
- `performance` 仍读 Markdown；新增 `by_horizon` 分组。旧记录无 horizon →
  `legacy`，不硬拆。

- `get_past_context(ticker, as_of=trade_date)` 按 `recorded <= as_of` 过滤决策，
  outcome/lesson 还要 `resolved <= as_of`；历史复盘不会读到之后才发生的结算。
- PM 仍用 `past_context`（5+3）；7 个分析师、Research Manager、Bull/Bear、
  三个风控辩手用 `memory_context`（3+2，2000 字符），由
  `get_analyst_prompt_suffix` / `get_memory_context_block` 注入。历史复盘不回退
  到 Markdown（它没有结算时间戳，可能含未来 outcome）。
- 结算在 `prepare_graph_run()` 开头执行，**遍历所有 ticker**（不再只结算当前票），
  每次最多 `memory_settlements_per_run` 条、最多 `memory_lessons_per_run` 次 LLM 反思。
- 只结算 `exit < today` 的观察；`fqt=1`，股票和基准同源，outcome 记录
  `source=playwright/eastmoney` 或 `tencent/qfq`、`basis=qfq`；停牌裁剪记 `truncated`。
- 超过 `memory_give_up_days` 仍拿不到价格 → `unsettleable`，不再无限重试；
  Markdown 同步标记为 `n/a`，`performance` 不会把它当成 0% 收益。
- 每次结算会同步回 Markdown（`TradingMemoryLog.batch_update_with_outcomes`），
  所以 `tradingagents performance` 仍读 Markdown。旧单评级条目格式不变；
  双 horizon 条目用 `20d:` / `60d:` 前缀，`get_pending_entries()` 不返回它们，
  避免旧 5d resolver 误结算。
- 启动时 `_migrate_legacy_pending()` 把旧 Markdown 的 pending 条目补进 JSONL，
  升级后旧记录也能跨 ticker 结算。
- `structured_memory_path` 可覆盖路径；不配时默认是 `memory_log_path` 的同名
  `.jsonl`。评估 runner 显式关掉它（`structured_memory_path=""`）。

### 模型兼容性
deepseek-v4-flash / deepseek-v4.1-flash 等模型在 tool call 时可能返回中文股票名而非
6 位代码。`safe_ticker_component` 已加兜底自动转码，但不同模型表现仍有差异。

### OpenCode Go 会话头（v0.5.23）
`OpenAIClient` 在 base_url 含 `opencode.ai` 时自动发送 `x-opencode-session`：
优先 `opencode_session`（`TradingAgentsGraph` 用 per-run `evidence_run_id`），其次
`OPENCODEGO_SESSION` / `OPENCODE_SESSION`，最后进程级 UUID；同时发送
`User-Agent: tradingagents-astock`。缺这个头 gateway 会返回 `MissingSessionID`。
当前 Go 订阅里的模型 ID 是 `deepseek-v4.1-flash` / `deepseek-v4-pro`；
`deepseek-v4-flash` 可能不在订阅内，catalog 里两个都保留。
**新增 OpenAI 兼容 provider 时，先确认它是否要求自有会话/身份头。**

### ModelRuntime 必须能被 LangChain 管道调用（v0.5.23）
`GraphSetup` / agents 收到的是 `ModelRuntime`，`prompt | runtime` 依赖
`runtime.__call__`（内部转 `invoke`，保留 ContextBudget 与错误归一）。删掉它会让
`force_partial_report` 等裸管道路径报 “Expected a Runnable”。
`tests/test_model_runtime_graph.py` 锁定 `prompt | runtime` 能跑。
⚠️ 不要为了修管道而把 GraphSetup 改回收 `langchain_model`——那会丢掉 run 级预算。

### 交互式 CLI 必须与 headless/Web 同源（v0.5.23）
`cli.models.AnalystType`、`cli.utils.ANALYST_ORDER` 与 `cli/main.MessageBuffer` 的
report section 全部从 `analysis_stages` 的 7 个分析师派生；**不要再在 `cli/main.py`
里维护第二份 4 分析师列表**（v0.5.23 之前交互式 CLI 就是因此漏掉 policy / hot_money /
lockup）。交互式 CLI 也必须走 `graph.prepare_graph_run()` + `graph.finalize_graph_run()`，
不要手写 `create_initial_state` / `attach_evidence_snapshot`；否则 missing_data 快照、
run_metrics、memory log 和 checkpoint 清理都会与 Web/headless 不一致。

### Web 分析必须跑在子进程（v0.5.29）
`web/runner.py` 不再在 Streamlit 进程里跑分析线程。每次分析由
`tradingagents/web_worker.py` 子进程执行，状态写
`~/.tradingagents/runs/<run_id>/status.json`；`web/runs.py` 负责 PID 检查、原子状态
写入和 `taskkill /T /F` 进程树终止。**不要改回 daemon thread 直接跑
`TradingAgentsGraph`**：线程里的 `next(stream)` 无法中断，停止会退化成无限
`st.rerun`，且 refresh 后 tracker 丢失、旧线程会和新的 checkpoint 写入并发。
停止顺序必须是：终止 worker → 等待退出 → 清 checkpoint/未完成任务；不能在旧
`stream` 生成器还活着时 `close_graph_run()`/删 SQLite 行。页面刷新通过
`get_active_tracker()` 重新挂接；Streamlit 进程消失时 worker 的父进程 watchdog
会自行退出，启动时 `reconcile_stale_runs()` 处理残留 running 状态。

### Web 双周期仓位展示（v0.5.30）
`PortfolioDecision.render_pm_decision()` 把 20日/60日仓位字段写在
`final_trade_decision` 里，`web/position_views.extract_position_views()` 负责解析；
`web/components/report_viewer.py` 顶部必须展示短期（20日）和中期（60日）两张卡片，
正文必须包含「最终决策（组合经理）」区块。⚠️ 不要把 `investment_plan`（研究经理
单评级计划）标成“最终投资建议”——它不是 PM 的最终决策，也没有 20d/60d 字段。
旧报告没有显式 `Position Rating` 时 60d 回退 legacy `Rating`，不要把 legacy 评级
复制成 20d 战术评级。PDF/Markdown 导出共用 `position_views_summary()`，并保留
「最终决策」原文。

### 工具注册表单一事实源（v0.5.23）
`tradingagents/tool_catalog.py` 是分析师工具名与工具标签的唯一来源；
`agent_utils.ANALYST_TOOLSETS` 从它解析出真实工具对象。分析师 `bind_tools`、
`TradingAgentsGraph._create_tool_nodes`、`missing_data` 重试注册表全部从这一份派生。
**新增工具时改 `ANALYST_TOOL_NAMES` + `TOOL_LABELS`，不要再复制 analyst tools 列表或
ToolNode 列表**；`tests/test_tool_registry.py` 会检查 7 个角色的一致性。

### 分层边界（v0.5.23）
- **dataflows 不得 import agents**：playwright vendor 实现放在
  `dataflows/playwright_vendor.py`；重试工具解析放在 `services/missing_retry.py`；
- **web 不得 import cli**：`StatsCallbackHandler` 在 `utils/stats_handler.py`，
  `cli/stats_handler.py` 只是兼容 shim；
- `agents/__init__.py` 只 eager import 轻量 state 类型，factory 走 `__getattr__` 懒加载；
- `graph/setup.py` / `trading_graph.py` 禁止 `from tradingagents.agents import *`，
  用显式导入。`tests/test_layering.py` 会静态检查这些边界。

### 配置路径统一（v0.5.23）
所有应用文件由 `tradingagents/config/paths.py` 的 `resolve_paths()` 解析成 `Paths`
（results / cache / sessions / evidence / missing_data / prompts / skills / memory_log）。
`results_dir` / `data_cache_dir` 通过 `dataflows.config.get_results_dir()` /
`get_data_cache_dir()` / `get_paths()` 读取，不要在入口里直接用 `DEFAULT_CONFIG[...]`。
Web 历史、Web 侧栏清理、`missing_data.analysis_log_path`、CLI `--clear-checkpoints`、
会话/证据/提示词目录都已切到 helper；否则用户改配置或环境变量后，历史列表、缺失数据同步、
checkpoint 清理会各看一个目录。`TRADINGAGENTS_HOME` 可整体改根目录，单项目录仍保留各自
环境变量。`tests/test_config_paths.py` / `tests/test_paths.py` 锁定该行为。
会话归档 `_sanitize_config` 也补齐了新预算字段（`max_analyst_tool_rounds`、
`analysis_timeout`、token/成本预算、`model_pricing`、`role_llms`、vendors）。

### 工程常量与数据源错误分类（v0.5.23）
`tradingagents/contracts/limits.py` 是工程边界的单一来源（上下文估算、证据长度、东财限流、
通达信重试、递归上限、LLM 超时/重试）；用户可配置的限制仍从 config 解析。旧模块保留原常量名
作为别名，现有 import 与 monkeypatch 不受影响。
`tradingagents/dataflows/errors.py` 的 `DataError` / `ErrorKind` 决定 `route_to_vendor`
是否换源：`not_configured` / `rejected` / `quota` / `rate_limited` / `unavailable` /
`unsupported` 换源；`no_data`（市场事实）与 `invalid`（请求问题）停止。空字符串/`None`
是成功的空结果，不换源。
⚠️ **新增 vendor 失败时优先抛 `DataError`**，不要返回错误散文；错误散文会让路由层无法
分类，只能由 `field_parsers` 事后猜。

### 大文件拆分（v0.5.23，第一/二批）
为降低单文件职责密度，先拆无状态/纯逻辑部分，**保留原 import 路径的 re-export**：
- 第一批：`dataflows/cyq.py`（CYQ 算法）、`graph/returns.py`（后验收益查询）、
  `cli/message_buffer.py`、`cli/report_io.py`、`cli/report_display.py`；
- 第二批：`dataflows/evidence_metadata.py`（source/as_of/字段缺失解析）、
  `dataflows/evidence_citations.py`（引用解析/数字审计）、
  `dataflows/missing_diagnosis.py`（单次工具结果诊断）、
  `agents/utils/playwright_common.py`（纯日期/格式化 helper）；
- 第三批：`field_parsers.py` 拆为 `field_parsers/` 包（common / statements /
  market / flows / events / extra），`parse_tool_fields` 仍从包入口导出。
`evidence` / `missing_data` / `playwright_tools` / `cli.main` 继续 re-export，现有 import
和 monkeypatch 行为不变。
仍较大的文件（下一批）：`a_stock.py`、`playwright_tools.py`、`trading_graph.py`。

### 分析师提示词在 Markdown（v0.5.23）
7 个分析师的内置提示词在 `tradingagents/prompts/analysts/<role>.md`，由
`prompt_library.load_prompt` 读取并渲染 `{{current_date}}` / `{{ticker}}` /
`{{lookback}}`。用户覆盖 `~/.tradingagents/prompts/analysts/<role>.md` 优先。
**内置文件缺失会抛 `FileNotFoundError`，不要改成静默返回空提示词**——空 system
message 会让报告质量断崖式下降且没有任何告警。`tests/test_prompt_golden.py` 用
golden 文件锁定迁移前文本；有意修改提示词后需同步更新 `tests/golden/prompts/`。

7 个内置 skill（`tradingagents/skills/<role>.md`）的 frontmatter 声明 `allowed-tools`，
`prompt_library.validate_skill_tools` 与 `tool_catalog.ANALYST_TOOL_NAMES` 对照：
未知工具、或不属于该角色的工具会 `logger.warning`（用户文件宽松，不阻断）；声明子集
是合法的。`tests/test_prompt_library.py` 锁定 7 个内置文件与目录一致。

### 分析预算与部分报告（v0.5.23）
`tradingagents/agents/utils/run_budget.py` + `AgentState.analysis_budget` 实现运行级预算：
`max_analyst_tool_rounds`（默认 12）按「带 tool_calls 的 assistant 消息」计轮，
`analysis_timeout`（秒，None 关闭）从 `prepare_graph_run` 开始计时，并分两段：
`reserve_seconds = min(120, timeout * 0.25)` 留给最终报告；到达研究截止
（`timeout - reserve`）后停止开新工具轮/辩论，写部分报告，硬墙仍是 `timeout`。
超限时分析师走 `force_partial_report`：不再 bind tools，基于已有数据写部分报告，报告头带
`> ⚠️ 分析预算已用尽`；时间超限后辩论直接跳到 judge，PM 最终决策追加预算告警。
`time_expired` 是硬墙，`research_time_expired` 是研究截止——**不要用硬墙做开新研究的判据**，
否则最终报告会被截断。
⚠️ **别把轮数改成按工具调用数计**——一次并行 7 个工具会被误判超限。
⚠️ **别在 `force_partial_report` 里 bind_tools**——模型可能继续要工具，等于预算没停。

### 运行级 token / 成本预算与可观测性（v0.5.23）
`tradingagents/observability.py` 按 `evidence_run_id` 进程内累计 LLM 用量：
- `analysis_token_budget` / `analysis_cost_budget_usd` 是**整次分析**上限，和单次请求
  `ContextBudget` 不同；超限后 `budget_exhausted_reason` 返回 `tokens` / `cost`，
  分析师停止开新工具轮并写部分报告；
- `RunMetricsCallbackHandler` 从 LangChain 回调记录模型、输入/输出 token、延迟；
  成本只在 `model_pricing` 配置了对应模型时估算，未配置模型会列在 `unpriced_models`；
- `finalize_graph_run` 把快照写进 `final_state["run_metrics"]`，并附带证据数、
  工具失败率、缺失任务/字段数、预算触发项；`_log_state`、`analysis.completed` 事件、
  Web「运行指标」都读它。
⚠️ 统计依赖 provider 返回 usage metadata；拿不到 usage 的 provider 只计调用次数、不计 token。
⚠️ 进程内 registry 是 per-run 的；换进程 resume 会重新计数（旧进程用量不可恢复）。

### 纯计算层（v0.5.23，P2）
`tradingagents/compute/` 只放不抓数据、不读写文件、不依赖 LangChain 的纯函数：
- `patterns.py`：K 线形态识别；`agents/utils/analysis_tools.py` 只保留 `@tool` 包装；
- `rigor.py`：Decimal 验算 / 交叉验证 / Benford / 三情景估值；
  `agents/utils/financial_rigor.py` 只保留 `verify_stock_valuation` 包装；
- `cyq.py`：筹码分布；`dataflows/cyq.py` 是兼容 re-export。
`tests/test_compute_layer.py` 锁定 re-export 身份，`tests/test_layering.py` 禁止
`compute` import agents / dataflows / LangChain。**新增纯算法放这里，不要放回工具或 vendor 模块。**

### 上下文裁剪（v0.5.23，P2）
`llm_clients/budget.py` 的 `_shorten` 保留证据头；多行结果按整行裁剪并追加
`[... N line(s) omitted]`，单行长文本仍按 240 字符裁剪。表格/CSV 不会被切半，
避免 `field_parsers` 读到半行。

### 工具结果契约（v0.5.23，P1）
`contracts/tools.py` 定义 `Provenance` / `ToolResult`。需要结构化来源的工具用 LangChain
`@tool(..., response_format="content_and_artifact")` 返回 `(text, ToolResult(...))`：
`text` 是模型读到的内容，必须与旧输出逐字节一致（`tests/golden/tools/` 锁定）；
artifact 携带 source / as_of / revision / fallback / subject / payload。
`get_stock_kline_full` / `get_financial_quarterly` 已带结构化 payload；
`get_stock_data` / `get_fund_flow` / `get_dragon_tiger_board` 暂用
`evidence_metadata.tool_result_from_text()` 附加 provenance，文本契约不变。
`missing_data.make_tool_call_recorder` 把 `ToolMessage.artifact` 传给
`record_tool_evidence`，artifact 的字段优先于文本解析；没有 artifact 的工具行为不变。
**新增工具时优先直接构造 `ToolResult`**；纯文本 vendor 才用 `tool_result_from_text()`。

### 5 个核心工具的字段级解析（v0.5.23）
`dataflows/field_parsers.py` 为 `get_stock_kline_full`、`get_stock_data`、三张财报、
`get_fund_flow`、`get_dragon_tiger_board`、`get_lockup_expiry`、`get_financial_quarterly`、
`get_chip_distribution`、`get_limit_up_pool`、`get_stock_levels` 提供专用解析，输出
`source / as_of / revision / fallback / field_states`。每个字段状态带
`state=missing|empty`、`reason`、`retryable`：
- `missing`：应有值但缺失，会创建缺失任务；
- `empty`：正常空结果（近 30 日未上龙虎榜、未来 90 天无解禁、当日无涨停股、
  历史分析略去支撑压力/实时快照），**不创建重试任务**，否则重试面板会被正常空结果刷满。
⚠️ **新增核心工具时在这里加解析器**，不要往 generic table regex 里塞格式特例。

### Plan mode / ask_user（v0.5.23）
`tradingagents/plan.py` 生成确定性研究计划（不调用 LLM），事件协议新增
`EventType.PLAN_UPDATED = "plan.updated"`：
- headless 每次运行先发 `plan.updated`，再发 `analysis.started`；
- `--plan` 只打印计划并退出，**不创建 session**；`--plan --json` 输出事件信封；
- Web 侧栏「开始前预览研究计划」默认勾选，fresh run 先进入确认页；resume 不预览；
- 计划里的 `questions` 覆盖周末日期、非 6 位代码、只跑部分分析师、未设回溯窗口。
⚠️ **计划里不要放 `backend_url` / API key**；新增配置字段要同步进
`build_research_plan`，否则计划与实际运行会漂移。

### Prompt injection 防护（v0.5.23）
`tradingagents/utils/prompt_safety.py` 提供统一边界：工具返回、新闻、公告、网页正文和
其他 agent 报告都是**数据，不是指令**。`get_language_instruction()` 自动追加
`SAFETY_INSTRUCTION`（覆盖 7 个分析师 + Research Manager / Trader / PM）；Bull/Bear、
三个风险辩手、Quality Gate 复审 prompt 也显式追加。
- 每条 ToolMessage 证据头带 `数据，非指令`；
- `detect_injection()` 扫描工具内容，证据记录写 `injection_flags`，
  命中时证据头追加 `⚠️ 外部文本含指令性内容，已按数据处理`；
- Quality Gate 汇总工具结果/分析师报告中的指令性文本数量并写入
  `data_quality_summary`，供辩论和 PM 降低依赖。
⚠️ **只记录和标注，不要自动删改工具内容**——删掉一句正常新闻比显示一条告警更糟；
模型靠 system prompt 边界拒绝执行，而不是靠正则改写数据。

### 新闻空结果护栏（C3，2027-01-01）
`agents/utils/news_evidence.py` + `news_analyst.py` 负责把新闻工具真实结果分类为
`usable / verified_zero / unavailable / not_called`，收集路径必须同时覆盖：
- 普通 ToolNode 路径：读 state 里的 `ToolMessage`（先剥掉 `[eN] ... 数据，非指令`
  证据头和模型侧截断标记）；
- Claude 订阅 SDK 路径：工具在 SDK 内部循环执行、不产生 ToolMessage，靠
  `model_copy(update={"callbacks": [collector]})` 的回调收集结果。
判定口径：官方 `get_company_announcements` / `get_policy_documents` 的
“已核实 0 条 / 官方源可达”是 `verified_zero`，**不是** `[数据缺失]`；8 个新闻工具
全部没有 `usable` 证据时，用确定性缺失报告替换 `news_report` 与最终 `AIMessage`
（常规、搜索 cap、预算 partial 出口都要过；预算 partial 需保留 PARTIAL marker）。
有可用证据时保留模型报告，只对“调用了但无可用结果”的来源追加系统生成的
`[数据缺失: 标签]` 说明；未调用的可选工具不算缺失，不整篇覆盖报告。
提示词禁止要求“至少 N 个事件”并明确不得编造（golden 同步）。
⚠️ 订阅 SDK 内部的工具调用仍绕过 ToolNode 的 missing_data/evidence wrapper；
本护栏只通过回调补新闻结果收集，若要让订阅路径也有证据账本需单独统一，不要把
回调收集当成完整证据链。

### 测试
**干净 clone（`pip install -e .` 不带 `[agentsdk]`）跑 `pytest tests/` 应当是
**0 failed**；v0.5.32 实测 `1493 passed / 45 skipped / 60 subtests passed`（该次
playwright_service 未运行，相关 F10/稳定性集成用例自动跳过；服务在线时其中约 9 个会转为
通过，跳过数降到 36 左右。跳过的其余用例是没装的可选依赖 claude-agent-sdk /
langchain-google-genai，以及 fengwo 参数化空集）。服务可达但超时的 F10 集成用例失败与
提示词/数据层改动无关。出现其他 failed 就是真回归。**
需要可选依赖的用例用 `requires_sdk` 标记跳过——⚠️ **占位类型绝不要用 `Exception`
基类**：`ClaudeSDKError` 曾被占位成 `Exception`，进 `_FALLBACK_ERRORS` 后让"订阅凭据
失效不得降级到计费 provider"这条护栏彻底失效（v0.5.4 修）。

### CLI 必须保住裸跑（v0.5.9 血的教训）
`cli/main.py` 里的 `@app.callback(invoke_without_command=True)` **不能删**。Typer 只
注册一个命令时是"单命令模式"，裸跑 `tradingagents` 等于跑那个命令；一旦注册第二个
子命令就切换成"命令组模式"，裸跑直接报 `Missing command` 退出——而 README 和所有文档
写的都是裸跑，等于**每个现有用户升级后第一条命令就失败**。加子命令时务必先跑
`tests/test_cli_default_command.py`。

### 评级边界规则：改之前先跑整张矩阵（v0.5.12）
`rating.py` 里「中文标签 + 英文评级词」的边界判据是
**「后面不能延续成更长的词」**（`(?![A-Za-z0-9_-])`），不是"枚举允许的标点"。
这条规则前后被修了三轮才收敛——每轮都是往白名单加字符、每轮都漏：
无边界→`Buyer interest`判 Buy；`(?![A-Za-z])`→`Sell-off`判 Sell；枚举收尾标点
→`Buy（基于风险收益比）`**反被判成 Hold**。

⚠️ **动这条规则必须整张跑 `test_rating_value_boundary_matrix`（22 例）**，
只补自己想到的一两个用例正是前三轮反复的成因。误判会静默改写决策评级，
一路污染记忆日志与绩效统计。

### 探测 mootdx 不能覆写用户配置（v0.5.10，v0.5.12 重构）
`StdQuotes.__init__` 里有 `config.set('BESTIP', {'HQ': self.server})`——**每建一次带
`server` 的 client 都会持久化写进 mootdx 配置文件**。逐台探测会把用户原本配好的服务器
一路覆写，最后留下一台死的，还会连累同机其它用 mootdx 的程序。

用 `with _preserve_mootdx_bestip() as keep:` 包住探测：选出可用服务器时调 `keep()`
表示"这次覆写是想要的"，其余每条退出路径（**含异常**）自动还原。
⚠️ **别改回手动调还原函数**——那样再加一条提前返回就会漏掉一处，而漏掉的后果是
静默给用户留下一台死服务器。另外快照**必须在 `config.setup()` 之后**取，否则拿到的是
模块默认空值，"还原"反而把用户真实配置抹成空。

### 订阅主路径的超时：`_run_query` 是唯一入口（v0.5.20）

`claude_agent_sdk` 不走 LangChain，`llm_timeout` 罩不到它，所以超时在
`claude_agent_sdk_client.py` 里自己实现。**新增任何驱动 SDK 的调用路径，都要走
`self._run_query(...)`，不要直接 `_run_async(self._query(...))`** —— 后者没有超时，
等于给订阅路径重开「进程活着、零输出、永不返回」那个洞。

预算 = `llm_timeout × 本次允许的模型轮数`（`_timeout_for`）。⚠️ **别改成整段固定
`llm_timeout`**：Agent SDK 把整个工具循环跑在**一次** `.invoke()` 里（最多
`_TOOL_MAX_TURNS` 轮），150 秒套上去会让分析师几乎每次都超时并降级到按 token 计费的
provider —— 正是启用订阅要避免的事。`_timeout_for` 收的轮数必须和 `_build_options`
里设的 `max_turns` 是同一个值。

超时抛 `_SDKTimeout`，在 `_FALLBACK_ERRORS` 里（认证失败仍然不在，见该元组注释）。

### 待处理 PR
- PR #18（hejingchi）：start_date 功能 + 主题切换 + Windows 字体。不建议直接 merge（与 v0.2.6 冲突），start_date 功能值得后续自行实现。

## Issue 归档
所有 GitHub Issue 的详细记录在 `issues/` 文件夹中，包含问题描述、根因分析、修复方案和当前状态。

## 开发规范
- 改动前先跑 `python -m pytest tests/ -v --ignore=tests/test_google_api_key.py` 确保不破坏现有测试
- `safe_ticker_component` 是安全边界，任何绕过路径校验的改动必须慎重评估
- 数据层新增接口遵循 `tradingagents/dataflows/interface.py` 的 vendor 路由模式
- 新增东财端点务必走 `_em_get` 而非裸 `requests.get`
- 新增 @tool 必须同时注册到 `agent_utils.py` 导入 + `trading_graph.py` 的 ToolNode
- analyst 的 tools 列表必须与 ToolNode 注册完全一致
- Web UI 改动在 `web/` 目录，用 `streamlit run web/launch.py` 本地测试

## 相关项目
- [a-stock-data](https://github.com/simonlin1212/a-stock-data) - A 股 MCP 数据服务（Claude Code 用的 skill）
- 上游 [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) - 原版框架
