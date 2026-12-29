"""Standalone image parser. Invoke from a worker, never the HTTP request thread."""
from datetime import date
from io import BytesIO
from pathlib import Path
import re

from PIL import Image, ImageChops, ImageOps

from .document import FILE_SIZE_ERROR, MAX_FILE, DocumentError, Sections, article_level, set_heading
from .image_codes import check_codes
from .image_numbers import cross_check
from .scan_geometry import prepare_scan
from .image_preprocessing import lighting_only
from .image_grid import grid_lines, prepare_grid, validate_grid
from .ocr_common import RAW_PIXEL_LIMIT, ocr_mark, read_ocr
from .parse_policy import IMAGE_FORMATS
from .pdf_amounts import printed_commas

MAX_PIXELS = 12_000_000
MAX_SIDE = 12_000
LARGE_SCAN_PIXELS = 8_000_000


def decode_image(filename, content):
    expected = IMAGE_FORMATS.get(Path(filename).suffix.lower()[1:])
    if not expected:
        raise DocumentError("지원하지 않는 이미지 형식입니다.")
    if not content or len(content) > MAX_FILE:
        raise DocumentError(FILE_SIZE_ERROR)
    try:
        with Image.open(BytesIO(content), formats=[expected]) as source:
            if source.width * source.height > MAX_PIXELS or max(source.size) > MAX_SIDE:
                raise DocumentError("이미지 크기는 1,200만 화소 및 한 변 12,000픽셀 이하로 제한됩니다.")
            if getattr(source, "is_animated", False):
                raise DocumentError("움직이는 이미지는 한 장씩 분리해 주세요.")
            # Check integrity before decompressing. Reopen after verify().
            source.verify()
        with Image.open(BytesIO(content), formats=[expected]) as source:
            image = ImageOps.exif_transpose(source)
            if "A" in image.getbands() or "transparency" in image.info:
                rgba = image.convert("RGBA")
                background = Image.new("RGB", image.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                return background
            return image.convert("RGB")
    except DocumentError:
        raise
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError) as error:
        raise DocumentError("이미지 형식과 파일 손상 여부를 확인해 주세요.") from error


AMOUNT = re.compile(r"(?<![\d.,])([1-9]\d{0,2}\.\d{3})\s*원")
DATE = re.compile(r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일")


def needs_review(text):
    for parts in DATE.findall(text):
        try:
            date(*map(int, parts))
        except ValueError:
            return True
    return bool(re.search(r"\d\.\d{3}\s*원|(?:\d[OIlo]|[OIlo]\d)\s*(?:년|월|일|시간|원)", text))


def verify_amount(image, span):
    """Require one plausible printed comma AND independent OCR matching all digits."""
    matches = list(AMOUNT.finditer(span.text))
    if (len(matches) != 1 or span.text.count("원") != 1 or span.rotated
            or span.height > 256 or span.right - span.left > 2400):
        return
    match = matches[0]
    number = match[1].replace(".", ",")
    box = (max(0, span.left-3), max(0, span.top-5),
           min(image.width, span.right+3), min(image.height, span.bottom+6))
    gray = image.crop(box).convert("L")
    ink = gray.point(lambda v: 255 if v < 160 else 0)
    strips = [m.span() for m in re.finditer(b"\x01+", bytes(ink.getprojection()[0]))]
    candidates = []
    for i in range(len(strips)-len(number)):
        segment = strips[i:i+len(number)]
        if any(end-start < 3 for start, end in segment):
            continue
        left, right = segment[0][0], segment[-1][1]
        piece = gray.crop((left, 0, strips[i+len(number)][1], gray.height))
        if printed_commas(piece, number):
            candidates.append(gray.crop((left, 0, right, gray.height)))
    if len(candidates) != 1:
        return
    try:
        second = read_ocr(ImageOps.expand(candidates[0], border=14, fill=255), 300, language="eng", psm=7)
    except DocumentError:
        return
    if "".join(s.text.strip() for s in second) == number:
        span.text = span.text[:match.start(1)] + number + span.text[match.end(1):]


def parse_image(filename, content, *, preprocess=lighting_only):
    """Return the same citable sections as the PDF parser, in oriented pixel space."""
    image = decode_image(filename, content)
    if preprocess is not None:
        image = preprocess(image)
    image, geometry = prepare_scan(image)
    image, grid = prepare_grid(image)
    sections, headings = Sections(), {}
    # A single byte per pixel is lossless only if all three channels agree.
    if image.mode == "RGB" and image.width * image.height <= RAW_PIXEL_LIMIT:
        red, green, blue = image.split()
        if not ImageChops.difference(red, green).getbbox() and not ImageChops.difference(red, blue).getbbox():
            image = red
    # Dense 10 MP scans can exceed a minute on a single worker CPU.
    timeout = 120 if image.width * image.height >= LARGE_SCAN_PIXELS else 60
    spans = read_ocr(image, 300, timeout=timeout, keep_words=True)
    validate_grid(grid, spans)
    code_review = check_codes(image, spans)
    for span in [s for s in spans if AMOUNT.search(s.text)][:8]:
        verify_amount(image, span)
    review = cross_check(image, spans)
    for row in grid_lines(grid, spans):
        body = " | ".join(span.text.strip() for span in row)
        level = article_level(body)
        if level:
            set_heading(headings, level, body)
        bounds = (min(w.left for w in row), min(w.top for w in row),
                  max(w.right for w in row), max(w.bottom for w in row))
        locator = "이미지 영역 (%d,%d)-(%d,%d)px" % geometry.locator(bounds)
        # Keep unresolved punctuation visible for review.
        marker = ocr_mark(row)
        if needs_review(body) or any(id(span) in review for span in row):
            marker = " (OCR · 수치 원문 확인)"
        if any(id(span) in code_review for span in row):
            marker = " (OCR · 코드 및 수치 원문 확인)"
        sections.add(tuple(headings.values()) or ("이미지",), locator + marker, body)
    return sections.finish()
