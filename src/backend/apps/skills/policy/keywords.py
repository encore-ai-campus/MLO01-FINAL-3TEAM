import re

POLICY_TERMS = ("환불", "결제", "취소", "해지", "사용", "이용권", "배송", "교환", "반품", "정산")
PARTICLES = re.compile(r"(?:에서는|으로는|이라면|에서|으로|까지|하면|한테|인가요|은|는|이|가|을|를|도|의|에)$")


def keywords(question):
    words = [PARTICLES.sub("", word) for word in re.findall(r"[가-힣a-z0-9]+", question.lower())]
    words.extend(word for word in POLICY_TERMS if word in question)
    return list(dict.fromkeys(w for w in words if w and w not in {"있나", "어떻게", "알려줘", "되나요"}))[:24]
