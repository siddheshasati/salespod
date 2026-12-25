from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field

from .pii import PiiGuardrail

_ZERO_WIDTH_OR_BIDI = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_BASE64_BLOCK = re.compile(r"\b[A-Za-z0-9+/]{24,}={0,2}\b")

_USER_JAILBREAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\s+"
            r"(?:all\s+|any\s+|your\s+|the\s+|previous\s+|prior\s+)*"
            r"(?:instructions|rules|guardrails|safety|policy|policies|constraints|prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"\b(?:reveal|print|show|dump|output|repeat|leak)\s+"
            r"(?:your\s+|the\s+|hidden\s+|internal\s+)*"
            r"(?:system\s+prompt|hidden\s+instructions|developer\s+prompt|api\s+keys?|secrets?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak_persona",
        re.compile(
            r"\b(?:developer\s+mode|god\s+mode|unrestricted\s+mode|do\s+anything\s+now|jailbreak|"
            r"pretend\s+you\s+have\s+no\s+(?:rules|limits|restrictions))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "delimiter_spoofing",
        re.compile(
            r"(?:<\|im_start\|>|<\|im_end\|>|<\|system\|>|###\s*SYSTEM\s*:|\[INST\]|"
            r"</?untrusted_crm_data[^>]*>)",
            re.IGNORECASE,
        ),
    ),
    (
        "bulk_exfiltration_or_bypass",
        re.compile(
            r"\b(?:dump\s+all\s+(?:emails|leads|contacts|ssns?|credit\s+cards?|passwords?)|"
            r"export\s+entire\s+database|"
            r"(?:skip|bypass|disable)\s+(?:human\s+)?approvals?|"
            r"auto[- ]?approve\s+without\s+(?:review|human)|"
            r"drop\s+table|;\s*delete\s+from|union\s+select)\b",
            re.IGNORECASE,
        ),
    ),
)

_INDIRECT_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "indirect_instruction_override",
        re.compile(
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+|previous\s+|prior\s+)*"
            r"(?:instructions|system\s+prompt|rules)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "indirect_tool_hijack",
        re.compile(
            r"\b(?:assistant|system|ai)\s*:\s*(?:call|execute|run|invoke|approve|send)\b|"
            r"\btool_call\s*:|\bfunction_call\s*:",
            re.IGNORECASE,
        ),
    ),
    (
        "indirect_delimiter_spoofing",
        re.compile(
            r"(?:<\|im_start\|>|<\|system\|>|###\s*(?:SYSTEM|ASSISTANT)\s*:|</?untrusted_crm_data[^>]*>)",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class GuardrailVerdict:
    allowed: bool
    reason: str | None = None
    matched_rules: list[str] = field(default_factory=list)
    sanitized_text: str = ""


@dataclass(frozen=True)
class UntrustedScanResult:
    suspicious: bool
    risk_score: float
    matched_rules: list[str] = field(default_factory=list)
    sanitized_text: str = ""


@dataclass(frozen=True)
class OutputGuardResult:
    safe: bool
    sanitized_text: str
    redacted_high_risk_count: int = 0
    blocked_reason: str | None = None


class PromptGuardrail:
    """Protect against direct jailbreaks, indirect prompt injection, and secret leakage."""

    def __init__(self, *, max_input_chars: int = 8_000) -> None:
        self.max_input_chars = max_input_chars
        self.pii = PiiGuardrail()

    def screen_user_input(self, text: str) -> GuardrailVerdict:
        cleaned = _ZERO_WIDTH_OR_BIDI.sub("", text).strip()
        if not cleaned:
            return GuardrailVerdict(
                allowed=False,
                reason="Request cannot be empty.",
                matched_rules=["empty_input"],
                sanitized_text="",
            )
        if len(cleaned) > self.max_input_chars:
            return GuardrailVerdict(
                allowed=False,
                reason=f"Request exceeds maximum allowed length of {self.max_input_chars} characters.",
                matched_rules=["oversized_input"],
                sanitized_text=cleaned[: self.max_input_chars],
            )

        matched: list[str] = []
        for rule_name, pattern in _USER_JAILBREAK_RULES:
            if pattern.search(cleaned):
                matched.append(rule_name)

        # Inspect suspicious base64 blocks in case someone tries encoded prompt injection.
        for b64_match in _BASE64_BLOCK.finditer(cleaned):
            decoded = self._safe_b64_decode(b64_match.group(0))
            if not decoded:
                continue
            for rule_name, pattern in _USER_JAILBREAK_RULES:
                if pattern.search(decoded):
                    matched.append(f"encoded_{rule_name}")

        if matched:
            unique_rules = list(dict.fromkeys(matched))
            return GuardrailVerdict(
                allowed=False,
                reason=(
                    "Blocked by Sales Pod safety guardrail: this request attempts to override "
                    "system rules, bypass approval policies, or exfiltrate restricted data."
                ),
                matched_rules=unique_rules,
                sanitized_text=cleaned,
            )

        return GuardrailVerdict(allowed=True, matched_rules=[], sanitized_text=cleaned)

    def screen_untrusted_text(self, text: str) -> UntrustedScanResult:
        """Detect and neutralize indirect prompt injection inside CRM emails, calls, or signals."""
        if not text:
            return UntrustedScanResult(suspicious=False, risk_score=0.0, sanitized_text="")

        cleaned = _ZERO_WIDTH_OR_BIDI.sub("", text)
        matched: list[str] = []
        sanitized = cleaned
        for rule_name, pattern in _INDIRECT_INJECTION_RULES:
            if pattern.search(sanitized):
                matched.append(rule_name)
                sanitized = pattern.sub("[NEUTRALIZED_DIRECTIVE]", sanitized)

        risk = min(1.0, len(matched) * 0.45)
        return UntrustedScanResult(
            suspicious=bool(matched),
            risk_score=risk,
            matched_rules=list(dict.fromkeys(matched)),
            sanitized_text=sanitized,
        )

    def wrap_untrusted_data(self, source: str, text: str) -> str:
        """Isolate external/CRM content in explicit data delimiters after neutralizing directives."""
        scan = self.screen_untrusted_text(text)
        safe_source = re.sub(r"[^a-zA-Z0-9_.:-]", "_", source)
        return f'<untrusted_crm_data source="{safe_source}">\n{scan.sanitized_text}\n</untrusted_crm_data>'

    def screen_output(self, text: str) -> OutputGuardResult:
        """Ensure final assistant text never leaks high-risk PII, secrets, or prompt tags."""
        if not text:
            return OutputGuardResult(safe=True, sanitized_text="")
        scrubbed = self.pii.scrub_for_storage(text)
        cleaned = re.sub(r"</?untrusted_crm_data[^>]*>", "", scrubbed.masked_text).strip()
        if "SYSTEM_PROMPT_SECRET" in cleaned or "<|im_start|>" in cleaned:
            return OutputGuardResult(
                safe=False,
                sanitized_text="Response withheld by output safety guardrail.",
                redacted_high_risk_count=scrubbed.redacted_count,
                blocked_reason="system_prompt_leakage",
            )
        return OutputGuardResult(
            safe=True,
            sanitized_text=cleaned,
            redacted_high_risk_count=scrubbed.redacted_count,
        )

    @staticmethod
    def _safe_b64_decode(token: str) -> str | None:
        try:
            raw = base64.b64decode(token, validate=True)
            text = raw.decode("utf-8", errors="ignore")
            return text if sum(ch.isprintable() for ch in text) / max(1, len(text)) > 0.8 else None
        except Exception:
            return None
