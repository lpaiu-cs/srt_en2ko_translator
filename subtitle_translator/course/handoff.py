"""Expose exactly the next missing request in the subscription workflow.

The local agent supplies its own replies. Only 'run' may launch providers.
"""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from pathlib import Path

from .audit import verify_release
from .catalog import aligned_subtitles, digest
from .codex import BadReply
from .requests_log import WorkRequired, is_agent, submission, validate_json
from .store import active, configuration, imported_cues, limits, log, setting, verified
from .usage import lecture_totals
from .workflow import FINISHED, VERSION, Runner, check, checked_sources, prepare_release


def selection(db, lectures=None, cue=None):
    if cue is not None and len(lectures or []) != 1:
        raise ValueError("--cue requires exactly one --lecture")
    rows = active(db, lectures[0] if lectures and len(lectures) == 1 else None)
    selected = [
        r
        for r in rows
        if (not lectures or r["lecture"] in lectures)
        and (cue is None or any(c["index"] == cue for c in json.loads(r["packet"])["cues"]))
    ]
    if not selected or set(lectures or []) - {r["lecture"] for r in selected}:
        raise ValueError("Unknown lecture or cue")
    return selected


def runnable(rows, draft_only):
    return sorted(
        (
            r
            for r in rows
            if r["status"] not in FINISHED | {"needs_review"}
            and (not draft_only or r["draft"] in (None, "null"))
        ),
        key=lambda r: r["status"] == "pending",
    )


def location(row):
    return {
        "lecture": row["lecture"],
        "cue": row["first"],
        "last": row["last"],
        "state": row["status"],
    }


def _published(db, work, lecture):
    """A course release also satisfies requests for one of its lectures."""
    releases, _, version = prepare_release(db, lecture)
    roots = [Path(work).resolve() / "releases" / version[:16]]
    for n, keys, _, data in releases:
        record = db.execute(
            "SELECT path FROM releases WHERE lecture=? AND hash=?", (n, digest([keys, data.hex()]))
        ).fetchone()
        if record is None:
            return None
        if lecture is not None:
            roots.append(Path(record["path"]).parent)
    for root in dict.fromkeys(roots):
        try:
            check = verify_release(root)
            if lecture is None and (
                check["revision"] != version or check["verified"] != len(releases)
            ):
                continue
            if all((root / name).read_bytes() == data for _, _, name, data in releases):
                return str(root)
        except (OSError, ValueError):
            continue
    return None


def next_step(db, work, *, lecture=None, cue=None, draft_only=False, brief=False):
    """Replay cached results without saving a checkpoint or reserving a task."""
    options = setting(db, "options")
    if options["version"] != VERSION or options["limits"] != limits(configuration()):
        return {
            "action": "reindex",
            "reason": "Settings changed. Back up before re-indexing.",
            "read_only": ["queue", "inspect", "usage"],
        }
    lectures = [lecture] if lecture is not None else None
    rows = selection(db, lectures, cue)
    todo = runnable(rows, draft_only)
    if todo:
        row = todo[0]
        checked_sources(db, [row["lecture"]])
        runner = Runner(db, None, 0, readonly=True)
        try:
            state = runner.run_job(row, draft_only=draft_only)
        except WorkRequired as waiting:
            return {**location(row), **waiting.describe(brief=brief)}
        return {**location(row), "action": "cache", "result": state}
    if draft_only and runnable(rows, False):
        checked_sources(db, lectures)
        return {"action": "review", "drafts_remaining": 0}
    for row in rows:
        verified(row, options)
        if row["status"] == "needs_review":
            checked_sources(db, [row["lecture"]])
            faults = json.loads(row["faults"])
            return {
                **location(row),
                "action": "inspect",
                "cue": faults[0]["id"] if faults else row["first"],
            }
    if cue is not None:
        checked_sources(db, lectures)
        return {**location(rows[0]), "action": "done"}
    release = _published(db, work, lecture)
    if release:
        return {"action": "done", "release": release}
    return {"action": "publish", "lecture": lecture}


def submit(db, ticket, response, actor, *, dry_run=False):
    """An idempotent, source-checked delivery. No replies can impersonate a paid CLI call."""
    if not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", ticket):
        raise ValueError("Expected the task identifier from next")
    key, fingerprint = ticket.split(".")
    row = db.execute("SELECT * FROM jobs WHERE active=1 AND key=?", (key,)).fetchone()
    if not row:
        raise ValueError("Inactive task. Run next again.")
    checked_sources(db, [row["lecture"]])
    probe = Runner(db, None, 0, readonly=True)
    verified(row, probe.options)
    previous = submission(db, key, fingerprint)
    if previous is not None:
        if digest(previous) != digest(response):
            raise ValueError("A different response already exists for this task")
        return {**location(row), "duplicate": True, "dry_run": dry_run}
    try:
        probe.run_job(row)
    except WorkRequired as request:
        task = request
    else:
        raise ValueError("Task no longer open. Run next again.")
    model = next(
        (m for m, (fp, _) in task.pending.items() if is_agent(m) and fp == fingerprint), None
    )
    if model is None:
        raise ValueError("Stale or unassigned task. Run next again.")
    validate_json(response, task.schema)
    candidate = task.validate(response)
    result = {**location(row), "stage": task.stage, "agent": model, "dry_run": dry_run}
    for pos, item in enumerate(response.get("cues", [])):
        if not item["ko"].strip():
            raise BadReply(f"$.cues[{pos}].ko: empty translation for cue {item['id']}")
    if task.stage == "translate":
        candidate = response
    elif task.stage == "align":
        candidate = {"cues": task.data["translation"], **response}
    if candidate is not None:
        result["validation"] = check(json.loads(row["packet"]), candidate, probe.cfg)[2]
    with nullcontext() if dry_run else db:
        if dry_run:
            runner = probe
            runner.requests.preview[fingerprint] = response
        else:
            db.execute("BEGIN")
            log(
                db,
                "submitted",
                actor,
                {
                    "stage": task.stage,
                    "agent": model,
                    "fingerprint": fingerprint,
                    "response": response,
                    "checksum": digest([key, fingerprint, response]),
                },
                key,
            )
            runner = Runner(db, None, 0)
        try:
            # Do not freeze the adjacent Korean context until review starts.
            result["state"] = runner.run_job(row, draft_only=task.stage in {"translate", "align"})
        except WorkRequired as following:
            result["next"] = following.describe(brief=True)
            if not dry_run:
                result["state"] = db.execute(
                    "SELECT status FROM jobs WHERE key=?", (key,)
                ).fetchone()[0]
    if not dry_run and "next" not in result:
        lecture = row["lecture"]
        if not runnable(active(db, lecture), draft_only=result["state"] == "draft"):
            result.update(lecture_totals(db, [lecture]))
    return result


def import_srt(db, path, actor, *, lecture=None, dry_run=False):
    """Accept a time-aligned draft. Never replace work or confer approval."""
    runner = Runner(db, None, 0, readonly=dry_run)
    if not is_agent(runner.options["model"]):
        raise ValueError("Import into a project initialized with --model agent")
    sources = checked_sources(db, [lecture] if lecture is not None else None)
    if len(sources) > 1 and not path.is_dir():
        raise ValueError("Select one lecture or import a directory")
    pending, existing = [], 0
    for entry in setting(db, "manifest"):
        n = entry["lecture"]
        if n not in sources:
            continue
        src, original = sources[n]
        if path.resolve() == src.resolve():
            raise ValueError("Select the Korean draft, not the source")
        translation = aligned_subtitles(path, entry, [vars(c) for c in original])
        for row in active(db, n):
            packet = verified(row, runner.options)
            key = row["key"]
            cues = [{"id": c["index"], "ko": translation[c["index"]]} for c in packet["cues"]]
            previous = imported_cues(db, key)
            if previous == cues:
                existing += 1
                continue
            if previous is not None or row["status"] != "pending" or row["locked"]:
                raise ValueError(
                    f"Cannot replace work at lecture {n} #{row['first']}. Use queue --against."
                )
            pending.append((row, cues, bool(packet["mentions"])))
    if not dry_run:
        with db:
            db.execute("BEGIN")
            for row, cues, align in pending:
                key = row["key"]
                log(db, "imported", actor, {"cues": cues, "checksum": digest([key, cues])}, key)
                if not align:
                    runner.run_job(row, draft_only=True)
    return {
        "dry_run": dry_run,
        "lectures": len(sources),
        "packets": len(pending),
        "cues": sum(len(cues) for _, cues, _ in pending),
        "need_alignment": sum(align for _, _, align in pending),
        "existing": existing,
    }
