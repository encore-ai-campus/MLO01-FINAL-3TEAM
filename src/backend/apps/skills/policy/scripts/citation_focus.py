"""Choose unambiguous, directly citable passages for single-fact questions."""

import re

REVIEW = re.compile(r"재\s*검토")
PERIOD_QUESTION = re.compile(r"주기|몇\s*(?:년|개월|달|주|일)|얼마마다")
RECURRENCE = re.compile(r"(?:매\s*\d+\s*(?:년|개월|주|일)|\d+\s*(?:년|개월|주|일)\s*마다)")
AMOUNT_QUESTION = re.compile(r"(?:요금|수수료|비용|금액).*?(?:얼마|몇\s*원)")
MONEY_CELL = re.compile(r"·\s*[\d,]+\s*원(?:\s*\||$)")
FIRST = re.compile(r"처음|최초|첫\s*(?:장|통|매|회)")
EXTRA = re.compile(r"추가|초과")
QUALIFIER = re.compile(r"다만|예외|제외|면제|할인|적용하지|별도|달라|경우|(?:주말|야간|휴일)")
MULTIPLE = re.compile(
    r"[?？].+\S|각각|비교|차이|그리고|(?:주기|기한|날짜|금액|요금|수수료)(?:와|과|랑|하고)|알려.*(?:또|및)"
)


def focus_evidence(question, evidence):
    if not evidence or MULTIPLE.search(question) or QUALIFIER.search(question):
        return evidence
    first_section = next(iter(evidence.values()))["section_id"]
    scope = [row for row in evidence.values() if row["section_id"] == first_section]
    if any(QUALIFIER.search(row["passage"]) for row in scope):
        return evidence
    if REVIEW.search(question) and PERIOD_QUESTION.search(question):
        candidates = [
            row
            for row in evidence.values()
            if REVIEW.search(row["passage"]) and RECURRENCE.search(row["passage"])
        ]
    elif AMOUNT_QUESTION.search(question):
        name = re.sub(r"\([^()]*\)", "", scope[0]["heading_path"].split(" › ")[-1]).strip()
        if len(name) < 2 or not re.search("[가-힣]", name) or name not in question:
            return evidence
        candidates = [
            row
            for row in evidence.values()
            if name in row["passage"] and "|" in row["passage"] and MONEY_CELL.search(row["passage"])
        ]
        if FIRST.search(question) and not EXTRA.search(question):
            candidates = [
                row for row in candidates if FIRST.search(row["passage"]) and not EXTRA.search(row["passage"])
            ]
        elif EXTRA.search(question) and not FIRST.search(question):
            candidates = [
                row for row in candidates if EXTRA.search(row["passage"]) and not FIRST.search(row["passage"])
            ]
    else:
        return evidence
    if len(candidates) == 1 and candidates[0]["section_id"] == first_section:
        return {1: candidates[0]}
    return evidence


# A single prose fact can be quoted directly. Keep table and multi-part decisions on their own paths.
CHARGE = re.compile(r"[가-힣]{1,10}(?:료|비)(?=는|은|가|를|가요|\s|[?？]|$)")
TIME_UNIT = re.compile(r"몇\s*(시간|영업일|개월|분|일|주)")
QUANTITY = re.compile(
    r"(?<![\d.,])\d+(?:,\d{3})*(?:\.\d+)?\s*(영업일|시간|개월|원|분|일|주)(?![가-힣]*(?:당|마다))"
)
RESTRICT = re.compile(
    r"다만|단[,，\s]|예외|제외|면제|무료|할인|별도|한정|불가|아니|않|없[다습음는]|못[하한]|미적용|미포함|제한|불허|에만|한하|한해|경우|한편|때에는|시에는|대신|한도|초과|미만|업무일|주말|야간|휴일"
)
QUERY_SCOPE = re.compile(r"해외|국내|도서산간|긴급|법인|개인|비회원|회원|프리미엄|당일|주말|야간|휴일|영업일")
FOLLOWUP = re.compile(r"^(?:다만|단[,，\s]|예외|이때|이\s*경우|단서|그러나)")
ENDINGS = re.compile(
    r"(?:에서는|으로는|에서|에게|까지|하는|하면|하나요|한다|하는지|으로|은|는|을|를|에|가|의|이)$"
)
GENERIC = {"시간", "기한", "얼마", "안", "내", "몇", "후", "때", "질문", "가능", "요청", "동안"}


def topic_terms(text):
    return {
        stem
        for token in re.findall(r"[가-힣]{2,}", text)
        if len(stem := ENDINGS.sub("", token)) >= 2 and stem not in GENERIC
    }


def clarify_quantity():
    return {
        "answer": "적용 조건을 확인해야 금액이나 기한을 안내할 수 있습니다. 어떤 경우에 해당하는지 알려주세요.",
        "quotes": [],
    }


def single_quantity_answer(question, sources):
    if not sources or MULTIPLE.search(question) or RESTRICT.search(question) or "|" in question:
        return None
    time = TIME_UNIT.search(question)
    charges = set(CHARGE.findall(question)) if "얼마" in question or "몇 원" in question else set()
    if (not time and len(charges) != 1) or (time and charges):
        return None
    unit = time.group(1) if time else "원"
    terms = topic_terms(question)
    matches = []
    for rank, source in enumerate(sources):
        lines = source["body_text"].splitlines()
        for i, line in enumerate(lines):
            if "|" in line or unit not in QUANTITY.findall(line):
                continue
            if charges and not any(name in line for name in charges):
                continue
            if time and len(terms & topic_terms(line)) < 2:
                continue
            matches.append((rank, source, lines, i))
    if len(matches) != 1 or matches[0][0] != 0:
        return None
    _, source, lines, index = matches[0]
    # Only extract from a single, identified article. Mixed scan rows and page-wide
    # fallback sections cannot establish which clause owns a numerical result.
    heading = source["heading_path"].split(" › ")[-1]
    if not re.match(r"^제\s*\d+\s*조", heading) or "|" in heading or any("|" in line for line in lines):
        return None
    if (
        len(source["source_positions"]) != len(lines)
        or len(QUANTITY.findall(lines[index])) != 1
        or not re.search(
            r"[.!?。]$|(?:한다|입니다|합니다|이다|가능|불가|이내|까지|원|시간|일)$",
            lines[index].strip(),
        )
    ):
        return None
    selected = {index}
    related_terms = charges or (terms & topic_terms(lines[index]))
    for i, line in enumerate(lines):
        if i == index or not RESTRICT.search(line):
            continue
        adjacent = abs(i - index) == 1 or (
            i == index + 2 and index + 1 in selected and FOLLOWUP.match(line.strip())
        )
        if not adjacent and not all(term in line for term in related_terms):
            return clarify_quantity()
        selected.add(i)
    # A separately retrieved exception to the same rule needs broader interpretation.
    for other in sources[1:]:
        for line in other["body_text"].splitlines():
            if RESTRICT.search(line) and (
                any(name in line or name in other["heading_path"] for name in charges)
                or time
                and len(terms & topic_terms(other["heading_path"] + " " + line)) >= 2
            ):
                return clarify_quantity()
    if index and index - 1 not in selected:
        previous = lines[index - 1].strip()
        if previous and previous != heading and not re.search(r"[.!?。]$", previous):
            return None
    context = source["title"] + " " + heading + " " + " ".join(lines[i] for i in selected)
    if set(QUERY_SCOPE.findall(question)) - set(QUERY_SCOPE.findall(context)):
        return None
    if any(i not in selected and QUANTITY.search(line) for i, line in enumerate(lines)):
        return None
    if any(term in question and term not in context for term in ("추가", "기본", "최초", "초과", "단축")):
        return None
    if len(selected) > 3 or sum(len(lines[i]) for i in selected) > 550:
        return clarify_quantity()
    selected = sorted(selected)
    return {
        "answer": " ".join(lines[i].strip() for i in selected),
        "quotes": [
            {
                "id": n,
                "section_id": str(source["section_id"]),
                "title": source["title"],
                "version_no": source["version_no"],
                "effective_from": source.get("effective_from"),
                "heading_path": source["heading_path"],
                "location": source["source_positions"][i],
                "text": lines[i],
            }
            for n, i in enumerate(selected, 1)
        ],
    }
