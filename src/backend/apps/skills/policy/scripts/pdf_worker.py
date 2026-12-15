"""Extract page-located policy text. Invoked once per PDF by parse_pdf."""
import csv
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
import json
import math
import os
from pathlib import Path
import re
from statistics import median_high
import subprocess
import sys
from tempfile import TemporaryDirectory

import pdfplumber
from pdfminer.pdfdocument import PDFEncryptionError, PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException
from PIL import Image, ImageChops, ImageDraw, ImageOps

from .document import COLUMN_REVIEW, HEADER, MAX_FILE, DocumentError, Sections, article_level, set_heading
from .parse_pdf import INVALID, MAX_PAGES
from .pdf_amounts import check_amounts
from .pdf_columns import column_bands, parallel_articles, read_blocks, scan_bands, separate_fused_blocks
from .pdf_layout import bars, recover

ENCRYPTED = "암호가 설정된 PDF입니다. 암호를 해제한 파일을 등록해 주세요."
MISSING_GLYPH = re.compile(r"\(cid:\d+\)|[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]")
MAX_PIXELS = 12_000_000


@dataclass
class Span:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    confidence: float | None = None  # Native PDF text has no OCR confidence.
    rotated: bool = False

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def middle(self):
        return (self.top + self.bottom) / 2


def horizontal_rules(binary, scale):
    """Mask long thin strokes, leaving large solid regions and glyphs intact."""
    width, height = binary.size
    raw = binary.tobytes()
    long_run = re.compile(b"\x01{%d,}" % max(24, round(32 * scale)))
    margin = max(3, round(2 * scale))
    mask = Image.new("L", binary.size)
    draw = ImageDraw.Draw(mask)
    for y in range(height):
        offset = y * width
        above, below = (y - margin) * width, (y + margin) * width
        for run in long_run.finditer(raw, offset, offset + width):
            left, right = run.start() - offset, run.end() - offset - 1
            samples = [left + (right - left) * i // 4 for i in (1, 2, 3)]
            if sum((above < 0 or not raw[above + x]) and (below >= len(raw) or not raw[below + x])
                   for x in samples) >= 2:
                draw.line((left - 1, y, right + 1, y), fill=255, width=3)
    return mask


def remove_grid(image, scale):
    # Dark crossing rules can make Tesseract discard an entire scanned table.
    binary = image.point(lambda pixel: int(pixel < 165))
    across = horizontal_rules(binary, scale)
    if across.getbbox():
        down = horizontal_rules(binary.transpose(Image.Transpose.TRANSPOSE), scale).transpose(Image.Transpose.TRANSPOSE)
        if ImageChops.darker(across, down).getbbox():
            image.paste(255, (0, 0, *image.size), ImageChops.lighter(across, down))


def deskew_angle(image):
    """Find a small correction when ink concentrates sharply along text rows."""
    sample = ImageOps.invert(image)
    sample.thumbnail((480, 480))

    def concentration(angle):
        tilted = sample.rotate(angle, expand=True)
        rows = tilted.resize((1, tilted.height), Image.Resampling.BOX).tobytes()
        return sum(v * v for v in rows) / max(1, sum(rows)) ** 2

    scores = {angle: concentration(angle) for angle in range(-8, 9)}
    best = max(scores, key=scores.get)
    return best if scores[best] > 1.35 * scores[0] else 0


def mask_native_text(canvas, boxes, scale):
    """Erase selectable text without painting white bars on dark artwork."""
    pixels = canvas.load()
    gap = max(1, round(scale))
    fills = []
    for left, top, right, bottom in boxes:
        if right <= left or bottom <= top:
            continue
        # Sample before painting so neighbouring masks cannot affect each other.
        xs = range(left, right, max(1, (right - left) // 16))
        samples = [pixels[x, y] for y in (top - gap, bottom + gap)
                   if 0 <= y < canvas.height for x in xs]
        fills.append(((left, top, right, bottom), median_high(samples) if samples else 255))
    if not fills:
        return None, False
    covered = Image.new("1", canvas.size)
    dark = False
    for box, shade in fills:
        canvas.paste(shade, box)
        covered.paste(255, box)
        dark = dark or shade < 128
    return covered, dark


def overlaps_native(span, covered, dx, dy):
    # OCR coordinates are relative to the cropped, padded raster. Measure the
    # union of native boxes even when OCR joins several words into one span.
    box = (span.left + dx, span.top + dy, span.right + dx, span.bottom + dy)
    area = (box[2] - box[0]) * (box[3] - box[1])
    return area > 0 and covered.crop(box).histogram()[0] <= area * 0.20


def has_image_text(spans):
    # Reversed type over artwork can leave scattered punctuation and single
    # syllables. A credible label, a phrase or a quantity preserves the block,
    # including adjacent low-confidence words.
    for word in spans:
        text = word.text.strip()
        if len(spans) == 1 and text.isalnum():
            return True
        if re.search(r"[^\W\d_]{4}|\d[\d,.]*\s*(?:원|일|개월|년|시간|%|건)", text):
            return True
        if re.fullmatch(r"\d(?:[.,]?\d)+", text) or (word.confidence >= 60 and re.search(r"[^\W_]{2}", text)):
            return True
    return False


def image_words(page, native, regions):
    left, top, right, bottom = page.cropbox
    width, height = right - left, bottom - top
    if not (math.isfinite(width * height) and width > 0 and height > 0):
        raise DocumentError(INVALID)
    scale = min(300 / 72, math.sqrt(MAX_PIXELS / (width * height)), 6000 / max(width, height))
    # Match the raster density on full-page scans to limit interpolation artifacts.
    if len(page.images) == 1 and not native:
        region = page.images[0]
        if region["width"] >= width * .95 and region["height"] >= height * .95:
            scale = min(scale, max(3.0, region["srcsize"][0] / region["width"]))
    raster = page.to_image(resolution=72 * scale, antialias=True).original
    gray = raster.convert("L")
    preview = raster.copy()
    preview.thumbnail((1000, 1000))
    rects = bars(preview, (0, 0, raster.width, raster.height))
    for x0, y0, x1, y1 in rects:
        # Isolate dark printed labels from chromatic fill and pale gridlines.
        pad = min(x1 - x0, 45 * scale)
        bounds = (max(0, int(x0)-3), max(0, int(y0-pad)),
                  min(gray.width, int(x1)+4), min(gray.height, int(y1)+4))
        piece = raster.crop(bounds)
        saturated = piece.convert("HSV").getchannel("S").point(lambda p: 255 if p > 50 else 0)
        label = piece.convert("L").point(lambda p: 255 if p > 155 else p)
        saturated.paste(0, (0, 0, piece.width, max(0, int(y0)-bounds[1]-3)))
        label.paste(255, (0, 0, *label.size), saturated)
        gray.paste(label, bounds)
    del raster, preview
    sx, sy = gray.width / width, gray.height / height

    def pixels(x0, y0, x1, y1):
        return (max(0, math.floor((x0 - left) * sx)), max(0, math.floor((y0 - top) * sy)),
                min(gray.width, math.ceil((x1 - left) * sx)), min(gray.height, math.ceil((y1 - top) * sy)))

    if regions is None:
        canvas = gray
    else:
        # Only pixels inside embedded images are candidates on a mixed page.
        canvas = Image.new("L", gray.size, 255)
        for region in regions:
            box = pixels(region["x0"], region["top"], region["x1"], region["bottom"])
            if box[0] < box[2] and box[1] < box[3]:
                canvas.paste(gray.crop(box), box)
    boxes = (pixels(w.left - 0.5, w.top - 0.5, w.right + 0.5, w.bottom + 0.5) for w in native)
    covered, dark = mask_native_text(canvas, boxes, sx)
    remove_grid(canvas, sx)
    ink = canvas.point(lambda pixel: 255 if pixel < 220 else 0).getbbox()
    if not ink:
        return []
    margin = 12
    image = ImageOps.expand(canvas.crop(ink), border=margin, fill=255)
    spans = read_ocr(image, round(sx * 72))
    if covered is not None:
        spans = [w for w in spans if not overlaps_native(w, covered, ink[0] - margin, ink[1] - margin)]
        # Never discard a scan or a page with missing PDF glyphs this way.
        if dark and regions is not None and not has_image_text(spans):
            return []
    if not native and quality(spans) < 72 and (page.rotation or not has_readable_lines(spans)):
        # Scans can have sideways pixels or an incorrect PDF Rotate attribute.
        # Whole-image pages have no native text to align with, so the corrected
        # coordinates can also be used to order the recovered rows.
        for angle in dict.fromkeys((page.rotation, 90, 270, 180)):
            if angle:
                candidate = read_ocr(image.rotate(angle, expand=True), round(sx * 72))
                if quality(candidate) > quality(spans):
                    spans = candidate
                    for word in spans:
                        word.rotated = True
                if quality(spans) >= 85:
                    break
    if not native and not rects and not any(w.rotated for w in spans) and quality(spans) < 85:
        angle = deskew_angle(image)
        if angle:
            corrected = image.rotate(angle, Image.Resampling.BICUBIC, expand=True, fillcolor=255)
            candidate = read_ocr(corrected, round(sx * 72))
            if quality(candidate) > quality(spans) and has_readable_lines(candidate):
                spans = candidate
                for word in spans:
                    word.rotated = True
    if not spans and not native:
        raise DocumentError(f"{page.page_number}쪽에서 글자를 인식하지 못했습니다. 스캔 방향과 선명도를 확인해 주세요.")
    check_amounts(image, spans, round(sx * 72), recognize)
    for span in spans:
        span.left = left + (span.left + ink[0] - margin) / sx
        span.right = left + (span.right + ink[0] - margin) / sx
        span.top = top + (span.top + ink[1] - margin) / sy
        span.bottom = top + (span.bottom + ink[1] - margin) / sy
    return spans


def quality(spans):
    total = sum(len(span.text) for span in spans)
    return sum(len(span.text) * span.confidence for span in spans) / total if total else 0


def has_readable_lines(spans):
    # Diagrams and table borders can lower the mean even when several lines
    # read upright. Isolated digits and punctuation are weak orientation cues.
    readable_lines = letters = 0
    for row in lines(spans):
        count = sum(sum(char.isalpha() for char in span.text)
                    for span in row if span.confidence >= 75)
        if count >= 3:
            readable_lines += 1
            letters += count
            if readable_lines >= 3 and letters >= 20:
                return True
    return False


def recognize(png, dpi, output, language, *, psm=6):
    try:
        subprocess.run(
            ["tesseract", "stdin", str(output), "-l", language, "--dpi", str(max(1, dpi)),
             "--psm", str(psm), "-c", "preserve_interword_spaces=1", "txt", "tsv"],
            input=png, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    except (OSError, subprocess.CalledProcessError):
        raise DocumentError("PDF 문자 인식에 실패했습니다. 서버의 한국어·영어 OCR 설치 상태를 확인해 주세요.") from None
    return output.with_suffix(".txt").read_text(encoding="utf-8")


def ocr_cells(text, words):
    # TSV may split a Korean word into syllables. Use TXT's actual spelling
    # and match its column gaps to TSV boxes so mixed rows retain their order.
    cells = re.split(r"\s{3,}", text)
    matched = []
    offset = 0
    for cell in cells:
        compact = "".join(cell.split())
        start, length = offset, 0
        while offset < len(words) and length < len(compact):
            length += len(words[offset]["text"].strip())
            offset += 1
        entries = words[start:offset]
        if not entries or "".join(r["text"].strip() for r in entries) != compact:
            return [(" | ".join(cells), words)]
        matched.append((cell, entries))
    return matched if offset == len(words) else [(" | ".join(cells), words)]


def read_ocr(image, dpi):
    buffer = BytesIO()
    image.save(buffer, format="PNG", compress_level=1)
    png = buffer.getvalue()
    with TemporaryDirectory() as tmp:
        output = Path(tmp) / "page"
        # Korean financial tables are read best with the Korean model first.
        # Invoke bilingual recognition for predominantly Latin text.
        printed = recognize(png, dpi, output, "kor")
        hangul = len(re.findall("[가-힣]", printed))
        if not hangul or len(re.findall("[A-Za-z]", printed)) > hangul:
            printed = recognize(png, dpi, output, "eng+kor")
        with output.with_suffix(".tsv").open(encoding="utf-8") as data:
            rows = [row for row in csv.DictReader(data, delimiter="\t", quoting=csv.QUOTE_NONE)
                    if row["level"] == "5" and row["text"].strip()]
    groups = [list(group) for _, group in groupby(rows, lambda r: (r["block_num"], r["par_num"], r["line_num"]))]
    text_lines = [line.strip() for line in printed.splitlines() if line.strip()]
    spans = []
    for i, group in enumerate(groups):
        text = text_lines[i] if len(text_lines) == len(groups) else " ".join(r["text"] for r in group)
        for value, entries in ocr_cells(text, group):
            spans.append(Span(value, min(int(r["left"]) for r in entries), min(int(r["top"]) for r in entries),
                              max(int(r["left"]) + int(r["width"]) for r in entries),
                              max(int(r["top"]) + int(r["height"]) for r in entries),
                              min(float(r["conf"]) for r in entries)))
    return spans


def page_words(page):
    native = []
    unreadable = False
    visible = page.crop(page.cropbox, strict=False)
    for item in visible.dedupe_chars().extract_words():
        if MISSING_GLYPH.search(item["text"]):
            unreadable = True
        else:
            native.append(Span(item["text"], item["x0"], item["top"], item["x1"], item["bottom"]))
    if not native or unreadable:
        return native + image_words(page, native, None)
    if visible.images:
        return native + image_words(page, native, visible.images)
    return native


def lines(words):
    row = []
    for word in sorted(words, key=lambda item: item.middle):
        if row and word.middle - row[0].middle > max(2, min(word.height, row[0].height) * 0.55):
            yield sorted(row, key=lambda item: item.left)
            row = []
        row.append(word)
    if row:
        yield sorted(row, key=lambda item: item.left)


def columns(row):
    cells = []
    current = []
    for span in row:
        if current and span.left - current[-1].right > 1.5 * max(span.height, current[-1].height):
            cells.append(current)
            current = []
        current.append(span)
    cells.append(current)
    return [((cell[0].left + cell[-1].right) / 2, " ".join(s.text for s in cell)) for cell in cells]


def table_line(cells, headers):
    values = [text for _, text in cells]
    if len(cells) > 1 and all(HEADER.search(text) for text in values):
        return " | ".join(values), cells
    if headers and len(cells) == len(headers):
        # Only carry headings while values stay in their original columns.
        bounds = [(a[0] + b[0]) / 2 for a, b in zip(headers, headers[1:])]
        edges = [-math.inf, *bounds, math.inf]
        if all(edges[i] < x < edges[i + 1] for i, (x, _) in enumerate(cells)):
            return " | ".join(f"{h} · {value}" for (_, h), value in zip(headers, values)), headers
    return " | ".join(values), []


def page_rows(page, get_blocks=None):
    native_lines = list(lines(page_words(page)))
    ordered = [word for row in native_lines for word in row]
    layout = recover(page, ordered)
    review_columns = False
    if (not layout.rows and not layout.tables and not page.rotation
            and tuple(page.cropbox) == (0, 0, page.width, page.height) and parallel_articles(native_lines, page.width)):
        bands = None
        if (len(page.images) == 1 and page.images[0]["width"] >= .95 * page.width
                and page.images[0]["height"] >= .95 * page.height
                and all(w.confidence is not None and not w.rotated for w in ordered)):
            bands = scan_bands(native_lines, ordered, page.width)
            review_columns = not bands
        elif get_blocks is not None and not page.images:
            blocks = get_blocks(page.page_number)
            bands = column_bands(list(separate_fused_blocks(blocks, native_lines, page.width)), ordered, page.width)
        if bands:
            output = []
            for label, group in bands:
                for row in lines(group):
                    text = " ".join(w.text for w in row)
                    pos = f"{page.page_number}쪽 · {label}{len(output) + 1}행"
                    output.append((pos + ocr_mark(row), text))
            return layout, output
    rows = list(layout.rows)
    for row in lines(w for w in ordered if id(w) not in layout.consumed):
        rows.append((row[0].middle, "", "", row))
    headers = []
    output = []
    for number, (_, locator, text, row) in enumerate(sorted(rows, key=lambda r: r[0]), 1):
        if locator:
            headers = []
        else:
            text, headers = table_line(columns(row), headers)
            locator = f"{number}행"
        locator += ocr_mark(row, review_columns)
        output.append((f"{page.page_number}쪽 · {locator}", text))
    return layout, output


def ocr_mark(row, review=False):
    scores = [w.confidence for w in row if w.confidence is not None]
    if not scores:
        return ""
    if review:
        return COLUMN_REVIEW
    return " (OCR · 원문 확인)" if min(scores) < 60 else " (OCR)"


def extract(content):
    sections, headings = Sections(), {}
    artifacts = os.environ.get("VOC_POLICY_PDF_DOCLING_MODELS")
    blocks = None

    def get_blocks(number):
        nonlocal blocks
        if blocks is None:
            blocks = read_blocks(content, artifacts)
        return blocks.get(number, ())

    with pdfplumber.open(BytesIO(content), unicode_norm="NFC") as pdf:
        if pdf.doc.encryption:
            raise DocumentError(ENCRYPTED)
        if len(pdf.pages) > MAX_PAGES:
            raise DocumentError(f"PDF는 최대 {MAX_PAGES}쪽까지 등록할 수 있습니다. 문서를 분할해 주세요.")
        for page in pdf.pages:
            location = f"{page.page_number}쪽"
            layout, rows = page_rows(page, get_blocks if artifacts else None)
            for position, text in rows:
                level = article_level(text)
                if level:
                    set_heading(headings, level, text)
                path = tuple(headings.values()) or (location,)
                scope = layout.scopes.get(position.removeprefix(location + " · "))
                sections.add((*path, scope) if scope else path, position, text)
            page.close()
    return sections.finish()


def main():
    # Limit native rendering/decompression in this short-lived process on the
    # Linux deployment. The wall-clock deadline is enforced by the parent.
    if sys.platform.startswith("linux"):
        import resource
        limit = (4 if os.environ.get("VOC_POLICY_PDF_DOCLING_MODELS") else 1) * 1024**3
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (limit if hard == resource.RLIM_INFINITY else min(limit, hard), hard))
    try:
        result = {"sections": extract(sys.stdin.buffer.read(MAX_FILE + 1))}
    except DocumentError as error:
        result = {"error": str(error)}
    except (PDFEncryptionError, PDFPasswordIncorrect):
        result = {"error": ENCRYPTED}
    except PdfminerException as error:
        cause = error.args[0] if error.args else None
        result = {"error": ENCRYPTED if isinstance(cause, (PDFEncryptionError, PDFPasswordIncorrect)) else INVALID}
    except Exception:
        # Never expose third-party parser messages or partially parsed pages.
        result = {"error": INVALID}
    json.dump(result, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
