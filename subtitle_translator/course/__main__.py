"""Run with python -m subtitle_translator.course --help."""

from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import sys
import threading
from collections import Counter
from pathlib import Path

from . import agy, handoff, inspection
from .audit import audit, verify_release
from .catalog import DEFAULT_TERMS
from .codex import BadReply, Codex, Paused, subscription
from .estimate import estimate
from .requests_log import WorkRequired, is_agent
from .review import report, resolve, review, rollback
from .store import active, atomic_write, backup, index, project, setting
from .usage import lecture_totals, usage
from .workflow import FINISHED, Runner, checked_sources, publish


class Subscriptions(threading.local):
    """Route only explicitly selected models. Never switch providers on error."""

    def __init__(self, reserve):
        self.google = agy.Antigravity(reserve)
        self.openai = Codex(reserve)
        self.last = {}

    def request(self, model, *args, **kwargs):
        provider = self.google if model in agy.MODELS else self.openai
        try:
            return provider.request(model, *args, **kwargs)
        finally:
            self.last = provider.last


class CommandParser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv[1:]:
            print(json.dumps({"error": {"code": "arguments", "message": message}}))
            self.exit(2)
        super().error(message)


def parser():
    ap = CommandParser(
        prog="python -m subtitle_translator",
        description="Manage subtitles with agents and subscription CLIs",
    )
    ap.add_argument("--work", type=Path, default=Path("translation_artifacts/course"))
    ap.add_argument(
        "--json", action="store_true", help="Compact JSON, including failures, on stdout"
    )
    sub = ap.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Index English SRTs offline, reusing unchanged jobs")
    init.add_argument("source", type=Path, help="English SRT file or directory")
    glossary = init.add_mutually_exclusive_group()
    glossary.add_argument("--terms", type=Path, default=DEFAULT_TERMS)
    glossary.add_argument(
        "--no-terms", action="store_true", help="Work without the starter CS231n glossary"
    )
    init.add_argument("--domain", help="Subject and audience context for this project")
    init.add_argument(
        "--model", default="gpt-6-luna", help="Subscription model or agent[:name] for local handoff"
    )
    init.add_argument(
        "--review-model",
        help="Defaults to Terra for Codex, same model for Antigravity, agent:review for agent",
    )
    init.add_argument("--second-review-model", help="Optional independent parallel reviewer")
    init.add_argument("--repair-model", help="Defaults to the draft model")
    init.add_argument(
        "--cross-provider",
        action="store_true",
        help="Allow a second subscription to receive the source and draft for review and repairs",
    )
    for flag in ("--effort", "--review-effort", "--second-review-effort", "--repair-effort"):
        init.add_argument(flag, choices=["low", "medium", "high", "xhigh", "max"], default="low")
    init.add_argument("--pack", type=int, default=20)
    init.add_argument("--repairs", type=int, choices=[0, 1, 2], default=1)
    init.add_argument("--preview", action="store_true")
    init.add_argument(
        "--allow-locked", action="store_true", help="Archive affected approved results"
    )
    run = sub.add_parser("run", help="Translate/resume pending work, with an explicit call budget")
    run.add_argument("--lecture", type=int, action="append")
    run.add_argument("--cue", type=int, help="Run only the packet containing this cue")
    run.add_argument("--jobs", type=int)
    run.add_argument(
        "--draft-only", action="store_true", help="Save first drafts without reviewing"
    )
    run.add_argument("--calls", type=int, default=4)
    run.add_argument(
        "--cache-only", action="store_true", help="Apply stored replies without launching any CLI"
    )
    run.add_argument(
        "--group",
        type=int,
        default=1,
        help="Draft N packets consecutively before the review pass (same-model cache locality)",
    )
    run.add_argument(
        "--reserve", type=int, default=15, help="Stop at this remaining quota percentage"
    )
    discover = sub.add_parser("discover", help="Draft additional term senses for human review")
    discover.add_argument("--count", type=int, default=30)
    discover.add_argument("--reserve", type=int, default=15)
    deep = sub.add_parser(
        "recheck", help="Second opinion using twelve cues of context on each side"
    )
    deep.add_argument("--lecture", type=int, required=True)
    deep.add_argument("--cue", type=int, required=True)
    deep.add_argument("--reserve", type=int, default=15)
    sub.add_parser("quota", help="Inspect quota without generating").add_argument(
        "--provider", choices=["codex", "agy"], default="codex"
    )
    sub.add_parser("status")
    nxt = sub.add_parser(
        "next", help="Read the next task, outstanding reviews, or release readiness offline"
    )
    nxt.add_argument("--lecture", type=int)
    nxt.add_argument("--cue", type=int)
    nxt.add_argument("--draft-only", action="store_true")
    nxt.add_argument("--brief", action="store_true", help="Omit instructions, source and schema")
    submit = sub.add_parser(
        "submit", help="Supply one response to a local agent task without starting any CLI"
    )
    submit.add_argument("task", help="Task identifier from next")
    submit.add_argument("response", type=Path, help="Response JSON file or - for stdin")
    submit.add_argument("--dry-run", action="store_true")
    ingest = sub.add_parser(
        "import-srt", help="Use existing Korean SRTs as unapproved agent drafts"
    )
    ingest.add_argument("path", type=Path)
    ingest.add_argument("--lecture", type=int)
    ingest.add_argument("--dry-run", action="store_true")
    queue = sub.add_parser(
        "queue", help="List a page of issues, edits or repeated boundaries offline"
    )
    queue.add_argument("--kind", choices=inspection.VIEWS)
    queue.add_argument("--lecture", type=int)
    queue.add_argument("--limit", type=int, default=12)
    queue.add_argument("--offset", type=int, default=0)
    inspect = sub.add_parser(
        "inspect", help="Read one cue with both languages and its change history"
    )
    inspect.add_argument("--lecture", type=int, required=True)
    inspect.add_argument("--cue", type=int, required=True)
    inspect.add_argument("--context", type=int, default=2)
    for subcommand in (queue, inspect):
        subcommand.add_argument("--against", type=Path, help="Compare a Korean SRT or directory")
    decide = sub.add_parser(
        "resolve", help="Decide named cues, locking only when all issues are resolved"
    )
    decide.add_argument("changes", type=Path, help="Resolution JSON file or - for stdin")
    decide.add_argument(
        "--dry-run", action="store_true", help="Validate and preview without saving"
    )
    sub.add_parser(
        "usage", help="Observed tokens and time by lecture, role and provider"
    ).add_argument("--lecture", type=int)
    sub.add_parser("audit", help="Measure coverage and terminology quality").add_argument(
        "--reference", type=Path
    )
    sub.add_parser(
        "verify", help="Verify published subtitles against a release manifest"
    ).add_argument("release", type=Path)
    sub.add_parser("estimate").add_argument(
        "--usd-per-point",
        type=float,
        help="Optional user-calibrated API dollars per weekly percentage point",
    )
    sub.add_parser("report", help="Build offline HTML review and JSONL decision log")
    sub.add_parser("review", help="Validate and lock edits exported by the report").add_argument(
        "changes", type=Path
    )
    sub.add_parser("flag", help="Hold a draft for additional review").add_argument(
        "changes", type=Path
    )
    sub.add_parser("backup").add_argument("destination", type=Path)
    history = sub.add_parser("history", help="List revisions, optionally for one lecture or packet")
    history.add_argument("--lecture", type=int)
    history.add_argument("--cue", type=int)
    history.add_argument("--limit", type=int)
    sub.add_parser("rollback").add_argument("revision", type=int)
    sub.add_parser("preview", help="Write review-only SRTs with unresolved issues").add_argument(
        "--lecture", type=int
    )
    sub.add_parser("publish", help="Export only complete verified lectures").add_argument(
        "--lecture", type=int
    )
    return ap


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON field: {key}")
            result[key] = value
        return result

    if str(path) == "-":
        data = (
            sys.stdin.buffer.read().decode("utf-8-sig")
            if hasattr(sys.stdin, "buffer")
            else sys.stdin.read()
        )
    else:
        data = path.read_text(encoding="utf-8-sig")
    return json.loads(data.lstrip("\ufeff"), object_pairs_hook=unique)


def run(db, args):
    if args.calls < 1 or args.group < 1 or (args.jobs is not None and args.jobs < 1):
        raise ValueError("Positive job and call budgets required")
    if not 1 <= args.reserve <= 99:
        raise ValueError("reserve must be between 1 and 99")
    rows = handoff.selection(db, args.lecture, args.cue)
    selected = handoff.runnable(rows, args.draft_only)[: args.jobs]
    checked_sources(db, args.lecture)
    provider = None if args.cache_only else Subscriptions(args.reserve)
    budget = 0 if args.cache_only else args.calls
    runner = Runner(db, provider, budget)
    touched, processed = set(), {}
    waiting, missing = None, 0

    def progress():
        current = active(db)
        complete = FINISHED | {"needs_review"}
        if args.draft_only:
            complete = complete | {"draft"}
        pending = {r["lecture"] for r in current if r["status"] not in complete}
        result = {
            "processed": dict(Counter(processed.values())),
            **lecture_totals(db, touched - pending),
            "calls": budget - runner.budget,
            "project": dict(Counter(r["status"] for r in current)),
        }
        if waiting:
            result["next"] = waiting
        if args.cache_only:
            result["uncached_packets"] = missing
        return result

    def checkpoint(row):
        current = db.execute("SELECT * FROM jobs WHERE key=?", (row["key"],)).fetchone()
        if current["status"] != row["status"]:
            processed[row["key"]] = current["status"]
            touched.add(row["lecture"])
        return handoff.location(current)

    def advance(row, draft_only):
        nonlocal waiting, missing
        try:
            state = runner.run_job(row, draft_only=draft_only)
        except WorkRequired as work:
            where = checkpoint(row)
            if not waiting:
                waiting = {**where, **work.describe(brief=True)}
            missing += 1
            return
        except (Paused, BadReply) as exc:
            interrupted = checkpoint(row)
            exc.progress = {**progress(), "interrupted": interrupted}
            raise
        processed[row["key"]] = state
        touched.add(row["lecture"])
        print(f"Lecture {row['lecture']} #{row['first']}–{row['last']} {state}", file=sys.stderr)

    for start in range(0, len(selected), args.group):
        batch = selected[start : start + args.group]
        if args.group > 1 and not args.draft_only and not args.cache_only:
            for row in batch:
                if row["status"] == "pending" and runner.budget and not waiting:
                    advance(row, True)
        for row in batch:
            if not args.cache_only and (waiting or not runner.budget):
                return progress()
            advance(row, args.draft_only)
    return progress()


def execute(args):
    op, root = args.command, args.work
    if op == "quota":
        if args.provider == "agy":
            return agy.quota(reserve=1)
        return subscription(models=True, reserve=1)
    actor = getpass.getuser()
    if op == "verify":
        return verify_release(args.release)
    with project(
        root,
        create=op == "init",
        readonly=op
        in {
            "status",
            "estimate",
            "usage",
            "report",
            "history",
            "audit",
            "preview",
            "queue",
            "inspect",
            "next",
        }
        or getattr(args, "dry_run", False),
    ) as db:
        if op == "init":
            use_agy = args.model in agy.MODELS
            default_review = (
                "agent:review"
                if is_agent(args.model)
                else (args.model if use_agy else "gpt-6.1-terra")
            )
            reviewer = args.review_model or default_review
            if args.second_review_model == reviewer:
                raise ValueError("Choose two distinct review models")
            options = {
                "model": args.model,
                "review_model": reviewer,
                "repair_model": args.repair_model or args.model,
                "size": args.pack,
                "repairs": args.repairs,
                "cross_provider": args.cross_provider,
            }
            if args.second_review_model:
                options["second_review"] = args.second_review_model
            if args.domain:
                options["domain"] = args.domain
            elif args.no_terms:
                options["domain"] = "General English-language subtitles"
            for role, effort_key in (
                ("model", "effort"),
                ("review_model", "review_effort"),
                ("second_review", "second_review_effort"),
                ("repair_model", "repair_effort"),
            ):
                if role not in options:
                    continue
                model, effort = options[role], getattr(args, effort_key)
                if is_agent(model):
                    continue
                if model not in agy.MODELS and not model.startswith("gpt-"):
                    raise ValueError("Unknown subscription model")
                if (
                    is_agent(args.model) or (model in agy.MODELS) != use_agy
                ) and not args.cross_provider:
                    raise ValueError("Explicit --cross-provider required for another provider")
                if model in agy.MODELS and effort == "max":
                    raise ValueError("Gemini supports up to xhigh")
                options[effort_key] = effort
            impact = index(
                db,
                args.source,
                {} if args.no_terms else read_json(args.terms),
                options,
                actor,
                preview=args.preview,
                allow_locked=args.allow_locked,
            )
            if not args.preview:
                for name in ("candidates", "terms", "manifest"):
                    atomic_write(
                        root / (name + ".json"),
                        json.dumps(setting(db, name), ensure_ascii=False, indent=2).encode(),
                    )
            return impact
        if op == "next":
            return handoff.next_step(
                db,
                root,
                lecture=args.lecture,
                cue=args.cue,
                draft_only=args.draft_only,
                brief=args.brief,
            )
        if op == "submit":
            return handoff.submit(
                db, args.task, read_json(args.response), actor, dry_run=args.dry_run
            )
        if op == "import-srt":
            return handoff.import_srt(
                db, args.path, actor, lecture=args.lecture, dry_run=args.dry_run
            )
        if op == "run":
            return run(db, args)
        if op == "recheck":
            checked_sources(db, [args.lecture])
            for row in active(db, args.lecture):
                if any(c["index"] == args.cue for c in json.loads(row["packet"])["cues"]):
                    return Runner(db, Subscriptions(args.reserve), 1).recheck(row, actor)
            raise ValueError("Unknown lecture or cue")
        if op == "discover":
            if not 1 <= args.count <= 150:
                raise ValueError("Count must be 1–150")
            checked_sources(db)
            proposals = Runner(db, Subscriptions(args.reserve), 2).discover(args.count)
            atomic_write(
                root / "proposals.json",
                json.dumps(proposals, ensure_ascii=False, indent=2).encode(),
            )
            return proposals
        if op == "status":
            rows = active(db)
            return {
                "options": setting(db, "options"),
                "packets": len(rows),
                "states": dict(Counter(r["status"] for r in rows)),
                "cues": sum(m["count"] for m in setting(db, "manifest")),
                "calls": db.execute("SELECT count(*) FROM calls WHERE status!='reused'").fetchone()[
                    0
                ],
                "agent_submissions": db.execute(
                    """SELECT count(*) FROM revisions r JOIN jobs j ON r.job=j.key
                       WHERE j.active=1 AND r.action='submitted'"""
                ).fetchone()[0],
            }
        if op == "audit":
            return audit(db, read_json(args.reference) if args.reference else None)
        if op == "queue":
            return inspection.queue(
                db,
                kind=args.kind,
                lecture=args.lecture,
                against=args.against,
                limit=args.limit,
                offset=args.offset,
            )
        if op == "inspect":
            return inspection.inspect_cue(
                db, args.lecture, args.cue, context=args.context, against=args.against
            )
        if op == "resolve":
            return resolve(db, read_json(args.changes), actor, dry_run=args.dry_run)
        if op == "usage":
            return usage(db, args.lecture)
        if op == "estimate":
            return estimate(db, args.usd_per_point)
        if op == "report":
            return report(db, root)
        if op == "preview":
            return {"preview": str(publish(db, root, args.lecture, preview=True))}
        if op == "publish":
            return {"release": str(publish(db, root, args.lecture))}
        if op == "history":
            if args.limit is not None and args.limit < 1:
                raise ValueError("Choose a positive history limit")
            key = None
            if args.cue is not None:
                key = handoff.selection(
                    db, [args.lecture] if args.lecture is not None else None, args.cue
                )[0]["key"]
            result = []
            for r in db.execute(
                """SELECT r.id,r.time,r.actor,r.action,r.data,j.lecture,j.first,j.last,j.active
                   FROM revisions r LEFT JOIN jobs j ON j.key=r.job
                   WHERE (? IS NULL OR j.lecture=?) AND (? IS NULL OR r.job=?)
                   ORDER BY r.id DESC LIMIT ?""",
                (args.lecture, args.lecture, key, key, args.limit or -1),
            ):
                item = dict(r)
                data = json.loads(item.pop("data"))
                item["can_rollback"] = bool(item.pop("active") and "draft" in data)
                item["reason"] = data.get("reason", "")
                if "resolved" in data:
                    item["resolved"] = data["resolved"]
                if item["action"] == "submitted":
                    item.update(stage=data["stage"], agent=data["agent"])
                result.append(item)
            return result
        if op in {"review", "flag"}:
            review(db, read_json(args.changes), actor, flag=op == "flag")
        if op == "rollback":
            rollback(db, args.revision, actor)
        if op == "backup":
            backup(db, args.destination)
        return {"result": "ok"}


def main():
    args = parser().parse_args()
    if args.json and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        result = execute(args)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (RuntimeError, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        paused = isinstance(exc, Paused)
        if args.json:
            code = "paused" if paused else "invalid_reply" if isinstance(exc, BadReply) else "error"
            data = {"error": {"code": code, "message": str(exc)}}
            if hasattr(exc, "progress"):
                data["progress"] = exc.progress
            print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        else:
            print(f"{'Paused' if paused else 'Error'}: {exc}", file=sys.stderr)
        return 3 if paused else 1


if __name__ == "__main__":
    raise SystemExit(main())
