"""Recheck uncertain identifiers in product descriptions with bounded OCR work."""
from collections import defaultdict
import re

from PIL import Image, ImageOps

from .document import DocumentError
from .ocr_common import read_ocr

_CONTEXT = re.compile(r"모델|상품|제품|상자|표기|포장|규격|세트|품번|코드|구성|확장형|기본형|부품|교환할")
_CANDIDATE = re.compile(r"[A-Za-z!/\\|1\[\]]{1,3}[0-9]{1,5}|[0-9]{1,5}")
_CODE = re.compile(r"[A-Z]{1,3}[0-9]{1,5}")
_UNIT = re.compile(r"\s*(?:원|개|장|년|월|일|시|분|회|세트|cm|mm|%)")
_PRODUCT = re.compile(r"\s*(?:표기|모델|상자|코드|확장형|기본형|규격|제품|연결핀|가격)")
_MODEL = re.compile(r"(?:모델|확장형|기본형|품번|코드|제품)\s+$")
_COUNT = re.compile(r"\s+(?:[0-9]{1,3}|한|두|세|네)\s*세트")
_PARTICLE = re.compile(r"(?:은|는|을|를|이|가|으로|인지)(?:\s|$)")
_LIMIT = 16
_HEIGHTS = (32, 40, 28, 36)


def candidates(spans):
    for span in spans:
        if span.rotated or not _CONTEXT.search(span.text):
            continue
        for index, (token, x, y, w, h, confidence) in enumerate(span.words):
            original = token.strip("()[]")
            if (not 6 <= h <= 92 or not 6 <= w <= 240 or confidence >= 85
                    or not _CANDIDATE.fullmatch(original) or span.text.count(token) != 1):
                continue
            start = span.text.index(token)
            before, after = span.text[:start], span.text[start+len(token):]
            attached = token.startswith("(") and token.endswith(")") and _MODEL.search(before + " ")
            if before and before[-1] not in " (" and not attached:
                continue
            if _UNIT.match(after):
                continue
            if after and after[0] not in " )(":
                # OCR can join the case marker to the preceding code in plain
                # text even when the TSV correctly separates the two boxes.
                if original.isdigit() or not _PARTICLE.match(after) or index+1 >= len(span.words):
                    continue
                following = span.words[index+1]
                if not after.startswith(following[0]) or following[1] < x+6:
                    continue
                w = min(w, following[1]-x)
            if original.isdigit():
                # Restrict low-confidence digit fragments to a model slot.
                # A lone narrow digit is not evidence of a missing prefix.
                if len(original) == 1 and w < 1.4*h:
                    continue
                if not (_PRODUCT.match(after) or _COUNT.match(after)
                        or (_MODEL.search(before) and re.match(r"\s+\d{1,3}(?:,\d{3})+원", after))):
                    continue
            yield span, token, (x, y, w, h)


def _batch(image, items):
    # Separate scales by blank rows. A single Tesseract process reads all
    # tiles, bounded to 64 rows even on long product sheets.
    pitch = 80
    canvas = Image.new("L", (280, pitch*len(items)*len(_HEIGHTS)), 255)
    for i, (_, _, (x, y, w, h)) in enumerate(items):
        # Keep narrow code boxes separate from neighbouring Korean glyphs.
        # Tall TSV boxes can include blank lines above and below the digits.
        box = image.crop((x, y, min(image.width, x+w), min(image.height, y+h))).convert("L")
        ink = box.point(lambda b: 255 if b < 170 else 0).getbbox()
        if not ink:
            continue
        tight = ImageOps.expand(box.crop(ink), border=2, fill=255)
        padded = image.crop((max(0, x-2), max(0, y-2), min(image.width, x+w+2), min(image.height, y+h+2)))
        for j, height in enumerate(_HEIGHTS):
            tile = padded if j < 2 else tight
            width = round(tile.width*height/tile.height)
            if not 8 <= width <= 240:
                continue
            resized = tile.resize((width, height)).point(lambda b: 0 if b < 170 else 255)
            canvas.paste(resized, (20, (j*len(items)+i)*pitch+8))
    grouped = defaultdict(list)
    for word in read_ocr(canvas, 300, language="eng", timeout=6):
        grouped[int(word.middle//pitch)].append(word)
    results = defaultdict(list)
    for line, row in grouped.items():
        if len(row) == 1 and row[0].top >= line*pitch and row[0].bottom <= (line+1)*pitch:
            results[line % len(items)].append((row[0].text.strip("()"), row[0].confidence or 0))
    return results


def check_codes(image, spans):
    items, review = [], set()
    for item in candidates(spans):
        review.add(id(item[0]))
        if len(items) < _LIMIT:
            items.append(item)
    if not items:
        return review
    try:
        results = _batch(image, items)
    except DocumentError:
        return review
    for i, (span, token, _) in enumerate(items):
        votes = [(text, score) for text, score in results.get(i, ()) if _CODE.fullmatch(text)]
        if len({text for text, _ in votes}) != 1:
            continue
        scores = sorted((score for _, score in votes), reverse=True)
        if len(scores) < 2 or scores[0] < 80 or scores[1] < 50:
            continue
        code = votes[0][0]
        suffix = re.search(r"[0-9]+$", code)[0]
        raw = token.strip("()[]")
        if raw.endswith(suffix) and span.text.count(token) == 1:
            span.text = span.text.replace(token, token.replace(raw, code), 1)
    return review
