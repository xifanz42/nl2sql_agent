"""Safe corpus enumeration shared by the chatbot and the reindex script.

Deliberately dependency-light (stdlib plus the extension whitelist): importing
this module must not pull in the database, LLM, or embedding stack.
"""

from __future__ import annotations

import os
from collections import Counter

from app.core.document_formats import SUPPORTED_DOCUMENT_EXTENSIONS

# Directories that never contain corpus documents. Hidden names (leading dot)
# are excluded separately, which already covers `.git` and `.venv`; the
# explicit entries keep the intent readable and catch the non-hidden ones.
_SKIP_DIR_NAMES = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", "kb_cache", "eval_results"}
)


def _is_secret_name(name: str) -> bool:
    """Whether a file name looks like it could hold credentials.

    Matched case-insensitively so a corpus copied from another platform cannot
    smuggle in a secret via casing (`.ENV`, `ID_RSA`, `Server.PEM`).
    """
    lowered = name.lower()
    return (
        lowered == ".env"
        or lowered.startswith(".env.")
        or lowered.startswith("id_rsa")
        or lowered.startswith("id_ed25519")
        or lowered.endswith(".pem")
        or lowered.endswith(".key")
        or "credential" in lowered
        or "secret" in lowered
        or lowered == "user_config.json"
    )


def _skip_dir(name: str) -> bool:
    return name.startswith(".") or name in _SKIP_DIR_NAMES


def _iter_document_files(
    documents_dir: str, skipped: Counter | None = None
) -> list[str]:
    """Return a deterministic, sorted list of ingestible document paths.

    Walks the corpus recursively and excludes hidden files/directories, known
    build/cache directories, secret-looking names, and unsupported extensions.
    When ``skipped`` is provided, it is updated with per-reason exclusion counts
    (``"symlink"``, ``"secret"``, ``"hidden"``, ``"unsupported"``) so the caller
    can report a single concise summary.

    Symlinks are rejected strictly, by entry, before their name or target is
    examined: the corpus is never asked to read through a link, and symlinked
    directories are never descended into. Nothing is resolved with
    ``realpath``/``resolve`` -- in-corpus links are not special-cased.
    """
    accepted = []
    # followlinks=False is explicit: defense in depth alongside the islink prune
    # below, so neither behaviour silently changes beneath us.
    for root, dirs, files in os.walk(os.fspath(documents_dir), followlinks=False):
        dirs[:] = [
            directory
            for directory in dirs
            if not _skip_dir(directory)
            and not os.path.islink(os.path.join(root, directory))
        ]
        for name in files:
            path = os.path.join(root, name)
            # Reject the link entry itself before any name/extension/secret
            # check: the target is never resolved or read.
            if os.path.islink(path):
                reason = "symlink"
            elif _is_secret_name(name):
                reason = "secret"
            elif name.startswith("."):
                reason = "hidden"
            elif os.path.splitext(name)[1].lower() not in SUPPORTED_DOCUMENT_EXTENSIONS:
                reason = "unsupported"
            else:
                reason = None

            if reason is None:
                accepted.append(path)
            elif skipped is not None:
                skipped[reason] += 1
    # One final sort keeps output deterministic regardless of os.walk order.
    return sorted(accepted)
