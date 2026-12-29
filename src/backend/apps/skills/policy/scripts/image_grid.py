"""Remove closed table rules while retaining the page coordinates of every cell."""
from collections import defaultdict
from dataclasses import dataclass

from PIL import Image

from .document import DocumentError
from .ocr_common import Span, lines

INCOMPLETE = "표의 일부 칸을 읽지 못했습니다. 원본 표를 선명하게 다시 스캔하거나 엑셀 파일로 등록해 주세요."
TOO_DENSE = "표의 칸이 너무 많습니다. 여러 이미지로 나누어 등록해 주세요."


@dataclass(frozen=True)
class Cell:
    table: int
    left: int
    top: int
    width: int
    height: int
    occupied: bool


def _tables(cv2, rules):
    # The holes in the line mask are the actual cells. In particular, an
    # incomplete divider across a merged header does not create extra cells.
    contours, hierarchy = cv2.findContours(rules, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return
    boxes = defaultdict(list)
    for contour, (_, _, _, parent) in zip(contours, hierarchy[0]):
        if parent < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) >= 14 and cv2.contourArea(contour) >= .90 * w * h:
            boxes[parent].append((x+1, y+1, w-2, h-2))
    for parent, cells in boxes.items():
        # Leave underlines, page borders and one-dimensional decoration alone.
        if (len(cells) >= 3 and max(x for x, y, w, h in cells) >= min(x+w for x, y, w, h in cells)
                and max(y for x, y, w, h in cells) >= min(y+h for x, y, w, h in cells)):
            yield int(parent), cv2.boundingRect(contours[parent]), cells


def prepare_grid(image):
    """Return the unchanged input for pages without a confirmed grid."""
    if min(image.size) < 64:
        return image, ()
    import cv2
    import numpy as np

    cv2.setNumThreads(1)
    gray = np.asarray(image.convert("L"))
    ink = cv2.threshold(gray, 185, 255, cv2.THRESH_BINARY_INV)[1]

    def strokes(w, h):
        return cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (w, h)))

    # A stroke must span several character widths. Keep kernels odd to avoid
    # shifting a one-pixel border at the point where two lines intersect.
    horizontal = strokes(max(35, min(121, image.width // 12)) | 1, 1)
    vertical = strokes(1, max(35, min(121, image.height // 14)) | 1)
    rules = cv2.bitwise_or(horizontal, vertical)
    cleaned = None
    grid = []
    for table, (x, y, w, h), boxes in _tables(cv2, rules):
        if len(grid) + len(boxes) > 1024:
            raise DocumentError(TOO_DENSE)
        if cleaned is None:
            cleaned = gray.copy()
        area = cleaned[y:y+h, x:x+w]
        # Only erase rules bordering confirmed cells, never unrelated page text.
        border = np.zeros_like(area)
        for left, top, width, height in boxes:
            cv2.rectangle(border, (left-x-1, top-y-1), (left-x+width, top-y+height), 255, 5)
        mask = cv2.bitwise_and(rules[y:y+h, x:x+w], border)
        area[cv2.dilate(mask, np.ones((5, 5), np.uint8)) > 0] = 255
        area[area > 225] = 255  # Suppress compression noise on white paper.
        for left, top, width, height in boxes:
            inside = ink[top+2:top+height-2, left+2:left+width-2]
            occupied = cv2.countNonZero(inside) >= 10
            grid.append(Cell(table, left, top, width, height, occupied))
    if cleaned is None:
        return image, ()
    return Image.fromarray(cleaned), tuple(grid)


def _cells(grid, spans):
    """Assign each OCR fragment to at most one cell, excluding titles and footnotes."""
    grouped = defaultdict(list)
    outside = []
    for span in spans:
        x, y = (span.left + span.right) / 2, span.middle
        for cell in grid:
            if cell.left <= x < cell.left+cell.width and cell.top <= y < cell.top+cell.height:
                grouped[cell].append(span)
                break
        else:
            outside.append(span)
    return grouped, outside


def validate_grid(grid, spans):
    """Require a reading for each inked cell and join wrapped fragments in place."""
    if not grid:
        return
    # Do this before numeric checks so a wrapped value is still one cell.
    grouped, outside = _cells(grid, spans)
    for cell in grid:
        if cell.occupied and not any(s.text.strip(" |\t\n") for s in grouped[cell]):
            raise DocumentError(INCOMPLETE)
    if any(len(parts) > 1 for parts in grouped.values()):
        combined = []
        for parts in grouped.values():
            if len(parts) == 1:
                combined.extend(parts)
            elif parts:
                text = " ".join(s.text for line in lines(parts) for s in line)
                scores = [p.confidence for p in parts if p.confidence is not None]
                combined.append(Span(text, min(p.left for p in parts), min(p.top for p in parts),
                                     max(p.right for p in parts), max(p.bottom for p in parts),
                                     min(scores, default=None), any(p.rotated for p in parts)))
        spans[:] = sorted(outside + combined, key=lambda s: (s.top, s.left))


def grid_lines(grid, spans):
    """Align cells by their printed row, retaining the original span objects for review."""
    if not grid:
        yield from lines(spans)
        return
    grouped, outside = _cells(grid, spans)
    rows = defaultdict(list)
    for cell in grid:
        rows[cell.table, cell.top].append(cell)
    result = list(lines(outside))
    for cells in rows.values():
        if not any(grouped[c] for c in cells):
            continue
        row = []
        for cell in sorted(cells, key=lambda c: c.left):
            if grouped[cell]:
                row.extend(grouped[cell])
            else:
                # Preserve the column offset instead of moving a later amount
                # into the empty cell to its left.
                row.append(Span("", cell.left, cell.top, cell.left+cell.width, cell.top+cell.height))
        result.append(row)
    yield from sorted(result, key=lambda row: min(s.top for s in row))
