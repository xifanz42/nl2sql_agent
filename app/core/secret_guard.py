"""Fail-closed secret detection and redaction for ingested documents.

The guard runs after text extraction but before chunking/embedding, so a
credential never reaches chunks, the FAISS index, the KB cache, or a later LLM
prompt. Detection returns rule *names* only -- never the matched value -- so
callers can audit and log without leaking the secret.

Text-like documents are redacted in place (the secret span becomes
``[REDACTED]``) and re-scanned; if anything still matches, ingestion fails.
Containers (PDF/DOCX/...) cannot be redacted safely and are rejected whole when
any secret is found.

Regexes are intentionally conservative: they target credential-shaped strings
(env-style assignments, PEM headers, provider tokens, credentialed URLs, JWTs),
not the bare words "key" or "API", so ordinary prose is not flagged.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

#: Bound on how many raw bytes are inspected. Mirrors the document-level
#: extracted-text limit so a huge (or binary) file cannot turn scanning into an
#: unbounded read.
MAX_SCAN_BYTES = 1_000_000

#: Placeholder substituted for a redacted secret. Rule names are deliberately
#: absent so they never reach chunk/KB/prompt text.
REDACTION_PLACEHOLDER = "[REDACTED]"
REDACTED_PRIVATE_KEY = "[REDACTED PRIVATE KEY]"

#: Container formats whose extracted text cannot be safely rewritten in place.
BINARY_DOCUMENT_EXTENSIONS = frozenset(
    {".pdf", ".docx", ".xlsx", ".pptx", ".odt", ".ods", ".epub"}
)

_ASSIGNMENT_KEY = (
    r"(?:[A-Z0-9_]*(?:API[_-]?KEY|SECRET[_-]?KEY|ACCESS[_-]?TOKEN|"
    r"AUTH[_-]?TOKEN|CLIENT[_-]?SECRET|PRIVATE[_-]?KEY|PASSWORD)|"
    r"WQB[A-Z0-9_]*KEY|BRAIN[A-Z0-9_]*KEY)"
)

_ASSIGNMENT_RE = re.compile(
    # Line start (env/YAML/TOML), or a JSON object key after `{`/`,`.
    r"(?:^\s*(?:export\s+)?|\{\s*|,\s*)"
    r"['\"]?"
    + _ASSIGNMENT_KEY
    + r"['\"]?\s*[:=]\s*"
    # Preserve the key, separator and any surrounding quotes; the value group
    # is what gets replaced. A complete `[REDACTED]`/`[REDACTED PRIVATE KEY]`
    # token is excluded so a re-scan does not re-flag the placeholder, while a
    # real value that merely starts with that text is still detected.
    r"(?P<quote>['\"]?)(?P<value>"
    r"(?!\[REDACTED\](?![A-Za-z0-9_])|\[REDACTED PRIVATE KEY\](?![A-Za-z0-9_]))"
    r"[^\s'\"]{4,})(?P=quote)",
    re.IGNORECASE | re.MULTILINE,
)

_PRIVATE_KEY_HEADER_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE
)
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)

# Keeps the scheme and the host/db suffix; only the userinfo is replaced.
_CONNECTION_REDACT_RE = re.compile(
    r"(?P<scheme>\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://)"
    r"[^\s:/@]*:[^\s/@]+@",
    re.IGNORECASE,
)

_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("credential_assignment", _ASSIGNMENT_RE),
    ("private_key", _PRIVATE_KEY_HEADER_RE),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")),
    (
        "github_token",
        re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    ("aws_access_key_id", re.compile(r"\bAKIA[A-Z0-9]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "connection_string",
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://"
            r"[^\s:/@]*:[^\s/@]+@",
            re.IGNORECASE,
        ),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
    ),
)

_RULE_PATTERNS = dict(_RULES)


class SecretDetected(RuntimeError):
    """A document matched a secret rule (or could not be redacted safely).

    The exception message and ``rules`` contain rule names only; the matched
    text is deliberately never stored on the exception.
    """

    def __init__(self, rules: Iterable[str]):
        self.rules = tuple(sorted(set(rules)))
        detail = f" ({', '.join(self.rules)})" if self.rules else ""
        super().__init__(f"document contains sensitive data{detail}")


@dataclass(frozen=True)
class RedactionResult:
    """Outcome of redacting one text document."""

    text: str
    rules: tuple[str, ...]
    count: int


def scan_text_for_secrets(text: str) -> list[str]:
    """Return the names of rules matching ``text`` (never the matched value)."""
    if not text:
        return []
    return [name for name, pattern in _RULES if pattern.search(text)]


def scan_raw_file_for_secrets(path: str, max_bytes: int = MAX_SCAN_BYTES) -> list[str]:
    """Scan a bounded raw byte read, ignoring decode errors.

    Used to distinguish secrets that live only in the raw bytes from ones the
    extractor also surfaced (and can therefore be redacted).
    """
    with open(path, "rb") as handle:
        raw = handle.read(max_bytes).decode("utf-8", errors="ignore")
    return scan_text_for_secrets(raw)


def scan_file_for_secrets(
    path: str, extracted_text: str, max_bytes: int = MAX_SCAN_BYTES
) -> list[str]:
    """Scan bounded raw bytes plus caller-extracted text.

    Raw bytes catch secrets in plain-text formats; extracted text catches those
    inside containers (PDF/DOCX/etc.) where the raw bytes are compressed or
    encoded. Returns rule names only.
    """
    rules = scan_raw_file_for_secrets(path, max_bytes)
    for name in scan_text_for_secrets(extracted_text):
        if name not in rules:
            rules.append(name)
    return rules


def _redact_assignment_value(match: re.Match[str]) -> str:
    """Keep the key/separator/quotes; replace only the value span."""
    value_start, value_end = match.span("value")
    base = match.start()
    whole = match.group(0)
    return (
        whole[: value_start - base]
        + REDACTION_PLACEHOLDER
        + whole[value_end - base :]
    )


def _redact_connection_userinfo(match: re.Match[str]) -> str:
    return f"{match.group('scheme')}{REDACTION_PLACEHOLDER}@"


def redact_text(text: str) -> RedactionResult:
    """Redact every detected secret span, then re-scan.

    Raises :class:`SecretDetected` if any rule still matches afterwards, so an
    imperfect rule can never let residual secret material through.
    """
    if not text:
        return RedactionResult(text="", rules=(), count=0)

    rules: list[str] = []
    count = 0

    def run(pattern: re.Pattern[str], replacement, rule: str) -> None:
        nonlocal text, count
        text, replacements = pattern.subn(replacement, text)
        if replacements:
            count += replacements
            rules.append(rule)

    # Private-key blocks first so their body (which may itself look like a
    # token) is removed before token rules run.
    run(_PRIVATE_KEY_BLOCK_RE, REDACTED_PRIVATE_KEY, "private_key")
    # An unterminated header means key material follows in text we cannot
    # bound safely. The header is the only marker the re-scan can see, so
    # replacing just it would let the body through: fail closed instead.
    if _PRIVATE_KEY_HEADER_RE.search(text):
        raise SecretDetected(["private_key"])
    run(_RULE_PATTERNS["credential_assignment"], _redact_assignment_value,
        "credential_assignment")
    for rule in (
        "openai_key",
        "github_token",
        "aws_access_key_id",
        "slack_token",
        "jwt",
    ):
        run(_RULE_PATTERNS[rule], REDACTION_PLACEHOLDER, rule)
    run(_CONNECTION_REDACT_RE, _redact_connection_userinfo, "connection_string")

    remaining = scan_text_for_secrets(text)
    if remaining:
        raise SecretDetected(remaining)
    return RedactionResult(
        text=text, rules=tuple(dict.fromkeys(rules)), count=count
    )
