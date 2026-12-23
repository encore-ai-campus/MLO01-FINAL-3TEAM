"""Probe public, unauthenticated login resources. No redirects, cookies or body logging."""
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import re
import subprocess
import sys
from time import perf_counter
from urllib.parse import urlsplit


class Resources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "link" and attr.get("rel") != "stylesheet":
            return
        if tag not in ("link", "script", "img"):
            return
        path = attr.get("href" if tag == "link" else "src", "")
        if re.fullmatch(r"/static/[a-zA-Z0-9_.\-/]+(?:\?v=[\w.-]+)?", path) and ".." not in path:
            self.paths.add(path)


def probe(path):
    result = subprocess.run([
        "curl", "-q", "--noproxy", "*", "-fsS", "--max-time", "12",
        "-H", "Pragma: server-timing", "-D", "-", "-w",
        "\n%{http_code} %{time_starttransfer} %{time_total} %{size_download}",
        DOMAIN + path], capture_output=True, check=True).stdout
    raw, tail = result.rsplit(b"\n", 1)
    code, first, total, size = tail.decode().split()
    if code != "200":
        raise ValueError(code)
    head, body = raw.split(b"\r\n\r\n", 1)
    info = {"path": urlsplit(path).path, "ttfb_ms": round(float(first)*1000, 1),
            "total_ms": round(float(total)*1000, 1), "bytes": int(size)}
    for line in head.decode("latin1").splitlines():
        name, _, value = line.partition(":")
        if name.lower() in {"x-cache", "x-amz-cf-pop", "cache-control", "server-timing"}:
            info[name.lower()] = value.strip()
    return info, body


def page():
    start = perf_counter()
    html, body = probe("/login/")
    parser = Resources()
    parser.feed(body.decode())
    if not 1 <= len(parser.paths) <= 20:
        raise ValueError("Unexpected asset count")
    with ThreadPoolExecutor(4) as pool:
        assets = [row for row, _ in pool.map(probe, sorted(parser.paths))]
    return {"page_network_ms": round((perf_counter()-start)*1000, 1), "requests": [html, *assets]}


if __name__ == "__main__":
    if len(sys.argv) != 2 or not re.fullmatch(r"[a-zA-Z0-9.-]+", sys.argv[1]):
        sys.exit("Provide the approved web hostname without a scheme or path.")
    DOMAIN = "https://" + sys.argv[1]
    print(json.dumps({"proxy": probe("/readyz")[0], "pages": [page() for _ in range(3)]}))
