"""Read OWPML body sections and native tables in Hancom reading order."""
import re
from pathlib import PurePosixPath

from .document import HEADER, DocumentError, Sections, article_level, clause_column, read_xml, set_heading

HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
SECTION = "{http://www.hancom.co.kr/hwpml/2011/section}sec"
SECTION_FILE = re.compile(r"(?:.*/)?section\d+\.xml", re.I)


def text_boxes(shape):
    for child in shape:
        if child.tag == HP + "drawText":
            yield child
        else:
            yield from text_boxes(child)


def content_parts(paragraph):
    """Keep text on either side of embedded tables in its original order."""
    chunks = []
    for run in paragraph.iterfind(HP + "run"):
        for child in run:
            if child.tag == HP + "tbl":
                if chunks:
                    yield "".join(chunks)
                    chunks = []
                yield child
            elif child.tag != HP + "t":
                for box in text_boxes(child):
                    if chunks:
                        yield "".join(chunks)
                        chunks = []
                    yield box
            else:
                chunks.append(child.text or "")
                for control in child:
                    chunks.append({HP + "lineBreak": "\n", HP + "tab": "\t", HP + "fwSpace": " ",
                                   HP + "nbSpace": " "}.get(control.tag, ""))
                    chunks.append(control.tail or "")
    if chunks:
        yield "".join(chunks)


def cell_content(container):
    for paragraph in container.iterfind(f"{HP}subList/{HP}p"):
        for part in content_parts(paragraph):
            if not isinstance(part, str) and part.tag == HP + "drawText":
                yield from cell_content(part)
            else:
                yield part


def table_rows(table, location, parents, result, depth=1, context=""):
    if depth > 24:
        raise DocumentError("표의 중첩 단계가 너무 깊습니다. 표를 나누어 주세요.")
    headers, carry = {}, {}
    clause = None
    for row_no, row in enumerate(table.iterfind(HP + "tr"), 1):
        row_loc = f"{location} · {row_no}행"
        cells = []
        for cell in row.iterfind(HP + "tc"):
            addr, span = cell.find(HP + "cellAddr"), cell.find(HP + "cellSpan")
            col = int(addr.get("colAddr")) + 1
            width, height = int(span.get("colSpan")), int(span.get("rowSpan"))
            if int(addr.get("rowAddr")) != row_no - 1:
                raise DocumentError("HWPX 표의 행 주소와 본문 순서가 일치하지 않습니다.")
            if not (1 <= col <= 1024 and 1 <= width <= 1024 and 1 <= height <= 65536):
                raise DocumentError("표의 셀 범위를 확인해 주세요.")
            cells.append((col, width, height, cell, list(cell_content(cell))))
        cells.sort(key=lambda c: c[0])
        labels = {col: " ".join(" ".join(p.split()) for p in parts).strip()
                  for col, _, _, _, parts in cells if all(isinstance(p, str) for p in parts)}
        if row_no == 1 and cells and len(labels) == len(cells):
            marked = all(c.get("header") in {"1", "true"} for _, _, _, c, _ in cells)
            if marked or all(HEADER.search(v) or clause_column(v) for v in labels.values()):
                headers = {i: labels[col] for col, width, _, _, _ in cells for i in range(col, col + width)}
                if any(clause_column(label) for label in headers.values()) and len(table.findall(HP + "tr")) > 1:
                    continue
        if row_no > 1:
            for col, label in labels.items():
                if label and clause_column(headers.get(col, "")):
                    clause = label
        carry = {col: entry for col, entry in carry.items() if entry[0] >= row_no}
        entries = {col: text for col, (_, text) in carry.items()}
        row_context = dict(entries)

        def emit():
            body = " | ".join(filter(None, (context, *[entries[k] for k in sorted(entries)])))
            if entries and body:
                result.add(parents + ((clause,) if clause else ()), row_loc, body)

        for col, _, height, _, parts in cells:
            header = headers.get(col, "") if row_no > 1 else ""
            nested = 0
            for part in parts:
                if isinstance(part, str):
                    for value in filter(None, (s.strip() for s in part.splitlines())):
                        if article_level(value) and clause != value:
                            emit()
                            entries.clear()
                            row_context.clear()
                            clause = value
                        entry = f"{header} · {value}" if header else value
                        entries[col] = " ".join(filter(None, (entries.get(col), entry)))
                        row_context[col] = " ".join(filter(None, (row_context.get(col), entry)))
                else:
                    nested += 1
                    prefix = " | ".join(filter(None, (context, *[row_context[k] for k in sorted(row_context)], header)))
                    emit()
                    entries.clear()
                    table_rows(part, f"{row_loc} · {col}열 › 표 {nested}", parents + ((clause,) if clause else ()),
                               result, depth + 1, prefix)
            if height > 1 and row_context.get(col):
                carry[col] = (row_no + height - 1, row_context[col])
        emit()


def package_path(archive, href):
    path = PurePosixPath(href)
    if path.is_absolute() or ".." in path.parts or ":" in href:
        raise DocumentError("HWPX 내부 파일 경로를 확인해 주세요.")
    return href if href in archive.namelist() else str(PurePosixPath("Contents") / path)


def parse_hwpx(archive):
    if archive.read("mimetype").strip() != b"application/hwp+zip":
        raise DocumentError("한글에서 HWPX 형식으로 저장한 파일을 선택해 주세요.")
    package = read_xml(archive, "Contents/content.hpf")
    manifest = {x.get("id"): package_path(archive, x.attrib["href"])
                for x in package.findall("{*}manifest/{*}item")}
    spine = [manifest[x.attrib["idref"]] for x in package.findall("{*}spine/{*}itemref")]
    paths = [path for path in spine if SECTION_FILE.fullmatch(path)]
    if not paths or len(set(paths)) != len(paths):
        raise DocumentError("HWPX 본문 섹션의 순서를 확인할 수 없습니다.")
    header = read_xml(archive, "Contents/header.xml")
    outlines = {}
    for pr in header.findall(".//{*}paraPr"):
        heading = pr.find("{*}heading")
        if heading is not None and heading.get("type") in {"OUTLINE", "NUMBER"}:
            outlines[pr.get("id")] = (heading.get("type"), int(heading.get("level", "0")) + 1)
    styles = {}
    for style in header.findall(".//{*}style"):
        for name in (style.get("name", ""), style.get("engName", "")):
            match = re.fullmatch(r"(?:제목|개요|Outline|Heading)\s*(\d+)", name, re.I)
            if match:
                styles[style.get("id")] = int(match[1])
                break
    automatic = {key for key, (kind, _) in outlines.items() if kind == "NUMBER"}
    levels, result = {}, Sections()
    for index, path in enumerate(paths, 1):
        root = read_xml(archive, path)
        if root.tag != SECTION:
            raise DocumentError("HWPX 본문 섹션을 확인할 수 없습니다.")
        if any(next(root.iter(HP + tag), None) is not None for tag in
               ("footNote", "endNote", "trackChangeBegin", "trackChangeEnd", "insertBegin", "deleteBegin")):
            raise DocumentError("각주·미주를 본문에 옮기고 변경 추적을 확정한 후 등록해 주세요.")
        for paragraph in root.iter(HP + "p"):
            if paragraph.get("paraPrIDRef") in automatic:
                first = next((p.strip() for p in content_parts(paragraph) if isinstance(p, str) and p.strip()), "")
                if first and not article_level(first):
                    raise DocumentError(f"구역 {index}의 자동 번호를 본문 텍스트로 바꾼 후 등록해 주세요.")
        table_no = 0

        def read_paragraph(p, locator):
            nonlocal table_no
            box_no = 0
            for part in content_parts(p):
                if isinstance(part, str):
                    text = part.strip()
                    if not text:
                        continue
                    first, *remaining = text.splitlines()
                    first = first.strip()
                    level = article_level(first)
                    outline = outlines.get(p.get("paraPrIDRef"))
                    style_level = styles.get(p.get("styleIDRef"))
                    if level or outline or style_level:
                        set_heading(levels, level or (outline[1] if outline else style_level), first)
                        if not level:
                            text = "\n".join(remaining)
                    result.add(tuple(levels.values()), locator, text)
                elif part.tag == HP + "drawText":
                    box_no += 1
                    for n, paragraph in enumerate(part.iterfind(f"{HP}subList/{HP}p"), 1):
                        read_paragraph(paragraph, f"{locator} · 글상자 {box_no} · 문단 {n}")
                else:
                    table_no += 1
                    table_rows(part, f"{locator} · 표 {table_no}", tuple(levels.values()), result)

        for number, p in enumerate(root.iterfind(HP + "p"), 1):
            read_paragraph(p, f"구역 {index} · 문단 {number}")
    return result.finish()
