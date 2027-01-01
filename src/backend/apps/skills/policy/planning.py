"""Route a question to permitted read operations without inventing policy decisions."""
import re
from http.client import HTTPException
from pathlib import Path

from django.conf import settings

from apps.skills.ollama import instructions, run_skill
from apps.skills.policy import customer_parallel
from apps.skills.policy.customer_faq import product_specification
from apps.skills.policy.customer_trace import phase
from apps.skills.policy.faq_ranking import single_basket_question
from apps.skills.policy.query_guard import single_condition_request, split_failure
from apps.skills.policy.retrieval import bm25_chunks, terms

PLAN = Path(__file__).with_name("question_plan.md")
MAX_PARTS = 3
TOO_MANY = "확인할 내용이 많습니다. 한 번에 세 가지씩 나누어 질문해 주시겠어요?"
SCHEMA = {"type": "object", "required": ["parts"], "additionalProperties": False, "properties": {
    "parts": {"type": "array", "minItems": 1, "maxItems": MAX_PARTS + 1, "items": {
        "type": "object", "required": ["question"], "additionalProperties": False,
        "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 400}}}}}}


def read_operation(question):
    """Match read-tool descriptions, defaulting to clause search for an unknown subject."""
    descriptions = dict(block.split("\n", 1) for block in instructions(PLAN.with_name("route.md")).split("\n\n"))
    catalog = descriptions["catalog"]
    catalog_words = "".join(catalog.split())
    subjects = re.findall(r"(?:^|\s)([가-힣A-Za-z]{2,}?)(?:은|는|을|를|이|가)(?=\s|[?？]|$)", question)
    if any(word not in catalog_words for word in subjects):
        return "policy"
    words = set(terms(question))
    if not words or len(words & set(terms(catalog))) < len(words) / 3:
        return "policy"
    matches = bm25_chunks(question, [(name, name, text) for name, text in descriptions.items()], 2)
    return "catalog" if matches[:1] == ["catalog"] else "policy"


def comparison_parts(question):
    """Distribute a shared comparison criterion over two explicitly named subjects."""
    match = re.fullmatch(r"([^?？]+?)(?:과|와)\s+([^?？]+?)의\s+([^?？]+?)(?:을|를)\s*비교(?:해|하|해\s*주)[^?？]*[?？]?", question)
    if not match:
        return []
    first, second, criterion = (part.strip() for part in match.groups())
    if not all((first, second, criterion)) or first == second:
        return []
    return [f"{subject}의 {criterion}은?" for subject in (first, second)]


def comparison_peers(question):
    parts = comparison_parts(question)
    return dict(zip(parts, reversed(parts)))


# Only ambiguous multi-intent requests need a generated plan. Do not split a
# background sentence away from the actual question or rewrite a single query.
COMPOUND = re.compile(
    r"[?？]\s*\S|[\n;,，·/]|그리고|또한|아울러|동시에|각각|비교|차이|(?:및|또는)\s"
    r"|(?:과|와|이랑|하고|이거나|인지|이며|이고|는데요)\s+|(?:알려|설명해|해)\s*주고"
)
INTERROGATIVE = re.compile(r"언제|어디|얼마|어떻|어떻게|몇\s|무엇|누구|어떤|왜\s")


def _single_followup(text):
    """Keep one reported discrepancy or a statement and its follow-up intact."""
    # An equality predicate or two instruments used for a single payment
    # do not form independent requests. Keep all other conjunctions visible.
    relation = re.sub(r"(?:과|와)\s+(?:같|동일)(?:은가요|나요|습니까|한가요|해요)[?？]?$", "", text)
    relation = re.sub(
        r"(?:카드|적립금|포인트|현금)(?:와|과|랑|이랑)\s*(?:카드|적립금|포인트|현금)"
        r"(?:으)?로\s*결제하고\s+(?=[^.!?？\n]*(?:반품|취소|환불))", "결제 ", relation)
    if relation != text and not COMPOUND.search(relation) and not re.search(r"[.!？?]\s*\S|알려|궁금", relation):
        return True
    if (re.search(r"차이(?:는|를)\s*어떻게\s*(?:확인|조회)", text)
            and not COMPOUND.search(text.replace("차이", "", 1))):
        return True
    match = re.fullmatch(r"([^.!?？\n]+(?:습니다|어요))\.\s+([^.!?？\n]+[?？])", text)
    if not match:
        return False
    context, followup = match.groups()
    return (not re.search(r"요청|궁금|알려|주세요|부탁|싶|바랍니다|비교|각각|또한|[;,，·/]", context)
            and not INTERROGATIVE.search(context)
            and not COMPOUND.search(followup)
            and len(INTERROGATIVE.findall(followup)) == 1)


def _single_checklist(question):
    """A count of checks for one reported situation is not a list of tasks."""
    match = re.fullmatch(r"([^.!?？\n]+(?:아요|어요|해요|라요|니다))\.\s+([^.!?？\n]+[?？])", question)
    if not match:
        return False
    context, request = match.groups()
    # Coordination inside the background can name two sides of a discrepancy.
    # Never suppress a separate request, comparison, or multiple output topics.
    if (INTERROGATIVE.search(context)
            or re.search(r"요청|궁금|알려|주세요|부탁|싶|바랍니다|비교|각각|또한|그리고|[;,，·/]", context)
            or COMPOUND.search(request) or len(INTERROGATIVE.findall(request)) > 1):
        return False
    # A short location (e.g. "결제 내역에서") qualifies the same request.
    # Limit it to a noun phrase, not a second instruction before the checklist.
    request = re.sub(r"^(?:[가-힣A-Za-z0-9]{1,10}\s+){0,2}[가-힣A-Za-z0-9]{1,12}에서\s+", "", request)
    return bool(re.fullmatch(
        r"(?:(?:고객|담당자|신청자)(?:님)?(?:에게|한테)\s*)?(?:(?:먼저|우선|처음에)\s*)?"
        r"(?:물어봐야\s*할|물어볼|(?:확인|대조|조회)(?:해야\s*할|할)?)\s*"
        r"(?:(?:두|세|네|[2-9])\s*가지\s*)?(?:사항|항목|내용|정보|것)?(?:은|는|이|가)?\s*"
        r"(?:뭔가요|(?:무엇|뭐|어떤\s*것)(?:인가요|입니까|죠|예요)?)[?？]", request))


_MONEY = re.compile(r"(?<![\d,])(?:\d{1,3}(?:,\d{3})+|\d+)\s*원")
_OTHER_REQUEST = re.compile(
    r"[?？]\s*\S|[\n;,，·/]|각각|비교|차이|그리고|아울러|또한|또는|및\s"
    r"|알려|궁금|부탁|주세요|주실|바랍니다|싶|문의|설명|알고|(?:인가요|나요|습니까)[.]\s*\S"
)


def _single_amount_query(question):
    """Keep monetary inputs and their one requested result in the same retrieval query."""
    if not _MONEY.search(question):
        return False
    # Ignore thousands separators only for planning. Preserve the original for
    # lexical/vector search, answer generation and evidence verification.
    text = _MONEY.sub(lambda m: m[0].replace(",", ""), question)
    # A coordinated subject can precede a price condition ("운임과 수수료는 …면 얼마").
    if _OTHER_REQUEST.search(text) or re.search(r"(?:과|와|랑)\s*[가-힣]+(?:은|는)\s", text):
        return False
    asks = list(INTERROGATIVE.finditer(text))
    if len(asks) != 1 or not re.match(r"얼마(?!나)|몇\s*시", text[asks[0].start():]):
        return False
    # Coordination in the requested outputs ("수수료와 배송비는 얼마") is
    # ambiguous. Only disregard coordination inside a prior statement or condition.
    target = re.split(r"(?:습니다|어요|아요|해요|입니다)\.\s+|면\s+", text)[-1]
    return not COMPOUND.search(target) and asks[0].start() >= len(text) - len(target)


def _kit_contents(text):
    """Two component names can refer to a single kit contents lookup."""
    if len(text) > 100 or re.search(
            r"[?？.]\s*\S|[;\n/]|가격|비용|추가|배송|교환|제외|누락|부족|비교|분실|구매|각각|그리고|또한|"
            r"환불|취소|반품|금액|언제|문의|방법|기한|알려주고|궁금하고|재고|할인|색상", text):
        return False
    return (len(re.findall(r"(?:\d+|한|두|세|네)\s*세트", text)) == 1
            and sorted(re.findall("핀|받침발", text)) == ["받침발", "핀"]
            and bool(re.search(r"(?:구성품|포함|들어 있).*(?:핀|받침발)(?:이랑|과|하고)\s*"
                               r"(?:연결)?(?:핀|받침발)(?:의|은|는|이|가)?\s*(?:개수|수량|몇 개)", text)))


def _single_discounted_shipping(text):
    """Coupons and points are inputs to one shipping quote, not separate requests."""
    if (len(text) > 120 or len(_MONEY.findall(text)) != 3
            or not re.search(r"쿠폰.*(?:적립금|포인트)", text)
            or re.search(r"변경|교환|취소|환불|기간|수수료|반품|차액|재고|무료|함께|주고|각각|[+/]", text)):
        return False
    if not re.search(r"면\s+(?:총\s*)?(?:배송비|배송료|운임)(?:은|는|이|가)?\s*"
                     r"얼마(?:인가요|일까요|죠|예요|입니까|나요)?[?？.]?$", text):
        return False
    return _single_amount_query(text)


_SINGLE_CUSTOMER = re.compile(
    r"(?:나요|까요|가요|해요|돼요|되죠|하죠|이죠|인가|얼마|언제|며칠|몇\s*일|습니까|주세요)[?？.]?$"
)
_MULTIPLE_TARGETS = re.compile(
    r"이랑|랑\s|거나|인지[랑도]|및|또는|하고|주고|싶고|있고|했고|이고|되며|알려.*알려|도\s+궁금|비교|각각|둘\s*다|"
    r"동시|[+&:：]|(?:과|와)\s*(?:교환|취소|환불|반품|배송|비용|가격|수량|기한|기간|절차|방법|무료)"
)


def _simple_customer_query(text):
    """Keep one request with its factual background, never a second request."""
    if len(text) > 100 or not _SINGLE_CUSTOMER.search(text) or _MULTIPLE_TARGETS.search(text):
        return False
    context = re.fullmatch(r"([^.!?？。\n]+(?:습니다|어요|아요|예요|떠요|돼요))\.\s+([^.!?？。\n]+[?？])", text)
    if context:
        fact, text = context.groups()
        if (COMPOUND.search(fact) or INTERROGATIVE.search(fact)
                or re.search(r"요청|궁금|알려|주세요|부탁|싶|바랍니다|문의|하나요|인가요", fact)):
            return False
    return (not re.search(r"[.!?？。]\s*\S", text)
            and not COMPOUND.search(text) and len(INTERROGATIVE.findall(text)) <= 1)


def plan_question(question, *, generate=None, fallback_on_unanchored=True):
    customer_parallel.clear()
    if generate is None:
        return _plan(question, None, fallback_on_unanchored)
    with phase("plan") as event:
        plan = _plan(question, generate, fallback_on_unanchored, event)
        plan = customer_parallel.prepare(plan, generate)
        event["parts"] = len(plan)
        if len(plan) > MAX_PARTS:
            event["result"] = "TOO_MANY_PARTS"
        elif set(plan.values()) != {"policy"}:
            event["result"] = "NON_POLICY_PLAN"
        return plan


def _plan(question, generate, fallback_on_unanchored, event=None):
    compared = comparison_parts(question)
    if compared:
        return dict.fromkeys(compared, "policy")
    numbered = re.split(r"(?:^|\n)\s*\d+[.)]\s+", question)
    if len(numbered) > 2 and not numbered[0].strip():
        return {part.strip(): read_operation(part.strip()) for part in numbered[1:] if part.strip()} or {question: "policy"}
    sentences = [p.strip() for p in re.split(r"(?<=[?？])\s+(?=\S)", question) if p.strip()]
    grouped = []
    for sentence in sentences:
        # Keep elliptical follow-ups with their antecedent, even in a longer list.
        dependent = re.match(r"^(?:그러면|그럼|그때|둘\s*다|양쪽\s*다)\b", sentence)
        elliptical = re.fullmatch(r"(?:언제|어디|얼마|어떻게)(?:부터|까지|서)?(?:요|예요)?[?？]", sentence)
        if grouped and (dependent or elliptical):
            grouped[-1] += " " + sentence
        else:
            grouped.append(sentence)
    if len(grouped) == 1 and len(sentences) > 1:
        return {question: read_operation(question)}
    sentences = grouped
    if len(sentences) > 1 and all(part.endswith(("?", "？")) for part in sentences):
        contextual = []
        for index, sentence in enumerate(sentences):
            # Korean additive focus ("X까지 ...") can depend on the preceding condition.
            previous = sentences[index - 1] if index else ""
            if previous and re.match(r"^(?!언제|어디|몇|얼마|무엇)\S+까지\s+", sentence):
                sentence = f"{sentence} (앞서 문의한 내용: {previous})"
            contextual.append(sentence)
        return {part: read_operation(part) for part in contextual}
    if single_condition_request(question):
        if event is not None:
            event["result"] = "SINGLE_CONDITION"
        return {question: read_operation(question)}
    if generate is not None and (_simple_customer_query(question.strip()) or single_basket_question(question)
                                 or product_specification(question) or _single_discounted_shipping(question)
                                 or _kit_contents(question)):
        operation = read_operation(question)
        if operation == "policy":
            event["result"] = "SINGLE_QUERY"
            return {question: operation}
    if generate is None and len(question) <= 160:
        if (len(INTERROGATIVE.findall(question)) <= 1
                and (not COMPOUND.search(question) or _single_followup(question))):
            return {question: read_operation(question)}
        if settings.VOC_POLICY_PLAN_GUARD and (_single_amount_query(question) or _single_checklist(question)):
            return {question: read_operation(question)}
    try:
        result = (generate or run_skill)(PLAN, {"질문": question}, SCHEMA)
        parts = result.get("parts") if isinstance(result, dict) else None
        if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS + 1:
            raise ValueError("invalid question count")
        queries = []
        for item in parts:
            if not isinstance(item, dict):
                raise ValueError("invalid read operation")
            query = item.get("question")
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 400:
                raise ValueError("invalid question")
            queries.append(query.strip())
        if len(queries) == 1:
            return {question: read_operation(question)}
        reason = split_failure(question, queries)
        if reason:
            if event is not None:
                event["proposed_parts"] = len(queries)
                event["rejection"] = {
                    "duplicate subquestion": "DUPLICATE",
                    "changed qualifier": "QUALIFIER",
                    "unanchored subquestion": "UNANCHORED",
                }.get(reason, "OTHER")
            # Discard every rewrite. This is not a retry on malformed output,
            # a provider error, a permissions failure or an over-limit plan.
            if not fallback_on_unanchored or len(queries) > MAX_PARTS:
                raise ValueError(reason)
            if event is not None:
                event["result"] = "PLAN_FALLBACK"
            return {question: read_operation(question)}
        if len(queries) > MAX_PARTS:
            return dict.fromkeys(queries, "policy")
        return {part: read_operation(part) for part in queries}
    except (OSError, HTTPException, ValueError):
        if generate is not None:
            raise
        return {part: read_operation(part) for part in sentences or [question]}
