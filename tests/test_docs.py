"""The README diagram is hand-written for readability; this keeps it honest."""

import re
from pathlib import Path

from erp_agent import MockERP, build_graph

README = Path(__file__).resolve().parents[1] / "README.md"
# "a[label] -->|text| b" or "a -.-> b", one edge per line
EDGE = re.compile(r"^[ \t]*(\w+)[^-\n]*?-[-.]+>(?:\|[^|\n]*\|)?[ \t]*(\w+)", re.M)


def test_readme_diagram_matches_graph():
    block = README.read_text(encoding="utf-8").split("```mermaid", 1)[1].split("```", 1)[0]
    documented = set(EDGE.findall(block))
    actual = {(e.source, e.target) for e in build_graph(MockERP(":memory:")).get_graph().edges}
    assert documented == actual, f"missing in README: {actual - documented}, extra: {documented - actual}"
