"""Field ID <-> filename-safe photo suffix mapping.

The permanent Field ID (e.g. ``Bejo Field Reference 247604 - NZ``) is kept
verbatim in the field record. DJI photo actions only accept a restricted
character set in ``fileSuffix``, so the mission writes a sanitised form
(``Bejo_Field_Reference_247604_-_NZ``) followed by a 4-digit sequence number.
The store keeps the suffix next to the original ID so images can be mapped
back without guessing.
"""

from __future__ import annotations

import re

_UNSAFE = re.compile(r"[^A-Za-z0-9_\-]")


def to_suffix(field_id: str) -> str:
    """Convert a Field ID into the suffix written into DJI photo actions."""
    s = field_id.strip().replace(" ", "_")
    s = _UNSAFE.sub("", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        raise ValueError(f"Field ID {field_id!r} has no filename-safe characters")
    return s


def photo_suffix(field_id: str, seq: int) -> str:
    """Suffix for the ``seq``-th photo of a mission (1-based)."""
    return f"{to_suffix(field_id)}_{seq:04d}"


def find_suffix_in_filename(filename: str, known_suffixes: list[str]) -> str | None:
    """Return the longest known Field ID suffix contained in ``filename``.

    DJI firmware places the suffix after its own prefix and may append band or
    lens tags (``_MS_G``, ``_T``), so the suffix must be delimited by ``_`` or
    the start/end of the stem. Longest match wins, so ``FIELD-1`` never claims
    photos of ``FIELD-12``.
    """
    stem = filename.rsplit(".", 1)[0]
    best = None
    for suffix in known_suffixes:
        pattern = re.compile(r"(?:^|_)" + re.escape(suffix) + r"(?=$|_)")
        if pattern.search(stem) and (best is None or len(suffix) > len(best)):
            best = suffix
    return best
