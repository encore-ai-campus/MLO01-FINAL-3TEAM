"""Exercise the monitor using only synthetic inputs in the isolated Compose project."""
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def call(path, data=None):
    request = Request("http://127.0.0.1:8080" + path, data=json.dumps(data).encode() if data is not None else None,
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=8) as response:
        return json.load(response)


def wait(path, predicate, seconds=90):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = call(path)
        if predicate(result):
            return result
        time.sleep(.8)
    raise AssertionError(result)


def main():
    proof = {}
    for channel in ("gmail", "discord"):
        data = {"channel": channel, "action": "new"}
        ident = call("/validation/channel", data)["id"]
        path = "/validation/channel?id=" + ident
        first = wait(path, lambda row: bool(row.get("broker")))
        assert first["source"] == first["broker"]["raw"] and all(row[2] for row in first["fields"])
        assert first["broker"]["event_id"] == ident and first["capture"] == 1
        assert call("/validation/channel", {**data, "action": "replay", "id": ident})["id"] == ident
        replay = call(path)
        assert replay["attempts"] == 2 and replay["capture"] == 1 and replay["duplicate"] is True
        assert replay["delivery"] == first["delivery"]
        new = call("/validation/channel", data)["id"]
        again = wait("/validation/channel?id=" + new, lambda row: bool(row.get("broker")))
        assert new != ident and again["fields"][-1][1] == first["fields"][-1][1]
        proof[channel] = {"event_id": ident, "new_event_id": new, "delivery": first["delivery"],
                          "replay_attempts": replay["attempts"]}
    ident = call("/validation/load", {"rate": 10, "duration": 5})["id"]
    try:
        call("/runs", {"mode": "kafka", "count": 100})
        raise AssertionError("simultaneous comparison run was accepted")
    except HTTPError as error:
        assert error.code == 409
    run = wait("/validation/load?id=" + ident,
               lambda data: data["run"]["status"] in {"done", "failed", "timeout"})["run"]
    assert run["status"] == "done" and run["total"] == {"input": 50, "kafka": 50, "ticket": 50}, run
    assert {stage for _, stage, _ in run["series"]} == {"input", "kafka", "ticket"}
    assert all(run["during"][stage] <= run["total"][stage] for stage in run["total"])
    print(json.dumps({"channel": proof, "load": run}, ensure_ascii=False))


if __name__ == "__main__":
    main()
