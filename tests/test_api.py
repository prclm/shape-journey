from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from shapejourney.api import create_app
from shapejourney.api_store import SQLiteStore, StoredResponse


def client_for(path: Path) -> TestClient:
    return TestClient(create_app(SQLiteStore(path)))


def create_session(client: TestClient, key: str = "create-1") -> dict:
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": key},
        json={"idea": "A sitting fox", "width_mm": 120, "height_mm": 100},
    )
    assert response.status_code == 201
    return response.json()


def test_session_creation_is_idempotent_and_lookup_is_read_only(tmp_path):
    client = client_for(tmp_path / "api.sqlite3")
    headers = {"Idempotency-Key": "create-1"}
    body = {"idea": "A sitting fox", "width_mm": 120, "height_mm": 100}

    first = client.post("/api/v1/sessions", headers=headers, json=body)
    replay = client.post("/api/v1/sessions", headers=headers, json=body)

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert first.headers["etag"] == '"session-1"'

    lookup = client.post("/api/v1/requests/lookup", json={"idempotency_key": "create-1"})
    assert lookup.status_code == 200
    assert lookup.json()["status"] == "found"
    assert lookup.json()["response"]["id"] == first.json()["id"]

    conflict = client.post(
        "/api/v1/sessions",
        headers=headers,
        json={"idea": "Different idea", "width_mm": 120, "height_mm": 100},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    missing = client.post("/api/v1/requests/lookup", json={"idempotency_key": "not-recorded"})
    assert missing.json() == {"status": "not_found", "uncertain": False}


def test_brief_patch_creates_revision_and_preserves_old_approval(tmp_path):
    client = client_for(tmp_path / "api.sqlite3")
    session = create_session(client)
    session_id = session["id"]

    approved = client.post(
        f"/api/v1/sessions/{session_id}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-1", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approved.status_code == 200
    assert approved.json()["approval"]["state"] == "approved"
    assert approved.json()["session_version"] == 2

    patched = client.patch(
        f"/api/v1/sessions/{session_id}/brief",
        headers={"Idempotency-Key": "patch-1", "If-Match": '"session-2"'},
        json={"changes": {"subject": "A red sitting fox", "constraints": {"width_mm": 140}}},
    )
    assert patched.status_code == 200
    assert patched.json()["current_brief_revision"] == 2
    assert patched.json()["session_version"] == 3
    assert patched.json()["brief_revision"]["approval"]["state"] == "not_approved"
    assert patched.json()["brief_revision"]["brief"]["constraints"]["width_mm"] == 140

    old_revision = client.get(
        f"/api/v1/sessions/{session_id}/brief-revisions/1",
    ).json()
    assert old_revision["approval"]["state"] == "approved"
    assert old_revision["brief"]["subject"] == "A sitting fox"

    stale_approval = client.post(
        f"/api/v1/sessions/{session_id}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-old", "If-Match": '"session-3"'},
        json={"decision": "approve"},
    )
    assert stale_approval.status_code == 409
    assert stale_approval.json()["error"]["code"] == "stale_brief_revision"

    approved_again = client.post(
        f"/api/v1/sessions/{session_id}/brief-revisions/2/approval",
        headers={"Idempotency-Key": "approve-2", "If-Match": '"session-3"'},
        json={"decision": "approve"},
    )
    assert approved_again.status_code == 200
    assert approved_again.json()["approval"]["state"] == "approved"


def test_generation_reference_stays_bound_to_its_approved_revision(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    client = TestClient(create_app(store))
    session = create_session(client)
    session_id = session["id"]
    approval = client.post(
        f"/api/v1/sessions/{session_id}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-for-generation", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approval.status_code == 200

    generation, replayed = store.execute_idempotently(
        "generation-1",
        "POST",
        f"/api/v1/sessions/{session_id}/generations",
        "sha256:test-generation-request",
        lambda connection: StoredResponse(
            202,
            store.insert_generation_reference(connection, "gen_1", session_id, 1),
        ),
    )
    assert generation.body["brief_revision"] == 1
    assert replayed is False

    patched = client.patch(
        f"/api/v1/sessions/{session_id}/brief",
        headers={"Idempotency-Key": "patch-after-generation", "If-Match": '"session-3"'},
        json={"changes": {"subject": "A red fox"}},
    )
    assert patched.status_code == 200
    assert patched.json()["current_brief_revision"] == 2
    generation_reference = store.get_generation_reference("gen_1")
    assert generation_reference is not None
    assert generation_reference["brief_revision"] == 1

    with store._connect() as connection:
        with pytest.raises(sqlite3.IntegrityError, match="generation brief revision is immutable"):
            connection.execute(
                "UPDATE generations SET brief_revision = 2 WHERE id = 'gen_1'",
            )


def test_stale_concurrent_brief_patches_allow_only_one_revision(tmp_path):
    database = tmp_path / "api.sqlite3"
    setup_client = client_for(database)
    session = create_session(setup_client)
    session_id = session["id"]
    url = f"/api/v1/sessions/{session_id}/brief"

    def patch(subject: str, key: str) -> int:
        with client_for(database) as client:
            result = client.patch(
                url,
                headers={"Idempotency-Key": key, "If-Match": '"session-1"'},
                json={"changes": {"subject": subject}},
            )
            return result.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda values: patch(*values),
            [("Fox A", "patch-a"), ("Fox B", "patch-b")],
        ))

    assert sorted(results) == [200, 412]
    snapshot = setup_client.get(f"/api/v1/sessions/{session_id}").json()
    assert snapshot["current_brief_revision"] == 2
    assert snapshot["session_version"] == 2


def test_session_and_idempotency_state_survive_store_reopen(tmp_path):
    database = tmp_path / "api.sqlite3"
    first_client = client_for(database)
    created = create_session(first_client)
    approved = first_client.post(
        f"/api/v1/sessions/{created['id']}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-before-restart", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approved.status_code == 200

    reopened = client_for(database)
    restored = reopened.get(f"/api/v1/sessions/{created['id']}")
    restored_revision = reopened.get(
        f"/api/v1/sessions/{created['id']}/brief-revisions/1",
    )
    lookup = reopened.post("/api/v1/requests/lookup", json={"idempotency_key": "create-1"})

    assert restored.status_code == 200
    assert restored.json()["session_version"] == 2
    assert restored.json()["state"] == "approved"
    assert restored_revision.json()["approval"]["state"] == "approved"
    assert restored.json()["brief_revision"]["brief"]["refinement"]["history"] == []
    assert restored_revision.json()["work_title"]["state"] == "unavailable"
    assert lookup.json()["status"] == "found"


def test_invalid_session_dimensions_are_rejected(tmp_path):
    client = client_for(tmp_path / "api.sqlite3")
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "invalid"},
        json={"idea": "Fox", "width_mm": 1001, "height_mm": 100},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_dimensions"

    missing_key = client.post(
        "/api/v1/sessions",
        json={"idea": "Fox"},
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["error"]["code"] == "idempotency_key_required"


def test_request_body_limit_rejects_large_payloads(tmp_path):
    client = client_for(tmp_path / "api.sqlite3")
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "large"},
        json={"idea": "x" * (1024 * 1024)},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


def test_parallel_duplicate_creation_returns_one_session(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    body = {"idea": "A sitting fox", "width_mm": 120, "height_mm": 100}

    def create() -> dict:
        with TestClient(create_app(store)) as client:
            response = client.post(
                "/api/v1/sessions",
                headers={"Idempotency-Key": "concurrent-create"},
                json=body,
            )
            assert response.status_code == 201
            return response.json()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create(), range(2)))
    assert results[0] == results[1]


def test_expired_idempotency_lookup_is_uncertain(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3", idempotency_retention=timedelta(seconds=-1))
    client = TestClient(create_app(store))
    create_session(client)

    result = client.post("/api/v1/requests/lookup", json={"idempotency_key": "create-1"})
    assert result.json() == {"status": "unknown", "uncertain": True}

    replay = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "create-1"},
        json={"idea": "A sitting fox", "width_mm": 120, "height_mm": 100},
    )
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "idempotency_expired"


def test_concurrent_approval_decisions_use_snapshot_version(tmp_path):
    database = tmp_path / "api.sqlite3"
    client = client_for(database)
    session = create_session(client)
    url = f"/api/v1/sessions/{session['id']}/brief-revisions/1/approval"

    def decide(decision: str, key: str) -> int:
        with client_for(database) as decision_client:
            result = decision_client.post(
                url,
                headers={"Idempotency-Key": key, "If-Match": '"session-1"'},
                json={"decision": decision},
            )
            return result.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(
            lambda values: decide(*values),
            [("approve", "approve-concurrent"), ("reject", "reject-concurrent")],
        ))

    assert sorted(results) == [200, 412]


def test_approval_decision_cannot_be_changed_without_a_new_revision(tmp_path):
    client = client_for(tmp_path / "api.sqlite3")
    session = create_session(client)
    url = f"/api/v1/sessions/{session['id']}/brief-revisions/1/approval"

    approved = client.post(
        url,
        headers={"Idempotency-Key": "approve-once", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    rejected_after_approval = client.post(
        url,
        headers={"Idempotency-Key": "reject-later", "If-Match": '"session-2"'},
        json={"decision": "reject"},
    )

    assert approved.status_code == 200
    assert rejected_after_approval.status_code == 409
    assert rejected_after_approval.json()["error"]["code"] == "approval_already_decided"
    assert client.get(f"/api/v1/sessions/{session['id']}").json()["session_version"] == 2
