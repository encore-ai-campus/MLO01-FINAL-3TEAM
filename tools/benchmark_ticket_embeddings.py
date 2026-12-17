"""Run in an isolated Intel CPU container with src/workers/embedding on PYTHONPATH."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from time import perf_counter

import numpy as np
import torch

from encoder import Encoder, Task
from ticket_batches import TicketBatches


# Each held-out query has two labelled relevant tickets. Never read production tickets.
CASES = [
    ("송장 조회가 멈췄어요", "택배 추적이 사흘째 집하 상태입니다", "배송 조회에 며칠째 이동 내역이 안 나와요"),
    ("카드 취소했는데 환불은 언제죠", "결제 취소 후 카드 대금이 그대로 청구됐습니다", "카드 승인 취소 금액의 입금 일자 문의"),
    ("물건 받는 주소 바꿀래요", "주문한 상품 수령지를 회사로 수정하고 싶어요", "발송 전에 배송지 변경 부탁해요"),
    ("비밀번호를 잊었습니다", "로그인 암호 재설정 메일이 오지 않습니다", "비밀 번호를 다시 설정하려면 어디로 가죠"),
    ("파손된 물건이 왔어요", "상자를 열었는데 유리컵이 깨져 있습니다", "배송 중 상품이 깨졌어요"),
    ("탈퇴하려고요", "회원 정보 삭제와 계정 해지를 요청합니다", "가입한 계정을 영구 삭제하고 싶습니다"),
    ("세금계산서 발급해 주세요", "사업자 등록번호로 세금 계산서를 받고 싶어요", "법인 주문 증빙용 전자세금계산서 신청"),
    ("적립금이 사라졌습니다", "쇼핑 포인트 소멸 내역 확인 부탁합니다", "쌓아 둔 마일리지가 없어졌는데 복구되나요"),
    ("다른 색으로 교환할래요", "검정 대신 빨강 상품으로 바꿀 수 있나요", "구입한 옷의 색상을 바꿔 받고 싶어요"),
    ("결제가 중복됐어요", "같은 주문이 카드에서 두 번 승인되었습니다", "한 번 샀는데 돈이 두 번 빠져나갔습니다"),
    ("품절 제품 언제 들어와요", "매진된 가방의 재입고 날짜를 알려주세요", "재고가 없는 모델의 판매 재개 일정이 궁금해요"),
    ("반품 택배비는 얼마인가요", "단순 변심으로 돌려보내면 운송비가 얼마나 나오나요", "반송 배송비 부담 금액 문의"),
    ("인증 문자가 안 와요", "휴대폰 본인 확인 번호가 수신되지 않아요", "인증 코드 SMS를 다시 받고 싶습니다"),
    ("정기 배송 해지할게요", "매달 자동 발송되는 구독을 중단해 주세요", "정기 구독 갱신을 취소하고 싶습니다"),
    ("할인 쿠폰 적용이 안 돼요", "쿠폰 번호를 입력하면 사용할 수 없대요", "주문서에 프로모션 코드가 반영되지 않습니다"),
    ("상품이 하나 빠졌어요", "세 개를 주문했는데 상자에 두 개만 왔습니다", "구성품 누락으로 나머지를 보내주세요"),
]


def run(model, queries, rounds, optimized):
    model.batch_tickets = optimized
    sizes, elapsed, total = [], [], 0
    documents = [text for _, *pair in CASES for text in pair]

    def send(texts):
        sizes.append(len(texts))
        return model.encode(model.key, texts, task=Task.TICKET)

    cache = TicketBatches(send) if optimized else None

    def path(inputs, scopes, start):
        vectors = cache.encode(model.key, inputs, scopes) if cache else [send([x])[0] for x in inputs]
        return vectors, perf_counter() - start

    corpus = []
    try:
        with ThreadPoolExecutor(2) as pool:
            for r in range(rounds):
                for i in range(0, len(documents), 4):
                    first = documents[i:i+4]
                    # One multi-message ticket per burst has a different representative.
                    whole = [first[0] + "\n추가로 진행 상황도 알려 주세요.", *first[1:]]
                    scopes = [f"test/{r}/{i+j}" for j in range(len(first))]
                    start = perf_counter()
                    futures = [pool.submit(path, texts, scopes, start) for texts in (first, whole)]
                    (vectors, a), (_, b) = [f.result() for f in futures]
                    elapsed.append(1000*max(a, b))
                    total += max(a, b)
                    if not r:
                        corpus.extend(vectors)
    finally:
        if cache:
            cache.close()
    scores = np.asarray(queries) @ np.asarray(corpus).T
    top = scores.argsort(axis=1)[:, ::-1][:, :5]
    recall = np.mean([sum(j//2 == i for j in row)/2 for i, row in enumerate(top)])
    samples = len(documents)*rounds
    report = dict(tickets=samples, bursts=len(elapsed), calls=len(sizes), vectors=sum(sizes),
                  p50_p95_p99_burst_ms=np.percentile(elapsed,[50,95,99]).round(2).tolist(),
                  tickets_per_second=round(samples/total,3), recall_at_5=float(recall))
    print(json.dumps({"optimized" if optimized else "baseline":report}), flush=True)
    return np.asarray(corpus)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint")
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    model = Encoder(args.checkpoint)
    print("revision", model.refresh(), flush=True)
    model.encode(model.key, ["준비"])
    queries = [model.encode(model.key, [q], task=Task.TICKET_QUERY)[0] for q, *_ in CASES]
    baseline = run(model, queries, args.rounds, False)
    new = run(model, queries, args.rounds, True)
    print("minimum matched document cosine", np.sum(baseline*new, axis=1).min(), flush=True)


if __name__ == "__main__":
    main()
