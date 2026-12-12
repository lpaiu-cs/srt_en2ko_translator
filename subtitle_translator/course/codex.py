"""Local, ChatGPT-authenticated Codex. Never fall back to an API client."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path


class Paused(RuntimeError):
    """No more work should be scheduled until the blocking condition changes."""


class BadReply(ValueError):
    """The request ran but did not return a usable translation."""


def _environment():
    # config.py can load .env into the parent. Never inherit credentials, proxies
    # or provider selection from it, even for the account check.
    return {
        k: os.environ[k]
        for k in ("HOME", "PATH", "LANG", "TMPDIR", "SystemRoot", "USERPROFILE")
        if k in os.environ
    }


def subscription(*, reserve=15, models=False):
    """Ask the local CLI for its account and usage. Never read auth.json."""
    if not 1 <= reserve <= 99:
        raise ValueError("reserve must be between 1 and 99")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
        try:
            p = subprocess.Popen(
                ["codex", "app-server", "--stdio"],
                cwd=cwd,
                env=_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
            )
        except OSError as exc:
            raise Paused("Codex CLI unavailable") from exc
        lines = queue.Queue()

        def read():
            try:
                for line in p.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + 30

        def rpc(method, params, index=None):
            request = {"method": method, "params": params}
            if index is not None:
                request["id"] = index
            print(json.dumps(request), file=p.stdin, flush=True)
            if index is None:
                return
            while True:
                raw = lines.get(timeout=max(0, deadline - time.monotonic()))
                if not raw:
                    raise Paused("Codex account check stopped")
                message = json.loads(raw)
                if message.get("id") == index:
                    return message["result"]

        try:
            rpc("initialize", {"clientInfo": {"name": "srt_course", "version": "1"}}, 1)
            rpc("initialized", {})
            account = rpc("account/read", {}, 2)["account"]
            if not account or account.get("type") != "chatgpt":
                raise Paused("ChatGPT sign-in required. API credentials are not accepted.")
            result = rpc("account/rateLimits/read", {"excludeResetCreditDetails": True}, 3)
            limits = result["rateLimits"]
            windows = [limits[k] for k in ("primary", "secondary") if limits.get(k)]
            if not windows or any(
                type(w["usedPercent"]) is not int or not 0 <= w["usedPercent"] <= 100 for w in windows
            ):
                raise Paused("Cannot verify included usage")
            remaining = min(100 - w["usedPercent"] for w in windows)
            if limits.get("rateLimitReachedType") or remaining <= reserve:
                raise Paused(f"Subscription reserve reached ({remaining}% remaining)")
            status = {"plan": account["planType"], "remaining": remaining, "windows": windows}
            if models:
                status["models"] = {
                    m["model"]: [e["reasoningEffort"] for e in m["supportedReasoningEfforts"]]
                    for m in rpc("model/list", {}, 4)["data"]
                }
            return status
        except (OSError, ValueError, TypeError, AttributeError, KeyError, queue.Empty) as exc:
            raise Paused("Cannot verify Codex subscription or quota") from exc
        finally:
            p.terminate()
            try:
                p.wait(3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            reader.join(2)
            p.stdin.close()
            p.stdout.close()


def _parse(stdout, returncode):
    events = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    usage = {}
    final = None
    for event in events:
        kind = event.get("type")
        if kind == "turn.completed":
            usage = event.get("usage") or {}
        if kind == "item.completed":
            item = event["item"]
            if item.get("type") == "agent_message":
                final = item.get("text")
            elif item.get("type") not in {"reasoning", "plan"}:
                raise Paused("Unexpected tool use in translation session")
    if returncode or not any(e.get("type") == "turn.completed" for e in events):
        # Do not copy CLI stderr, transcript, credentials, or account details into logs.
        raise Paused("Codex request stopped. Check login, quota, model and CLI version.")
    try:
        payload = json.loads(final)
    except (ValueError, TypeError) as exc:
        raise BadReply("No valid final JSON from Codex") from exc
    return payload, {k: v for k, v in usage.items() if isinstance(v, int)}


class Codex:
    def __init__(self, reserve=15, timeout=240):
        self.reserve = reserve
        self.timeout = timeout
        self.models = None
        self.last = {}

    def request(self, model, prompt, schema, *, effort="low"):
        self.last = {}
        quota = subscription(reserve=self.reserve, models=self.models is None)
        if self.models is None:
            self.models = quota.pop("models")
        if model not in self.models:
            raise Paused(f"Model unavailable for this subscription: {model}")
        if effort not in self.models[model]:
            raise Paused(f"Unsupported reasoning effort for {model}: {effort}")
        self.last = {"remaining_before": quota["remaining"], "effort": effort}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
            path = Path(cwd) / "schema.json"
            path.write_text(json.dumps(schema), encoding="utf-8")
            cmd = [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "--json",
                "--model",
                model,
                "-c",
                'forced_login_method="chatgpt"',
                "-c",
                'model_provider="openai"',
                "-c",
                f'model_reasoning_effort="{effort}"',
                "-c",
                'web_search="disabled"',
                "-c",
                "project_doc_max_bytes=0",
                "--output-schema",
                str(path),
            ]
            for feature in ("hooks", "shell_tool", "apps", "plugins", "memories", "multi_agent"):
                cmd.extend(["--disable", feature])
            try:
                result = subprocess.run(
                    cmd + ["-"],
                    input=prompt,
                    check=False,
                    cwd=cwd,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    env=_environment(),
                    timeout=self.timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise Paused("Codex unavailable or timed out") from exc
            reply, usage = _parse(result.stdout, result.returncode)
            self.last.update(usage)
            return reply
