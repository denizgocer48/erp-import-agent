"""Target ERP schema for a bill-of-materials (BOM) line and the vocabulary used to map messy Excel files onto it."""

from __future__ import annotations

from pydantic import BaseModel, Field

# Fields every BOM line must have after mapping.
REQUIRED_FIELDS = ["parent_code", "component_code", "quantity", "unit"]
OPTIONAL_FIELDS = ["position", "description"]
ALL_FIELDS = REQUIRED_FIELDS + OPTIONAL_FIELDS

# Header aliases seen in real-world spreadsheets (English + Turkish).
# Deterministic matching runs first; the LLM is only asked about headers left over.
HEADER_ALIASES: dict[str, list[str]] = {
    "parent_code": ["parent", "parent code", "parent item", "ana urun", "ana ürün", "ust kod", "üst kod", "mamul kodu", "mamul"],
    "component_code": ["component", "component code", "child", "bilesen", "bileşen", "alt kod", "malzeme kodu", "malzeme"],
    "quantity": ["qty", "quantity", "miktar", "adet miktari", "kullanim miktari", "kullanım miktarı"],
    "unit": ["unit", "uom", "birim", "olcu birimi", "ölçü birimi"],
    "position": ["pos", "position", "sira", "sıra", "kalem no"],
    "description": ["desc", "description", "aciklama", "açıklama", "not"],
}

# ERP unit codes and the spellings people actually type.
UNIT_SYNONYMS: dict[str, str] = {
    "ad": "AD", "adet": "AD", "pcs": "AD", "pc": "AD", "piece": "AD", "ea": "AD",
    "kg": "KG", "kilo": "KG", "kilogram": "KG",
    "g": "G", "gr": "G", "gram": "G",
    "m": "M", "mt": "M", "metre": "M", "meter": "M",
    "m2": "M2", "m²": "M2",
    "lt": "LT", "l": "LT", "litre": "LT", "liter": "LT",
}
ALLOWED_UNITS = sorted(set(UNIT_SYNONYMS.values()))


class BomLine(BaseModel):
    row: int = Field(description="1-based row number in the source Excel file")
    parent_code: str | None = None
    component_code: str | None = None
    quantity: float | None = None
    unit: str | None = None
    position: str | None = None
    description: str | None = None


class Issue(BaseModel):
    row: int
    field: str
    code: str  # machine-readable, e.g. UNKNOWN_MATERIAL
    message: str


class Fix(BaseModel):
    row: int = Field(description="Row number the fix applies to")
    field: str = Field(description="One of: parent_code, component_code, quantity, unit")
    new_value: str = Field(description="Corrected value")
    reason: str = Field(description="Short justification, e.g. which ERP record it matches")
