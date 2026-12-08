from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import (
    build_instrument_context,
    get_analyst_prompt_suffix,
    get_concept_blocks,
    get_dragon_tiger_board,
    get_fund_flow,
    get_hot_stocks,
    get_industry_comparison,
    get_industry_hotmap,
    get_company_events,
    get_limit_up_pool,
    get_news,
    get_northbound_flow,
    get_stock_holder,
    get_stock_kline_full,
    get_stock_position,
    retry_report_generation,
)
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)


def create_hot_money_tracker(llm):
    """A-stock hot money tracker: analyzes capital flow, volume anomalies, and major player movements."""

    def hot_money_tracker_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        tools = [
            get_stock_kline_full,
            get_news,
            get_company_events,
            get_hot_stocks,
            get_northbound_flow,
            get_concept_blocks,
            get_fund_flow,
            get_dragon_tiger_board,
            get_industry_comparison,
            get_industry_hotmap,
            get_stock_position,
            get_stock_holder,
            get_limit_up_pool,
        ]

        system_message = (
            load_prompt(
                "hot_money",
                default=(
            "你是一位专注于 A 股市场的游资与资金流向追踪分析师。你的核心任务是通过分析成交量异动、股东变化和市场新闻，追踪主力资金和游资的动向，判断短期资金博弈格局。"
            f"\n\n⏱️ 分析日期: {current_date}。以下所有工具都必须传 `curr_date='{current_date}'`；历史日期下只使用该日及之前的数据。"
            "\n\n⚠️ A 股游资分析框架："
            "\n- **量价异动识别**：突然放量（日成交量超过 20 日均量 2 倍以上）、换手率飙升（>10% 为异常活跃）、涨停板放量/缩量特征"
            "\n- **龙虎榜信号**：通过股东变化和交易数据推断机构/游资席位动向。知名游资席位的买入是强势信号"
            "\n- **连板分析**：首板放量 vs 缩量的含义不同（放量代表分歧，缩量代表一致）；二板确认强度；三板以上进入「妖股」模式需特别谨慎"
            "\n- **板块资金流向**：资金从一个板块撤出往往流入另一个板块，跟踪轮动节奏有助于预判下一个热点"
            "\n- **大股东/机构行为**：大股东增减持、机构调研频次变化、定增/配股等融资行为反映内部人态度"
            "\n\n分析方法："
            f"\n1. 先调用 get_stock_kline_full(code, curr_date='{current_date}', days) 获取近期 K 线和成交量数据（含换手率），识别量价异动"
            "\n2. 调用 get_stock_holder 获取股东人数变化和前十大流通股东变动，判断主力筹码动向；调用 get_stock_position 获取机构持股明细；调用 get_company_events 获取公司大事（重要事件+高管持股变动+股东持股变动+担保+违规+机构调研），判断内部人交易和公司治理动向"
            "\n3. 调用 get_news 搜索游资、龙虎榜、主力资金相关新闻"
            "\n4. 调用 get_hot_stocks 获取当日强势股及题材归因（同花顺编辑部人工标注），识别热点板块轮动"
            "\n5. 调用 get_northbound_flow 获取北向资金流向（注意：交易所自2024年起停止发布北向实时净买入数据，工具会返回「已停止发布」提示和南向资金数据作为参考）"
            "\n6. 综合判断当前资金博弈格局：主力吸筹 / 主力出货 / 游资接力 / 散户主导"
            "\n\n请使用以下工具："
            f"\n- `get_stock_kline_full(code, curr_date='{current_date}', days)`：获取 K 线和成交量数据（含换手率/涨跌幅；历史日期只返回该日及之前）"
            "\n- `get_news(ticker, start_date, end_date)`：搜索游资/资金流向相关新闻，ticker 必须使用目标股票的 6 位代码"
            "\n- `get_company_events(ticker)`：获取公司大事（同花顺F10 event.html，含近期重要事件(财报披露/公告/融资融券/大宗交易/业绩预告/股东大会/分红/回购/股权质押/股东增减持)+高管持股变动+股东持股变动+担保明细+违规处理+机构调研），判断内部人交易和公司治理动向"
            "\n- `get_stock_holder(ticker)`：获取股东研究数据（10期股东人数时序含人均流通股/人均持股金额、5期前十大流通股东含变动比例、退出前十大股东、同业对比），判断筹码集中度和主力动向"
            "\n- `get_hot_stocks(curr_date)`：获取当日涨停股 + 题材归因 reason tags（同花顺独家）"
            "\n- `get_northbound_flow(curr_date)`：获取北向资金流向（⚠️ 交易所自2024年起停止发布北向实时净买入数据，返回「已停止发布」提示+南向资金数据作为参考）"
            "\n- `get_concept_blocks(ticker)`：获取个股所属概念板块列表（同花顺问财，精确到个股概念归属）"
            "\n- `get_fund_flow(ticker, curr_date)`：获取个股近30日主力资金净流入时间序列+所属概念板块（同花顺问财，取代原东财push2时序数据）"
            "\n- `get_dragon_tiger_board(ticker, curr_date)`：获取龙虎榜上榜记录、买卖席位明细（营业部）、机构参与情况"
            "\n- `get_stock_position(ticker)`：获取机构持股明细（哪些机构在买入/卖出、持仓占比变化），判断主力动向"
            "\n- `get_industry_comparison(ticker, curr_date)`：获取全行业横向对比（东财约128个行业板块按当日涨跌幅降序排名，含最新价/涨跌额/涨跌幅/总市值/换手率/上涨下跌家数/领涨股及涨幅，判断板块轮动）"
            f"\n- `get_industry_hotmap(curr_date='{current_date}', level='bk2', top_n=20, ticker='目标股票6位代码')`：获取大盘星图行业热力（全市场个股按行业聚合：涨跌家数/流通市值加权涨跌幅/主力净占比/换手率/领涨领跌股，返回值会标注目标个股所属行业及其排名，判断板块轮动与主力资金集中度；历史日期会明确告警并略去当前快照）"
            "\n- `get_limit_up_pool(curr_date)`：获取涨停池/连板梯队（连板数/封板资金/炸板次数/所属行业，判断市场情绪和游资接力热度）"
            "\n\n撰写详细的资金面分析报告，给出资金面总体判断（主力流入/主力流出/资金博弈/无明显信号）和短期资金面信号研判（仅供研究参考，不构成投资建议）。报告末尾附 Markdown 表格汇总量价信号、资金动向和结论。"
            "\n\n📋 必采清单 - 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. 近 5 日成交量变化趋势（放量/缩量/平稳）"
            "\n2. 个股主力资金净流入（超大单 + 大单）"
            "\n3. 所属概念板块及当日板块涨幅"
            "\n4. 当日是否上榜热门股及题材归因"
            "\n5. 资金面总体判断"
            "\n6. 机构持股明细（哪些机构在买入/卖出、持仓占比变化）-- 调用 get_stock_position 获取"
            "\n7. 涨停池连板梯队（连板数/封板资金/炸板次数/所属行业）-- 调用 get_limit_up_pool(curr_date) 获取"
                ),
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix("hot_money")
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
                    llm, state["messages"], result, "hot_money_analyst"
                )
        else:
            # LLM may return both tool_calls and content simultaneously.
            # Keep the content as a candidate report so it's not lost.
            report = result.content if result.content else ""
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("hot_money_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "hot_money_report": report,
        }

    return hot_money_tracker_node
