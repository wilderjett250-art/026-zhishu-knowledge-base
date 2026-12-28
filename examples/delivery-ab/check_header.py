"""Read-only header check for the generated night-sync workbooks, not a general XLSX parser."""

import sys
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def check_header(path):
    """Reject mismatched headers before the desktop Excel test. Input: trusted local fixture."""
    with ZipFile(path) as book:
        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
        table = ElementTree.fromstring(book.read("xl/tables/table1.xml"))
        if table.get("ref") != "B7:H15" or table.get("displayName") != "NightSync":
            raise ValueError("预期 NightSync 表覆盖 B7:H15")
        names = [c.get("name") for c in table.iter(NS + "tableColumn")]
        if len(names) != 7 or len(set(names)) != 7 or not all(names):
            raise ValueError("内部列名数量或唯一性不符")
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            xml = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
            strings = ["".join(s.itertext()) for s in xml.iter(NS + "si")]
        for col, name in zip("BCDEFGH", names, strict=True):
            ref = f"{col}7"
            cell = sheet.find(f".//{NS}c[@r='{ref}']")
            if cell is None:
                raise ValueError(f"{ref}: 表头缺失")
            value = cell.findtext(NS + "v")
            if cell.get("t") == "s":
                value = strings[int(value)]
            elif cell.get("t") == "inlineStr":
                value = "".join(cell.itertext())
            if value != name:
                raise ValueError(f"{ref}: 工作表与表格内部列名不一致")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("python check_header.py A/sync.xlsx B/sync.xlsx")
    for arg in sys.argv[1:]:
        check_header(Path(arg))
        print(Path(arg).name, "表头一致")
