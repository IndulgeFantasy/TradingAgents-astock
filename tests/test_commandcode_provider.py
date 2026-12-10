"""commandcode provider 注册与能力解析测试。

新增供应商（#commandcode）：OpenAI 兼容通道 + 默认 base_url
https://api.commandcode.ai/provider/v1 + COMMANDCODE_API_KEY 环境变量，
模型 ID 形如 ``deepseek/deepseek-v4-flash``（带厂商前缀）。
"""

import os

import pytest

from tradingagents.llm_clients.capabilities import get_capabilities
from tradingagents.llm_clients.factory import create_llm_client
from tradingagents.llm_clients.model_catalog import MODEL_OPTIONS, get_known_models
from tradingagents.llm_clients.openai_client import OpenAIClient, _PROVIDER_CONFIG


def test_commandcode_in_model_catalog():
    assert "commandcode" in MODEL_OPTIONS
    for mode in ("quick", "deep"):
        options = MODEL_OPTIONS["commandcode"][mode]
        assert any(v == "deepseek/deepseek-v4-flash" for _, v in options)
        assert any(v == "custom" for _, v in options)


def test_commandcode_listed_in_known_models():
    assert "commandcode" in get_known_models()


def test_commandcode_registered_in_factory(monkeypatch):
    """commandcode 必须走 OpenAI 兼容通道并带上默认 base_url。"""
    from tradingagents.llm_clients import factory as f
    from tradingagents.llm_clients import openai_client as oc

    seen = {}

    class FakeClient:
        def __init__(self, model, base_url, provider, **kwargs):
            seen["base_url"] = base_url
            seen["provider"] = provider

        def get_llm(self, **kwargs):
            return object()

    monkeypatch.setattr(oc, "OpenAIClient", FakeClient)
    client = f.create_llm_client("commandcode", "deepseek/deepseek-v4-flash")
    client.get_llm()

    # 未显式传 base_url 时 factory 透传 None，默认端点由 OpenAIClient 内部解析
    # （见 test_commandcode_base_url_and_key 对真实客户端 openai_api_base 的断言）。
    assert seen["provider"] == "commandcode"
    assert seen["base_url"] is None


def test_provider_config_defaults():
    assert _PROVIDER_CONFIG["commandcode"] == (
        "https://api.commandcode.ai/provider/v1",
        "COMMANDCODE_API_KEY",
    )


def test_commandcode_uses_openai_client():
    client = create_llm_client("commandcode", "deepseek/deepseek-v4-flash")
    assert isinstance(client, OpenAIClient)


def test_commandcode_base_url_and_key(monkeypatch):
    """未显式传 base_url 时用 provider 默认端点；Key 读 COMMANDCODE_API_KEY。"""
    monkeypatch.setenv("COMMANDCODE_API_KEY", "sk-test-123")
    client = create_llm_client("commandcode", "deepseek/deepseek-v4-flash")
    llm = client.get_llm()
    assert llm.openai_api_base == "https://api.commandcode.ai/provider/v1"
    assert llm.openai_api_key.get_secret_value() == "sk-test-123"


def test_commandcode_missing_key_raises(monkeypatch):
    monkeypatch.delenv("COMMANDCODE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    client = create_llm_client("commandcode", "deepseek/deepseek-v4-flash")
    with pytest.raises(RuntimeError, match="COMMANDCODE_API_KEY"):
        client.get_llm()


def test_deepseek_prefixed_model_capabilities():
    """deepseek/ 前缀的模型 ID 命中 V4 行为：thinking 往返、不接受 tool_choice。"""
    caps = get_capabilities("deepseek/deepseek-v4-flash")
    assert caps.requires_reasoning_content_roundtrip
    assert not caps.supports_tool_choice


def test_model_catalog_unique_value_hint():
    """get_known_models 只收集值集合，commandcode 的 ID 应带厂商前缀。"""
    known = get_known_models()["commandcode"]
    assert "deepseek/deepseek-v4-flash" in known
    assert "custom" in known
