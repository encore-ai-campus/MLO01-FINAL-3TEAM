"""Inject faults into a single disposable Linux parser slot using trusted fixture paths."""
import argparse
import hashlib
import json
from multiprocessing import Pipe
from multiprocessing.connection import Connection
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def serve(pipe):
    from apps.skills.policy.scripts.pdf_worker import extract

    pipe.send("ready")
    while True:
        path = pipe.recv()
        pipe.send("started")
        sections = extract(path.read_bytes())
        raw = json.dumps(sections, ensure_ascii=False, sort_keys=True).encode()
        pipe.send({"sha256": hashlib.sha256(raw).hexdigest(), "sections": len(sections)})


def memory():
    root = Path("/sys/fs/cgroup")
    fields = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
    return {"anon": int(fields["anon"]), "current": int((root / "memory.current").read_text())}


def receive(pipe, deadline):
    if not pipe.poll(max(0, deadline - time.monotonic())):
        raise TimeoutError
    return pipe.recv()


class Slot:
    def __init__(self):
        self.worker = None
        self.pipe = None
        self.scratch = None

    def start(self):
        self.scratch = TemporaryDirectory(prefix="policy-slot-")
        self.pipe, child = Pipe()
        with child:
            self.worker = subprocess.Popen(
                [sys.executable, __file__, "--child", str(child.fileno())],
                pass_fds=(child.fileno(),), start_new_session=True,
                env={**os.environ, "TMPDIR": self.scratch.name})
        if receive(self.pipe, time.monotonic() + 20) != "ready":
            raise RuntimeError("worker did not initialise")

    def retire(self):
        if self.worker is None:
            return
        pid = self.worker.pid
        try:
            # Popen creates this session before starting the worker interpreter.
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.worker.wait(timeout=5)
        self.pipe.close()
        self.scratch.cleanup()
        self.worker = None
        # Check for surviving members of the old worker group, including OCR children.
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        raise RuntimeError("retired process group still exists")

    def request(self, path, *, fault=None):
        if self.worker is None:
            self.start()
        pid = self.worker.pid
        deadline = time.monotonic() + 60
        record = {"pid": pid, "file": path.name, "fault": fault}
        try:
            self.pipe.send(path)
            if receive(self.pipe, deadline) != "started":
                raise RuntimeError("unexpected acknowledgement")
            if fault:
                if os.getpgid(pid) != pid:
                    raise RuntimeError("fault injection requires an isolated worker")
                record["loaded_memory"] = memory()
                if fault == "timeout":
                    os.kill(pid, signal.SIGSTOP)
                    deadline = time.monotonic() + 0.75
                elif fault == "crash":
                    os.kill(pid, signal.SIGKILL)
                else:
                    raise ValueError(fault)
            record.update(receive(self.pipe, deadline))
        except (TimeoutError, EOFError, ConnectionError) as error:
            record["failure"] = "deadline" if isinstance(error, TimeoutError) else "worker_exit"
            self.retire()
            # Allow allocator/cgroup counters to settle after waitpid.
            time.sleep(1)
            record["retired_memory"] = memory()
        return record


def run(root, reference):
    slot = Slot()
    records = []
    baseline = memory()
    semaphores = set(Path("/dev/shm").glob("sem.*"))
    try:
        for name, fault in [("brief", None), ("offset", None), ("long", "timeout"),
                            ("offset", None), ("long", "crash"), ("brief", None)]:
            record = slot.request(root / (name + ".pdf"), fault=fault)
            if fault:
                expected = {"timeout": "deadline", "crash": "worker_exit"}[fault]
                assert record.get("failure") == expected and "sha256" not in record
                assert record["retired_memory"]["anon"] < record["loaded_memory"]["anon"]
                record["new_named_semaphores_after_reap"] = len(set(Path("/dev/shm").glob("sem.*")) - semaphores)
                assert record["new_named_semaphores_after_reap"] == 0
            else:
                assert record["sha256"] == reference[record["file"]]
            records.append(record)
        assert records[0]["pid"] == records[1]["pid"] == records[2]["pid"]
        assert records[3]["pid"] == records[4]["pid"]
        assert len({records[i]["pid"] for i in (0, 3, 5)}) == 3
    finally:
        slot.retire()
    return {"baseline_memory": baseline, "records": records, "final_memory": memory()}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--child":
        with Connection(int(sys.argv[2])) as pipe:
            serve(pipe)
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    reference = json.loads(args.reference.read_text())["output_sha256"]
    args.output.write_text(json.dumps(run(args.fixtures, reference), indent=2) + "\n")
