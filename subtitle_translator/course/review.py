"""Export self-contained, offline review evidence. No server or remote assets."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from ..quality import (
    _identifier_anchor_reasons,
    _numeric_anchor_reasons,
    numeric_tokens,
    post_wrap_gate,
)
from .catalog import digest, encode
from .requests_log import LEGACY_VERSION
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


def inspection_notes(cues, wrapped, cfg):
    notes = number_notes(cues, wrapped)
    for i, (source, cue) in enumerate(zip(cues, wrapped)):
        nearby = " ".join(t.text for t in wrapped[max(0, i - 1) : i + 2])
        if _numeric_anchor_reasons(source["text"], nearby):
            notes.append(f"#{cue.index} 숫자 표기 차이 · 수량과 단위를 확인하세요.")
        if _identifier_anchor_reasons(source["text"], nearby):
            notes.append(f"#{cue.index} 식별자 표기 차이 · 이름과 수식을 확인하세요.")
        reasons = post_wrap_gate([cue], cfg).repair_reasons
        if reasons:
            notes.append(f"#{cue.index} 표시 시간·줄바꿈 확인 · " + ", ".join(reasons))
    return notes


def boundary_note(left, right):
    a, b = " ".join(left.text.split()), " ".join(right.text.split())
    for n in range(min(len(a), len(b)), 2, -1):
        if a[-n:] == b[:n]:
            return f"경계 반복 후보 #{left.index}–{right.index} · {a} / {b}"


def comparisons(db):
    initial, proposals = {}, {}
    for row in db.execute(
        """SELECT job,action,data FROM revisions JOIN jobs ON job=jobs.key
           WHERE active=1 AND action IN ('draft','candidate') ORDER BY revisions.id"""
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
            for before, after in zip(j["initial"]["cues"], j["draft"]["cues"])
        ),
        "report": str(root / "review.html"),
    }
