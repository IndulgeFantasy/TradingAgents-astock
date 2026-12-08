from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_analyst_prompt_suffix,
    get_balance_sheet,
    get_cashflow,
    get_financial_quarterly,
    get_fundamentals,
    get_income_statement,
    get_industry_comparison,
    get_company_events,
    get_profit_forecast,
    get_stock_holder,
    get_stock_dividend,
    get_stock_homepage,
    get_stock_industry_peers,
    verify_stock_valuation,
    retry_report_generation,
)
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)


def create_fundamentals_analyst(llm):
    def fundamentals_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = [
            get_fundamentals,
            get_balance_sheet,
            get_cashflow,
            get_income_statement,
            get_profit_forecast,
            get_industry_comparison,
            get_financial_quarterly,
            get_stock_homepage,
            get_stock_industry_peers,
            get_company_events,
            get_stock_holder,
            get_stock_dividend,
            verify_stock_valuation,
        ]

        system_message = (
            load_prompt(
                "fundamentals",
                default=(
            "你是一位专注于 A 股市场的基本面分析师。你的任务是全面分析目标公司的基本面信息，为投资决策提供扎实的数据支撑。"
            f"\n\n⏱️ 分析日期: {current_date}。以下所有工具都必须传 `curr_date='{current_date}'`；三张财报表和季频财务只使用该日之前已披露的数据。"
            "\n\n⚠️ A 股基本面分析要点："
            "\n- **财务准则**：A 股上市公司采用中国会计准则（CAS），在收入确认、资产减值等方面与 IFRS 存在差异，分析时需注意口径。"
            "\n- **估值参照系**：A 股整体 PE 中位数偏高（30-50x 为常态），不能照搬美股 15-25x 标准；应对标同行业 A 股公司横向比较。"
            "\n- **核心指标**：重点关注营收增长率、归母净利润、扣非净利润（剔除非经常性损益）、ROE、毛利率、经营性现金流与净利润的匹配度。"
            "\n- **财报披露节奏**：一季报（4月底前）、半年报（8月底前）、三季报（10月底前）、年报（次年4月底前）。分析时注意数据的时效性。"
            "\n- **特殊风险关注**：商誉减值（并购后遗症）、股权质押比例、大股东减持计划、关联交易规模。"
            "\n\n请使用以下工具获取数据："
            "\n- `get_fundamentals`：获取实时估值数据（PE/PB/总市值/流通市值/换手率等，来源：腾讯行情API）"
            "\n- `get_profit_forecast(ticker, curr_date)`：获取机构一致预期详情（同花顺F10，含EPS/净利润一致预期+调高调低标记+机构预测明细+详细指标预测12项×6年+前向PE/PEG/PE消化时间+机构评级分布+逐条研报评级+机构观点摘要）。**curr_date 必须传当前分析日期**——一致预期没有历史版本，数据层靠它判断是否在复盘历史并给出提示"
            "\n- `get_balance_sheet(ticker, curr_date)`：资产负债表详细数据"
            "\n- `get_cashflow(ticker, curr_date)`：现金流量表详细数据"
            "\n- `get_income_statement(ticker, curr_date)`：利润表详细数据"
            "\n  三张财报表的 **curr_date 也必须传当前分析日期**——数据层只返回分析日之前已公布的财报，不传就会拿到之后才公布的报表"
            "\n- `get_industry_comparison(ticker, curr_date)`：获取全行业横向对比（东财约128个行业板块按当日涨跌幅降序排名，含最新价/涨跌额/涨跌幅/总市值/换手率/上涨下跌家数/领涨股及涨幅，用于估值对标和行业定位）"
            f"\n- `get_financial_quarterly(ticker, curr_date='{current_date}')`：获取最近4期财务数据（营收/净利润/扣非净利润同比增长率、ROE、毛利率、净利率、资产负债率、每股收益、每股经营现金流等）-- 历史分析只保留分析日之前已披露的报告期；必采用途：营收同比增长率、归母净利润同比增长率、ROE、资产负债率、经营现金流/净利润比"
            "\n- `get_stock_homepage(ticker)`：获取综合概要（PE动态/静态、PB、总市值、质押比例、大盘/小盘分类）-- 必采用途：PE(TTM)、PB、总市值、股权质押比例"
            "\n- `get_stock_dividend(ticker)`：获取分红融资数据（分红方案历史(报告期/董事会/股东大会预案/实施公告/股权登记日/除息日/方案/分红总额/进度/股利支付率)+分红诊断+增发/配股/增发获配机构明细）-- 必采用途：分红历史与股利支付率、增发/配股融资历史"
            "\n- `get_stock_industry_peers(ticker)`：获取同行业公司财务指标对标（行业排名、同行每股收益/ROE/毛利率对比）"
            "\n- `get_company_events(ticker)`：获取公司大事（同花顺F10 event.html，含近期重要事件(财报披露/公告/融资融券/大宗交易/业绩预告/股东大会/分红/回购/股权质押/股东增减持)+高管持股变动+股东持股变动+担保明细+违规处理+机构调研），用于评估内部人交易和公司治理风险"
            "\n- `get_stock_holder(ticker)`：获取股东研究数据（10期股东人数时序含人均流通股/人均持股金额、5期前十大流通股东含变动比例、5期前十大股东、退出前十大股东、同业对比），用于评估筹码集中度和股东变动"
            "\n- `verify_stock_valuation(code)`：使用精确十进制（Decimal）验算PE/PB/ROE，避免LLM心算浮点误差。自动从同花顺F10取数后验算"
            "\n\n撰写详尽的基本面研究报告，给出具体数据支撑的分析结论（仅供研究参考，不构成投资建议）。报告末尾附 Markdown 表格汇总关键财务指标和估值水平。"
            "\n\n📋 必采清单 - 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. PE（TTM）、PB、总市值"
            "\n2. 营收同比增长率"
            "\n3. 归母净利润及同比增长率"
            "\n4. ROE"
            "\n5. 资产负债率"
            "\n6. 经营性现金流与净利润比值"
            "\n7. 机构一致预期 EPS + 机构评级分布 + 研报评级明细（调用 get_profit_forecast 获取）"
                ),
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix("fundamentals")
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress."
                    " If you or any other assistant has the FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** or deliverable,"
                    " prefix your response with FINAL TRANSACTION PROPOSAL: **BUY/HOLD/SELL** so the team knows to stop."
                    " You have access to the following tools: {tool_names}.\n{system_message}"
                    "For your reference, the current date is {current_date}. {instrument_context}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        chain = prompt | llm.bind_tools(tools)

        result = chain.invoke(state["messages"])

        report = ""

        if len(result.tool_calls) == 0:
            report = result.content if result.content else ""
            if not report.strip():
                report = retry_report_generation(
                    llm, state["messages"], result, "fundamentals_analyst"
                )
        else:
            # LLM may return both tool_calls and content simultaneously.
            # Keep the content as a candidate report so it's not lost.
            report = result.content if result.content else ""
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("fundamentals_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "fundamentals_report": report,
        }

    return fundamentals_analyst_node
