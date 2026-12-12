"""Export self-contained, offline review evidence. No server or remote assets."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from ..quality import (
    _identifier_anchor_reasons,
    numeric_tokens,
    post_wrap_gate,
)
from . import contract, repair
from .catalog import digest, encode
from .quantities import number_advisory
from .requests_log import LEGACY_VERSION, validate_json
from .store import active, atomic_write, configuration, limits, save, setting, verified
from .workflow import VERSION, check, checked_sources


def review(db, changes, actor, *, flag=False):
    """Reviewers explicitly approve a full corrected draft against the viewed revision."""
    options = setting(db, "options")
    cfg = configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Settings changed. Re-index first.")
    if not isinstance(changes, list) or not changes:
        raise ValueError("Expected a non-empty list of edits")
    pending = []
    seen, lectures = set(), set()
    for item in changes:
        key = item["key"]
        row = db.execute("SELECT * FROM jobs WHERE key=? AND active=1", (key,)).fetchone()
        if (
            not row
            or row["draft"] in (None, "null")
            or key in seen
            or item["checksum"] != row["checksum"]
        ):
            raise ValueError("Stale or duplicate edit. Reopen the latest report.")
        seen.add(key)
        lectures.add(row["lecture"])
        packet = verified(row, options)
        if flag:
            issues = item["issues"]
            ids = {c["index"] for c in packet["cues"]}
            if (
                row["locked"]
                or not isinstance(issues, list)
                or not issues
                or any(
                    not isinstance(i, dict)
                    or type(i.get("id")) is not int
                    or i["id"] not in ids
                    or not isinstance(i.get("reason"), str)
                    or not i["reason"].strip()
                    or i.get("kind", "fix") not in ("fix", "source")
                    for i in issues
                )
            ):
                raise ValueError("Invalid flags or locked review")
            pending.append((key, json.loads(row["draft"]), json.loads(row["faults"]) + issues, ""))
            continue
        draft = item["draft"]
        _, _, errors = check(packet, draft, cfg)
        if errors:
            raise ValueError(f"Resolve before approval: {errors[:3]}")
        reason = item.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("Expected review reason text")
        pending.append((key, draft, [], reason.strip()))
    checked_sources(db, lectures)
    with db:
        db.execute("BEGIN")
        for key, draft, issues, reason in pending:
            save(
                db,
                key,
                "needs_review" if flag else "approved",
                draft,
                issues,
                actor=actor,
                locked=not flag,
                reason=reason,
            )


def resolve(db, changes, actor, *, dry_run=False):
    """Adjudicate named cues only. Validate all packets before committing any of them."""
    options, cfg = setting(db, "options"), configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Read-only edition. Re-index a backup before resolving.")
    if isinstance(changes, dict):
        changes = [changes]
    if not isinstance(changes, list) or not changes:
        raise ValueError("Supply one resolution or a non-empty array")
    pending, seen = [], set()
    for item in changes:
        fields = {"key", "checksum", "ids", "reason"}
        if not isinstance(item, dict) or not fields <= item.keys() <= fields | {"cues", "terms"}:
            raise ValueError("Expected key, checksum, ids, reason and optional cues and terms")
        key = item["key"]
        if not isinstance(key, str) or key in seen:
            raise ValueError("Group decisions for the same packet into one resolution")
        seen.add(key)
        row = db.execute("SELECT * FROM jobs WHERE active=1 AND key=?", (key,)).fetchone()
        if not row or item["checksum"] != row["checksum"]:
            raise ValueError("Stale resolution. Inspect the current cue again.")
        packet = verified(row, options)
        if row["locked"] or row["status"] not in {"validated", "needs_review"}:
            raise ValueError("Resolve a completed, unlocked review")
        reason = item["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Give the reason or supporting evidence for this decision")
        ids = item["ids"]
        draft = json.loads(row["draft"])
        if (
            not isinstance(ids, list)
            or not ids
            or any(type(i) is not int for i in ids)
            or [c["id"] for c in draft["cues"] if c["id"] in ids] != ids
        ):
            raise ValueError("List distinct cue ids from this packet in source order")
        patch = {
            "base": digest(draft),
            "cues": item.get("cues", []),
            "terms": item.get("terms", []),
        }
        validate_json(patch, contract.PATCH)
        plan = {
            "draft": draft,
            "base": patch["base"],
            "editable_cues": ids,
            "editable_terms": [m["id"] for m in packet["mentions"] if m["start"] in ids],
        }
        updated = repair.merge(plan, patch)
        faults = json.loads(row["faults"])
        remaining = [i for i in faults if i["id"] not in ids]
        if draft == updated and remaining == faults:
            raise ValueError("No changed text, terms or open issue on the selected cues")
        # A held term on another cue must not block unrelated work. Never
        # introduce a new error, even if the other cue was already flagged.
        _, _, errors = check(packet, updated, cfg)
        blocked = [e for e in errors if e not in remaining]
        if blocked:
            raise ValueError(f"Resolve validation errors first: {blocked[:3]}")
        decision = {
            "lecture": row["lecture"],
            "ids": ids,
            "closed": len(faults) - len(remaining),
            "remaining_ids": sorted({i["id"] for i in remaining}),
            "state": "needs_review" if remaining else "approved",
            "edits": [
                {"id": a["id"], "before": a["ko"], "after": b["ko"]}
                for a, b in zip(draft["cues"], updated["cues"], strict=True)
                if a != b
            ],
            "term_edits": [
                {"id": a["id"], "before": a, "after": b}
                for a, b in zip(draft["terms"], updated["terms"], strict=True)
                if a != b
            ],
        }
        pending.append((key, updated, remaining, reason.strip(), decision))
    checked_sources(db, {decision["lecture"] for *_, decision in pending})
    if not dry_run:
        with db:
            db.execute("BEGIN")
            for key, draft, remaining, reason, decision in pending:
                save(
                    db,
                    key,
                    decision["state"],
                    draft,
                    remaining,
                    actor=actor,
                    locked=not remaining,
                    reason=reason,
                    resolved=decision["ids"],
                )
    return {"dry_run": dry_run, "decisions": [decision for *_, decision in pending]}


def rollback(db, revision, actor):
    old = db.execute(
        "SELECT * FROM revisions WHERE id=? AND job IS NOT NULL", (revision,)
    ).fetchone()
    if not old:
        raise ValueError("Unknown job revision")
    row = db.execute("SELECT * FROM jobs WHERE active=1 AND key=?", (old["job"],)).fetchone()
    if not row:
        raise ValueError("Inactive revision. Restore matching source and term version first.")
    verified(row, setting(db, "options"))
    data = json.loads(old["data"])
    if "draft" not in data:
        raise ValueError("Select a saved job state, not a proposal or context snapshot")
    save(
        db,
        row["key"],
        old["action"],
        data["draft"],
        data["faults"],
        actor=actor,
        locked=data["locked"],
        reason=f"Rollback to revision {revision}",
    )


def number_notes(cues, wrapped):
    # "32 filters and 32 channels" may be translated as "필터와 채널 각각 32개".
    # Show the change to a reader without turning it into a publication veto.
    source = Counter(n for c in cues for n in numeric_tokens(c["text"]))
    target = Counter(n for c in wrapped for n in numeric_tokens(c.text))
    return [
        f"숫자 {n} 표기가 {count}회에서 {target[n]}회로 줄었습니다. 수량이 모두 전달되는지 확인하세요."
        for n, count in source.items()
        if 0 < target[n] < count
    ]


def cue_notes(cues, wrapped, cfg):
    """Advisories for a reader. These never change a cue or block publication."""
    for i, (source, cue) in enumerate(zip(cues, wrapped, strict=True)):
        nearby = " ".join(t.text for t in wrapped[max(0, i - 1) : i + 2])
        if note := number_advisory(source["text"], nearby):
            yield cue.index, "number", note
        if _identifier_anchor_reasons(source["text"], nearby):
            yield cue.index, "identifier", "식별자 표기 차이 · 이름과 수식을 확인하세요."
        reasons = post_wrap_gate([cue], cfg).repair_reasons
        if reasons:
            yield cue.index, "layout", "표시 시간·줄바꿈 확인 · " + ", ".join(reasons)


def inspection_notes(cues, wrapped, cfg):
    return number_notes(cues, wrapped) + [
        f"#{n} {note}" for n, _, note in cue_notes(cues, wrapped, cfg)
    ]


def overlap(left, right):
    a, b = " ".join(left.split()), " ".join(right.split())
    for n in range(min(len(a), len(b)), 2, -1):
        if a[-n:] == b[:n]:
            return b[:n]


def boundary_note(left, right):
    if overlap(left.text, right.text):
        a, b = " ".join(left.text.split()), " ".join(right.text.split())
        return f"경계 반복 후보 #{left.index}–{right.index} · {a} / {b}"


def comparisons(db, lecture=None, key=None):
    initial, proposals = {}, {}
    for row in db.execute(
        """SELECT job,action,data FROM revisions JOIN jobs ON job=jobs.key
           WHERE active=1 AND action IN ('draft','candidate')
             AND (? IS NULL OR jobs.lecture=?) AND (? IS NULL OR job=?)
           ORDER BY revisions.id""",
        (lecture, lecture, key, key),
    ):
        key = row["job"]
        data = json.loads(row["data"])
        if row["action"] == "draft":
            initial.setdefault(key, data["draft"])
        else:
            proposals.setdefault(key, {})[data["attempt"]] = data
    return initial, proposals


def report(db, out):
    options = setting(db, "options")
    cfg = configuration()
    if options["version"] not in (VERSION, LEGACY_VERSION) or options["limits"] != limits(cfg):
        raise ValueError("Re-index before inspecting a different rendering version")
    jobs, usage, groups = [], [], Counter()
    initial, proposals = comparisons(db)
    previous = None
    boundaries = 0
    rows = active(db)
    glossary = setting(db, "terms")
    version = digest(glossary)
    total = 0
    for row in rows:
        p = verified(row, options)
        total += len(p["mentions"])
        if not row["draft"] or row["draft"] == "null":
            previous = None
            continue
        draft = json.loads(row["draft"])
        wrapped, links, _ = check(p, draft, cfg)
        pos = {c.index: i for i, c in enumerate(wrapped)}
        faults = json.loads(row["faults"])
        notes = inspection_notes(p["cues"], wrapped, cfg)
        if previous and jobs[-1]["lecture"] == row["lecture"]:
            repeat = boundary_note(previous, wrapped[0])
            if repeat:
                notes.append(repeat)
                jobs[-1]["notes"].append(repeat)
                boundaries += 1
        previous = wrapped[-1]
        original = initial.get(row["key"], draft)
        jobs.append(
            {
                "key": row["key"],
                "checksum": row["checksum"],
                "draft": draft,
                "state": row["status"],
                "lecture": row["lecture"],
                "cues": p["cues"],
                "issues": faults,
                "notes": notes,
                "initial": original if original != draft else None,
                "proposals": list(proposals.get(row["key"], {}).values()),
                "links": links,
                "rendered": [c.text for c in wrapped],
            }
        )
        for link in links:
            src = p["cues"][pos[link["start"]]]
            tgt = wrapped[pos[link["target"]]] if link["target"] in pos else None
            actual = tgt.text[slice(*link["span"])] if tgt and link["span"] else None
            sources = [c["text"] for c in p["cues"][pos[link["start"]] : pos[link["end"]] + 1]]
            usage.append(
                {
                    "job": row["key"],
                    "checksum": row["checksum"],
                    "lecture": row["lecture"],
                    "time": src["start"],
                    "source": " ".join(sources),
                    "source_hash": digest(sources),
                    "glossary_hash": version,
                    "candidates": list(p["terms"][link["term"]]),
                    "moved": link["target"] != link["start"],
                    **link,
                    "target_text": tgt.text if tgt else None,
                    "actual": actual,
                    "state": row["status"],
                    "locked": bool(row["locked"]),
                }
            )
            groups[link["concept"], " ".join(actual.split()) if actual else None] += 1
    payload = {
        "jobs": jobs,
        "legacy": options["version"] == LEGACY_VERSION,
        "boundaries": boundaries,
        "options": options,
        "packets": len(rows),
        "total": total,
        "version": version,
        "terms": glossary,
        "counts": [[*k, v] for k, v in groups.items()],
    }
    template = Path(__file__).with_name("review.html").read_text(encoding="utf-8")
    page = template.replace("/*DATA*/", encode(payload).replace("<", "\\u003c"))
    root = Path(out)
    atomic_write(root / "review.html", page.encode())
    atomic_write(root / "decisions.jsonl", "".join(encode(t) + "\n" for t in usage).encode())
    return {
        "jobs": len(jobs),
        "decisions": len(usage),
        "boundaries": boundaries,
        "changed_cues": sum(
            before != after
            for j in jobs
            if j["initial"]
            for before, after in zip(j["initial"]["cues"], j["draft"]["cues"], strict=True)
        ),
        "report": str(root / "review.html"),
    }
