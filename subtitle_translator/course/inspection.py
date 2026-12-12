"""Read-only, bounded views of a project for a reviewer or an agent."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from ..models import Cue
from ..text import normalize_text
from . import review
from .catalog import aligned_subtitles
from .requests_log import LEGACY_VERSION
from .store import active, configuration, imported_cues, limits, setting, verified
from .workflow import VERSION, check, rendered_cues

ADVISORIES = ("number", "identifier", "layout")
VIEWS = ("open", "source", "fix", "changed", "boundary", "rejected", "blocked", *ADVISORIES)


def _category(issue):
    # Only display a legacy tag. It must never authorize an edit.
    if "kind" in issue:
        return issue["kind"]
    for tag, kind in (("[원문 확인]", "source"), ("[수정]", "fix")):
        if issue["reason"].startswith(tag):
            return kind
    return "unclassified"


def _entries(db, lecture):
    entries = setting(db, "manifest")
    if lecture is not None:
        entries = [m for m in entries if m["lecture"] == lecture]
    if not entries:
        raise ValueError("Unknown lecture")
    return entries


def _packets(db, entry, options, against):
    rows = active(db, entry["lecture"])
    parts = []
    for row in rows:
        draft = json.loads(row["draft"] or "null")
        if draft is None and (imported := imported_cues(db, row["key"])):
            draft = {"cues": imported}  # Term choices are still pending.
        parts.append((row, verified(row, options), draft))
    other = {}
    if against is not None:
        other = aligned_subtitles(against, entry, [c for _, p, _ in parts for c in p["cues"]])
    return parts, other


def _external_cues(packet, external):
    return [Cue(**{**c, "text": external[c["index"]]}) for c in packet["cues"]]


def queue(db, *, kind=None, lecture=None, against=None, limit=12, offset=0):
    """One item per cue, in source order. A boundary belongs to the cue on its right."""
    kind = kind or ("changed" if against is not None else "open")
    if kind not in VIEWS or not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Use a valid queue, --limit 1..100 and nonnegative --offset")
    entries = _entries(db, lecture)
    if against is not None:
        if kind not in {"changed", "boundary", *ADVISORIES}:
            raise ValueError("--against supports changed, boundary, number, identifier or layout")
        if len(entries) > 1 and not Path(against).is_dir():
            raise ValueError("Select one lecture or compare a directory")
    options = setting(db, "options")
    cfg = configuration()
    if against is not None and kind == "changed" and options["limits"] != limits(cfg):
        raise ValueError("Restore the project's rendering settings before comparing subtitles")
    initial, proposals = {}, {}
    if kind == "rejected" or (kind == "changed" and against is None):
        initial, proposals = review.comparisons(db, lecture)
    counts, page = Counter(), []
    total = 0
    for entry in entries:
        parts, external = _packets(db, entry, options, against)
        previous = None
        for row, packet, draft in parts:
            key, state = row["key"], row["status"]
            if kind == "blocked" and state not in {"paused", "failed"}:
                continue
            if kind in {"open", "fix", "source"} and state != "needs_review":
                continue
            if kind == "changed" and against is not None and not draft:
                raise ValueError(f"Missing translation at lecture {row['lecture']} #{row['first']}")
            by_id = defaultdict(list)
            for fault in json.loads(row["faults"]):
                by_id[fault["id"]].append(fault)
            selected = {}
            if kind in {"open", "source", "fix", "blocked"}:
                for n, faults in by_id.items():
                    categories = sorted({_category(i) for i in faults})
                    if kind in {"open", "blocked"} or kind in categories:
                        example = next((i for i in faults if _category(i) == kind), faults[0])
                        selected[n] = {
                            "kinds": categories,
                            "issues": len(faults),
                            "reason": example["reason"][:150],
                        }
            elif kind in ADVISORIES:
                if not draft and not external:
                    continue
                cues = (
                    _external_cues(packet, external)
                    if external
                    else rendered_cues(packet, draft, cfg)
                )
                for n, category, note in review.cue_notes(packet["cues"], cues, cfg):
                    if category == kind:
                        selected[n] = {"advisory": note}
            elif kind == "changed" and draft:
                original = initial.get(key, draft)
                # Compare exported SRTs with exactly what the local renderer would
                # emit. A new line can separate a token from its Korean particle.
                rendered = rendered_cues(packet, draft, cfg) if external else None
                for pos, (old, current) in enumerate(
                    zip(original["cues"], draft["cues"], strict=True)
                ):
                    n = current["id"]
                    a, b = (
                        (rendered[pos].text, external[n])
                        if external
                        else (old["ko"], current["ko"])
                    )
                    if normalize_text(a) != normalize_text(b):
                        selected[n] = {"before": a[:150], "after": b[:150]}
            elif kind == "boundary":
                if not draft and not external:
                    previous = None
                    continue
                first, last = row["first"], row["last"]
                start = external[first] if external else draft["cues"][0]["ko"]
                if previous:
                    left_id, text = previous
                    if repeat := review.overlap(text, start):
                        selected[first] = {"left": left_id, "repeat": repeat[:150]}
                previous = (last, external[last] if external else draft["cues"][-1]["ko"])
            elif kind == "rejected":
                for proposal in proposals.get(key, {}).values():
                    if proposal["decision"] == "rejected":
                        edits = proposal["patch"]
                        changed = {c["id"] for c in edits["cues"]}
                        starts = {m["id"]: m["start"] for m in packet["mentions"]}
                        changed.update(starts[t["id"]] for t in edits["terms"])
                        for n in changed:
                            selected[n] = {"attempt": proposal["attempt"]}
            for n, detail in sorted(selected.items()):
                if offset <= total < offset + limit:
                    page.append({"lecture": row["lecture"], "cue": n, "state": state, **detail})
                counts[row["lecture"]] += 1
                total += 1
    return {
        "kind": kind,
        "legacy": options["version"] == LEGACY_VERSION,
        "against": str(against) if against is not None else None,
        "total": total,
        "by_lecture": dict(counts),
        "offset": offset,
        "next_offset": offset + len(page) if offset + len(page) < total else None,
        "items": page,
    }


def inspect_cue(db, lecture, cue, *, context=2, against=None):
    if not 0 <= context <= 12:
        raise ValueError("Choose --context 0..12")
    entry = _entries(db, lecture)[0]
    options, cfg = setting(db, "options"), configuration()
    parts, external = _packets(db, entry, options, against)
    rows = [(r, p, d, i, c) for r, p, d in parts for i, c in enumerate(p["cues"])]
    index = next((i for i, item in enumerate(rows) if item[-1]["index"] == cue), None)
    if index is None:
        raise ValueError("Unknown cue")
    row, packet, draft, pos, _ = rows[index]
    key = row["key"]
    initial, proposals = review.comparisons(db, key=key)
    faults = json.loads(row["faults"])
    context_rows = []
    for peer, _, translation, i, c in rows[max(0, index - context) : index + context + 1]:
        n = c["index"]
        item = {
            "id": n,
            "start": c["start"],
            "end": c["end"],
            "en": c["text"],
            "ko": translation["cues"][i]["ko"] if translation else None,
        }
        if peer["key"] != key:
            item["adjacent_packet"] = True
        if external:
            item["external"] = external[n]
        context_rows.append(item)
    result = {
        "lecture": lecture,
        "cue": cue,
        "file": entry["file"],
        "packet": [row["first"], row["last"]],
        "state": row["status"],
        "locked": bool(row["locked"]),
        "legacy": options["version"] == LEGACY_VERSION,
        "context": context_rows,
        "issues": [i for i in faults if i["id"] == cue],
        "other_issue_ids": sorted({i["id"] for i in faults if i["id"] != cue}),
    }

    def advisories(cues):
        return {
            kind: note for n, kind, note in review.cue_notes(packet["cues"], cues, cfg) if n == cue
        }

    if external:
        result["external_advisories"] = advisories(_external_cues(packet, external))
    if not draft:
        return result
    if "terms" not in draft:
        wrapped = rendered_cues(packet, draft, cfg)
        result.update(
            awaiting_alignment=True,
            rendered=wrapped[pos].text,
            advisories=advisories(wrapped),
            terms=[
                {**m, "senses": packet["terms"][m["term"]]}
                for m in packet["mentions"]
                if m["start"] <= cue <= m["end"]
            ],
        )
        return result
    if key in initial:
        result["initial"] = initial[key]["cues"][pos]["ko"]
    wrapped, links, errors = check(packet, draft, cfg)
    result["rendered"] = wrapped[pos].text
    result["advisories"] = advisories(wrapped)
    result["validation"] = [e for e in errors if e["id"] == cue]
    result["terms"] = [
        {**t, "senses": packet["terms"][t["term"]]}
        for t in links
        if t["start"] <= cue <= t["end"] or t["target"] == cue
    ]
    result["candidates"] = []
    term_ids = {t["id"] for t in result["terms"]}
    for candidate in proposals.get(key, {}).values():
        patch = candidate["patch"]
        change = next((i["ko"] for i in patch["cues"] if i["id"] == cue), None)
        terms = [t for t in patch["terms"] if t["id"] in term_ids or t["target"] == cue]
        initial_issues = [i for i in candidate["initial_issues"] if i["id"] == cue]
        objections = candidate.get("faults", [])
        if change is not None or terms or initial_issues or any(i["id"] == cue for i in objections):
            result["candidates"].append(
                {
                    "attempt": candidate["attempt"],
                    "decision": candidate["decision"],
                    "ko": change,
                    "terms": terms,
                    "initial_issues": initial_issues,
                    "objections": objections,
                }
            )
    if (
        row["status"] in {"needs_review", "validated"}
        and not row["locked"]
        and options["version"] == VERSION
        and options["limits"] == limits(cfg)
    ):
        result["resolution"] = {
            "key": key,
            "checksum": row["checksum"],
            "ids": [cue],
            "reason": "",
            "cues": [],
            "terms": [],
        }
    return result
