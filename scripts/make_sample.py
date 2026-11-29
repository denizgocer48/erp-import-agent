"""Create a realistic, slightly messy BOM spreadsheet for demos and tests."""

import sys
from pathlib import Path

import pandas as pd

ROWS = [
    # Ana Ürün, Bileşen, Miktar, Birim, Açıklama
    ("KL-2000", "MT-1001", 1, "adet", "Kompresör"),
    ("KL-2000", "MT-1002", 1, "pcs", "Fan motoru"),
    ("KL-2000", "MT1003", "2,5", "mt", "Bakır boru - kod yazım hatası"),
    ("KL-2000", "MT-1005", 850, "gr", "R32 gaz, gram girilmiş"),
    ("KL-2000", "MT-1006", 1, "AD", "Evaporatör"),
    ("KL-2000", "MT-1008", 1, "AD", "Kontrol kartı"),
    ("KL-2000", "MT-1012", 0, "AD", "Vida - miktar sıfır"),
    ("KL-2000", "XX-9999", 1, "AD", "ERP'de olmayan kod"),
    ("KL-2000", "MT-1002", 1, "AD", "Tekrar eden satır"),
    ("KL-2100", "MT-1007", 1, "adet", "Kondenser"),
    ("KL-2100", "MT-1004", 3, "m", "Bakır boru 1/4"),
    ("KL-2100", "MT-1011", 1, "ad", "Gövde"),
]


def main(out: str = "data/sample_bom.xlsx") -> Path:
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(ROWS, columns=["Ana Ürün", "Bileşen", "Miktar", "Birim", "Açıklama"])
    df.to_excel(path, index=False)
    return path


if __name__ == "__main__":
    print(main(*sys.argv[1:]))
