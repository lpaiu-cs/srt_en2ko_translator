"""Score term decisions against optional, independently supplied sense labels."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from .catalog import digest
from .store import active, configuration, setting, verified
from .workflow import FINISHED, check


def ratio(n, d):
    return round(n / d, 5) if d else None


def audit(db, reference=None):
    options = setting(db, "options")
    cfg = configuration()
    rows = active(db)
    indexed = {}
    decisions = {}
    forms = defaultdict(Counter)
    issues = Counter()
    total = complete = grounded = approved = 0
    for row in rows:
        p = verified(row, options)
        key = row["lecture"]
        total += len(p["cues"])
        for m in p["mentions"]:
            indexed[key, m["id"]] = m["term"]
        if row["draft"] in (None, "null"):
            continue
        _, links, errors = check(p, json.loads(row["draft"]), cfg)
        for fault in json.loads(row["faults"]):
            code = fault["reason"].split(" ", 1)[0]
            issues[code if code.isascii() else "review"] += 1
        done = row["status"] in FINISHED and not errors
        if done:
            complete += len(p["cues"])
        for m in links:
            form = " ".join(m["form"].split())
            grounded += m["span"] is not None
            choices = p["terms"][m["term"]]
            if m["sense"] in choices and form in choices[m["sense"]]["targets"] and m["span"]:
                approved += 1
            if done:
                decisions[key, m["id"]] = m
                forms[m["concept"]][form] += 1
    out = {
        "total_cues": total,
        "checked_cues": complete,
        "packets": dict(Counter(r["status"] for r in rows)),
        "indexed_occurrences": len(indexed),
        "linked_spans": grounded,
        "linked_allowed_forms": approved,
        "checked_occurrences": len(decisions),
        "checked_fraction": ratio(len(decisions), len(indexed)),
        "issues": dict(issues),
        "checked_forms": dict(forms),
    }
    if reference is not None:
        seen = set()
        matched = scored = exact = aligned = compared = 0
        for item in reference:
            key = item["lecture"], item["id"]
            if key in seen:
                raise ValueError("Duplicate reference ID")
            seen.add(key)
            if indexed.get(key) != item["term"]:
                continue
            matched += 1
            result = decisions.get(key)
            if result:
                scored += 1
                exact += result["sense"] == item["sense"]
                if "target" in item:
                    compared += 1
                    aligned += result["target"] == item["target"] and result["span"] == item["span"]
        out["reference"] = {
            "samples": len(seen),
            "detected": matched,
            "checked": scored,
            "detection_recall": ratio(matched, len(seen)),
            "checked_fraction": ratio(scored, len(seen)),
            "sense_accuracy_on_checked": ratio(exact, scored),
            "aligned_samples": compared,
            "alignment_accuracy_on_checked": ratio(aligned, compared),
        }
    return out


def verify_release(path):
    root = Path(path)
    manifest = json.loads((root / "complete.json").read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("revision"), str)
        or len(manifest["revision"]) != 64
        or root.name != manifest["revision"][:16]
        or not isinstance(manifest.get("files"), dict)
        or not manifest["files"]
    ):
        raise ValueError("Invalid release manifest")
    files = {p.name for p in root.glob("*.srt")}
    if files != set(manifest["files"]):
        raise ValueError("Missing or unexpected subtitles")
    for name in files:
        if digest((root / name).read_bytes().hex()) != manifest["files"][name]:
            raise ValueError("Subtitle checksum mismatch: " + name)
    return {"verified": len(files), "revision": manifest["revision"]}
