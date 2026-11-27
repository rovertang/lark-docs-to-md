"""Re-read source values and compare the generated workbook, using only stdlib."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from download_docx_tree import FetchError, atomic_write_text
from sheet_to_xlsx import (
    NS, REL, TEMP, SheetReader, clean, col_name, dimension_map, merge_ranges,
    sheet_metadata, worksheet_names,
)

N = {"s": NS}


def decode_text(value):
    return re.sub(r"_x([0-9a-fA-F]{4})_", lambda m: chr(int(m.group(1), 16)), value)


def scalar(cell):
    kind = cell.get("t")
    if kind == "inlineStr":
        return decode_text("".join(node.text or "" for node in cell.findall("s:is//s:t", N)))
    value = cell.findtext("s:v", namespaces=N)
    if value is None:
        return None
    if kind == "b":
        return value == "1"
    if kind in ("str", "e"):
        return decode_text(value)
    return float(value)


def same_value(expected, actual, *, formula=False):
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) == type(actual) and expected == actual
    # The value-only endpoint may stringify a numeric formula cache, while
    # value,formula returns the underlying number. Preserve literal text cells.
    if formula and isinstance(expected, str) and isinstance(actual, (int, float)):
        try:
            expected = float(expected)
        except ValueError:
            return False
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return math.isclose(expected, actual, rel_tol=1e-9, abs_tol=1e-9)
    return clean(expected) == clean(actual)


def verify(url, xlsx, reader):
    workbook = reader.workbook(url)
    metadata = sheet_metadata(workbook)
    totals = dict(checked=0, mismatch=0, missing=0, unexpected=0, structural_problems=0)
    reports = []
    TEMP.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEMP) as scratch, zipfile.ZipFile(xlsx) as archive:
        book = ET.fromstring(archive.read("xl/workbook.xml"))
        worksheets = book.findall("s:sheets/s:sheet", N)
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target") for rel in rels}
        if len(worksheets) != len(metadata):
            totals["structural_problems"] += 1
        all_hidden = all(s.get("is_hidden") for s in metadata)
        for index, (meta, name) in enumerate(zip(metadata, worksheet_names(metadata))):
            report = dict(sheet=meta["sheet_name"], checked=0, mismatch=0, missing=0,
                          unexpected=0, structural_problems=[], examples=[])
            reports.append(report)
            issues = report["structural_problems"]
            if index >= len(worksheets):
                issues.append("Missing worksheet")
                totals["structural_problems"] += 1
                continue
            ws = worksheets[index]
            if ws.get("name") != name:
                issues.append("Worksheet name/order differs")
            hidden = bool(meta.get("is_hidden")) and not (all_hidden and index == 0)
            if (ws.get("state") == "hidden") != hidden:
                issues.append("Hidden state differs")
            target = targets[ws.get(f"{{{REL}}}id")]
            sheet = ET.fromstring(archive.read(target.lstrip("/") if target.startswith("/") else "xl/" + target))
            cells = sheet.findall("s:sheetData/s:row/s:c", N)
            values = {c.get("r"): scalar(c) for c in cells}
            formulas = {c.get("r") for c in cells if c.find("s:f", N) is not None}
            for row, col, cell in reader.cells(workbook["token"], meta["sheet_id"],
                                                meta["row_count"], meta["column_count"],
                                                Path(scratch), include="value"):
                expected = cell.get("value", "".join(part.get("text") or "" for part in cell.get("rich_text", [])))
                if expected is None or expected == "":
                    continue
                address = f"{col_name(col)}{row}"
                actual = values.pop(address, None)
                report["checked"] += 1
                kind = None
                if actual is None or actual == "":
                    kind = "missing"
                elif not same_value(expected, actual, formula=address in formulas):
                    kind = "mismatch"
                if kind:
                    report[kind] += 1
                    if len(report["examples"]) < 20:
                        report["examples"].append(dict(cell=address, expected=expected, actual=actual, kind=kind))
            # A rich-text-only cell may be represented as text by the exporter;
            # the value endpoint need not return that text. Count extras separately.
            report["unexpected"] = sum(v is not None and v != "" for v in values.values())
            info = reader.sheet_info(workbook["token"], meta["sheet_id"])
            if set(merge_ranges(info)) != {m.get("ref") for m in sheet.findall("s:mergeCells/s:mergeCell", N)}:
                issues.append("Merged ranges differ")
            pane = sheet.find("s:sheetViews/s:sheetView/s:pane", N)
            for axis, key in (("xSplit", "frozen_cols"), ("ySplit", "frozen_rows")):
                actual = int(float(pane.get(axis, 0))) if pane is not None else 0
                if actual != int(info.get(key, meta.get(key, 0)) or 0):
                    issues.append(f"{key} differs")
            columns = {}
            for col in sheet.findall("s:cols/s:col", N):
                for number in range(int(col.get("min")), int(col.get("max")) + 1):
                    columns[number] = col
            rows = {int(row.get("r")): row for row in sheet.findall("s:sheetData/s:row", N)}
            for axis, nodes, attr, scale in (("col", columns, "width", 1/7), ("row", rows, "ht", .75)):
                differences = 0
                for number, (pixels, hide) in dimension_map(info, axis).items():
                    node = nodes.get(number)
                    if node is None or (node.get("hidden", "0") == "1") != hide:
                        differences += 1
                    elif not hide:
                        expected = max(1, pixels*scale) if axis == "col" else pixels*scale
                        actual = float(node.get(attr, 0))
                        if abs(actual-expected) > max(expected, 1)*.1:
                            differences += 1
                if differences:
                    issues.append(f"{axis} dimension differences: {differences}")
            for key in ("checked", "mismatch", "missing", "unexpected"):
                totals[key] += report[key]
            totals["structural_problems"] += len(issues)
    return {"xlsx": str(xlsx), "totals": totals, "report": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--xlsx", type=Path, required=True)
    parser.add_argument("--as", dest="identity", choices=("user", "bot"), default="user")
    parser.add_argument("--lark-cli", default=os.environ.get("LARK_CLI", "lark-cli"))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    try:
        report = verify(args.url, args.xlsx, SheetReader(args.lark_cli, args.identity))
        destination = args.report or args.xlsx.parent / "verify-report.json"
        atomic_write_text(destination, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except (FetchError, OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        parser.exit(2, f"Verification failed: {exc}\n")
    print(json.dumps(report["totals"], ensure_ascii=False))
    return int(any(report["totals"][key] for key in ("mismatch", "missing", "unexpected", "structural_problems")))


if __name__ == "__main__":
    raise SystemExit(main())
