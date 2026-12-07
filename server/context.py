"""ARDEN_CONTEXT.md loader (v1.3).

Arden's briefing lives in ``ARDEN_CONTEXT.md`` in the project root:
a human-editable file the user revises directly. The server loads it
once at startup and the loop appends it to the system prompt, so it
is present for both the 7b and 32b turns and survives restarts.

A missing, unreadable, or empty file is a clean degradation, never
a boot failure: the loader returns ``("", 0, False)`` and the server
reports ``context_loaded: false`` on /health so the gap is visible,
not silent. The file must never hold credentials — see its header.
"""

from __future__ import annotations

from pathlib import Path

CONTEXT_FILE_NAME = "ARDEN_CONTEXT.md"


def load_context(project_dir: str | Path) -> tuple[str, int, bool]:
    """Read the context file. Returns (text, word_count, loaded).

    ``loaded`` is False when the file is missing, unreadable, or
    empty (whitespace only). ``text`` is the stripped file content.
    """
    path = Path(project_dir) / CONTEXT_FILE_NAME
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return "", 0, False
    if not text:
        return "", 0, False
    return text, len(text.split()), True
