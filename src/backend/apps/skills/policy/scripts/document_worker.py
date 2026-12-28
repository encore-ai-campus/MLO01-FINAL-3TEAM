"""One non-PDF upload per child. The parent owns timeout and job lease."""
import json
import sys

from .document import MAX_FILE, DocumentError
from .parse_policy import FORMATS, parse_policy


def main():
    extension = sys.argv[1]
    if extension not in FORMATS or extension == "pdf":
        raise SystemExit(2)
    try:
        sections = parse_policy("document." + extension, sys.stdin.buffer.read(MAX_FILE + 1))
    except DocumentError as exc:
        print(json.dumps({"error": str(exc)}))
    else:
        print(json.dumps({"sections": sections}))


if __name__ == "__main__":
    main()
