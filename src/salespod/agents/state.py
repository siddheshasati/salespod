from __future__ import annotations

from typing import Any, TypedDict


class SalesPodState(TypedDict, total=False):
    request: str
    actor: str
    session_id: str
    trace_id: str
    intent: str
    tool_name: str
    tool_args: dict[str, Any]
    requires_confirmation: bool
    confirmation_summary: str
    pending_action: dict[str, Any] | None
    active_company_id: str | None
    active_deal_id: str | None
    active_lead_id: str | None
    history: list[dict[str, str]]
    observations: list[dict[str, Any]]
    observation: dict[str, Any]
    referenced_entities: list[dict[str, Any]]
    suggested_followups: list[str]
    guardrail: dict[str, Any]
    response: str
    errors: list[str]
