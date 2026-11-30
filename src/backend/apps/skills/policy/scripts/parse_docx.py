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
ARTICLE = re.compile(r"^제\s*\d+\s*([편장절조])(?:의\s*\d+)?")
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


def table_lines(table, numbering):
    rows = []
    cell_text = {}
    header_cells = []
    for row in table.rows:
        cells = [""] * row.grid_cols_before
        for cell in row.cells:
            if cell.tables:
                raise DocumentError("중첩 표는 단일 표로 정리한 후 등록해 주세요.")
            if cell._tc not in cell_text:
                cell_text[cell._tc] = " ".join(" ".join(numbering.text(p) for p in cell.paragraphs).split())
            if not rows and cell._tc not in header_cells:
                header_cells.append(cell._tc)
            cells.append(cell_text[cell._tc])
        rows.append(cells)
    if not rows:
        return []
    first = [cell_text[cell] for cell in header_cells if cell_text[cell]]
    # A two-column key/value table can start with actual rules, without any column titles.
    marked = table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    is_header = (marked and marked[0].get(qn("w:val"), "1") not in {"0", "false", "off"}) or (
        first and all(HEADER.search(label) for label in first))
    headers = rows[0] if is_header else []
    result = [(1, " | ".join(first))] if first else []
    for row_no, cells in enumerate(rows[1:], 2):
        values = []
        for i, value in enumerate(cells):
            if value:
                label = headers[i] if i < len(headers) else ""
                entry = f"{label} · {value}" if label else value
                if not values or values[-1] != entry:
                    values.append(entry)
        if values:
            result.append((row_no, " | ".join(values)))
    return result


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

    def flush():
        if lines:
            location = locations[0] if locations[0] == locations[-1] else f"{locations[0]} ~ {locations[-1]}"
            result.append({"heading": " › ".join(levels.values()) or "본문",
                           "body": "\n".join(lines), "locator": location, "positions": locations.copy()})
            lines.clear()
            locations.clear()

    for block in document.iter_inner_content():
        if isinstance(block, Table):
            table_no += 1
            for i, value in table_lines(block, numbering):
                lines.append(value)
                locations.append(f"표 {table_no} · {i}행")
            continue
        paragraph_no += 1
        value = numbering.text(block).strip()
        if not value:
            continue
        level = heading(block, value)
        if level:
            flush()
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
