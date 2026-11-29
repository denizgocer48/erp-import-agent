"""MCP server: exposes the ERP lookups and the BOM check as tools any MCP client
(Claude Desktop, Claude Code, an IDE agent) can call.

    python -m erp_agent.mcp_server
"""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer

from .erp import MockERP
from .mapping import missing_required, rule_based_map
from .schema import BomLine
from .validation import coerce_row, validate

mcp = MCPServer("erp-import")
erp = MockERP(os.getenv("ERP_DB", "erp.db"))


@mcp.tool()
def search_materials(query: str) -> list[dict]:
    """Fuzzy-search ERP materials by code or description."""
    return erp.search_materials(query)


@mcp.tool()
def get_bom(parent_code: str) -> list[dict]:
    """Return the current bill of materials for a parent item."""
    return erp.bom_lines(parent_code.upper())


@mcp.tool()
def explode_bom(parent_code: str) -> list[dict]:
    """Multi-level bill of materials with cumulative quantities per unit of the parent."""
    return erp.explode(parent_code.upper())


@mcp.tool()
def where_used(code: str) -> list[str]:
    """Every product that contains this material directly or indirectly (impact analysis)."""
    return erp.where_used(code.upper())


@mcp.tool()
def check_bom_file(path: str) -> dict:
    """Validate a BOM spreadsheet against the ERP without writing anything."""
    import pandas as pd

    df = pd.read_excel(path, dtype=object).dropna(how="all")
    mapping = rule_based_map([str(c) for c in df.columns])
    if missing := missing_required(mapping):
        return {"ok": False, "missing_columns": missing}
    rows = df.where(pd.notna(df), None).to_dict(orient="records")
    lines = [coerce_row(i + 2, r, mapping) for i, r in enumerate(rows)]
    issues = validate(lines, erp)
    return {"ok": not issues, "rows": len(lines), "issues": [i.model_dump() for i in issues]}


if __name__ == "__main__":
    mcp.run()
