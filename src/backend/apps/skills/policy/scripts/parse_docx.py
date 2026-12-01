"""Parse a DOCX into citable clauses, preserving paragraph and table order."""
import re
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from lxml.etree import XMLSyntaxError
from .numbering import WordNumbering

MAX_FILE = 8 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
ARTICLE = re.compile(r"^제\s*\d+\s*([편장절조])(?:의\s*\d+)?(?=$|[\s(（\[.:：·])")
STYLE = re.compile(r"(?:Heading|제목)\s*(\d+)", re.I)
HEADER = re.compile(r"(?:구분|유형|분류|구간|종류|항목|내용|대상|조건|사유|여부|기준|방식|기간|기한|금액|수수료|처리|처리 방법|절차|예외|비고)$")


class DocumentError(ValueError):
    pass


def heading(paragraph, text):
    article = ARTICLE.match(text)
    if article:
        return "편장절조".index(article[1]) + 1
    style = STYLE.fullmatch(paragraph.style.name or "")
    if style:
        return int(style[1])
    outline = paragraph._p.xpath("./w:pPr/w:outlineLvl")
    if outline:
        level = int(outline[0].get(qn("w:val"), "9"))
        if level < 9:
            return level + 1
    return None


CLAUSE_COLUMNS = {"조항", "조문", "조항명", "조항번호", "조문번호"}


def clause_column(label):
    return "".join(label.split()) in CLAUSE_COLUMNS


def table_headers(row, cells):
    if any(cell.tables for _, cell in cells.values()):
        return {}
    labels = [cell.text.strip() for _, cell in cells.values() if cell.text.strip()]
    marked = row._tr.xpath("./w:trPr/w:tblHeader")
    explicit = marked and marked[0].get(qn("w:val"), "1") not in {"0", "false", "off"}
    inferred = labels and all((HEADER.search(s) or clause_column(s)) and not ARTICLE.match(s) for s in labels)
    if explicit or inferred:
        return {col: cell.text.strip() for col, cell in enumerate(row.cells, row.grid_cols_before + 1)}
    return {}


def table_lines(table, numbering, location, parents=()):
    """Yield (clause path, source position, text) in Word reading order."""
    headers = {}
    rendered = {}
    clause = None
    for row_no, row in enumerate(table.rows, 1):
        position = f"{location} · {row_no}행"
        # Horizontal spans repeat one cell in row.cells. Record its physical column only once.
        cells = {}
        for col, cell in enumerate(row.cells, row.grid_cols_before + 1):
            cells.setdefault(cell._tc, (col, cell))
        if row_no == 1:
            headers = table_headers(row, cells)
            # Clause-column titles recur on each data row.
            if any(clause_column(name) for name in headers.values()) and len(table.rows) > 1:
                continue

        row_clause = next((cell.text.strip() for col, cell in cells.values()
                           if row_no > 1 and clause_column(headers.get(col, "")) and cell.text.strip()), None)
        if row_clause:
            clause = row_clause
        parts = []
        for col, cell in cells.values():
            label = headers.get(col, "") if row_no > 1 else ""
            if cell._tc in rendered:
                # A vertically merged cell supplies its label on continuation rows;
                # its nested tables and numbering have already been emitted at the anchor.
                if rendered[cell._tc]:
                    parts.append(rendered[cell._tc])
                continue
            text_parts = []
            nested_no = 0
            context = []
            for block in cell.iter_inner_content():
                if isinstance(block, Table):
                    nested_no += 1
                    if parts:
                        context = list(parts)
                        yield parents + ((clause,) if clause else ()), position, " | ".join(parts)
                        parts.clear()
                    prefix = " | ".join(dict.fromkeys([*context, *([label] if label else [])]))
                    child_source = f"{position} · {col}열 › 표 {nested_no}"
                    child_path = parents + ((clause,) if clause else ())
                    for path, source, body in table_lines(block, numbering, child_source, child_path):
                        yield path, source, f"{prefix} | {body}" if prefix else body
                    continue
                for line in numbering.text(block).splitlines():
                    value = line.strip()
                    if not value:
                        continue
                    # Explicit article headings may occur inside any cell, including nested tables.
                    if heading(block, value) and value != clause:
                        if parts:
                            yield parents + ((clause,) if clause else ()), position, " | ".join(parts)
                            parts.clear()
                        clause = value
                    entry = f"{label} · {value}" if label else value
                    parts.append(entry)
                    text_parts.append(entry)
            rendered[cell._tc] = " | ".join(text_parts)
        if parts:
            yield parents + ((clause,) if clause else ()), position, " | ".join(parts)


def parse_docx(filename, content):
    if Path(filename).suffix.lower() != ".docx" or not content or len(content) > MAX_FILE:
        raise DocumentError("8 MiB 이하의 DOCX 문서를 선택해 주세요.")
    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            names = set(archive.namelist())
            if (len(members) > 1500 or sum(m.file_size for m in members) > MAX_EXPANDED
                    or len(names) != len(members) or "word/document.xml" not in names
                    or any(n.lower().endswith("vbaproject.bin") for n in names)):
                raise DocumentError("지원하는 DOCX 형식과 문서 크기를 확인해 주세요.")
        document = Document(BytesIO(content))
        if document.element.xpath(".//w:ins | .//w:del | .//w:txbxContent | .//w:footnoteReference | .//w:endnoteReference"):
            raise DocumentError("변경 추적을 확정하고 텍스트 상자·각주 내용은 본문으로 옮겨 주세요.")
        return sections(document)
    except DocumentError:
        raise
    except (BadZipFile, KeyError, IndexError, ValueError, TypeError, AttributeError,
            RuntimeError, NotImplementedError, OSError, XMLSyntaxError) as error:
        raise DocumentError("문서를 읽을 수 없습니다. Word에서 DOCX로 다시 저장해 주세요.") from error


def sections(document):
    result, levels, lines, locations = [], {}, [], []
    numbering = WordNumbering(document)
    paragraph_no = table_no = 0
    table_text_size = 0
    table_path = ()

    def flush():
        if lines:
            location = locations[0] if locations[0] == locations[-1] else f"{locations[0]} ~ {locations[-1]}"
            result.append({"heading": " › ".join((*levels.values(), *table_path)) or "본문",
                           "body": "\n".join(lines), "locator": location, "positions": locations.copy()})
            lines.clear()
            locations.clear()

    for block in document.iter_inner_content():
        if isinstance(block, Table):
            table_no += 1
            for path, locator, value in table_lines(block, numbering, f"표 {table_no}"):
                table_text_size += len(value) + len(locator)
                if table_text_size > MAX_EXPANDED:
                    raise DocumentError("추출된 표가 너무 큽니다. 문서를 분할해 등록해 주세요.")
                if path != table_path:
                    flush()
                    table_path = path
                lines.append(value)
                locations.append(locator)
            if table_path:
                flush()
                table_path = ()
            continue
        paragraph_no += 1
        value = numbering.text(block).strip()
        if not value:
            continue
        level = heading(block, value)
        if level:
            flush()
            table_path = ()
            levels = {key: item for key, item in levels.items() if key < level}
            levels[level] = value
            # A numbered provision can contain its entire rule on the heading line.
            if not ARTICLE.match(value):
                continue
        for part in value.splitlines():
            if part.strip():
                lines.append(part.strip())
                locations.append(f"문단 {paragraph_no}")
    flush()
    if not result:
        raise DocumentError("추출할 본문이나 표가 없습니다. 텍스트가 포함된 문서를 등록해 주세요.")
    return result
