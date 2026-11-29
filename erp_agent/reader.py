"""Reading the source spreadsheet: Excel, or CSV as exported by ERPs and Excel on Turkish Windows
(semicolon separated, cp1254, decimal comma)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

CSV_ENCODINGS = ("utf-8-sig", "cp1254", "latin-1")


def read_table(path: str | Path) -> tuple[list[str], list[dict]]:
    """Return (headers, rows) with empty rows dropped and missing cells as None. Values stay as text
    or numbers exactly as given; cleaning them is the job of validation.coerce_row."""
    path = Path(path)
    if path.suffix.lower() in (".csv", ".txt"):
        df = None
        for enc in CSV_ENCODINGS:
            try:
                # sep=None lets pandas sniff ',' ';' or tab; dtype=object keeps "2,5" as text.
                df = pd.read_csv(path, sep=None, engine="python", dtype=object, encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        if df is None:
            raise ValueError(f"could not decode {path.name} as {CSV_ENCODINGS}")
    else:
        df = pd.read_excel(path, dtype=object)
    df = df.dropna(how="all")
    headers = [str(c).strip() for c in df.columns]
    df.columns = headers
    return headers, df.where(pd.notna(df), None).to_dict(orient="records")
