from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select

from salespod.application.crm_service import CrmService
from salespod.application.policy import ActionKind, PolicyEngine, PolicyOutcome
from salespod.application.signal_service import SignalService
from salespod.application.signal_workflow import SignalWorkflowOrchestrator
from salespod.domain.contracts import (
    ListSignalsRequest,
    LogActivityRequest,
    SearchLeadsRequest,
    UpdateStageRequest,
)
from salespod.domain.enums import DealStage, SignalStatus
from salespod.domain.errors import NotFoundError, PolicyViolation, ValidationError
from salespod.infrastructure.db.models import (
    Activity,
    CallTranscript,
    Company,
    Deal,
    EmailThread,
    Lead,
    SignalEvent,
)
from salespod.interfaces.http.approvals import ApprovalRepository
from salespod.interfaces.http.schemas import ApprovalDecision, ApprovalDecisionRequest
from salespod.security import PromptGuardrail


class CrmToolFacade:
    """Typed in-process facade with entity resolution and policy enforcement."""

    def __init__(
        self,
        service: CrmService,
        *,
        policy: PolicyEngine | None = None,
        guardrail: PromptGuardrail | None = None,
    ) -> None:
        self.service = service
        self.policy = policy or PolicyEngine()
        self.guardrail = guardrail or PromptGuardrail()
        self.signals = SignalService(service.session_factory)
        self.approvals = ApprovalRepository(service.session_factory)
        self.orchestrator = SignalWorkflowOrchestrator(service.session_factory)

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        if tool_name == "search_leads":
            return self.service.search_leads(SearchLeadsRequest.model_validate(arguments))
        if tool_name == "get_deal":
            deal_id = arguments.get("deal_id")
            if deal_id is None and arguments.get("query"):
                matches = self.search_deals(query=str(arguments["query"]), limit=5)
                if not matches["items"]:
                    raise NotFoundError(f"no deal matched '{arguments['query']}'")
                deal_id = matches["items"][0]["id"]
            return self.service.get_deal(deal_id)
        if tool_name == "update_stage":
            decision = self.policy.evaluate(ActionKind.STAGE_UPDATE)
            if decision.outcome is PolicyOutcome.DENIED:
                raise PolicyViolation(decision.reason)
            return self.service.update_stage(UpdateStageRequest.model_validate(arguments))
        if tool_name == "log_activity":
            decision = self.policy.evaluate(ActionKind.CRM_NOTE)
            if decision.outcome is PolicyOutcome.DENIED:
                raise PolicyViolation(decision.reason)
            return self.service.log_activity(LogActivityRequest.model_validate(arguments))
        if tool_name == "get_pipeline_snapshot":
            return self.service.get_pipeline_snapshot(**arguments)
        if tool_name == "analyze_q4_risk":
            return self.service.analyze_q4_risk()
        if tool_name == "search_deals":
            return self.search_deals(**arguments)
        if tool_name == "get_company_dossier":
            return self.get_company_dossier(**arguments)
        if tool_name == "search_communications":
            return self.search_communications(**arguments)
        if tool_name == "list_approvals":
            return self.list_approvals(**arguments)
        if tool_name == "list_signals":
            return self.list_signals(**arguments)
        if tool_name == "run_signal_pipeline":
            return self.run_signal_pipeline(**arguments)
        if tool_name == "decide_approval":
            return self.decide_approval(**arguments)
        raise ValueError(f"unsupported CRM tool: {tool_name}")

    def search_deals(
        self,
        *,
        query: str | None = None,
        stage: str | None = None,
        owner: str | None = None,
        min_amount_dollars: float | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        with self.service.session_factory() as session:
            stmt = select(Deal, Company).join(Company, Company.id == Deal.company_id)
            if stage:
                parsed_stage = DealStage(stage.lower())
                stmt = stmt.where(Deal.stage == parsed_stage.value)
            if owner:
                stmt = stmt.where(func.lower(Deal.owner).like(f"%{owner.lower()}%"))
            if min_amount_dollars is not None:
                stmt = stmt.where(Deal.amount_minor >= int(round(min_amount_dollars * 100)))
            if query:
                pattern = f"%{query.strip().lower()}%"
                stmt = stmt.where(
                    or_(
                        func.lower(Deal.name).like(pattern),
                        func.lower(Company.name).like(pattern),
                        func.lower(Company.domain).like(pattern),
                    )
                )
            rows = session.execute(
                stmt.order_by(Deal.amount_minor.desc(), Deal.id).limit(max(1, min(limit, 50)))
            ).all()
            items = [
                {
                    "id": deal.id,
                    "name": deal.name,
                    "company_id": company.id,
                    "company_name": company.name,
                    "company_domain": company.domain,
                    "stage": deal.stage,
                    "amount_minor": deal.amount_minor,
                    "currency": deal.currency,
                    "probability": deal.probability,
                    "owner": deal.owner,
                    "version": deal.version,
                }
                for deal, company in rows
            ]
        return {"count": len(items), "items": items}

    def get_company_dossier(self, *, query: str) -> dict[str, Any]:
        cleaned = query.strip()
        with self.service.session_factory() as session:
            company: Company | None = None
            try:
                company = session.get(Company, str(UUID(cleaned)))
            except ValueError:
                pass
            if company is None:
                pattern = f"%{cleaned.lower()}%"
                company = session.scalar(
                    select(Company)
                    .where(
                        or_(
                            func.lower(Company.name).like(pattern),
                            func.lower(Company.domain).like(pattern),
                        )
                    )
                    .limit(1)
                )
            if company is None:
                raise NotFoundError(f"company matching '{cleaned}' was not found")

            leads = session.scalars(
                select(Lead)
                .where(Lead.company_id == company.id)
                .order_by(Lead.score.desc())
                .limit(5)
            ).all()
            deals = session.scalars(
                select(Deal)
                .where(Deal.company_id == company.id)
                .order_by(Deal.amount_minor.desc())
                .limit(5)
            ).all()
            calls = session.scalars(
                select(CallTranscript)
                .where(CallTranscript.company_id == company.id)
                .order_by(CallTranscript.occurred_at.desc())
                .limit(3)
            ).all()
            emails = session.scalars(
                select(EmailThread)
                .where(EmailThread.company_id == company.id)
                .order_by(EmailThread.last_message_at.desc())
                .limit(3)
            ).all()
            signals = session.scalars(
                select(SignalEvent)
                .where(SignalEvent.company_id == company.id)
                .order_by(SignalEvent.occurred_at.desc())
                .limit(3)
            ).all()

            return {
                "company": {
                    "id": company.id,
                    "name": company.name,
                    "domain": company.domain,
                    "industry": company.industry,
                    "employee_band": company.employee_band,
                    "region": company.region,
                },
                "deals": [
                    {
                        "id": d.id,
                        "name": d.name,
                        "stage": d.stage,
                        "amount_minor": d.amount_minor,
                        "version": d.version,
                        "owner": d.owner,
                    }
                    for d in deals
                ],
                "leads": [
                    {
                        "id": ld.id,
                        "name": ld.name,
                        "title": ld.title,
                        "email": ld.email,
                        "score": ld.score,
                        "status": ld.status,
                    }
                    for ld in leads
                ],
                "recent_calls": [
                    {
                        "id": c.id,
                        "summary": self.guardrail.screen_untrusted_text(c.summary).sanitized_text,
                        "next_steps": self.guardrail.screen_untrusted_text(
                            c.next_steps
                        ).sanitized_text,
                        "occurred_at": c.occurred_at.isoformat(),
                    }
                    for c in calls
                ],
                "recent_emails": [
                    {
                        "id": e.id,
                        "subject": self.guardrail.screen_untrusted_text(e.subject).sanitized_text,
                        "summary": self.guardrail.screen_untrusted_text(e.summary).sanitized_text,
                        "reply_status": e.reply_status,
                    }
                    for e in emails
                ],
                "signals": [
                    {
                        "id": s.id,
                        "event_type": s.event_type,
                        "headline": self.guardrail.screen_untrusted_text(s.headline).sanitized_text,
                        "status": s.status,
                        "relevance_score": s.relevance_score,
                    }
                    for s in signals
                ],
            }

    def search_communications(
        self,
        *,
        query: str | None = None,
        company_id: str | None = None,
        deal_id: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        with self.service.session_factory() as session:
            call_stmt = select(CallTranscript, Company).join(
                Company, Company.id == CallTranscript.company_id
            )
            email_stmt = select(EmailThread, Company).join(
                Company, Company.id == EmailThread.company_id
            )
            act_stmt = select(Activity)

            if company_id:
                call_stmt = call_stmt.where(CallTranscript.company_id == company_id)
                email_stmt = email_stmt.where(EmailThread.company_id == company_id)
                act_stmt = act_stmt.where(Activity.company_id == company_id)
            if deal_id:
                call_stmt = call_stmt.where(CallTranscript.deal_id == deal_id)
                act_stmt = act_stmt.where(Activity.deal_id == deal_id)

            if query:
                pattern = f"%{query.strip().lower()}%"
                call_stmt = call_stmt.where(
                    or_(
                        func.lower(CallTranscript.summary).like(pattern),
                        func.lower(CallTranscript.transcript).like(pattern),
                        func.lower(CallTranscript.next_steps).like(pattern),
                        func.lower(Company.name).like(pattern),
                    )
                )
                email_stmt = email_stmt.where(
                    or_(
                        func.lower(EmailThread.subject).like(pattern),
                        func.lower(EmailThread.summary).like(pattern),
                        func.lower(EmailThread.body).like(pattern),
                        func.lower(Company.name).like(pattern),
                    )
                )
                act_stmt = act_stmt.where(func.lower(Activity.body).like(pattern))

            calls = session.execute(
                call_stmt.order_by(CallTranscript.occurred_at.desc()).limit(limit)
            ).all()
            emails = session.execute(
                email_stmt.order_by(EmailThread.last_message_at.desc()).limit(limit)
            ).all()
            activities = session.scalars(
                act_stmt.order_by(Activity.occurred_at.desc()).limit(limit)
            ).all()

            call_items = [
                {
                    "kind": "call_transcript",
                    "id": c.id,
                    "company_id": co.id,
                    "company_name": co.name,
                    "deal_id": c.deal_id,
                    "summary": self.guardrail.screen_untrusted_text(c.summary).sanitized_text,
                    "excerpt": self.guardrail.wrap_untrusted_data("call_transcript", c.transcript[:360]),
                    "next_steps": self.guardrail.screen_untrusted_text(c.next_steps).sanitized_text,
                    "occurred_at": c.occurred_at.isoformat(),
                }
                for c, co in calls
            ]
            email_items = [
                {
                    "kind": "email_thread",
                    "id": e.id,
                    "company_id": co.id,
                    "company_name": co.name,
                    "subject": self.guardrail.screen_untrusted_text(e.subject).sanitized_text,
                    "summary": self.guardrail.screen_untrusted_text(e.summary).sanitized_text,
                    "reply_status": e.reply_status,
                    "occurred_at": e.last_message_at.isoformat(),
                }
                for e, co in emails
            ]
            activity_items = [
                {
                    "kind": f"activity:{a.activity_type}",
                    "id": a.id,
                    "company_id": a.company_id,
                    "deal_id": a.deal_id,
                    "body": self.guardrail.screen_untrusted_text(a.body[:320]).sanitized_text,
                    "occurred_at": a.occurred_at.isoformat(),
                }
                for a in activities
            ]
        return {
            "calls": call_items,
            "emails": email_items,
            "activities": activity_items,
            "total": len(call_items) + len(email_items) + len(activity_items),
        }

    def list_approvals(self, *, status: str | None = None, limit: int = 15) -> dict[str, Any]:
        records = self.approvals.list()
        if status:
            records = [r for r in records if r.status.value == status.lower()]
        sliced = records[: max(1, min(limit, 50))]
        return {
            "count": len(sliced),
            "total": len(records),
            "items": [r.model_dump(mode="json") for r in sliced],
        }

    def list_signals(
        self,
        *,
        query: str | None = None,
        status: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        parsed_status = SignalStatus(status.lower()) if status else None
        records = self.signals.list_events(
            ListSignalsRequest(query=query, status=parsed_status, limit=max(1, min(limit, 50)))
        )
        return {
            "count": len(records),
            "items": [r.model_dump(mode="json") for r in records],
        }

    def run_signal_pipeline(
        self,
        *,
        signal_id: str | None = None,
        company_query: str | None = None,
        actor: str = "manager",
    ) -> dict[str, Any]:
        decision = self.policy.evaluate(ActionKind.EXECUTIVE_OUTREACH, executive_outreach=True)
        resolved_id = signal_id
        if not resolved_id:
            if not company_query:
                raise ValidationError("signal_id or company_query is required")
            events = self.signals.list_events(ListSignalsRequest(query=company_query, limit=5))
            if not events:
                raise NotFoundError(f"no signal events found matching '{company_query}'")
            resolved_id = str(events[0].id)
        # Never auto-approve from conversational chat; always route through Approval Inbox.
        result = self.orchestrator.execute_pipeline(
            signal_id=resolved_id,
            actor=actor,
            auto_approve=False,
        )
        data = result.model_dump(mode="json")
        data["policy_note"] = decision.reason
        return data

    def decide_approval(
        self,
        *,
        approval_id: str,
        decision: str,
        actor: str = "manager",
        note: str | None = None,
    ) -> dict[str, Any]:
        policy = self.policy.evaluate(ActionKind.EXECUTIVE_OUTREACH, executive_outreach=True)
        _ = policy  # Approval decision IS the human-in-the-loop review step.
        req = ApprovalDecisionRequest(
            decision=ApprovalDecision(decision.lower()),
            actor=actor,
            note=note or "Confirmed via conversational supervisor.",
        )
        record = self.approvals.decide(approval_id, req)
        return record.model_dump(mode="json")
