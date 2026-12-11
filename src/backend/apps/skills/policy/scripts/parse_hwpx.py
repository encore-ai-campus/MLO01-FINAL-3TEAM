"""Read OWPML body sections and native tables in Hancom reading order."""
import re
from pathlib import PurePosixPath

from hwpx.model import Paragraph, Section, Table

from .document import HEADER, DocumentError, Sections, article_level, clause_column, read_xml, set_heading

HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
SECTION = "{http://www.hancom.co.kr/hwpml/2011/section}sec"
RUN, TEXT, TABLE, DRAW_TEXT = (HP + tag for tag in ("run", "t", "tbl", "drawText"))
CONTROLS = {HP + "lineBreak": "\n", HP + "tab": "\t", HP + "fwSpace": " ", HP + "nbSpace": " "}
REVIEW_MARKS = tuple(HP + tag for tag in ("footNote", "endNote", "trackChangeBegin", "trackChangeEnd", "insertBegin", "deleteBegin"))
SECTION_FILE = re.compile(r"(?:.*/)?section\d+\.xml", re.I)


def text_boxes(shape):
    for child in shape:
        if child.tag == DRAW_TEXT:
            yield child
        else:
            yield from text_boxes(child)


def content_parts(paragraph):
    """Keep text on either side of embedded tables in its original order."""
    chunks = []
    for run in paragraph.element.iterchildren(RUN):
        for child in run:
            if child.tag == TABLE:
                if chunks:
                    yield "".join(chunks)
                    chunks = []
                yield Table(child, paragraph)
            elif child.tag != TEXT:
                for box in text_boxes(child):
                    if chunks:
                        yield "".join(chunks)
                        chunks = []
                    yield box
            else:
                chunks.append(child.text or "")
                for control in child:
                    chunks.append(CONTROLS.get(control.tag, ""))
                    chunks.append(control.tail or "")
    if chunks:
        yield "".join(chunks)


def cell_content(container, section):
    for element in container.iterfind(f"{HP}subList/{HP}p"):
        for part in content_parts(Paragraph(element, section)):
            if not isinstance(part, (str, Table)):
                yield from cell_content(part, section)
            else:
                yield part


def table_rows(table, section, location, parents, result, depth=1, context=""):
    if depth > 24:
        raise DocumentError("표의 중첩 단계가 너무 깊습니다. 표를 나누어 주세요.")
    headers, carry = {}, {}
    clause_cols = set()
    in_header = True
    clause = None
    caption = table.element.find(HP + "caption")
    caption_text = "" if caption is None else "\n".join(p for p in cell_content(caption, section) if isinstance(p, str))
    bottom_caption = caption is not None and caption.get("side") == "BOTTOM"
    if caption_text and not bottom_caption:
        result.add(parents, location + " · 캡션", caption_text)
    rows = table.rows
    for row_no, row in enumerate(rows, 1):
        row_loc = f"{location} · {row_no}행"
        cells = []
        for cell in row.cells:
            source_row, source_col = cell.address
            col = source_col + 1
            height, width = cell.span
            if source_row != row_no - 1:
                raise DocumentError("HWPX 표의 행 주소와 본문 순서가 일치하지 않습니다.")
            if not (1 <= col <= 1024 and 1 <= width <= 1024 and 1 <= height <= 65536):
                raise DocumentError("표의 셀 범위를 확인해 주세요.")
            cells.append((col, width, height, cell.element, list(cell_content(cell.element, section))))
        cells.sort(key=lambda c: c[0])
        if any(left[0] + left[1] > right[0] for left, right in zip(cells, cells[1:])):
            raise DocumentError("HWPX 표에 겹치는 셀 주소가 있습니다.")
        labels = {col: " ".join(" ".join(p.split()) for p in parts).strip()
                  for col, _, _, _, parts in cells if all(isinstance(p, str) for p in parts)}
        marked = bool(cells) and all(c.get("header") in {"1", "true"} for _, _, _, c, _ in cells)
        inferred = row_no == 1 and bool(labels) and all(HEADER.search(v) or clause_column(v) for v in labels.values())
        in_header = in_header and len(labels) == len(cells) and (marked or inferred)
        if in_header:
            # A horizontal span names every leaf beneath it. A vertical span has no
            # new cell at this row, so its previous heading remains in place.
            for col, width, _, _, _ in cells:
                label = labels[col]
                if not label:
                    continue
                for i in range(col, col + width):
                    parent = headers.get(i, "")
                    if parent.rsplit(" › ", 1)[-1] != label:
                        headers[i] = f"{parent} › {label}" if parent else label
                    if clause_column(label):
                        clause_cols.add(i)
                    else:
                        clause_cols.discard(i)
            if row_no > 1:
                result.add(parents, row_loc, " | ".join(dict.fromkeys(headers[i] for i in sorted(headers))))
                continue
            if clause_cols and len(rows) > 1:
                continue
        if row_no > 1:
            for col, label in labels.items():
                if label and col in clause_cols:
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
                    # A condition may follow the nested cell in the same row.
                    # Stop at a new clause rather than borrowing its conditions.
                    siblings = dict(row_context)
                    for k in sorted(labels):
                        if k <= col or not labels[k]:
                            continue
                        if article_level(labels[k]) or k in clause_cols:
                            break
                        if headers.get(k):
                            siblings[k] = f"{headers[k]} · {labels[k]}"
                    prefix = " | ".join(filter(None, (context, *[siblings[k] for k in sorted(siblings)], header)))
                    emit()
                    entries.clear()
                    table_rows(part, section, f"{row_loc} · {col}열 › 표 {nested}", parents + ((clause,) if clause else ()),
                               result, depth + 1, prefix)
            if height > 1 and row_context.get(col):
                carry[col] = (row_no + height - 1, row_context[col])
        emit()
    if bottom_caption:
        result.add(parents, location + " · 캡션", caption_text)


def package_path(members, href):
    path = PurePosixPath(href)
    if path.is_absolute() or ".." in path.parts or ":" in href:
        raise DocumentError("HWPX 내부 파일 경로를 확인해 주세요.")
    return href if href in members else str(PurePosixPath("Contents") / path)


def parse_hwpx(archive):
    if archive.read("mimetype").strip() != b"application/hwp+zip":
        raise DocumentError("한글에서 HWPX 형식으로 저장한 파일을 선택해 주세요.")
    package = read_xml(archive, "Contents/content.hpf")
    members = set(archive.namelist())
    manifest = {x.get("id"): package_path(members, x.attrib["href"])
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
        if next(root.iter(*REVIEW_MARKS), None) is not None:
            raise DocumentError("각주·미주를 본문에 옮기고 변경 추적을 확정한 후 등록해 주세요.")
        section = Section(path, root)
        for paragraph in root.iter(HP + "p") if automatic else ():
            if paragraph.get("paraPrIDRef") in automatic:
                first = next((p.strip() for p in content_parts(Paragraph(paragraph, section)) if isinstance(p, str) and p.strip()), "")
                if first and not article_level(first):
                    raise DocumentError(f"구역 {index}의 자동 번호를 본문 텍스트로 바꾼 후 등록해 주세요.")
        table_no = 0

        def read_paragraph(element, locator):
            nonlocal table_no
            box_no = 0
            # A plain body paragraph needs no table walk or style resolution.
            run = element[0] if len(element) == 1 else None
            if run is not None and run.tag == RUN and len(run) == 1 and run[0].tag == TEXT and not len(run[0]):
                plain = (run[0].text or "").strip()
                if (not plain.startswith("제") and not outlines.get(element.get("paraPrIDRef"))
                        and not styles.get(element.get("styleIDRef"))):
                    result.add(tuple(levels.values()), locator, plain)
                    return
            for part in content_parts(Paragraph(element, section)):
                if isinstance(part, str):
                    text = part.strip()
                    if not text:
                        continue
                    first, *remaining = text.splitlines()
                    first = first.strip()
                    level = article_level(first)
                    outline = outlines.get(element.get("paraPrIDRef"))
                    style_level = styles.get(element.get("styleIDRef"))
                    if level or outline or style_level:
                        set_heading(levels, level or (outline[1] if outline else style_level), first)
                        if not level:
                            text = "\n".join(remaining)
                    result.add(tuple(levels.values()), locator, text)
                elif not isinstance(part, Table):
                    box_no += 1
                    for n, paragraph in enumerate(part.iterfind(f"{HP}subList/{HP}p"), 1):
                        read_paragraph(paragraph, f"{locator} · 글상자 {box_no} · 문단 {n}")
                else:
                    table_no += 1
                    table_rows(part, section, f"{locator} · 표 {table_no}", tuple(levels.values()), result)

        paragraph_no = 0
        # Stream the read-only section instead of allocating an editor object for every paragraph.
        for block in section.element.iterchildren(HP + "p", TABLE):
            if block.tag != TABLE:
                paragraph_no += 1
                read_paragraph(block, f"구역 {index} · 문단 {paragraph_no}")
            else:
                table_no += 1
                table_rows(Table(block, None), section, f"구역 {index} · 표 {table_no}", tuple(levels.values()), result)
    return result.finish()
