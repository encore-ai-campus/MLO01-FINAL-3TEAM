"""ChatGPT-login Codex CLI adapter. Never share the runner's secrets or worktree."""
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .judge import Judge, MODEL, PROMPT, Verdict, decode_text, schema


def _env():
    return {name: os.environ[name] for name in ("HOME", "PATH", "LANG", "CODEX_HOME")
            if name in os.environ}


def _cli(args, **kwargs):
    return subprocess.run(["codex", *args], env=_env(), capture_output=True,
                          text=True, encoding="utf-8", check=True, **kwargs)


def cli_version():
    with TemporaryDirectory() as cwd:
        status = _cli(["login", "status"], cwd=cwd, timeout=10)
        if "Logged in using ChatGPT" not in (status.stdout + status.stderr):
            raise ValueError("ChatGPT login required")
        return _cli(["--version"], cwd=cwd, timeout=10).stdout.strip()


def invoke(data, contract, attempt):
    with TemporaryDirectory() as cwd:
        Path(cwd, "schema.json").write_text(json.dumps(contract), encoding="utf-8")
        proc = _cli([
            "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "read-only", "--no-read-memories", "--no-subagents",
            "--web-search", "disabled", "-c", "features.shell_tool=false",
            "--model", MODEL, "--effort", "medium", "--json",
            "--output-schema", "schema.json", "-",
        ], cwd=cwd, input=PROMPT + "\n\n" + json.dumps(data, ensure_ascii=False), timeout=120)
    message = None
    completed = False
    for line in proc.stdout.splitlines():
        event = json.loads(line)
        kind = event["type"]
        if completed or kind in ("error", "turn.failed"):
            raise ValueError("failed turn")
        if kind in ("item.started", "item.completed"):
            item = event["item"]
            if item["type"] not in ("agent_message", "reasoning"):
                raise ValueError("unexpected action")
            if kind == "item.completed" and item["type"] == "agent_message":
                if message is not None or item.get("phase") not in (None, "final_answer"):
                    raise ValueError("unexpected message")
                message = item["text"]
        if kind == "turn.completed":
            usage = event.get("usage") or {}
            attempt["usage"] = {k: usage[k] for k in (
                "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"
            ) if type(usage.get(k)) is int and usage[k] >= 0} or None
            completed = True
    if not completed or not isinstance(message, str):
        raise ValueError("missing answer")
    return decode_text(message, data, contract)


class CodexJudge(Judge):
    def evaluate(self, case, result, data):
        error = self.preflight(case, result, data)
        if error:
            return Verdict(error=error)
        self.client.remaining -= 1
        attempt = dict(attempt=1, model=MODEL, provider="codex", usage=None, cost_usd=None)
        try:
            answer = invoke(data, schema(data), attempt)
            return Verdict(result=answer, attempts=[attempt])
        except subprocess.TimeoutExpired:
            error = "CODEX_TIMEOUT"
        except (OSError, subprocess.CalledProcessError):
            self.stopped = True
            error = "CODEX_FAILED"
        except (KeyError, TypeError, ValueError, AttributeError):
            error = "INVALID_OUTPUT"
        attempt["error"] = error
        return Verdict(error=error, attempts=[attempt])
