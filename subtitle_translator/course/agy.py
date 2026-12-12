"""Gemini 4 via local Antigravity CLI, using the signed-in Gemini pool."""

from __future__ import annotations

import json
import subprocess
import tempfile

from .codex import BadReply, Paused, _environment

HYDROGEN = "gemini-4-hydrogen"
NEON = "gemini-4-neon"
MODELS = {HYDROGEN: "Gemini 4 Hydrogen", NEON: "Gemini 4 Neon"}
DENY = ("command", "unsandboxed", "read_file", "write_file", "read_url", "execute_url", "mcp")


def _run(args, message=None, timeout=30):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
        try:
            result = subprocess.run(
                ["agy", *args],
                check=False,
                cwd=cwd,
                env=_environment(),
                input=message,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Paused("Antigravity CLI unavailable or timed out") from exc
        if result.returncode:
            raise Paused("Antigravity request stopped. Check CLI, sign-in, quota and model.")
        return result.stdout


def quota(reserve=15, model=HYDROGEN):
    if not 1 <= reserve <= 99:
        raise ValueError("reserve must be between 1 and 99")
    try:
        data = json.loads(_run(["usage", "--json"]))
        if data["status"] != "SUCCESS":
            raise Paused("Antigravity subscription unavailable")
        group = next(g for g in data["command"]["data"]["groups"] if g["name"] == "Gemini Models")
        if MODELS[model] not in group["description"]:
            raise Paused("No matching Gemini usage information")
        windows = {}
        for b in group["buckets"]:
            f = b["remaining_fraction"]
            if type(f) not in (int, float) or not 0 <= f <= 1:
                raise Paused("Invalid Antigravity remaining fraction")
            windows[b["window"]] = {"remaining": f * 100, "reset": b.get("reset_time")}
        if not {"weekly", "5h"}.issubset(windows):
            raise Paused("Missing Gemini quota window")
    except (KeyError, StopIteration, TypeError, ValueError) as exc:
        raise Paused("Cannot verify Gemini subscription quota") from exc
    if min(w["remaining"] for w in windows.values()) <= reserve:
        raise Paused("Gemini subscription reserve reached")
    return windows


def _parse(output, expected):
    final = None
    selected = None
    try:
        for line in output.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event["event"] == "init":
                selected = event["init"]["model"]
            if event["event"] == "step_update":
                step = event["step_update"]["step_type"]
                if step not in {
                    "user_input",
                    "system_message",
                    "agent_response",
                    "thinking",
                    "planner_response",
                    "finish",
                }:
                    raise Paused("Unexpected Antigravity step: " + str(step)[:60])
            if event["event"] == "result":
                if final is not None:
                    raise Paused("Multiple responses from Antigravity")
                final = event["result"]
        # The CLI can use an additional turn to serialize the schema.
        if selected != expected or not final or final["status"] != "SUCCESS":
            raise Paused("Antigravity turn did not complete normally")
        usage = final["usage"]
        counts = {k: v for k, v in usage.items() if type(v) is int}
        counts["cached_input_tokens"] = counts.pop("cache_read_tokens", 0)
        return final["structured_output"], counts
    except (TypeError, KeyError, ValueError, AttributeError) as exc:
        raise BadReply("Malformed Antigravity response") from exc


class Antigravity:
    def __init__(self, reserve=15, timeout=240):
        self.reserve = reserve
        self.timeout = timeout
        self.last = {}

    def request(self, model, prompt, schema, *, effort="low"):
        self.last = {}
        if model not in MODELS or effort not in {"low", "medium", "high", "xhigh"}:
            raise Paused("Unsupported Antigravity model or effort")
        windows = quota(self.reserve, model)
        self.last = {"windows_before": windows, "effort": effort}
        settings = {"permissions": {"deny": [op + "(*)" for op in DENY]}}
        args = [
            "--sandbox",
            "--mode",
            "plan",
            "--disable-slash-commands",
            "--settings",
            json.dumps(settings),
            "--model",
            model + "-" + effort,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--json-schema",
            json.dumps(schema),
            "--print-timeout",
            str(self.timeout) + "s",
        ]
        stdin = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        reply, usage = _parse(_run(args, stdin, self.timeout + 10), model + "-" + effort)
        self.last.update(usage)
        return reply
