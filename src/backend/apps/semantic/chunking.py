"""Split source text with the document encoder's exported tokenizer and retain citation offsets."""
from functools import lru_cache

from django.conf import settings
from tokenizers import Tokenizer

from . import Unavailable

# The serving contract allows 512 tokens including special tokens. Leave eight for server framing.
DOCUMENT_TOKENS = 504
HEADING_TOKENS = 96
# Bound each tokenizer call even when a pasted spreadsheet row spans megabytes.
WINDOW_CHARS = 4096


@lru_cache(maxsize=2)
def load_tokenizer(path):
    try:
        tokenizer = Tokenizer.from_file(str(path))
        tokenizer.no_truncation()
        tokenizer.no_padding()
        return tokenizer
    except Exception as error:
        # The Rust binding also reports malformed/missing JSON as a plain Exception.
        raise Unavailable("tokenizer_unavailable") from error


def fitting_length(tokenizer, prefix, text, budget):
    def fits(length):
        return len(tokenizer.encode(prefix + text[:length]).ids) <= budget

    high = min(len(text), WINDOW_CHARS)
    if fits(high):
        return high
    low = 0
    while low + 1 < high:
        mid = (low + high) // 2
        if fits(mid):
            low = mid
        else:
            high = mid
    return low


def chunks(title, body):
    tokenizer = load_tokenizer(settings.EMBEDDING_TOKENIZER_FILE)
    title = title.strip()
    if not body.strip():
        # A title-only ticket can also span more than one model input.
        for _, text in split_body(tokenizer, "", title):
            yield (1, 1, 0, 0), text
        return
    heading = title[:fitting_length(tokenizer, "", title, HEADING_TOKENS)]
    prefix = heading + "\n" if heading else ""
    yield from split_body(tokenizer, prefix, body)


def split_body(tokenizer, prefix, body):
    start, line = 0, 1
    while start < len(body):
        window = body[start:start + WINDOW_CHARS]
        size = fitting_length(tokenizer, prefix, window, DOCUMENT_TOKENS)
        if size == 0:
            raise Unavailable("tokenizer_cannot_fit_source_character")
        if start + size < len(body):
            boundary = window.rfind("\n", 0, size) + 1
            if boundary and len(tokenizer.encode(prefix + window[:boundary]).ids) <= DOCUMENT_TOKENS:
                size = boundary
        piece = window[:size]
        if piece.strip():
            yield (line, line + piece[:-1].count("\n"), start, start + size), prefix + piece
        line += piece.count("\n")
        start += size


def query_text(text, kind):
    # Both online serving routes reserve up to 64 tokens for their retrieval instruction and framing.
    tokenizer = load_tokenizer(settings.EMBEDDING_QUERY_TOKENIZER_FILE or settings.EMBEDDING_TOKENIZER_FILE)
    budget = 448
    head = fitting_length(tokenizer, "", text, budget)
    if head == len(text):
        return text
    if kind == "policy":
        # Keep every condition in a counselor's question when falling back to keyword search.
        raise Unavailable("question_exceeds_token_budget")
    # A long ticket often ends with the customer's request. Keep both ends in the single online query.
    opening = text[:fitting_length(tokenizer, "", text, budget // 2)]
    tail = text[-WINDOW_CHARS:]
    left, right = 0, len(tail)
    prefix = opening + "\n…\n"
    while left < right:
        mid = (left + right + 1) // 2
        if len(tokenizer.encode(prefix + tail[-mid:]).ids) <= budget:
            left = mid
        else:
            right = mid - 1
    return prefix + (tail[-left:] if left else "")
