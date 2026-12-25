from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from salespod.infrastructure.db.models import AgentSession, AgentTurn, AuditEvent
from salespod.infrastructure.db.repositories import new_uuid
from salespod.security import PiiGuardrail


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class SessionSnapshot:
    session_id: str
    actor: str
    active_company_id: str | None
    active_deal_id: str | None
    active_lead_id: str | None
    pending_action: dict[str, Any] | None
    history: list[dict[str, str]]


class ConversationStore:
    """Persist multi-turn agent context, active entity pointers, and HITL pending actions."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory
        self.pii = PiiGuardrail()

    def load(self, session_id: str, *, actor: str = "manager", history_limit: int = 8) -> SessionSnapshot:
        with self.session_factory() as session:
            with session.begin():
                record = session.get(AgentSession, session_id)
                if record is None:
                    now = _now()
                    record = AgentSession(
                        id=session_id,
                        actor=actor,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(record)
                    session.flush()

                turns = session.scalars(
                    select(AgentTurn)
                    .where(AgentTurn.session_id == session_id)
                    .order_by(AgentTurn.created_at.desc(), AgentTurn.id.desc())
                    .limit(history_limit)
                ).all()
                turns_chronological = list(reversed(turns))
                return SessionSnapshot(
                    session_id=record.id,
                    actor=record.actor,
                    active_company_id=record.active_company_id,
                    active_deal_id=record.active_deal_id,
                    active_lead_id=record.active_lead_id,
                    pending_action=record.pending_action_json,
                    history=[
                        {"role": t.role, "content": t.content}
                        for t in turns_chronological
                    ],
                )

    def save_turn(
        self,
        *,
        session_id: str,
        actor: str,
        user_message: str,
        assistant_message: str,
        intent: str | None,
        tool_name: str | None,
        active_company_id: str | None,
        active_deal_id: str | None,
        active_lead_id: str | None,
        pending_action: dict[str, Any] | None,
        guardrail: dict[str, Any],
    ) -> None:
        now = _now()
        safe_user = self.pii.scrub_for_storage(user_message).masked_text
        safe_assistant = self.pii.scrub_for_storage(assistant_message).masked_text

        with self.session_factory() as session:
            with session.begin():
                record = session.get(AgentSession, session_id)
                if record is None:
                    record = AgentSession(
                        id=session_id,
                        actor=actor,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(record)
                record.actor = actor
                record.active_company_id = active_company_id
                record.active_deal_id = active_deal_id
                record.active_lead_id = active_lead_id
                record.pending_action_json = pending_action
                record.updated_at = now

                session.add(
                    AgentTurn(
                        id=new_uuid(),
                        session_id=session_id,
                        role="user",
                        content=safe_user,
                        intent=intent,
                        tool_name=tool_name,
                        guardrail_json=guardrail,
                        created_at=now,
                    )
                )
                session.add(
                    AgentTurn(
                        id=new_uuid(),
                        session_id=session_id,
                        role="assistant",
                        content=safe_assistant,
                        intent=intent,
                        tool_name=tool_name,
                        guardrail_json=guardrail,
                        created_at=now,
                    )
                )

    def record_guardrail_event(
        self,
        *,
        event_type: str,
        actor: str,
        session_id: str,
        payload: dict[str, Any],
    ) -> None:
        with self.session_factory() as session:
            with session.begin():
                session.add(
                    AuditEvent(
                        id=new_uuid(),
                        event_type=event_type,
                        actor=actor,
                        entity_type="agent_session",
                        entity_id=session_id,
                        occurred_at=_now(),
                        payload_json=self.pii.redact_dict(payload),
                    )
                )

    def get_history(self, session_id: str, *, limit: int = 40) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            turns = session.scalars(
                select(AgentTurn)
                .where(AgentTurn.session_id == session_id)
                .order_by(AgentTurn.created_at.asc(), AgentTurn.id.asc())
                .limit(limit)
            ).all()
            return [
                {
                    "id": t.id,
                    "role": t.role,
                    "content": t.content,
                    "intent": t.intent,
                    "tool_name": t.tool_name,
                    "guardrail": t.guardrail_json,
                    "created_at": t.created_at.isoformat(),
                }
                for t in turns
            ]
