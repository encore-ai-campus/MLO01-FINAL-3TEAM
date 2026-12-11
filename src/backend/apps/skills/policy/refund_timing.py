"""Match a refund deadline to the event the counselor is asking about."""
import re

APPLICATION = "환불 신청 기한"
POSTING = "환불금 반영 기간"
INVESTIGATION = "미반영 조사 시점"
CLARIFY = "신청 또는 반영"
REFUND = re.compile(r"환불|환급|반품|청약\s*철회|카드.{0,12}취소|취소.{0,22}(?:카드|명세|돈|입금|금액|청구)|취소\s*(?:신청|접수)")
WHEN = re.compile(r"언제|며칠|몇\s*(?:영업)?일|몇\s*(?:주|달|시간)|얼마나|기한|기간|시점|마감|걸리|걸려|소요|때까지")
ARRIVAL = re.compile(r"명세|청구\s*(?:서|내역)|반영|입금|통장|돈.{0,12}(?:들어|돌아)|(?:돌려|돌아)[받오]|"
                     r"(?:이용\s*내역|카드사?\s*앱).{0,24}(?:뜨|떠|보이|표시)|"
                     r"(?:신청|접수|취소)(?:을|를)?\s*(?:했|됐|완료|한\s*(?:지|뒤|후))")
ASK_TO_APPLY = re.compile(r"신청|접수|언제까지|(?:이?내|안에|까지).{0,12}(?:가능|할\s*수)|반품|청약\s*철회")
INVESTIGATE = re.compile(r"조사|이관|대사\s*요청")
TERM = re.compile(r"(?:\d+\s*(?:개\s*)?(?:영업일|일|주|개월|달|시간)|일주일|하루|이틀|사흘|당일|익일|다음\s*(?:영업일|날))")
WINDOW = re.compile(r"이내|까지|기한|기간|안에|한도|경과|지나|넘[으어]|제한.{0,5}없|언제든")
APPLY_ACTION = re.compile(r"신청|접수|청약\s*철회|(?:환불|반품|취소).{0,8}(?:가능|불가|할\s*수|받을\s*수|허용)")
AFTER_REQUEST = re.compile(r"(?:신청|접수|요청)(?:일|한\s*날|한)?\s*(?:이후|후|뒤|다음|로?부터)")
POSTED = re.compile(r"반영|입금|돌려[받주]|환급.{0,5}(?:완료|지급)|(?:금액|돈).{0,8}돌아")
BASIS = re.compile(r"기산|(?:완료|승인|취소|수령|접수|도착|구매).{0,24}(?:부터|다음\s*영업일|기준일)|"
                   r"(?:완료|승인|취소|수령|접수|도착|구매)(?:일|한\s*날)?\s*(?:후|뒤)|1일째로\s*(?:계산|센다)")
EXCEPTION = re.compile(r"^(?:다만|단[,， ]|예외)|(?:사용|개봉|훼손|주문\s*제작).{0,16}(?:제외|제한|불가|심사|어렵|할 수 없)")
SENTENCES = re.compile(r"(?<=[.!?。])\s+")
INTERVAL = re.compile(r"\d+(?:\s*[~～–-]\s*\d+)?\s*(?:영업일|일|주|개월|시간)|일주일|하루|이틀|사흘|당일|익일")
USUAL = re.compile(r"통상|일반적|보통|대개")
CANCEL_CLOCK = re.compile(r"(?:(?:결제)?대행사의\s*)?취소\s*완료\s*다음\s*영업일")
CARD_RANGE = re.compile(r"카드\s*명세(?:서)?의\s*(?:일반적인|통상적인)\s*반영\s*(?:범위|기간)[은는]\s*"
                        r"(\d+\s*[~～–-]\s*\d+\s*(?:영업일|일|주|개월|시간))(?:이다|입니다)\.?")
CONDITION = re.compile(r"경우|(?:으면|라면|하면|되면|이면)\s|한해|한하여|미개봉|미사용|제외|다만|예외")
CARD = re.compile(r"카드|명세")
TENDERS = (CARD, re.compile(r"계좌|통장"),
           re.compile(r"적립금|포인트"), re.compile(r"지갑|앱\s*잔액"))

# A conjunction is a boundary only when both sides name independent timing events.
COORDINATION = re.compile(r"[,，;；]\s*|\s+(?:그리고|또한|및)\s+|(?:과|와|이?랑|하고|이고|이며|이고요|있고|되며|되나요)\s+")
APPLICATION_EVENT = re.compile(r"신청|접수|반품|철회|취소\s*(?:마감|기한|가능)")
POSTING_EVENT = re.compile(r"명세|청구\s*(?:서|내역)|반영|입금|(?:카드사?\s*앱|통장).{0,25}(?:뜨|떠|보이|표시)")


def coordinated_periods(question):
    if not (REFUND.search(question) and WHEN.search(question)):
        return [question]

    def topic(fragment):
        if POSTING_EVENT.search(fragment):
            return POSTING
        if APPLICATION_EVENT.search(fragment) and not AFTER_REQUEST.search(fragment):
            return APPLICATION
        return None

    for boundary in COORDINATION.finditer(question):
        left, right = question[:boundary.start()].strip(), question[boundary.end():].strip()
        stages = (topic(left), topic(right))
        if set(stages) != {APPLICATION, POSTING}:
            continue
        # "신청하고 명세에 언제 뜨나요" asks one clock; a completed action is context.
        if not WHEN.search(left) and not re.search(r"각각|둘\s*다|비교|두\s*가지", question):
            continue
        return [part if refund_stage(part) == stage else f"{part} ({stage})"
                for part, stage in zip((left, right), stages)]
    return [question]


def refund_stage(question):
    if not REFUND.search(question) or not WHEN.search(question):
        return None
    if INVESTIGATE.search(question):
        return INVESTIGATION
    if ARRIVAL.search(question):
        return POSTING
    if ASK_TO_APPLY.search(question):
        return APPLICATION
    if re.search(r"걸리|걸려|소요", question):
        return POSTING
    return CLARIFY


def may_mean_card_posting(question):
    explicit_application = re.search(r"신청|접수|청약|철회|반품|수령|구매|구입|주문일", question)
    return not explicit_application and not any(method.search(question) for method in TENDERS[1:])


# These are qualifiers, never policy decisions. Deadlines and eligibility come from the source.
PRODUCT = {
    "physical": re.compile(r"실물|유형\s*상품|택배|물건|지류"),
    "digital": re.compile(r"디지털|다운로드|전자\s*(?:이용권|콘텐츠)|(?:모바일|온라인)\s*(?:이용권|콘텐츠|쿠폰)"),
}
FULFILMENT = {
    "unshipped": re.compile(r"미(?:출고|발송|배송)|(?:출고|발송|집하|인계|배송)(?:하기|되기|하기는)?\s*(?:전|이전)|"
                            r"(?:보내|발송하|출고되|넘기|집하되)지\s*않|아직\s*(?:안\s*(?:보낸|보냈|나간)|창고에)"),
    "in_transit": re.compile(r"(?:배송|운송|이동)\s*중|집하\s*(?:이후|후)"),
    "received": re.compile(r"수령(?:한|하신|했다|했어|\s*(?:후|이후|완료))|배송\s*받(?:은|았)|"
                           r"(?:이미|상품을|물건을|택배를)\s*받(?:은|았|아\s*(?:보|본))"),
}


def application_scope(text):
    shipping = {label for label, pattern in FULFILMENT.items() if pattern.search(text)}
    product = {label for label, pattern in PRODUCT.items() if pattern.search(text)}
    return product or ({"physical"} if shipping else set()), shipping


def select_application_rules(question, candidates):
    """Prefer the most specific compatible rules; keep local exceptions with their rule."""
    wanted = application_scope(question)
    options = []
    for source, rows, relevant in candidates:
        heading = application_scope(source["heading_path"].split(" › ")[-1])
        inherited = heading
        for number, text in relevant.items():
            if "|" in rows[number - 1][1]:
                inherited = heading
            for sentence in SENTENCES.split(text):
                if not is_rule(APPLICATION, sentence):
                    continue
                kind, step = application_scope(sentence)
                parent = heading if kind and kind.isdisjoint(inherited[0]) else inherited
                scope = (kind or parent[0], step or parent[1])
                inherited = scope
                if any(ask and applies and ask.isdisjoint(applies) for ask, applies in zip(wanted, scope)):
                    continue
                # A deadline without evidence for the explicitly requested fulfilment stage
                # cannot be substituted after all rules for other stages were eliminated.
                if wanted[1] and not scope[1]:
                    continue
                score = sum(bool(ask & applies) for ask, applies in zip(wanted, scope))
                options.append((score, scope, source["section_id"], number, sentence))
    if not options:
        return [], False
    best = max(option[0] for option in options)
    winners = [option for option in options if option[0] == best]
    for axis in range(len(wanted)):
        alternatives = [scope[axis] for _, scope, *_ in winners if scope[axis]]
        if any(a.isdisjoint(b) for i, a in enumerate(alternatives) for b in alternatives[i+1:]):
            return [], True

    selected = []
    for source, rows, relevant in candidates:
        allowed = {(n, s) for _, _, section, n, s in winners if section == source["section_id"]}
        anchors = {n for n, _ in allowed}
        kept = {}
        for n, text in relevant.items():
            if not anchors.intersection((n - 1, n, n + 1)):
                continue
            sentences = []
            for sentence in SENTENCES.split(text):
                if is_rule(APPLICATION, sentence):
                    if (n, sentence) in allowed:
                        sentences.append(sentence)
                elif not any(a and b and a.isdisjoint(b) for a, b in zip(wanted, application_scope(sentence))):
                    sentences.append(sentence)
            if sentences:
                kept[n] = " ".join(sentences)
        if kept:
            selected.append((source, rows, kept))
    return selected, False


def basis_for(stage, sentence):
    if stage == APPLICATION and (AFTER_REQUEST.search(sentence) or re.search(r"(?:취소|환불).{0,5}완료", sentence)):
        return False
    return BASIS.search(sentence)


def is_rule(stage, sentence):
    if stage == APPLICATION:
        # A time counted *after* an application does not establish when it may be filed.
        return (bool(APPLY_ACTION.search(sentence) and WINDOW.search(sentence))
                and bool(TERM.search(sentence) or re.search(r"언제든|제한.{0,5}없", sentence))
                and not (AFTER_REQUEST.search(sentence) or POSTED.search(sentence) or INVESTIGATE.search(sentence)))
    if not TERM.search(sentence):
        return False
    if stage == INVESTIGATION:
        return bool(INVESTIGATE.search(sentence) and re.search(r"미반영|미입금|지연|반영|입금|보이지", sentence)
                    and not re.search(r"(?:조사|대사).{0,12}(?:요청|접수)한\s*(?:날|뒤|후)", sentence))
    return bool(POSTED.search(sentence) and not INVESTIGATE.search(sentence))


def rule_passages(stage, question, entries, heading):
    """Preserve original locations and show the model the rule with its nearby conditions."""
    selected = {}
    scoped_heading = REFUND.search(heading) or re.search(r"미반영|카드\s*명세", heading)
    requested = {method for method in TENDERS if method.search(question)}
    for number, original in entries:
        # A worksheet row repeats the clause heading before the actual condition and decision.
        line = re.sub(r"^조항\s*·[^|]*\|\s*", "", original)
        if not scoped_heading and not (REFUND.search(line) or re.search(r"카드\s*명세|미반영", line)):
            continue
        sentences = []
        for sentence in SENTENCES.split(line):
            methods = {method for method in TENDERS if method.search(sentence)}
            if not methods:
                methods = {method for method in TENDERS if method.search(heading)}
            if not requested or not methods or requested & methods:
                sentences.append(sentence)
        if not any(is_rule(stage, s) for s in sentences):
            continue
        selected[number] = " ".join(s for s in sentences if
                                    is_rule(stage, s) or basis_for(stage, s) or EXCEPTION.search(s))
    # A start date or exception may occupy its own paragraph beside the supported rule.
    anchors = set(selected)
    for number, line in entries:
        if number in anchors or not ({number - 1, number + 1} & anchors):
            continue
        context = [s for s in SENTENCES.split(line) if EXCEPTION.search(s) or
                   (basis_for(stage, s) and not INVESTIGATE.search(s)
                    and not re.search(r"\d+\s*(?:~|일\s*이내|영업일\s*이내)", s))]
        if context:
            selected[number] = " ".join(context)
    return dict(sorted(selected.items()))


def polite(sentence):
    for ending, replacement in (("는다.", "습니다."), ("있다.", "있습니다."), ("없다.", "없습니다."),
                                ("어렵다.", "어렵습니다."), ("이다.", "입니다."), ("아니다.", "아닙니다.")):
        if sentence.endswith(ending):
            return sentence.removesuffix(ending) + replacement
    if sentence.endswith("다.") and len(sentence) >= 3:
        stem = sentence[-3]
        # Korean present-tense verbs ending in -ㄴ다 take -ㅂ니다 (알린다 → 알립니다).
        if "가" <= stem <= "힣" and (ord(stem) - ord("가")) % 28 == 4:
            return sentence[:-3] + chr(ord(stem) - 4 + 17) + "니다."
        if stem.isascii() and stem.isalnum():
            return sentence[:-2] + "입니다."
    return sentence


def intervals(text):
    return {re.sub(r"\s+", "", value).replace("～", "~").replace("–", "~").replace("-", "~")
            for value in INTERVAL.findall(text)}


def verified_timing(stage, generated, evidence, cited):
    """Keep the clock, units and conditions attached to the selected rule."""
    rules = [(i, s) for i in cited for s in SENTENCES.split(evidence[i]["passage"]) if is_rule(stage, s)]
    if not rules:
        return None
    details = []
    for i, row in evidence.items():
        if not any(row["section_id"] == evidence[j]["section_id"]
                   and abs(row["line"] - evidence[j]["line"]) <= 1 for j, _ in rules):
            continue
        for s in SENTENCES.split(row["passage"]):
            if (i, s) in rules or ((basis_for(stage, s) or EXCEPTION.search(s)) and not is_rule(stage, s)):
                if all(existing != s for _, existing in details):
                    details.append((i, s))
    original = " ".join(s for _, s in details)
    # For conditional rules the original wording preserves who qualifies for each period.
    rule_text = " ".join(s for _, s in rules)
    durations = intervals(rule_text)
    conditional = CONDITION.search(original) or EXCEPTION.search(original)
    faithful = is_rule(stage, generated) and intervals(generated) == durations and not conditional
    if stage == APPLICATION and application_scope(original) != application_scope(generated):
        faithful = False
    if BASIS.search(original) or BASIS.search(generated):
        for clock in ("취소 완료", "다음 영업일", "수령", "구매", "접수", "승인"):
            if (clock.replace(" ", "") in original.replace(" ", "")) != (clock.replace(" ", "") in generated.replace(" ", "")):
                faithful = False
    card_range = CARD_RANGE.fullmatch(rule_text) if stage == POSTING and not conditional else None
    clock = CANCEL_CLOCK.search(original) if card_range else None
    if card_range and clock:
        # Use both cited facts even when the model drops the calculation basis in its rewrite.
        answer = (f"우리 회사의 카드 환불은 {clock[0]}부터 계산해, "
                  f"보통 {card_range[1]} 안에 카드 명세에 반영됩니다.")
    elif faithful:
        if USUAL.search(original) and not USUAL.search(generated):
            generated = INTERVAL.sub(lambda m: "보통 " + m[0], generated, count=1)
        answer = polite(generated)
    else:
        answer = " ".join(polite(s) for _, s in details)
    return answer, list(dict.fromkeys(i for i, _ in details))
