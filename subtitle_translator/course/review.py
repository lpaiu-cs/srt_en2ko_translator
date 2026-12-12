"""Export self-contained, offline review evidence. No server or remote assets."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from ..quality import numeric_tokens
from .catalog import digest, encode
from .store import active, atomic_write, configuration, limits, save, setting, verified
from .workflow import VERSION, check


def review(db, changes, actor, *, flag=False):
    """Reviewers explicitly approve a full corrected draft against the viewed revision."""
    options = setting(db, "options")
    cfg = configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Settings changed. Re-index first.")
    if not isinstance(changes, list) or not changes:
        raise ValueError("Expected a non-empty list of edits")
    pending = []
    seen = set()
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
        packet = verified(row, options)
        if flag:
            issues = item["issues"]
            ids = {c["index"] for c in packet["cues"]}
            if (
                row["locked"]
                or not isinstance(issues, list)
                or not issues
                or any(
                    type(i["id"]) is not int or i["id"] not in ids or not i["reason"].strip()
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
        pending.append((key, draft, [], item.get("reason", "").strip()))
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


def rollback(db, revision, actor):
    old = db.execute("SELECT * FROM revisions WHERE id=? AND job IS NOT NULL", (revision,)).fetchone()
    if not old:
        raise ValueError("Unknown job revision")
    row = db.execute("SELECT * FROM jobs WHERE active=1 AND key=?", (old["job"],)).fetchone()
    if not row:
        raise ValueError("Inactive revision. Restore matching source and term version first.")
    verified(row, setting(db, "options"))
    data = json.loads(old["data"])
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


def report(db, out):
    options = setting(db, "options")
    cfg = configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Re-index before inspecting a different rendering version")
    jobs, usage, groups = [], [], Counter()
    rows = active(db)
    glossary = setting(db, "terms")
    version = digest(glossary)
    total = 0
    for row in rows:
        p = verified(row, options)
        total += len(p["mentions"])
        if not row["draft"] or row["draft"] == "null":
            continue
        draft = json.loads(row["draft"])
        wrapped, links, _ = check(p, draft, cfg)
        pos = {c.index: i for i, c in enumerate(wrapped)}
        faults = json.loads(row["faults"])
        jobs.append(
            {
                "key": row["key"],
                "checksum": row["checksum"],
                "draft": draft,
                "state": row["status"],
                "lecture": row["lecture"],
                "cues": p["cues"],
                "issues": faults,
                "notes": number_notes(p["cues"], wrapped),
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
    return {"jobs": len(jobs), "decisions": len(usage), "report": str(root / "review.html")}
