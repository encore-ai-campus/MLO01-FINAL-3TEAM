"""Citation checks for the synthetic counselor routing set. Grade meaning separately."""
import json
import re
from pathlib import Path


def cases():
    path = Path(__file__).with_suffix(".jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def missing(case, citations):
    """Check actual answer quotes, not retrieval hits or text in the model's answer."""
    cited = set()
    for title, heading, text in citations:
        label = heading.rsplit("›", 1)[-1].strip()
        article = re.match(r"제\d+조(?:의\d+)?(?=$|\s|\()", label)
        if article and text.strip():
            cited.add((title, article.group()))
    return [ref for ref in case["required"] if tuple(ref) not in cited]
