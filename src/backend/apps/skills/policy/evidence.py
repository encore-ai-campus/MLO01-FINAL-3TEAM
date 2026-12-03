"""Verify the numeric quantities and units cited from policy evidence."""
import re
import unicodedata
from decimal import Decimal
from operator import ge, gt, le, lt

from .retrieval import terms

NEGATION = re.compile(r"않|없|아니|못|금지|불가|제외|제한|(?:^|\s)안\s+(?![에의])")


# A range shares the unit on its right. Keep signs and currency scales attached.
DECIMAL = r"[-+]?\d+(?:,\d{3})*(?:\.\d+)?"
QUANTITY = re.compile(rf"({DECIMAL})(?:\s*[~～–-]\s*({DECIMAL}))?\s*"
                      r"(영업일|근무일|개월|시간|분기|주일|일|주|년|분|초|개|장|통|건|회|매|명|(?:백만|천만|십만|만|천|억)?\s*(?:원|달러|유로|엔)"
                      r"|KRW|USD|퍼센트|%|킬로그램|kg|밀리미터|mm|센티미터|cm)", re.I)
PREFIX_PRICE = re.compile(rf"([₩$€¥])\s*({DECIMAL})")
UNIT_ALIASES = {"krw": "원", "usd": "달러", "퍼센트": "%", "킬로그램": "kg", "센티미터": "cm",
                "밀리미터": "mm", "주일": "주", "₩": "원", "$": "달러", "€": "유로", "¥": "¥"}


def quantities(text):
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    result = {(amount.replace(",", ""), UNIT_ALIASES[unit]) for unit, amount in PREFIX_PRICE.findall(text)}
    for first, last, unit in QUANTITY.findall(text):
        unit = "".join(unit.split()).lower()
        for amount in (first, last):
            if amount:
                result.add((amount.replace(",", ""), UNIT_ALIASES.get(unit, unit)))
    return result


def table_matches(question, claim, text):
    """Check the row stub and reject an answer that drops part of a calculated value."""
    cells = text.split(" | ")
    requested = quantities(claim)
    if len(cells) == 1 or not requested:
        return True
    for index, cell in enumerate(cells):
        if not requested.intersection(quantities(cell)):
            continue
        if any(operand.strip() not in claim for operand in re.split(r"\s+[+×÷]\s+", cell)[1:]):
            continue
        labels = [value for value in cells[:index] if not re.search(r"\d", value)]
        if " · " in cell:
            labels.append(cell.split(" · ", 1)[0])
        if labels and not set(terms(labels[-1])).intersection(terms(question)):
            continue
        # Several unlabelled amounts need a column heading to identify the requested value.
        if any(re.fullmatch(r"[\d,.]+\s*[^\W\d_]+", value) for value in cells[1:]) and not labels:
            continue
        return True
    return False


def conflicting_values(text, evidence):
    if " | " not in text or not quantities(text):
        return False
    def shape(row):
        return QUANTITY.sub(lambda m: "#" + m[3], unicodedata.normalize("NFKC", row))
    layout = shape(text)
    return any(row["text"] != text and shape(row["text"]) == layout
               and quantities(row["text"]) != quantities(text) for row in evidence.values())


ITEM_CODE = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z]+[-_]?\d+[A-Za-z0-9-]*", re.I)


def comparison_search_terms(question, peer):
    # Preserve the user's question. Only the search for explicit table conditions
    # uses the opposing event to distinguish an "only" stage from an "after" stage.
    event = re.match(r"^([\w-]+)\s+(?:이후|후)\s", peer or "")
    if event and re.search(r"\S만\s", question):
        return f"{question} {event[1]} 없음"
    return question


BOUND = {"이상": ge, "초과": gt, "이하": le, "미만": lt}


def answers_threshold(text, requested):
    """A measured input may differ from the limit specified in the source."""
    scope = text.split(" | ", 1)[0]
    covered = set()
    for match in QUANTITY.finditer(scope):
        bound = re.match(r"\s*(이상|초과|이하|미만)", scope[match.end():])
        if bound and not match[2]:
            limit, unit = next(iter(quantities(match.group())))
            covered.update((amount, u) for amount, u in requested
                           if u == unit and BOUND[bound[1]](Decimal(amount), Decimal(limit)))
    return requested <= covered


def quantity_relations(text):
    relations = set()
    for match in QUANTITY.finditer(text):
        modifier = re.match(r"\s*(이상|초과|이하|미만|이내|동안|부터|까지|이후|이전)", text[match.end():])
        if modifier:
            relations.update((amount, unit, modifier[1]) for amount, unit in quantities(match.group()))
    return relations


def excluded_by_threshold(question, records):
    """Resolve alternative bounds on the same named condition and unit."""
    inputs = quantities(question)
    groups = {}
    for row, condition in records:
        match = QUANTITY.search(condition)
        if not match or match[2]:
            continue
        bound = re.match(r"\s*(이상|초과|이하|미만)", condition[match.end():])
        subject = condition[:match.start()].strip()
        if not bound or not subject or not set(terms(subject)).intersection(terms(question)):
            continue
        amount, unit = next(iter(quantities(match.group())))
        groups.setdefault((subject, unit), []).append((row, BOUND[bound[1]], Decimal(amount)))
    excluded = set()
    for (_, unit), options in groups.items():
        values = [Decimal(amount) for amount, actual_unit in inputs if actual_unit == unit]
        if len(values) == 1 and len(options) > 1:
            excluded.update(row for row, compare, threshold in options if not compare(values[0], threshold))
    return excluded


def other_comparison_scope(question, peer, text):
    """Exclude a table condition explicitly attributed to the competing case."""
    cells = text.split(" | ")
    if not peer or len(cells) < 2 or " · " not in cells[0] or ITEM_CODE.search(question):
        return False
    scope = cells[0].split(" · ", 1)[1]
    # Match affirmative targets against affirmative conditions. An event described
    # as absent cannot establish that the rule applies after that event.
    after = re.match(r"^([\w-]+)\s+(?:이후|후)\s", question)
    if after and re.search(re.escape(after[1]) + r"\s*(?:기록\s*)?(?:없|전\b)", scope):
        return True
    current, other = set(terms(question)), set(terms(peer))
    words = {word for word in terms(scope) if len(word) >= 2}
    return bool(words & (other - current)) and not bool(words & (current - other))


def condition_rows(question, rows):
    """Keep distinct affirmative and negative variants of a structured condition apart."""
    groups = {}
    for location, row in rows:
        cells = row.split(" | ")
        if len(cells) < 2 or not all(" · " in cell for cell in cells):
            continue
        fields = [cell.split(" · ", 1) for cell in cells]
        columns = tuple(key for key, _ in fields)
        groups.setdefault(columns, []).append((row, fields[0][1]))
    excluded = set()
    for records in groups.values():
        incompatible = excluded_by_threshold(question, records)
        if incompatible:
            excluded.update(incompatible)
            records = [(row, scope) for row, scope in records if row not in incompatible]
        if len({bool(NEGATION.search(condition)) for _, condition in records}) != 2:
            continue
        # The condition field must share a subject with the question to apply this check.
        shared = set(terms(question)).intersection(*(set(terms(condition)) for _, condition in records))
        if any(len(term) >= 2 for term in shared):
            excluded.update(row for row, condition in records
                            if bool(NEGATION.search(condition)) != bool(NEGATION.search(question)))
    return [(location, row) for location, row in rows if row not in excluded]
