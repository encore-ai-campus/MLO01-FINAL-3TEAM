"""Match an internal preflight to one verified web image and promotion attempt."""
from dataclasses import dataclass
import re
import time

from ghcr_pilot import DIGEST, REPO, SHA

ROOT = "repos/" + REPO
PREFIX = "DB preflight "
MARKER = "delivery.vip/preflight-actor"


def number(value):
    if not re.fullmatch("[1-9][0-9]{0,19}", str(value)):
        raise ValueError("Invalid DB preflight identity")
    return int(value)


@dataclass(frozen=True)
class Request:
    sha: str
    run: int
    attempt: int
    digest: str
    actor: int

    def __post_init__(self):
        if not SHA.fullmatch(self.sha) or not DIGEST.fullmatch(self.digest):
            raise ValueError("Invalid DB preflight revision or digest")
        for value in (self.run, self.attempt, self.actor):
            if type(value) is not int or value <= 0:
                raise ValueError("Invalid DB preflight identifier")

    @property
    def context(self):
        return f"vip/db-preflight/{self.run}/{self.attempt}"

    @property
    def link(self):
        return f"https://github.com/{REPO}/actions/runs/{self.run}/attempts/{self.attempt}"

    def result(self, read):
        # GitHub returns the most recent commit statuses first. A status from
        # another account can neither authorize nor veto this activation.
        rows = read(f"{ROOT}/commits/{self.sha}/statuses", {"per_page": 100})
        for row in rows:
            if row["context"] == self.context and row["creator"]["id"] == self.actor:
                if row["description"] != self.digest or row["target_url"] != self.link:
                    raise ValueError("Preflight evidence does not match this image and run")
                return row["state"]
        return None


def require(env, old, read, *, sleep=time.sleep, clock=time.monotonic):
    actor = env.get("VIP_DB_PREFLIGHT_ACTOR_ID")
    previous = any(MARKER in obj.get("metadata", {}).get("annotations", {})
                   for obj in old.get("items", [old]))
    if not actor:
        if previous:
            raise ValueError("Refusing to remove the DB preflight gate")
        return
    if env.get("VIP_DB_PRESYNC") != "true":
        raise ValueError("DB preflight requires DB PreSync")
    request = Request(env["GITHUB_SHA"], number(env["GITHUB_RUN_ID"]),
                      number(env["GITHUB_RUN_ATTEMPT"]), env["AMD64_DIGEST"], number(actor))
    end = clock() + 480
    while clock() < end:
        if read(ROOT + "/git/ref/heads/develop")["object"]["sha"] != request.sha:
            raise ValueError("Develop advanced during DB preflight")
        state = request.result(read)
        if state == "success":
            print("Read-only database preflight passed for this image")
            return
        if state is not None:
            raise ValueError("DB preflight failed; inspect the internal Job before rerunning all jobs")
        sleep(12)
    raise TimeoutError("No verified DB preflight result. GitOps unchanged. Check the internal watcher.")
