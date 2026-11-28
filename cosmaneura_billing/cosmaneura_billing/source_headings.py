"""Find the section heading that governs a position in source documentation.

Evidence anchors reject a quote that sits under a history, patient, family or
template heading. Lines are walked backwards from the quote, one regex match
per stripped line, so the cost is linear in the prefix. Do not replace this
with a multiline search such as ``(?m)^\\s*Label:`` over the prefix: its
leading whitespace quantifier backtracks quadratically across blank lines.
"""
from __future__ import annotations

import re


def nearest_heading(text: str, pos: int, pattern: re.Pattern[str], *,
                    whole_line: bool = True) -> re.Match[str] | None:
    """Match ``pattern`` against each stripped line before ``pos``, nearest first.

    Lines are delimited by ``\\n`` only, and the line holding ``pos`` is cut at
    ``pos``. With ``whole_line`` the pattern must match the whole stripped line;
    otherwise only its start. The walk is not bounded: a distant heading still
    governs the quote, exactly as the section structure of the note says.
    """
    end = max(0, min(pos, len(text)))
    while True:
        start = text.rfind("\n", 0, end) + 1
        line = text[start:end].strip()
        if line:
            match = pattern.fullmatch(line) if whole_line else pattern.match(line)
            if match:
                return match
        if start == 0:
            return None
        end = start - 1
