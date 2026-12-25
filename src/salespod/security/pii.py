from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_EMAIL_PATTERN = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_SSN_PATTERN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_SECRET_PATTERN = re.compile(
    r"(?:"
    r"\bsk-[A-Za-z0-9_-]{16,}\b"
    r"|\bghp_[A-Za-z0-9]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}\b"
    r"|Bearer\s+[A-Za-z0-9._\-]{16,}"
    r")"
)
_PHONE_PATTERN = re.compile(
    r"(?<![0-9a-fA-F-])(?:\+?\d{1,3}[-.\s])?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?![0-9a-fA-F-])"
)
_CARD_CANDIDATE_PATTERN = re.compile(r"(?<![0-9a-fA-F-])(?:\d[ -]?){13,19}(?![0-9a-fA-F-])")

_HIGH_RISK_KINDS = frozenset({"ssn", "credit_card", "secret"})


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or len(set(digits)) == 1:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


@dataclass(frozen=True)
class PiiFinding:
    kind: str
    token: str
    high_risk: bool


@dataclass(frozen=True)
class PiiRedactionResult:
    masked_text: str
    findings: list[PiiFinding] = field(default_factory=list)

    @property
    def redacted_count(self) -> int:
        return len(self.findings)

    @property
    def kinds(self) -> list[str]:
        seen: list[str] = []
        for item in self.findings:
            if item.kind not in seen:
                seen.append(item.kind)
        return seen


class PiiMaskingSession:
    """Session-scoped reversible tokenizer for safe LLM egress and output restoration."""

    def __init__(self, *, restore_contacts: bool = True) -> None:
        self.restore_contacts = restore_contacts
        self._value_to_token: dict[tuple[str, str], str] = {}
        self._token_to_value: dict[str, tuple[str, str]] = {}
        self._counters: dict[str, int] = {}

    def mask(self, text: str, *, permanent_high_risk: bool = False) -> PiiRedactionResult:
        if not text:
            return PiiRedactionResult(masked_text=text)

        uuid_spans = [m.span() for m in _UUID_PATTERN.finditer(text)]
        findings: list[PiiFinding] = []
        masked = text

        def inside_uuid(start: int, end: int) -> bool:
            return any(u_start <= start and end <= u_end for u_start, u_end in uuid_spans)

        # Apply high-risk secrets/SSN/cards first, then contacts.
        def replace_matches(
            source: str,
            pattern: re.Pattern[str],
            kind: str,
            *,
            validator=None,
        ) -> str:
            nonlocal uuid_spans
            uuid_spans = [m.span() for m in _UUID_PATTERN.finditer(source)]
            parts: list[str] = []
            cursor = 0
            for match in pattern.finditer(source):
                start, end = match.span()
                raw = match.group(0)
                if inside_uuid(start, end):
                    continue
                if validator is not None and not validator(raw):
                    continue
                parts.append(source[cursor:start])
                token = self._register(kind, raw, permanent_high_risk=permanent_high_risk)
                findings.append(PiiFinding(kind=kind, token=token, high_risk=kind in _HIGH_RISK_KINDS))
                parts.append(token)
                cursor = end
            parts.append(source[cursor:])
            return "".join(parts)

        masked = replace_matches(masked, _SECRET_PATTERN, "secret")
        masked = replace_matches(masked, _SSN_PATTERN, "ssn")
        masked = replace_matches(
            masked,
            _CARD_CANDIDATE_PATTERN,
            "credit_card",
            validator=lambda raw: _luhn_valid(re.sub(r"\D", "", raw)),
        )
        masked = replace_matches(masked, _EMAIL_PATTERN, "email")
        masked = replace_matches(masked, _PHONE_PATTERN, "phone")

        return PiiRedactionResult(masked_text=masked, findings=findings)

    def restore(self, text: str) -> str:
        """Restore authorized contact tokens while keeping high-risk PII permanently redacted."""
        if not text:
            return text
        restored = text
        for token, (kind, original) in self._token_to_value.items():
            if token not in restored:
                continue
            if kind in _HIGH_RISK_KINDS:
                restored = restored.replace(token, f"[REDACTED_{kind.upper()}]")
            elif self.restore_contacts and kind in {"email", "phone"}:
                restored = restored.replace(token, original)
            else:
                restored = restored.replace(token, f"[REDACTED_{kind.upper()}]")
        return restored

    def _register(self, kind: str, raw: str, *, permanent_high_risk: bool) -> str:
        if permanent_high_risk and kind in _HIGH_RISK_KINDS:
            return f"[REDACTED_{kind.upper()}]"
        key = (kind, raw)
        if key in self._value_to_token:
            return self._value_to_token[key]
        index = self._counters.get(kind, 0) + 1
        self._counters[kind] = index
        token = f"<{kind.upper()}_{index}>"
        self._value_to_token[key] = token
        self._token_to_value[token] = (kind, raw)
        return token


class PiiGuardrail:
    """Stateless helper for masking strings and nested structures."""

    def redact_for_llm(
        self, text: str, *, session: PiiMaskingSession | None = None
    ) -> tuple[str, PiiRedactionResult]:
        active_session = session or PiiMaskingSession(restore_contacts=True)
        result = active_session.mask(text, permanent_high_risk=False)
        return result.masked_text, result

    def scrub_for_storage(self, text: str) -> PiiRedactionResult:
        """Permanently strip high-risk PII (SSN, payment cards, secrets) while preserving CRM emails."""
        if not text:
            return PiiRedactionResult(masked_text=text)
        session = PiiMaskingSession(restore_contacts=True)
        findings: list[PiiFinding] = []
        masked = text

        for pattern, kind, validator in (
            (_SECRET_PATTERN, "secret", None),
            (_SSN_PATTERN, "ssn", None),
            (
                _CARD_CANDIDATE_PATTERN,
                "credit_card",
                lambda raw: _luhn_valid(re.sub(r"\D", "", raw)),
            ),
        ):
            uuid_spans = [m.span() for m in _UUID_PATTERN.finditer(masked)]
            parts: list[str] = []
            cursor = 0
            for match in pattern.finditer(masked):
                start, end = match.span()
                raw = match.group(0)
                if any(u0 <= start and end <= u1 for u0, u1 in uuid_spans):
                    continue
                if validator is not None and not validator(raw):
                    continue
                parts.append(masked[cursor:start])
                token = f"[REDACTED_{kind.upper()}]"
                findings.append(PiiFinding(kind=kind, token=token, high_risk=True))
                parts.append(token)
                cursor = end
            parts.append(masked[cursor:])
            masked = "".join(parts)
        _ = session
        return PiiRedactionResult(masked_text=masked, findings=findings)

    def redact_dict(self, value: Any, *, mask_emails: bool = True) -> Any:
        """Recursively mask PII in dictionaries/lists (e.g. before writing AuditEvent)."""
        if isinstance(value, str):
            if mask_emails:
                return PiiMaskingSession(restore_contacts=False).mask(
                    value, permanent_high_risk=True
                ).masked_text
            return self.scrub_for_storage(value).masked_text
        if isinstance(value, list):
            return [self.redact_dict(item, mask_emails=mask_emails) for item in value]
        if isinstance(value, dict):
            return {
                str(k): self.redact_dict(v, mask_emails=mask_emails)
                for k, v in value.items()
            }
        return value
