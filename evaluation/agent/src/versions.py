"""Content versions for the local runner. Callers supply explicit, non-secret inputs."""

import json
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from .dataset import Dataset


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def file_hashes(root: Path, files):
    """Hash a caller-selected list, never walk an entire checkout."""
    root = root.resolve()
    hashes = {}
    for name in files:
        path = (root / name).resolve()
        key = path.relative_to(root).as_posix()
        hashes[key] = sha256(path.read_bytes()).hexdigest()
    if not hashes:
        raise ValueError("empty file manifest")
    return dict(sorted(hashes.items()))


@dataclass(frozen=True)
class Version:
    identifier: str
    manifest_json: str
    missing: tuple[str, ...]

    @property
    def comparable(self):
        return not self.missing


def _version(prefix, manifest):
    missing = []

    def inspect(value, key):
        if isinstance(value, dict) and value:
            for name, part in value.items():
                inspect(part, f"{key}.{name}")
        elif isinstance(value, (list, tuple)) and value:
            for index, part in enumerate(value):
                inspect(part, f"{key}[{index}]")
        elif value is None or value in ({}, [], ()) or (
            isinstance(value, str) and value.strip() in ("", "UNKNOWN")
        ):
            missing.append(key)

    inspect(manifest, prefix)
    encoded = canonical(manifest)
    digest = sha256(encoded.encode("utf-8")).hexdigest()
    return Version(f"{prefix}-{digest}", encoded, tuple(sorted(missing)))


def agent_version(*, model, revision, finetuning, prompts, code, inference):
    return _version("AG", {
        "model": model, "revision": revision or "UNKNOWN",
        "finetuning": finetuning or "UNKNOWN", "prompts": prompts,
        "code": code, "inference": inference,
    })


def environment_version(dataset: Dataset, *, tenant, policies, search, index_revision,
                        embedding_revision, judge_model, judge_effort, judge_prompt,
                        evaluator_code, scoring_rules):
    return _version("ENV", {
        "dataset": dataset.digest, "tenant": tenant,
        "policies": [json.loads(p) for p in sorted(set(map(canonical, policies)))],
        "search": search, "index_revision": index_revision,
        "embedding_revision": embedding_revision, "judge_model": judge_model,
        "judge_effort": judge_effort, "judge_prompt": judge_prompt,
        "evaluator_code": evaluator_code, "scoring_rules": scoring_rules,
    })


@dataclass(frozen=True)
class RunIdentity:
    agent: Version
    environment: Version
    git_commit_sha: str
    dirty: bool
    run_id: UUID = field(default_factory=uuid4, init=False)

    def unchanged(self, agent, environment):
        return self.agent == agent and self.environment == environment
