import re

PARTICLES = re.compile(r"(?:에서는|으로는|이라면|에서|으로|까지|하면|한테|인가요|은|는|이|가|을|를|도|의|에)$")


def keywords(question):
    words = [PARTICLES.sub("", word) for word in re.findall(r"[가-힣a-z0-9]+", question.lower())]
    return list(dict.fromkeys(w for w in words if w and w not in {"있나", "어떻게", "알려줘", "되나요"}))[:24]


# Both callers supply fixed SQL aliases. Customer search starts from a public-only view.
KEYWORD_JOIN = """
        CROSS JOIN LATERAL (
          SELECT sum((strpos(lower({document}.title), term)>0)::int * 3 + (strpos(lower(coalesce({document}.category,'')), term)>0)::int * 2
                   + (strpos(lower(s.heading_path), term)>0)::int * 3 + (strpos(lower(s.body_text), term)>0)::int) AS score
          FROM unnest(%s::text[]) AS terms(term)
        ) matches
"""
