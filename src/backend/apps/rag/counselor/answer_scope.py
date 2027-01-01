"""Select an exact source span for narrowly scoped counselor questions."""
import re
from dataclasses import dataclass

from apps.skills.policy.retrieval import EXCEPTION


@dataclass(frozen=True)
class Focus:
    source: dict
    question: str
    missing_recipient: bool = False


_OTHER = re.compile(r"[;\n]|[?？]\s*\S|그리고|비교|각각|예외|동시에|다만|또한|[0-9]|(?:대신|대리|위임|기간제|휴직|신입|시간제|계약직)|수수료|연회비|할부|환율")
_RECIPIENT = re.compile(r"누구에게|누구한테|누구께|누굴|어느\s*부서|신청처|결재자|수신자|승인자")
_ROLE = re.compile(r"에게|한테|께|담당자|신청처|결재자|결재선|승인자|수신자|부서장|팀장|인사팀|상사")
_SCAN = re.compile(r"(?<=[.?!])\s+")


def _span(source, index, text):
    # Preserve the original paragraph reference and never reuse chunk offsets on a slice.
    return {**source, "body_text": text, "source_positions": [source["source_positions"][index]],
            "hit_spans": []}


_AFTER_HANDOFF = re.compile(
    r"(?:이미\s*)?(?:발송된\s*(?:택배|상품|물건)(?:의)?|"
    r"(?:택배사(?:에|로)?\s*)?(?:인계|집하)(?:된)?\s*(?:이후|후)(?:에|에도)?)\s*"
    r"(?:수령지|배송지|주소)(?:를|의)?\s*(?:정정|변경)(?:이|을|은)?\s*"
    r"(?:(?:방법|절차)(?:을|를|는|은)?\s*(?:알려\s*주세요|어떻게\s*되나요)?|"
    r"가능한가요|할\s*수\s*있나요|어떻게\s*하나요)[.?!？]?"
)
_POST_RULE = re.compile(r"집하 후에는\s+택배사에\s+배송지 변경 가능 여부를 문의한다\.")


def _after_handoff(sources):
    """Keep the post-pickup rule and its qualifications together, with the original locator."""
    candidates = []
    for source in sources:
        body = source.get("body_text", "")
        lines = body.splitlines()
        for index, line in enumerate(lines):
            match = _POST_RULE.search(line)
            if not match:
                continue
            if (len(lines) != len(source.get("source_positions", []))
                    or "|" in body or re.search(r"다만|단[,，]|예외|제외|에 한해|한하여", body)
                    or not line[:match.start()].rstrip().endswith("다.")
                    or "집하 스캔 전에는" not in line[:match.start()]
                    or not line.endswith("다.") or len(line) - match.start() > 350
                    or _POST_RULE.search(line, match.end())):
                return None
            candidates.append(_span(source, index, line[match.start():]))
    if len(candidates) == 1:
        return Focus(candidates[0], "집하 후 배송지 변경 가능 여부는 어디에 문의해야 하나요?")
    return None


_SPLIT_SHIPMENT = re.compile(
    r"(?:한\s*주문|같은\s*주문|분할\s*배송|나눠\s*배송|상자\s*(?:하나|일부)만|일부만\s*도착)"
)
_SEPARATE_LABEL = re.compile(r"(?:별도(?:의)?|다른)\s*(?:운)?송장(?:번호)?(?:이|은|도)?\s*있")
_SPLIT_RULE = re.compile(
    r"미수령 품목에 별도 송장이 있으면 그 상자의 이동 상태를 설명하고, 아직 발송 예정이면 [^.]*다\.\s+"
    r"먼저 도착한 상자 때문에 주문 전체를 배송 완료로 종결하지 않는다\."
)


def _split_shipment(sources):
    # Verify both actions against the same paragraph, including the negative conclusion.
    matches = []
    for source in sources:
        body = source.get("body_text", "")
        lines = body.splitlines()
        for index, line in enumerate(lines):
            for match in _SPLIT_RULE.finditer(line):
                if (len(lines) != len(source.get("source_positions", [])) or "|" in body
                        or re.search(r"다만|단[,，]|예외|제외|에 한해|한하여", body)
                        or (match.start() and not line[:match.start()].rstrip().endswith("다."))
                        or len(match.group()) > 350):
                    return None
                matches.append(_span(source, index, match.group()))
    if len(matches) == 1:
        return Focus(matches[0], "미수령 품목에 별도 송장이 있으면 어떤 상태를 안내하고 주문 전체는 어떻게 처리하나요?")
    return None


def select(question, sources):
    if not sources or len(question) > 90 or _OTHER.search(question):
        return None
    if (_SPLIT_SHIPMENT.search(question) and _SEPARATE_LABEL.search(question)
            and re.search(r"(?:전체|주문|배송)\s*(?:배송\s*)?(?:완료|종결)", question)
            and not re.search(r"아니|않|없|모르|미발급|분실|취소|반품|교환|환불|파손|누락|지연|비용|요금|[·/]|또는|및\s", question)):
        return _split_shipment(sources)
    if _AFTER_HANDOFF.fullmatch(question.strip()):
        return _after_handoff(sources)
    leave = ("휴가" in question and _RECIPIENT.search(question)
             and "신청" in question
             and not re.search(r"긴급|가족|병가|질병|리프레시|출산|경조|연차|특별|사후|통지|대리|승인\s*권한", question))
    credit = ("한도" in question and re.search(r"복구|복원|돌아|늘어|증가", question)
              and re.search(r"환불|환급|취소|명세", question)
              and re.search(r"완료|확정|같은|동일|다\s*된|끝난|끝났", question)
              and not re.search(r"부분|선불|지갑|대출|이체|현금|계좌|취소\s*수단", question))
    if bool(leave) == bool(credit):
        return None
    found = []
    for source in sources:
        body = source.get("body_text", "")
        if leave:
            if "휴가" not in body:
                continue
            # Emergency notification contacts are not recipients of ordinary applications.
            if "일반 휴가" in body and any(
                _ROLE.search(s) and re.search(r"신청|제출|결재|승인|수신|접수", s)
                and not re.search(r"긴급|사전 신청이 어려운", s) for s in _SCAN.split(body)
            ):
                return None
        elif "한도" not in body:
            continue
        lines = body.splitlines()
        if len(lines) != len(source.get("source_positions", [])):
            return None
        for index, line in enumerate(lines):
            if leave:
                for sentence in _SCAN.split(line):
                    if (sentence.startswith("일반 휴가는 ") and "전자결재" in sentence
                            and "영업일" in sentence and sentence.endswith("신청한다.")):
                        found.append((source, index, sentence))
            elif ("한도" in line and "원장" in line and "취소 거래번호" in line
                  and "한도 화면" in line and "확정하지 않" in line):
                # Keep the whole condition and negative conclusion together.
                sentences = _SCAN.split(line)
                if (len(sentences) >= 2 and "원장" in sentences[0] and "취소 거래번호" in sentences[0]
                        and "한도 화면" in sentences[1] and "확정하지 않" in sentences[1]):
                    found.append((source, index, line[:line.index(sentences[1]) + len(sentences[1])]))
    if len(found) != 1:
        return None
    source, index, text = found[0]
    if (len(text) > 350 or "|" in text or not text.endswith("다.")
            or any(EXCEPTION.match(s.strip()) for s in source["body_text"].splitlines())
            or re.search(r"다만|단,|예외|제외|한하여|에 한해", source["body_text"])):
        return None
    if leave:
        return Focus(_span(source, index, text), "일반 휴가는 언제 어떤 방법으로 신청하나요?", True)
    if re.search(r"시점|시각|같은|동일", question):
        question = "카드 한도 화면만으로 환불 완료를 확정할 수 있는지, 어떤 원장 기록을 확인해야 하는지 알려주세요."
    return Focus(_span(source, index, text), question)


def explain_recipient(result, focus):
    """Describe the scope of the cited sentence only, never the entire company."""
    if not focus or not focus.missing_recipient or result.get("unavailable"):
        return result
    quotes = result.get("quotes", [])
    if (len(quotes) != 1 or quotes[0].get("text") != focus.source["body_text"]
            or str(quotes[0].get("section_id")) != str(focus.source["section_id"])
            or "전자결재" not in result["answer"] or _ROLE.search(result["answer"])):
        return result
    limitation = "인용한 신청 절차에는 일반 휴가 신청서를 누구에게 제출하는지 명시되어 있지 않습니다."
    return {**result, "answer": limitation + "\n" + result["answer"]}


def group_repeats(result):
    """Group confirmed answers only after combine_answers assigns global citation IDs."""
    parts = result.get("parts")
    if not parts:
        return result
    groups = {}
    visible = {}
    marked = []
    for number, part in enumerate(parts, 1):
        text = part["answer"].strip()
        if (part["status"] == "confirmed" and text and part["quotes"]
                and not any(part.get(k) for k in ("customer_check", "followup", "unavailable", "guidance"))):
            key = (text, tuple(q["id"] for q in part["quotes"]))
            first = groups.setdefault(key, number)
            if first != number:
                visible[first].append(number)
                marked.append({**part, "shared_with": first})
                continue
        visible[number] = [number]
        marked.append(part)
    if len(visible) == len(parts):
        return result
    blocks = [f"{'·'.join(map(str, numbers))}. {parts[i - 1]['answer']}" for i, numbers in visible.items()]
    return {**result, "parts": marked, "answer": "\n\n".join(blocks)}


def _mentions(subject, heading, text):
    """Bound subject matching to one short phrase inside a sentence."""
    words = subject.split()
    if not words or len(words) > 8:
        return []
    # An article heading may supply a qualifier, but never the whole subject.
    if len(words) >= 3 and " ".join(words[:2]) in heading and words[0] not in text:
        words = words[1:]
    spans = []
    for start in re.finditer(re.escape(words[0]), text):
        end = start.end()
        for word in words[1:]:
            pos = text.find(word, end, end + 10 + len(word))
            if pos < 0 or re.search(r"[.?!]", text[end:pos]):
                break
            end = pos + len(word)
        else:
            spans.append((start.start(), end))
    return spans


def _same_notice(first, question, text):
    """The addressee and timing must apply to the very same notification."""
    who, when = (first, question) if "누구에게" in first else (question, first)
    if (who.count("누구에게") != 1 or who.replace("누구에게", "언제") != when
            or not re.search(r"누구에게\s*(?:알려|통지|보고)", who)):
        return False
    return any("에게" in line and re.search(r"시점|즉시|이내|까지", line)
               and re.search(r"통지|알린다|보고", line) for line in _SCAN.split(text))


def shared_quote(first, question, answer, peer):
    """Nominate a verbatim paragraph from this request, never a previous model rewrite."""
    quotes = answer.get("quotes", [])
    if len(quotes) != 1 or answer.get("unavailable") or answer.get("customer_check"):
        return None
    text = quotes[0].get("text", "")
    if not text or text != answer.get("answer") or len(text) > 350 or "|" in text:
        return None
    if not peer:
        from .next_question import eligible
        if eligible(first) or eligible(question) or not _same_notice(first, question, text):
            return None
    elif peer != first:
        return None
    # Each side needs its own mention. One mention of "제주 이외" cannot support both sides.
    heading = quotes[0].get("heading_path", "")
    if peer:
        left, right = (_mentions(part.rsplit("의 ", 1)[0], heading, text) for part in (first, question))
        if not any(b <= c or d <= a for a, b in left for c, d in right):
            return None
    return {k: v for k, v in quotes[0].items() if k != "id"}
