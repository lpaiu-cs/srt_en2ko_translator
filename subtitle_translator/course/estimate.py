"""Sample-based projections. Included usage, API-equivalent USD and overage credits are separate."""

from __future__ import annotations

import json
import math
from collections import defaultdict

# Standard speed, per million input / cached input / output tokens. 2026-12-12.
# https://learn.chatgpt.com/docs/pricing
RATES = {
    "gpt-6-luna": (2.5, 0.25, 12.5),
    "gpt-6.1-terra": (25, 1.25, 125),
    "gpt-6.2-sol": (50, 2.5, 250),
    "gpt-6.3-astra": (200, 10, 1000),
}
# https://developers.openai.com/api/docs/pricing
# https://cloud.google.com/model-garden/pricing (global)
API = {
    "gpt-6-luna": (0.1, 0.01, 0.5),
    "gpt-6.1-terra": (1, 0.05, 5),
    "gpt-6.2-sol": (2, 0.1, 10),
    "gpt-6.3-astra": (8, 0.4, 40),
    "gemini-4-neon": (3, 0.15, 15),
    "gemini-4-hydrogen": (0.75, 0.0375, 3.75),
}


def inputs(model, usage):
    """Codex includes cached input. agy reports cache reads separately."""
    count = usage.get("input_tokens", 0)
    return count + usage.get("cached_input_tokens", 0) if model.startswith("gemini-") else count


def cost(model, usage, cache=True, *, rates=API):
    if model not in rates or "input_tokens" not in usage or "output_tokens" not in usage:
        return None
    inp, reuse, out = rates[model]
    cached = usage.get("cached_input_tokens", 0) if cache else 0
    total = inputs(model, usage)
    if not 0 <= usage.get("cached_input_tokens", 0) <= total or usage["output_tokens"] < 0:
        raise ValueError("Invalid token counts")
    # Thinking is already included in output_tokens.
    return ((total - cached) * inp + cached * reuse + usage["output_tokens"] * out) / 1e6


def summarize(calls, scale, usd_per_point=None):
    if usd_per_point is not None and (usd_per_point <= 0 or not math.isfinite(usd_per_point)):
        raise ValueError("Use a positive finite calibration")
    usage = [(c["model"], json.loads(c["usage"])) for c in calls]
    if usd_per_point is not None and len({m.startswith("gemini-") for m, _ in usage}) > 1:
        raise ValueError("Separate providers have separate quotas. Do not apply one factor to both.")

    def price(cache, rates=API, divisor=1):
        costs = [cost(m, u, cache, rates=rates) for m, u in usage]
        return None if None in costs else round(sum(costs) * scale / divisor, 4)

    inp = sum(inputs(m, u) for m, u in usage)
    cached = sum(u.get("cached_input_tokens", 0) for _, u in usage)
    result = {
        "sample_calls": len(calls),
        "projected_calls": round(len(calls) * scale),
        "serial_hours": round(sum(c["seconds"] for c in calls) * scale / 3600, 2),
        "sample_input": inp,
        "sample_cached": cached,
        "sample_cached_pct": round(100 * cached / inp, 2) if inp else None,
        "sample_output": sum(u.get("output_tokens", 0) for _, u in usage),
        "api_usd": price(True),
        "no_cache_api_usd": price(False),
        "overage_credits": price(True, RATES),
        "no_cache_credits": price(False, RATES),
    }
    if usd_per_point is not None:
        result.update(
            assumed_usd_per_weekly_point=usd_per_point,
            weekly_points=price(True, divisor=usd_per_point),
            no_cache_weekly_points=price(False, divisor=usd_per_point),
        )
    return result


def estimate(db, usd_per_point=None):
    total = db.execute("SELECT count(*) FROM jobs WHERE active=1").fetchone()[0]
    groups = defaultdict(list)
    for row in db.execute("""SELECT jobs.key,jobs.lecture,jobs.packet,calls.model,calls.seconds,
            calls.usage,calls.stage,calls.status FROM jobs JOIN calls ON jobs.key=calls.job
            WHERE jobs.active=1 AND jobs.status IN ('validated','approved','needs_review')
            AND calls.stage IN ('translate','review','repair','rereview')
            AND calls.status IN ('ok','reused') ORDER BY calls.id"""):
        groups[row["key"]].append(row)
    if not groups:
        return {"packets": total, "sample": 0, "note": "Run a representative pilot to estimate."}
    scale = total / len(groups)
    calls = [c for v in groups.values() for c in v]
    initial = [v[0] for v in groups.values() if v[0]["stage"] == "translate"]
    fresh = [c for c in calls if c["status"] == "ok"]
    return {
        "packets": total,
        "sample": len(groups),
        "sample_cues": sum(len(json.loads(v[0]["packet"])["cues"]) for v in groups.values()),
        "lectures": sorted({v[0]["lecture"] for v in groups.values()}),
        "initial_only": summarize(initial, scale, usd_per_point),
        "through_review": summarize(calls, scale, usd_per_point),
        "reused_calls": len(calls) - len(fresh),
        "new_calls_only": summarize(fresh, scale, usd_per_point),
        "basis": "Mean pilot calls × packets. New calls exclude local reuse. API and overage equivalents only. Excludes human review, quota waits, failed attempts and term discovery. Weekly points require a user estimate.",
    }
