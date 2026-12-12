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

from . import agy
from .audit import audit, verify_release
from .catalog import DEFAULT_TERMS
from .codex import BadReply, Codex, Paused, subscription
from .estimate import estimate
from .review import report, review, rollback
from .store import active, atomic_write, backup, index, project, setting
from .usage import usage
from .workflow import FINISHED, Runner, publish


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


def parser():
    ap = argparse.ArgumentParser(
        prog="python -m subtitle_translator", description="Manage subtitles with subscription CLIs"
    )
    ap.add_argument("--work", type=Path, default=Path("translation_artifacts/course"))
    sub = ap.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Index English SRTs offline, reusing unchanged jobs")
    init.add_argument("source", type=Path, help="English SRT file or directory")
    init.add_argument("--terms", type=Path, default=DEFAULT_TERMS)
    init.add_argument("--domain", help="Subject and audience context for this project")
    init.add_argument("--model", default="gpt-6-luna")
    init.add_argument(
        "--review-model", help="Defaults to Terra for Codex, same model for Antigravity"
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
    sub.add_parser("history")
    sub.add_parser("rollback").add_argument("revision", type=int)
    sub.add_parser("preview", help="Write review-only SRTs with unresolved issues").add_argument(
        "--lecture", type=int
    )
    sub.add_parser("publish", help="Export only complete verified lectures").add_argument(
        "--lecture", type=int
    )
    return ap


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
        readonly=op in {"status", "estimate", "usage", "report", "history", "audit", "preview"},
    ) as db:
        if op == "init":
            use_agy = args.model in agy.MODELS
            reviewer = args.review_model or (args.model if use_agy else "gpt-6.1-terra")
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
            for role, effort_key in (
                ("model", "effort"),
                ("review_model", "review_effort"),
                ("second_review", "second_review_effort"),
                ("repair_model", "repair_effort"),
            ):
                if role not in options:
                    continue
                model, effort = options[role], getattr(args, effort_key)
                if model not in agy.MODELS and not model.startswith("gpt-"):
                    raise ValueError("Unknown subscription model")
                if (model in agy.MODELS) != use_agy and not args.cross_provider:
                    raise ValueError("Explicit --cross-provider required for another provider")
                if model in agy.MODELS and effort == "max":
                    raise ValueError("Gemini supports up to xhigh")
                options[effort_key] = effort
            impact = index(
                db,
                args.source,
                json.loads(args.terms.read_text(encoding="utf-8")),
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
        if op == "run":
            if args.cue is not None and len(args.lecture or []) != 1:
                raise ValueError("--cue requires exactly one --lecture")
            if args.calls < 1 or args.group < 1 or (args.jobs is not None and args.jobs < 1):
                raise ValueError("Positive job and call budgets required")
            runner = Runner(db, Subscriptions(args.reserve), args.calls)
            done, touched = Counter(), set()
            selected = [
                r
                for r in active(db)
                if (not args.lecture or r["lecture"] in args.lecture)
                and (
                    args.cue is None
                    or any(c["index"] == args.cue for c in json.loads(r["packet"])["cues"])
                )
            ]
            if not selected or set(args.lecture or []) - {r["lecture"] for r in selected}:
                raise ValueError("Unknown lecture or cue")
            selected = [r for r in selected if r["status"] not in FINISHED | {"needs_review"}]
            if args.draft_only:
                selected = [r for r in selected if r["draft"] in (None, "null")]
            selected = sorted(selected, key=lambda r: r["status"] == "pending")[: args.jobs]
            for start in range(0, len(selected), args.group):
                batch = selected[start : start + args.group]
                if runner.budget <= 0:
                    break
                if args.group > 1 and not args.draft_only:
                    for row in batch:
                        if row["status"] == "pending" and runner.budget > 0:
                            runner.run_job(row, draft_only=True)
                for row in batch:
                    if runner.budget <= 0:
                        break
                    state = runner.run_job(row, draft_only=args.draft_only)
                    done[state] += 1
                    touched.add(row["lecture"])
                    print(
                        f"Lecture {row['lecture']} #{row['first']}–{row['last']} {state}",
                        file=sys.stderr,
                    )
            rows = active(db)
            complete = FINISHED | {"needs_review"}
            if args.draft_only:
                complete = complete | {"draft"}
            pending = {r["lecture"] for r in rows if r["status"] not in complete}
            return {
                "processed": dict(done),
                "lecture_usage": {n: usage(db, n)["providers"] for n in sorted(touched - pending)},
                "calls": args.calls - runner.budget,
                "project": dict(Counter(r["status"] for r in rows)),
            }
        if op == "recheck":
            for row in active(db, args.lecture):
                if any(c["index"] == args.cue for c in json.loads(row["packet"])["cues"]):
                    return Runner(db, Subscriptions(args.reserve), 1).recheck(row, actor)
            raise ValueError("Unknown lecture or cue")
        if op == "discover":
            if not 1 <= args.count <= 150:
                raise ValueError("Count must be 1–150")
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
            }
        if op == "audit":
            return audit(
                db,
                json.loads(args.reference.read_text(encoding="utf-8")) if args.reference else None,
            )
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
            result = []
            for (
                r
            ) in db.execute("""SELECT r.id,r.time,r.actor,r.action,r.data,j.lecture,j.first,j.last
                    FROM revisions r LEFT JOIN jobs j ON j.key=r.job ORDER BY r.id DESC"""):
                item = dict(r)
                item["reason"] = json.loads(item.pop("data")).get("reason", "")
                result.append(item)
            return result
        if op in {"review", "flag"}:
            review(
                db, json.loads(args.changes.read_text(encoding="utf-8")), actor, flag=op == "flag"
            )
        if op == "rollback":
            rollback(db, args.revision, actor)
        if op == "backup":
            backup(db, args.destination)
        return {"result": "ok"}


def main():
    args = parser().parse_args()
    try:
        print(json.dumps(execute(args), ensure_ascii=False, indent=2))
        return 0
    except Paused as exc:
        print(f"Paused: {exc}", file=sys.stderr)
        return 3
    except (BadReply, RuntimeError, ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
