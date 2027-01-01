"""Synthetic financial subject checks. Run with PYTHONPATH=src/backend."""
import json

from apps.rag.counselor.grounding import unsupported_request


SUBJECTS = (
    "중도상환 수수료", "조기해지 위약금", "해외 결제 수수료", "해외 이용 수수료",
    "환전 수수료", "송금 수수료", "인출 수수료", "중개 수수료", "연체 이자",
    "부가가치세", "연회비", "할부 이자", "할부 수수료", "환율", "할부 결제 수수료",
    "해외이용수수료", "부가세",
)


def questions():
    for term in SUBJECTS:
        particle = "은" if term.endswith(("금", "율")) else "는"
        yield f"카드 주문을 취소하면 {term}{particle} 얼마가 환불되나요?"
    yield "할부 수수료와 연회비가 둘 다 환급되나요?"


def probes():
    generic = {"text": "정상 주문의 일반 취소 수수료는 없습니다."}
    for question, term in zip(questions(), SUBJECTS, strict=False):
        evidence = {"text": f"취소 시 {term} 적용 조건을 확인합니다."}
        yield "관련 근거 있음", question, [evidence], False
        yield "다른 수수료", question, [generic], True
        yield "문서명에만 존재", question, [{**generic, "title": term}], True
        background = f"{term} 관련 문의를 남긴 주문의 배송 상태를 확인하려면?"
        yield "배송 질문의 배경", background, [generic], False
    # Distinguish an explicit proposed amount from the same number as context.
    for term in SUBJECTS:
        evidence = {"text": f"{term} 산정 기준을 적용한다."}
        for suffix in (" 취소 시에도 환급되나요?", " 따로 환급되나요?", " 0원인가요?"):
            yield "조건이 붙은 다른 비용", term + suffix, [generic], True
            yield "조건이 붙은 해당 비용", term + suffix, [evidence], False
        yield "금액이 배송 질문의 배경", term + " 0원인 주문의 배송일은?", [generic], False
    both = list(questions())[-1]
    one = {"text": "할부 수수료는 환급됩니다."}
    two = {"text": "연회비는 별도 기준을 따릅니다."}
    yield "두 항목 모두 존재", both, [one, two], False
    yield "두 항목 중 하나만 존재", both, [one], True
    yield "두 항목 중 하나만 존재", both, [two], True
    yield "두 항목이 배송 질문의 배경", "할부 수수료와 연회비가 모두 포함된 주문의 배송 예정일은?", [generic], False


if __name__ == "__main__":
    for group, question, sources, expected in probes():
        actual = unsupported_request(question, sources)
        print(json.dumps(dict(group=group, question=question, expected_hold=expected,
                              actual_hold=actual, passed=actual == expected), ensure_ascii=False))
