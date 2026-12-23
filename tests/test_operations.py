from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event

import pytest
from fastapi.testclient import TestClient

from shapejourney.api import create_app
from shapejourney.api_store import IdempotencyConflict, SQLiteStore
from shapejourney.operations import (
    OperationService,
    ProviderOutcomeUnknown,
    ProviderRejected,
    ProviderResult,
)


def test_provider_reservation_precedes_handoff_and_duplicates_do_not_call_provider(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    service = OperationService(store)
    provider_started = Event()
    finish_provider = Event()
    provider_calls = 0

    def provider_call() -> ProviderResult:
        nonlocal provider_calls
        provider_calls += 1
        lookup = store.lookup_idempotency("paid-request")
        assert lookup["status"] == "found"
        assert lookup["operation"]["state"] == "running"
        assert lookup["operation"]["provider_handoff_started"] is True
        provider_started.set()
        assert finish_provider.wait(timeout=5)
        return ProviderResult("provider-request-1", "generation-1")

    with ThreadPoolExecutor(max_workers=1) as executor:
        original_future = executor.submit(
            service.submit,
            "paid-request",
            "POST",
            "/api/v1/generations",
            "sha256:request",
            provider_call,
        )
        assert provider_started.wait(timeout=5)
        duplicate, replayed = service.submit(
            "paid-request",
            "POST",
            "/api/v1/generations",
            "sha256:request",
            provider_call,
        )
        finish_provider.set()
        original, original_replayed = original_future.result(timeout=5)

    assert provider_calls == 1
    assert original_replayed is False
    assert replayed is True
    assert duplicate == original
    operation = store.get_operation(original.body["operation_id"])
    assert operation["state"] == "succeeded"
    assert operation["provider_request_id"] == "provider-request-1"
    assert operation["result_resource_id"] == "generation-1"


def test_provider_outcomes_are_persisted_and_replay_never_retries(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    service = OperationService(store)
    calls = 0

    def unknown_provider() -> ProviderResult:
        nonlocal calls
        calls += 1
        raise ProviderOutcomeUnknown("Connection dropped after sending request.")

    response, replayed = service.submit(
        "uncertain-request",
        "POST",
        "/api/v1/generations",
        "sha256:uncertain",
        unknown_provider,
    )
    replay, was_replayed = service.submit(
        "uncertain-request",
        "POST",
        "/api/v1/generations",
        "sha256:uncertain",
        unknown_provider,
    )

    assert replayed is False
    assert was_replayed is True
    assert replay == response
    assert calls == 1
    assert store.get_operation(response.body["operation_id"])["state"] == "outcome_unknown"

    with pytest.raises(IdempotencyConflict):
        service.submit(
            "uncertain-request",
            "POST",
            "/api/v1/generations",
            "sha256:different",
            unknown_provider,
        )
    assert calls == 1

    rejected, _ = service.submit(
        "rejected-request",
        "POST",
        "/api/v1/generations",
        "sha256:rejected",
        lambda: (_ for _ in ()).throw(ProviderRejected("quota_exceeded", "Provider rejected the request.")),
    )
    rejected_operation = store.get_operation(rejected.body["operation_id"])
    assert rejected_operation["state"] == "failed"
    assert rejected_operation["error_code"] == "quota_exceeded"

    invalid, _ = service.submit(
        "invalid-result",
        "POST",
        "/api/v1/generations",
        "sha256:invalid-result",
        lambda: None,
    )
    invalid_operation = store.get_operation(invalid.body["operation_id"])
    assert invalid_operation["state"] == "outcome_unknown"
    assert invalid_operation["error_code"] == "invalid_provider_result"


def test_restart_cancels_queued_and_marks_running_unknown_without_retry(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    store.reserve_operation("queued-key", "POST", "/paid", "queued-fingerprint", "queued-op")
    store.reserve_operation("running-key", "POST", "/paid", "running-fingerprint", "running-op")
    assert store.begin_provider_handoff("running-op") is True

    recovered = SQLiteStore(database)

    queued = recovered.get_operation("queued-op")
    running = recovered.get_operation("running-op")
    assert queued["state"] == "cancelled"
    assert queued["stage"] == "cancelled_after_restart_before_handoff"
    assert running["state"] == "outcome_unknown"
    assert running["stage"] == "outcome_unknown_after_restart"
    assert recovered.lookup_idempotency("queued-key")["operation"]["state"] == "cancelled"
    assert recovered.lookup_idempotency("running-key")["operation"]["state"] == "outcome_unknown"


def test_existing_idempotency_table_is_migrated_without_losing_records(tmp_path):
    database = tmp_path / "api.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        """
        CREATE TABLE idempotency_records (
            key TEXT PRIMARY KEY,
            method TEXT NOT NULL,
            target_path TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            response_status INTEGER NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT INTO idempotency_records
        VALUES ('legacy-key', 'POST', '/api/v1/sessions', 'fingerprint',
                201, '{"id":"ses_legacy"}', '2025-01-01T00:00:00Z',
                '2099-01-01T00:00:00Z')
        """
    )
    connection.commit()
    connection.close()

    store = SQLiteStore(database)

    assert store.lookup_idempotency("legacy-key") == {
        "status": "found",
        "method": "POST",
        "target_path": "/api/v1/sessions",
        "request_fingerprint": "fingerprint",
        "response_status": 201,
        "response": {"id": "ses_legacy"},
    }


def test_operation_lookup_and_cancellation_use_etags_and_idempotency(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    store.reserve_operation("original-key", "POST", "/paid", "fingerprint", "operation-1")
    client = TestClient(create_app(store))

    snapshot = client.get("/api/v1/operations/operation-1")
    assert snapshot.status_code == 200
    assert snapshot.headers["etag"] == '"operation-1"'
    assert snapshot.json()["state"] == "queued"

    stale = client.post(
        "/api/v1/operations/operation-1/cancellation",
        headers={"Idempotency-Key": "stale-cancel", "If-Match": '"operation-2"'},
        json={},
    )
    assert stale.status_code == 412

    cancelled = client.post(
        "/api/v1/operations/operation-1/cancellation",
        headers={"Idempotency-Key": "cancel-1", "If-Match": '"operation-1"'},
        json={},
    )
    assert cancelled.status_code == 202
    assert cancelled.headers["etag"] == '"operation-2"'
    assert cancelled.json()["state"] == "cancelled"

    replay = client.post(
        "/api/v1/operations/operation-1/cancellation",
        headers={"Idempotency-Key": "cancel-1", "If-Match": '"operation-1"'},
        json={},
    )
    assert replay.status_code == 202
    assert replay.json() == cancelled.json()
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "cancel-1"},
    )
    assert lookup.json()["operation"]["state"] == "cancelled"


def test_cancellation_after_handoff_is_only_a_request(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    store.reserve_operation("original-key", "POST", "/paid", "fingerprint", "operation-1")
    assert store.begin_provider_handoff("operation-1") is True
    client = TestClient(create_app(store))

    response = client.post(
        "/api/v1/operations/operation-1/cancellation",
        headers={"Idempotency-Key": "cancel-running", "If-Match": '"operation-2"'},
        json={},
    )

    assert response.status_code == 202
    assert response.json()["state"] == "running"
    assert response.json()["cancellation_requested"] is True
    assert response.json()["provider_handoff_started"] is True
    assert response.headers["etag"] == '"operation-3"'
