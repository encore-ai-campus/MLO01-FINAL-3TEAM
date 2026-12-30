"""Narrow counselor-side retrieval hints. No changes to questions or document ACLs."""
import re

from apps.skills.policy.retrieval import EXCEPTION

_TRACKING = re.compile(r"송장|택배\s*번호")
_NOT_COLLECTED = re.compile(
    r"(?:아직\s*)?(?:안\s*가져가|가져가지\s*않|가지러\s*오지\s*않)"
    r"|(?:첫\s*)?집하\s*(?:전(?:일|이|에|인|$|\s)|(?:기록|이력|스캔)?[이가은는]?\s*(?:없|안\s*됐))"
)
_OTHER_PHASE = re.compile(r"교환|회수|반품|재발송|반송|비교|차이|집하\s*(?:후|뒤|완료)|터미널|배송\s*완료")
_PRE_RULE = re.compile(r"집하\s*(?:전|(?:기록|이력|스캔)?[이가은는]?\s*없)")
_ONE_ORDER = re.compile(r"(?<![가-힣])(?:하나의|한)\s*주문|주문(?:\s*번호)?[이가은는]?\s*(?:하나|한\s*(?:번|건)|1\s*건)")
_TWO_APPROVALS = re.compile(r"(?:카드\s*)?승인(?:\s*(?:알림|문자))?[이가은는]?\s*(?:두|2)\s*(?:건|번)|중복\s*승인")


def before_pickup(question):
    return bool(_TRACKING.search(question) and _NOT_COLLECTED.search(question)
                and not _OTHER_PHASE.search(question))


def duplicate_approval(question):
    return bool(_ONE_ORDER.search(question) and _TWO_APPROVALS.search(question)
                and not re.search(r"가맹점|취소|환불|한도|회신|비교|차이|배송|출고|반품|교환", question))


def lexical_hint(question):
    if before_pickup(question):
        return " 송장 발급 시각 첫 집하 스캔 집하 기록"
    if duplicate_approval(question):
        return " 두 건의 승인 한 건의 주문 결제대행사 승인번호 상태 연결"
    return ""


def for_generation(question, sources):
    """Narrow the generation input only when an explicit matching rule is available."""
    from apps.skills.policy.agent import needs_review

    if len(sources) < 2 or needs_review(sources[0]):
        return sources
    if before_pickup(question):
        matching = [s for s in sources if _PRE_RULE.search(s["heading_path"])
                    and "송장" in s["body_text"] and not needs_review(s)]
    elif duplicate_approval(question):
        matching = [s for s in sources if "승인" in s["heading_path"] and "주문" in s["heading_path"]
                    and all(term in s["body_text"] for term in ("승인번호", "상태", "연결"))
                    and not needs_review(s)]
    else:
        return sources
    return matching if matching and len(matching) < len(sources) else sources


def context_passages(question, evidence):
    if duplicate_approval(question):
        # A separate order for each charge is a different decision branch.
        # Require a passage explaining how to verify the individual approvals.
        checks = [r for r in evidence.values()
                  if all(term in r["text"] for term in ("승인번호", "상태", "연결"))
                  and re.search(r"각각|승인번호별|개별|각 승인", r["text"])]
        if checks:
            return dict(enumerate(checks, 1))
        return evidence
    return pickup_passages(question, evidence)


def pickup_passages(question, evidence):
    """Prefer the start-of-clock passage over other parcels' tracking events."""
    if not before_pickup(question) or re.search(r"여러|분할|일괄|동시|상자|봉인|\d+\s*시간", question):
        return evidence
    initial = [row for row in evidence.values()
               if _PRE_RULE.search(row["heading_path"]) and "첫 집하" in row["text"]
               and re.search(r"송장\s*발급\s*(?:시각|시간|시점)", row["text"])]
    if not initial:
        return evidence
    # Keep policy exceptions and any accompanying conditions.
    keep = [row for row in evidence.values()
            if row in initial or any(EXCEPTION.match(line.strip()) for line in row["text"].splitlines())]
    return dict(enumerate(keep, 1))


# Only a general procedure with a single, complete source can use an excerpt.
# Keep specific cases, tables, exceptions and competing versions on the normal path.
_SPECIFIC = re.compile(
    r"\d|비교|차이|예외|각각|동시|합계|점수|배점|이의|급여|연장|해고|탈락|정규직|정기\s*평가|"
    r"누가|어디|누구|담당|서류|문서|기록|열람|보관|신고|연차|병가|퇴사|취업|경력|연봉|수당|그리고|함께|"
    r"운임|비용|금액|주소|기한|수령인|파손|분실|취소|교환|환불|송장|재인도|반품|불가|거절"
)
_RETURNED = re.compile(r"반송|되돌아")
_RESEND = re.compile(r"재발송|재배송|다시\s*(?:받|보내)")


def procedure_excerpt(question, evidence):
    """Return a complete authorized paragraph, never assembled across sources."""
    if _SPECIFIC.search(question) or question.count("?") > 1:
        return None
    probation = "수습" in question and "평가" in question
    returned = _RETURNED.search(question) and _RESEND.search(question)
    if probation and returned:
        return None
    if probation:
        heading = ("수습", "평가")
        steps = ("중간", "최종", "평가")
    elif returned:
        heading = ("반송",)
        steps = ("창고", "입고", "재발송", "확인")
    else:
        return None

    candidates = []
    for row in evidence.values():
        text = row["text"]
        if not all(term in row["heading_path"] for term in heading):
            continue
        if EXCEPTION.match(text) or "예외" in text or re.search(r"(?:^|[.\n]\s*)(?:다만|단[,，])", text):
            return None
        if all(term in text for term in steps):
            if ("|" in text or len(text) > 350 or not text.endswith(("다.", "요."))
                    or re.search(r"사례|예시|예를\s*들", row["heading_path"] + text)):
                return None
            candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None
