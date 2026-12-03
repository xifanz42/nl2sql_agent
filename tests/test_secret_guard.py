"""Secret-safe ingestion tests (Fix 23a, Point 1c).

Hermetic: fake processors/embedders only; no LLM, database, or Redis.
"""

import io
import logging

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.chatbot.nl2sql import NL2SQLChatbot
from app.core.document_processor import DocumentProcessor
from app.core.knowledge_base import KnowledgeBase
from app.core.secret_guard import (
    SecretDetected,
    redact_text,
    scan_file_for_secrets,
    scan_raw_file_for_secrets,
    scan_text_for_secrets,
)

SECRET_VALUE = "supersecretvalue123"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        (f"sk-{SECRET_VALUE}", "openai_key"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----",
         "private_key"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----", "private_key"),
        ("SILICON_FLOW_API_KEY=abcd1234", "credential_assignment"),
        ("API_KEY=abcd1234", "credential_assignment"),
        ("SECRET_KEY=abcd1234", "credential_assignment"),
        ("ACCESS_TOKEN=abcd1234", "credential_assignment"),
        ("PASSWORD=hunter2pass", "credential_assignment"),
        ("WQB_API_KEY=abcd1234", "credential_assignment"),
        ("BRAIN_KEY=abcd1234", "credential_assignment"),
        ('{"api_key": "abcd1234"}', "credential_assignment"),
        ('{"password": "hunter2pass"}', "credential_assignment"),
        ('"client_secret": "abcd1234"', "credential_assignment"),
        ("api_key: abcd1234", "credential_assignment"),
        ("api-key: abcd1234", "credential_assignment"),
        ('{"apiKey": "abcd1234"}', "credential_assignment"),
        ("accessToken: abcd1234", "credential_assignment"),
        ("access_token: abcd1234", "credential_assignment"),
        ("WQB_API_KEY: abcd1234", "credential_assignment"),
        ("postgresql://user:pass@localhost/db", "connection_string"),
        ("postgres://user:pass@db.example.com:5432/x", "connection_string"),
        ("redis://:pass@localhost:6379/0", "connection_string"),
        ("ghp_" + "a" * 36, "github_token"),
        ("github_pat_" + "a" * 30, "github_token"),
        ("AKIAABCDEFGHIJKLMNOP", "aws_access_key_id"),
        ("xoxb-1234567890-abcdef", "slack_token"),
        (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl",
            "jwt",
        ),
    ],
)
def test_secret_shapes_are_rejected(text, rule):
    assert rule in scan_text_for_secrets(text)


@pytest.mark.parametrize(
    "text",
    [
        "key metrics improved this quarter",
        "API documentation is available online",
        "The password is required for access.",
        "Our secret sauce is a better index",
        "The token bucket algorithm limits bursts",
        '{"key_metrics": 42}',
        "key_metrics: 42",
        "api_documentation: available",
        "redis://localhost:6379/0",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0",  # only two segments
    ],
)
def test_benign_prose_is_not_flagged(text):
    assert scan_text_for_secrets(text) == []


def test_redacts_assignment_value_and_keeps_surrounding_text():
    original = "Intro line\nAPI_KEY=plainsecret123\nOutro line"

    result = redact_text(original)

    assert result.count == 1
    assert result.rules == ("credential_assignment",)
    assert "API_KEY=[REDACTED]" in result.text
    assert "plainsecret123" not in result.text
    assert "Intro line" in result.text
    assert "Outro line" in result.text
    assert scan_text_for_secrets(result.text) == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            '{"api_key": "jsonsecret123", "keep": 1}',
            '{"api_key": "[REDACTED]", "keep": 1}',
        ),
        ("password: yamlsecret123", "password: [REDACTED]"),
        ("SECRET_KEY=inisecret123", "SECRET_KEY=[REDACTED]"),
    ],
)
def test_redacts_structured_assignment_values(source, expected):
    result = redact_text(source)

    assert expected in result.text
    assert result.count == 1
    assert "secret123" not in result.text
    assert scan_text_for_secrets(result.text) == []


def test_redacts_whole_private_key_block():
    pem = (
        "before\n-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEsecretmaterial\n"
        "-----END RSA PRIVATE KEY-----\nafter"
    )

    result = redact_text(pem)

    assert result.text == "before\n[REDACTED PRIVATE KEY]\nafter"
    assert "MIIEsecretmaterial" not in result.text
    assert result.rules == ("private_key",)
    assert scan_text_for_secrets(result.text) == []


def test_unterminated_private_key_header_fails_closed():
    body = "MIIEsecretkeymaterial"
    text = f"-----BEGIN RSA PRIVATE KEY-----\n{body}"

    with pytest.raises(SecretDetected) as excinfo:
        redact_text(text)

    assert excinfo.value.rules == ("private_key",)
    assert body not in str(excinfo.value)
    assert "BEGIN" not in str(excinfo.value)


def test_redacts_connection_userinfo_but_keeps_scheme_and_host():
    result = redact_text("postgresql://alice:s3cretpass@db.example.com:5432/app")

    assert result.text == "postgresql://[REDACTED]@db.example.com:5432/app"
    assert "s3cretpass" not in result.text
    assert result.rules == ("connection_string",)
    assert result.count == 1
    assert scan_text_for_secrets(result.text) == []


def test_redacts_multiple_secret_kinds():
    original = (
        "API_KEY=abc12345\n"
        "sk-abcdefghijklmnop1234\n"
        "postgresql://u:p@host/db\n"
    )

    result = redact_text(original)

    assert result.count == 3
    assert set(result.rules) == {
        "credential_assignment",
        "openai_key",
        "connection_string",
    }
    assert "abc12345" not in result.text
    assert "sk-abcdefghijklmnop1234" not in result.text
    assert "u:p" not in result.text
    assert scan_text_for_secrets(result.text) == []


def test_value_merely_prefixed_like_placeholder_is_still_detected():
    # Only a *complete* placeholder token is exempt; a secret that starts with
    # the same text must not slip through the re-scan.
    assert "credential_assignment" in scan_text_for_secrets(
        "API_KEY=[REDACTEDXYZ123"
    )
    result = redact_text("API_KEY=[REDACTEDXYZ123")
    assert result.text == "API_KEY=[REDACTED]"
    assert scan_text_for_secrets(result.text) == []


def test_scan_raw_file_reports_secrets_without_extracted_text(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text(f"sk-{SECRET_VALUE}", encoding="utf-8")

    assert "openai_key" in scan_raw_file_for_secrets(path)
    assert scan_text_for_secrets("benign extracted text") == []


def test_rules_never_include_the_matched_value():
    rules = scan_text_for_secrets(f"API_KEY={SECRET_VALUE}")
    assert rules == ["credential_assignment"]
    assert SECRET_VALUE not in " ".join(rules)


def test_file_scan_reads_raw_bytes_beyond_extracted_text(tmp_path):
    path = tmp_path / "notes.md"
    path.write_text(f"sk-{SECRET_VALUE}", encoding="utf-8")

    # Extracted text is benign; the raw byte read must still catch the key.
    assert "openai_key" in scan_file_for_secrets(path, "harmless extracted text")


class _FakeProcessor:
    def __init__(self, text):
        self.text = text
        self.chunks_requested = False

    def process_document(self, file_path, source_name=None):
        return self.text

    def create_chunks(self, text):
        self.chunks_requested = True
        return [text]

    def create_embeddings(self, chunks):
        return np.ones((len(chunks), 2), dtype="float32")


def test_knowledge_base_redacts_text_before_chunking(tmp_path):
    cache_dir = tmp_path / "cache"
    file_path = tmp_path / "notes.md"
    original = f"API_KEY={SECRET_VALUE}\nbenign tail"
    file_path.write_text(original, encoding="utf-8")

    kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    processor = _FakeProcessor(original)

    message = kb.add_document(str(file_path), processor)

    assert "(redacted 1 secrets)" in message
    assert message.redacted_count == 1
    assert kb.index.ntotal == 1
    stored = " ".join(kb.chunks)
    assert "API_KEY=[REDACTED]" in stored
    assert SECRET_VALUE not in stored
    assert "benign tail" in stored

    # Nothing in the persisted cache carries the secret.
    kb.save()
    for artifact in cache_dir.iterdir():
        assert SECRET_VALUE.encode() not in artifact.read_bytes()


@pytest.mark.parametrize("extension", [".docx", ".pdf"])
def test_knowledge_base_rejects_binary_secret_without_mutating_state(
    tmp_path, extension
):
    cache_dir = tmp_path / "cache"
    file_path = tmp_path / f"notes{extension}"
    file_path.write_text(f"API_KEY={SECRET_VALUE}", encoding="utf-8")

    kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    processor = _FakeProcessor(f"API_KEY={SECRET_VALUE}")

    with pytest.raises(SecretDetected) as excinfo:
        kb.add_document(str(file_path), processor)

    assert excinfo.value.rules == ("credential_assignment",)
    assert SECRET_VALUE not in str(excinfo.value)
    assert kb.chunks == []
    assert kb.chunk_metadata == []
    assert kb.index.ntotal == 0
    assert processor.chunks_requested is False
    # No cache artifacts written.
    assert list(cache_dir.iterdir()) == []


def test_knowledge_base_rejects_raw_only_secret(tmp_path):
    cache_dir = tmp_path / "cache"
    file_path = tmp_path / "notes.md"
    file_path.write_text(f"sk-{SECRET_VALUE}", encoding="utf-8")

    kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)
    # The extractor surfaces nothing, so the secret lives only in raw bytes and
    # cannot be redacted safely.
    processor = _FakeProcessor("benign extracted text")

    with pytest.raises(SecretDetected) as excinfo:
        kb.add_document(str(file_path), processor)

    assert "openai_key" in excinfo.value.rules
    assert SECRET_VALUE not in str(excinfo.value)
    assert kb.index.ntotal == 0
    assert processor.chunks_requested is False
    assert list(cache_dir.iterdir()) == []


class _TextProcessor:
    def process_document(self, file_path, source_name=None):
        from pathlib import Path

        return Path(file_path).read_text(encoding="utf-8", errors="replace")

    def create_chunks(self, text):
        return [text]

    def create_embeddings(self, chunks):
        return np.ones((len(chunks), 2), dtype="float32")


class _SecretCheckingChatbot:
    def __init__(self, cache_dir):
        self.processor = _TextProcessor()
        self.kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)

    def add_document(self, file_path, source_name=None):
        return self.kb.add_document(
            file_path, self.processor, source_name=source_name
        )


def test_api_text_redaction_returns_200_and_keeps_original_upload(tmp_path, caplog):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    chatbot = _SecretCheckingChatbot(tmp_path / "cache")
    client = TestClient(create_app(chatbot=chatbot, documents_dir=uploads))
    body = f"API_KEY={SECRET_VALUE}\nbenign tail".encode()

    with caplog.at_level(logging.WARNING), client:
        response = client.post(
            "/api/v1/documents",
            files={"file": ("notes.md", body, "text/markdown")},
        )

    assert response.status_code == 200
    payload = response.json()
    assert "(redacted 1 secrets)" in payload["message"]
    assert payload["redacted_count"] == 1
    assert SECRET_VALUE not in response.text

    stored_chunks = " ".join(chatbot.kb.chunks)
    assert "API_KEY=[REDACTED]" in stored_chunks
    assert SECRET_VALUE not in stored_chunks
    assert "benign tail" in stored_chunks

    # Decision: the original text upload is retained in the restricted dir.
    uploads_on_disk = list(uploads.iterdir())
    assert len(uploads_on_disk) == 1
    assert uploads_on_disk[0].read_bytes() == body
    assert SECRET_VALUE not in caplog.text


def _docx_with_secret(secret: str) -> bytes:
    import docx

    document = docx.Document()
    document.add_paragraph(f"API_KEY={secret}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class _ParsingChatbot:
    """Parses with the real document processor, stores chunks in a tmp KB."""

    def __init__(self, cache_dir):
        self.processor = DocumentProcessor.__new__(DocumentProcessor)
        self.kb = KnowledgeBase(cache_dir=str(cache_dir), embedding_dim=2)

    def add_document(self, file_path, source_name=None):
        return self.kb.add_document(
            file_path, self.processor, source_name=source_name
        )


def test_api_binary_secret_is_400_and_cleaned_up(tmp_path, caplog):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    chatbot = _ParsingChatbot(tmp_path / "cache")
    client = TestClient(create_app(chatbot=chatbot, documents_dir=uploads))

    with caplog.at_level(logging.WARNING), client:
        response = client.post(
            "/api/v1/documents",
            files={
                "file": (
                    "notes.docx",
                    _docx_with_secret(SECRET_VALUE),
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document",
                )
            },
        )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "document contains sensitive data",
        "code": "secret_detected",
        "rules": ["credential_assignment"],
    }
    assert SECRET_VALUE not in response.text
    assert list(uploads.iterdir()) == []
    assert chatbot.kb.index.ntotal == 0
    assert SECRET_VALUE not in caplog.text
    assert "credential_assignment" in caplog.text


class _RejectingChatbot:
    def __init__(self, error):
        self.error = error

    def add_document(self, file_path, source_name=None):
        raise self.error


def test_api_secret_rejection_is_structured_with_sorted_rules(tmp_path, caplog):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    chatbot = _RejectingChatbot(SecretDetected(["private_key", "openai_key"]))
    client = TestClient(create_app(chatbot=chatbot, documents_dir=uploads))

    with caplog.at_level(logging.WARNING), client:
        response = client.post(
            "/api/v1/documents",
            files={
                "file": (
                    "notes.md",
                    f"harmless {SECRET_VALUE}".encode(),
                    "text/markdown",
                )
            },
        )

    assert response.status_code == 400
    assert response.json() == {
        "detail": "document contains sensitive data",
        "code": "secret_detected",
        "rules": ["openai_key", "private_key"],
    }
    assert SECRET_VALUE not in response.text
    assert SECRET_VALUE not in caplog.text
    assert list(uploads.iterdir()) == []


class _RecordingKB:
    def __init__(self):
        self.added = []

    def add_document(self, file_path, doc_processor):
        import os

        if os.path.basename(file_path) == "z_bad.md":
            raise SecretDetected(["openai_key"])
        self.added.append(os.path.basename(file_path))
        return "ok"


class _DummyChatbot:
    pass


def test_process_documents_skips_secret_and_continues(tmp_path, caplog):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a_good.md").write_text("safe content", encoding="utf-8")
    (corpus / "z_bad.md").write_text(f"sk-{SECRET_VALUE}", encoding="utf-8")

    dummy = _DummyChatbot()
    dummy.knowledge_base = _RecordingKB()
    dummy.doc_processor = object()

    with caplog.at_level(logging.WARNING):
        NL2SQLChatbot._process_documents(dummy, str(corpus))

    assert dummy.knowledge_base.added == ["a_good.md"]
    assert "z_bad.md" in caplog.text
    assert "openai_key" in caplog.text
    assert SECRET_VALUE not in caplog.text


def test_chatbot_add_document_propagates_and_does_not_save(tmp_path):
    class _RaisingKB:
        def add_document(self, *args, **kwargs):
            raise SecretDetected(["private_key"])

        def save(self):
            raise AssertionError("cache save must not run after a secret hit")

    dummy = _DummyChatbot()
    dummy.knowledge_base = _RaisingKB()
    dummy.doc_processor = object()

    with pytest.raises(SecretDetected):
        NL2SQLChatbot.add_document(dummy, str(tmp_path / "notes.md"))
