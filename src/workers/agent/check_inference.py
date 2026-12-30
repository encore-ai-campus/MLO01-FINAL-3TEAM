"""Measure only local inference. Use after the acceptance queue has drained."""
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from .runtime import chat, ENDPOINT, TOOLS, instructions


def sample(size):
    text = ("일반 상품 구매 내역입니다. " * size)+"어제 산 상품의 환불 기준을 알려 주세요."
    payload=dict(model=ENDPOINT.resolve_model(), tools=TOOLS, temperature=0, max_tokens=160, tool_choice="auto",
                 chat_template_kwargs={"enable_thinking":False},
                 messages=[{"role":"system","content":instructions()},{"role":"user","content":text}])
    start=time.monotonic()
    result,usage=chat(payload,60)
    return dict(input=usage["prompt_tokens"], output=usage["completion_tokens"],
                cached=(usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
                tool=result["name"], ms=round(1000*(time.monotonic()-start),1))


def main():
    sample(0)
    for workers in (1,2):
        for size in (0,100):
            with ThreadPoolExecutor(workers) as pool:
                start=time.monotonic()
                results=list(pool.map(sample,[size]*2))
                seconds=time.monotonic()-start
            memory=subprocess.check_output(["nvidia-smi","--query-gpu=memory.used",
                                            "--format=csv,noheader,nounits"],text=True).splitlines()[0]
            print("BENCH",json.dumps(dict(concurrency=workers,repeats=size,samples=results,seconds=round(seconds,3),
                  p95_ms=max(x["ms"] for x in results),requests_s=round(len(results)/seconds,3),
                  output_tokens_s=round(sum(x["output"] for x in results)/seconds,2),used_mib=int(memory))),flush=True)


if __name__=="__main__":
    main()
