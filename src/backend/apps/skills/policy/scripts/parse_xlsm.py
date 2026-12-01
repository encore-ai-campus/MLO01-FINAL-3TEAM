"""Extract visible worksheet values and their Excel addresses without executing VBA."""
import posixpath
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from io import BytesIO

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries

from .document import HEADER, DocumentError, Sections, article_level, clause_column, read_xml, set_heading

MAIN = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
MAX_GRID = 500_000
NUMBER_FORMAT = re.compile(r'(?P<prefix>[^0#]*)(?P<digits>[#0,]+(?:\.[0#]+)?)(?P<suffix>[^0#]*)')


@dataclass
class SheetLayout:
    rows: int
    columns: int
    hidden_rows: set
    hidden_columns: set
    formulas: set
    merges: dict
    tables: dict
    cost: int


@dataclass
class CellValue:
    text: str
    last_row: int
    last_column: int
    anchor: str


def relationships(archive, part):
    directory, name = posixpath.split(part)
    rels = posixpath.join(directory, "_rels", name + ".rels")
    if rels not in archive.namelist():
        return {}
    output = {}
    for item in read_xml(archive, rels):
        if item.get("TargetMode") == "External":
            continue
        target = posixpath.normpath(posixpath.join(directory, item.attrib["Target"])).lstrip("/")
        output[item.attrib["Id"]] = (item.attrib["Type"].rsplit("/", 1)[-1], target)
    return output


def shown(flag):
    return flag not in {"1", "true"}


def sheet_layout(archive, path, name, budget):
    root = read_xml(archive, path)
    if root.tag != M + "worksheet":
        raise DocumentError("XLSM 워크시트 구조를 확인해 주세요.")
    hidden_rows, hidden_cols, formulas = set(), set(), set()
    for group in root.iterfind(f"{M}cols/{M}col"):
        if not shown(group.get("hidden")) or float(group.get("width", 1)) == 0:
            first, last = int(group.attrib["min"]), int(group.attrib["max"])
            if not 1 <= first <= last <= 16384:
                raise DocumentError("시트의 숨긴 열 범위를 확인해 주세요.")
            hidden_cols.update(range(first, last + 1))
    max_row = max_col = row_no = 0
    for row in root.iterfind(f"{M}sheetData/{M}row"):
        row_no = int(row.get("r", row_no + 1))
        if not shown(row.get("hidden")) or float(row.get("ht", 1)) == 0:
            hidden_rows.add(row_no)
            continue
        col = 0
        for cell in row.iterfind(M + "c"):
            ref = cell.get("r")
            coord_row, col = coordinate_to_tuple(ref) if ref else (row_no, col + 1)
            if col in hidden_cols:
                continue
            if coord_row != row_no or not 1 <= col <= 16384 or not 1 <= row_no <= 1048576:
                raise DocumentError("시트의 셀 주소를 확인해 주세요.")
            max_row, max_col = max(max_row, row_no), max(max_col, col)
            if cell.find(M + "f") is not None:
                formulas.add((row_no, col))
    merges = {}
    area = 0
    for item in root.iterfind(f"{M}mergeCells/{M}mergeCell"):
        c1, r1, c2, r2 = range_boundaries(item.attrib["ref"])
        if not (1 <= c1 <= c2 <= 16384 and 1 <= r1 <= r2 <= 1048576):
            raise DocumentError("시트의 병합 범위를 확인해 주세요.")
        if r1 in hidden_rows or c1 in hidden_cols:
            continue
        max_row, max_col = max(max_row, r2), max(max_col, c2)
        area += (r2 - r1 + 1) * (c2 - c1 + 1)
        merges[(r1, c1)] = (r2, c2)
    cost = max_row * max_col + area
    if cost > budget:
        raise DocumentError(f"'{name}' 시트의 셀 범위가 너무 큽니다. 규정 영역만 새 통합 문서에 복사해 주세요.")
    headers = {}
    rels = relationships(archive, path)
    for table in root.iterfind(f"{M}tableParts/{M}tablePart"):
        kind, target = rels[table.attrib[REL]]
        if kind == "table":
            definition = read_xml(archive, target)
            if definition.get("headerRowCount", "1") != "0":
                c1, r1, c2, r2 = range_boundaries(definition.attrib["ref"])
                headers.setdefault(r1, []).append((c1, c2, r2))
    return SheetLayout(max_row, max_col, hidden_rows, hidden_cols, formulas, merges, headers, cost)


def numeric_text(value, fmt, location):
    if fmt.lower() == "general":
        return str(value)
    # Cover common policy units and percentages. Never silently drop a custom unit or scale.
    pattern = re.sub(r'\[\$([^\]-]*)-[\da-fA-F]+\]', r'\1', fmt)
    match = NUMBER_FORMAT.fullmatch(pattern) if len(pattern) <= 255 else None
    if match:
        def literal(s):
            return re.sub(r'"([^"]*)"|\\(.)', lambda m: m[1] if m[1] is not None else m[2], s)
        before, after = literal(match["prefix"]), literal(match["suffix"])
        if (re.fullmatch(r'[\s₩$€£가-힣]*', before) and re.fullmatch(r'[%\s₩$€£가-힣]*', after)
                and not match["digits"].endswith(",")):
            # Quoted or escaped percent signs are literal units, not scaling instructions.
            percent = re.sub(r'"[^"]*"|\\.', '', match["suffix"]).count("%")
            number = Decimal(str(value)).scaleb(2 * percent)
            digits, _, places = match["digits"].partition(".")
            with localcontext() as decimal_context:
                decimal_context.rounding = ROUND_HALF_UP
                rendered = format(number, f"{',' if ',' in digits else ''}.{len(places)}f")
            if places.endswith("#"):
                integer, dot, fraction = rendered.partition(".")
                fraction = fraction.rstrip("0").ljust(len(places.rstrip("#")), "0")
                rendered = integer + (dot + fraction if fraction else "")
            if digits.count("0") > 1 and "," not in digits:
                sign = "-" if rendered.startswith("-") else ""
                integer, dot, fraction = rendered.lstrip("-").partition(".")
                rendered = sign + integer.zfill(digits.count("0")) + dot + fraction
            return before + rendered + after
    raise DocumentError(f"{location}의 숫자 표시 형식을 해석할 수 없습니다. 표시된 값과 단위를 텍스트로 저장해 주세요.")


def display(cell, location, formula):
    value = cell.value
    if cell.data_type == "e" or (formula and value is None):
        raise DocumentError(f"{location}의 계산 결과가 비어 있거나 오류입니다. Excel에서 다시 계산해 저장하거나 값으로 붙여 넣어 주세요.")
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (int, float)):
        return numeric_text(value, cell.number_format, location)
    return " ".join(str(value).splitlines()).strip() if value is not None else ""


def worksheet_sections(sheet, layout, result):
    carry, labels, levels = {}, {}, {}
    sheet_name = "'" + sheet.title.replace("'", "''") + "'!"
    for num, row in enumerate(sheet.iter_rows(min_row=1, max_row=layout.rows, min_col=1, max_col=layout.columns), 1):
        if num in layout.hidden_rows:
            continue
        carry = {col: cell for col, cell in carry.items() if cell.last_row >= num}
        cells = dict(carry)
        for col, cell in enumerate(row, 1):
            if col in layout.hidden_columns or (cell.value is None and (num, col) not in layout.formulas):
                continue
            anchor = get_column_letter(col) + str(num)
            value = display(cell, sheet_name + anchor, (num, col) in layout.formulas)
            if value:
                end_row, end_col = layout.merges.get((num, col), (num, col))
                cells[col] = CellValue(value, end_row, end_col, anchor)
                if end_row > num:
                    carry[col] = cells[col]
        if not cells:
            labels = {}
            continue
        cells = dict(sorted(cells.items()))
        first = next(iter(cells))
        title = cells[first].text
        level = article_level(title)
        if level and cells[first].anchor == f"{get_column_letter(first)}{num}":
            set_heading(levels, level, title)
        values = [c.text for c in cells.values()]
        labels = {col: state for col, state in labels.items() if state[1] is None or state[1] >= num}
        for start, end, last_row in layout.tables.get(num, []):
            labels.update({col: (c.text, last_row, num) for col, c in cells.items() if start <= col <= end})
        if not labels and len(values) > 1 and all(HEADER.search(v) or clause_column(v) for v in values):
            labels = {col: (c.text, None, num) for col, c in cells.items()}
        elif len(values) == 1:
            labels = {col: state for col, state in labels.items() if state[1] is not None}
        parts = []
        for col, cell in cells.items():
            value = cell.text
            label, _, header_row = labels.get(col, ("", None, None))
            if label and header_row != num and clause_column(label):
                set_heading(levels, article_level(value) or 4, value)
            parts.append(f"{label} · {value}" if label and header_row != num else value)
        end = max(c.last_column for c in cells.values())
        start_ref, end_ref = f"{get_column_letter(first)}{num}", f"{get_column_letter(end)}{num}"
        location = sheet_name + (start_ref if start_ref == end_ref else f"{start_ref}:{end_ref}")
        anchors = [cell.anchor for col, cell in carry.items() if cell.anchor != f"{get_column_letter(col)}{num}"]
        if anchors:
            location += " (병합 " + ", ".join(anchors) + ")"
        result.add((sheet.title, *levels.values()), location, " | ".join(parts))


def parse_xlsm(archive, content):
    types = read_xml(archive, "[Content_Types].xml")
    books = [target for kind, target in relationships(archive, "").values() if kind == "officeDocument"]
    overrides = {x.get("PartName"): x.get("ContentType") for x in types}
    defaults = {x.get("Extension"): x.get("ContentType") for x in types}
    if len(books) != 1 or overrides.get("/" + books[0], defaults.get(books[0].rsplit(".", 1)[-1])) != MAIN:
        raise DocumentError("Excel에서 매크로 사용 통합 문서(XLSM) 형식으로 저장해 주세요.")
    workbook = read_xml(archive, books[0])
    rels = relationships(archive, books[0])
    layouts = {}
    budget = MAX_GRID
    for item in workbook.iterfind(f"{M}sheets/{M}sheet"):
        kind, path = rels[item.attrib[REL]]
        if item.get("state", "visible") == "visible" and kind == "worksheet":
            name = item.attrib["name"]
            layouts[name] = sheet_layout(archive, path, name, budget)
            budget -= layouts[name].cost
    book = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_vba=False, keep_links=False)
    try:
        result = Sections()
        for name, layout in layouts.items():
            if layout.rows and layout.columns:
                worksheet_sections(book[name], layout, result)
        return result.finish()
    finally:
        book.close()
