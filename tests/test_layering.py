"""Architecture guards for the data / agent / entry-point layers."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def test_dataflows_does_not_import_agents():
    offenders = []
    for path in (ROOT / "tradingagents" / "dataflows").glob("*.py"):
        for module in _imported_modules(path):
            if module == "tradingagents.agents" or module.startswith(
                "tradingagents.agents."
            ):
                offenders.append(f"{path.name}: {module}")
    assert offenders == []


def test_web_does_not_import_cli():
    offenders = []
    for path in (ROOT / "web").rglob("*.py"):
        for module in _imported_modules(path):
            if module == "cli" or module.startswith("cli."):
                offenders.append(f"{path.relative_to(ROOT)}: {module}")
    assert offenders == []


def test_compute_does_not_import_agents_dataflows_or_models():
    offenders = []
    for path in (ROOT / "tradingagents" / "compute").glob("*.py"):
        for module in _imported_modules(path):
            if (
                module == "tradingagents.agents"
                or module.startswith("tradingagents.agents.")
                or module == "tradingagents.dataflows"
                or module.startswith("tradingagents.dataflows.")
                or module.startswith("langchain")
            ):
                offenders.append(f"{path.name}: {module}")
    assert offenders == []


def test_graph_has_no_wildcard_agent_import():
    for name in ("setup.py", "trading_graph.py"):
        source = (ROOT / "tradingagents" / "graph" / name).read_text(
            encoding="utf-8"
        )
        assert "from tradingagents.agents import *" not in source, name
