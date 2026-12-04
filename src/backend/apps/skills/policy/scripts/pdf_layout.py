"""Conservative recovery of ruled grids and printed vertical bar labels."""

import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field

from PIL import Image

from .document import HEADER
from .pdf_fees import WON, collect_fees
from .pdf_rate_columns import native_rate_columns, rate_columns

NUMBER = re.compile(r"[+-]?\d+(?:,\d{3})*(?:\.\d+)?%?")


@dataclass
class Layout:
    tables: list = field(default_factory=list)
    points: dict = field(default_factory=dict)
    # Each replacement retains its source words for OCR warnings.
    rows: list = field(default_factory=list)
    consumed: set = field(default_factory=set)
    scopes: dict = field(default_factory=dict)

    def add(self, y, location, text, words):
        self.rows.append((y, location, text, words))
        self.consumed.update(id(w) for w in words)


def parallel_rules(mask, scale):
    """Group thin parallel rules by common endpoints in raster coordinates."""
    groups = defaultdict(list)
    width, height = mask.size
    raw = mask.tobytes()
    pattern = re.compile(b"\x01{%d,}" % max(18, round(scale * 26)))
    for y in range(height):
        offset = y * width
        for run in pattern.finditer(raw, offset, offset + width):
            key = (run.start() - offset, run.end() - offset - 1)
            strokes = groups[key]
            if strokes and strokes[-1][1] == y - 1:
                strokes[-1][1] = y
            else:
                strokes.append([y, y])
    for (start, end), strokes in groups.items():
        lines = [(a + b) / 2 for a, b in strokes if b - a <= 3 * scale]
        if lines:
            yield start, end, lines


def has_partial_rule(groups, across, down):
    # Interior dividers ending at a column boundary signal merged cells.
    # Rules entirely inside a cell belong to a possible child grid.
    endpoints = {round(v) + delta for v in across for delta in range(-3, 4)}
    for start, end, levels in groups:
        if start not in endpoints or end not in endpoints:
            continue
        if abs(start - across[0]) < 4 and abs(end - across[-1]) < 4:
            continue
        if any(down[0] < y < down[-1] for y in levels):
            return True
    return False


def grids(image, box):
    left, top, right, bottom = box
    sx, sy = image.width / (right - left), image.height / (bottom - top)
    ink = image.convert("L").point(lambda p: int(p < 155))
    horizontal = list(parallel_rules(ink, sx))
    if not any(len(ys) >= 3 for _, _, ys in horizontal):
        return
    vertical = list(parallel_rules(ink.transpose(Image.Transpose.TRANSPOSE), sy))
    columns = [group for group in vertical if 3 <= len(group[2]) <= 200]
    for x0, x1, ys in horizontal:
        if not 3 <= len(ys) <= 200:
            continue
        for y0, y1, xs in columns:
            if max(abs(x0 - xs[0]), abs(x1 - xs[-1]), abs(y0 - ys[0]), abs(y1 - ys[-1])) > 3:
                continue
            if has_partial_rule(horizontal, xs, ys) or has_partial_rule(vertical, ys, xs):
                continue
            if len(xs) * len(ys) <= 2000:
                yield Grid([left + x / sx for x in xs], [top + y / sy for y in ys])


def center(word):
    return (word.left + word.right) / 2


class Grid:
    def __init__(self, xs, ys):
        self.xs, self.ys = xs, ys
        self.area = (xs[-1] - xs[0]) * (ys[-1] - ys[0])
        self.cells = defaultdict(list)
        self.children = defaultdict(list)

    def cell(self, x, y):
        row = bisect_right(self.ys, y) - 1
        col = bisect_right(self.xs, x) - 1
        if 0 <= row < len(self.ys) - 1 and 0 <= col < len(self.xs) - 1:
            return row, col
        return None

    def emit(self, result, locator, context="", inherited=(), *, nested=False):
        rows = []
        result.tables.append({"bbox": [self.xs[0], self.ys[0], self.xs[-1], self.ys[-1]], "rows": rows})
        headers = []
        for r in range(len(self.ys) - 1):
            values, words = [], list(inherited)
            for c in range(len(self.xs) - 1):
                cell = self.cells[r, c]
                words.extend(cell)
                values.append(" ".join(w.text for w in cell))
            rows.append([[text, 1, 1] for text in values])
            entries = [f"{headers[i]} · {v}" if headers else v for i, v in enumerate(values) if v]
            text = " | ".join(filter(None, (context, *entries)))
            row_path = f"{locator} · {r + 1}행"
            # Keep ordinary tables on the established line/locator path.
            if entries and (nested or self.children):
                result.add(self.ys[r], row_path, text, words)
            for c in range(len(values)):
                for n, child in enumerate(self.children.get((r, c), ()), 1):
                    prefix = " | ".join(filter(None, (text, headers[c] if headers else "")))
                    child.emit(result, f"{row_path} · {c + 1}열 › 표 {n}", prefix, words, nested=True)
            if r == 0 and all(HEADER.search(v) for v in values):
                headers = values
                inherited = words


def read_tables(found, words, result):
    found.sort(key=lambda g: g.area)
    roots = []
    for i, grid in enumerate(found):
        for parent in found[i + 1 :]:
            start = parent.cell(grid.xs[0], grid.ys[0])
            if start is not None and start == parent.cell(grid.xs[-1], grid.ys[-1]):
                parent.children[start].append(grid)
                break
        else:
            roots.append(grid)
    for word in words:
        for grid in found:
            cell = grid.cell(center(word), word.middle)
            if cell is not None:
                grid.cells[cell].append(word)
                break
    for n, root in enumerate(sorted(roots, key=lambda g: (g.ys[0], g.xs[0])), 1):
        if root.cells or root.children:
            root.emit(result, f"표 {n}")


def vertical_merges(table, words, result, locator):
    """Propagate a native cell covering several physical rows without guessing blanks."""
    boxes = table.cells
    if len(boxes) > 400:
        return
    ys = sorted({y for _, top, _, bottom in boxes for y in (top, bottom)})
    xs = sorted({x for left, _, right, _ in boxes for x in (left, right)})
    if len(xs) * len(ys) > 800 or len(xs) < 3:
        return
    active = {}
    merged = False
    for left, top, right, bottom in boxes:
        col = xs.index(left)
        # Mixed row/column merges and irregular tilings need a richer table model.
        if xs[col + 1] != right:
            return
        start, stop = ys.index(top), ys.index(bottom)
        merged |= stop - start > 1
        for row in range(start, stop):
            if (row, col) in active:
                return
            active[row, col] = (start, col)
    if not merged or len(active) != (len(xs) - 1) * (len(ys) - 1):
        return
    cells = defaultdict(list)
    for word in words:
        row = bisect_right(ys, word.middle) - 1
        col = bisect_right(xs, center(word)) - 1
        if (row, col) in active:
            cells[active[row, col]].append(word)
    headers = []
    for row, y in enumerate(ys[:-1]):
        parts = [cells[active[row, col]] for col in range(len(xs) - 1)]
        values = [" ".join(w.text for w in part) for part in parts]
        entries = [f"{headers[i]} · {v}" if headers else v for i, v in enumerate(values) if v]
        if entries:
            result.add(y, f"{locator} · {row + 1}행", " | ".join(entries), [w for part in parts for w in part])
        if row == 0 and all(HEADER.search(v) for v in values):
            headers = values


def bars(image, box):
    """Require isolated, solid, aligned chromatic bars. Never infer y values."""
    mask = image.convert("HSV").getchannel("S").point(lambda s: 255 if s > 80 else 0)
    regions = []
    for m in re.finditer(b"\x01{8,}", bytes(mask.getprojection()[0])):
        region = mask.crop((m.start(), 0, m.end(), image.height))
        _, top, _, bottom = region.getbbox()
        if region.histogram()[255] < region.width * (bottom - top) * 0.97:
            continue
        if bottom - top >= 10:
            regions.append((m.start(), top, m.end(), bottom))
    if not 2 <= len(regions) <= 16:
        return []
    x, y, end, base = regions[0]
    if any(abs(b - base) > 3 or abs((r - x0) - (end - x)) > 3 for x0, t, r, b in regions):
        return []
    if all(abs(t - y) < 3 for _, t, _, _ in regions):
        return []
    left, top, right, bottom = box
    sx, sy = (right - left) / image.width, (bottom - top) / image.height
    return [(left + x0 * sx, top + t * sy, left + r * sx, top + b * sy) for x0, t, r, b in regions]


def vector_bars(page):
    left, top, right, bottom = page.cropbox
    rects = sorted(
        (r["x0"], r["top"], r["x1"], r["bottom"])
        for r in page.rects
        if r.get("fill")
        and left <= r["x0"] < r["x1"] <= right
        and top <= r["top"] < r["bottom"] <= bottom
        and min(r["width"], r["height"]) >= 5
    )
    if not 2 <= len(rects) <= 16:
        return []
    x, y, end, base = rects[0]
    if any(abs(b - base) > 1 or abs(r - a - end + x) > 1 for a, _, r, b in rects):
        return []
    if any(a[2] >= b[0] for a, b in zip(rects, rects[1:])) or all(abs(t - y) <= 1 for _, t, _, _ in rects):
        return []
    return rects


def read_chart(rects, words, result):
    pairs = []
    for left, tip, right, base in rects:
        aligned = [w for w in words if left <= center(w) <= right and id(w) not in result.consumed]
        labels = [w for w in aligned if 0 < w.middle - base <= 2.8 * w.height]
        numbers = [w for w in aligned if 0 < tip - w.middle <= 2.3 * w.height]
        if len(numbers) != 1 or not labels:
            return
        labels.sort(key=lambda word: word.left)
        if any(
            abs(a.middle - b.middle) > a.height * 0.4 or b.left - a.right > a.height
            for a, b in zip(labels, labels[1:])
        ):
            return
        value = numbers[0]
        label = " ".join(w.text for w in labels)
        if not NUMBER.fullmatch(value.text) or not any(c.isalpha() for c in label):
            return
        members = [*labels, value]
        if any(w.confidence is not None and w.confidence < 75 for w in members):
            return
        pairs.append((label, value, members))
    if len({label for label, _, _ in pairs}) != len(pairs):
        return
    # Limit support to a single series on a zero-based linear axis.
    # Heights validate the printed values, never supply a missing number.
    if not pairs or len({v.text.endswith("%") for _, v, _ in pairs}) != 1:
        return
    ratios = []
    for (_, value, _), (_, tip, _, base) in zip(pairs, rects, strict=True):
        if len(value.text) > 20:
            return
        ratios.append(float(value.text.rstrip("%").replace(",", "")) / (base - tip))
    if min(ratios) <= 0 or max(ratios) > 1.05 * min(ratios):
        return
    for i, (label, value, members) in enumerate(pairs, 1):
        result.points[label] = value.text
        result.add(rects[0][3], f"차트 · 항목 {i}", f"{label} · {value.text}", members)


def recover(page, words):
    result = Layout()
    if not (page.images or page.rects or page.lines or page.curves):
        return result
    # Rotated OCR spans can use a corrected frame, different from the raster.
    if any(w.rotated for w in words):
        return result
    box = page.cropbox
    scale = min(2.0, 1400 / max(box[2] - box[0], box[3] - box[1]))
    image = page.to_image(resolution=72 * scale, antialias=True).original
    found = list(grids(image, box))
    if 0 < len(found) <= 24:
        read_tables(found, words, result)
    if not page.images:
        simple = not found and 6 <= len(page.edges) <= 100
        fees = 6 <= len(page.edges) <= 2500 and any(
            WON.fullmatch(w.text) or "단위" in w.text or "원)" in w.text or "원）" in w.text or w.text == "원"
            for w in words
        )
        if simple or fees:
            for n, table in enumerate(page.find_tables(), 1):
                locator = f"원문 표 {n}"
                if fees and collect_fees(table, words, result, locator):
                    continue
                if fees and native_rate_columns(table, words, result, f"원문 {n}"):
                    continue
                if simple:
                    vertical_merges(table, words, result, f"표 {n}")
    rate_columns(page, words, result)
    read_chart(vector_bars(page) or bars(image, box), words, result)
    return result
