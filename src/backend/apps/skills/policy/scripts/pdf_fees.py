"""Bind a printed fee to its own service and unit using native ruled cell bounds."""
import re


NUMBER = re.compile(r"(?:0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)")
WON = re.compile(NUMBER.pattern + r"\s*원")
FEE_HEADER = re.compile(r"(?:[가-힣]{0,8}(?:요금|수수료|금액)|사용료|이용료|입장료)(?:\((?:요금|원)\))?")
RATE_UNIT = re.compile(r"(?:수수료|요금|금액)\s*\(\s*\d+\s*[가-힣]+당\s*\)")
UNIT_HEADERS = {"단위", "적용단위", "기준단위", "차종", "대상", "유형", "종별"}


def table_context(words, bbox, head_y, text_height):
    left, _, right, _ = bbox
    region = [w for w in words if left - 3 <= (w.left+w.right)/2 <= right + 3
              and head_y - 6 * text_height <= w.middle < head_y]
    lines = []
    for word in sorted(region, key=lambda w: w.middle):
        if not lines or word.middle - lines[-1][0].middle > text_height * .55:
            lines.append([])
        lines[-1].append(word)
    text = [" ".join(w.text for w in sorted(line, key=lambda w: w.left)) for line in lines]
    if not text or not re.fullmatch(r"\(?단위[:：]원\)?", "".join(text[-1].split())):
        return "", False
    caption = text[-2] if len(text) > 1 else ""
    return (caption if re.fullmatch(r"[가-하0-9]+[.)]\s*.{1,70}", caption) else ""), True


def collect_fees(table, words, result, locator):
    boxes = table.cells
    if not 2 <= len(boxes) <= 400:
        return False
    # A PDF can outline a whole group as well as its individual cells. Taking
    # the outer rectangle's text would assign several services to one charge.
    boxes = [box for box in boxes if not any(
        box != inner and box[0] <= inner[0] and box[1] <= inner[1]
        and box[2] >= inner[2] and box[3] >= inner[3] for inner in boxes)]
    tops = sorted({b[1] for b in boxes})
    if len(tops) < 2:
        return False
    table_words = [w for w in words if table.bbox[0] <= (w.left+w.right)/2 < table.bbox[2]
                   and table.bbox[1] <= w.middle < table.bbox[3]]
    if not table_words or any(id(w) in result.consumed for w in table_words):
        return False
    by_cell = {}
    for box in boxes:
        x0, y0, x1, y1 = box
        by_cell[box] = [w for w in table_words if x0 <= (w.left+w.right)/2 < x1 and y0 <= w.middle < y1]
    values = {b: " ".join(w.text for w in group) for b, group in by_cell.items()}
    head = sorted(b for b in boxes if b[1] == tops[0])
    # Some open-sided tables expose a single fully ruled tariff column.
    if len(boxes) == 2 and len(head) == 1:
        key, price = sorted(boxes, key=lambda b: b[1])
        name = values[key]
        if (key[0::2] == price[0::2] and key[3] == price[1] and re.search("[가-힣]", name)
                and not re.search(r"\d|구\s*분|비\s*고|요\s*금|금\s*액|수수료", name)
                and WON.fullmatch(values[price])):
            loc = f"{locator} · 2행"
            # An open-sided row stub can sit just outside the only ruled column.
            # Copy an explicit rate unit only. Its original text may apply to a sibling fee.
            stub = " ".join(w.text for w in words if price[1] <= w.middle < price[3]
                            and price[0] - (price[2]-price[0]) <= w.left < w.right <= price[0])
            amount = f"{stub} · {values[price]}" if RATE_UNIT.fullmatch(stub) else values[price]
            result.add(price[1], loc, f"{name} | {amount}", by_cell[key]+by_cell[price])
            result.scopes[loc] = name
            return True
        return False
    for header_row, y in enumerate(tops[:2]):
        head = sorted(b for b in boxes if b[1] == y)
        fee = [b for b in head if FEE_HEADER.fullmatch("".join(values[b].split()))]
        unit = [b for b in head if "".join(values[b].split()) in UNIT_HEADERS]
        if len(fee) == len(unit) == 1 and table.bbox[0] < unit[0][0] < fee[0][0]:
            break
    else:
        return False
    fee, unit = fee[0], unit[0]
    caption, currency = table_context(words, table.bbox, fee[1], max(w.height for w in by_cell[fee]))
    notes = [b for b in head if "".join(values[b].split()) == "비고"]
    emitted = False
    last_amount_bottom = 0
    for row, y in enumerate(tops[header_row+1:], header_row+2):
        active = sorted(b for b in boxes if b[1] <= y < b[3])
        price = next((b for b in active if b[0::2] == fee[0::2] and b[1] == y), None)
        measure = next((b for b in active if b[0::2] == unit[0::2]), None)
        if price is None or measure is None or not values[measure]:
            continue
        amount = values[price]
        if currency and NUMBER.fullmatch(amount):
            amount += "원"
        if not WON.fullmatch(amount):
            continue
        labels = [b for b in active if b[2] <= unit[0] and values[b]]
        if not labels:
            continue
        if any(a[2] > b[0] for a, b in zip(labels, labels[1:])):
            continue
        service = " › ".join(filter(None, (caption, *(values[box] for box in labels))))
        loc = f"{locator} · {row}행"
        body = f"{service} | {values[measure]} | {values[fee]} · {amount}"
        used = [*labels, measure, price]
        if len(notes) == 1:
            note = next((b for b in active if b[0::2] == notes[0][0::2]
                         and b[1] == price[1] and b[3] == price[3]), None)
            if note and values[note] and not re.search(r"\d", values[note]):
                body += f" | 비고 · {values[note]}"
                used.append(note)
        result.add(y, loc, body, [w for box in used for w in by_cell[box]])
        result.scopes[loc] = service
        emitted = True
        last_amount_bottom = max(last_amount_bottom, price[3])
    # A merged footnote below both the condition and fee columns applies to
    # this particular schedule. Preserve the printed lines and its caption.
    if emitted and caption:
        for box in boxes:
            if (box[1] < last_amount_bottom or box[0] > unit[0] or box[2] < fee[2]
                    or not values[box].lstrip().startswith(("※", "*"))):
                continue
            note_lines = []
            for word in by_cell[box]:
                if not note_lines or word.middle - note_lines[-1][0].middle > word.height * .55:
                    note_lines.append([])
                note_lines[-1].append(word)
            for line_no, line in enumerate(note_lines, 1):
                loc = f"{locator} · {tops.index(box[1])+1}행 · 주석 {line_no}줄"
                result.add(line[0].middle, loc, caption + " | " + " ".join(w.text for w in line), line)
                result.scopes[loc] = caption
    return emitted
