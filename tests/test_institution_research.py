"""机构调研问答：东财 RPT_ORG_SURVEY CONTENT 优先，同花顺 F10 备用。"""

from __future__ import annotations

from datetime import date

import pytest

from tradingagents.dataflows import a_stock
from tradingagents.dataflows import config as data_config
from tradingagents.dataflows import f10_cache


@pytest.fixture(autouse=True)
def _isolate_f10_cache(tmp_path):
    old = data_config.get_config()
    data_config.set_config({**old, "data_cache_dir": str(tmp_path)})
    f10_cache.clear_cache()
    yield
    data_config.set_config(old)


def test_eastmoney_research_groups_institutions_and_filters_notice_date(monkeypatch):
    rows = [
        {
            "NOTICE_DATE": "2026-12-09 00:00:00",
            "RECEIVE_START_DATE": "2026-12-08 00:00:00",
            "RECEIVE_TIME_EXPLAIN": "2026年12月08日13:00-14:00",
            "RECEIVE_OBJECT": "投资者",
            "RECEIVE_WAY_EXPLAIN": "业绩说明会,网络文字互动",
            "RECEIVE_PLACE": "上证路演中心",
            "RECEPTIONIST": "董事长",
            "CONTENT": "问题一: 人才规划?\r\n回复: 公司每年校园招聘。",
            "URL": "A1",
            "FILE_EXTENSION": "docx",
        },
        {
            "NOTICE_DATE": "2026-11-26 00:00:00",
            "RECEIVE_START_DATE": "2026-11-25 00:00:00",
            "RECEIVE_OBJECT": "机构A",
            "RECEIVE_WAY_EXPLAIN": "路演活动",
            "CONTENT": "问题二: 高压IGBT?\n回复: 已批量销售。",
            "URL": "A2",
        },
        {
            "NOTICE_DATE": "2026-11-26 00:00:00",
            "RECEIVE_START_DATE": "2026-11-25 00:00:00",
            "RECEIVE_OBJECT": "机构B",
            "RECEIVE_WAY_EXPLAIN": "路演活动",
            "CONTENT": "问题二: 高压IGBT?\n回复: 已批量销售。",
            "URL": "A2",
        },
        {
            # 公告日晚于分析日，必须被剔除
            "NOTICE_DATE": "2026-12-20 00:00:00",
            "RECEIVE_START_DATE": "2026-12-19 00:00:00",
            "RECEIVE_OBJECT": "未来机构",
            "CONTENT": "未来问答",
            "URL": "A3",
        },
    ]
    captured = {}

    def fake_datacenter(report_name, **kwargs):
        captured["report_name"] = report_name
        captured.update(kwargs)
        return rows

    monkeypatch.setattr(a_stock, "_eastmoney_datacenter", fake_datacenter)

    visits = a_stock._fetch_institution_research_em("600360", "2026-12-15")

    assert captured["report_name"] == "RPT_ORG_SURVEY"
    assert "CONTENT" in captured["columns"]
    assert "NOTICE_DATE<='2026-12-15 23:59:59'" in captured["filter_str"]
    assert len(visits) == 2
    assert visits[0]["notice_date"] == "2026-12-09"
    assert visits[0]["content"] == "问题一: 人才规划?\n回复: 公司每年校园招聘。"
    assert visits[1]["notice_date"] == "2026-11-26"
    assert visits[1]["institution_count"] == 2
    assert "机构A" in visits[1]["institutions"]
    assert "机构B" in visits[1]["institutions"]
    assert all("未来" not in v["content"] for v in visits)


def test_company_events_renders_eastmoney_qanda_content(monkeypatch):
    class FakePlaywrightClient:
        def company_events(self, code):
            return {
                "success": True,
                "data": {
                    "events": [],
                    "executive_changes": [],
                    "shareholder_changes": [],
                    "guarantees": [],
                    "violations": [],
                    "research_visits": [],
                },
            }

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", FakePlaywrightClient
    )
    monkeypatch.setattr(
        a_stock,
        "_fetch_institution_research_em",
        lambda code, curr_date=None: [
            {
                "notice_date": "2026-12-09",
                "receive_date": "2026-12-08",
                "receive_time": "13:00-14:00",
                "receive_way": "业绩说明会,网络文字互动",
                "receive_place": "上证路演中心",
                "receptionist": "董事长、总经理",
                "institution_count": 1,
                "institutions": "投资者",
                "content": "问题一: 下游行业拆分?\n回复: 主要是白色家电、工业控制、新能源与汽车电子。",
                "url": "A1",
            }
        ],
    )

    text = a_stock.get_company_events("600360", date.today().isoformat())

    assert "东方财富 RPT_ORG_SURVEY" in text
    assert "## 机构调研 (1 组" in text
    assert "公告日 2026-12-09" in text
    assert "调研日 2026-12-08" in text
    assert "参与机构: 投资者（共1家）" in text
    assert "问题一: 下游行业拆分?" in text
    assert "回复: 主要是白色家电" in text


def test_company_events_falls_back_to_ths_hidden_qanda(monkeypatch):
    class FakePlaywrightClient:
        def company_events(self, code):
            return {
                "success": True,
                "data": {
                    "events": [{"date": "2026-12-09", "description": "公告"}],
                    "executive_changes": [],
                    "shareholder_changes": [],
                    "guarantees": [],
                    "violations": [],
                    "research_visits": [
                        {
                            "date": "2026-11-25",
                            "institution_count": 31,
                            "institutions": "公募: 嘉世基金；券商: 长城证券",
                            "content": "路演议程:\n交流的主要问题及公司回复概要:\n问: 下游行业拆分?\n答: 白电、工控。",
                        }
                    ],
                },
            }

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", FakePlaywrightClient
    )
    monkeypatch.setattr(
        a_stock, "_fetch_institution_research_em", lambda code, curr_date=None: None
    )

    text = a_stock.get_company_events("600360", date.today().isoformat())

    assert "同花顺F10 event.html（备用）" in text
    assert "东方财富机构调研接口不可用" in text
    assert "问: 下游行业拆分?" in text
    assert "答: 白电、工控。" in text


def test_company_events_warns_when_poisoned_snapshot_is_rejected(monkeypatch):
    class FakePlaywrightClient:
        def company_events(self, code):
            return {
                "success": True,
                "data": {"events": [], "research_visits": []},
            }

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", FakePlaywrightClient
    )
    monkeypatch.setattr(
        a_stock,
        "_fetch_institution_research_em",
        lambda code, curr_date=None: [
            {
                "notice_date": "2026-12-09",
                "institutions": "投资者",
                "content": "问答",
            }
        ],
    )

    text = a_stock.get_company_events("600360", date.today().isoformat())

    assert "F10 数据校验失败" in text
    assert "东方财富 RPT_ORG_SURVEY" in text
    assert "近期重要事件" not in text


def test_company_events_omits_undated_ths_research_for_historical(monkeypatch):
    class FakePlaywrightClient:
        def company_events(self, code):
            return {
                "success": True,
                "data": {
                    "events": [{"date": "2025-12-01", "description": "旧事件"}],
                    "executive_changes": [],
                    "shareholder_changes": [],
                    "guarantees": [],
                    "violations": [],
                    "research_visits": [
                        {
                            "date": "2025-12-01",
                            "institutions": "机构A",
                            "content": "未来才公告的问答",
                        }
                    ],
                },
            }

    monkeypatch.setattr(
        "playwright_service.client.PlaywrightClient", FakePlaywrightClient
    )
    monkeypatch.setattr(
        a_stock, "_fetch_institution_research_em", lambda code, curr_date=None: None
    )

    text = a_stock.get_company_events("600360", "2026-01-05")

    assert "旧事件" in text
    assert "机构A" not in text
    assert "未来才公告的问答" not in text
    assert "历史分析" in text
