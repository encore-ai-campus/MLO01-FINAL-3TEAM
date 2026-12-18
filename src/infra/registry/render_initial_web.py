"""Render an existing verified release into an empty GitOps checkout."""
from pathlib import Path
import sys
from promote_web import PATH, render
from release_manifest import resolve, verify_registry


def initial(sha, directory):
    m = resolve(sha)
    verify_registry(m, sha)
    image = m["images"]["web"]
    platforms = image["platform_digests"]
    release = m["publication"]
    text = render(sha, image["index_digest"], platforms["amd64"], platforms["arm64"],
                  str(m["develop_ci"]["run_id"]), str(release["run_id"]), str(release["attempt"]))
    target = Path(directory) / PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x") as output:
        output.write(text)


if __name__ == "__main__":
    initial(*sys.argv[1:])
