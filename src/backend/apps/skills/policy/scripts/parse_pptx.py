"""Read visible slide text and native PowerPoint tables with original slide locations."""
from io import BytesIO
from itertools import islice

from pptx import Presentation
from pptx.opc.constants import CONTENT_TYPE
from pptx.shapes.group import GroupShape

from .document import HEADER, DocumentError, Sections, article_level, clause_column, set_heading
from .ooxml import office_document


def hidden(shape):
    properties = shape.element.xpath("./*/p:cNvPr")
    return bool(properties and properties[0].get("hidden") in {"true", "1"})


def body_shapes(shapes, location, title_id=None):
    # The shape tree is in stacking order. Use page position for separate text boxes
    # and sort group members within their own coordinate system.
    visible = [shape for shape in shapes if shape.shape_id != title_id and not hidden(shape)
               and (isinstance(shape, GroupShape) or shape.has_table or shape.has_text_frame)]
    for shape in sorted(visible, key=lambda item: (item.top or 0, item.left or 0)):
        if isinstance(shape, GroupShape):
            yield from body_shapes(shape.shapes, f"{location} · 그룹 {shape.shape_id}")
        else:
            yield shape, location


def add_table(table, location, base, levels, sections):
    levels = levels.copy()
    headers = {}
    merged = {}
    row_count, col_count = len(table.rows), len(table.columns)
    # PowerPoint retains each grid cell, including covered cells in a merge. iter_cells()
    # walks them in row order without repeatedly indexing the full XML row collection.
    if not col_count or any(len(row.tc_lst) != col_count for row in table._tbl.tr_lst):
        raise DocumentError(f"{location}의 표 행과 열 범위를 확인해 주세요.")
    grid_cells = table.iter_cells()
    for row_no in range(1, row_count + 1):
        merged = {col: span for col, span in merged.items() if span[0] >= row_no}
        cells = {col: span[1] for col, span in merged.items()}
        anchors = [f"{start}행 {col}열" for col, (_, _, start) in merged.items()]
        for col, cell in enumerate(islice(grid_cells, col_count), 1):
            if cell.is_spanned:
                continue
            text = " ".join(part.strip() for part in cell.text.splitlines() if part.strip())
            if not text:
                continue
            end_col, end_row = col + cell.span_width - 1, row_no + cell.span_height - 1
            if not (col <= end_col <= col_count and row_no <= end_row <= row_count):
                raise DocumentError(f"{location}의 병합 셀 범위를 확인해 주세요.")
            cells[col] = (text, end_col)
            if end_row > row_no:
                merged[col] = (end_row, cells[col], row_no)
        if not cells:
            continue
        values = [value for value, _ in cells.values()]
        if row_no == 1 and len(values) > 1 and not any(article_level(value) for value in values):
            has_clause = any(clause_column(value) for value in values)
            if table.first_row or has_clause or all(HEADER.search(value) for value in values):
                headers = {i: label for col, (label, end) in cells.items() for i in range(col, end + 1)}
                if has_clause and row_count > 1:
                    continue
        parts = []
        for col, (value, _) in sorted(cells.items()):
            label = headers.get(col, "") if row_no > 1 else ""
            level = article_level(value)
            if level or clause_column(label):
                set_heading(levels, level or 4, value)
            parts.append(f"{label} · {value}" if label else value)
        first, last = min(cells), max(end for _, end in cells.values())
        columns = f"{first}열" if first == last else f"{first}~{last}열"
        locator = f"{location} · {row_no}행 · {columns}"
        if anchors:
            locator += " (병합 " + ", ".join(anchors) + ")"
        sections.add((*base, *levels.values()), locator, " | ".join(parts))


def parse_pptx(archive, content):
    office_document(archive, "pptx", CONTENT_TYPE.PML_PRESENTATION_MAIN)
    deck = Presentation(BytesIO(content))
    sections = Sections()
    for number, slide in enumerate(deck.slides, 1):
        if slide.element.get("show") in {"false", "0"}:
            continue
        location = f"슬라이드 {number}"
        title = slide.shapes.title
        title_text = " ".join(title.text.split()) if title is not None and not hidden(title) else ""
        level = article_level(title_text)
        base = () if level else (title_text or location,)
        levels = {level: title_text} if level else {}
        if title_text:
            sections.add((*base, *levels.values()), f"{location} · 제목", title.text)
        table_no = 0
        for shape, parent in body_shapes(slide.shapes, location, title.shape_id if title is not None else None):
            if shape.has_table:
                table_no += 1
                add_table(shape.table, f"{parent} · 표 {table_no}", base, levels, sections)
            elif shape.has_text_frame:
                for para_no, paragraph in enumerate(shape.text_frame.paragraphs, 1):
                    for line in paragraph.text.splitlines():
                        line = line.strip()
                        level = article_level(line)
                        if level:
                            set_heading(levels, level, line)
                        sections.add((*base, *levels.values()), f"{parent} · 도형 {shape.shape_id} · 문단 {para_no}", line)
        sections.flush()
    return sections.finish()
