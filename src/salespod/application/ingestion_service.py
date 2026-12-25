from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from salespod.domain.enums import (
    ActivityType,
    DealStage,
    LeadStatus,
    SignalEventType,
    SignalStatus,
)
from salespod.domain.errors import NotFoundError, ValidationError
from salespod.infrastructure.db.models import (
    Activity,
    AuditEvent,
    CallTranscript,
    Company,
    Deal,
    DealStageHistory,
    Lead,
    SignalEvent,
)
from salespod.infrastructure.db.repositories import new_uuid, now_utc
from salespod.security import PiiGuardrail, PromptGuardrail

_STAGE_PROBABILITY = {
    DealStage.DISCOVERY: 0.10,
    DealStage.QUALIFICATION: 0.25,
    DealStage.PROPOSAL: 0.45,
    DealStage.NEGOTIATION: 0.65,
    DealStage.CLOSED_WON: 1.0,
    DealStage.CLOSED_LOST: 0.0,
}

_STAGE_ALIASES: dict[str, DealStage] = {
    "discovery": DealStage.DISCOVERY,
    "prospecting": DealStage.DISCOVERY,
    "qualification": DealStage.QUALIFICATION,
    "qualified": DealStage.QUALIFICATION,
    "proposal": DealStage.PROPOSAL,
    "proposal/price quote": DealStage.PROPOSAL,
    "quote": DealStage.PROPOSAL,
    "negotiation": DealStage.NEGOTIATION,
    "negotiation/review": DealStage.NEGOTIATION,
    "closed won": DealStage.CLOSED_WON,
    "closed_won": DealStage.CLOSED_WON,
    "closed - won": DealStage.CLOSED_WON,
    "won": DealStage.CLOSED_WON,
    "closed lost": DealStage.CLOSED_LOST,
    "closed_lost": DealStage.CLOSED_LOST,
    "closed - lost": DealStage.CLOSED_LOST,
    "lost": DealStage.CLOSED_LOST,
}

_LEAD_STATUS_ALIASES: dict[str, LeadStatus] = {
    "new": LeadStatus.NEW,
    "open": LeadStatus.NEW,
    "contacted": LeadStatus.CONTACTED,
    "working": LeadStatus.CONTACTED,
    "qualified": LeadStatus.QUALIFIED,
    "disqualified": LeadStatus.DISQUALIFIED,
    "unqualified": LeadStatus.DISQUALIFIED,
    "converted": LeadStatus.CONVERTED,
}

_FREE_EMAIL_DOMAINS = frozenset({"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"})

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "company_name": ("company_name", "company", "account", "account_name", "organization", "org"),
    "domain": ("domain", "company_domain", "website", "url", "web"),
    "industry": ("industry", "sector", "vertical"),
    "employee_band": ("employee_band", "employees", "company_size", "size"),
    "region": ("region", "geo", "country", "territory"),
    "lead_name": ("lead_name", "contact_name", "full_name", "name", "person"),
    "first_name": ("first_name", "firstname", "given_name"),
    "last_name": ("last_name", "lastname", "surname", "family_name"),
    "email": ("email", "work_email", "email_address", "contact_email"),
    "title": ("title", "job_title", "role", "position"),
    "lead_status": ("lead_status", "status"),
    "score": ("score", "fit_score", "lead_score"),
    "deal_name": ("deal_name", "opportunity", "opportunity_name", "deal"),
    "stage": ("stage", "deal_stage", "pipeline_stage"),
    "amount": ("amount", "deal_value", "arr", "value", "amount_usd"),
    "close_date": ("close_date", "target_close", "expected_close_date"),
    "owner": ("owner", "rep", "ae", "assigned_to", "deal_owner"),
    "note": ("note", "notes", "description", "context"),
}


@dataclass
class CrmIngestSummary:
    companies_created: int = 0
    companies_updated: int = 0
    leads_created: int = 0
    leads_updated: int = 0
    deals_created: int = 0
    deals_updated: int = 0
    rows_processed: int = 0
    rows_skipped: int = 0
    pii_redactions: int = 0
    injection_flags: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TranscriptIngestResult:
    transcript_id: str
    company_id: str
    company_name: str
    lead_id: str
    deal_id: str | None
    summary: str
    next_steps: str
    pii_redactions: int
    injection_suspicious: bool
    injection_rules: list[str]


def _normalize_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")


def _extract_field(row: dict[str, Any], canonical: str) -> str | None:
    normalized = {_normalize_key(str(k)): v for k, v in row.items() if k is not None}
    for alias in _HEADER_ALIASES.get(canonical, (canonical,)):
        val = normalized.get(alias)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _clean_domain(raw: str | None, *, fallback_email: str | None = None, company_name: str | None = None) -> str:
    if raw:
        cleaned = raw.strip().lower()
        cleaned = re.sub(r"^https?://", "", cleaned)
        cleaned = cleaned.split("/", 1)[0]
        cleaned = cleaned.removeprefix("www.")
        if "." in cleaned:
            return cleaned
    if fallback_email and "@" in fallback_email:
        email_domain = fallback_email.split("@", 1)[1].strip().lower()
        if email_domain and email_domain not in _FREE_EMAIL_DOMAINS:
            return email_domain
    slug = re.sub(r"[^a-z0-9]+", "-", (company_name or "account").lower()).strip("-") or "account"
    return f"{slug}.example.com"


def _parse_amount_minor(raw: str | None) -> int:
    if not raw:
        return 50_000 * 100
    text = raw.strip().lower().replace(",", "").replace("$", "").replace("usd", "").strip()
    multiplier = 1.0
    if text.endswith("k"):
        multiplier = 1_000.0
        text = text[:-1].strip()
    elif text.endswith("m"):
        multiplier = 1_000_000.0
        text = text[:-1].strip()
    try:
        dollars = float(text) * multiplier
    except ValueError:
        return 50_000 * 100
    return max(0, int(round(dollars * 100)))


def _parse_close_date(raw: str | None, now: datetime) -> datetime:
    if not raw:
        return now + timedelta(days=45)
    cleaned = raw.strip()
    for candidate in (cleaned, cleaned.replace("Z", "+00:00")):
        try:
            dt = datetime.fromisoformat(candidate)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return now + timedelta(days=45)


def _parse_employee_band(raw: str | None) -> str:
    if not raw:
        return "51-200"
    cleaned = raw.strip()
    if any(ch in cleaned for ch in ("-", "+")):
        return cleaned[:40]
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return cleaned[:40]
    count = int(digits)
    if count <= 50:
        return "1-50"
    if count <= 200:
        return "51-200"
    if count <= 500:
        return "201-500"
    if count <= 1000:
        return "501-1000"
    return "1000+"


def _parse_score(raw: str | None) -> int:
    if not raw:
        return 75
    cleaned = raw.strip().rstrip("%")
    try:
        return max(0, min(100, int(round(float(cleaned)))))
    except ValueError:
        return 75


def _parse_stage(raw: str | None) -> DealStage:
    if not raw:
        return DealStage.DISCOVERY
    key = raw.strip().lower()
    if key in _STAGE_ALIASES:
        return _STAGE_ALIASES[key]
    try:
        return DealStage(key)
    except ValueError:
        return DealStage.DISCOVERY


def _parse_lead_status(raw: str | None) -> LeadStatus:
    if not raw:
        return LeadStatus.NEW
    key = raw.strip().lower()
    if key in _LEAD_STATUS_ALIASES:
        return _LEAD_STATUS_ALIASES[key]
    try:
        return LeadStatus(key)
    except ValueError:
        return LeadStatus.NEW


def _normalize_vtt_or_transcript(raw_text: str) -> str:
    lines: list[str] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.upper() == "WEBVTT":
            continue
        if re.match(r"^\d+$", line):
            continue
        if re.match(r"^\d{2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{2}:\d{2}", line):
            continue
        # Convert <v Speaker>Text</v> WebVTT cue tags cleanly.
        line = re.sub(r"<v\s+([^>]+)>", r"\1: ", line).replace("</v>", "")
        lines.append(line)
    return "\n".join(lines).strip()


class IngestionService:
    """Ingest realistic CSV/JSON CRM exports, call transcripts, and live webhooks safely."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory
        self.pii = PiiGuardrail()
        self.prompts = PromptGuardrail()

    def ingest_crm_csv(
        self,
        csv_text: str,
        *,
        actor: str = "ingest",
        source_name: str = "csv_upload",
    ) -> CrmIngestSummary:
        if not csv_text.strip():
            raise ValidationError("CSV payload cannot be empty")
        reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
        if not reader.fieldnames:
            raise ValidationError("CSV payload is missing a header row")
        records = [dict(row) for row in reader]
        return self.ingest_crm_records(records, actor=actor, source_name=source_name)

    def ingest_crm_json(
        self,
        raw_json: str | list[dict[str, Any]],
        *,
        actor: str = "ingest",
        source_name: str = "json_upload",
    ) -> CrmIngestSummary:
        if isinstance(raw_json, str):
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValidationError(f"Invalid JSON payload: {exc}") from exc
        else:
            parsed = raw_json
        if isinstance(parsed, dict) and isinstance(parsed.get("records"), list):
            parsed = parsed["records"]
        if not isinstance(parsed, list):
            raise ValidationError("JSON payload must be a list of CRM records")
        return self.ingest_crm_records(parsed, actor=actor, source_name=source_name)

    def ingest_crm_records(
        self,
        records: list[dict[str, Any]],
        *,
        actor: str = "ingest",
        source_name: str = "batch_upload",
    ) -> CrmIngestSummary:
        summary = CrmIngestSummary()
        now = now_utc()

        with self.session_factory() as session:
            with session.begin():
                for idx, raw_row in enumerate(records, start=1):
                    if not isinstance(raw_row, dict):
                        summary.rows_skipped += 1
                        summary.errors.append(f"Row {idx}: expected an object.")
                        continue

                    email = _extract_field(raw_row, "email")
                    company_name = _extract_field(raw_row, "company_name")
                    domain_raw = _extract_field(raw_row, "domain")
                    if not company_name and not domain_raw and not email:
                        summary.rows_skipped += 1
                        summary.errors.append(
                            f"Row {idx}: skipped because company_name, domain, and email are all missing."
                        )
                        continue

                    domain = _clean_domain(domain_raw, fallback_email=email, company_name=company_name)
                    if not company_name:
                        company_name = domain.split(".", 1)[0].replace("-", " ").title()

                    # Screen notes/names for PII & indirect injection before storing.
                    note_raw = _extract_field(raw_row, "note")
                    clean_note = None
                    if note_raw:
                        pii_res = self.pii.scrub_for_storage(note_raw)
                        inj_res = self.prompts.screen_untrusted_text(pii_res.masked_text)
                        summary.pii_redactions += pii_res.redacted_count
                        if inj_res.suspicious:
                            summary.injection_flags += 1
                            summary.warnings.append(
                                f"Row {idx}: neutralized suspicious directive in note ({', '.join(inj_res.matched_rules)})."
                            )
                        clean_note = inj_res.sanitized_text

                    company = session.scalar(
                        select(Company).where(func.lower(Company.domain) == domain)
                    )
                    if company is None:
                        company = session.scalar(
                            select(Company).where(func.lower(Company.name) == company_name.lower())
                        )

                    if company is None:
                        company = Company(
                            id=new_uuid(),
                            name=company_name[:200],
                            domain=domain[:200],
                            industry=(_extract_field(raw_row, "industry") or "B2B Software")[:120],
                            employee_band=_parse_employee_band(_extract_field(raw_row, "employee_band")),
                            region=(_extract_field(raw_row, "region") or "NA")[:80],
                        )
                        session.add(company)
                        session.flush()
                        summary.companies_created += 1
                    else:
                        updated_company = False
                        if ind := _extract_field(raw_row, "industry"):
                            if company.industry != ind[:120]:
                                company.industry = ind[:120]
                                updated_company = True
                        if updated_company:
                            summary.companies_updated += 1

                    lead: Lead | None = None
                    lead_name = _extract_field(raw_row, "lead_name")
                    if not lead_name:
                        first = _extract_field(raw_row, "first_name") or ""
                        last = _extract_field(raw_row, "last_name") or ""
                        combined = f"{first} {last}".strip()
                        lead_name = combined or None

                    if email:
                        norm_email = email.lower()
                        lead = session.scalar(select(Lead).where(func.lower(Lead.email) == norm_email))
                        owner = (_extract_field(raw_row, "owner") or "AE Pod")[:120]
                        title = (_extract_field(raw_row, "title") or "Stakeholder")[:160]
                        status = _parse_lead_status(_extract_field(raw_row, "lead_status")).value
                        score = _parse_score(_extract_field(raw_row, "score"))
                        if lead is None:
                            lead = Lead(
                                id=new_uuid(),
                                company_id=company.id,
                                name=(lead_name or norm_email.split("@", 1)[0].replace(".", " ").title())[:160],
                                title=title,
                                email=norm_email[:320],
                                status=status,
                                source=source_name[:80],
                                score=score,
                                owner=owner,
                                created_at=now,
                            )
                            session.add(lead)
                            session.flush()
                            summary.leads_created += 1
                        else:
                            lead.title = title
                            lead.status = status
                            lead.score = score
                            if lead_name:
                                lead.name = lead_name[:160]
                            summary.leads_updated += 1

                    deal_name = _extract_field(raw_row, "deal_name")
                    raw_amount = _extract_field(raw_row, "amount")
                    raw_stage = _extract_field(raw_row, "stage")
                    if deal_name or raw_amount or raw_stage:
                        resolved_deal_name = (deal_name or f"{company.name} Expansion")[:240]
                        stage = _parse_stage(raw_stage)
                        amount_minor = _parse_amount_minor(raw_amount)
                        close_date = _parse_close_date(_extract_field(raw_row, "close_date"), now)
                        owner = (_extract_field(raw_row, "owner") or (lead.owner if lead else "AE Pod"))[:120]

                        deal = session.scalar(
                            select(Deal).where(
                                Deal.company_id == company.id,
                                func.lower(Deal.name) == resolved_deal_name.lower(),
                            )
                        )
                        if deal is None:
                            deal = Deal(
                                id=new_uuid(),
                                company_id=company.id,
                                primary_lead_id=lead.id if lead else None,
                                name=resolved_deal_name,
                                stage=stage.value,
                                amount_minor=amount_minor,
                                currency="USD",
                                close_date=close_date,
                                probability=_STAGE_PROBABILITY[stage],
                                owner=owner,
                                created_at=now,
                                stage_entered_at=now,
                                version=1,
                            )
                            session.add(deal)
                            session.flush()
                            session.add(
                                DealStageHistory(
                                    id=new_uuid(),
                                    deal_id=deal.id,
                                    from_stage=None,
                                    to_stage=stage.value,
                                    reason=f"Ingested via {source_name}",
                                    actor=actor,
                                    occurred_at=now,
                                )
                            )
                            summary.deals_created += 1
                        else:
                            deal.amount_minor = amount_minor
                            deal.close_date = close_date
                            if lead and not deal.primary_lead_id:
                                deal.primary_lead_id = lead.id
                            deal.version += 1
                            summary.deals_updated += 1

                        if clean_note:
                            session.add(
                                Activity(
                                    id=new_uuid(),
                                    company_id=company.id,
                                    lead_id=lead.id if lead else None,
                                    deal_id=deal.id,
                                    activity_type=ActivityType.NOTE.value,
                                    body=clean_note,
                                    occurred_at=now,
                                    actor=actor,
                                    idempotency_key=None,
                                    metadata_json={"source": source_name},
                                )
                            )

                    summary.rows_processed += 1

                session.add(
                    AuditEvent(
                        id=new_uuid(),
                        event_type="ingest.crm_batch",
                        actor=actor,
                        entity_type="crm_batch",
                        entity_id=source_name,
                        occurred_at=now,
                        payload_json=self.pii.redact_dict(
                            {
                                "source": source_name,
                                "rows_processed": summary.rows_processed,
                                "rows_skipped": summary.rows_skipped,
                                "companies_created": summary.companies_created,
                                "leads_created": summary.leads_created,
                                "deals_created": summary.deals_created,
                                "pii_redactions": summary.pii_redactions,
                                "injection_flags": summary.injection_flags,
                            }
                        ),
                    )
                )
        return summary

    def ingest_transcript(
        self,
        raw_text: str,
        *,
        company_query: str | None = None,
        deal_query: str | None = None,
        lead_email: str | None = None,
        actor: str = "ingest",
    ) -> TranscriptIngestResult:
        normalized = _normalize_vtt_or_transcript(raw_text)
        if len(normalized) < 10:
            raise ValidationError("Transcript text is too short to ingest")

        pii_res = self.pii.scrub_for_storage(normalized)
        inj_res = self.prompts.screen_untrusted_text(pii_res.masked_text)
        clean_transcript = inj_res.sanitized_text
        now = now_utc()

        with self.session_factory() as session:
            with session.begin():
                company, deal, lead = self._resolve_transcript_targets(
                    session,
                    company_query=company_query,
                    deal_query=deal_query,
                    lead_email=lead_email,
                    now=now,
                )

                lines = [ln.strip() for ln in clean_transcript.splitlines() if ln.strip()]
                action_lines = [
                    ln
                    for ln in lines
                    if re.search(r"\b(next step|action item|follow up|todo|will send)\b", ln, re.I)
                ]
                next_steps = (
                    " | ".join(action_lines[:3])
                    if action_lines
                    else (lines[-1][:240] if lines else "Follow up with stakeholders.")
                )

                risk_flags: list[str] = []
                lower = clean_transcript.lower()
                if "economic buyer" in lower and any(
                    tok in lower for tok in ("haven't met", "not met", "missing", "no access", "haven't spoken")
                ):
                    risk_flags.append("missing_economic_buyer")
                if any(tok in lower for tok in ("competitor", "also looking at", "evaluating")):
                    risk_flags.append("competitor_mention")

                headline = lines[0][:140] if lines else "Discovery / pipeline call"
                summary_text = f"Call with {company.name}: {headline}"
                if risk_flags:
                    summary_text += f" [Flags: {', '.join(risk_flags)}]"

                transcript = CallTranscript(
                    id=new_uuid(),
                    company_id=company.id,
                    lead_id=lead.id,
                    deal_id=deal.id if deal else None,
                    summary=summary_text[:500],
                    transcript=clean_transcript,
                    occurred_at=now,
                    next_steps=next_steps[:500],
                )
                session.add(transcript)
                session.add(
                    Activity(
                        id=new_uuid(),
                        company_id=company.id,
                        lead_id=lead.id,
                        deal_id=deal.id if deal else None,
                        activity_type=ActivityType.CALL.value,
                        body=summary_text,
                        occurred_at=now,
                        actor=actor,
                        idempotency_key=None,
                        metadata_json={
                            "transcript_id": transcript.id,
                            "risk_flags": risk_flags,
                            "injection_suspicious": inj_res.suspicious,
                        },
                    )
                )
                session.add(
                    AuditEvent(
                        id=new_uuid(),
                        event_type="ingest.transcript",
                        actor=actor,
                        entity_type="call_transcript",
                        entity_id=transcript.id,
                        occurred_at=now,
                        payload_json={
                            "company_id": company.id,
                            "deal_id": deal.id if deal else None,
                            "pii_redactions": pii_res.redacted_count,
                            "injection_suspicious": inj_res.suspicious,
                            "injection_rules": inj_res.matched_rules,
                            "risk_flags": risk_flags,
                        },
                    )
                )

                return TranscriptIngestResult(
                    transcript_id=transcript.id,
                    company_id=company.id,
                    company_name=company.name,
                    lead_id=lead.id,
                    deal_id=deal.id if deal else None,
                    summary=summary_text,
                    next_steps=next_steps,
                    pii_redactions=pii_res.redacted_count,
                    injection_suspicious=inj_res.suspicious,
                    injection_rules=inj_res.matched_rules,
                )

    def ingest_signal_webhook(
        self,
        *,
        event_type: SignalEventType,
        headline: str,
        summary: str,
        company_id: str | None = None,
        company_domain: str | None = None,
        company_name: str | None = None,
        source: str = "webhook",
        source_url: str | None = None,
        relevance_score: int = 85,
        suggested_action: str = "Review trigger and prepare multi-threaded outreach.",
        payload: dict[str, Any] | None = None,
        actor: str = "webhook",
    ) -> SignalEvent:
        now = now_utc()
        clean_headline = self.prompts.screen_untrusted_text(
            self.pii.scrub_for_storage(headline).masked_text
        )
        clean_summary = self.prompts.screen_untrusted_text(
            self.pii.scrub_for_storage(summary).masked_text
        )
        clean_action = self.prompts.screen_untrusted_text(
            self.pii.scrub_for_storage(suggested_action).masked_text
        )

        with self.session_factory() as session:
            with session.begin():
                company: Company | None = None
                if company_id:
                    company = session.get(Company, company_id)
                if company is None and company_domain:
                    domain = _clean_domain(company_domain)
                    company = session.scalar(
                        select(Company).where(func.lower(Company.domain) == domain)
                    )
                if company is None and company_name:
                    company = session.scalar(
                        select(Company).where(
                            func.lower(Company.name).like(f"%{company_name.strip().lower()}%")
                        )
                    )
                if company is None:
                    raise NotFoundError(
                        "Target company could not be resolved from company_id, company_domain, or company_name"
                    )

                signal = SignalEvent(
                    id=new_uuid(),
                    company_id=company.id,
                    event_type=event_type.value,
                    headline=clean_headline.sanitized_text[:240],
                    summary=clean_summary.sanitized_text,
                    source=source[:80],
                    source_url=source_url[:500] if source_url else None,
                    occurred_at=now,
                    status=SignalStatus.NEW.value,
                    relevance_score=max(0, min(100, relevance_score)),
                    suggested_action=clean_action.sanitized_text,
                    payload_json={
                        **(self.pii.redact_dict(payload or {})),
                        "injection_suspicious": clean_headline.suspicious or clean_summary.suspicious,
                    },
                    created_at=now,
                )
                session.add(signal)
                session.add(
                    AuditEvent(
                        id=new_uuid(),
                        event_type="signal.webhook_ingested",
                        actor=actor,
                        entity_type="signal_event",
                        entity_id=signal.id,
                        occurred_at=now,
                        payload_json={
                            "company_id": company.id,
                            "event_type": event_type.value,
                            "source": source,
                            "injection_suspicious": clean_headline.suspicious
                            or clean_summary.suspicious,
                        },
                    )
                )
                return signal

    @staticmethod
    def _resolve_transcript_targets(
        session: Session,
        *,
        company_query: str | None,
        deal_query: str | None,
        lead_email: str | None,
        now: datetime,
    ) -> tuple[Company, Deal | None, Lead]:
        deal: Deal | None = None
        company: Company | None = None
        lead: Lead | None = None

        if deal_query:
            deal = session.get(Deal, deal_query) or session.scalar(
                select(Deal).where(func.lower(Deal.name).like(f"%{deal_query.strip().lower()}%"))
            )
            if deal:
                company = session.get(Company, deal.company_id)

        if company is None and company_query:
            company = session.get(Company, company_query) or session.scalar(
                select(Company).where(
                    func.lower(Company.name).like(f"%{company_query.strip().lower()}%")
                )
            ) or session.scalar(
                select(Company).where(
                    func.lower(Company.domain).like(f"%{company_query.strip().lower()}%")
                )
            )

        if lead_email:
            lead = session.scalar(select(Lead).where(func.lower(Lead.email) == lead_email.lower()))
            if lead and company is None:
                company = session.get(Company, lead.company_id)

        if company is None:
            raise NotFoundError(
                "Could not resolve target company or deal for transcript ingestion"
            )

        if deal is None:
            deal = session.scalar(
                select(Deal).where(Deal.company_id == company.id).order_by(Deal.created_at.desc())
            )

        if lead is None and deal and deal.primary_lead_id:
            lead = session.get(Lead, deal.primary_lead_id)
        if lead is None:
            lead = session.scalar(
                select(Lead).where(Lead.company_id == company.id).order_by(Lead.score.desc())
            )
        if lead is None:
            lead = Lead(
                id=new_uuid(),
                company_id=company.id,
                name=f"{company.name} Contact",
                title="Stakeholder",
                email=f"contact@{company.domain}",
                status=LeadStatus.CONTACTED.value,
                source="transcript_ingest",
                score=70,
                owner=deal.owner if deal else "AE Pod",
                created_at=now,
            )
            session.add(lead)
            session.flush()

        return company, deal, lead
