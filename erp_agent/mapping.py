"""Column mapping: deterministic aliases first, LLM only for what is left."""

from __future__ import annotations

import difflib
import re

from pydantic import BaseModel, Field

from .schema import ALL_FIELDS, HEADER_ALIASES, REQUIRED_FIELDS


def _norm(h: str) -> str:
    h = str(h).strip().lower()
    h = h.translate(str.maketrans("ıİşŞğĞüÜöÖçÇ", "iissgguuoocc"))
    return re.sub(r"[^a-z0-9 ]+", " ", h).strip()


_ALIAS_INDEX = {_norm(a): field for field, aliases in HEADER_ALIASES.items() for a in aliases + [field]}


def rule_based_map(headers: list[str]) -> dict[str, str]:
    """Return {target_field: excel_header} for every header we can match with confidence."""
    mapping: dict[str, str] = {}
    for h in headers:
        n = _norm(h)
        field = _ALIAS_INDEX.get(n)
        if field is None:
            close = difflib.get_close_matches(n, list(_ALIAS_INDEX), n=1, cutoff=0.85)
            field = _ALIAS_INDEX[close[0]] if close else None
        if field and field not in mapping:
            mapping[field] = h
    return mapping


class ColumnMapping(BaseModel):
    """Map ERP target fields to Excel headers. Leave a field out if no header fits."""
    mapping: dict[str, str] = Field(description="target field -> exact Excel header text")


MAP_PROMPT = """You map spreadsheet columns onto an ERP bill-of-materials import.
Target fields: {fields}
Still unmapped (required ones matter most): {missing}
Headers not used yet: {headers}
First rows of the sheet:
{sample}

Return only mappings you are confident about, using the exact header text."""


def llm_map(llm, headers: list[str], sample_rows: list[dict], already: dict[str, str],
            usage: dict | None = None) -> dict[str, str]:
    missing = [f for f in ALL_FIELDS if f not in already]
    free_headers = [h for h in headers if h not in already.values()]
    if not missing or not free_headers:
        return {}
    prompt = MAP_PROMPT.format(fields=ALL_FIELDS, missing=missing, headers=free_headers, sample=sample_rows[:5])
    out = llm.with_structured_output(ColumnMapping, include_raw=True).invoke(prompt)
    if usage is not None:
        from .llm import record_usage

        record_usage(usage, llm, out.get("raw"))
    result: ColumnMapping | None = out.get("parsed")
    if result is None:  # model answered but not in the schema; treat as "no confident mapping"
        return {}
    # Guardrail: accept only real fields and real, unused headers.
    return {f: h for f, h in result.mapping.items() if f in missing and h in free_headers}


def missing_required(mapping: dict[str, str]) -> list[str]:
    return [f for f in REQUIRED_FIELDS if f not in mapping]
