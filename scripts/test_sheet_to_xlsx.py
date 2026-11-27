import base64
import argparse
import random
import struct
import time
import zlib
import json
import subprocess
import sys
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from download_docx_tree import download_tree, parse_document_url
from download_wiki_space import assign_layout, export_sheet
from sheet_to_xlsx import TEMP, SheetReader, bounds, col_name, NS, XDR
from test_download_wiki_space import make_context, make_node
from verify_xlsx_vs_feishu import verify, same_value

URL = "https://tenant.feishu.cn/sheets/Fixture"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jJH8AAAAASUVORK5CYII=")
BOOK = {"token": "Fixture", "title": "测试工作簿", "sheets": [
    {"sheet_id": str(i), "sheet_name": name, "index": i, "row_count": 5, "column_count": 4,
     "is_hidden": i == 2, "tab_color": "#f14ba9", "resource_type": "sheet"}
    for i, name in enumerate(("声音&设置", "可见表", "隐藏表"))
]}
STRUCT = {"merged_cells": [{"range": "A4:B4"}], "frozen_rows": 1, "frozen_cols": 1,
          "column_widths": [{"cols": "A:A", "width": 140}, {"cols": "C:C", "width": 0}],
          "row_heights": [{"rows": "1:1", "height": 48}, {"rows": "5:5", "height": 0}],
          "hidden_columns": ["D"], "hidden_rows": [3]}
CELLS = {
    (1, 1): {"value": 1.25, "cell_styles": {"font_weight": "bold", "background_color": "rgb(255,255,0)",
                                            "font_color": "#123456", "word_wrap": "auto-wrap",
                                            "number_format": "0.00", "vertical_alignment": "middle"},
             "border_styles": {"bottom": {"style": "solid", "weight": "thin", "color": "#010203"}}},
    (1, 2): {"value": 2},
    (2, 1): {"value": 3.25, "formula": "=A1+B1", "note": {"text": "批注&说明"}},
    (2, 2): {"value": "链接", "rich_text": [{"type": "link", "text": "链接", "link": "https://example.org/?a=1&b=2"}]},
    (2, 3): {"value": "Y", "data_validation": {"type": "list", "items": ["Y", "N"]}},
    (3, 1): {"value": "长文本\n换行 & < >\x0b", "cell_styles": {"word_wrap": "auto-wrap"}},
    (4, 1): {"value": "合并"},
    (4, 3): {"rich_text": [{"type": "embed-image", "image_token": "inline", "image_width": 50, "image_height": 30}]},
    (5, 1): {"value": True},
}


class FakeCLI:
    def __init__(self, book=BOOK, cells=CELLS, split=False):
        self.book, self.cells, self.split = book, cells, split
        self.calls = []
        self.ranges = []

    def __call__(self, args, *, cwd=None, **kwargs):
        self.calls.append(args)
        action = args[1]
        if action == "+node-get":
            data = {"node": {"obj_type": "sheet", "obj_token": "Fixture"}}
        elif action == "+workbook-info":
            data = self.book
        elif action == "+sheet-info":
            data = STRUCT
        elif action == "+cells-get":
            r1, c1, r2, c2 = bounds(args[args.index("--range")+1])
            self.ranges.append((r2-r1+1)*(c2-c1+1))
            incomplete = self.split and r2-r1 >= 2
            rows = list(range(r1, r2+1))
            cols = list(range(c1, c2+1))
            payload = {"has_more": incomplete, "ranges": [{
                "row_indices": rows, "col_indices": [col_name(c) for c in cols],
                "cells": [[self.cells.get((r,c), {}) for c in cols] for r in rows]}]}
            Path(cwd, "chunk.json").write_text(json.dumps(payload))
            data = {"complete": not incomplete or r1 % 2 == 0}
        elif action == "+float-image-list":
            data = {"sheets": [{"float_images": [{"image_token": "float", "position": {"row": 0, "col": "B"},
                    "size": {"width": 40, "height": 30}, "offset": {"col_offset": 2, "row_offset": 3}}]}]}
        elif action == "+media-preview":
            Path(cwd, "preview.png").write_bytes(PNG)
            data = {"saved_path": "preview.png", "content_type": "image/png"}
        elif action == "+csv-get":
            data = {"annotated_csv": "a,b\n1,2\n"}
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data": data}), "")


class SheetTests(unittest.TestCase):
    def setUp(self):
        TEMP.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=TEMP)
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_formula_value_only_numeric_strings(self):
        self.assertTrue(same_value("1", 1.0, formula=True))
        self.assertTrue(same_value("1.0000000001", 1.0, formula=True))
        self.assertFalse(same_value("01", 1.0))
        self.assertFalse(same_value("2", 1.0, formula=True))

    def test_single_and_verify(self):
        cli = FakeCLI(split=True)
        with patch("sheet_to_xlsx.run_lark_cli", cli):
            result = download_tree(URL, self.path, retries=0)
            self.assertTrue(result["complete"])
            self.assertEqual(result["sheet_count"], 3)
            self.assertEqual(result["sheet_image_count"], 6)
            xlsx = self.path / "Fixture" / result["documents"][0]["file"]
            report = verify(URL, xlsx, SheetReader(retries=0))
        self.assertEqual(report["totals"], dict(checked=24, mismatch=0, missing=0, unexpected=0, structural_problems=0))
        with zipfile.ZipFile(xlsx) as z:
            self.assertIsNone(z.testzip())
            for name in z.namelist():
                if name.endswith((".xml", ".rels", ".vml")):
                    ET.fromstring(z.read(name))
            sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
            ns = {"s": NS}
            self.assertEqual(sheet.findtext("s:sheetData/s:row/s:c[@r='A2']/s:f", namespaces=ns), "A1+B1")
            self.assertEqual(sheet.findtext("s:sheetData/s:row/s:c[@r='A2']/s:v", namespaces=ns), "3.25")
            self.assertEqual(sheet.findtext("s:dataValidations/s:dataValidation/s:formula1", namespaces=ns), '"Y,N"')
            self.assertIsNotNone(sheet.find("s:hyperlinks/s:hyperlink", ns))
            self.assertIn("批注&说明", "".join(ET.fromstring(z.read("xl/comments1.xml")).itertext()))
            styles = ET.fromstring(z.read("xl/styles.xml"))
            self.assertIsNotNone(styles.find("s:fonts/s:font/s:b", ns))
            self.assertIsNotNone(styles.find("s:fills/s:fill/s:patternFill/s:fgColor[@rgb='FFFFFF00']", ns))
            self.assertIsNotNone(styles.find("s:borders/s:border/s:bottom[@style='thin']", ns))
            drawing = ET.fromstring(z.read("xl/drawings/drawing1.xml"))
            self.assertEqual(len(drawing.findall(f"{{{XDR}}}oneCellAnchor")), 2)
            self.assertEqual(len([n for n in z.namelist() if n.startswith("xl/media/")]), 2)
        self.assertTrue(all(n <= 6000 for n in cli.ranges))
        self.assertTrue(any(n < 20 for n in cli.ranges))

    def test_wiki_both_and_csv(self):
        cli = FakeCLI()
        for fmt in ("xlsx", "csv", "both"):
            ctx = make_context(self.path / fmt, sheet_format=fmt, no_sheet_images=True)
            node = make_node("wiki", "表格", obj_type="sheet", obj_token="Fixture")
            assign_layout([node], ctx=ctx)
            with patch("sheet_to_xlsx.run_lark_cli", cli), patch("download_wiki_space.run_lark_cli", cli):
                result = export_sheet(node, ctx)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["format"], fmt)
            self.assertEqual(len(result["files"]), {"xlsx": 1, "csv": 2, "both": 3}[fmt])
            for file in result["files"]:
                if file.endswith(".csv"):
                    self.assertEqual((ctx.output_dir / file).read_text(), "a,b\n1,2\n")
        self.assertFalse(any(a[1] == "+media-preview" for a in cli.calls))

    def test_wiki_url_and_failure(self):
        cli = FakeCLI()
        with patch("download_docx_tree.run_lark_cli", cli), patch("sheet_to_xlsx.run_lark_cli", cli):
            result = download_tree("https://tenant.feishu.cn/wiki/Wiki", self.path, no_sheet_images=True)
        self.assertTrue(result["complete"])
        self.assertEqual(result["documents"][0]["type"], "sheet")
        self.assertEqual(parse_document_url(URL)[0], "sheet")
        error = subprocess.CompletedProcess([], 1, '{"ok":false,"error":{"type":"config","message":"not configured"}}', "")
        with patch("sheet_to_xlsx.run_lark_cli", return_value=error):
            result = download_tree(URL, self.path, retries=0)
        self.assertFalse(result["complete"])
        self.assertEqual(result["failures"][0]["reason"], "sheet_export_failed")

    @unittest.skipIf(os.name == "nt", "Executable fixture uses a POSIX shebang")
    def test_cli_subprocess(self):
        fake = self.path / "fake-lark-cli"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import sys, os\n"
            f"sys.path.insert(0, {str(Path(__file__).parent.resolve())!r})\n"
            "from test_sheet_to_xlsx import FakeCLI\n"
            "result = FakeCLI()(sys.argv[1:], cwd=os.getcwd())\n"
            "print(result.stdout)\n",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        script = Path(__file__).with_name("download_docx_tree.py")
        result = subprocess.run([sys.executable, str(script), URL, "-o", str(self.path),
                                 "--lark-cli", str(fake), "--sheet-format", "both", "--retries", "0"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sheets=3 sheet_images=6", result.stdout)
        manifest = json.loads((self.path / "Fixture" / "_download-manifest.json").read_text())
        self.assertEqual(len(manifest["documents"][0]["files"]), 3)

    def test_image_failure_and_all_hidden(self):
        book = dict(BOOK, sheets=[dict(sheet, is_hidden=True) for sheet in BOOK["sheets"]])
        cli = FakeCLI(book)
        def failing_media(args, **kwargs):
            if args[1] == "+media-preview":
                return subprocess.CompletedProcess(args, 1, '{"ok":false,"error":{"type":"authorization","message":"denied"}}', "")
            return cli(args, **kwargs)
        with patch("sheet_to_xlsx.run_lark_cli", failing_media):
            result = download_tree(URL, self.path, retries=0)
        self.assertFalse(result["complete"])
        self.assertEqual(result["image_failed_count"], 6)
        self.assertFalse(result["documents"][0]["sheets"][0]["hidden"])
        self.assertTrue(result["documents"][0]["sheets"][1]["hidden"])

    def test_large_blocks(self):
        book = dict(BOOK, sheets=[dict(BOOK["sheets"][0], row_count=325, column_count=36)])
        cli = FakeCLI(book)
        with patch("sheet_to_xlsx.run_lark_cli", cli):
            result = download_tree(URL, self.path, no_sheet_images=True)
        self.assertTrue(result["complete"])
        self.assertGreater(len(cli.ranges), 1)
        self.assertLessEqual(max(cli.ranges), 6000)


def benchmark(output):
    """Deterministic local 42-sheet workload, independent of real account permissions."""
    book = dict(BOOK, title="42子表性能测试", sheets=[
        dict(BOOK["sheets"][0], sheet_id=str(index), sheet_name=f"子表&{index+1}", index=index,
             row_count=50, column_count=8, is_hidden=index >= 40)
        for index in range(42)
    ])
    cells = {(r, c): {"value": r*100+c if c % 2 else f"第{r}行 第{c}列 样式测试\n& < >",
                       "cell_styles": {"font_size": 10, "font_weight": "bold",
                                       "background_color": "#ffcc00", "word_wrap": "auto-wrap"}}
             for r in range(1, 46) for c in range(1, 9) if (r, c) != (4, 2)}
    cli = FakeCLI(book, cells)

    def png(token):
        # Valid RGB PNG with deterministic, poorly compressible 150 KiB payload.
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        rand = random.Random(token)
        pixels = b"".join(b"\0" + rand.randbytes(320*3) for _ in range(160))
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, 160, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))

    def realistic_cli(args, *, cwd=None, **kwargs):
        if args[1] == "+media-preview":
            token = args[args.index("--token")+1]
            Path(cwd, "preview.png").write_bytes(png(token))
            data = {"saved_path": "preview.png", "content_type": "image/png"}
            return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data": data}), "")
        if "--sheet-id" in args:
            sid = args[args.index("--sheet-id")+1]
            if args[1] == "+cells-get":
                cli.cells = dict(cells)
                cli.cells[(46, 1)] = {"rich_text": [{"type": "embed-image", "image_token": "inline"+sid,
                                                    "image_width": 320, "image_height": 160}]}
            elif args[1] == "+float-image-list":
                images = [{"image_token": "float"+sid, "position": {"row": 0, "col": "B"},
                           "size": {"width": 320, "height": 160}}] if int(sid) < 25 else []
                return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data":
                    {"sheets": [{"float_images": images}]}}), "")
        return cli(args, cwd=cwd, **kwargs)

    output.mkdir(parents=True, exist_ok=True)
    with patch("sheet_to_xlsx.run_lark_cli", realistic_cli):
        start = time.perf_counter()
        manifest = download_tree(URL, output, retries=0)
        elapsed = time.perf_counter() - start
        assert manifest["complete"]
        xlsx = output / "Fixture" / manifest["documents"][0]["file"]
        report = verify(URL, xlsx, SheetReader(retries=0))
    result = {"elapsed_seconds": elapsed, "size_bytes": xlsx.stat().st_size,
              "sheets": manifest["sheet_count"], "images": manifest["sheet_image_count"],
              "verification": report["totals"]}
    (xlsx.parent / "verify-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    (xlsx.parent / "benchmark.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False))
    assert result["sheets"] == 42 and result["images"] == 67
    assert result["size_bytes"] < 30_000_000 and elapsed < 180
    assert all(report["totals"][k] == 0 for k in ("missing", "mismatch", "unexpected", "structural_problems"))


if __name__ == "__main__":
    if "--benchmark" in sys.argv:
        parser = argparse.ArgumentParser()
        parser.add_argument("--benchmark", type=Path, required=True)
        benchmark(parser.parse_args().benchmark.resolve())
    else:
        unittest.main()
