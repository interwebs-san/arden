"""Workspace tools — confined file access with diff + backup.

Follows SPEC.md §1.5 (planner ``workspace.py``) with the §1.5 gap
closed: protection is by pattern, not exact name. Any basename
starting with ``.env`` is protected (``.env.new``, ``.env.arden-trading``
and friends — the planner's exact-match set missed those, and the
audited tree really contains a ``.env.new`` with live credentials),
plus ``credentials*``, ``*secret*``, ``*.pem``, ``*.key`` and
``id_rsa*``. Protected path parts are never readable or writable.

Resolution is resolve-then-contain: the path is resolved (symlinks
followed) and must really be inside the workspace root — not a
string-prefix check. No credential file is ever read into model
context, even on a user request for it.
"""

from __future__ import annotations

import difflib
import hashlib
import os
from datetime import datetime
from pathlib import Path

# Any path component in this set makes the whole path protected.
_PROTECTED_PARTS = {
    ".git",
    ".ssh",
    ".gnupg",
    ".aws",
    "node_modules",
    "__pycache__",
    ".arden_runtime",
}


def _is_protected_name(name: str) -> bool:
    """Pattern protection (§1.5 gap fix). Case-insensitive on purpose:
    ``.ENV`` on disk is the same hazard as ``.env``. v1.4 adds the
    Gmail OAuth files: any ``gmail_token`` name, any ``client_secret``
    name (the downloaded Google OAuth client JSON), and any
    ``*_token.json`` / ``token.json`` name (the standard OAuth token
    filename) — so a token file copied into the workspace is still
    never readable, even though the real one lives outside it."""
    n = name.lower()
    return (
        n.startswith(".env")
        or n.startswith("credentials")
        or "secret" in n
        or n.endswith(".pem")
        or n.endswith(".key")
        or n.startswith("id_rsa")
        or "gmail_token" in n
        or "client_secret" in n
        or n.endswith("_token.json")
        or n == "token.json"
    )


def _is_protected_path(path: Path) -> bool:
    return any(
        part in _PROTECTED_PARTS or _is_protected_name(part)
        for part in path.parts
    )


class PathEscapeError(ValueError):
    """The path escapes the approved workspace root."""


class ProtectedPathError(ValueError):
    """The path names a protected (credential / state) file."""


class BinaryFileError(ValueError):
    """The file looks binary and is refused."""


class FileTooLargeError(ValueError):
    """The file exceeds the read limit."""


class BaseMismatchError(ValueError):
    """The file changed since the diff preview was computed (§3.2)."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WorkspaceTools:
    def __init__(
        self,
        root: str | Path,
        max_read_bytes: int = 65536,
        max_search_results: int = 100,
        max_tool_output_chars: int = 6000,
    ):
        self.root = Path(root).expanduser().resolve()
        self.max_read_bytes = max_read_bytes
        self.max_search_results = max_search_results
        self.max_tool_output_chars = max_tool_output_chars

    # ---- confinement ----------------------------------------------------

    def resolve(self, raw_path: str | Path, for_write: bool = False) -> Path:
        """Resolve-then-contain (§1.5).

        Relative paths join the root; absolute paths are used as given;
        the result is resolved (symlinks followed) and must really be
        inside the root. Protected names/parts are rejected for both
        read and write.
        """
        p = Path(raw_path)
        if not p.is_absolute():
            p = self.root / p
        resolved = p.resolve(strict=False)
        try:
            resolved.relative_to(self.root)
        except ValueError:
            raise PathEscapeError(
                f"path escapes the approved workspace root: {raw_path}"
            )
        if _is_protected_path(resolved) or _is_protected_path(p):
            raise ProtectedPathError(f"protected path: {raw_path}")
        return resolved

    def relative(self, path: Path) -> str:
        return str(Path(path).relative_to(self.root))

    # ---- read / list / search --------------------------------------------

    @staticmethod
    def _looks_binary(head: bytes) -> bool:
        return b"\x00" in head

    def _read_bytes(self, path: Path) -> bytes:
        data = path.read_bytes()
        if len(data) > self.max_read_bytes:
            raise FileTooLargeError(
                f"file exceeds {self.max_read_bytes} byte read limit: "
                f"{self.relative(path)}"
            )
        if self._looks_binary(data[:2048]):
            raise BinaryFileError(
                f"file appears binary, refusing to read: {self.relative(path)}"
            )
        return data

    def read_text(self, raw_path: str) -> dict:
        path = self.resolve(raw_path)
        if not path.exists():
            raise FileNotFoundError(f"no such file: {raw_path}")
        if not path.is_file():
            raise ValueError(f"not a file: {raw_path}")
        try:
            text = self._read_bytes(path).decode("utf-8")
        except UnicodeDecodeError:
            raise BinaryFileError(
                f"file appears binary, refusing to read: {self.relative(path)}"
            )
        return {
            "path": self.relative(path),
            "content": text,
            "bytes": len(text.encode("utf-8")),
            "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
        }

    def list_dir(self, raw_path: str = ".", max_entries: int = 200) -> dict:
        path = self.resolve(raw_path)
        if not path.exists():
            raise FileNotFoundError(f"no such directory: {raw_path}")
        if not path.is_dir():
            raise ValueError(f"not a directory: {raw_path}")
        max_entries = max(1, min(1000, int(max_entries)))
        entries = []
        for entry in sorted(path.iterdir(), key=lambda e: e.name):
            if _is_protected_name(entry.name) or entry.name in _PROTECTED_PARTS:
                continue
            entries.append(
                {
                    "name": entry.name,
                    "path": self.relative(entry),
                    "kind": "dir" if entry.is_dir() else "file",
                }
            )
            if len(entries) >= max_entries:
                break
        return {"path": self.relative(path), "entries": entries}

    def search(self, query: str, raw_path: str = ".") -> dict:
        """Full-text grep over safe files (coordinator decision: this
        read-only grep is core to Arden's memory function). Protected
        dirs are pruned from the walk; oversized and binary files are
        skipped; match text is truncated to 500 chars."""
        base = self.resolve(raw_path)
        if not base.exists():
            raise FileNotFoundError(f"no such path: {raw_path}")
        matches = []
        if base.is_file():
            candidates = [base]
        else:
            candidates = []
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d not in _PROTECTED_PARTS and not _is_protected_name(d)
                ]
                for name in filenames:
                    if _is_protected_name(name):
                        continue
                    candidates.append(Path(dirpath) / name)
        for path in sorted(candidates):
            if len(matches) >= self.max_search_results:
                break
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if len(data) > self.max_read_bytes or self._looks_binary(data[:2048]):
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if query in line:
                    matches.append(
                        {
                            "path": self.relative(path),
                            "line": lineno,
                            "text": line[:500],
                        }
                    )
                    if len(matches) >= self.max_search_results:
                        break
        return {"query": query, "matches": matches}

    # ---- diff + write -----------------------------------------------------

    def diff_preview(self, raw_path: str, new_content: str):
        """Unified diff from current content to proposed content (§3.2).

        Returns (diff_text, base_hash, is_new). ``base_hash`` is the
        sha256 of the current file bytes (None for a new file); the
        approve step re-checks it so a write can never silently
        clobber a concurrent edit.
        """
        path = self.resolve(raw_path, for_write=True)
        rel = self.relative(path)
        if path.exists():
            if not path.is_file():
                raise ValueError(f"not a file: {raw_path}")
            current = self._read_bytes(path)
            try:
                old_text = current.decode("utf-8")
            except UnicodeDecodeError:
                raise BinaryFileError(
                    f"existing file appears binary, refusing to overwrite: {rel}"
                )
            base_hash = _sha256(current)
            is_new = False
        else:
            old_text = ""
            base_hash = None
            is_new = True
        diff_lines = difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
        diff = "".join(diff_lines)
        if not diff:
            diff = f"--- a/{rel}\n+++ b/{rel}\n(no changes)\n"
        if len(diff) > self.max_tool_output_chars:
            diff = diff[: self.max_tool_output_chars] + "\n…(diff truncated)"
        return diff, base_hash, is_new

    def check_base(self, raw_path: str, base_hash: str | None):
        """Re-verify the previewed base at approve time (§3.2).

        Returns (True, "") when the file is unchanged since the
        preview, else (False, reason). A new file must still not
        exist; an existing file must still hash the same.
        """
        path = self.resolve(raw_path, for_write=True)
        if base_hash is None:
            if path.exists():
                return False, (
                    f"file {self.relative(path)} was created after the diff "
                    "preview — re-request approval"
                )
            return True, ""
        if not path.exists():
            return False, (
                f"file {self.relative(path)} was deleted after the diff "
                "preview — re-request approval"
            )
        current = path.read_bytes()
        if _sha256(current) != base_hash:
            return False, (
                f"file {self.relative(path)} changed after the diff preview "
                "— re-request approval"
            )
        return True, ""

    def write_text(
        self,
        raw_path: str,
        content: str,
        expected_base_hash: str | None = None,
    ) -> dict:
        """Create/overwrite a file, with a timestamped .bak backup of
        the previous content (§3.2). Refuses when the current content
        no longer matches ``expected_base_hash``."""
        path = self.resolve(raw_path, for_write=True)
        rel = self.relative(path)
        if expected_base_hash is not None:
            ok, reason = self.check_base(raw_path, expected_base_hash)
            if not ok:
                raise BaseMismatchError(reason)
        backup = None
        if path.exists():
            if not path.is_file():
                raise ValueError(f"not a file: {raw_path}")
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = path.with_name(f"{path.name}.bak_{stamp}")
            counter = 2
            while backup_path.exists():
                backup_path = path.with_name(f"{path.name}.bak_{stamp}-{counter}")
                counter += 1
            backup_path.write_bytes(path.read_bytes())
            backup = self.relative(backup_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {
            "path": rel,
            "bytes": len(content.encode("utf-8")),
            "lines": content.count("\n") + (1 if content and not content.endswith("\n") else 0),
            "backup": backup,
        }
