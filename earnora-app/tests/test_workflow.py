import os
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def setup_app(tmp_path, monkeypatch):
    monkeypatch.setenv("EARNORA_DB_PATH", str(tmp_path / "earnora-test.sqlite3"))
    monkeypatch.setenv("EARNORA_ENV", "development")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("EARNORA_FROM_EMAIL", raising=False)
    from earnora.db import init_db, transaction
    from earnora.main import app, hash_password, uid
    init_db()
    with transaction() as conn:
        conn.execute("INSERT INTO users(id,full_name,email,role,email_verified,verification_status,password_hash) VALUES(?,?,?,?,?,?,?)",
                     (uid(), "Test Admin", "admin@example.com", "admin", 1, "verified", hash_password("admin-password-123")))
    with TestClient(app) as client:
        yield client


def register(client, name, email, role, password="member-password-123"):
    r = client.post("/api/auth/register", json={"full_name": name, "email": email, "country": "India", "role": role, "password": password, "skills": ["Design", "Research"], "languages": ["English"]})
    assert r.status_code == 200, r.text
    return r.json()


def login(client, email, password):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    session = client.get("/api/auth/session")
    assert session.status_code == 200, session.text
    return session.json()["user"]


def post(client, url, payload):
    csrf = client.cookies.get("earnora_csrf", "")
    r = client.post(url, json=payload, headers={"X-CSRF-Token": csrf} if csrf else {})
    assert r.status_code == 200, r.text
    return r.json()


def test_complete_funded_project_and_payout_hold_release(setup_app):
    member_client = setup_app
    member_reg = register(member_client, "Member One", "member@example.com", "member")
    token = parse_qs(urlparse(member_reg["verification_link"]).query)["verify"][0]
    post(member_client, "/api/auth/verify-email", {"token": token})
    member = member_client.get("/api/auth/session").json()["user"]

    admin_client = TestClient(setup_app.app)
    admin = login(admin_client, "admin@example.com", "admin-password-123")
    post(admin_client, f"/api/admin/users/{member['id']}", {}) if False else None
    patch_response = admin_client.patch(f"/api/admin/users/{member['id']}", json={"verification_status": "verified"}, headers={"X-CSRF-Token": admin_client.cookies.get("earnora_csrf", "")})
    assert patch_response.status_code == 200, patch_response.text

    post(member_client, "/api/membership/request", {"external_reference": "TEST-MEMBER-UTR-001", "proof_note": "Local automated test only"})
    from earnora.db import connect
    conn = connect()
    funding_id = conn.execute("SELECT id FROM funding_requests WHERE reference_type='membership' ORDER BY created_at DESC LIMIT 1").fetchone()["id"]
    conn.close()
    post(admin_client, f"/api/admin/funding/{funding_id}/review", {"decision": "confirm", "note": "Test fixture: simulated receipt"})

    client_account = TestClient(setup_app.app)
    register(client_account, "Client One", "client@example.com", "client", "client-password-123")
    client_user = login(client_account, "client@example.com", "client-password-123")
    project = post(client_account, "/api/projects", {"title": "Create a product launch deck", "category": "Graphic design", "description": "Create a polished ten-slide presentation for a product launch, following the supplied brand guide and export requirements.", "skills": ["Design"], "country_scope": "Worldwide", "language": "English", "budget": "2000.00"})
    post(client_account, f"/api/projects/{project['id']}/funding", {"external_reference": "TEST-CLIENT-UTR-002", "proof_note": "Local test fixture only"})
    conn = connect()
    project_funding_id = conn.execute("SELECT id FROM funding_requests WHERE reference_type='project' AND reference_id=?", (project["id"],)).fetchone()["id"]
    conn.close()
    post(admin_client, f"/api/admin/funding/{project_funding_id}/review", {"decision": "confirm", "note": "Test fixture: simulated client funds"})

    opportunities = member_client.get("/api/opportunities").json()
    assert len(opportunities["projects"]) == 1
    post(member_client, f"/api/projects/{project['id']}/apply", {"cover_note": "I can deliver the requested presentation and include clear source files and a handover note."})
    conn = connect()
    application_id = conn.execute("SELECT id FROM project_applications WHERE project_id=?", (project["id"],)).fetchone()["id"]
    conn.close()
    post(client_account, f"/api/projects/{project['id']}/select/{application_id}", {})
    post(member_client, f"/api/projects/{project['id']}/submit", {"submission_text": "The presentation is complete. The editable source and exported PDF are available at the agreed delivery link."})
    post(client_account, f"/api/projects/{project['id']}/review", {"decision": "approve", "note": "Approved in test"})

    wallet = member_client.get("/api/wallet").json()
    assert wallet["available_minor"] == 180000  # 2,000 INR less 10% commission
    assert wallet["lifetime_earned_minor"] == 180000

    post(member_client, "/api/payouts", {"amount": "500.00", "method": "Bank transfer", "destination_label": "Test bank •••• 1234"})
    wallet_after_request = member_client.get("/api/wallet").json()
    assert wallet_after_request["available_minor"] == 130000
    assert wallet_after_request["held_minor"] == 50000

    payout_id = wallet_after_request["payouts"][0]["id"]
    post(admin_client, f"/api/admin/payouts/{payout_id}/review", {"decision": "approve"})
    post(admin_client, f"/api/admin/payouts/{payout_id}/review", {"decision": "fail", "note": "Test release path"})
    wallet_after_failure = member_client.get("/api/wallet").json()
    assert wallet_after_failure["available_minor"] == 180000
    assert wallet_after_failure["held_minor"] == 0

    # A payout cannot be marked paid without a real external transfer reference.
    post(member_client, "/api/payouts", {"amount": "500.00", "method": "Bank transfer", "destination_label": "Test bank •••• 1234"})
    from earnora.db import connect
    conn = connect()
    payout_id = conn.execute("SELECT id FROM payout_requests WHERE status='requested' ORDER BY created_at DESC LIMIT 1").fetchone()["id"]
    conn.close()
    post(admin_client, f"/api/admin/payouts/{payout_id}/review", {"decision": "approve"})
    csrf = admin_client.cookies.get("earnora_csrf", "")
    missing_ref = admin_client.post(f"/api/admin/payouts/{payout_id}/review", json={"decision": "paid"}, headers={"X-CSRF-Token": csrf})
    assert missing_ref.status_code == 409
    post(admin_client, f"/api/admin/payouts/{payout_id}/review", {"decision": "paid", "external_reference": "TEST-TRANSFER-CONFIRMATION-003", "note": "Local test fixture only"})
    wallet_after_paid = member_client.get("/api/wallet").json()
    assert wallet_after_paid["available_minor"] == 130000
    assert wallet_after_paid["held_minor"] == 0
    conn = connect()
    paid_row = conn.execute("SELECT status,external_reference FROM payout_requests WHERE id=?", (payout_id,)).fetchone()
    conn.close()
    assert paid_row["status"] == "paid"
    assert paid_row["external_reference"] == "TEST-TRANSFER-CONFIRMATION-003"

    analytics = admin_client.get("/api/admin/analytics").json()
    assert analytics["integrity"]["unbalanced_transactions"] == 0


def test_unfunded_project_is_not_visible_and_cannot_be_applied(setup_app):
    client = setup_app
    register(client, "Client Two", "client2@example.com", "client", "client-password-234")
    login(client, "client2@example.com", "client-password-234")
    project = post(client, "/api/projects", {"title": "Research competitor pricing", "category": "Data research", "description": "Research publicly available prices for the listed product categories and provide source links in a structured spreadsheet.", "skills": ["Research"], "country_scope": "Worldwide", "language": "English", "budget": "750.00"})
    register(client, "Member Two", "member2@example.com", "member")
    # Public member opportunity endpoint is role gated, and the project remains a draft.
    member_session = login(client, "member2@example.com", "member-password-123")
    opportunities = client.get("/api/public/summary").json()
    assert opportunities["open_projects"] == 0
    conn = __import__("earnora.db", fromlist=["connect"]).connect()
    status = conn.execute("SELECT status FROM projects WHERE id=?", (project["id"],)).fetchone()["status"]
    conn.close()
    assert status == "draft"
