"""Session archive: create, append, list, resume metadata and delete."""

from __future__ import annotations

import json

import pytest

from tradingagents.events import EventEmitter, EventType
from tradingagents.sessions import SessionStore


def test_create_append_summary_and_delete(tmp_path):
    store = SessionStore(tmp_path)
    info = store.create(
        "600519",
        "2026-12-08",
        analysts=["market", "news"],
        provider="opencodego",
        quick_model="deepseek-v4-flash",
        deep_model="deepseek-v4-flash",
        depth=2,
        config={
            "llm_provider": "opencodego",
            "quick_think_llm": "deepseek-v4-flash",
            "deep_think_llm": "deepseek-v4-flash",
            "api_key": "must-not-be-archived",
        },
    )

    assert info.path.exists()
    emitter = EventEmitter(info.id, store=store, start_seq=info.next_seq)
    emitter.emit(EventType.ANALYSIS_STARTED, ticker="600519")
    emitter.emit(EventType.ANALYSIS_COMPLETED, signal="Buy")

    summary = store.summary(info.id)
    assert summary["ticker"] == "600519"
    assert summary["trade_date"] == "2026-12-08"
    assert summary["status"] == "completed"
    assert summary["next_seq"] == 4
    assert summary["analysts"] == ["market", "news"]
    assert "must-not-be-archived" not in json.dumps(
        store.load(info.id), ensure_ascii=False
    )

    listed = store.list()
    assert [item["id"] for item in listed] == [info.id]
    assert store.latest(ticker="600519")["id"] == info.id
    assert store.delete(info.id)
    assert store.summary(info.id) is None
    assert not store.delete(info.id)


def test_resume_uses_existing_archive_not_a_new_started_event(tmp_path):
    store = SessionStore(tmp_path)
    info = store.create("000001", "2026-12-08", analysts=["market"])
    emitter = EventEmitter(info.id, store=store, start_seq=info.next_seq)
    emitter.emit(EventType.ANALYSIS_FAILED, error="boom")

    summary = store.summary(info.id)
    assert summary["status"] == "failed"
    assert summary["next_seq"] == 3
    # A resumed emitter continues the sequence rather than duplicating seq 1.
    resumed = EventEmitter(info.id, store=store, start_seq=summary["next_seq"])
    event = resumed.emit(EventType.ANALYSIS_STARTED)
    assert event["seq"] == 3


def test_invalid_session_id_is_rejected(tmp_path):
    store = SessionStore(tmp_path)
    with pytest.raises(ValueError):
        store.path("../escape")
    with pytest.raises(ValueError):
        store.create("600519", "2026-12-08", analysts=[], session_id="../escape")
