"""Reorder native two-column articles using Docling block boundaries and original PDF words."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re

from .document import DocumentError, article_level


@dataclass(frozen=True)
class Block:
    text: str
    left: float
    top: float
    right: float
    bottom: float


@lru_cache(maxsize=1)
def layout_converter(artifacts):
    """One model per process. Documents and their converted blocks stay request-local."""
    if not Path(artifacts).is_dir():
        raise DocumentError("Docling 레이아웃 모델 경로를 확인해 주세요.")
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except ImportError:
        raise DocumentError("Docling PDF 모델 의존성을 설치해 주세요.") from None

    options = PdfPipelineOptions(artifacts_path=Path(artifacts), do_ocr=True, do_table_structure=True,
                                 ocr_options=TesseractCliOcrOptions(lang=["kor", "eng"]))
    return DocumentConverter(allowed_formats=[InputFormat.PDF],
                             format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})


def read_blocks(content, artifacts):
    """Load the optional CPU model only for documents which may contain parallel articles."""
    converter = layout_converter(artifacts)
    from docling.datamodel.base_models import ConversionStatus
    from docling_core.types.doc import PictureItem, TableItem, TextItem
    from docling_core.types.io import DocumentStream

    result = converter.convert(DocumentStream(name="policy.pdf", stream=BytesIO(content)))
    if result.status != ConversionStatus.SUCCESS:
        raise DocumentError("Docling이 PDF 전체를 해석하지 못했습니다.")
    doc = result.document
    pages = defaultdict(list)
    excluded = set()
    for item, _ in doc.iterate_items():
        for prov in item.prov:
            if isinstance(item, (TableItem, PictureItem)):
                excluded.add(prov.page_no)
            elif isinstance(item, TextItem):
                bbox = prov.bbox.to_top_left_origin(doc.pages[prov.page_no].size.height)
                pages[prov.page_no].append(Block(item.text, bbox.l, bbox.t, bbox.r, bbox.b))
    return {n: blocks for n, blocks in pages.items() if n not in excluded}


def parallel_articles(lines, width):
    """Avoid model startup on ordinary pages with stacked headings or inline citations."""
    recent = []
    for row in lines:
        for i, word in enumerate(row):
            if (not word.text.startswith("제")
                    or (i and word.left - row[i-1].right < width * 0.04)
                    or not article_level(" ".join(w.text for w in row[i:i+5]))):
                continue
            recent = [other for other in recent if abs(other.middle-word.middle) <= 2 * max(word.height, other.height)]
            if any(abs(word.left-other.left) >= width * 0.20 for other in recent):
                return True
            recent.append(word)
    return False


def scan_bands(rows, words, width):
    """Use OCR cells only when two confident, aligned column headings have independent body lines."""
    blocks = []
    for row in rows:
        group = []
        for word in row:
            if group and word.left - group[-1].right >= max(width * .045, 2 * word.height):
                blocks.append(ocr_block(group))
                group = []
            group.append(word)
        blocks.append(ocr_block(group))
    headings = [b for b in blocks if article_level(b.text)]
    if len(headings) != 2:
        return None
    bands = column_bands(blocks, words, width)
    if bands:
        for _, group in bands[1:3]:
            # A table header above a single pair of numbers is insufficient.
            readable = {id(w) for w in group if w.confidence >= 55 and re.search("[가-힣]", w.text)}
            if sum(any(id(w) in readable for w in row) for row in rows) < 3:
                return None
    return bands


def ocr_block(group):
    text = " ".join(w.text for w in group)
    if article_level(text) and min(w.confidence for w in group) < 65:
        text = ""
    return Block(text, group[0].left, min(w.top for w in group),
                 group[-1].right, max(w.bottom for w in group))


def separate_fused_blocks(blocks, native_lines, width):
    """Docling sometimes wraps two parallel paragraphs in a single wide text box."""
    for block in blocks:
        if not article_level(block.text.strip()):
            yield block
            continue
        parts = []
        for line in native_lines:
            groups = []
            for w in line:
                if not (block.top - 2 <= w.middle <= block.bottom + 2
                        and block.left - 2 <= (w.left + w.right) / 2 <= block.right + 2):
                    continue
                if not groups or w.left - groups[-1][-1].right >= max(width * 0.045, 2 * w.height):
                    groups.append([])
                groups[-1].append(w)
            for group in groups:
                parts.append(Block(" ".join(w.text for w in group), group[0].left, min(w.top for w in group),
                                   group[-1].right, max(w.bottom for w in group)))
        # A model block may contain the heading plus the complete body of
        # one column, or two columns together. Keep the PDF's line boundaries.
        if len(parts) > 1 and any(article_level(part.text) for part in parts):
            yield from parts
        else:
            yield block


def column_bands(blocks, words, width):
    """Return a partition, only when both article headings have their own column of text."""
    headings = sorted((b for b in blocks if article_level(b.text.strip())), key=lambda b: (b.top, b.left))
    for i, first in enumerate(headings):
        for second in headings[i + 1:]:
            if second.top - first.top > 2 * max(first.bottom-first.top, second.bottom-second.top):
                break
            left, right = sorted((first, second), key=lambda b: b.left)
            if right.left - left.right < width * 0.06:
                continue
            top = min(left.top, right.top) - 2
            bottom = min((b.top for b in blocks if b.top > max(left.bottom, right.bottom)
                          and b.left < left.right and b.right > right.left), default=float("inf"))
            region = [b for b in blocks if top <= b.top < bottom]
            margin = width * 0.015
            left_blocks = [b for b in region if b.left < right.left - margin]
            right_blocks = [b for b in region if b.left >= right.left - margin]
            if not left_blocks or not right_blocks:
                continue
            left_edge, right_edge = max(b.right for b in left_blocks), min(b.left for b in right_blocks)
            if right_edge - left_edge < width * 0.035:
                continue
            # Each side needs an independent body block below its heading.
            if not all(any(b.top >= h.bottom for b in group)
                       for h, group in ((left, left_blocks), (right, right_blocks))):
                continue
            divider = (left_edge + right_edge) / 2
            before, col1, col2, after = [], [], [], []
            for word in words:
                if word.middle < top:
                    before.append(word)
                elif word.middle >= bottom:
                    after.append(word)
                elif word.right <= divider:
                    col1.append(word)
                elif word.left >= divider:
                    col2.append(word)
                else:
                    break  # A native word crosses the proposed gutter.
            else:
                if col1 and col2:
                    return (("", before), ("왼쪽 단 · ", col1), ("오른쪽 단 · ", col2), ("", after))
    return None
