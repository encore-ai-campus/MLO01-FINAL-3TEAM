"""Capture upstream outputs. No extractor reads the answer key."""

import argparse
import hashlib
import json
import platform
import subprocess
import time
from importlib.metadata import version
from pathlib import Path

from hwpx import HwpxDocument


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def native_tables(document):
    tables = []

    def visit(table, path):
        rows = []
        tables.append({"path": path, "rows": rows})
        for row in table.rows:
            cells = []
            for cell in row.cells:
                cells.append([cell.text.strip(), *cell.span])
                r, c = cell.address
                for n, sub in enumerate(cell.tables, 1):
                    visit(sub, f"{path}/{r + 1},{c + 1}/{n}")
            rows.append(cells)

    for number, table in enumerate(document.tables, 1):
        visit(table, str(number))
    return tables


def hwpx_record(path):
    with HwpxDocument.open(path) as doc:
        return {"tables": native_tables(doc), "text": doc.text.plain()}


def docling_record(doc):
    def bbox(item):
        pos = item.prov[0]
        rect = pos.bbox.to_top_left_origin(doc.pages[pos.page_no].size.height)
        return [rect.l, rect.t, rect.r, rect.b]

    record = {"tables": [], "figures": [], "points": {}, "text": "\n".join(t.text for t in doc.texts)}
    for table in doc.tables:
        rows = [[] for _ in range(table.data.num_rows)]
        for cell in sorted(table.data.table_cells, key=lambda c: (c.start_row_offset_idx, c.start_col_offset_idx)):
            rows[cell.start_row_offset_idx].append([cell.text, cell.row_span, cell.col_span])
        record["tables"].append({"bbox": bbox(table), "rows": rows})
    for picture in doc.pictures:
        record["figures"].append(bbox(picture))
        if picture.meta and picture.meta.tabular_chart:
            for row in picture.meta.tabular_chart.chart_data.grid[1:]:
                if len(row) == 2:
                    record["points"][row[0].text] = row[1].text
    return record


def main(root, models, korean):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(
        artifacts_path=models,
        do_ocr=True,
        do_table_structure=True,
        ocr_options=TesseractCliOcrOptions(lang=["kor"] if korean else ["kor", "eng"]),
    )
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    output = root / ("kor-only" if korean else "as-is")
    output.mkdir()
    packages = (
        "docling",
        "docling-core",
        "docling-ibm-models",
        "torch",
        "python-hwpx",
        "pdfplumber",
        "pypdfium2",
        "reportlab",
        "Pillow",
        "rapidfuzz",
        "apted",
        "scipy",
    )
    dump(
        output / "environment.json",
        {
            "python": platform.python_version(),
            "cpu": platform.machine(),
            "versions": {p: version(p) for p in packages},
            "ocr": subprocess.check_output(["tesseract", "--version"], text=True).splitlines()[0],
            "options": opts.model_dump(mode="json"),
            "artifacts": {
                str(p.relative_to(models)): checksum(p)
                for p in models.rglob("*")
                if p.is_file() and ".cache" not in p.parts
            },
        },
    )
    for path in sorted((root / "corpus").glob("*/*")):
        if path.suffix not in (".pdf", ".hwpx"):
            continue
        start = time.monotonic()
        record = hwpx_record(path) if path.suffix == ".hwpx" else docling_record(converter.convert(path).document)
        record["seconds"] = time.monotonic() - start
        record["input_sha256"] = checksum(path)
        dump(output / path.parent.name / (path.name + ".json"), record)
        print(path.parent.name, path.name, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("models", type=Path)
    parser.add_argument("--korean", action="store_true")
    args = parser.parse_args()
    main(args.root, args.models, args.korean)
