"""Limit the write set by subtitle position while keeping full reading context."""

from .catalog import digest
from .codex import BadReply


def plan(packet, draft, issues):
    held = {i["id"] for i in issues if i.get("kind") == "source"}
    fixes = [i for i in issues if i["id"] not in held and i.get("kind") == "fix"]
    if not fixes:
        return None
    ids = [c["id"] for c in draft["cues"]]
    positions = {ids.index(i["id"]) for i in fixes}
    editable = [
        n for k, n in enumerate(ids) if n not in held and any(abs(k - p) <= 2 for p in positions)
    ]
    terms = []
    for m, term in zip(packet["mentions"], draft["terms"]):
        span = ids[ids.index(m["start"]) : ids.index(m["end"]) + 1]
        if (
            held.isdisjoint(span)
            and term["target"] not in held
            and (term["target"] in editable or m["start"] in editable)
        ):
            terms.append(m["id"])
    return {
        "base": digest(draft),
        "draft": draft,
        "fix": fixes,
        "editable_cues": editable,
        "editable_terms": terms,
    }


def merge(plan, patch):
    if patch["base"] != plan["base"]:
        raise BadReply("Stale repair base")
    result = {}
    for field in ("cues", "terms"):
        allowed = plan["editable_" + field]
        changes = {item["id"]: item for item in patch[field]}
        if [item["id"] for item in patch[field]] != [n for n in allowed if n in changes]:
            raise BadReply("Duplicate, reordered or out-of-scope repair")
        result[field] = []
        for old in plan["draft"][field]:
            new = changes.get(old["id"], old)
            if (
                field == "terms"
                and new["target"] != old["target"]
                and (new["target"] not in plan["editable_cues"])
            ):
                raise BadReply("Out-of-scope term target")
            if old["id"] in changes and new == old:
                raise BadReply("Unchanged record in sparse repair")
            result[field].append(new)
    return result
