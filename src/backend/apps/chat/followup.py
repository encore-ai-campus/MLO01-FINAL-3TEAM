"""Short-lived counselor clarification context. Never carry evidence across requests."""
from django.conf import settings
from django.core import signing
from django.utils.crypto import salted_hmac

from apps.skills.policy.agent import UNSUPPORTED
from config.http import DeskError

MAX_TURNS = 2
MAX_LENGTH = 400
LIFETIME = 600


def scope(actor, session):
    identity = (actor["company_id"], actor["staff_user_id"], session)
    return salted_hmac("policy.followup.v1", repr(identity), algorithm="sha256").hexdigest()


def resolve(question, token, salt):
    if not token:
        return question, 0
    try:
        previous, turn = signing.loads(token, salt=salt, max_age=LIFETIME)
    except signing.BadSignature:
        raise DeskError(409, "INVALID_FOLLOWUP", "이전 질문을 이어갈 수 없습니다. 새 질문으로 시작해 주세요.") from None
    detail = "".join(question.split()).rstrip("?？.")
    if not detail or detail in "".join(previous.split()):
        raise DeskError(422, "REPEATED_FOLLOWUP", "이미 입력한 내용입니다. 다른 조건을 알려 주세요.")
    combined = f"({question}) {previous}"
    if len(combined) > MAX_LENGTH:
        raise DeskError(422, "LONG_FOLLOWUP", "이전 질문을 포함해 400자 이내로 입력해 주세요.")
    return combined, turn + 1


def offer(result, question, turn, salt):
    if result.get("parts"):
        return {**result, "parts": [offer(p, p["question"], turn, salt) for p in result["parts"]]}
    if result.get("quotes") or result.get("candidate_method") in {"catalog", "clarify"}:
        return result
    missing = result.get("answer") == UNSUPPORTED
    if not missing and (result.get("unavailable") or not result["answer"].endswith(("?", "？"))):
        return result
    remaining = MAX_LENGTH - len(question) - 3
    if turn >= MAX_TURNS or remaining < 1:
        return {**result, "answer": UNSUPPORTED + " 관련 조항을 확인하거나 새 질문을 입력해 주세요.",
                "unavailable": True, **({"status": "unconfirmed"} if "status" in result else {})}
    prompt = "대상 상품이나 서비스, 적용 상황 중 아는 내용을 알려 주세요."
    if missing and not turn and settings.VOC_COUNSELOR_NEXT_QUESTION:
        from apps.rag.counselor.next_question import missing_context
        prompt = missing_context(question) or prompt
    if turn:
        prompt = "검색 범위를 좁힐 수 있는 규정명이나 다른 조건을 하나 더 알려 주세요."
    # A suggestion is a question only. Never feed generated details back as facts.
    if turn and not missing:
        result = {**result, "answer": UNSUPPORTED}
    return {**result, "followup": {
        "token": signing.dumps([question, turn], salt=salt), "question": question,
        "remaining": remaining, "prompt": prompt if missing or turn else "",
    }}
