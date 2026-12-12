"""Index the whole source before assigning non-overlapping translation jobs."""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import asdict
from itertools import pairwise
from pathlib import Path

from ..blocks import build_translation_blocks
from ..splitting import ts_to_ms
from ..srt_io import read_srt
from ..text import normalize_text

DEFAULT_TERMS = Path(__file__).with_name("terms.json")


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def lexicon(terms):
    names = {}
    if not isinstance(terms, dict):
        raise ValueError("A glossary must be a JSON object")
    for key, entry in terms.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key) or not isinstance(entry, dict):
            raise ValueError(f"Invalid glossary key: {key}")
        forms, senses = entry.get("forms"), entry.get("senses")
        if not isinstance(forms, list) or not forms or not isinstance(senses, dict) or not senses:
            raise ValueError(f"Missing forms or senses: {key}")
        for name, spec in senses.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or not isinstance(spec, dict):
                raise ValueError(f"Invalid sense: {name}")
            variants = spec.get("targets")
            if (
                not isinstance(variants, list)
                or not variants
                or not all(
                    isinstance(v, str) and v.strip() for v in [*variants, spec.get("definition")]
                )
            ):
                raise ValueError(f"Missing targets or definition: {key}.{name}")
        for form in forms:
            if not isinstance(form, str) or not form.strip():
                raise ValueError(f"Invalid spelling: {key}")
            surface = normalize_text(form).casefold()
            if surface in names:
                raise ValueError(f"Duplicate spelling {surface}: put all senses under one term")
            names[surface] = key
    return names


def occurrences(cues, names):
    """Longest complete expression wins. Keep raw Unicode offsets even across lines."""
    if not names:
        return []
    starts, text = [], []
    offset = 0
    for cue in cues:
        starts.append(offset)
        text.append(cue.text)
        offset += len(cue.text) + 1
    patterns = [
        r"\s+".join(map(re.escape, s.split())) for s in sorted(names, key=len, reverse=True)
    ]
    match = re.compile(r"(?<!\w)(?:" + "|".join(patterns) + r")(?!\w)", re.I)
    result = []
    for m in match.finditer(" ".join(text)):
        a, b = bisect_right(starts, m.start()) - 1, bisect_right(starts, m.end() - 1) - 1
        key = names[normalize_text(m.group()).casefold()]
        left, right = cues[a].index, cues[b].index
        result.append(
            {
                "id": f"{left}.{m.start() - starts[a]}",
                "term": key,
                "surface": normalize_text(m.group()),
                "start": left,
                "end": right,
                "start_char": m.start() - starts[a],
                "end_char": m.end() - starts[b],
            }
        )
    return result


STOP = set(
    """a about all also an and are as at be because but by can could do each for from
going had has have here how i if in into is it just like me more my not now of on one or our
right so some that the then there these they this those to two up use very was we well what when
which will with would you your want get out kind really something where than them different that's
say see thing want again about sort ways take know way actually look through some things""".split()
)


def phrases(cues):
    tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9+-]*|[.!?,;]", " ".join(c.text for c in cues))
    for i, word in enumerate(tokens):
        if re.fullmatch(r"[A-Z][A-Z0-9-]{1,12}s?", word):
            yield word.casefold()
        if i and all(len(t) > 2 and t.casefold() not in STOP for t in tokens[i - 1 : i + 1]):
            yield tokens[i - 1].casefold() + " " + word.casefold()


def candidates(lectures, names, limit=150):
    frequency, spread = Counter(), Counter()
    for _, _, cues in lectures:
        counts = Counter(phrases(cues))
        frequency.update(counts)
        spread.update(counts.keys())
    ranked = [s for s, n in frequency.most_common() if n >= 3 and s not in names][:limit]
    if not ranked:
        return []
    matcher = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(x) for x in ranked) + r")(?!\w)", re.I)
    examples = defaultdict(list)
    for number, _, cues in lectures:
        for i, c in enumerate(cues):
            current = normalize_text(c.text)
            for m in matcher.finditer(current):
                word = m.group().casefold()
                if len(examples[word]) < 2 and not any(r[0] == number for r in examples[word]):
                    context = normalize_text(" ".join(x.text for x in cues[max(0, i - 1) : i + 2]))
                    examples[word].append([number, c.index, context])
    return [
        {"term": x, "count": frequency[x], "lectures": spread[x], "examples": examples[x]}
        for x in ranked
        if examples[x]
    ]


def source_files(root):
    root = Path(root)
    paths = [root] if root.is_file() else root.glob("*.srt")
    return sorted(
        p for p in paths if p.suffix.lower() == ".srt" and not p.name.lower().endswith(".ko.srt")
    )


def load_sources(root):
    files = source_files(root)
    if not files:
        raise ValueError("No English .srt files")
    lectures = []
    for pos, path in enumerate(files, 1):
        match = re.search(r"\blecture\s*(\d+)\b", path.name, re.I)
        number = int(match.group(1)) if match else pos
        try:
            cues = read_srt(path)
        except IndexError as exc:
            raise ValueError("Truncated SRT: " + path.name) from exc
        for c in cues:
            if any(not re.fullmatch(r"\d{2}:[0-5]\d:[0-5]\d,\d{3}", t) for t in (c.start, c.end)):
                raise ValueError(f"Invalid timestamp in {path.name} at cue {c.index}")
        if (
            not cues
            or any(
                c.index <= 0 or not c.text.strip() or ts_to_ms(c.end) <= ts_to_ms(c.start)
                for c in cues
            )
            or any(a.index >= b.index or a.start > b.start for a, b in pairwise(cues))
        ):
            raise ValueError(f"Empty, unordered or invalid source cues: {path.name}")
        lectures.append((number, path, cues))
    if len({n for n, _, _ in lectures}) != len(files):
        raise ValueError("Duplicate lecture numbers. Use distinct 'Lecture N' names.")
    return sorted(lectures)


def aligned_subtitles(path, entry, sources):
    """Never pair captions by array position until their exact identities match."""
    path = Path(path)
    if path.is_dir():
        path = path / (Path(entry["file"]).stem + ".ko.srt")
    try:
        cues = read_srt(path)
    except IndexError as exc:
        raise ValueError("Truncated comparison SRT: " + path.name) from exc
    if len(sources) != len(cues):
        raise ValueError(f"{path.name}: expected {len(sources)} cues, found {len(cues)}")
    for src, dest in zip(sources, cues, strict=True):
        if (src["index"], src["start"], src["end"]) != (dest.index, dest.start, dest.end):
            raise ValueError(f"{path.name}: ID or timing mismatch at #{src['index']}")
        if not dest.text.strip():
            raise ValueError(f"{path.name}: empty cue #{dest.index}")
    return {c.index: c.text for c in cues}


def packets(number, path, cues, terms, names, config, size):
    """Use ordinary subtitle blocks, but do not cut a mention at a request boundary."""
    blocks = build_translation_blocks(cues, config)
    found = occurrences(cues, names)
    pos = {c.index: i for i, c in enumerate(cues)}
    forbidden = {i for m in found for i in range(pos[m["start"]], pos[m["end"]])}
    start = stop = first = pointer = 0
    for j, block in enumerate(blocks, 1):
        stop += len(block.cues)
        if stop != len(cues) and (j - first < size or stop - 1 in forbidden):
            continue
        group = cues[start:stop]
        mentions = []
        while pointer < len(found) and pos[found[pointer]["start"]] < stop:
            mentions.append(found[pointer])
            pointer += 1
        yield {
            "lecture": number,
            "title": path.stem,
            "blocks": j - first,
            "before": [normalize_text(c.text) for c in cues[max(0, start - 3) : start]],
            "after": [normalize_text(c.text) for c in cues[stop : stop + 3]],
            "cues": [asdict(c) for c in group],
            "mentions": mentions,
            "terms": {m["term"]: terms[m["term"]]["senses"] for m in mentions},
        }
        first, start = j, stop
