"""Bind printed rates to the row stub and every enclosing column header."""

import itertools
import re
from collections import Counter, defaultdict
from statistics import median

from .pdf_fees import NUMBER, WON, table_context

RATE = re.compile(WON.pattern + r"(?:\s*/\s*\d+\s*(?:분|시간|일))?")
TIME_HEADER = re.compile(r"최초|기본|초과|추가|정기|요금|요율|주차권|이용권")
TOL = 1.5  # Native PDF points, for rounded endpoints and both sides of a thin rule.


def levels(values):
    groups = []
    for value in sorted(values):
        if not groups or value - groups[-1][0] > TOL:
            groups.append([])
        groups[-1].append(value)
    return [median(group) for group in groups]


def cell_text(words):
    rows = []
    for word in sorted(words, key=lambda w: w.middle):
        if not rows or word.middle - rows[-1][0].middle > 0.55 * word.height:
            rows.append([])
        rows[-1].append(word)
    return " ".join(w.text for row in rows for w in sorted(row, key=lambda w: w.left))


def read_matrix(words, hs, vs, left, right, bounds, result, number):
    top, bottom = bounds[0], bounds[-1]
    inside = [w for w in words if left <= (w.left + w.right) / 2 < right and top <= w.middle < bottom]
    if not inside:
        return
    rails = [e for e in vs if left + TOL < e["x0"] < right - TOL and e["bottom"] > top and e["top"] < bottom]
    horizontal = [
        e["top"]
        for e in hs
        if top < e["top"] < bottom and left - TOL <= e["x0"] < e["x1"] <= right + TOL and e["width"] > 12
    ]

    def cells(y, y_end):
        mid = (y + y_end) / 2
        xs = [left, *levels(e["x0"] for e in rails if e["top"] - TOL <= mid <= e["bottom"] + TOL), right]
        band = [w for w in inside if y <= w.middle < y_end]
        return [
            (lo, hi, [w for w in band if lo <= (w.left + w.right) / 2 < hi])
            for lo, hi in itertools.pairwise(xs)
        ]

    header_top = top
    header_bands = []
    previous_data = False
    for row, (y, end) in enumerate(itertools.pairwise(bounds), 1):
        row_cells = cells(y, end)
        values = [cell_text(group) for _, _, group in row_cells]
        amounts = [col for col, v in enumerate(values[1:], 1) if RATE.fullmatch(v)]
        if len(amounts) < 2 or not values[0] or WON.search(values[0]):
            if previous_data:
                header_top = y
            previous_data = False
            header_bands = []
            continue
        if not previous_data:
            cuts = levels([header_top, *(v for v in horizontal if header_top + TOL < v < y - TOL), y])
            header_bands = [cells(a, b) for a, b in itertools.pairwise(cuts)]
        previous_data = True
        if any(w.confidence is not None or id(w) in result.consumed for _, _, ws in row_cells for w in ws):
            continue
        paths = {}
        for col in amounts:
            lo, hi, _ = row_cells[col]
            groups = []
            for band in header_bands:
                cell = next((ws for a, b, ws in band if a <= lo + TOL and b >= hi - TOL), [])
                if any(w.confidence is not None for w in cell):
                    groups = []
                    break
                label = cell_text(cell)
                if label and not WON.search(label) and (not groups or label != groups[-1]):
                    groups.append(label)
            if groups and TIME_HEADER.search(" ".join(groups)):
                paths[col] = groups
        # A shared caption alone cannot identify which price applies.
        for col, path in paths.items():
            if list(paths.values()).count(path) != 1:
                continue
            loc = f"요금표 {number} · {row}행 · {col + 1}열"
            result.add(
                y,
                loc,
                " | ".join([values[0], " › ".join(path), values[col]]),
                row_cells[col][2] + row_cells[0][2],
            )
            result.scopes[loc] = values[0]


# A bare numeric cell has a currency only when the printed heading says so.
PRICE_HEADING = re.compile(r"요금|사용료|이용료|수수료|금액|가격|입장료|운임")
WON_HEADING = re.compile(r"[(（]원[)）]|단위[:：]원")
OTHER_UNIT = re.compile(
    r"(?:[십백천만억]|[0-9,]+)원|달러|유로|엔화|위안|USD|EUR|JPY|KRW/|[%％]|수량|횟수|인원|대수|건수|면적|비율|환율|[(（](?:명|건|회|대|분|시간|일|kg|㎡)[)）]",
    re.IGNORECASE,
)


def inherited_rates(table, words, result, number):
    boxes = sorted(table.cells)
    left, top, right, bottom = table.bbox
    inside = [w for w in words if left <= (w.left + w.right) / 2 < right and top <= w.middle < bottom]
    groups = {
        b: [w for w in inside if b[0] <= (w.left + w.right) / 2 < b[2] and b[1] <= w.middle < b[3]]
        for b in boxes
    }
    labels = {b: cell_text(ws) for b, ws in groups.items()}
    bare = [b for b in boxes if NUMBER.fullmatch(labels[b])]
    if not bare:
        return
    first = min(b[1] for b in bare)
    heads = [b for b in boxes if b[3] <= first + TOL and labels[b]]
    if not heads:
        return
    heights = [w.height for b in heads for w in groups[b]]
    _, table_won = table_context(words, table.bbox, table.bbox[1], median(heights))
    rows = sorted({b[1] for b in boxes})
    used = set(result.consumed)
    priced_heads = [h for h in heads if PRICE_HEADING.search("".join(labels[h].split()))]
    if not priced_heads:
        return
    start = min(h[0] for h in priced_heads)
    if start <= table.bbox[0] + TOL:
        return
    notes = [h for h in heads if "".join(labels[h].split()) == "비고"]
    # A normalized path must identify one physical column in this header band.
    columns = {
        (left, right): sorted(
            (h for h in heads if h[0] <= left + TOL and h[2] >= right - TOL), key=lambda h: h[1]
        )
        for left, right in {b[0::2] for b in bare}
    }
    paths = {edges: tuple("".join(labels[h].split()) for h in hs) for edges, hs in columns.items()}
    counts = Counter(paths.values())
    for price in bare:
        edges = price[0::2]
        column = columns[edges]
        if counts[paths[edges]] != 1:
            continue
        path = [labels[h] for h in column]
        heading = "".join(paths[edges])
        if not PRICE_HEADING.search(heading) or OTHER_UNIT.search(heading):
            continue
        if not (WON_HEADING.search(heading) or table_won):
            continue
        # A shared parent with no specific leaf does not establish which value this is.
        if not column or abs(column[-1][0] - price[0]) > TOL or abs(column[-1][2] - price[2]) > TOL:
            continue
        mid = (price[1] + price[3]) / 2
        stubs = [b for b in boxes if b[2] <= start + TOL and b[1] <= mid < b[3]]
        if (
            not stubs
            or any(not labels[b] or not re.search(r"[가-힣A-Za-z]", labels[b]) for b in stubs)
            or any(a[2] > b[0] + TOL for a, b in itertools.pairwise(stubs))
        ):
            continue
        # End the header scope at an intervening band of new headings, notes or a nested table.
        gap = [
            b
            for b in boxes
            if first <= b[1] < price[1] - TOL and b[0] <= price[0] + TOL and b[2] >= price[2] - TOL
        ]
        if any(not (NUMBER.fullmatch(labels[b]) or labels[b] in {"-", "–", "―", "무료"}) for b in gap):
            continue
        members = [w for b in (*stubs, *column, price) for w in groups[b]]
        if any(w.confidence is not None or id(w) in used for w in members):
            continue
        stub = " › ".join(labels[b] for b in stubs)
        column_no = 1 + sum(b[1] <= mid < b[3] and b[2] <= price[0] + TOL for b in boxes)
        loc = f"요금표 {number} · {rows.index(price[1]) + 1}행 · {column_no}열"
        # Keep the original row labels for neighbouring columns with a different unit.
        body = [stub, " › ".join(path), labels[price] + "원"]
        if len(notes) == 1 and notes[0][0] >= price[2] - TOL:
            note = next(
                (
                    b
                    for b in boxes
                    if b[0::2] == notes[0][0::2]
                    and b[1] <= price[1] < b[3]
                    and any(b[1::2] == owner[1::2] for owner in (price, *stubs))
                ),
                None,
            )
            if note and labels[note] and all(w.confidence is None for w in groups[note]):
                body.append("비고 · " + labels[note])
        result.add(price[1], loc, " | ".join(body), groups[price])
        result.scopes[loc] = stub


def native_rate_columns(table, words, result, number):
    # PDF producers may draw each cell as a separate rectangle. The horizontal
    # rules then stop at every column even though the native cells form one table.
    if not 6 <= len(table.cells) <= 400:
        return False
    hs, vs = [], []
    for left, top, right, bottom in table.cells:
        for y in (top, bottom):
            hs.append({"x0": left, "x1": right, "width": right - left, "top": y})
        for x in (left, right):
            vs.append({"x0": x, "top": top, "bottom": bottom})
    left, _, right, _ = table.bbox
    bounds = levels(e["top"] for e in hs)
    before = len(result.rows)
    inherited_rates(table, words, result, number)
    if 3 <= len(bounds) <= 120:
        read_matrix(words, hs, vs, left, right, bounds, result, number)
    return len(result.rows) > before


def rate_columns(page, words, result):
    if not any(WON.fullmatch(w.text) and w.confidence is None for w in words):
        return
    rules = page.edges
    hs = [e for e in rules if e["orientation"] == "h" and e["width"] >= 12]
    vs = [e for e in rules if e["orientation"] == "v" and e["height"] >= 5]
    if len(hs) > 1200 or len(vs) > 2400:
        return
    groups = defaultdict(list)
    for edge in hs:
        if edge["width"] >= 85:
            groups[round(edge["x0"] / 2), round(edge["x1"] / 2)].append(edge)
    number = 0
    for edges in sorted(groups.values(), key=lambda group: -group[0]["width"]):
        left, right = median(e["x0"] for e in edges), median(e["x1"] for e in edges)
        bands = []
        for y in levels(e["top"] for e in edges):
            if not bands or y - bands[-1][-1] > 85:
                bands.append([])
            bands[-1].append(y)
        for ys in bands:
            if 3 <= len(ys) <= 120:
                number += 1
                read_matrix(words, hs, vs, left, right, ys, result, number)
