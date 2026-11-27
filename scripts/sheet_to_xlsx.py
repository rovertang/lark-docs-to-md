"""Read Feishu Sheets and reconstruct an OOXML workbook using the standard library."""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from download_docx_tree import (
    FetchError, _decode_json, _error_from_process, run_lark_cli, safe_filename, cli_error_details,
)

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
DRAW = "http://schemas.openxmlformats.org/drawingml/2006/main"
TEMP = Path(__file__).resolve().parent.parent / "temp"
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean(value):
    return CONTROL.sub("", str(value))


def element(parent, tag, **attrs):
    return ET.SubElement(parent, tag, {key: clean(value) for key, value in attrs.items()})


def root(tag, namespace=NS, **attrs):
    return ET.Element(tag, {"xmlns": namespace, **attrs})


def write_xml(archive, path, node):
    archive.writestr(path, ET.tostring(node, encoding="utf-8", xml_declaration=True))


def col_number(name):
    number = 0
    if isinstance(name, int):
        return name
    for letter in str(name).upper():
        if not "A" <= letter <= "Z":
            raise ValueError(f"Invalid column: {name}")
        number = number * 26 + ord(letter) - 64
    return number


def col_name(number):
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def bounds(address):
    match = re.fullmatch(r"([A-Z]+)(\d+)(?::([A-Z]+)(\d+))?", address.upper())
    if not match:
        raise ValueError(f"Invalid range: {address}")
    a, r, b, s = match.groups()
    return int(r), col_number(a), int(s or r), col_number(b or a)


def argb(color):
    if not color:
        return None
    color = str(color).strip()
    if re.fullmatch(r"#[0-9a-fA-F]{3}", color):
        color = "#" + "".join(c * 2 for c in color[1:])
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        return "FF" + color[1:].upper()
    match = re.match(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", color)
    if match and all(0 <= int(v) <= 255 for v in match.groups()):
        return "FF" + "".join(f"{int(v):02X}" for v in match.groups())
    return None


class SheetReader:
    def __init__(self, lark_cli="lark-cli", identity="user", timeout=120, retries=2):
        self.lark_cli = lark_cli
        self.identity = identity
        self.timeout = timeout
        self.retries = retries

    def read(self, args, cwd=None):
        for attempt in range(self.retries + 1):
            try:
                process = run_lark_cli(
                    [*args, "--as", self.identity, "--format", "json"],
                    lark_cli=self.lark_cli, timeout=self.timeout, cwd=cwd,
                )
                envelope = _decode_json(process.stdout)
                if process.returncode or (envelope and envelope.get("ok") is False):
                    error = _error_from_process(process)
                    if cli_error_details(process)["subtype"] == "missing_scope":
                        raise FetchError(f"{error}; python3 scripts/check_env.py --login --domain docs,wiki,drive,sheets",
                                         retryable=False)
                    if cli_error_details(process)["type"] == "config":
                        raise FetchError(str(error), retryable=False)
                    raise error
                if not envelope or not isinstance(envelope.get("data"), dict):
                    raise FetchError("Invalid Sheets response")
                return envelope["data"]
            except FetchError as exc:
                if not exc.retryable or attempt == self.retries:
                    raise
                time.sleep(min(2 ** attempt, 8))

    def workbook(self, url=None, token=None):
        return self.read(["sheets", "+workbook-info", *(
            ["--spreadsheet-token", token] if token else ["--url", url]
        )])

    def sheet_info(self, token, sheet_id):
        return self.read(["sheets", "+sheet-info", "--spreadsheet-token", token,
                          "--sheet-id", sheet_id, "--include",
                          "merges,row_heights,col_widths,hidden_rows,hidden_cols,frozen"])

    def cells(self, token, sheet_id, rows, cols, directory, include="value,formula,style,comment,data_validation"):
        def chunk(r1, c1, r2, c2):
            address = f"{col_name(c1)}{r1}:{col_name(c2)}{r2}"
            path = directory / "chunk.json"
            path.unlink(missing_ok=True)
            receipt = self.read(["sheets", "+cells-get", "--spreadsheet-token", token,
                                 "--sheet-id", sheet_id, "--range", address,
                                 "--include", include, "--max-chars", "20000000",
                                 "--output-path", "./chunk.json"], cwd=str(directory))
            if receipt.get("complete") is False:
                partial = True
            else:
                data = json.loads(path.read_text(encoding="utf-8"))
                partial = bool(data.get("has_more"))
            if partial:
                if r2 > r1:
                    mid = (r1 + r2) // 2
                    yield from chunk(r1, c1, mid, c2)
                    yield from chunk(mid + 1, c1, r2, c2)
                elif c2 > c1:
                    mid = (c1 + c2) // 2
                    yield from chunk(r1, c1, r2, mid)
                    yield from chunk(r1, mid + 1, r2, c2)
                else:
                    raise FetchError(f"Incomplete single cell {sheet_id}:{address}")
                return
            for block in data["ranges"]:
                start_row, start_col, _, _ = bounds((block.get("actual_range") or address).split("!")[-1])
                row_indices = block.get("row_indices") or range(start_row, start_row + len(block["cells"]))
                for row, values in zip(row_indices, block["cells"], strict=True):
                    if values is None:
                        continue
                    col_indices = block.get("col_indices") or range(start_col, start_col + len(values))
                    if len(values) > len(col_indices):
                        raise ValueError("Cell data exceeds column indices")
                    for col, cell in zip(col_indices, values):
                        if cell is not None and cell != {}:
                            yield int(row), col_number(col), cell

        for c1 in range(1, cols + 1, 6000):
            c2 = min(cols, c1 + 5999)
            step = max(1, 6000 // (c2 - c1 + 1))
            for r1 in range(1, rows + 1, step):
                yield from chunk(r1, c1, min(rows, r1 + step - 1), c2)

    def floats(self, token, sheet_id):
        data = self.read(["sheets", "+float-image-list", "--spreadsheet-token", token,
                          "--sheet-id", sheet_id])
        return [image for sheet in data.get("sheets", []) for image in sheet.get("float_images", [])]

    def media(self, token, directory, index):
        data = self.read(["docs", "+media-preview", "--token", token,
                          "--output", f"./media-{index}"], cwd=str(directory))
        path = (directory / data["saved_path"]).resolve()
        path.relative_to(directory.resolve())
        suffix = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif",
                  "image/bmp": "bmp", "image/tiff": "tiff"}.get(data.get("content_type"))
        if not suffix or not path.is_file() or path.stat().st_size == 0:
            raise ValueError("Unsupported or missing image preview")
        return path, suffix


class Styles:
    def __init__(self):
        self.xml = root("styleSheet")
        self.formats = element(self.xml, "numFmts")
        self.fonts = element(self.xml, "fonts")
        self.fills = element(self.xml, "fills")
        self.borders = element(self.xml, "borders")
        self.base = element(self.xml, "cellStyleXfs")
        self.xfs = element(self.xml, "cellXfs")
        self.names = element(self.xml, "cellStyles")
        element(self.names, "cellStyle", name="Normal", xfId=0, builtinId=0)
        font = element(self.fonts, "font")
        element(font, "sz", val=11)
        element(font, "name", val="Calibri")
        for pattern in ("none", "gray125"):
            element(element(self.fills, "fill"), "patternFill", patternType=pattern)
        border = element(self.borders, "border")
        for side in ("left", "right", "top", "bottom", "diagonal"):
            element(border, side)
        for collection in (self.base, self.xfs):
            element(collection, "xf", numFmtId=0, fontId=0, fillId=0, borderId=0, xfId=0)
        self.cache = {}
        self.num_ids = {}

    @staticmethod
    def intern(collection, node):
        encoded = ET.tostring(node)
        for index, existing in enumerate(collection):
            if ET.tostring(existing) == encoded:
                return index
        collection.append(node)
        return len(collection) - 1

    def style(self, cell, blank):
        style = cell.get("cell_styles") or {}
        borders = cell.get("border_styles") or {}
        if blank and not borders and not {k for k, v in style.items() if v and k != "font_size"}:
            return 0
        if not style and not borders:
            return 0
        key = json.dumps([style, borders], sort_keys=True, ensure_ascii=False)
        if key in self.cache:
            return self.cache[key]
        font = ET.Element("font")
        if style.get("font_weight") == "bold":
            element(font, "b")
        if style.get("font_style") == "italic":
            element(font, "i")
        if style.get("font_line") in ("line-through", "underline"):
            element(font, "strike" if style["font_line"] == "line-through" else "u")
        if color := argb(style.get("font_color")):
            element(font, "color", rgb=color)
        element(font, "sz", val=style.get("font_size") or 11)
        element(font, "name", val=style.get("font_family") or "Calibri")
        fill_id = 0
        if (color := argb(style.get("background_color"))) and color != "FFFFFFFF":
            fill = ET.Element("fill")
            pattern = element(fill, "patternFill", patternType="solid")
            element(pattern, "fgColor", rgb=color)
            element(pattern, "bgColor", indexed=64)
            fill_id = self.intern(self.fills, fill)
        border = ET.Element("border")
        for side in ("left", "right", "top", "bottom", "diagonal"):
            spec = borders.get(side) or {}
            edge = element(border, side)
            if spec and spec.get("style") != "none":
                weight = spec.get("weight", "thin")
                line = {"dashed": "dashed", "dotted": "dotted", "double": "double"}.get(
                    spec.get("style"), weight if weight in ("thin", "medium", "thick", "hair", "double", "dashed", "dotted") else "thin")
                edge.set("style", line)
                if color := argb(spec.get("color")):
                    element(edge, "color", rgb=color)
        fmt = style.get("number_format")
        fmt_id = 0
        if fmt and fmt != "General":
            if fmt not in self.num_ids:
                self.num_ids[fmt] = 164 + len(self.num_ids)
                element(self.formats, "numFmt", numFmtId=self.num_ids[fmt], formatCode=fmt)
            fmt_id = self.num_ids[fmt]
        xf = element(self.xfs, "xf", numFmtId=fmt_id, fontId=self.intern(self.fonts, font),
                     fillId=fill_id, borderId=self.intern(self.borders, border), xfId=0,
                     applyFont=1, applyFill=1, applyBorder=1, applyNumberFormat=1, applyAlignment=1)
        alignment = {}
        if style.get("horizontal_alignment") in ("left", "center", "right", "justify"):
            alignment["horizontal"] = style["horizontal_alignment"]
        if style.get("vertical_alignment") in ("top", "middle", "bottom"):
            alignment["vertical"] = style["vertical_alignment"].replace("middle", "center")
        if style.get("word_wrap") in ("auto-wrap", "wrap"):
            alignment["wrapText"] = 1
        if alignment:
            element(xf, "alignment", **alignment)
        self.cache[key] = len(self.xfs) - 1
        return self.cache[key]

    def finish(self):
        for part in self.xml:
            part.set("count", str(len(part)))
        return self.xml


def dimension_map(info, axis):
    is_row = axis == "row"
    result = {}
    convert = int if is_row else lambda value: int(value) if str(value).isdigit() else col_number(value)
    for group in info.get("row_heights" if is_row else "column_widths", []):
        first, _, last = str(group["rows" if is_row else "cols"]).partition(":")
        px = group.get("height" if is_row else "width")
        if px is not None:
            for index in range(convert(first), convert(last or first) + 1):
                result[index] = (float(px), float(px) <= (1 if is_row else 2))
    for group in info.get("hidden_rows" if is_row else "hidden_columns", []):
        span = group.get("rows" if is_row else "cols") if isinstance(group, dict) else str(group)
        if not span:
            continue
        first, _, last = span.partition(":")
        for index in range(convert(first), convert(last or first) + 1):
            result[index] = (result.get(index, (20 if is_row else 105, False))[0], True)
    return result


def excel_text(value):
    return re.sub(r"_x[0-9a-fA-F]{4}_", lambda m: "_x005F_" + m.group()[1:], clean(value)).replace("\r", "_x000D_")


def cell_xml(row_node, address, cell, styles):
    value = cell.get("value")
    formula = cell.get("formula")
    blank = value is None or value == ""
    style = styles.style(cell, blank and not formula)
    if blank and not formula and not style and not cell.get("note"):
        return
    node = element(row_node, "c", r=address)
    if style:
        node.set("s", str(style))
    if formula:
        element(node, "f").text = clean(formula).removeprefix("=")
    if value is None:
        return
    if isinstance(value, bool):
        node.set("t", "b")
        element(node, "v").text = "1" if value else "0"
    elif isinstance(value, (float, int)) and math.isfinite(value):
        element(node, "v").text = str(value)
    else:
        if formula:
            node.set("t", "str")
            element(node, "v").text = excel_text(value)
        else:
            node.set("t", "inlineStr")
            element(element(node, "is"), "t", **{"xml:space": "preserve"}).text = excel_text(value)


def merge_ranges(info):
    ranges = [item.get("range") if isinstance(item, dict) else item
              for item in info.get("merged_cells", [])]
    return [address for address in ranges if address and ":" in address
            and address.split(":")[0] != address.split(":")[1]]


def sheet_metadata(workbook):
    return sorted((sheet for sheet in workbook["sheets"] if sheet.get("resource_type", "sheet") == "sheet"),
                  key=lambda item: item.get("index", 0))


def worksheet_names(metadata):
    used = set()
    for meta in metadata:
        base = re.sub(r"[\[\]:*?/\\]", "_", clean(meta["sheet_name"])).strip("'")[:31].rstrip("'") or "Sheet"
        name, counter = base, 2
        while name.casefold() in used:
            suffix = f"_{counter}"
            name = base[:31-len(suffix)] + suffix
            counter += 1
        used.add(name.casefold())
        yield name


class WorkbookWriter:
    def __init__(self, archive, reader, directory, include_images):
        self.archive = archive
        self.reader = reader
        self.directory = directory
        self.include_images = include_images
        self.styles = Styles()
        self.types = root("Types", CT)
        self.workbook = root("workbook", **{"xmlns:r": REL})
        self.relationships = root("Relationships", PKG)
        self.media = {}
        self.image_failures = []
        self.image_count = 0
        self.warnings = []
        self.defaults = set()
        for ext, typ in (("rels", "application/vnd.openxmlformats-package.relationships+xml"),
                         ("xml", "application/xml"), ("vml", "application/vnd.openxmlformats-officedocument.vmlDrawing")):
            self.default(ext, typ)
        self.override("xl/workbook.xml", "spreadsheetml.sheet.main+xml")
        self.override("xl/styles.xml", "spreadsheetml.styles+xml")
        package = root("Relationships", PKG)
        self.relationship(package, "officeDocument", "xl/workbook.xml")
        write_xml(archive, "_rels/.rels", package)

    def default(self, ext, typ):
        if ext not in self.defaults:
            self.defaults.add(ext)
            element(self.types, "Default", Extension=ext, ContentType=typ)

    def override(self, path, typ):
        element(self.types, "Override", PartName="/" + path,
                ContentType="application/vnd.openxmlformats-officedocument." + typ)

    @staticmethod
    def relationship(parent, kind, target, external=False):
        rid = f"rId{len(parent) + 1}"
        rel = element(parent, "Relationship", Id=rid, Type=f"{REL}/{kind}", Target=target)
        if external:
            rel.set("TargetMode", "External")
        return rid

    def image(self, drawing, rels, image, sheet_id):
        token, row, col, width, height, dx, dy = image
        try:
            if token not in self.media:
                path, ext = self.reader.media(token, self.directory, len(self.media) + 1)
                name = f"image{len(self.media) + 1}.{ext}"
                self.archive.write(path, "xl/media/" + name)
                self.default(ext, "image/" + ext)
                self.media[token] = name
            rid = self.relationship(rels, "image", "../media/" + self.media[token])
        except (FetchError, OSError, ValueError, KeyError) as exc:
            self.image_failures.append({"sheet_id": sheet_id, "token": token,
                                        "cell": f"{col_name(col)}{row}", "error": str(exc),
                                        "reason": "media_download_failed"})
            return
        anchor = element(drawing, "xdr:oneCellAnchor")
        start = element(anchor, "xdr:from")
        for tag, value in (("col", col - 1), ("colOff", int(dx * 9525)),
                           ("row", row - 1), ("rowOff", int(dy * 9525))):
            element(start, "xdr:" + tag).text = str(value)
        size = {"cx": max(1, int(width * 9525)), "cy": max(1, int(height * 9525))}
        element(anchor, "xdr:ext", **size)
        pic = element(anchor, "xdr:pic")
        nv = element(pic, "xdr:nvPicPr")
        element(nv, "xdr:cNvPr", id=len(drawing), name=f"Image {len(drawing)}")
        element(nv, "xdr:cNvPicPr")
        fill = element(pic, "xdr:blipFill")
        element(fill, "a:blip", **{"r:embed": rid})
        element(element(fill, "a:stretch"), "a:fillRect")
        props = element(pic, "xdr:spPr")
        transform = element(props, "a:xfrm")
        element(transform, "a:off", x=0, y=0)
        element(transform, "a:ext", **size)
        element(element(props, "a:prstGeom", prst="rect"), "a:avLst")
        element(anchor, "xdr:clientData")
        self.image_count += 1

    def comments(self, number, notes, rels, sheet):
        comments = root("comments")
        element(element(comments, "authors"), "author").text = "Feishu"
        listing = element(comments, "commentList")
        vml = ET.Element("xml", {"xmlns:v": "urn:schemas-microsoft-com:vml",
                                "xmlns:o": "urn:schemas-microsoft-com:office:office",
                                "xmlns:x": "urn:schemas-microsoft-com:office:excel"})
        shape_type = element(vml, "v:shapetype", id="_x0000_t202", coordsize="21600,21600",
                             **{"o:spt": "202", "path": "m,l,21600r21600,l21600,xe"})
        element(shape_type, "v:stroke", joinstyle="miter")
        element(shape_type, "v:path", gradientshapeok="t", **{"o:connecttype": "rect"})
        for index, (address, note, row, col) in enumerate(notes, 1025):
            comment = element(listing, "comment", ref=address, authorId=0)
            element(element(comment, "text"), "t", **{"xml:space": "preserve"}).text = excel_text(note)
            shape = element(vml, "v:shape", id=f"_x0000_s{index}", type="#_x0000_t202",
                            style="position:absolute;width:144pt;height:79pt;visibility:hidden",
                            fillcolor="#ffffe1")
            element(shape, "v:fill", color2="#ffffe1")
            element(shape, "v:shadow", on="t", color="black", obscured="t")
            element(shape, "v:textbox", style="mso-direction-alt:auto")
            client = element(shape, "x:ClientData", ObjectType="Note")
            element(client, "x:MoveWithCells")
            element(client, "x:SizeWithCells")
            left = min(col, 16381)
            top = min(row-1, 1048570)
            element(client, "x:Anchor").text = f"{left}, 15, {top}, 2, {left+2}, 15, {top+4}, 4"
            element(client, "x:AutoFill").text = "False"
            element(client, "x:Row").text = str(row - 1)
            element(client, "x:Column").text = str(col - 1)
        path = f"xl/comments{number}.xml"
        write_xml(self.archive, path, comments)
        self.override(path, "spreadsheetml.comments+xml")
        self.relationship(rels, "comments", f"../comments{number}.xml")
        write_xml(self.archive, f"xl/drawings/vmlDrawing{number}.vml", vml)
        rid = self.relationship(rels, "vmlDrawing", f"../drawings/vmlDrawing{number}.vml")
        element(sheet, "legacyDrawing", **{"r:id": rid})

    def sheet(self, token, meta, name, hidden, number):
        sid = meta["sheet_id"]
        info = self.reader.sheet_info(token, sid)
        rows, cols = int(meta["row_count"]), int(meta["column_count"])
        if rows > 1048576 or cols > 16384:
            raise ValueError("Sheet exceeds Excel dimensions")
        row_dims, col_dims = dimension_map(info, "row"), dimension_map(info, "col")
        sheet = root("worksheet", **{"xmlns:r": REL})
        if color := argb(meta.get("tab_color")):
            element(element(sheet, "sheetPr"), "tabColor", rgb=color)
        views = element(sheet, "sheetViews")
        view = element(views, "sheetView", workbookViewId=0)
        fr = int(info.get("frozen_rows", meta.get("frozen_rows", 0)) or 0)
        fc = int(info.get("frozen_cols", meta.get("frozen_cols", 0)) or 0)
        if fr or fc:
            element(view, "pane", xSplit=fc, ySplit=fr, topLeftCell=f"{col_name(fc+1)}{fr+1}",
                    activePane="bottomRight" if fr and fc else "bottomLeft" if fr else "topRight",
                    state="frozen")
        element(sheet, "sheetFormatPr", defaultRowHeight=15, defaultColWidth=15)
        if col_dims:
            column_list = element(sheet, "cols")
            for col, (px, hide) in sorted(col_dims.items()):
                element(column_list, "col", min=col, max=col, width=8 if px <= 2 else max(1, round(px/7, 2)),
                        customWidth=1, hidden=int(hide))
        data = element(sheet, "sheetData")
        rels = root("Relationships", PKG)
        row_nodes = {}
        notes, links, validations, images = [], [], [], []
        count = 0
        for row, col, cell in self.reader.cells(token, sid, rows, cols, self.directory):
            address = f"{col_name(col)}{row}"
            if row not in row_nodes:
                row_nodes[row] = ET.Element("row", {"r": str(row)})
            rich = cell.get("rich_text") or []
            cell = dict(cell)
            if "value" not in cell and rich and not cell.get("formula"):
                cell["value"] = "".join(part.get("text") or "" for part in rich)
            if isinstance(cell.get("note"), dict):
                cell["note"] = cell["note"].get("text", "")
            cell_xml(row_nodes[row], address, cell, self.styles)
            value = cell.get("value")
            if value is not None and value != "":
                count += 1
            if cell.get("note"):
                notes.append((address, cell["note"], row, col))
            link = next((part for part in rich if part.get("type") in ("link", "mention") and part.get("link")), None)
            if link and link.get("text") == value:
                links.append((address, link["link"]))
            validation = cell.get("data_validation") or {}
            if validation.get("type") == "list" and validation.get("items"):
                items = [str(item) for item in validation["items"]]
                formula = '"' + ",".join(items) + '"'
                if len(formula) <= 255 and all(not any(ch in item for ch in ',"\n\r') for item in items):
                    validations.append((address, formula))
                else:
                    self.warnings.append(f"{name}!{address}: dropdown too complex for inline Excel validation")
            if self.include_images:
                for part in rich:
                    if part.get("type") != "embed-image":
                        continue
                    if not part.get("image_token"):
                        self.image_failures.append({"sheet_id": sid, "cell": address,
                                                    "reason": "missing_image_token", "error": "Missing image token"})
                        continue
                    width, height = part.get("image_width") or 100, part.get("image_height") or 100
                    col_px = col_dims.get(col, (105, False))[0]
                    row_px = row_dims.get(row, (20, False))[0]
                    if row not in row_dims and height > row_px:
                        row_px = min(60, height + 6)
                        row_dims[row] = (row_px, False)
                    scale = max(0.01, min(1, (col_px-6)/width, (row_px-6)/height))
                    images.append((part["image_token"], row, col, width*scale, height*scale, 3, 3))
        for row, (px, hide) in row_dims.items():
            node = row_nodes.setdefault(row, ET.Element("row", {"r": str(row)}))
            node.set("hidden", str(int(hide)))
            if px > 1:
                node.attrib.update(ht=str(round(px * .75, 2)), customHeight="1")
        for row, node in sorted(row_nodes.items()):
            if len(node) or row in row_dims:
                node[:] = sorted(node, key=lambda c: col_number(re.match(r"[A-Z]+", c.get("r")).group()))
                data.append(node)
        merges = merge_ranges(info)
        if merges:
            merge_list = element(sheet, "mergeCells", count=len(merges))
            for address in merges:
                element(merge_list, "mergeCell", ref=address)
        if validations:
            listing = element(sheet, "dataValidations", count=len(validations))
            for address, formula in validations:
                validation = element(listing, "dataValidation", type="list", sqref=address, allowBlank=1)
                element(validation, "formula1").text = clean(formula)
        if links:
            listing = element(sheet, "hyperlinks")
            for address, link in links:
                rid = self.relationship(rels, "hyperlink", link, external=True)
                element(listing, "hyperlink", ref=address, **{"r:id": rid})
        if self.include_images:
            try:
                floating = self.reader.floats(token, sid)
            except FetchError as exc:
                floating = []
                self.image_failures.append({"sheet_id": sid, "reason": "float_image_list_failed",
                                            "error": str(exc)})
            for image in floating:
                pos, size, offset = image.get("position") or {}, image.get("size") or {}, image.get("offset") or {}
                try:
                    if not image.get("image_token"):
                        raise ValueError("Missing image token")
                    images.append((image["image_token"], int(pos["row"])+1, col_number(pos["col"]),
                                   size.get("width") or 200, size.get("height") or 200,
                                   offset.get("col_offset") or 0, offset.get("row_offset") or 0))
                except (KeyError, TypeError, ValueError) as exc:
                    self.image_failures.append({"sheet_id": sid, "token": image.get("image_token"),
                                                "reason": "invalid_float_image", "error": str(exc)})
        if images:
            drawing = ET.Element("xdr:wsDr", {"xmlns:xdr": XDR, "xmlns:a": DRAW, "xmlns:r": REL})
            draw_rels = root("Relationships", PKG)
            for image in images:
                self.image(drawing, draw_rels, image, sid)
            if len(drawing):
                path = f"xl/drawings/drawing{number}.xml"
                write_xml(self.archive, path, drawing)
                self.override(path, "drawing+xml")
                write_xml(self.archive, f"xl/drawings/_rels/drawing{number}.xml.rels", draw_rels)
                rid = self.relationship(rels, "drawing", f"../drawings/drawing{number}.xml")
                element(sheet, "drawing", **{"r:id": rid})
        if notes:
            self.comments(number, notes, rels, sheet)
        path = f"xl/worksheets/sheet{number}.xml"
        write_xml(self.archive, path, sheet)
        self.override(path, "spreadsheetml.worksheet+xml")
        if len(rels):
            write_xml(self.archive, f"xl/worksheets/_rels/sheet{number}.xml.rels", rels)
        rid = self.relationship(self.relationships, "worksheet", f"worksheets/sheet{number}.xml")
        for key in ("chart_count", "pivot_table_count"):
            if meta.get(key):
                self.warnings.append(f"{name}: {key}={meta[key]} omitted")
        return {"sheet_id": sid, "sheet_name": meta["sheet_name"], "workbook_sheet": name,
                "hidden": hidden, "source_hidden": bool(meta.get("is_hidden")),
                "rows": rows, "cols": cols, "cells": count, "merges": len(merges)}, rid

    def write(self, workbook):
        metadata = sheet_metadata(workbook)
        if not metadata:
            raise ValueError("Workbook has no sheets")
        all_hidden = all(item.get("is_hidden") for item in metadata)
        if all_hidden:
            self.warnings.append("All source sheets hidden; first sheet made visible")
        views = element(self.workbook, "bookViews")
        first_visible = next((i for i, item in enumerate(metadata) if not item.get("is_hidden")), 0)
        element(views, "workbookView", activeTab=first_visible)
        listing = element(self.workbook, "sheets")
        records = []
        for number, (meta, name) in enumerate(zip(metadata, worksheet_names(metadata)), 1):
            hidden = bool(meta.get("is_hidden")) and not (all_hidden and number == 1)
            record, rid = self.sheet(workbook["token"], meta, name, hidden, number)
            element(listing, "sheet", name=name, sheetId=number, state="hidden" if hidden else "visible",
                    **{"r:id": rid})
            records.append(record)
        element(self.workbook, "calcPr", fullCalcOnLoad=1)
        self.relationship(self.relationships, "styles", "styles.xml")
        write_xml(self.archive, "xl/styles.xml", self.styles.finish())
        write_xml(self.archive, "xl/workbook.xml", self.workbook)
        write_xml(self.archive, "xl/_rels/workbook.xml.rels", self.relationships)
        write_xml(self.archive, "[Content_Types].xml", self.types)
        return records


def export_sheet_to_xlsx(url, output_dir, *, lark_cli="lark-cli", identity="user",
                         timeout=120, retries=2, include_images=True, token=None,
                         destination=None, workbook=None):
    reader = SheetReader(lark_cli, identity, timeout, retries)
    workbook = workbook or reader.workbook(url, token)
    title = workbook.get("title") or workbook["token"]
    destination = destination or output_dir / Path(safe_filename(title)).with_suffix(".xlsx")
    destination.parent.mkdir(parents=True, exist_ok=True)
    TEMP.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TEMP) as work:
        directory = Path(work)
        fd, temp_name = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
        os.close(fd)
        try:
            with zipfile.ZipFile(temp_name, "w", zipfile.ZIP_DEFLATED) as archive:
                writer = WorkbookWriter(archive, reader, directory, include_images)
                records = writer.write(workbook)
            os.replace(temp_name, destination)
        finally:
            Path(temp_name).unlink(missing_ok=True)
    return {"title": title, "file": destination.relative_to(output_dir).as_posix(),
            "format": "xlsx", "sheets": records, "image_downloaded_count": writer.image_count,
            "image_failures": writer.image_failures, "warnings": writer.warnings,
            "images": [], "document_id": workbook["token"]}
