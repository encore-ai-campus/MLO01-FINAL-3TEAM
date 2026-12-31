"""Optional customer-facing checks. No lookup, identifier storage or continuation token."""
import re
from typing import NamedTuple

from apps.chat.identifiers import MASK


class Check(NamedTuple):
    reason: str
    fields: tuple[str, ...]
    prompts: tuple[str, str]
    support: str


CHECKS = {
    "shipment": Check(
        "배송 건과 마지막 이동 기록을 확인해야 합니다.", ("운송장번호", "주문번호"),
        ("운송장번호를 알려주시겠어요? 확인이 어려우시면 주문번호만 알려주세요.",
         "배송 확인을 위해 운송장번호나 주문번호 중 하나를 알려주시겠어요?"),
        "배송|집하|택배|송장|물류|인도|배달"),
    "order": Check(
        "운송장번호를 확인할 수 없어 주문을 구분해야 합니다.", ("주문번호",),
        ("주문번호를 알려주시겠어요?", "주문하신 건의 주문번호를 확인해 주실 수 있을까요?"),
        "배송|집하|택배|송장|물류|인도|배달"),
    "payment": Check(
        "승인 내역을 해당 주문과 대조해야 합니다.", ("주문번호",),
        ("결제하신 주문의 주문번호를 알려주시겠어요?", "중복 승인이 의심되는 주문의 주문번호를 확인해 주실 수 있을까요?"),
        "승인|결제"),
    "refund": Check(
        "환불 처리 기준이 결제 수단에 따라 달라질 수 있습니다.", ("결제 수단",),
        ("어떤 결제 수단으로 결제하셨나요?", "결제하실 때 이용하신 결제 수단을 알려주시겠어요?"),
        "결제 수단|카드|계좌|이체|적립금"),
}

_GENERAL = re.compile(r"일반적|보통|통상|가상|가령|연습|개인정보|요청\s*금지|주문\s*건이\s*아닌|예시|가정|규정|기준|정책|비교|각각|매뉴얼|교육용|조사\s*결과|알림[이가]?\s*안|미수신|다른\s*주문|답변\s*기한|절차|질문하지|묻지|요청하지")
_ID = re.compile(r"(?:운송장|송장|배송|주문)\s*(?:번호|no\b)|(?<!\d)\d[\d -]{6,}\d", re.I)
_NO_TRACKING = re.compile(r"(?:운송장|송장|배송)\s*번호(?:를|가|는|도)?\s*(?:몰라|모르|없|못\s*찾|찾을\s*수\s*없|확인\s*불가)")
_SHIPPING = re.compile(r"배송|택배|소포|배달|물건|상품|주문한")
_DELAY = re.compile(r"안\s*(?:왔|와|오|도착)|오지\s*않|집\s*앞에(?:는)?\s*없|못\s*받|받지\s*못|미도착|미수령|멈춰|멈췄|도착하지|도착을?\s*안")
_KNOWN = re.compile(r"마지막.{0,14}(?:스캔|이동|집하).{0,16}(?:\d|어제|이틀|사흘)|(?:송장|주문)\s*조회\s*(?:결과|완료)")
_DUPLICATE = re.compile(r"(?:결제|승인).{0,10}(?:두\s*(?:번|건)|2\s*(?:번|건)|중복)|(?:중복|두\s*번|2\s*번)\s*(?:결제|승인)")
_REFUND = re.compile(r"(?:환불|환급|입금).{0,12}(?:안\s*(?:됐|돼|되|들어|왔)|되지\s*않|못\s*받|안\s*보)")
_PAYMENT = re.compile(r"카드|현금|이체|계좌|적립금|포인트|페이|상품권|휴대폰|무통장|간편결제")


_REGION = re.compile(
    r"(?:그리고|참고로)\s*(?:배송지(?:역)?[는가]?\s*)?(?:제주(?:도|시)?|도서산간|산간|섬\s*지역)"
    r"(?:이?래요?|입니다|이?에요|예요|이라고\s*합니다)?[.!。]?$"
)


def shipment_context(question):
    """Do not split off a trailing destination as a second shipping-fee inquiry."""
    match = _REGION.search(question)
    if not match:
        return False
    prefix = question[:match.start()]
    return bool(_SHIPPING.search(prefix) and _DELAY.search(prefix)
                and not re.search(r"[?？;\n]|그리고|및\s|배송비|요금|취소|환불|보상|반품|교환", prefix))


def eligible(question):
    if _GENERAL.search(question) or _KNOWN.search(question) or question.count("?") > 1:
        return None
    missing_tracking = bool(_NO_TRACKING.search(question))
    if MASK in question or _ID.search(_NO_TRACKING.sub("", question)):
        return None
    if _SHIPPING.search(question) and _DELAY.search(question):
        return "order" if missing_tracking else "shipment"
    if _DUPLICATE.search(question) and not re.search("취소|환불|승인번호|실패|거절", question):
        return "payment"
    if _REFUND.search(question) and not _PAYMENT.search(question):
        return "refund"
    return None


def compose(generate, path, payload, schema, question, audit):
    """Ask for a closed choice alongside claims, never use free-form model output."""
    kind = eligible(question)
    if not kind:
        return generate(path, payload, schema)
    check = CHECKS[kind]
    choices = list(check.prompts)
    extended = {**schema, "required": [*schema["required"], "customer_question"],
                "properties": {**schema["properties"], "customer_question": {"type": "string", "enum": choices}}}
    request = {**payload, "고객 확인": (
        "규정 답변은 claims에만 작성하세요. 별도로 customer_question에는 "
        f"상담사가 고객에게 전달할 질문을 두 문구 중에서 선택하세요. {check.reason} "
        "외부 조회나 발송은 하지 않습니다.")}
    draft = generate(path, request, extended)
    choice = draft.get("customer_question")
    audit["check_decision"] = {"kind": kind, "selection": choices.index(choice) + 1 if choice in choices else 0}
    return draft


def attach(result, audit, original, seen):
    """Run after citation revalidation. Do not ask twice across a compound answer."""
    decision = audit.get("check_decision")
    if not decision:
        return
    kind = decision["kind"]
    check = CHECKS[kind]
    selection = decision["selection"]
    if not selection:
        decision["reason"] = "허용된 확인 질문이 없어 표시하지 않았습니다."
        return
    if not result.get("quotes") or result.get("unavailable"):
        decision["reason"] = "검증된 답변이 없어 표시하지 않았습니다."
        return
    if (kind != eligible(original) or seen.intersection(check.fields)
            or not any(re.search(check.support, q.get("text", "")) for q in result["quotes"])):
        decision["reason"] = "원 질문이나 최종 근거와 맞지 않거나 이미 요청한 항목입니다."
        return
    seen.update(check.fields)
    decision.update(reason=check.reason, fields=list(check.fields), prompt=check.prompts[selection - 1])
    result["customer_check"] = {"prompt": decision["prompt"], "fields": decision["fields"]}


def missing_context(question):
    """Ask the counselor for a policy condition, never an identifier or a lookup."""
    kind = eligible(question)
    if kind in ("shipment", "order") and not re.search(r"배송\s*완료|집하|이동\s*중|스캔", question):
        return "배송 상태가 집하 전, 이동 중, 배송 완료 중 어디에 해당하나요? 번호는 입력하지 마세요."
    if kind == "refund":
        return "카드나 계좌이체 등 결제 수단의 종류만 알려 주세요. 번호는 입력하지 마세요."
    if kind == "payment" and not re.search(r"승인\s*(?:완료|대기)|매입|알림만", question):
        return "승인 내역이 두 건인가요, 알림만 두 번 왔나요? 번호는 입력하지 마세요."
    return None
