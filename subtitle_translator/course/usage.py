"""Observed subscription activity for the current edition, never quota deltas."""

import json
from collections import Counter, defaultdict

from .estimate import API, RATES, cost, inputs
from .requests_log import LEGACY_VERSION
from .store import setting


def _elapsed(intervals):
    total = end = 0
    if any(start is None for start, _ in intervals):
        return None
    for start, seconds in sorted(intervals):
        total += max(0, start + seconds - max(start, end))
        end = max(end, start + seconds)
    return round(total, 3)


def _summary(rows):
    counts = Counter()
    times, known = [], []
    for row, tokens in rows:
        counts[row["status"]] += 1
        if row["status"] == "reused":
            continue
        times.append((tokens.get("started_unix"), row["seconds"]))
        if "input_tokens" in tokens and "output_tokens" in tokens:
            known.append((row["model"], tokens))
    missing = len(times) - len(known)

    def price(rates):
        values = [cost(m, t, rates=rates) for m, t in known]
        return None if missing or None in values else round(sum(values), 4)

    return {
        "statuses": dict(counts),
        "attempts": len(times),
        "missing_usage": missing,
        "observed_input": sum(inputs(m, t) for m, t in known) if known else None,
        "observed_cached": sum(t.get("cached_input_tokens", 0) for _, t in known)
        if known
        else None,
        "observed_output": sum(t["output_tokens"] for _, t in known) if known else None,
        "serial_seconds": round(sum(duration for _, duration in times), 3),
        "active_seconds": _elapsed(times),
        "api_equivalent_usd": price(API),
        "overage_credits": price(RATES),
    }


def usage(db, lecture=None):
    legacy = setting(db, "options")["version"] == LEGACY_VERSION
    if (
        lecture is not None
        and not db.execute("SELECT 1 FROM jobs WHERE active=1 AND lecture=?", (lecture,)).fetchone()
    ):
        raise ValueError("Unknown lecture")
    groups, totals, seen = defaultdict(list), defaultdict(list), set()
    submitted, agents = Counter(), Counter()
    for row in db.execute(
        """SELECT r.data FROM revisions r JOIN jobs j ON r.job=j.key
           WHERE j.active=1 AND r.action='submitted' AND (? IS NULL OR j.lecture=?)""",
        (lecture, lecture),
    ):
        receipt = json.loads(row["data"])
        submitted[receipt["stage"]] += 1
        agents[receipt["agent"]] += 1
    review_times = []
    for row in db.execute(
        """SELECT j.lecture,c.job,c.model,c.stage,c.usage,c.seconds,c.status
           FROM calls c JOIN jobs j ON c.job=j.key
           WHERE j.active=1 AND (? IS NULL OR j.lecture=?) ORDER BY c.id""",
        (lecture, lecture),
    ):
        model, stage = row["model"], row["stage"]
        provider = "agy" if model.startswith("gemini-") else "codex"
        tokens = json.loads(row["usage"] or "{}") or {}
        # Older runs recorded a second full translate/review under the same
        # stage names. Infer the role only after the initial successful pass.
        if legacy:
            key = (row["job"], model, stage)
            if key in seen:
                stage = {"translate": "repair", "review": "rereview"}.get(stage, stage)
            if row["status"] in ("ok", "reused"):
                seen.add(key)
        role = (row["lecture"], stage, provider, model, tokens.get("effort", "unknown"))
        groups[role].append((row, tokens))
        totals[provider].append((row, tokens))
        if stage in ("review", "rereview", "recheck") and row["status"] != "reused":
            review_times.append((tokens.get("started_unix"), row["seconds"]))
    return {
        "scope": "Active packets only. Excludes discovery and archived jobs. Local reuse is unbilled.",
        "legacy_roles_inferred": legacy,
        "agent_submissions": {
            "total": sum(submitted.values()),
            "by_stage": dict(submitted),
            "by_agent": dict(agents),
            "metered": False,
        },
        "review_active_seconds": _elapsed(review_times) if review_times else None,
        "providers": {provider: _summary(rows) for provider, rows in totals.items()},
        "breakdown": [
            {
                "lecture": n,
                "stage": stage,
                "provider": provider,
                "model": model,
                "effort": effort,
                **_summary(rows),
            }
            for (n, stage, provider, model, effort), rows in sorted(groups.items())
        ],
    }


def lecture_totals(db, lectures):
    """Keep the run response's provider map stable while reporting unmetered work separately."""
    totals = {n: usage(db, n) for n in sorted(lectures)}
    return {
        "lecture_usage": {n: entry["providers"] for n, entry in totals.items()},
        "lecture_review_active_seconds": {
            n: entry["review_active_seconds"] for n, entry in totals.items()
        },
        "lecture_submissions": {
            n: entry["agent_submissions"]
            for n, entry in totals.items()
            if entry["agent_submissions"]["total"]
        },
    }
