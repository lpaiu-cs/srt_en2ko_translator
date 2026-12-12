"""Translate, verify, independently review, then publish complete lectures."""

from __future__ import annotations

import json
import re
import tempfile
import time
from pathlib import Path

from ..models import Cue, EmittedCue, TranslationBlock
from ..pipeline import _wrap_cue_with_local_rewrap
from ..quality import post_wrap_gate, pre_wrap_gate
from ..splitting import ts_to_ms
from ..srt_io import read_srt, write_srt
from ..text import normalize_text
from . import contract
from .catalog import digest, encode
from .codex import BadReply, Paused
from .store import (
    active,
    atomic_write,
    configuration,
    limits,
    log,
    save,
    setting,
    verified,
)

VERSION = digest(
    [2, contract.COMMON, contract.GUIDE, contract.CHECK, contract.TRANSLATE, contract.REVIEW]
)
FINISHED = {"validated", "approved"}


def validate_json(obj, schema):
    # The CLI enforces the schema too. Do not trust partially written replies,
    # manual edits, or an older client silently ignoring the supplied schema.
    expected = {"array": list, "object": dict, "integer": int, "string": str}[schema["type"]]
    if type(obj) is not expected:
        raise BadReply("Wrong response type")
    if expected is dict:
        if obj.keys() != schema["properties"].keys():
            raise BadReply("Wrong response fields")
        for key, subschema in schema["properties"].items():
            validate_json(obj[key], subschema)
    if expected is list:
        for item in obj:
            validate_json(item, schema["items"])


def ordered(obj, schema):
    """Replay exactly the same downstream prompt after SQLite sorts JSON keys."""
    if isinstance(obj, dict):
        return {k: ordered(obj[k], v) for k, v in schema["properties"].items()}
    if isinstance(obj, list):
        return [ordered(v, schema["items"]) for v in obj]
    return obj


def structure(packet, draft):
    validate_json(draft, contract.TRANSLATE)
    if [r["id"] for r in draft["cues"]] != [c["index"] for c in packet["cues"]]:
        raise BadReply("Missing, reordered or duplicate cue ids")
    if [r["id"] for r in draft["terms"]] != [m["id"] for m in packet["mentions"]]:
        raise BadReply("Missing, reordered or duplicate occurrence ids")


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


def check(packet, draft, cfg):
    structure(packet, draft)
    cues = [Cue(**c) for c in packet["cues"]]
    wrapped = [_wrap_cue_with_local_rewrap(c, t["ko"], cfg, None) for c, t in zip(cues, draft["cues"])]
    pos = {c.index: i for i, c in enumerate(cues)}
    issues, links = [], []

    def flag(i, reason):
        issues.append({"id": i, "reason": reason})

    for c, t in zip(cues, wrapped):
        if not t.text.strip():
            flag(c.index, "empty")
        elif normalize_text(t.text).casefold() == normalize_text(c.text).casefold() and re.search(
            r"[a-zA-Z]{2,}\s+[a-zA-Z]{2,}", t.text
        ):
            flag(c.index, "untranslated")
        for reason in post_wrap_gate([t], cfg).repair_reasons:
            flag(c.index, reason)

    # Numeric/identifier anchors are checked over a small neighborhood, so a
    # repeated number elsewhere in the lecture cannot mask an omission.
    for i, c in enumerate(cues):
        near = wrapped[max(0, i - 1) : i + 2]
        evidence = " ".join(t.text for t in near)
        gate = pre_wrap_gate(TranslationBlock([c]), [EmittedCue(c.index, evidence)], [], cfg)
        for reason in gate.repair_reasons:
            if reason in {"numeric_anchor_loss", "identifier_anchor_loss"}:
                flag(c.index, reason)
    source = normalize_text(
        " ".join(packet["before"] + [c.text for c in cues] + packet["after"])
    ).casefold()
    aligned = []
    for m, choice in zip(packet["mentions"], draft["terms"]):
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


class Runner:
    def __init__(self, db, provider, budget):
        self.db, self.provider, self.budget = db, provider, budget
        self.options = setting(db, "options")
        self.cfg = configuration()
        if self.options["version"] != VERSION or self.options["limits"] != limits(self.cfg):
            raise ValueError("Settings changed. Re-index before resuming.")

    def call(self, key, stage, model, data, schema, validate):
        prompt = contract.request_text(stage, data)
        role = "effort" if stage == "translate" and "previous" not in data else "review_effort"
        effort = self.options.get(role, "low")
        fingerprint = digest([model, prompt, schema, VERSION] + ([] if effort == "low" else [effort]))
        cached = self.db.execute(
            """SELECT id, job, response, checksum FROM calls
            WHERE fingerprint=? AND status='ok' ORDER BY id DESC LIMIT 1""",
            (fingerprint,),
        ).fetchone()
        if cached:
            reply = json.loads(cached["response"])
            if digest([fingerprint, reply]) != cached["checksum"]:
                raise ValueError("Corrupt cached response")
            validate_json(reply, schema)
            validate(reply)
            if cached["job"] != key:
                # A new job can share a draft with an older reviewer configuration.
                # Keep its sample metrics once, without copying the response.
                with self.db:
                    self.db.execute(
                        """INSERT INTO calls(job,stage,model,fingerprint,status,seconds,usage)
                           SELECT ?,stage,model,fingerprint,'reused',seconds,usage FROM calls
                           WHERE id=? AND NOT EXISTS (
                               SELECT 1 FROM calls WHERE job=? AND fingerprint=? AND status='reused')""",
                        (key, cached["id"], key, fingerprint),
                    )
            return ordered(reply, schema)
        for attempt in range(2):
            if self.budget <= 0:
                raise Paused("Request budget reached. Resume with run.")
            self.budget -= 1
            start, status, reply = time.monotonic(), "interrupted", None
            try:
                reply = self.provider.request(model, prompt, schema, effort=effort)
                validate_json(reply, schema)
                validate(reply)
                status = "ok"
                return ordered(reply, schema)
            except BadReply:
                status = "malformed"
                if attempt:
                    raise
            except Paused:
                status = "paused"
                raise
            finally:
                with self.db:
                    self.db.execute(
                        """INSERT INTO calls
                        (job,stage,model,fingerprint,status,seconds,usage,response,checksum)
                        VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            key,
                            stage,
                            model,
                            fingerprint,
                            status,
                            round(time.monotonic() - start, 3),
                            encode(self.provider.last),
                            encode(reply),
                            digest([fingerprint, reply]),
                        ),
                    )

    def run_job(self, row, *, draft_only=False):
        # A caller may still hold a pre-review snapshot when a draft was locked.
        row = self.db.execute("SELECT * FROM jobs WHERE active=1 AND key=?", (row["key"],)).fetchone()
        if not row:
            raise ValueError("Job no longer current")
        packet, key = verified(row, self.options), row["key"]
        if row["locked"] or row["status"] in FINISHED:
            return row["status"]
        data = model_input(packet, self.cfg)
        ids = [c["id"] for c in data["cues"]]

        def validate_review(reply):
            if reply["checked"] != ids or any(
                r["id"] not in ids or not r["reason"].strip() for r in reply["issues"]
            ):
                raise BadReply("Incomplete independent review")

        draft = None
        issues = []
        try:
            for attempt in range(1 + self.options["repairs"]):
                request = data if draft is None else {**data, "previous": draft, "fix": issues}
                draft = self.call(
                    key,
                    "translate",
                    self.options["model"] if not attempt else self.options["review_model"],
                    request,
                    contract.TRANSLATE,
                    lambda d: structure(packet, d),
                )
                _, _, issues = check(packet, draft, self.cfg)
                # Save the draft before review; a pause replays validated calls from SQLite.
                save(self.db, key, "draft", draft, issues)
                if draft_only:
                    return "draft"
                if not issues:
                    review = self.call(
                        key,
                        "review",
                        self.options["review_model"],
                        {**data, "draft": draft},
                        contract.REVIEW,
                        validate_review,
                    )
                    issues = review["issues"]
                if not issues or any(i["reason"].startswith("unknown_sense ") for i in issues):
                    break
            state = "needs_review" if issues else "validated"
        except (Paused, BadReply, KeyboardInterrupt) as exc:
            state = "failed" if isinstance(exc, BadReply) else "paused"
            save(
                self.db,
                key,
                state,
                draft,
                issues + [{"id": ids[0], "reason": str(exc) or "Interrupted"}],
            )
            raise
        save(self.db, key, state, draft, issues)
        return state

    def discover(self, count):
        top = setting(self.db, "candidates")[:count]
        data = {"candidates": top, "lectures": [i["file"] for i in setting(self.db, "manifest")]}
        by_term = {c["term"]: c["examples"] for c in top}

        response = self.call(
            "catalog", "discover", self.options["review_model"], data, contract.DISCOVER, lambda _: None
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
        context = [c for r in active(self.db, row["lecture"]) for c in verified(r, self.options)["cues"]]
        lo = next(i for i, c in enumerate(context) if c["index"] == row["first"])
        hi = lo + len(packet["cues"])
        draft = json.loads(row["draft"])
        data.update(
            before=[c["text"] for c in context[max(0, lo - 12) : lo]],
            after=[c["text"] for c in context[hi : hi + 12]],
            draft=draft,
        )
        ids = [c["id"] for c in data["cues"]]

        def validate(reply):
            if reply["checked"] != ids or any(
                r["id"] not in ids or not r["reason"].strip() for r in reply["issues"]
            ):
                raise BadReply("Incomplete second opinion")

        reply = self.call(
            row["key"], "recheck", self.options["review_model"], data, contract.REVIEW, validate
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


def publish(db, out, lecture=None):
    options, cfg = setting(db, "options"), configuration()
    if options["version"] != VERSION or options["limits"] != limits(cfg):
        raise ValueError("Settings changed. Re-index before publishing.")
    root = Path(setting(db, "source"))
    expected = setting(db, "manifest")
    if lecture is None and {
        p.name for p in root.glob("*.srt") if not p.name.lower().endswith(".ko.srt")
    } != {item["file"] for item in expected}:
        raise ValueError("Source files changed. Re-index first.")
    releases = []
    for item in expected:
        n = item["lecture"]
        if lecture is not None and n != lecture:
            continue
        src = root / item["file"]
        source = read_srt(src)
        if digest([vars(c) for c in source]) != item["hash"]:
            raise ValueError("Changed source: " + src.name)
        translated, keys = [], []
        for row in active(db, n):
            packet = verified(row, options)
            if row["status"] not in FINISHED or json.loads(row["faults"]):
                raise ValueError(f"Lecture {n} cue {row['first']} still {row['status']}")
            part, _, errors = check(packet, json.loads(row["draft"]), cfg)
            if errors:
                raise ValueError(f"Final check failed: {errors[:3]}")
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
    version = digest([[n, keys] for n, keys, _, _ in releases])
    path = Path(out) / "releases" / version[:16]
    with db:
        for n, keys, name, data in releases:
            file = path / name
            atomic_write(file, data)
            db.execute(
                "INSERT OR REPLACE INTO releases(lecture,hash,path) VALUES (?,?,?)",
                (n, digest([keys, data.hex()]), str(file)),
            )
    atomic_write(
        path / "complete.json",
        encode(
            {"revision": version, "files": {name: digest(data.hex()) for _, _, name, data in releases}}
        ).encode(),
    )
    return path
