from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class TextCommand:
    action: str
    raw_text: str


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _is_addressed_to_hermes(text: str, addressed: bool) -> bool:
    if addressed:
        return True
    return bool(re.search(r"(^|\b)(hey\s+)?hermes\b", text))


def parse_text_command(text: str, *, addressed: bool = False) -> TextCommand | None:
    """Parse text control commands for the Hermes VC Buddy."""
    normalized = _normalize(text)
    if not _is_addressed_to_hermes(normalized, addressed):
        return None

    # Remove bot name/wake-ish prefix so natural commands work whether text says
    # "Hermes join VC" or the Discord event already established a mention.
    command_text = re.sub(r"^(hey\s+)?hermes[,:]?\s*", "", normalized)

    if re.search(r"\b(join|connect)\b", command_text) and re.search(r"\b(vc|voice|channel)\b", command_text):
        return TextCommand(action="join", raw_text=text)
    if re.search(r"\b(leave|disconnect)\b", command_text) and re.search(r"\b(vc|voice|channel)\b", command_text):
        return TextCommand(action="leave", raw_text=text)
    return None
