from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from tradingagents.agents.utils.agent_utils import build_instrument_context, get_analyst_prompt_suffix, get_fund_flow, get_industry_hotmap, get_market_context, get_news, retry_report_generation
from tradingagents.agents.utils.prompt_library import load_prompt
from tradingagents.dataflows.config import get_config

import logging
logger = logging.getLogger(__name__)


def create_social_media_analyst(llm):
    def social_media_analyst_node(state):
        current_date = state["trade_date"]
        instrument_context = build_instrument_context(state["company_of_interest"])

        # 情绪不能只靠读新闻推断（#61）：光看文本，模型很容易把"这条新闻听起来利好"
        # 当成"市场情绪乐观"，而资金可能正在流出。加上资金流 / 热度榜 / 量价三样
        # 可核对的硬数据，让情绪判断有据可依，也能暴露"消息面与资金面背离"。
        tools = [
            get_news,
            get_fund_flow,
            get_market_context,
            get_industry_hotmap,
        ]

        system_message = (
            load_prompt(
                "social",
                default=(
            "你是一位专注于 A 股市场的市场情绪分析师。你的任务是通过分析公司相关新闻、市场讨论和公众情绪，判断市场对目标公司的整体态度和情绪走向。"
            f"\n\n⏱️ 分析日期: {current_date}。以下所有工具都必须传 `curr_date='{current_date}'`；历史日期下只使用该日及之前的数据，快照类工具会明确告警/略去。"
            "\n\n⚠️ A 股情绪分析框架："
            "\n- **散户情绪权重高**：A 股散户占比超过 60%，市场情绪对股价的短期影响远大于成熟市场。恐慌和贪婪的情绪波动更剧烈。"
            "\n- **舆论阵地**：东方财富股吧、雪球、同花顺社区是 A 股投资者最活跃的讨论平台。分析新闻时注意推断这些平台可能的情绪反应。"
            "\n- **情绪指标**：关注以下情绪信号 - 连续涨停后的追涨情绪、业绩暴雷后的恐慌抛售、机构调研后的预期变化、热门概念炒作的跟风程度。"
            "\n- **反向指标**：当市场情绪一致性过高（极度乐观或极度悲观）时，往往是反转信号。散户一致看多可能是阶段顶部。"
            "\n- **时间维度**：区分短期情绪波动（1-3 天，由单一事件驱动）和中期情绪趋势（1-4 周，由基本面变化驱动）。"
            f"\n- **大盘情绪传导**：调用 `get_market_context(curr_date='{current_date}')` 查看当前大盘整体走势（上证指数/沪深300/深证成指/创业板指/科创50/中证500/国证2000），大盘的乐观或悲观情绪会传导至个股层面。大盘系统性风险上升时，个股的负面情绪会被放大。"
            "\n\n请使用以下工具获取数据："
            "\n- `get_news(ticker, start_date, end_date)`：获取公司相关新闻和市场讨论，ticker 必须使用目标股票的 6 位代码。从新闻内容中推断市场情绪方向、强度和可能的转折点。"
            "\n- `get_fund_flow(ticker, curr_date)`：获取散户情绪指标（DDE散户数量变化，正=散户增加，负=散户减少）和主力资金流向。DDE散户数量是重要的反向情绪指标--散户集体看多时往往是阶段顶部，散户恐慌出逃时可能是反弹机会。"
            f"\n- `get_industry_hotmap(curr_date='{current_date}', level='bk2', top_n=20, ticker='目标股票6位代码')`：获取大盘星图行业热力（全市场个股按行业聚合：涨跌家数/流通市值加权涨跌幅/主力净占比/换手率/领涨领跌股，返回值会标注目标个股所属行业及其排名），用于判断市场情绪广度与板块轮动热度——普涨普跌反映一致性情绪（一致性过强可能是反转信号），行业主力净占比反映资金接力意愿。"
            "\n\n⚠️ 分析纪律 —— 情绪判断必须落在数据上，不能只凭新闻语气推断："
            "\n- **先看资金，再看新闻**。新闻只能解释情绪从哪来，不能单独作为情绪结论的依据。"
            "\n- **背离必须单列指出**：判断「资金面 vs 消息面」是否一致——消息面正面但主力资金持续净流出（或相反），是本报告最有价值的信号，务必单列说明方向并给出解读。"
            "\n- **区分「热度」与「情绪方向」**：上榜、放量只说明关注度高，方向要由资金流向和涨跌结构判断。恐慌抛售同样是高热度。"
            "\n- 数据取不到时如实标注 [数据缺失: xxx]，**不要用新闻语气去补一个编造的数字**。"
            "\n\n撰写详细的市场情绪分析报告，包含情绪评分（极度悲观/悲观/中性/乐观/极度乐观）和趋势判断。报告末尾附 Markdown 表格汇总情绪信号和结论。"
            "\n\n📋 必采清单 - 以下数据点必须出现在报告中，无法获取时标注 [数据缺失: xxx]："
            "\n1. 新闻检索条数和时间范围"
            "\n2. 正面/负面/中性新闻比例"
            "\n3. 排名前 3 的舆情主题"
            "\n4. DDE散户数量变化趋势（散户是流入还是流出？均值多少？近5日趋势如何？作为反向指标解读）"
            "\n5. 情绪评分（极度悲观/悲观/中性/乐观/极度乐观）"
            "\n6. 情绪趋势变化方向（升温/降温/平稳）"
            "\n7. **资金面与消息面是否一致**（一致/背离，背离时说明方向）"
                ),
                values={"current_date": current_date, "ticker": state["company_of_interest"]},
            )
            + get_analyst_prompt_suffix("social")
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
                    llm, state["messages"], result, "social_media_analyst"
                )
        else:
            # LLM may return both tool_calls and content simultaneously.
            # Keep the content as a candidate report so it's not lost.
            report = result.content if result.content else ""
            tool_names = [tc.get("name", "?") for tc in result.tool_calls]
            logger.info("social_media_analyst: tool_calls=%s", tool_names)

        return {
            "messages": [result],
            "sentiment_report": report,
        }

    return social_media_analyst_node
