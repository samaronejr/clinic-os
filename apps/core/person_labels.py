"""Print a professional's login as a name until the real names can be read."""

from __future__ import annotations

import re
from typing import Final

_NAME_LIKE_LOGIN: Final = re.compile(r"[a-z]+(?:[._][a-z]+)+")
_PARTICLES: Final = frozenset({"da", "de", "do", "das", "dos", "e"})


def person_label[Label: (str, None)](label: Label) -> Label:
    """Print "helena.prado" as "Helena Prado"; return any other value unchanged."""
    if label is None or _NAME_LIKE_LOGIN.fullmatch(label) is None:
        return label
    first, *rest = re.split(r"[._]", label)
    return " ".join(
        (
            first.capitalize(),
            *(word if word in _PARTICLES else word.capitalize() for word in rest),
        )
    )


def person_signature[Label: (str, None)](label: Label) -> Label:
    """Keep the login beside the name where a line records who did something."""
    name = person_label(label)
    return label if name == label else f"{name} ({label})"
