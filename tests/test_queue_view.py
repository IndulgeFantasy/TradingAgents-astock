"""Frontend queue panel controls (clear, stop, retry)."""

from __future__ import annotations

import importlib
import sys
import types

import pytest


class _Rerun(Exception):
    pass


class _Context:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _Column(_Context):
    def __init__(self, fake_st):
        self.fake_st = fake_st

    def markdown(self, text, *args, **kwargs):
        self.fake_st.markdowns.append(str(text))

    def button(self, label, **kwargs):
        return self.fake_st.button(label, **kwargs)


class _FakeStreamlit:
    def __init__(self):
        self.buttons = []
        self.button_returns = {}
        self.markdowns = []
        self.captions = []
        self.warnings = []
        self.progresses = []
        self.session_state = {}

    def markdown(self, text, *args, **kwargs):
        self.markdowns.append(str(text))

    def caption(self, text, *args, **kwargs):
        self.captions.append(str(text))

    def progress(self, value, text=""):
        self.progresses.append((value, text))

    def button(self, label, **kwargs):
        self.buttons.append({"label": label, **kwargs})
        return self.button_returns.get(str(kwargs.get("key")), False)

    def columns(self, spec):
        count = len(spec) if isinstance(spec, list) else int(spec)
        return [_Column(self) for _ in range(count)]

    def warning(self, text, *args, **kwargs):
        self.warnings.append(str(text))

    def rerun(self):
        raise _Rerun()


def _load_queue_view(monkeypatch, fake_st):
    streamlit_stub = types.ModuleType("streamlit")
    for name in (
        "button",
        "caption",
        "columns",
        "markdown",
        "progress",
        "rerun",
        "session_state",
        "warning",
    ):
        setattr(streamlit_stub, name, getattr(fake_st, name))
    monkeypatch.setitem(sys.modules, "streamlit", streamlit_stub)
    sys.modules.pop("web.components.queue_view", None)
    return importlib.import_module("web.components.queue_view")


def test_stopped_queue_shows_clear_button_and_hides_retry_for_cancelled(monkeypatch):
    fake_st = _FakeStreamlit()
    view = _load_queue_view(monkeypatch, fake_st)
    from web import analysis_queue as queue

    cleared = []
    monkeypatch.setattr(queue, "is_queue_active", lambda: False)
    monkeypatch.setattr(queue, "clear_queue", lambda: cleared.append(True) or True)
    fake_st.button_returns["queue_clear"] = True
    state = {
        "status": "stopped",
        "items": [
            {"id": "item-1", "ticker": "600050", "status": "cancelled"},
            {"id": "item-2", "ticker": "600519", "status": "completed"},
        ],
    }

    with pytest.raises(_Rerun):
        view.render_queue_panel(state)

    assert cleared == [True]
    labels = [button["label"] for button in fake_st.buttons]
    assert "清除队列" in labels
    assert "重试" not in labels
    assert any("已停止" in caption for caption in fake_st.captions)


def test_active_queue_shows_stop_buttons_and_error_retry(monkeypatch):
    fake_st = _FakeStreamlit()
    view = _load_queue_view(monkeypatch, fake_st)
    from web import analysis_queue as queue

    monkeypatch.setattr(queue, "is_queue_active", lambda: True)
    state = {
        "status": "running",
        "items": [
            {"id": "item-1", "ticker": "600050", "status": "running"},
            {"id": "item-2", "ticker": "600519", "status": "error", "error": "boom"},
        ],
    }

    view.render_queue_panel(state)

    stop_current = next(
        button for button in fake_st.buttons if button["key"] == "queue_stop_current"
    )
    assert stop_current.get("disabled") is False
    assert any(button["key"] == "queue_retry_item-2" for button in fake_st.buttons)


def test_stop_all_button_invokes_stop_queue_and_reruns(monkeypatch):
    fake_st = _FakeStreamlit()
    view = _load_queue_view(monkeypatch, fake_st)
    from web import analysis_queue as queue

    stopped = []
    monkeypatch.setattr(queue, "is_queue_active", lambda: True)
    monkeypatch.setattr(queue, "stop_queue", lambda: stopped.append("all") or True)
    fake_st.button_returns["queue_stop_all"] = True
    state = {
        "status": "running",
        "items": [{"id": "item-1", "ticker": "600050", "status": "running"}],
    }

    with pytest.raises(_Rerun):
        view.render_queue_panel(state)

    assert stopped == ["all"]


def test_active_queue_disables_stop_current_between_items(monkeypatch):
    fake_st = _FakeStreamlit()
    view = _load_queue_view(monkeypatch, fake_st)
    from web import analysis_queue as queue

    monkeypatch.setattr(queue, "is_queue_active", lambda: True)
    state = {
        "status": "running",
        "items": [
            {"id": "item-1", "ticker": "600050", "status": "completed"},
            {"id": "item-2", "ticker": "600519", "status": "pending"},
        ],
    }

    view.render_queue_panel(state)

    stop_current = next(
        button for button in fake_st.buttons if button["key"] == "queue_stop_current"
    )
    assert stop_current.get("disabled") is True
