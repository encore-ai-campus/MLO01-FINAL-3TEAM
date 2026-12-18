"""Select an optional inline cache from the preceding verified develop push."""
import os
from release_manifest import resolve, validate


def platform_digests(previous):
    # The resolver checks the merged PR, CI, publication attempt and all platform digests.
    return {"amd64": validate(resolve(previous), previous)["platform_digests"]["amd64"]}


if __name__ == "__main__":
    digests = platform_digests(os.environ["PREVIOUS_SHA"])
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print("amd64=" + digests["amd64"], file=out)
