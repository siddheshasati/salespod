# Bug Fixes & Hardening Report

This document records the issues identified during a full-stack audit of **Sales Pod** and the concrete fixes applied across the backend, database migrations, HTTP API, frontend Command Center, tests, and documentation.

---

## 1. Summary of Issues Fixed

| # | Area | Issue | Fix Applied | Files Modified |
| :--- | :--- | :--- | :--- | :--- |
| 1 | Signal Workflow & Approvals | `new_cto` and `tech_stack_change` approvals emailed `economic_buyer` instead of the mapped `technical_buyer` / `champion`. | Persisted `target_recipient` and `email_variants` in `signal.payload_json` and unified dispatch logic in `SignalWorkflowOrchestrator.dispatch_in_session`. | [`signal_workflow.py`](file:///d:/salespod/src/salespod/application/signal_workflow.py), [`approvals.py`](file:///d:/salespod/src/salespod/interfaces/http/approvals.py) |
| 2 | Signal Workflow Idempotency | Re-running `execute_pipeline` on an already-decided signal reverted `processed` status to `acknowledged` or sent duplicate sandbox emails. | Added approval-status guard in `execute_pipeline` to preserve `processed`/`rejected` state and return stored `sandbox_send` without duplicate sends; incremented `approval.version` on `auto_approve`. | [`signal_workflow.py`](file:///d:/salespod/src/salespod/application/signal_workflow.py) |
| 3 | Sandbox Receipt & Variant Selection | Frontend fabricated a synthetic `sandbox_send` receipt (`message_id`, `recipient`, `mock_smtp_sandbox`) instead of using backend delivery data; modal variant selection was ignored. | Added `variant_id` to `ApprovalDecisionRequest` and `sandbox_send` to `ApprovalRecord`; updated frontend modal to pass `selectedVariant.variant_id` and render the persisted backend `sandbox_send`. | [`schemas.py`](file:///d:/salespod/src/salespod/interfaces/http/schemas.py), [`approvals.py`](file:///d:/salespod/src/salespod/interfaces/http/approvals.py), [`api.ts`](file:///d:/salespod/frontend/src/api.ts), [`types.ts`](file:///d:/salespod/frontend/src/types.ts), [`App.tsx`](file:///d:/salespod/frontend/src/App.tsx) |
| 4 | Compliance Engine | `_evaluate_compliance` returned hardcoded `compliant=True` / `0.04` regardless of email content, and generated bodies lacked an opt-out footer. | Added a CAN-SPAM opt-out & sender identity footer to `_generate_email_variants` and implemented real rule evaluation across all 5 gates in `_evaluate_compliance`. | [`signal_workflow.py`](file:///d:/salespod/src/salespod/application/signal_workflow.py), [`App.tsx`](file:///d:/salespod/frontend/src/App.tsx) |
| 5 | Frontend Error Parsing & Hardcodes | `api.ts` dropped FastAPI `{ detail }` validation errors; sidebar approval badge (`5`), Forecast Watch copy, and modal compliance text were hardcoded; simulator sent `tech_stack` instead of `tech_stack_change`. | Parsed FastAPI `detail` arrays/strings in `request()`; bound sidebar/mobile badges and Forecast Watch copy to live `overview.risk_counts`; rendered dynamic compliance values and aligned `tech_stack_change`. | [`api.ts`](file:///d:/salespod/frontend/src/api.ts), [`App.tsx`](file:///d:/salespod/frontend/src/App.tsx) |
| 6 | FastAPI App Lifecycle | Importing `salespod.interfaces.http.api` ran `create_app()` and migrated `data/salespod.db` at import time; routes re-instantiated services per request. | Replaced eager `app = create_app()` with lazy module `__getattr__` for `"app"` and injected `SignalWorkflowOrchestrator`, `SignalService`, and `PolicyEngine` via `Depends`. | [`api.py`](file:///d:/salespod/src/salespod/interfaces/http/api.py) |
| 7 | Alembic Migration `0003` | `downgrade()` dropped `ix_call_transcripts_deal_id` but left `fk_call_transcripts_deal_id_deals` behind. | Updated `downgrade()` to drop `fk_call_transcripts_deal_id_deals` (using `batch_alter_table` on SQLite) before dropping the index. | [`0003_transcript_link_constraints.py`](file:///d:/salespod/migrations/versions/0003_transcript_link_constraints.py) |
| 8 | Documentation Alignment | `docs/pipeline.md` and `docs/architecture.md` had mismatched status strings, rule names, table names, and module paths. | Aligned `docs/pipeline.md` and `docs/architecture.md` with actual code contracts, schema table/column names, and module layout. | [`pipeline.md`](file:///d:/salespod/docs/pipeline.md), [`architecture.md`](file:///d:/salespod/docs/architecture.md) |

---

## 2. Detailed Technical Breakdown

### 2.1 Signal Workflow, Target Recipient & Sandbox Dispatch Unification
- **Root cause:** `SignalWorkflowOrchestrator.execute_pipeline` routed `new_cto` and `tech_stack_change` signals to `technical_buyer` (or `champion`), drafted personalized copy for that persona, but never persisted `target_recipient` into `signal.payload_json`. Meanwhile, `ApprovalRepository._dispatch_signal_sandbox` duplicated sandbox dispatch logic and unconditionally selected `committee["economic_buyer"]`.
- **Fix:**
  - `execute_pipeline` now stores `target_recipient` and `email_variants` in `signal.payload_json` and checks `approval.status` before mutating state—preventing status regression (`processed` -> `acknowledged`) or duplicate email dispatch on re-runs.
  - `SignalWorkflowOrchestrator.dispatch_in_session` now serves as the single dispatch implementation used by both `ApprovalRepository._dispatch_signal_sandbox` and `dispatch_approved_outreach`, resolving the stored `target_recipient` and optional `variant_id`.
  - Dispatched `sandbox_send` metadata is saved to `signal.payload_json["sandbox_send"]` and returned on `ApprovalRecord.sandbox_send`.

### 2.2 Compliance Evaluation & Email Footer
- **Root cause:** `_evaluate_compliance` returned static passing results even though `_generate_email_variants` omitted an unsubscribe footer.
- **Fix:** Added a standard corporate sender and opt-out footer to all three generated email variants, and updated `_evaluate_compliance` to inspect `subject`, `body`, and `target.email` domain against all 5 rules (`opt_out_notice`, `truth_in_advertising`, `sender_identity`, `tone_and_safety`, `data_privacy`), computing `compliant` and `risk_score` dynamically.

### 2.3 Frontend Command Center Fixes
- **Error surfacing:** `request()` in [`frontend/src/api.ts`](file:///d:/salespod/frontend/src/api.ts) now extracts FastAPI `detail` messages (both string and validation error arrays) in addition to domain `{ code, message }` errors.
- **Real delivery telemetry & variant selection:** `SignalPipelineModal` passes the selected `variant_id` on approval and displays the server-returned `sandbox_send.message_id` and `sandbox_send.recipient`.
- **Live dashboard indicators:** Replaced the hardcoded `'5'` approval badge and static Forecast Watch copy with live counts from `overview.risk_counts`, and replaced static compliance badge text with `pipeline.compliance_check` values.

### 2.4 Database Migration & API Import Hygiene
- **Migration reversibility:** [`0003_transcript_link_constraints.py`](file:///d:/salespod/migrations/versions/0003_transcript_link_constraints.py) now drops `fk_call_transcripts_deal_id_deals` cleanly during `downgrade()`.
- **Lazy app creation:** [`api.py`](file:///d:/salespod/src/salespod/interfaces/http/api.py) no longer executes `create_app()` (and DB migrations) on module import; `app` remains accessible lazily via module `__getattr__` for ASGI servers that reference `salespod.interfaces.http.api:app`.

---

## 3. Regression Tests Added

- [`tests/integration/test_signal_workflow.py`](file:///d:/salespod/tests/integration/test_signal_workflow.py):
  - `test_signal_workflow_rerun_is_idempotent_and_preserves_processed_state`
  - `test_signal_compliance_check_flags_non_compliant_draft`
- [`tests/api/test_signal_api.py`](file:///d:/salespod/tests/api/test_signal_api.py):
  - Updated `test_pipeline_execution_and_approval_inbox_flow` to verify `variant_id` selection and matching `sandbox_send.message_id` in `AuditEvent`.
  - Added `test_new_cto_approval_targets_technical_buyer_not_economic_buyer`.
- [`tests/integration/test_migrations.py`](file:///d:/salespod/tests/integration/test_migrations.py):
  - Asserted `fk_call_transcripts_deal_id_deals` is removed on downgrade to `0002_control_plane`.

---

## 4. Verification Results

- `ruff check .` — **0 errors**
- `npm --prefix frontend run build` (`tsc -b && vite build`) — **0 errors**
- `pytest -v` — **31/31 passed** *(Note: on Windows, `TestClient` and `asyncio.run` tests require running outside a network-restricted sandbox because Python's Windows event loop uses loopback TCP `socketpair()`).*

