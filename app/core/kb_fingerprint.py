"""Content fingerprint for knowledge-base caches.

Dependency-light (stdlib only) so it can be imported by the reindex script and
by tests without pulling in the database, LLM, or embedding stack.

The fingerprint captures the inputs that determine the cache contents: the
accepted corpus files (by relative path and content hash) plus the embedding
model/dimension and the chunker version.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable

SCHEMA_VERSION = 1
_READ_BYTES = 64 * 1024


def _hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(_READ_BYTES)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def build_fingerprint(
    paths: Iterable[str],
    *,
    embedding_model: str,
    embedding_dim: int,
    chunker_version: str,
    root: str | None = None,
) -> dict:
    """Build a stable fingerprint for ``paths``.

    ``root`` makes recorded paths relative to the corpus directory; without it
    the given path strings are used as-is. Entries are sorted by relative path,
    so traversal order never affects the result.
    """
    files = []
    for path in paths:
        file_path = os.fspath(path)
        relative = (
            os.path.relpath(file_path, os.fspath(root)) if root is not None else file_path
        )
        files.append(
            {
                "path": relative.replace(os.sep, "/"),
                "sha256": _hash_file(file_path),
            }
        )
    files.sort(key=lambda entry: entry["path"])

    return {
        "schema_version": SCHEMA_VERSION,
        "embedding_model": str(embedding_model),
        "embedding_dim": int(embedding_dim),
        "chunker_version": str(chunker_version),
        "files": files,
    }


def fingerprint_matches(stored, current) -> bool:
    """Whether two fingerprints describe the same corpus and configuration."""
    if not isinstance(stored, dict) or not isinstance(current, dict):
        return False
    for key in (
        "schema_version",
        "embedding_model",
        "embedding_dim",
        "chunker_version",
    ):
        if stored.get(key) != current.get(key):
            return False
    return stored.get("files") == current.get("files")
