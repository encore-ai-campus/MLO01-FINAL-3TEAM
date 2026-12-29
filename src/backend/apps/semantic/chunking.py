"""Split source text with the document encoder's exported tokenizer and retain citation offsets."""
from functools import lru_cache

from django.conf import settings
from tokenizers import Tokenizer

from apps.skills.policy.retrieval import EXCEPTION, dense_search_text
from . import Unavailable

# The serving contract allows 512 tokens including special tokens. Leave eight for server framing.
DOCUMENT_TOKENS = 504
HEADING_TOKENS = 96
QUERY_TOKENS = 448
MIDDLE_OVERLAP = 32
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


def chunks(title, body, *, policy=False):
    tokenizer = load_tokenizer(settings.EMBEDDING_TOKENIZER_FILE)
    title = title.strip()
    if not body.strip():
        # A title-only ticket can also span more than one model input.
        for _, text in split_body(tokenizer, "", title):
            yield (1, 1, 0, 0), text
        return
    heading = title[:fitting_length(tokenizer, "", title, HEADING_TOKENS)]
    prefix = heading + "\n" if heading else ""
    context_spans = set()
    for bounds, text in split_body(tokenizer, prefix, body):
        yield bounds, text
        if not policy:
            continue
        _, _, start, end = bounds
        context_spans.add((start, start + len(body[start:end].rstrip("\r\n"))))
        if bounds[0] == bounds[1]:
            continue
        # Grouped cosine search takes the best vector per section. Keep its context
        # window, and let a distinct table row match without averaging unrelated rules.
        line, _, start, end = bounds
        for row in body[start:end].splitlines(keepends=True):
            stop = start + len(row)
            value = row.rstrip("\r\n")
            complete = (start == 0 or body[start - 1] == "\n") and (stop == len(body) or row.endswith("\n"))
            first_cell = value.partition(" | ")[0]
            is_header = body.startswith(first_cell + " · ", stop) and " · " not in value
            if (complete and " | " in value and not is_header
                    and fitting_length(tokenizer, prefix, value, DOCUMENT_TOKENS) == len(value)):
                yield (line, line, start, start + len(value)), prefix + value
            start = stop
            line += row.count("\n")
    if policy and "\n" in body:
        for bounds in prose_spans(body, title):
            _, _, start, end = bounds
            if (start, end) in context_spans or end - start > WINDOW_CHARS:
                continue
            passage = body[start:end]
            if fitting_length(tokenizer, prefix, passage, DOCUMENT_TOKENS) == len(passage):
                yield bounds, prefix + passage


def prose_spans(body, title):
    """Keep wrapped prose and its following exception together at original source offsets."""
    headings = set(title.split(" › "))
    pending = None
    complete = False
    offset = 0
    for line, raw in enumerate(body.split("\n"), 1):
        text = raw.strip()
        end = offset + len(raw.rstrip("\r"))
        boundary = not text or text in headings or " | " in raw
        exception = EXCEPTION.match(text)
        if pending and (boundary or (complete and not exception)):
            yield pending
            pending = None
        if not boundary:
            if pending:
                pending = (pending[0], line, pending[2], end)
            elif not exception:
                pending = (line, line, offset, end)
            complete = text.endswith((".", "?", "!", "。", "？", "！"))
        offset += len(raw) + 1
    if pending:
        yield pending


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
    return next(query_parts(text, kind))


def query_parts(text, kind):
    # Both online serving routes reserve up to 64 tokens for their retrieval instruction and framing.
    tokenizer = load_tokenizer(settings.EMBEDDING_QUERY_TOKENIZER_FILE or settings.EMBEDDING_TOKENIZER_FILE)
    if fitting_length(tokenizer, "", text, QUERY_TOKENS) == len(text):
        # Never drop a user condition or trigger keyword fallback for an optional hint.
        expanded = dense_search_text(text) if kind == "policy" else text
        if expanded != text and fitting_length(tokenizer, "", expanded, QUERY_TOKENS) == len(expanded):
            text = expanded
        yield text
        return
    if kind == "policy":
        # Keep every condition in a counselor's question when falling back to keyword search.
        raise Unavailable("question_exceeds_token_budget")
    opening = text[:fitting_length(tokenizer, "", text, QUERY_TOKENS // 2)]
    tail = text[-WINDOW_CHARS:]
    left, right = 0, len(tail)
    prefix = opening + "\n…\n"
    while left < right:
        mid = (left + right + 1) // 2
        if len(tokenizer.encode(prefix + tail[-mid:]).ids) <= QUERY_TOKENS:
            left = mid
        else:
            right = mid - 1
    ending = tail[-left:] if left else ""
    yield prefix + ending

    # Search the omitted span with context from both ends. Bound inference to two calls
    # even for a pasted transcript much larger than the encoder's context.
    before = tokenizer.encode(opening, add_special_tokens=False).offsets[-MIDDLE_OVERLAP:]
    after = tokenizer.encode(ending, add_special_tokens=False).offsets[:MIDDLE_OVERLAP]
    start = before[0][0] if before else len(opening)
    end = len(text) - len(ending) + (after[-1][1] if after else 0)
    if end - start > WINDOW_CHARS:
        start += (end - start - WINDOW_CHARS) // 2
        end = start + WINDOW_CHARS
    middle = text[start:end]
    offsets = tokenizer.encode(middle, add_special_tokens=False).offsets
    if len(offsets) > QUERY_TOKENS:
        first = (len(offsets) - QUERY_TOKENS) // 2
        middle = middle[offsets[first][0]:offsets[first + QUERY_TOKENS - 1][1]]
    middle = middle[:fitting_length(tokenizer, "", middle, QUERY_TOKENS)]
    if middle.strip():
        yield middle
