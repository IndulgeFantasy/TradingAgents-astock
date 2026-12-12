"""Cross-process-safe atomic write helpers."""

from __future__ import annotations

from tradingagents.utils.atomic_io import replace_with_retry, temp_path_for


def test_temp_path_is_unique_and_sibling(tmp_path):
    target = tmp_path / "cache.json"
    first = temp_path_for(target)
    second = temp_path_for(target)

    assert first != second
    assert first.parent == target.parent
    assert second.parent == target.parent
    assert first.name.endswith(".tmp")


def test_replace_with_retry_moves_the_file(tmp_path):
    target = tmp_path / "cache.json"
    tmp = temp_path_for(target)
    tmp.write_text("ok", encoding="utf-8")

    replace_with_retry(tmp, target)

    assert target.read_text(encoding="utf-8") == "ok"
    assert not tmp.exists()
