"""Local SRT line breaking shared by subscription and API workflows."""

from __future__ import annotations

from .config import RuntimeConfig, SubtitleSettings
from .metrics import TranslationMetrics
from .models import Cue
from .quality import post_wrap_gate
from .text import normalize_text, wrap_lines, wrap_lines_candidates


def _single_cue_wrap_score(
    cue: Cue, config: RuntimeConfig | SubtitleSettings
) -> tuple[tuple[int, int, int, int, int, int, int], object]:
    gate = post_wrap_gate([cue], config)
    lines = cue.text.splitlines() if cue.text else []
    max_line_len = max((len(line) for line in lines), default=0)
    line_count_overflow = max(0, len(lines) - config.max_lines_per_cue)
    char_overflow = sum(max(0, len(line) - config.max_chars_per_line) for line in lines)
    imbalance = abs(len(lines[0].strip()) - len(lines[1].strip())) if len(lines) == 2 else 0
    score = (
        len(gate.repair_reasons),
        line_count_overflow,
        char_overflow,
        len(gate.warning_reasons),
        max_line_len,
        imbalance,
        len(lines),
    )
    return score, gate


def wrap_cue(
    cue: Cue,
    text: str,
    config: RuntimeConfig | SubtitleSettings,
    metrics: TranslationMetrics | None,
) -> Cue:
    normalized = normalize_text(text)
    primary = Cue(
        index=cue.index,
        start=cue.start,
        end=cue.end,
        text=wrap_lines(normalized, width=config.max_chars_per_line),
    )
    primary_score, primary_gate = _single_cue_wrap_score(primary, config)
    if not primary_gate.repair_reasons and not primary_gate.warning_reasons:
        return primary

    if metrics:
        metrics.local_rewrap_attempts += 1

    best = primary
    best_score = primary_score
    for candidate_text in wrap_lines_candidates(
        normalized, width=config.max_chars_per_line, max_lines=config.max_lines_per_cue
    ):
        candidate = Cue(
            index=cue.index,
            start=cue.start,
            end=cue.end,
            text=candidate_text,
        )
        candidate_score, _ = _single_cue_wrap_score(candidate, config)
        if candidate_score < best_score:
            best = candidate
            best_score = candidate_score

    if metrics and best.text != primary.text:
        metrics.local_rewrap_successes += 1
    return best
