"""KB cache fingerprinting and reindex CLI tests (Fix 23a, Point 2).

Hermetic: no embedding model, database, LLM, or Redis.
"""

import json
from pathlib import Path

import faiss
import numpy as np
import pytest

from app import PROJECT_ROOT
from app.chatbot.nl2sql import NL2SQLChatbot
from app.core.corpus import _iter_document_files
from app.core.document_formats import CHUNKER_VERSION
from app.core.kb_fingerprint import (
    SCHEMA_VERSION,
    build_fingerprint,
    fingerprint_matches,
)
from app.core.knowledge_base import KnowledgeBase
from scripts import reindex_kb


def _corpus(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("alpha", encoding="utf-8")
    (docs / "b.txt").write_text("beta", encoding="utf-8")
    return docs


def _fp(docs, *, model="fake-model", dim=2, chunker=CHUNKER_VERSION):
    return build_fingerprint(
        _iter_document_files(str(docs)),
        root=str(docs),
        embedding_model=model,
        embedding_dim=dim,
        chunker_version=chunker,
    )


def _seed_kb(cache_dir):
    kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    kb.chunks = ["alpha chunk"]
    kb.chunk_metadata = [{"source": "a.md", "index": 0, "type": ".md"}]
    vectors = np.array([[1.0, 0.0]], dtype="float32")
    faiss.normalize_L2(vectors)
    kb.index = faiss.IndexFlatIP(2)
    kb.index.add(vectors)
    return kb


def test_fingerprint_is_stable_and_order_independent(tmp_path):
    docs = _corpus(tmp_path)

    first = _fp(docs)
    second = _fp(docs)
    reversed_paths = build_fingerprint(
        list(reversed(_iter_document_files(str(docs)))),
        root=str(docs),
        embedding_model="fake-model",
        embedding_dim=2,
        chunker_version=CHUNKER_VERSION,
    )

    assert first == second == reversed_paths
    assert first["schema_version"] == SCHEMA_VERSION
    assert [entry["path"] for entry in first["files"]] == ["a.md", "b.txt"]
    assert all(len(entry["sha256"]) == 64 for entry in first["files"])


def test_fingerprint_changes_with_content(tmp_path):
    docs = _corpus(tmp_path)
    before = _fp(docs)

    (docs / "a.md").write_text("changed", encoding="utf-8")

    assert _fp(docs) != before


def test_fingerprint_changes_with_config(tmp_path):
    docs = _corpus(tmp_path)
    base = _fp(docs)

    assert _fp(docs, model="other-model") != base
    assert _fp(docs, dim=3) != base
    assert _fp(docs, chunker="2") != base


def test_fingerprint_matches_requires_exact_config_and_files(tmp_path):
    docs = _corpus(tmp_path)
    current = _fp(docs)

    assert fingerprint_matches(current, current)
    assert not fingerprint_matches(None, current)
    assert not fingerprint_matches({}, current)
    assert not fingerprint_matches(dict(current, embedding_dim=3), current)
    assert not fingerprint_matches(dict(current, files=[]), current)


def test_save_writes_meta_atomically_and_load_accepts_match(tmp_path):
    docs = _corpus(tmp_path)
    fingerprint = _fp(docs)
    cache_dir = tmp_path / "cache"

    kb = _seed_kb(cache_dir)
    assert kb.save(fingerprint=fingerprint).startswith("Saved")

    meta_path = cache_dir / "meta.json"
    assert json.loads(meta_path.read_text(encoding="utf-8")) == fingerprint
    # The temp file used for the atomic replace is cleaned up.
    assert list(cache_dir.glob("meta.json.tmp*")) == []

    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    assert loaded.load(expected_fingerprint=fingerprint).startswith("Loaded")
    assert loaded.chunks == ["alpha chunk"]
    assert loaded.index.ntotal == 1


def test_load_without_expected_fingerprint_is_legacy_compatible(tmp_path):
    cache_dir = tmp_path / "cache"
    kb = _seed_kb(cache_dir)
    kb.save()  # no fingerprint -> no meta.json

    assert not (cache_dir / "meta.json").exists()
    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    assert loaded.load().startswith("Loaded")
    assert loaded.chunks == ["alpha chunk"]


def test_load_rejects_cache_without_meta_when_fingerprint_expected(tmp_path):
    docs = _corpus(tmp_path)
    cache_dir = tmp_path / "cache"
    _seed_kb(cache_dir).save()  # legacy cache, no meta

    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    result = loaded.load(expected_fingerprint=_fp(docs))

    assert "No cache" in result
    assert loaded.chunks == []
    assert loaded.index.ntotal == 0


def test_load_rejects_stale_meta(tmp_path):
    docs = _corpus(tmp_path)
    cache_dir = tmp_path / "cache"
    _seed_kb(cache_dir).save(fingerprint=_fp(docs))

    (docs / "a.md").write_text("changed", encoding="utf-8")
    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    result = loaded.load(expected_fingerprint=_fp(docs))

    assert "No cache" in result
    assert "stale" in result
    assert loaded.chunks == []
    assert loaded.index.ntotal == 0


def test_load_rejects_unreadable_meta(tmp_path):
    docs = _corpus(tmp_path)
    cache_dir = tmp_path / "cache"
    _seed_kb(cache_dir).save(fingerprint=_fp(docs))
    (cache_dir / "meta.json").write_text("not json", encoding="utf-8")

    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    result = loaded.load(expected_fingerprint=_fp(docs))

    assert "No cache" in result
    assert loaded.chunks == []


def test_chatbot_fingerprint_uses_processor_config(tmp_path):
    docs = _corpus(tmp_path)

    class _Processor:
        model_name = "fake-model"
        embedding_dim = 7

    class _Dummy:
        doc_processor = _Processor()

    fingerprint = NL2SQLChatbot._corpus_fingerprint(_Dummy(), str(docs))

    assert fingerprint["embedding_model"] == "fake-model"
    assert fingerprint["embedding_dim"] == 7
    assert fingerprint["chunker_version"] == CHUNKER_VERSION
    assert [entry["path"] for entry in fingerprint["files"]] == ["a.md", "b.txt"]


def test_reindex_parser_help(capsys):
    with pytest.raises(SystemExit) as excinfo:
        reindex_kb.main(["--help"])

    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--documents-dir" in out
    assert "--kb-cache-dir" in out


def test_reindex_parser_defaults():
    args = reindex_kb._build_parser().parse_args([])

    assert args.documents_dir == PROJECT_ROOT / "data"
    assert args.kb_cache_dir == PROJECT_ROOT / "kb_cache"


class _FakeProcessor:
    model_name = "fake-model"
    embedding_dim = 2

    def process_document(self, file_path, source_name=None):
        return Path(file_path).read_text(encoding="utf-8", errors="replace")

    def create_chunks(self, text):
        return [text] if text else []

    def create_embeddings(self, chunks):
        return np.ones((len(chunks), 2), dtype="float32")


def test_reindex_rebuilds_cache_and_skips_secret_documents(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("hello", encoding="utf-8")
    # A container with a secret is rejected wholesale (text docs are redacted).
    (docs / "bad.docx").write_text("sk-" + "x" * 20, encoding="utf-8")
    cache_dir = tmp_path / "cache"

    monkeypatch.setattr(reindex_kb, "DocumentProcessor", _FakeProcessor)

    code = reindex_kb.main(
        ["--documents-dir", str(docs), "--kb-cache-dir", str(cache_dir)]
    )

    assert code == 0
    meta = json.loads((cache_dir / "meta.json").read_text(encoding="utf-8"))
    assert [entry["path"] for entry in meta["files"]] == ["a.md", "bad.docx"]

    loaded = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    assert loaded.load(expected_fingerprint=meta).startswith("Loaded")
    assert len(loaded.chunks) == 1  # bad.md was skipped by the secret guard
