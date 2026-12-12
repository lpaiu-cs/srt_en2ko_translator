"""Translate, verify, independently review, then publish complete lectures."""

from __future__ import annotations

import json
import re
import tempfile
from contextlib import nullcontext
from itertools import zip_longest
from pathlib import Path

from ..models import Cue
from ..render import wrap_cue
from ..splitting import ts_to_ms
from ..srt_io import read_srt, write_srt
from ..text import normalize_text
from . import agy, contract, repair
from .catalog import digest, encode, source_files
from .codex import BadReply, Paused
from .requests_log import Requests, is_agent, validate_json
from .store import (
    active,
    atomic_write,
    configuration,
    imported_cues,
    limits,
    log,
    save,
    setting,
    verified,
)

VERSION = digest(
    [
        3,
        contract.TRANSLATE,
        contract.REVIEW,
        contract.PATCH,
        contract.DISCOVER,
        [
            contract.request_text(stage, {})
            for stage in ("translate", "review", "repair", "rereview", "recheck", "discover")
        ],
    ]
)
FINISHED = {"validated", "approved"}


def _check_order(field, label, expected, actual):
    for i, (want, got) in enumerate(zip_longest(expected, actual)):
        if want != got:
            raise BadReply(
                f"$.{field}[{i}]: {label} must match in order, expected "
                f"{want if want is not None else '<end>'}, got {got if got is not None else '<end>'}"
            )


def structure(packet, draft):
    validate_json(draft, contract.TRANSLATE)
    _check_order(
        "cues", "cue ids", (c["index"] for c in packet["cues"]), (r["id"] for r in draft["cues"])
    )
    _check_order(
        "terms",
        "occurrence ids",
        (m["id"] for m in packet["mentions"]),
        (r["id"] for r in draft["terms"]),
    )


def model_input(packet, cfg):
    info = {k: packet[k] for k in ("title", "before", "after", "terms", "mentions")}
    info["limits"] = limits(cfg)
    info["cues"] = [
        {
            "id": c["index"],
            "en": normalize_text(c["text"]),
            "ms": ts_to_ms(c["end"]) - ts_to_ms(c["start"]),
        }
        for c in packet["cues"]
    ]
    return info


def rendered_cues(packet, draft, cfg):
    return [
        wrap_cue(Cue(**c), t["ko"], cfg, None)
        for c, t in zip(packet["cues"], draft["cues"], strict=True)
    ]


def check(packet, draft, cfg):
    structure(packet, draft)
    cues = [Cue(**c) for c in packet["cues"]]
    wrapped = rendered_cues(packet, draft, cfg)
    pos = {c.index: i for i, c in enumerate(cues)}
    issues, links = [], []

    def flag(i, reason):
        kind = "source" if reason.startswith("unknown_sense ") else "fix"
        issues.append({"id": i, "reason": reason, "kind": kind})

    for c, t in zip(cues, wrapped, strict=True):
        if not t.text.strip():
            flag(c.index, "empty")
        elif normalize_text(t.text).casefold() == normalize_text(c.text).casefold() and re.search(
            r"[a-zA-Z]{2,}\s+[a-zA-Z]{2,}", t.text
        ):
            flag(c.index, "untranslated")

    source = normalize_text(
        " ".join(packet["before"] + [c.text for c in cues] + packet["after"])
    ).casefold()
    aligned = []
    for m, choice in zip(packet["mentions"], draft["terms"], strict=True):
        idx, target, sense = m["start"], choice["target"], choice["sense"]
        rule = packet["terms"][m["term"]].get(sense)
        form = normalize_text(choice["form"])
        link = {**m, **choice, "concept": m["term"] + "." + sense, "span": None}
        links.append(link)
        if rule is None:
            flag(idx, "unknown_sense " + m["id"])
        elif form not in rule["targets"]:
            flag(idx, "glossary_violation " + m["id"])
        quote = normalize_text(choice["evidence"]).casefold()
        if not quote or quote not in source:
            flag(idx, "ungrounded_evidence " + m["id"])
        if target not in pos or not pos[idx] - 1 <= pos[target] <= pos[m["end"]] + 1:
            flag(idx, "invalid_alignment " + m["id"])
            continue
        aligned.append((form, link))
    # Reserve longer terms first (편향 보정 before 편향). Keep the returned
    # links in source order even when Korean word order differs.
    used = set()
    for form, link in sorted(aligned, key=lambda pair: len(pair[0]), reverse=True):
        target = link["target"]
        text = wrapped[pos[target]].text
        pattern = r"\s+".join(re.escape(word) for word in form.split())
        if re.fullmatch(r"[A-Za-z0-9]+", form):
            pattern = r"(?<![a-zA-Z0-9])" + pattern + r"(?![a-zA-Z0-9])"
        for match in re.finditer(pattern, text) if form else ():
            chars = {(target, j) for j in range(*match.span())}
            if used.isdisjoint(chars):
                used.update(chars)
                link["span"] = list(match.span())
                break
        if link["span"] is None:
            flag(link["start"], "missing_or_reused_form " + link["id"])
    return wrapped, links, issues


def validate_review(reply, data):
    ids = [c["id"] for c in data["cues"]]
    _check_order("checked", "reviewed cue ids", ids, reply["checked"])
    for pos, issue in enumerate(reply["issues"]):
        if issue["id"] not in ids:
            raise BadReply(f"$.issues[{pos}].id: cue {issue['id']} outside this packet")
        if not issue["reason"].strip():
            raise BadReply(f"$.issues[{pos}].reason: give a reason for cue {issue['id']}")


class Runner:
    def __init__(self, db, provider, budget, *, readonly=False):
        self.db, self.readonly = db, readonly
        self.options = setting(db, "options")
        self.cfg = configuration()
        if self.options["version"] != VERSION or self.options["limits"] != limits(self.cfg):
            raise ValueError("Settings changed. Re-index before resuming.")

        primary = self.options["model"]
        for role in ("review_model", "second_review", "repair_model"):
            if (
                role in self.options
                and not is_agent(self.options[role])
                and (
                    is_agent(primary)
                    or (self.options[role] in agy.MODELS) != (primary in agy.MODELS)
                )
                and not self.options.get("cross_provider")
            ):
                raise ValueError("Explicit --cross-provider required for another provider")
        self.requests = Requests(db, provider, self.options, budget, readonly=readonly)

    @property
    def budget(self):
        return self.requests.budget

    def _record(self, key, action, data):
        if self.readonly:
            return
        if action == "candidate":
            last = self.db.execute(
                "SELECT data FROM revisions WHERE job=? AND action=? ORDER BY id DESC LIMIT 1",
                (key, action),
            ).fetchone()
            if last and last["data"] == encode(data):
                return
        with nullcontext() if self.db.in_transaction else self.db:
            log(self.db, action, "translator", data, key)

    def _neighbors(self, row):
        # Freeze the available first drafts on first review, including any
        # missing side. Resuming a partial review must reproduce its prompt.
        key = row["key"]
        saved = self.db.execute(
            "SELECT data FROM revisions WHERE job=? AND action='context' ORDER BY id LIMIT 1",
            (key,),
        ).fetchone()
        if saved:
            return json.loads(saved["data"]), None
        context = {}
        for side, op, order in (("before", "<", "DESC"), ("after", ">", "ASC")):
            peer = self.db.execute(
                f"""SELECT key FROM jobs WHERE active=1 AND lecture=? AND first {op} ?
                    ORDER BY first {order} LIMIT 1""",
                (row["lecture"], row["first"]),
            ).fetchone()
            if not peer:
                continue
            first = self.db.execute(
                "SELECT data FROM revisions WHERE job=? AND action='draft' ORDER BY id LIMIT 1",
                (peer["key"],),
            ).fetchone()
            if first:
                cues = json.loads(first["data"])["draft"]["cues"]
                context[side + "_ko"] = cues[-3:] if side == "before" else cues[:3]
        # SQLite sorts object keys. Keep the first request identical to replay.
        context = json.loads(encode(context))
        return context, lambda: self._record(key, "context", context)

    def _opinions(self, key, stage, data, draft, *, on_use=None):
        models = [self.options["review_model"]]
        if self.options.get("second_review"):
            models.append(self.options["second_review"])
        replies = self.requests.batch(
            key,
            stage,
            models,
            {**data, "draft": draft},
            contract.REVIEW,
            lambda r: validate_review(r, data),
            on_use=on_use,
        )
        return [
            {**issue, "model": model}
            for model, reply in zip(models, replies, strict=True)
            for issue in reply["issues"]
        ]

    def _repair(self, key, packet, data, draft, issues):
        if not self.options["repairs"]:
            return draft, issues
        plan = repair.plan(packet, draft, issues)
        if not plan:
            return draft, issues
        held = [i for i in issues if i.get("kind") == "source"]
        held_ids = {i["id"] for i in held}
        unresolved = [i for i in issues if i["id"] in held_ids]
        feedback = []
        for attempt in range(self.options["repairs"]):
            patch = self.requests.one(
                key,
                "repair",
                self.options.get("repair_model", self.options["model"]),
                {**data, **plan, "feedback": feedback},
                contract.PATCH,
                lambda p: repair.merge(plan, p),
            )
            candidate = repair.merge(plan, patch)
            record = {
                "source": digest(packet),
                "patch": patch,
                "initial_issues": issues,
                "attempt": attempt + 1,
                "candidate_hash": digest(candidate),
            }
            if candidate == draft:
                self._record(key, "candidate", {**record, "decision": "abstained"})
                break
            _, _, faults = check(packet, candidate, self.cfg)
            # A protected cue may keep its original validation errors, never new ones.
            faults = [i for i in faults if i not in unresolved]
            hard_failure = bool(faults)
            if not faults:
                self._record(key, "candidate", {**record, "decision": "pending"})
                faults = self._opinions(key, "rereview", data, candidate)
            # An existing source hold cannot be cleared by a model. It need not
            # veto an independent fix on another cue, but it still blocks release.
            feedback = (
                faults
                if hard_failure
                else [i for i in faults if i["id"] not in held_ids or i["kind"] != "source"]
            )
            decision = "rejected" if feedback else "accepted"
            self._record(key, "candidate", {**record, "decision": decision, "faults": faults})
            if not feedback:
                return candidate, unresolved
            sources = [i for i in feedback if i["kind"] == "source"]
            if sources:
                # Reviewer doubts concern the English source. Invalid patch terms do not.
                return draft, issues if hard_failure else issues + sources
        return draft, issues

    def run_job(self, row, *, draft_only=False):
        row = self.db.execute(
            "SELECT * FROM jobs WHERE active=1 AND key=?", (row["key"],)
        ).fetchone()
        if not row:
            raise ValueError("Job no longer current")
        packet, key = verified(row, self.options), row["key"]
        if row["locked"] or row["status"] in FINISHED | {"needs_review"}:
            return row["status"]
        if draft_only and row["draft"] not in (None, "null"):
            return row["status"]
        data = model_input(packet, self.cfg)
        draft, issues = None, []
        try:
            draft = self._draft(key, packet, data)
            _, _, issues = check(packet, draft, self.cfg)
            if not self.readonly and row["draft"] in (None, "null"):
                save(self.db, key, "draft", draft, issues)
            if draft_only:
                return "draft"
            context, freeze = self._neighbors(row)
            data.update(context)
            if not any(i["reason"] == "empty" for i in issues):
                issues.extend(self._opinions(key, "review", data, draft, on_use=freeze))
            if issues:
                draft, issues = self._repair(key, packet, data, draft, issues)
            state = "needs_review" if issues else "validated"
        except (Paused, BadReply, KeyboardInterrupt) as exc:
            if self.readonly:
                raise
            state = "failed" if isinstance(exc, BadReply) else "paused"
            save(
                self.db,
                key,
                state,
                draft,
                issues + [{"id": data["cues"][0]["id"], "reason": str(exc) or "Interrupted"}],
            )
            raise
        if not self.readonly:
            save(self.db, key, state, draft, issues)
        return state

    def _draft(self, key, packet, data):
        model = self.options["model"]
        imported = imported_cues(self.db, key) if is_agent(model) else None
        if imported is None:
            return self.requests.one(
                key, "translate", model, data, contract.TRANSLATE, lambda d: structure(packet, d)
            )
        # Do not synthesize term choices or retranslate a supplied Korean SRT.
        labels = {"terms": []}
        if packet["mentions"]:
            labels = self.requests.one(
                key,
                "align",
                model,
                {**data, "translation": imported},
                contract.ALIGN,
                lambda d: structure(packet, {"cues": imported, **d}),
            )
        return {"cues": imported, **labels}

    def discover(self, count):
        top = setting(self.db, "candidates")[:count]
        data = {"candidates": top, "lectures": [i["file"] for i in setting(self.db, "manifest")]}
        by_term = {c["term"]: c["examples"] for c in top}

        response = self.requests.one(
            "catalog",
            "discover",
            self.options["review_model"],
            data,
            contract.DISCOVER,
            lambda _: None,
        )
        result = {"proposals": [], "unverified": []}
        for item in response["proposals"]:
            term = item["term"].casefold()
            quote = normalize_text(item["example"])
            grounded = (
                quote
                and term in quote.casefold()
                and item["korean"].strip()
                and item["definition"].strip()
                and any(quote in e[2] for e in by_term.get(term, []))
            )
            result["proposals" if grounded else "unverified"].append(item)
        with self.db:
            log(self.db, "proposals", "translator", result)
        return result

    def recheck(self, row, actor):
        """Show the reviewer a wider window and keep uncertain readings for a human."""
        packet = verified(row, self.options)
        if row["status"] not in {"validated", "needs_review"} or row["locked"]:
            raise ValueError("Choose a completed, unlocked draft")
        data = model_input(packet, self.cfg)
        context = [
            c for r in active(self.db, row["lecture"]) for c in verified(r, self.options)["cues"]
        ]
        lo = next(i for i, c in enumerate(context) if c["index"] == row["first"])
        hi = lo + len(packet["cues"])
        draft = json.loads(row["draft"])
        data.update(
            before=[c["text"] for c in context[max(0, lo - 12) : lo]],
            after=[c["text"] for c in context[hi : hi + 12]],
            draft=draft,
        )
        reply = self.requests.one(
            row["key"],
            "recheck",
            self.options["review_model"],
            data,
            contract.REVIEW,
            lambda r: validate_review(r, data),
        )
        issues = json.loads(row["faults"])
        extra = [i for i in reply["issues"] if i not in issues]
        if extra:
            save(
                self.db,
                row["key"],
                "needs_review",
                draft,
                issues + extra,
                actor=actor,
                reason="Extended context review",
            )
        return reply


def checked_sources(db, lectures=None):
    """Fail before spending calls or signing off on a superseded source."""
    root = Path(setting(db, "source"))
    expected = setting(db, "manifest")
    sources = {p.name: p for p in source_files(root)}
    if lectures is None and set(sources) != {item["file"] for item in expected}:
        raise ValueError("Source files changed. Re-index first.")
    checked = {}
    for item in expected:
        n = item["lecture"]
        if lectures is not None and n not in lectures:
            continue
        if item["file"] not in sources:
            raise ValueError("Missing source: " + item["file"])
        src = sources[item["file"]]
        try:
            source = read_srt(src)
        except IndexError as exc:
            raise ValueError("Truncated source: " + src.name) from exc
        if digest([vars(c) for c in source]) != item["hash"]:
            raise ValueError("Changed source: " + src.name)
        checked[n] = (src, source)
    if lectures is not None and set(lectures) - checked.keys():
        raise ValueError("Unknown lecture")
    return checked


def prepare_release(db, lecture=None, *, preview=False):
    """Build the exact bytes used for both publication and offline completion checks."""
    options, cfg = setting(db, "options"), configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Settings changed. Re-index before publishing.")
    releases, holds = [], []
    sources = checked_sources(db, None if lecture is None else [lecture])
    for n, (src, source) in sources.items():
        translated, keys = [], []
        for row in active(db, n):
            packet = verified(row, options)
            unresolved = row["status"] not in FINISHED or json.loads(row["faults"])
            if unresolved:
                if not preview or row["draft"] in (None, "null"):
                    raise ValueError(f"Lecture {n} cue {row['first']} still {row['status']}")
                holds.append(
                    {
                        "lecture": n,
                        "first": row["first"],
                        "last": row["last"],
                        "key": row["key"],
                        "checksum": row["checksum"],
                        "status": row["status"],
                        "issues": json.loads(row["faults"]),
                    }
                )
            part, _, errors = check(packet, json.loads(row["draft"]), cfg)
            if errors and (
                not preview
                or not unresolved
                or any(i["reason"] in ("empty", "untranslated") for i in errors)
            ):
                raise ValueError(f"Final check failed: {errors[:3]}")
            if errors:
                holds[-1]["validation"] = errors
            translated.extend(part)
            keys.append(row["checksum"])
        if [(c.index, c.start, c.end) for c in translated] != [
            (c.index, c.start, c.end) for c in source
        ]:
            raise ValueError("Incomplete or misaligned lecture")
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "output.srt"
            write_srt(translated, srt)
            if read_srt(srt) != translated:
                raise ValueError("SRT round trip failed")
            data = srt.read_bytes()
        releases.append((n, keys, src.stem + ".ko.srt", data))
    if not releases:
        raise ValueError("No matching lecture")
    version = digest([[n, keys, name, digest(data.hex())] for n, keys, name, data in releases])
    return releases, holds, version


def publish(db, out, lecture=None, *, preview=False):
    releases, holds, version = prepare_release(db, lecture, preview=preview)
    if preview:
        path = Path(out) / "previews" / version[:16]
        for _, _, name, data in releases:
            atomic_write(path / name.replace(".ko.srt", ".review.ko.srt"), data)
        atomic_write(
            path / "review-only.json", encode({"revision": version, "holds": holds}).encode()
        )
        return path
    path = Path(out) / "releases" / version[:16]
    with db:
        for n, keys, name, data in releases:
            file = path / name
            atomic_write(file, data)
            db.execute(
                "INSERT OR REPLACE INTO releases(lecture,hash,path) VALUES (?,?,?)",
                (n, digest([keys, data.hex()]), str(file.resolve())),
            )
    atomic_write(
        path / "complete.json",
        encode(
            {
                "revision": version,
                "files": {name: digest(data.hex()) for _, _, name, data in releases},
            }
        ).encode(),
    )
    return path
