"""WxPusher notification config, formatting and delivery."""

from __future__ import annotations

import logging
import os

import pytest

from tradingagents.notifications import dispatcher, wxpuser


@pytest.fixture(autouse=True)
def clear_wxpusher_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("WXPUSHER_"):
            monkeypatch.delenv(key, raising=False)


class _FakeResponse:
    def __init__(self, payload=None, error=None):
        self.payload = payload or {}
        self.error = error
        self.raised = False

    def raise_for_status(self):
        if self.error:
            raise self.error
        self.raised = True

    def json(self):
        return self.payload


def _decision() -> str:
    return (
        "**Rating**: Underweight\n\n"
        "**Absolute Rating**: Underweight\n\n"
        "**Relative Rating (20d)**: Underperform\n\n"
        "**Position Rating (20d)**: Underweight\n\n"
        "**Position Action (20d)**: Trim / 0.5–0.7x\n\n"
        "**Position Rating (60d)**: Underweight\n\n"
        "**Position Action (60d)**: Trim / 0.5x\n\n"
        "**Investment Thesis**: 盈利底未确认，估值缺乏安全垫。\n"
    )


def test_config_parsing_and_safe_status():
    cfg = wxpuser.WxPusherConfig.from_env(
        {
            "WXPUSHER_APP_TOKEN": "AT_secret_token",
            "WXPUSHER_UIDS": "UID_a, UID_b UID_a",
            "WXPUSHER_TOPIC_IDS": "123, bad, 456",
            "WXPUSHER_CONTENT_TYPE": "markdown",
            "WXPUSHER_PUSH_ON": "success,error",
            "WXPUSHER_BATCH_SUMMARY": "false",
            "WXPUSHER_TIMEOUT": "5",
            "WXPUSHER_PUBLIC_URL": "https://example.com/report",
        }
    )
    assert cfg.configured is True
    assert cfg.uids == ("UID_a", "UID_b")
    assert cfg.topic_ids == (123, 456)
    assert cfg.content_type == 3
    assert cfg.push_on == frozenset({"success", "error"})
    assert cfg.batch_summary is False
    assert cfg.timeout == 5.0
    assert cfg.public_url == "https://example.com/report"
    status = cfg.status_dict()
    assert status["configured"] is True
    assert "AT_secret_token" not in str(status)
    assert "UID_a" not in str(status)

    disabled = wxpuser.WxPusherConfig.from_env({"WXPUSHER_APP_TOKEN": "AT_x"})
    assert disabled.configured is False


def test_client_sends_expected_payload_and_hides_token(monkeypatch, caplog):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse({"code": 1000, "success": True})

    monkeypatch.setattr(wxpuser.requests, "post", fake_post)
    cfg = wxpuser.WxPusherConfig.from_env(
        {
            "WXPUSHER_APP_TOKEN": "AT_secret_token",
            "WXPUSHER_UIDS": "UID_a",
            "WXPUSHER_TOPIC_IDS": "123",
            "WXPUSHER_TIMEOUT": "3",
            "WXPUSHER_PUBLIC_URL": "https://example.com/report",
        }
    )
    client = wxpuser.WxPusherClient(cfg)
    with caplog.at_level(logging.INFO):
        assert client.send("hello", "summary", cfg.public_url) is True
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == wxpuser.DEFAULT_WXPUSHER_ENDPOINT
    assert kwargs["timeout"] == 3.0
    payload = kwargs["json"]
    assert payload["appToken"] == "AT_secret_token"
    assert payload["content"] == "hello"
    assert payload["summary"] == "summary"
    assert payload["contentType"] == 3
    assert payload["uids"] == ["UID_a"]
    assert payload["topicIds"] == [123]
    assert payload["url"] == "https://example.com/report"
    assert "AT_secret_token" not in caplog.text


def test_client_failure_and_exception_are_non_fatal(monkeypatch, caplog):
    monkeypatch.setattr(
        wxpuser.requests,
        "post",
        lambda *a, **k: _FakeResponse({"code": 1001, "success": False, "msg": "bad"}),
    )
    cfg = wxpuser.WxPusherConfig.from_env(
        {"WXPUSHER_APP_TOKEN": "AT_x", "WXPUSHER_UIDS": "UID_a"}
    )
    assert wxpuser.WxPusherClient(cfg).send("hello") is False
    assert "WxPusher 推送失败" in caplog.text

    monkeypatch.setattr(
        wxpuser.requests,
        "post",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timeout")),
    )
    assert wxpuser.WxPusherClient(cfg).send("hello") is False


def test_format_analysis_message_and_error():
    state = {
        "final_trade_decision": _decision(),
        "quality_conflicts": [{"kind": "metric_conflict"}],
        "missing_data_tasks": [{"tool_name": "get_market_context"}],
    }
    note = dispatcher.build_analysis_notification(
        "600050",
        "2026-12-20",
        state,
        signal="Underweight",
        session_id="sess-1",
    )
    content, summary = dispatcher.format_analysis_message(note)
    assert "600050" in content and "2026-12-20" in content
    assert "综合评级" in content and "Underweight" in content
    assert "20日仓位" in content and "Trim" in content
    assert "60日仓位" in content
    assert "冲突 1 项；缺失 1 项" in content
    assert "核心观点" in content
    assert summary == "600050 | 2026-12-20 | Underweight"

    error_content, error_summary = dispatcher.format_analysis_message(
        dispatcher.AnalysisNotification(
            ticker="600050",
            trade_date="2026-12-20",
            status="error",
            error="LLM quota exceeded",
        )
    )
    assert "分析失败" in error_content and "LLM quota exceeded" in error_content
    assert "分析失败" in error_summary


def test_notify_analysis_respects_push_on_and_sends(monkeypatch):
    calls = []
    monkeypatch.setattr(
        wxpuser.requests,
        "post",
        lambda url, **kwargs: calls.append(kwargs["json"])
        or _FakeResponse({"code": 1000, "success": True}),
    )
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", "AT_x")
    monkeypatch.setenv("WXPUSHER_UIDS", "UID_a")
    monkeypatch.setenv("WXPUSHER_PUSH_ON", "success")
    monkeypatch.setattr(dispatcher, "_lookup_stock_name_safe", lambda ticker: "测试股票")
    state = {"final_trade_decision": _decision()}
    assert dispatcher.notify_analysis_result(
        "600050", "2026-12-20", state, signal="Underweight"
    ) is True
    assert len(calls) == 1
    assert "分析完成" in calls[0]["content"]
    assert calls[0]["summary"] == "600050 测试股票 | 2026-12-20 | Underweight"
    assert dispatcher.notify_analysis_result(
        "600050", "2026-12-20", None, status="error", error="boom"
    ) is False
    assert len(calls) == 1

    monkeypatch.setenv("WXPUSHER_PUSH_ON", "success,error")
    assert dispatcher.notify_analysis_result(
        "600050", "2026-12-20", None, status="error", error="boom"
    ) is True
    assert len(calls) == 2
    assert "分析失败" in calls[1]["content"]


def test_notify_queue_summary(monkeypatch):
    calls = []
    monkeypatch.setattr(
        wxpuser.requests,
        "post",
        lambda url, **kwargs: calls.append(kwargs["json"])
        or _FakeResponse({"code": 1000, "success": True}),
    )
    state = {
        "status": "completed",
        "items": [
            {"ticker": "002479", "status": "completed", "signal": "Hold"},
            {"ticker": "600360", "status": "completed", "signal": "Underweight"},
        ],
    }
    cfg = wxpuser.WxPusherConfig.from_env(
        {
            "WXPUSHER_APP_TOKEN": "AT_x",
            "WXPUSHER_UIDS": "UID_a",
            "WXPUSHER_BATCH_SUMMARY": "true",
        }
    )
    assert dispatcher.notify_queue_summary(state, config=cfg) is True
    assert len(calls) == 1
    assert "批量分析队列完成" in calls[0]["content"]
    assert "002479：Hold" in calls[0]["content"]
    assert "600360：Underweight" in calls[0]["content"]

    no_summary = wxpuser.WxPusherConfig.from_env(
        {
            "WXPUSHER_APP_TOKEN": "AT_x",
            "WXPUSHER_UIDS": "UID_a",
            "WXPUSHER_BATCH_SUMMARY": "false",
        }
    )
    assert dispatcher.notify_queue_summary(state, config=no_summary) is False


def test_cli_notify_test_command(monkeypatch):
    from typer.testing import CliRunner

    from cli.main import app

    monkeypatch.setattr(
        wxpuser,
        "send_test_message",
        lambda: {"sent": True, "configured": True, "error": ""},
    )
    result = CliRunner().invoke(app, ["notify", "test", "--json"])
    assert result.exit_code == 0
    assert '"sent": true' in result.stdout


def test_notification_title_includes_stock_name_from_state_or_lookup(monkeypatch):
    calls = []
    monkeypatch.setattr(
        wxpuser.requests,
        "post",
        lambda url, **kwargs: calls.append(kwargs["json"])
        or _FakeResponse({"code": 1000, "success": True}),
    )
    monkeypatch.setenv("WXPUSHER_APP_TOKEN", "AT_x")
    monkeypatch.setenv("WXPUSHER_UIDS", "UID_a")
    monkeypatch.setenv("WXPUSHER_PUSH_ON", "success")
    monkeypatch.setattr(dispatcher, "_lookup_stock_name_safe", lambda ticker: "回退名称")

    state = {
        "final_trade_decision": _decision(),
        "market_report": "# 600050 中国联通 技术面分析报告",
    }
    note = dispatcher.build_analysis_notification(
        "600050", "2026-12-20", state, signal="Underweight"
    )
    assert note.stock_name == "中国联通"
    content, summary = dispatcher.format_analysis_message(note)
    assert "600050 中国联通" in content
    assert summary == "600050 中国联通 | 2026-12-20 | Underweight"

    # No name in state -> notify_analysis_result fills it via the safe lookup.
    assert dispatcher.notify_analysis_result(
        "600050",
        "2026-12-20",
        {"final_trade_decision": _decision()},
        signal="Underweight",
    ) is True
    assert calls[-1]["summary"] == "600050 回退名称 | 2026-12-20 | Underweight"
    assert "600050 回退名称" in calls[-1]["content"]


def test_lookup_stock_name_uses_tencent_quote(monkeypatch):
    from tradingagents.dataflows import a_stock

    monkeypatch.setattr(a_stock, "_code_to_name", None)
    a_stock._clear_quote_cache()
    monkeypatch.setattr(
        a_stock,
        "_tencent_quote_raw",
        lambda codes, timeout=10: {"600050": {"name": "中国联通"}},
    )
    assert a_stock.lookup_stock_name("600050") == "中国联通"
    assert a_stock.lookup_stock_name("not-a-code") == ""
