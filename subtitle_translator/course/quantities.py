"""Advisory comparison of written decimal quantities, independent of model approval."""

from __future__ import annotations

import re
from decimal import Decimal

from ..quality import _numeric_anchor_reasons
from ..text import normalize_text

_SCALE = {
    "": 1,
    "십": 10,
    "백": 100,
    "천": 1000,
    "만": 10**4,
    "억": 10**8,
    "조": 10**12,
    "thousand": 10**3,
    "million": 10**6,
    "billion": 10**9,
    "trillion": 10**12,
    "m": 10**6,
    "b": 10**9,
}
_DECIMAL = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_AMOUNT = re.compile(
    r"(?<![a-z0-9_./])"
    r"(?P<sign>(?<!-)(?:[−-]|minus\b|negative\b|마이너스|음의)\s*)?"
    # Leading zeros may encode a vector or an identifier. Keep them literal.
    rf"(?!0[0-9])(?P<number>{_DECIMAL})(?![0-9_/]|\.[0-9]|,[0-9]{{3}})"
    r"(?:\s*(?:-?\s*(?P<english>thousand|million|billion|trillion|(?-i:[MB]))(?![a-z])|"
    r"(?P<small>[십백천])\s*(?P<large>[만억조])?|(?P<unit>만(?!큼)|[억조])|(?P<percent>%|percent\b|퍼센트)))?",
    re.IGNORECASE,
)
_GENERIC = "숫자 표기 차이 · 수량과 단위를 확인하세요."
_OPERAND = re.compile(r"(?:^|[\s,(])(?:[b-z]|[a-z]t|\d+e?)\s+$", re.I)


def _quantities(text):
    """Group descending Korean scales in e.g. 5억 4천만. Keep percentages distinct."""
    values = []
    end = scale = 0
    for match in _AMOUNT.finditer(text):
        amount = Decimal(match["number"].replace(",", ""))
        unit = (match["english"] or match["unit"] or match["large"] or "").lower()
        factor = _SCALE[unit] * _SCALE[match["small"] or ""]
        value = amount * factor
        label = match.group().strip()
        if (
            scale > factor > 1
            and not text[end : match.start()].strip()
            and not match["sign"]
            and not match["english"]
        ):
            previous, _, left = values.pop()
            value = previous + (-value if previous < 0 else value)
            label = f"{left} {label}"
        sign = (match["sign"] or "").strip().lower()
        # A subtraction such as t minus 1 or 2 - 1 is not a signed literal.
        if sign in ("-", "−", "minus") and _OPERAND.search(text[: match.start()]):
            sign = ""
        if sign:
            value = -value
        values.append((value, bool(match["percent"]), label))
        end = match.end()
        scale = 0 if match["english"] else factor
    return values


def number_advisory(source, nearby):
    """Check adjacent translations as one window. A note never forces a rewrite."""
    if not re.search("[0-9]", source):
        return None
    source, nearby = normalize_text(source), normalize_text(nearby)
    raw_loss = _numeric_anchor_reasons(source, nearby)
    original = _quantities(source)
    translated = _quantities(nearby)
    if not translated and not raw_loss:
        return None
    seen = {(value, percent) for value, percent, _ in translated}
    for value, percent, label in original:
        if (value, percent) not in seen:
            examples = ", ".join(dict.fromkeys(s for _, _, s in translated))[:80]
            return f"숫자 표기 차이 · 원문 {label} · 인접 번역 {examples or '숫자 없음'}"
    # Preserve ordinary notation checks on fractions and identifiers not
    # interpreted as standalone decimal amounts.
    if raw_loss and _numeric_anchor_reasons(_AMOUNT.sub(" ", source), nearby):
        return _GENERIC
    return None
