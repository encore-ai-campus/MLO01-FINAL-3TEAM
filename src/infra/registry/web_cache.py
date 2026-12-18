"""Select an optional inline cache from the preceding verified develop push."""
import os
from release_manifest import resolve, validate


def platform_digests(previous):
    # The resolver checks the merged PR, CI, publication attempt and both child digests.
    return validate(resolve(previous), previous)["platform_digests"]


if __name__ == "__main__":
    digests = platform_digests(os.environ["PREVIOUS_SHA"])
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        for arch in ("amd64", "arm64"):
            print(f"{arch}={digests[arch]}", file=out)
