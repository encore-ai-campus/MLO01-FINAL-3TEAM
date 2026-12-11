"""Check ambiguous thousands separators against the scan, never infer a digit or currency."""
import re
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import ImageOps

from .document import DocumentError

AMBIGUOUS = re.compile(r"[1-9][0-9]{0,2}(?:[.,]{1,2}[0-9]{3}){1,3}원")
GROUPED = re.compile(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+원")


def printed_commas(image, number):
    # A comma drops below the baseline of both neighboring digits. A period
    # ordinarily ends on it. Abstain on touching characters or unclear marks.
    ink = image.point(lambda v: 255 if v < 160 else 0)
    strips = [ink.crop((m.start(), 0, m.end(), ink.height)).getbbox()
              for m in re.finditer(b"\x01+", bytes(ink.getprojection()[0]))]
    if not len(number) < len(strips) <= len(number) + 3:
        return False
    for i, char in enumerate(number):
        if char != ",":
            continue
        left, mark, right = strips[i-1:i+2]
        height = min(left[3]-left[1], right[3]-right[1])
        if (height < 12 or mark[3]-mark[1] > height * 0.48 or mark[1] < max(left[1], right[1]) + height * 0.65
                or mark[3] - max(left[3], right[3]) < max(2, height * 0.08)):
            return False
    return True


def check_amounts(image, spans, dpi, recognize):
    budget = 8
    for span in spans:
        if (span.rotated or span.confidence is None or span.confidence >= 70 or "." not in span.text
                or not AMBIGUOUS.fullmatch(span.text)):
            continue
        left, top = max(0, int(span.left)-4), max(0, int(span.top)-5)
        right, bottom = min(image.width, int(span.right)+5), min(image.height, int(span.bottom)+6)
        if not (0 < right-left <= 1200 and 0 < bottom-top <= 256):
            continue
        piece = ImageOps.expand(image.crop((left, top, right, bottom)), border=16, fill=255)
        buffer = BytesIO()
        piece.save(buffer, format="PNG")
        with TemporaryDirectory(prefix="amount-") as scratch:
            try:
                second = recognize(buffer.getvalue(), dpi, Path(scratch)/"cell", "kor", psm=7).strip()
            except DocumentError:
                return  # Keep the successful first OCR and its original confidence.
        if (GROUPED.fullmatch(second) and re.sub(r"\D", "", second) == re.sub(r"\D", "", span.text)
                and printed_commas(piece, second[:-1])):
            # Preserve the initial confidence and its review flag.
            span.text = second
        budget -= 1
        if budget == 0:
            break
