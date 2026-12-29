"""Recheck small identifier tokens in isolation, never reinterpret amounts or dates."""
from collections import defaultdict
import re

from PIL import Image

from .document import DocumentError
from .ocr_common import read_ocr

_CONTEXT = re.compile(r"모델|상품|제품|상자|표기|포장|규격|세트|품번|코드|구성|확장형|기본형|부품")
_CANDIDATE = re.compile(r"[A-Za-z!/\\|1\[\]]{1,3}[0-9]{1,5}|[0-9]{2,5}")
_CODE = re.compile(r"[A-Z]{1,3}[0-9]{1,5}")
_LIMIT = 16


def candidates(spans):
    for span in spans:
        if span.rotated or not _CONTEXT.search(span.text):
            continue
        for token, x, y, w, h, confidence in span.words:
            original = token.strip("()[]")
            if (not 6 <= h <= 92 or not 6 <= w <= 240 or confidence >= 85
                    or not _CANDIDATE.fullmatch(original) or span.text.count(token) != 1):
                continue
            start = span.text.index(token)
            stop = start + len(token)
            if ((start and span.text[start-1] not in " (") or
                    (stop < len(span.text) and span.text[stop] not in " )(")):
                continue
            # A separate unit can be a price, quantity or date, never a code.
            if re.match(r"\s*(?:원|개|장|년|월|일|시|분|회|세트|cm|mm|%)", span.text[stop:]):
                continue
            if original.isdigit() and not re.match(r"\s*(?:표기|모델|상자|코드|확장형|기본형|규격|제품)", span.text[stop:]):
                continue
            yield span, token, (x, y, w, h)


def _batch(image, items, height):
    # Use two bounded OCR calls per page, independent of the number of lines.
    pitch = 112
    canvas = Image.new("L", (280, pitch*len(items)), 255)
    for i, (_, _, (x, y, w, h)) in enumerate(items):
        tile = image.crop((max(0, x-2), max(0, y-2), min(image.width, x+w+2), min(image.height, y+h+2)))
        width = round(tile.width*height/tile.height)
        if not 8 <= width <= 240:
            continue
        tile = tile.resize((width, height)).point(lambda b: 0 if b < 170 else 255)
        canvas.paste(tile, (20, i*pitch+8))
    grouped = defaultdict(list)
    for word in read_ocr(canvas, 300, language="eng", timeout=6):
        grouped[int(word.middle//pitch)].append(word)
    return {i: (row[0].text.strip("()"), row[0].confidence or 0)
            for i, row in grouped.items() if len(row) == 1}


def check_codes(image, spans):
    items, review = [], set()
    for item in candidates(spans):
        review.add(id(item[0]))
        if len(items) < _LIMIT:
            items.append(item)
    if not items:
        return review
    try:
        first, second = (_batch(image, items, h) for h in (32, 40))
    except DocumentError:
        return review
    for i, (span, token, _) in enumerate(items):
        code, score = first.get(i, ("", 0))
        again, other = second.get(i, ("", 0))
        if (code != again or not _CODE.fullmatch(code) or min(score, other) < 50
                or max(score, other) < 80):
            continue
        suffix = re.search(r"[0-9]+$", code)[0]
        raw = token.strip("()")
        if raw.endswith(suffix) and span.text.count(token) == 1:
            span.text = span.text.replace(token, token.replace(raw, code), 1)
    return review
