"""Offline public FAQ evaluation. This never authorizes retrieval or customer delivery."""
import re

# Deliberately asymmetric. A general rule supports an example only when the
# question asks for the rule, not the price, a refund date or the order status.
_SHIPPING_REFUND = re.compile(
    r"(?:출고|발송)\s*전(?:에)?\s*(?:주문\s*전체|전체\s*주문)를?\s*취소하면\s*"
    r"(?:결제한\s*)?(?:배송비|운임)도?\s*(?:함께\s*)?돌려받습니다[.]"
)


def equivalent_shipping_refund(question, expected, answer, quotes, authorized_sources):
    """Grade the Q96 public shipping rule against a grounded Q12 excerpt."""
    if (set(expected) != {96} or len(quotes) != 1 or not _SHIPPING_REFUND.search(answer)
            or not re.search(r"(?:발송|출고)\s*전", question)
            or not re.search(r"(?:전부|전체|모두)\s*취소", question)
            or not re.search(r"(?:배송비|운임).*(?:환급|환불|돌려|취소)", question)
            or re.search(r"일부|부분|출고 후|발송 후|얼마|언제|며칠|반품|교환|취소하지|제외", question)):
        return False
    quote = quotes[0]
    text = quote.get("text", "")
    heading = quote.get("heading_path", "").split(" › ")[-1]
    if not (quote.get("section_id") and quote.get("version_no") and quote.get("location")
            and re.match(r"Q0*12\b", heading) and answer in text):
        return False
    for row in authorized_sources:
        if (str(row["section_id"]) == str(quote["section_id"])
                and all(row[key] == quote.get(key) for key in ("title", "heading_path", "version_no"))
                and re.search(r"\bFAQ\b", row["title"], re.I)
                and text in row["body_text"] and quote["location"] in row["source_positions"]):
            return True
    return False
