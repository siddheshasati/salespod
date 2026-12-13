from __future__ import annotations

from fastapi.testclient import TestClient

from salespod.interfaces.http.api import create_app


def test_simulate_signal_endpoint(seeded_service) -> None:
    app = create_app(seeded_service)
    client = TestClient(app)

    response = client.post("/api/signals/simulate", json={"event_type": "new_cto"})
    assert response.status_code == 200
    data = response.json()
    assert data["event_type"] == "new_cto"
    assert "Chief Technology Officer" in data["headline"]
    assert data["relevance_score"] >= 85


def test_seed_stream_endpoint(seeded_service) -> None:
    app = create_app(seeded_service)
    client = TestClient(app)

    response = client.post("/api/signals/stream/seed", json={})
    assert response.status_code == 200
    events = response.json()
    assert len(events) == 5


def test_pipeline_execution_and_approval_inbox_flow(seeded_service) -> None:
    app = create_app(seeded_service)
    client = TestClient(app)

    # 1. Simulate a signal
    sim_res = client.post("/api/signals/simulate", json={"event_type": "funding_round"})
    assert sim_res.status_code == 200
    signal_id = sim_res.json()["id"]

    # 2. Run the 9-stage pipeline
    pipeline_res = client.post(f"/api/signals/{signal_id}/pipeline", json={"auto_approve": False})
    assert pipeline_res.status_code == 200
    pipeline_data = pipeline_res.json()
    assert pipeline_data["status"] == "ready_for_approval"
    approval_id = pipeline_data["approval_id"]
    assert approval_id is not None

    # 3. Check that it appears in /api/approvals
    approvals_res = client.get("/api/approvals")
    assert approvals_res.status_code == 200
    all_approvals = approvals_res.json()
    signal_approval = next((a for a in all_approvals if a["id"] == approval_id), None)
    assert signal_approval is not None
    assert signal_approval["status"] == "pending"
    assert signal_approval["risk_type"] == "signal_outreach_review"

    # 4. Decide "approved" via approval inbox endpoint with explicit variant selection
    decide_res = client.post(
        f"/api/approvals/{approval_id}/decision",
        json={
            "decision": "approved",
            "actor": "demo_manager",
            "note": "Looks great, send outreach",
            "variant_id": "variant_b_benchmark",
        },
    )
    assert decide_res.status_code == 200
    decided_data = decide_res.json()
    assert decided_data["status"] == "approved"
    assert decided_data["sandbox_send"] is not None
    assert decided_data["sandbox_send"]["subject"] == pipeline_data["email_variants"][1]["subject"]

    # 5. Verify audit events log the sandbox send with the same message_id
    audit_res = client.get("/api/audit/events")
    assert audit_res.status_code == 200
    audits = audit_res.json()
    sandbox_audits = [a for a in audits if a["event_type"] == "sandbox.email_sent"]
    assert sandbox_audits
    assert sandbox_audits[0]["entity_id"] == decided_data["sandbox_send"]["message_id"]


def test_new_cto_approval_targets_technical_buyer_not_economic_buyer(seeded_service) -> None:
    app = create_app(seeded_service)
    client = TestClient(app)

    sim_res = client.post("/api/signals/simulate", json={"event_type": "new_cto"})
    assert sim_res.status_code == 200
    signal_id = sim_res.json()["id"]

    pipeline_res = client.post(f"/api/signals/{signal_id}/pipeline", json={"auto_approve": False})
    assert pipeline_res.status_code == 200
    pipeline_data = pipeline_res.json()
    committee = pipeline_data["buying_committee"]
    tech_buyer = committee.get("technical_buyer")
    econ_buyer = committee.get("economic_buyer")

    decide_res = client.post(
        f"/api/approvals/{pipeline_data['approval_id']}/decision",
        json={"decision": "approved", "actor": "manager", "note": "Approved CTO outreach"},
    )
    assert decide_res.status_code == 200
    sandbox_send = decide_res.json()["sandbox_send"]
    assert sandbox_send is not None
    if (
        tech_buyer is not None
        and econ_buyer is not None
        and tech_buyer["email"] != econ_buyer["email"]
    ):
        assert tech_buyer["email"] in sandbox_send["recipient"]
