"""Re-run on a frozen synthetic corpus. Each run gets a new, immutable-by-convention folder."""
import csv
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import re
import statistics
import subprocess
import sys
import time
import unicodedata



def parse(file, variant):
    if variant == "historical":
        rev = {".docx":"7678a25", ".xlsm":"efa6d16", ".hwpx":"efa6d16", ".pptx":"11504c5",
               ".xlsx":"11504c5", ".pdf":"6cd6357"}[file.suffix]
        root = file.parent.parent / "history" / rev / "src/backend"
        if not root.is_dir():
            raise FileNotFoundError(root)
        if str(root) != sys.path[0]:
            sys.path.insert(0, str(root))
        import apps.skills
        if not Path(apps.skills.__file__).resolve().is_relative_to(root.resolve()):
            raise RuntimeError("Historical parser package resolution failed")
        if file.suffix == ".docx":
            from apps.skills.policy.scripts.parse_docx import parse_docx
            return parse_docx(file.name, file.read_bytes())
        variant = "document"
    from apps.skills.policy.scripts.parse_policy import parse_policy
    content = file.read_bytes()
    if variant == "document":
        return parse_policy(file.name, content)
    from apps.skills.policy.scripts.parse_image import parse_image
    if variant == "selective":
        return parse_image(file.name, content)
    from image_preprocessing import correct_scan
    return parse_image(file.name, content, preprocess=correct_scan if variant == "opencv" else None)


def worker(file, variant, repeat):
    # Time the first call separately to avoid mixing initial imports with steady state.
    for trial in range(repeat + 1):
        start = time.perf_counter()
        try:
            result = parse(file, variant)
            error = ""
        except Exception as exc:
            result = []
            error = type(exc).__name__ + ": " + str(exc)[:120]
        ms = (time.perf_counter()-start)*1000
        print(json.dumps(dict(trial=trial, ms=round(ms, 3), error=error, result=result)), flush=True)


def measure(file, variant, repeat):
    import psutil
    with subprocess.Popen([sys.executable, __file__, "--one", str(file), variant, str(repeat)],
                          stdout=subprocess.PIPE, text=True) as child:
        proc = psutil.Process(child.pid)
        peak = 0
        # Keep pipe output bounded by draining it on a separate thread.
        from threading import Thread
        output = []
        drain = Thread(target=lambda: output.extend(child.stdout))
        drain.start()
        deadline = time.monotonic()+180
        while child.poll() is None:
            if time.monotonic() > deadline:
                child.kill()
                raise TimeoutError(file.name)
            try:
                rss = sum(p.memory_info().rss for p in [proc, *proc.children(recursive=True)])
                peak = max(peak, rss)
            except psutil.NoSuchProcess:
                pass
            time.sleep(.01)
        drain.join()
        if child.returncode or len(output) != repeat + 1:
            raise RuntimeError(file.name)
    return [json.loads(line) for line in output], round(peak / 2**20, 2)


def distance(a, b):
    row = list(range(len(b)+1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1):
            new.append(min(new[-1]+1, row[j]+1, row[j-1]+(x != y)))
        row = new
    return row[-1]


def normalized(text):
    return "".join(unicodedata.normalize("NFC", text).split())


def score(actual, lines):
    ref = normalized("".join(lines))
    text = normalized("".join(s["body"] for s in actual))
    def numbers(v):
        return re.findall(r"[0-9][0-9,]*(?:원|시간|일)", v)
    return dict(chars=len(ref), errors=distance(ref, text), hangul=len(re.findall("[가-힣]", ref)),
                hangul_errors=distance(*[re.sub("[^가-힣]", "", x) for x in (ref, text)]),
                numbers_ok=numbers(ref) == numbers(text), exact=ref == text,
                cited=bool(actual) and all(s["locator"] and len(s["positions"]) == len(s["body"].splitlines())
                                            and all(s["positions"]) for s in actual))


def run(source, dest, mode, repeat):
    truth = json.loads((source/"truth.json").read_text())
    jobs = []
    for name, case in truth.items():
        f = source/name
        assert hashlib.sha256(f.read_bytes()).hexdigest() == case["sha256"]
        if f.suffix in (".png", ".jpg", ".jpeg", ".webp"):
            if mode == "selective":
                jobs.append((name, mode))
            elif mode == "all":
                jobs.extend((name, v) for v in ("pillow", "opencv"))
        elif mode != "selective":
            jobs.append((name, "historical" if mode == "historical" else "document"))
    random.Random(377).shuffle(jobs)
    dest.mkdir(parents=True, exist_ok=False)
    (dest/"environment.txt").write_text(platform.platform()+"\n"+sys.version+"\n"+
        subprocess.check_output(["tesseract", "--version"], text=True)+
        subprocess.check_output([sys.executable,"-m","pip","freeze"], text=True))
    records = []
    with (dest/"raw.jsonl").open("x") as raw:
        for name, variant in jobs:
            runs, rss = measure(source/name, variant, repeat)
            raw.write(json.dumps(dict(name=name, variant=variant, runs=runs, rss=rss), ensure_ascii=False)+"\n")
            raw.flush()
            assert all(r["result"] == runs[0]["result"] for r in runs)
            result = runs[0]["result"]
            row = dict(name=name, variant=variant, ext=Path(name).suffix[1:], case=name.split("_")[1].split(".")[0],
                       first_ms=runs[0]["ms"], ms=statistics.median(r["ms"] for r in runs[1:]), peak_mib=rss,
                       sections=len(result), error=runs[0]["error"], **score(result,truth[name]["lines"]))
            records.append(row)
    with (dest/"samples.csv").open("x", encoding="utf-8-sig") as out:
        writer = csv.DictWriter(out, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    print(len(records),"cases;",sum(bool(r["error"]) for r in records),"errors")


if __name__ == "__main__":
    if sys.argv[1] == "--one":
        worker(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    else:
        run(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
