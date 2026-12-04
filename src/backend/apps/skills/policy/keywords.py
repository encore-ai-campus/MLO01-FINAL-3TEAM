import re

PARTICLES = re.compile(r"(?:에서는|으로는|이라면|에서|으로|까지|하면|한테|인가요|은|는|이|가|을|를|도|의|에)$")


def keywords(question):
    words = [PARTICLES.sub("", word) for word in re.findall(r"[가-힣a-z0-9]+", question.lower())]
    return list(dict.fromkeys(w for w in words if w and w not in {"있나", "어떻게", "알려줘", "되나요"}))[:24]
