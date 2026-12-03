"""Rebuild the RAG knowledge-base cache and its corpus fingerprint.

    python scripts/reindex_kb.py
    python scripts/reindex_kb.py --documents-dir data --kb-cache-dir kb_cache

No database or LLM is used. The embedding model is loaded locally by
``DocumentProcessor``; secret and parse failures are reported and skipped.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import PROJECT_ROOT  # noqa: E402
from app.core.corpus import _iter_document_files  # noqa: E402
from app.core.document_formats import CHUNKER_VERSION  # noqa: E402
from app.core.document_processor import DocumentParseError, DocumentProcessor  # noqa: E402
from app.core.kb_fingerprint import build_fingerprint  # noqa: E402
from app.core.knowledge_base import KnowledgeBase  # noqa: E402
from app.core.secret_guard import SecretDetected  # noqa: E402

_CACHE_FILES = ("kb_data.pkl", "kb_faiss.index", "meta.json")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rebuild the RAG knowledge-base cache and fingerprint."
    )
    parser.add_argument(
        "--documents-dir",
        type=Path,
        default=PROJECT_ROOT / "data",
        help="corpus directory (default: PROJECT_ROOT/data)",
    )
    parser.add_argument(
        "--kb-cache-dir",
        type=Path,
        default=PROJECT_ROOT / "kb_cache",
        help="cache directory (default: PROJECT_ROOT/kb_cache)",
    )
    return parser


def _clear_cache(cache_dir: str) -> None:
    for name in _CACHE_FILES:
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(cache_dir, name))


def _fingerprint(documents_dir: str, processor: DocumentProcessor) -> dict:
    return build_fingerprint(
        _iter_document_files(documents_dir),
        root=documents_dir,
        embedding_model=processor.model_name,
        embedding_dim=processor.embedding_dim,
        chunker_version=CHUNKER_VERSION,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    documents_dir = str(args.documents_dir)
    cache_dir = str(args.kb_cache_dir)

    if not os.path.isdir(documents_dir):
        print(f"Documents directory not found: {documents_dir}")
        return 2

    os.makedirs(cache_dir, exist_ok=True)
    _clear_cache(cache_dir)

    processor = DocumentProcessor()
    kb = KnowledgeBase(cache_dir=cache_dir, embedding_dim=processor.embedding_dim)

    for file_path in _iter_document_files(documents_dir):
        display_name = os.path.basename(file_path)
        try:
            result = kb.add_document(
                file_path, processor, source_name=display_name
            )
        except SecretDetected as exc:
            print(
                f"Skipping {display_name}: sensitive data detected "
                f"({', '.join(exc.rules)})"
            )
            continue
        except DocumentParseError as exc:
            print(f"Skipping {display_name}: {exc}")
            continue
        print(result)

    save_result = kb.save(fingerprint=_fingerprint(documents_dir, processor))
    if save_result.startswith("Error"):
        print(save_result)
        return 1

    print(
        f"Reindexed {len(kb.chunks)} chunks from {documents_dir} "
        f"into {cache_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
