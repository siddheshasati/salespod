from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from salespod.domain.enums import ActivityType, DealStage

if TYPE_CHECKING:
    from .model_provider import OllamaProvider
    from .tool_facade import CrmToolFacade

UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

_CONFIRM_TOKENS = frozenset(
    {"yes", "y", "confirm", "confirmed", "approve", "proceed", "go ahead", "do it", "execute"}
)
_CANCEL_TOKENS = frozenset({"no", "n", "cancel", "abort", "stop", "nevermind", "never mind"})
_GREETING_TOKENS = frozenset({"hi", "hello", "hey", "help", "what can you do", "menu"})

_STAGE_SYNONYMS: dict[str, DealStage] = {
    "discovery": DealStage.DISCOVERY,
    "qualification": DealStage.QUALIFICATION,
    "proposal": DealStage.PROPOSAL,
    "negotiation": DealStage.NEGOTIATION,
    "closed won": DealStage.CLOSED_WON,
    "closed_won": DealStage.CLOSED_WON,
    "won": DealStage.CLOSED_WON,
    "closed lost": DealStage.CLOSED_LOST,
    "closed_lost": DealStage.CLOSED_LOST,
    "lost": DealStage.CLOSED_LOST,
}


@dataclass(frozen=True)
class Route:
    intent: str
    tool_name: str | None
    tool_args: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    requires_confirmation: bool = False
    confirmation_summary: str | None = None
    direct_response: str | None = None
    clear_pending: bool = False


def route_request(request: str, *, actor: str = "manager") -> Route:
    """Route strict deterministic commands without trusting an LLM to invent writes."""
    text = " ".join(request.strip().split())
    lower = text.lower()
    ids = [UUID(match) for match in UUID_PATTERN.findall(text)]

    if "q4" in lower and any(token in lower for token in ("miss", "risk", "forecast")):
        return Route("q4_risk", "analyze_q4_risk", {})

    if any(
        token in lower for token in ("pipeline snapshot", "pipeline forecast", "current pipeline", "show pipeline")
    ):
        return Route("pipeline_snapshot", "get_pipeline_snapshot", {})

    stage_match = re.search(
        r"(?:update|move|advance)\s+(?:deal\s+)?(?:stage\s+)?(?:of\s+)?(?:[0-9a-f-]{36}\s+)?to\s+(discovery|qualification|proposal|negotiation|closed_won|closed_lost)",
        lower,
    )
    if any(token in lower for token in ("update stage", "move deal", "advance deal")):
        if not ids:
            return Route(
                "update_stage",
                None,
                {},
                "An explicit deal UUID is required for a stage update.",
            )
        if not stage_match:
            return Route("update_stage", None, {}, "A target stage is required for a stage update.")
        version_match = re.search(r"(?:version|v)\s*[=:]?\s*(\d+)", lower)
        if not version_match:
            return Route(
                "update_stage",
                None,
                {},
                "An expected version is required to prevent a lost update.",
            )
        return Route(
            "update_stage",
            "update_stage",
            {
                "deal_id": ids[0],
                "new_stage": DealStage(stage_match.group(1)),
                "reason": text,
                "actor": actor,
                "expected_version": int(version_match.group(1)),
                "idempotency_key": f"manager:{hashlib.sha256(text.encode()).hexdigest()}",
            },
        )

    if any(token in lower for token in ("log activity", "record activity", "log a note")):
        if not ids:
            return Route("log_activity", None, {}, "An entity UUID is required to log an activity.")
        return Route(
            "log_activity",
            "log_activity",
            {
                "activity_type": ActivityType.NOTE,
                "body": text,
                "actor": actor,
                "deal_id": ids[0],
                "idempotency_key": f"manager-note:{hashlib.sha256(text.encode()).hexdigest()}",
            },
        )

    if any(token in lower for token in ("get deal", "show deal", "deal details")):
        if not ids:
            return Route("get_deal", None, {}, "A deal UUID is required.")
        return Route("get_deal", "get_deal", {"deal_id": ids[0]})

    if any(token in lower for token in ("search lead", "find lead", "show lead")):
        query = re.sub(
            r".*?(?:search|find|show)\s+leads?\s*(?:for|at|named)?\s*", "", text, flags=re.I
        )
        return Route("search_leads", "search_leads", {"query": query or None, "limit": 20})

    return Route(
        "unsupported",
        None,
        {},
        "The supervisor could not map this request to a safe CRM operation.",
    )


def _extract_stage(lower: str) -> DealStage | None:
    for token, stage in _STAGE_SYNONYMS.items():
        if re.search(rf"\b{re.escape(token)}\b", lower):
            return stage
    return None


def _extract_min_amount_dollars(lower: str) -> float | None:
    match = re.search(r"(?:over|above|>=?|greater than)\s*\$?\s*([\d,.]+)\s*([km])?", lower)
    if not match:
        return None
    val = float(match.group(1).replace(",", ""))
    suffix = match.group(2)
    if suffix == "k":
        val *= 1_000
    elif suffix == "m":
        val *= 1_000_000
    return val


def _extract_entity_phrase(text: str, prefixes: tuple[str, ...]) -> str | None:
    cleaned = text.strip().rstrip("?.!")
    for prefix in prefixes:
        m = re.search(prefix, cleaned, re.IGNORECASE)
        if m:
            candidate = cleaned[m.end() :].strip(" :-\"'")
            if candidate and candidate.lower() not in {"it", "this", "that", "this deal", "that deal", "this account", "this company"}:
                return candidate
    return None


def plan_conversational_turn(
    request: str,
    *,
    actor: str = "manager",
    facade: CrmToolFacade,
    active_company_id: str | None = None,
    active_deal_id: str | None = None,
    pending_action: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    provider: OllamaProvider | None = None,
    use_ollama: bool = False,
) -> Route:
    """Multi-turn conversational planner with entity resolution and HITL confirmations."""
    text = " ".join(request.strip().split())
    lower = text.lower()
    ids = [UUID(match) for match in UUID_PATTERN.findall(text)]

    # 1. Pending confirmation resolution
    if pending_action:
        normalized = lower.strip(".!? ")
        if normalized in _CONFIRM_TOKENS or any(
            normalized.startswith(tok + " ") for tok in ("confirm", "yes", "approve")
        ):
            return Route(
                intent=str(pending_action.get("intent", "confirmed_action")),
                tool_name=str(pending_action["tool_name"]),
                tool_args=dict(pending_action.get("tool_args", {})),
                clear_pending=True,
            )
        if normalized in _CANCEL_TOKENS:
            return Route(
                intent="cancelled_action",
                tool_name=None,
                direct_response="Cancelled the pending action. What would you like to do next?",
                clear_pending=True,
            )

    # 2. Greetings / Help
    if lower.strip("!?., ") in _GREETING_TOKENS or "what can you do" in lower:
        return Route(
            intent="help",
            tool_name=None,
            direct_response=(
                "I'm your Sales Pod supervisor. You can ask me in plain English without UUIDs:\n"
                "- **Pipeline & Risk**: 'Show current pipeline', 'Why will we miss Q4?', 'Deals in negotiation over $100k'\n"
                "- **Account & Call Intel**: 'Tell me about <company>', 'What happened on calls about competitor?', 'Show signals'\n"
                "- **Approvals & Actions**: 'Pending approvals', 'Move <deal/company> to negotiation', 'Log a note on that deal: ...', 'Run signal pipeline for <company>'"
            ),
        )

    # 3. Legacy strict explicit-version UUID commands remain exact & immediate
    if ids and any(tok in lower for tok in ("update stage", "move deal", "advance deal")) and re.search(
        r"(?:version|v)\s*[=:]?\s*\d+", lower
    ):
        return route_request(text, actor=actor)
    if ids and any(tok in lower for tok in ("log activity", "record activity", "log a note")):
        return route_request(text, actor=actor)

    # 4. Q4 risk & pipeline snapshot
    if "q4" in lower and any(tok in lower for tok in ("miss", "risk", "forecast")):
        return Route("q4_risk", "analyze_q4_risk", {})

    if any(
        tok in lower
        for tok in ("pipeline snapshot", "pipeline forecast", "current pipeline", "show pipeline", "pipeline health")
    ):
        return Route("pipeline_snapshot", "get_pipeline_snapshot", {})

    # 5. Approvals & Signal Pipeline triggers
    if any(tok in lower for tok in ("pending approval", "approval inbox", "approval queue", "needs approval", "show approvals", "list approvals")):
        status = "pending" if "pending" in lower or "need" in lower else None
        return Route("list_approvals", "list_approvals", {"status": status, "limit": 10})

    if "run signal pipeline" in lower or "trigger pipeline" in lower or "generate outreach" in lower:
        target = _extract_entity_phrase(
            text, (r"(?:run signal pipeline|trigger pipeline|generate outreach)\s*(?:for|on)?\s*",)
        )
        if not ids and not target and active_company_id:
            target = active_company_id
        if not ids and not target:
            return Route(
                "run_signal_pipeline",
                None,
                error="Specify which company or signal ID to run the outreach pipeline for.",
            )
        args: dict[str, Any] = {"actor": actor}
        if ids:
            args["signal_id"] = str(ids[0])
        else:
            args["company_query"] = target
        return Route(
            intent="run_signal_pipeline",
            tool_name="run_signal_pipeline",
            tool_args=args,
            requires_confirmation=True,
            confirmation_summary=f"Run the 9-stage signal outreach pipeline for '{target or ids[0]}' and enqueue an Approval Inbox item (no email sent automatically).",
        )

    if any(tok in lower for tok in ("signal", "signals", "buying trigger", "market event")):
        sig_query = _extract_entity_phrase(
            text, (r"(?:signals?|triggers?)\s+(?:for|at|about)\s+",)
        )
        if not sig_query and any(tok in lower for tok in ("this company", "that company", "this account")) and active_company_id:
            sig_query = active_company_id
        status = "new" if "new" in lower else None
        return Route("list_signals", "list_signals", {"query": sig_query, "status": status, "limit": 10})

    # 6. Conversational Stage Update (by Deal Name, Company Name, or active session deal!)
    if any(tok in lower for tok in ("update stage", "move ", "advance ")):
        target_stage = _extract_stage(lower)
        if target_stage is None:
            return Route(
                "update_stage",
                None,
                error="Please specify the target stage (discovery, qualification, proposal, negotiation, closed_won, or closed_lost).",
            )
        deal_ref: str | None = str(ids[0]) if ids else None
        if not deal_ref:
            m = re.search(
                r"(?:move|advance|update(?:\s+stage)?(?:\s+of)?)\s+(?:the\s+)?(.+?)\s+(?:deal\s+)?to\s+",
                text,
                re.IGNORECASE,
            )
            candidate = m.group(1).strip() if m else ""
            if candidate.lower() in {"deal", "it", "this", "that", "this deal", "that deal", ""}:
                deal_ref = active_deal_id
            else:
                deal_ref = candidate.removesuffix(" deal").strip()

        if not deal_ref:
            return Route(
                "update_stage",
                None,
                error="Which deal should I update? Mention a deal or company name, or inspect a deal first.",
            )

        matches = facade.search_deals(query=deal_ref, limit=5) if not UUID_PATTERN.fullmatch(deal_ref) else {"items": []}
        resolved_deal: dict[str, Any] | None = None
        if UUID_PATTERN.fullmatch(deal_ref):
            detail = facade.service.get_deal(deal_ref)
            resolved_deal = {
                "id": str(detail.deal.id),
                "name": detail.deal.name,
                "stage": detail.deal.stage.value,
                "amount_minor": detail.deal.amount_minor,
                "version": detail.deal.version,
            }
        elif matches["items"]:
            resolved_deal = matches["items"][0]

        if resolved_deal is None:
            return Route("update_stage", None, error=f"I couldn't find a deal matching '{deal_ref}'.")

        idem = f"chat-stage:{resolved_deal['id']}:{target_stage.value}:{resolved_deal['version']}"
        amount_dollars = resolved_deal["amount_minor"] / 100
        return Route(
            intent="update_stage",
            tool_name="update_stage",
            tool_args={
                "deal_id": resolved_deal["id"],
                "new_stage": target_stage.value,
                "reason": text,
                "actor": actor,
                "expected_version": resolved_deal["version"],
                "idempotency_key": idem,
            },
            requires_confirmation=True,
            confirmation_summary=(
                f"Move deal '{resolved_deal['name']}' (${amount_dollars:,.0f}) "
                f"from {resolved_deal['stage']} to {target_stage.value} (version {resolved_deal['version']})."
            ),
        )

    # 7. Conversational Log Note / Activity (using Deal Name or active session deal)
    if any(tok in lower for tok in ("log a note", "add a note", "log note", "add note", "log activity", "record activity")):
        note_body = text
        if ":" in text:
            note_body = text.split(":", 1)[1].strip() or text
        target_deal_id = str(ids[0]) if ids else active_deal_id
        if not target_deal_id:
            target_phrase = _extract_entity_phrase(
                text.split(":", 1)[0],
                (r"(?:on|for|to)\s+(?:the\s+)?",),
            )
            if target_phrase:
                matches = facade.search_deals(query=target_phrase.removesuffix(" deal").strip(), limit=3)
                if matches["items"]:
                    target_deal_id = matches["items"][0]["id"]
        if not target_deal_id:
            return Route(
                "log_activity",
                None,
                error="Specify which deal or company to log the note on, or inspect a company/deal first.",
            )
        detail = facade.service.get_deal(target_deal_id)
        return Route(
            intent="log_activity",
            tool_name="log_activity",
            tool_args={
                "activity_type": ActivityType.NOTE.value,
                "body": note_body,
                "actor": actor,
                "deal_id": str(detail.deal.id),
                "idempotency_key": f"chat-note:{hashlib.sha256((str(detail.deal.id) + note_body).encode()).hexdigest()[:24]}",
            },
            requires_confirmation=True,
            confirmation_summary=f"Log CRM note on '{detail.deal.name}': \"{note_body[:120]}\"",
        )

    # 8. Communications / Call Transcripts / Email Threads search
    if any(tok in lower for tok in ("call", "transcript", "email", "emails", "objection", "competitor", "what happened")):
        comm_query = _extract_entity_phrase(
            text,
            (
                r"(?:about|mentioning|for|with|on)\s+",
                r"(?:search\s+(?:calls?|transcripts?|emails?)\s+(?:for|about)?\s*)",
            ),
        )
        kwargs: dict[str, Any] = {"limit": 6}
        if active_company_id and any(tok in lower for tok in ("this company", "that company", "this account", "that deal", "this deal")):
            kwargs["company_id"] = active_company_id
        elif comm_query:
            kwargs["query"] = comm_query
        elif "competitor" in lower:
            kwargs["query"] = "competitor"
        elif "economic buyer" in lower:
            kwargs["query"] = "economic buyer"
        return Route("search_communications", "search_communications", kwargs)

    # 9. Deal Inspection / Search Deals (without requiring UUIDs!)
    if any(tok in lower for tok in ("get deal", "show deal", "deal details", "inspect deal", "that deal", "this deal")):
        if ids:
            return Route("get_deal", "get_deal", {"deal_id": str(ids[0])})
        phrase = _extract_entity_phrase(text, (r"(?:get|show|inspect)\s+deal\s*(?:details\s*)?(?:for|at|named)?\s*",))
        if phrase:
            return Route("get_deal", "get_deal", {"query": phrase})
        if active_deal_id:
            return Route("get_deal", "get_deal", {"deal_id": active_deal_id})
        return Route("get_deal", None, error="Which deal would you like to inspect?")

    if "deal" in lower or "deals" in lower or "negotiation" in lower or "proposal" in lower:
        stage = _extract_stage(lower)
        min_amt = _extract_min_amount_dollars(lower)
        deal_query = _extract_entity_phrase(text, (r"deals?\s+(?:for|at|with|named)\s+",))
        return Route(
            "search_deals",
            "search_deals",
            {
                "query": deal_query,
                "stage": stage.value if stage else None,
                "min_amount_dollars": min_amt,
                "limit": 10,
            },
        )

    # 10. Company Dossier (by name or domain)
    if any(tok in lower for tok in ("tell me about", "dossier", "company overview", "account overview", "research ", "about company")):
        company_query = _extract_entity_phrase(
            text,
            (
                r"(?:tell me about|account overview for|company overview for|dossier for|research)\s+",
                r"about\s+company\s+",
            ),
        )
        if not company_query and active_company_id:
            company_query = active_company_id
        if company_query:
            return Route("get_company_dossier", "get_company_dossier", {"query": company_query})

    # 11. Lead Search
    if any(tok in lower for tok in ("search lead", "find lead", "show lead", "leads at", "leads for", "contacts at")):
        query = re.sub(
            r".*?(?:search|find|show|list)\s+(?:leads?|contacts?)\s*(?:for|at|named|with)?\s*",
            "",
            text,
            flags=re.I,
        ).strip()
        return Route("search_leads", "search_leads", {"query": query or None, "limit": 20})

    # 12. Optional Ollama structured JSON tool-calling planner for open-ended queries
    if use_ollama and provider is not None and provider.available():
        system = (
            "You are the Sales Pod planner. Pick ONE safe tool from: "
            "get_pipeline_snapshot, analyze_q4_risk, search_deals, get_company_dossier, "
            "search_leads, search_communications, list_approvals, list_signals. "
            'Return JSON: {"tool_name": "...", "arguments": {...}}. '
            "Never invent UUIDs or write mutations."
        )
        messages = [*(history or [])[-4:], {"role": "user", "content": text}]
        planned = provider.chat_json(messages, system_prompt=system)
        if planned and isinstance(planned.get("tool_name"), str):
            tool_name = planned["tool_name"]
            if tool_name in {
                "get_pipeline_snapshot",
                "analyze_q4_risk",
                "search_deals",
                "get_company_dossier",
                "search_leads",
                "search_communications",
                "list_approvals",
                "list_signals",
            }:
                args = planned.get("arguments")
                return Route(
                    intent=f"llm_{tool_name}",
                    tool_name=tool_name,
                    tool_args=args if isinstance(args, dict) else {},
                )

    return Route(
        "unsupported",
        None,
        {},
        (
            "I couldn't map that request to a safe CRM operation. Try asking about pipeline, Q4 risk, "
            "deals in a stage, a company name, call transcripts, approvals, or signals (or type 'help')."
        ),
    )
