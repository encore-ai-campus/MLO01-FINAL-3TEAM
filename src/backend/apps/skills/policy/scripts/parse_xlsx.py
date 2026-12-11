"""Extract only citable, visible Excel cells and native chart series with Docling."""
from collections import defaultdict
from io import BytesIO

from docling.backend.msexcel_backend import MsExcelDocumentBackend
from docling.datamodel.backend_options import MsExcelBackendOptions
from docling.datamodel.base_models import InputFormat
from docling.datamodel.document import InputDocument
from docling_core.types.doc import DocItemLabel
from openpyxl.cell.cell import MergedCell
from openpyxl.utils.cell import get_column_letter, range_boundaries

from .document import MAX_EXPANDED, DocumentError, Sections
from .parse_excel import display, quoted_sheet, worksheet_sections


class PolicyExcelBackend(MsExcelDocumentBackend):
    """Run the native spreadsheet stages. Only cell and chart data enter policy text."""

    def _convert_sheet(self, doc, sheet, page_no):
        self._find_tables_in_sheet(doc, sheet, page_no)
        return self._find_chart_in_sheet(doc, sheet, page_no)


def visible_chart(chart, sheet_name, layouts):
    # A chart title or series may cache the text of a cell on a different sheet.
    # Reject the whole chart if any reference cannot be traced to visible cells.
    anchor = getattr(chart.anchor, "_from", None)
    layout = layouts[sheet_name]
    if anchor and (anchor.row + 1 in layout.hidden_rows or anchor.col + 1 in layout.hidden_columns):
        return False
    # ChartSpace includes title/axis references and every plot of a combination chart.
    for formula in chart._write().iterfind(".//{*}f"):
        name, _, ref = (formula.text or "").rpartition("!")
        title = name or sheet_name
        if title.startswith("'") and title.endswith("'"):
            title = title[1:-1].replace("''", "'")
        layout = layouts.get(title)
        if layout is None:
            return False
        try:
            left, top, right, bottom = range_boundaries(ref)
        except ValueError:
            return False
        if None in (left, top, right, bottom) or not (
            1 <= left <= right <= layout.columns and 1 <= top <= bottom <= layout.rows
        ):
            return False
        if any(left <= col <= right for col in layout.hidden_columns):
            return False
        if any(top <= row <= bottom for row in layout.hidden_rows):
            return False
    return True


def prepare_sheets(book, layouts):
    for sheet in list(book):
        if sheet.title not in layouts:
            book.remove(sheet)
            continue
        layout = layouts[sheet.title]
        sheet._charts[:] = [chart for chart in sheet._charts if visible_chart(chart, sheet.title, layouts)]
        # Docling loads cached formula values. Check missing ones even when a
        # blank cell would otherwise be omitted by its table detector.
        for row, col in layout.formulas:
            cell = sheet.cell(row, col)
            if cell.value is None:
                display(cell, quoted_sheet(sheet.title) + cell.coordinate, True)
        for (row, col), cell in sheet._cells.items():
            if isinstance(cell, MergedCell):
                continue
            cell.comment = None
            if row in layout.hidden_rows or col in layout.hidden_columns:
                cell.value = None
            elif cell.value is not None:
                value = display(cell, quoted_sheet(sheet.title) + cell.coordinate, (row, col) in layout.formulas)
                # Explicit strings preserve the displayed units and literal '=' prefixes.
                cell.value = value
                cell.data_type = "s"


def policy_sections(document, layouts):
    titles = list(layouts)
    cells = {title: defaultdict(dict) for title in titles}
    for table in document.tables:
        location = table.prov[0]
        rows = cells[titles[location.page_no - 1]]
        for cell in table.data.table_cells:
            if cell.text.strip():
                row = int(location.bbox.t) + cell.start_row_offset_idx + 1
                col = int(location.bbox.l) + cell.start_col_offset_idx + 1
                rows[row][col] = cell.text.strip()
    # The Excel backend emits a leading merged heading as a separate TextItem.
    for item in document.texts:
        if item.label == DocItemLabel.TEXT and item.prov and item.text.strip():
            location = item.prov[0]
            rows = cells[titles[location.page_no - 1]]
            rows[int(location.bbox.t) + 1][int(location.bbox.l) + 1] = item.text.strip()

    result = Sections()
    for title, layout in layouts.items():
        rows = ((n, cells[title].get(n, {})) for n in range(1, layout.rows + 1) if n not in layout.hidden_rows)
        worksheet_sections(title, rows, layout, result)

    for picture in document.pictures:
        chart = picture.meta.tabular_chart if picture.meta else None
        if not chart or not picture.prov:
            continue
        loc = picture.prov[0]
        title = titles[loc.page_no - 1]
        address = get_column_letter(int(loc.bbox.l) + 1) + str(int(loc.bbox.t) + 1)
        name = picture.caption_text(document) or "차트"
        grid = chart.chart_data.grid
        if not grid:
            continue
        for index, row in enumerate(grid[1:], 1):
            values = [f"{h.text} · {v.text}" if h.text else v.text for h, v in zip(grid[0], row) if v.text]
            result.add((title, name), f"{quoted_sheet(title)}{address} · 차트 · {index}행", " | ".join(values))
    return result.finish()


def parse_xlsx(content, layouts):
    if not layouts:
        raise DocumentError("읽을 수 있는 표시 시트가 없습니다.")
    source = InputDocument(
        path_or_stream=BytesIO(content), filename="policy.xlsx", format=InputFormat.XLSX,
        backend=PolicyExcelBackend, backend_options=MsExcelBackendOptions(
            sheet_names=list(layouts), max_total_bytes=MAX_EXPANDED, max_file_bytes=MAX_EXPANDED,
        ),
    )
    backend = source._backend
    if not source.valid or not isinstance(backend, PolicyExcelBackend) or backend.workbook is None:
        raise DocumentError("Docling이 Excel 문서를 읽지 못했습니다. 파일 형식을 확인해 주세요.")
    try:
        prepare_sheets(backend.workbook, layouts)
        return policy_sections(backend.convert(), layouts)
    finally:
        backend.workbook.close()
        backend.unload()
