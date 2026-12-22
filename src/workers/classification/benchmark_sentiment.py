"""Run in an isolated serving image with MODEL_PATH and the production checkpoint mounted."""
import json
import statistics
import time
from pathlib import Path
from uuid import UUID

import torch

from voc_models.tickets import load

SAMPLE = "제품 교환 절차와 필요한 서류를 안내해 주세요. 배송은 언제 시작하나요? "
ORDER = ((1, 2, 4), (2, 4, 1), (4, 1, 2), (4, 2, 1), (2, 1, 4))


def cpu_stat():
    lines = Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines()
    return {key: int(value) for key, value in (line.split() for line in lines)}


def main():
    torch.set_num_interop_threads(1)
    torch.set_num_threads(1)
    predict = load()
    domain = str(UUID(int=1))
    samples = {}
    labels = {}
    for run, order in enumerate(((1, 2, 4), *ORDER)):
        for threads in order:
            torch.set_num_threads(threads)
            if torch.get_num_threads() != threads:
                raise RuntimeError("Unexpected intra-op thread count")
            for repeat in ([1, 4, 8] if run else [1]):
                text = SAMPLE * repeat
                before = cpu_stat()
                started = time.perf_counter()
                label = predict("sentiment", domain, text)["label"]
                elapsed = (time.perf_counter() - started) * 1000
                after = cpu_stat()
                if not label or label != labels.setdefault(len(text), label):
                    raise RuntimeError("Prediction mismatch between runs")
                if run:
                    samples.setdefault((threads, len(text)), []).append(elapsed)
                    print(json.dumps({
                        "threads": threads, "chars": len(text), "run": run,
                        "ms": round(elapsed, 1),
                        "cpu_ms": round((after["usage_usec"] - before["usage_usec"]) / 1000, 1),
                        "throttles": after["nr_throttled"] - before["nr_throttled"],
                    }), flush=True)
                time.sleep(0.3)
    for (threads, chars), values in sorted(samples.items()):
        print(json.dumps({"threads": threads, "chars": chars, "median_ms": round(statistics.median(values), 1)}))


if __name__ == "__main__":
    main()
