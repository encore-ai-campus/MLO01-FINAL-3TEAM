"""Mask order and shipment identifiers in counselor policy queries."""
import re


# Shared examples for this function and policy.js live in tests/policy_identifiers.json.
_LABEL = (
    r"(?:(?:주문|운송장|송장|배송|택배|등기)\s*(?:번호|넘버|no\.?|id|#)"
    r"|(?:order|tracking|waybill)\s*(?:number|no\.?|id|#)|운송장|송장)"
    r"(?:은|는|이|가|로)?[\s:=：#\]()（「-]*"
)
_CODE = r"[a-z0-9]+(?:[-_][a-z0-9]+)*"
_NUMBER = r"[0-9]+(?:-[0-9]+| +[0-9]{2,}(?![0-9:]|원|시간|분|초|개월|년|월|일|시|건|개|%))*"
_CANDIDATE = re.compile(
    rf"(?P<label>{_LABEL})?(?P<value>{_NUMBER}(?![a-z0-9_-])|{_CODE})",
    re.IGNORECASE | re.ASCII,
)
_UNIT = re.compile(r"^(?:,\d|원|만원|개월|시간|분|초|년|월|일|시|건|개|%|번지)")
_FOLD = str.maketrans("０１２３４５６７８９‐‑–—－\u3000\u00a0\t", "0123456789-----   ")
MASK = "[번호]"


def mask_identifiers(text):
    """Preserve the label, units and original typography outside the identifier."""
    def replace(match):
        value = match["value"]
        digits = sum(ch.isdigit() for ch in value)
        original = text[match.start():match.end()]
        if not digits:
            return original
        if not match["label"] and digits < 10 and not value.upper().startswith(("ORD-", "TRK-")):
            return original
        if digits <= 3 and _UNIT.match(text[match.end():]):
            return original
        return text[match.start():match.start("value")] + MASK

    return _CANDIDATE.sub(replace, text.translate(_FOLD))
