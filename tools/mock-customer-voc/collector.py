"""Load three simulated customer channels into the local SQLite inbox."""
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from voc_store import Inbox

HERE = Path(__file__).resolve().parent
CHANNELS = ("gmail", "discord", "notion")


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
    added = inbox.load(customer_clients())
    print(f"SQLite: {inbox.path}")
    for channel, count in added.items():
        print(f"{channel}: inserted={count}, total={len(inbox.records(channel))}")
