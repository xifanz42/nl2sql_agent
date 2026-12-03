"""Corpus enumeration, KB cache wiring, and runner flags (Fix 23a, Point 1).

Fast and hermetic: no embedding model, database, Redis, or LLM is touched.
"""

import os
from collections import Counter
from pathlib import Path

import pytest

import app.chatbot.nl2sql as nl2sql
from app.chatbot.nl2sql import _iter_document_files
from app.eval import runner


def _write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_symlink(target: Path | str, link: Path, *, directory: bool = False) -> None:
    """Create a symlink or skip the test where the platform cannot."""
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform dependent
        pytest.skip(f"symlinks unavailable on this platform: {exc}")


def test_nested_corpus_is_fully_enumerated(tmp_path):
    files = [
        _write(tmp_path / "root.md"),
        _write(tmp_path / "a" / "one.txt"),
        _write(tmp_path / "a" / "b" / "two.MD"),
        _write(tmp_path / "a" / "b" / "c" / "deep.txt"),
    ]

    assert _iter_document_files(str(tmp_path)) == sorted(str(path) for path in files)


def test_unsupported_hidden_and_secret_files_are_excluded(tmp_path):
    kept = [
        _write(tmp_path / "keep.md"),
        _write(tmp_path / "notes.txt"),
    ]

    # Unsupported extension.
    _write(tmp_path / "image.png")
    # Hidden file.
    _write(tmp_path / ".hidden.md")
    # Secret-looking names (case-insensitive).
    for name in (
        ".env",
        ".env.local",
        "id_rsa",
        "id_ed25519.pub",
        "server.pem",
        "tls.key",
        "app_credentials.md",
        "my_secret.txt",
        "user_config.json",
        "Server.PEM",
    ):
        _write(tmp_path / name)
    # Hidden and build/cache directories must not be descended into.
    for dirname in (
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "kb_cache",
        "eval_results",
        ".hidden_dir",
    ):
        _write(tmp_path / dirname / "inside.md")

    assert _iter_document_files(str(tmp_path)) == sorted(str(path) for path in kept)


def test_ordering_is_deterministic(tmp_path):
    for name in ("z.md", "a.md", "m/x.txt"):
        _write(tmp_path / name)

    first = _iter_document_files(str(tmp_path))
    second = _iter_document_files(str(tmp_path))

    assert first == second == sorted(first)


def test_skip_counts_are_reported(tmp_path):
    _write(tmp_path / "keep.md")
    _write(tmp_path / "image.png")
    _write(tmp_path / ".env")

    counts: Counter = Counter()
    _iter_document_files(str(tmp_path), skipped=counts)

    assert counts["unsupported"] == 1
    assert counts["secret"] == 1
    assert "hidden" not in counts


def test_symlink_to_secret_file_is_rejected(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _write(corpus / "secret.md", "API_KEY=leaked")
    link = corpus / "symlink_to_secret.md"
    _make_symlink("secret.md", link)

    counts: Counter = Counter()
    result = _iter_document_files(str(corpus), skipped=counts)

    assert str(link) not in result
    # The link is classified as a symlink, not merely by its secret-ish name.
    assert counts["symlink"] == 1


def test_symlink_with_supported_name_to_any_target_is_rejected(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    outside = _write(tmp_path / "outside.png", "not a document")
    link = corpus / "innocent.md"
    _make_symlink(outside, link)

    # Name and extension look ingestible; the link entry itself is still refused.
    assert _iter_document_files(str(corpus)) == []


def test_symlinked_directory_is_not_descended(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    outside_dir = tmp_path / "outside_dir"
    _write(outside_dir / "hidden_target.md", "target")
    _make_symlink(outside_dir, corpus / "linked_dir", directory=True)
    real = _write(corpus / "real.md")

    assert _iter_document_files(str(corpus)) == [str(real)]


def test_symlink_counter_and_ordinary_files(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    ordinary = _write(corpus / "ordinary.md")
    target = _write(corpus / "target.txt")
    _make_symlink("target.txt", corpus / "alias.md")

    counts: Counter = Counter()
    result = _iter_document_files(str(corpus), skipped=counts)

    assert result == sorted([str(ordinary), str(target)])
    assert counts["symlink"] == 1


def test_load_chatbot_forwards_both_directories(monkeypatch, tmp_path):
    captured = {}

    class FakeChatbot:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(nl2sql, "NL2SQLChatbot", FakeChatbot)

    documents_dir = str(tmp_path / "docs")
    kb_cache_dir = str(tmp_path / "cache")
    runner._load_chatbot(documents_dir=documents_dir, kb_cache_dir=kb_cache_dir)

    assert captured == {
        "documents_dir": documents_dir,
        "kb_cache_dir": kb_cache_dir,
    }


def test_parser_accepts_both_directory_flags(tmp_path):
    args = runner._build_parser().parse_args(
        [
            "--system",
            "direct",
            "--documents-dir",
            str(tmp_path / "docs"),
            "--kb-cache-dir",
            str(tmp_path / "cache"),
        ]
    )

    assert args.documents_dir == tmp_path / "docs"
    assert args.kb_cache_dir == tmp_path / "cache"


def test_parser_defaults_are_unchanged():
    args = runner._build_parser().parse_args([])

    assert args.documents_dir is None
    assert args.kb_cache_dir is None
