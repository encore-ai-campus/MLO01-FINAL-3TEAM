"""Load three simulated customer channels into the local SQLite inbox."""
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from voc_store import Inbox

HERE = Path(__file__).resolve().parent
CHANNELS = ("gmail", "discord", "notion")

# These 1:1 inquiries originate inside the customer's website.
WEBSITE_INQUIRIES = (
    (
        "website-001", "2026-01-02T09:00:00Z",
        "홈페이지에서 주문한 수납장이 예정일을 넘겼습니다. 배송 일정을 알려 주세요.",
        ("commerce", "delivery_delay", 0, "예정일 경과 후 배송 일정 문의"),
    ),
    (
        "website-002", "2026-01-02T09:10:00Z",
        "카드를 잃어버렸는데 앱에서 정지가 되지 않아 1:1 문의를 남깁니다. 즉시 차단해 주세요.",
        ("finance", "card_loss", 1, "분실 카드 사용 차단이 시급함"),
    ),
    (
        "website-003", "2026-01-02T09:20:00Z",
        "포장 주문에 추가한 주스가 빠졌어요. 누락된 음료만 환불받을 수 있을까요?",
        ("food_delivery", "order_item_missing", 0, "누락된 음료의 부분 환불 요청"),
    ),
)


class CustomerChannelClient:
    def __init__(self, channel, offset_minutes):
        self.channel = channel
        self.start = datetime(2026, 1, 1, 9, tzinfo=timezone.utc) + timedelta(minutes=offset_minutes)

    def collect(self):
        with (HERE / "samples.tsv").open(encoding="utf-8", newline="") as source:
            samples = list(csv.DictReader(source, delimiter="\t"))
        if len(samples) != 50:
            raise ValueError("Expected 50 scenarios per channel")
        for index, sample in enumerate(samples, start=1):
            timestamp = self.start + timedelta(minutes=3 * (index - 1))
            review = (sample["domain"], sample["category"], int(sample["is_urgent"]), sample["reason"])
            yield (
                f"{self.channel}-{index:03}",
                timestamp.isoformat().replace("+00:00", "Z"),
                sample[self.channel],
                review,
            )


def customer_clients():
    config = json.loads((HERE / "customer-clients.json").read_text(encoding="utf-8"))
    if set(config) != set(CHANNELS):
        raise ValueError("Expected gmail, discord and notion")
    return [CustomerChannelClient(channel, **config[channel]) for channel in CHANNELS]


if __name__ == "__main__":
    inbox = Inbox()
    added = inbox.load(customer_clients(), website=WEBSITE_INQUIRIES)
    print(f"SQLite: {inbox.path}")
    for channel, count in added.items():
        print(f"{channel}: inserted={count}, total={len(inbox.records(channel))}")
