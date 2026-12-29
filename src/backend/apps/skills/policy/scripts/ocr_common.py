"""Shared Tesseract adapter for scanned PDFs and standalone document images."""
import csv
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .document import COLUMN_REVIEW, DocumentError


# Full-page scans showed no repeatable speedup. Keep their existing PNG and wait path.
RAW_PIXEL_LIMIT = 1_000_000


@dataclass
class Span:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    confidence: float | None = None  # Native PDF text has no OCR confidence.
    rotated: bool = False
    words: tuple = ()  # token boxes only for standalone image cross-checks

    @property
    def height(self):
        return self.bottom - self.top

    @property
    def middle(self):
        return (self.top + self.bottom) / 2


def recognize(encoded, dpi, output, language, *, psm=6, timeout=60):
    try:
        subprocess.run(
            ["tesseract", "stdin", str(output), "-l", language, "--dpi", str(max(1, dpi)),
             "--psm", str(psm), "-c", "preserve_interword_spaces=1", "txt", "tsv"],
            # Tesseract writes to files. On small PGM/PPM inputs, observe exit via pipe
            # EOF instead of the timed wait loop. Preserve the old path for PNG.
            input=encoded, stdout=subprocess.PIPE if encoded.startswith((b"P5", b"P6")) else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True, timeout=timeout, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    except subprocess.TimeoutExpired:
        raise DocumentError(f"문자 인식 시간이 {timeout}초를 넘었습니다. 이미지를 분할해 등록해 주세요.") from None
    except (OSError, subprocess.SubprocessError):
        raise DocumentError("문자 인식에 실패했습니다. 서버의 한국어·영어 OCR 설치 상태를 확인해 주세요.") from None
    return output.with_suffix(".txt").read_text(encoding="utf-8")


def ocr_cells(text, words):
    # TSV may split a Korean word into syllables. Use TXT's actual spelling
    # and match its column gaps to TSV boxes so mixed rows retain their order.
    cells = re.split(r"\s{3,}", text)
    matched = []
    offset = 0
    for cell in cells:
        compact = "".join(cell.split())
        start, length = offset, 0
        while offset < len(words) and length < len(compact):
            length += len(words[offset]["text"].strip())
            offset += 1
        entries = words[start:offset]
        if not entries or "".join(r["text"].strip() for r in entries) != compact:
            return [(" | ".join(cells), words)]
        matched.append((cell, entries))
    return matched if offset == len(words) else [(" | ".join(cells), words)]


def read_ocr(image, dpi, *, language="kor", psm=6, timeout=60, keep_words=False):
    buffer = BytesIO()
    # Use raw PGM/PPM for small scans. Keep large inputs compressed to bound memory.
    if image.mode in ("RGB", "L") and image.width * image.height <= RAW_PIXEL_LIMIT:
        image.save(buffer, format="PPM")
    else:
        image.save(buffer, format="PNG", compress_level=1)
    encoded = buffer.getvalue()
    with TemporaryDirectory() as tmp:
        output = Path(tmp) / "page"
        # Korean financial tables are read best with the Korean model first.
        # Invoke bilingual recognition for predominantly Latin text.
        printed = recognize(encoded, dpi, output, language, psm=psm, timeout=timeout)
        hangul = len(re.findall("[가-힣]", printed))
        if language == "kor" and (not hangul or len(re.findall("[A-Za-z]", printed)) > hangul):
            printed = recognize(encoded, dpi, output, "eng+kor", psm=psm, timeout=timeout)
        with output.with_suffix(".tsv").open(encoding="utf-8") as data:
            rows = [row for row in csv.DictReader(data, delimiter="\t", quoting=csv.QUOTE_NONE)
                    if row["level"] == "5" and row["text"].strip()]
    groups = [list(group) for _, group in groupby(rows, lambda r: (r["block_num"], r["par_num"], r["line_num"]))]
    text_lines = [line.strip() for line in printed.splitlines() if line.strip()]
    spans = []
    for i, group in enumerate(groups):
        text = text_lines[i] if len(text_lines) == len(groups) else " ".join(r["text"] for r in group)
        for value, entries in ocr_cells(text, group):
            spans.append(Span(value, min(int(r["left"]) for r in entries), min(int(r["top"]) for r in entries),
                              max(int(r["left"]) + int(r["width"]) for r in entries),
                              max(int(r["top"]) + int(r["height"]) for r in entries),
                              min(float(r["conf"]) for r in entries),
                              words=tuple((r["text"], int(r["left"]), int(r["top"]), int(r["width"]),
                                           int(r["height"]), float(r["conf"])) for r in entries) if keep_words else ()))
    return spans


def lines(words):
    row = []
    for word in sorted(words, key=lambda item: item.middle):
        if row and word.middle - row[0].middle > max(2, min(word.height, row[0].height) * 0.55):
            yield sorted(row, key=lambda item: item.left)
            row = []
        row.append(word)
    if row:
        yield sorted(row, key=lambda item: item.left)


def ocr_mark(row, review=False):
    scores = [w.confidence for w in row if w.confidence is not None]
    if not scores:
        return ""
    if review:
        return COLUMN_REVIEW
    return " (OCR · 원문 확인)" if min(scores) < 60 else " (OCR)"
