"""Bounded second pass for Korean policy scans. Keep uncertain digits for review."""
from collections import defaultdict
import re

from PIL import Image, ImageOps

from .document import DocumentError
from .ocr_common import read_ocr

MONEY = re.compile(r"(?<![\d.,])([1-9](?:\d{0,2}[ \t]+\d{3}|[\d,./]{3,12}\d))\s*원")
ARTICLE = re.compile(r"^제\s*(\d{1,4})\s*조\s*[(（]")
MISSING = re.compile(r"^제\s*조\s*[(（]")
MAX_AMOUNTS = 48


def split_tall_neighbors(boxes, symbols):
    """A Korean stem or the won unit can be as narrow as a printed digit."""
    # Only cut outside a visible comma bracketed by four aligned digits.
    # A fourth trailing digit of the same height remains ambiguous.
    for i in range(1, len(boxes) - 3):
        if symbols[i-1:i+4] != list("D,DDD"):
            continue
        digits = [boxes[i-1], *boxes[i+1:i+4]]
        top = min(b[2] for b in digits)
        bottom = max(b[3] for b in digits)
        height = bottom - top
        if any(b[2] - top > 2 or bottom - b[3] > 2 for b in digits):
            continue
        for indices in (range(i-2, max(-1, i-5), -1), (i+4,)):
            for j in indices:
                if j >= len(boxes) or symbols[j] != "D":
                    break
                _, _, y1, y2 = boxes[j]
                if y1 < top and y2 > bottom and y2 - y1 >= 1.15 * height:
                    symbols[j] = " "
                    break


def printed_groups(line):
    """Separate printed digits by vertical whitespace. A comma falls below the baseline."""
    ink = line.point(lambda v: 255 if v < 160 else 0)
    boxes = []
    for match in re.finditer(b"\x01+", bytes(ink.getprojection()[0])):
        x, y = match.span()
        _, top, _, bottom = ink.crop((x, 0, y, line.height)).getbbox()
        boxes.append((x, y, top, bottom))
    symbols = []
    for j, (x, y, top, bottom) in enumerate(boxes):
        h = bottom - top
        if 0 < j < len(boxes) - 1:
            left, right = boxes[j-1], boxes[j+1]
            height = min(left[3]-left[2], right[3]-right[2])
            if (height >= 12 and h < height * .48
                    and bottom - max(left[3], right[3]) >= max(2, .08 * height)
                    and top > max(left[2], right[2]) + .6 * height):
                symbols.append(",")
                continue
            # A digit and a low comma may touch in compressed scans.
            if (height >= 12 and .7 * height <= h <= 1.4 * height
                    and .4 * height <= y-x <= height and bottom - max(left[3], right[3]) >= .12 * height
                    and abs(left[3]-right[3]) <= 2 and abs(left[2]-right[2]) <= 2):
                symbols.append("J")
                continue
        symbols.append("D" if h >= 12 and .17 * h <= y-x <= .85 * h else " ")
    split_tall_neighbors(boxes, symbols)
    for group in re.finditer(r"(?<![D,J])(?:D{1,3},|D{0,2}J)DDD(?:,DDD){0,2}(?![D,J])", "".join(symbols)):
        glyphs = boxes[group.start():group.end()]
        if max(r[3] for r in glyphs) - min(r[3] for r in glyphs) > .45 * line.height:
            continue
        width = glyphs[-1][1] - glyphs[0][0]
        if width <= 320:
            yield line.crop((glyphs[0][0], 0, glyphs[-1][1], line.height)), group[0].replace("J", "D,")


def recognize_batch(candidates, scale):
    # Two OCR calls per image, independent of the number of amounts.
    pitch = 80 * scale
    page = Image.new("L", (352 * scale, pitch * len(candidates)), 255)
    for i, (_, _, crop, _) in enumerate(candidates):
        tile = crop.resize((crop.width * scale, crop.height * scale)) if scale != 1 else crop
        page.paste(tile, (16 * scale, i * pitch + 8 * scale))
    hits = defaultdict(list)
    for word in read_ocr(page, 300, language="eng"):
        hits[int(word.middle // pitch)].append(word)
    out = {}
    for i, words in hits.items():
        if len(words) == 1 and (words[0].confidence or 0) >= 85:
            out[i] = words[0].text.strip()
    return out


def close_digits(a, b):
    """Allow one edit in the leading group only, with the same trailing digits."""
    # A correctly grouped value must never lose a leading digit when a
    # taller neighbouring glyph is split off. Ambiguity requires review.
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", a) and len(a) > len(b):
        return False
    a, b = re.sub(r"\D", "", a), b.replace(",", "")
    if a[-3:] != b[-3:] or abs(len(a)-len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    long, short = sorted((a, b), key=len, reverse=True)
    return any(long[:i]+long[i+1:] == short for i in range(len(long)-3))


def _decimal_crops(image, span, matches):
    # Tall line boxes may cross an adjacent row. A unique TSV word lets us
    # isolate just the amount without guessing which printed group it was.
    for match in matches:
        token = match[1]
        if not re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", token) or span.text.count(token) != 1:
            continue
        words = [word for word in span.words if word[0] == token]
        if len(words) != 1:
            continue
        _, x, y, w, h, _ = words[0]
        if not (12 <= h <= 56 and 24 <= w <= 320):
            continue
        line = image.crop((max(0, x-3), max(0, y-2), min(image.width, x+w+2),
                           min(image.height, y+h+3))).convert("L")
        groups = list(printed_groups(line))
        if len(groups) == 1 and groups[0][1] == re.sub(r"\d", "D", token.replace(".", ",")):
            # Literal digits constrain this retry to punctuation only.
            yield match, groups[0][0], token.replace(".", ",")


def check_money(image, spans, review):
    candidates = []
    for i, span in enumerate(spans):
        matches = list(MONEY.finditer(span.text))
        if not matches:
            continue
        if (span.rotated or not 12 <= span.height <= 96 or not 0 < span.right - span.left <= 3200
                or len(candidates) + len(matches) > MAX_AMOUNTS):
            review.add(i)
            continue
        line = image.crop((span.left, span.top, span.right, span.bottom)).convert("L")
        groups = list(printed_groups(line)) if span.height <= 64 else []
        if len(groups) != len(matches):
            review.add(i)
            candidates.extend((i, *item) for item in _decimal_crops(image, span, matches))
            continue
        candidates.extend((i, m, crop, pattern) for m, (crop, pattern) in zip(matches, groups))
    if not candidates:
        return
    first = recognize_batch(candidates, 1)
    # The Korean pass, the digit geometry, and the English crop already
    # agree. Keep the enlarged pass for any correction or uncertainty.
    if all(first.get(j) == match[1] and re.fullmatch(pattern.replace("D", "[0-9]"), match[1])
           for j, (_, match, _, pattern) in enumerate(candidates)):
        return
    second = recognize_batch(candidates, 2)
    for j in reversed(range(len(candidates))):
        i, m, _, pattern = candidates[j]
        number = first.get(j)
        if not number or second.get(j) != number or not re.fullmatch(pattern.replace("D", "[0-9]"), number):
            review.add(i)
            continue
        if m[1] != number:
            review.add(i)
            if close_digits(m[1], number):
                text = spans[i].text
                spans[i].text = text[:m.start(1)] + number + text[m.end(1):]


def check_headings(image, spans, review):
    previous = None
    pending = None
    budget = 4
    for i, span in enumerate(spans):
        if MISSING.match(span.text):
            if pending is not None:
                previous = None  # Ambiguous gap with multiple unreadable headings.
            pending = i
            review.add(i)
            continue
        match = ARTICLE.match(span.text)
        if not match:
            continue
        current = int(match[1])
        if pending is not None and previous is not None and current == previous+2 and budget:
            line = spans[pending]
            if not line.rotated and 0 < line.height <= 96 and 0 < line.right - line.left <= 1600:
                budget -= 1
                crop = image.crop((line.left, line.top, line.right, line.bottom)).convert("L")
                zoom = crop.resize((crop.width*2, crop.height*2))
                retry = read_ocr(ImageOps.expand(zoom, 12, 255), 300, psm=7)
                if len(retry) == 1:
                    check = ARTICLE.match(retry[0].text)
                    if check and int(check[1]) == current-1 and (retry[0].confidence or 0) >= 60:
                        line.text = re.sub(r"^제\s*조", f"제{check[1]}조", line.text, count=1)
        pending, previous = None, current


def cross_check(image, spans):
    review = set()
    for check in (check_headings, check_money):
        try:
            check(image, spans, review)
        except DocumentError:
            review.update(i for i, s in enumerate(spans) if MONEY.search(s.text) or MISSING.match(s.text))
    return {id(spans[i]) for i in review}
