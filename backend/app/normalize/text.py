"""Text canonicalization (PRD-003 FR-2). Pure."""

from __future__ import annotations

import html
import re

_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\ufeff]")
_WHITESPACE = re.compile(r"\s+")  # str patterns are Unicode-aware: covers NBSP and other Unicode spaces
# html.unescape also decodes legacy entities without ';' ("Sales&regulatory" -> "Sales®ulatory").
# Protect every '&' that does not start a complete, ';'-terminated entity so that "A&B" and "A&amp;B"
# canonicalize identically.
_BARE_AMPERSAND = re.compile(r"&(?!(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);)")


def canonicalize_text(value: object) -> str | None:
    """Return the canonical form of a listing text field, or None when the field is missing.

    Steps: require str → HTML-unescape → drop zero-width chars → collapse whitespace → trim.
    Case and punctuation are preserved: they are real copy changes, whitespace and entities are not.
    """
    if not isinstance(value, str):
        return None
    text = html.unescape(_BARE_AMPERSAND.sub("&amp;", value))
    text = _ZERO_WIDTH.sub("", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return text or None
