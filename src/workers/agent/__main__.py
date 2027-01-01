"""Offline smoke test. No DB, external model or Discord client."""
from .domain import Conversation, Evidence
from .worker import Job, Ports, build_worker


def main():
    job = Job("demo", "ticket", 1, "lease")
    calls = iter([
        {"name": "END", "arguments": {"tool_reason_code": "CUSTOMER_RESOLVED",
                                      "decision_context": {"closing_type": "RESOLVED"}}},
        {"name": "ASK", "arguments": {"question": "사용하셨나요?"}},
        {"name": "SEARCH", "arguments": {"query": "환불 가능 기간"}},
        {"name": "HANDOFF", "arguments": {"reason": "CUSTOMER_REQUEST"}},
    ])
    def record(_, decision):
        print(decision.kind, decision.value)
        return True

    worker = build_worker(Ports(
        load=lambda j: Conversation(j.company, j.ticket, j.revision, (("customer", "환불 문의"),)),
        intent=lambda _: next(calls),
        search=lambda company, _: Evidence(company, "미사용 상품은 구매 후 7일 이내입니다.", True, True, True),
        reserve=record, finish=record, handoff=record, current=lambda _: True,
    ))
    for expected in ("END", "ASK", "ANSWER", "HANDOFF"):
        if worker.invoke({"job": job})["outcome"] != expected:
            raise RuntimeError(expected)


if __name__ == "__main__":
    main()
