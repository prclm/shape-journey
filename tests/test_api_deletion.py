from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from shapejourney.api import create_app
from shapejourney.api_store import SQLiteStore, _timestamp, _utc_now
from shapejourney.artifact_storage import ArtifactStorage
from shapejourney.deletion_service import DeletionService
from shapejourney.generation_service import GenerationService


def _new_session(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "create"},
        json={"idea": "A sitting fox"},
    )
    assert response.status_code == 201
    return response.json()


def _seed_raw_artifact(
    store: SQLiteStore,
    storage: ArtifactStorage,
    session_id: str,
) -> tuple[str, str]:
    generation_id = "gen_" + "a" * 32
    candidate_id = "cand_" + "b" * 32
    artifact_id = "c" * 32
    content = b"raw-image"
    storage.write(artifact_id, content)
    now = _timestamp(_utc_now())
    with store._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            INSERT INTO generations (
                id, session_id, brief_revision, created_at, updated_at,
                state, candidate_count, settings_json
            ) VALUES (?, ?, 1, ?, ?, 'completed', 1, '{}')
            """,
            (generation_id, session_id, now, now),
        )
        connection.execute(
            """
            INSERT INTO candidates (
                id, generation_id, ordinal, state, raw_artifact_id, created_at, updated_at
            ) VALUES (?, ?, 1, 'completed', ?, ?, ?)
            """,
            (candidate_id, generation_id, artifact_id, now, now),
        )
        store._insert_artifact(connection, {
            "id": artifact_id,
            "session_id": session_id,
            "generation_id": generation_id,
            "candidate_id": candidate_id,
            "run_id": None,
            "brief_revision": 1,
            "kind": "raw_image",
            "content_type": "image/png",
            "size_bytes": len(content),
            "sha256": sha256(content).hexdigest(),
            "relative_path": f"{artifact_id}.bin",
        })
        connection.commit()
    return artifact_id, generation_id


def test_session_delete_is_idempotent_and_tombstones_resource(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    client = TestClient(create_app(store))
    session = _new_session(client)
    url = f"/api/v1/sessions/{session['id']}"
    headers = {"Idempotency-Key": "delete-session", "If-Match": '"session-1"'}

    invalid_body = client.request("DELETE", url, headers=headers, json={"force": True})
    assert invalid_body.status_code == 422

    first = client.delete(url, headers=headers)
    replay = client.delete(url, headers=headers)

    assert first.status_code == 202
    assert replay.json() == first.json()
    assert client.get(first.headers["location"]).json()["state"] == "succeeded"
    deleted = client.get(url)
    assert deleted.status_code == 410
    assert deleted.json()["error"]["code"] == "session_deleted"
    original_create_replay = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "create"},
        json={"idea": "A sitting fox"},
    )
    assert original_create_replay.status_code == 410
    assert original_create_replay.json()["error"]["code"] == "idempotency_resource_deleted"
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "delete-session"},
    )
    assert lookup.json()["deletion_operation"]["state"] == "succeeded"


def test_artifact_delete_waits_for_references_and_removes_file(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    storage = ArtifactStorage(tmp_path / "artifacts")
    client = TestClient(create_app(store, artifact_storage=storage))
    session = _new_session(client)
    artifact_id, _ = _seed_raw_artifact(store, storage, session["id"])

    response = client.delete(
        f"/api/v1/artifacts/{artifact_id}",
        headers={"Idempotency-Key": "delete-artifact", "If-Match": '"session-1"'},
    )

    assert response.status_code == 202
    deletion = client.get(response.headers["location"])
    assert deletion.json()["state"] == "succeeded"
    assert not storage.path(artifact_id).exists()
    downloaded = client.get(f"/api/v1/artifacts/{artifact_id}")
    assert downloaded.status_code == 410
    assert downloaded.json()["error"]["code"] == "artifact_deleted"


def test_artifact_paths_can_be_shared_and_migrate_from_unique_schema(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    with store._connect() as connection:
        connection.execute(
            "CREATE UNIQUE INDEX legacy_artifact_relative_path ON artifacts(relative_path)"
        )
    store = SQLiteStore(database)
    storage = ArtifactStorage(tmp_path / "artifacts")
    client = TestClient(create_app(store, artifact_storage=storage))
    session = _new_session(client)
    artifact_id, _ = _seed_raw_artifact(store, storage, session["id"])
    second_id = "d" * 32
    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO artifacts (
                id, session_id, generation_id, candidate_id, run_id, brief_revision,
                kind, content_type, size_bytes, sha256, relative_path, created_at
            )
            SELECT ?, session_id, generation_id, candidate_id, run_id, brief_revision,
                kind, content_type, size_bytes, sha256, relative_path, created_at
            FROM artifacts WHERE id = ?
            """,
            (second_id, artifact_id),
        )
    shared_path = storage.path(artifact_id)

    first_delete = client.delete(
        f"/api/v1/artifacts/{artifact_id}",
        headers={"Idempotency-Key": "delete-first-shared", "If-Match": '"session-1"'},
    )
    first_state = client.get(first_delete.headers["location"]).json()

    assert first_state["state"] == "succeeded"
    assert shared_path.exists()
    assert client.get(f"/api/v1/artifacts/{second_id}").status_code == 200

    current = client.get(f"/api/v1/sessions/{session['id']}").json()
    second_delete = client.delete(
        f"/api/v1/artifacts/{second_id}",
        headers={
            "Idempotency-Key": "delete-last-shared",
            "If-Match": f'"session-{current["session_version"]}"',
        },
    )

    assert client.get(second_delete.headers["location"]).json()["state"] == "succeeded"
    assert not shared_path.exists()


def test_unknown_provider_outcome_blocks_session_delete_until_resolved(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    client = TestClient(create_app(store))
    session = _new_session(client)
    operation_id = "op_" + "d" * 32
    generation_id = "gen_" + "e" * 32
    now = _timestamp(_utc_now())
    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO operations (
                id, kind, method, target_path, request_fingerprint, idempotency_key,
                session_id, state, stage, provider_handoff_started, operation_version,
                created_at, updated_at
            ) VALUES (?, 'provider_request', 'POST', ?, 'sha256:test', 'provider-key',
                ?, 'outcome_unknown', 'outcome_unknown', 1, 1, ?, ?)
            """,
            (
                operation_id,
                f"/api/v1/sessions/{session['id']}/generations",
                session["id"],
                now,
                now,
            ),
        )
        connection.execute(
            """
            INSERT INTO generations (
                id, session_id, brief_revision, created_at, updated_at, operation_id,
                state, candidate_count, settings_json
            ) VALUES (?, ?, 1, ?, ?, ?, 'outcome_unknown', 0, '{}')
            """,
            (generation_id, session["id"], now, now, operation_id),
        )

    deleted = client.delete(
        f"/api/v1/sessions/{session['id']}",
        headers={"Idempotency-Key": "delete-unknown-session", "If-Match": '"session-1"'},
    )
    deletion = client.get(deleted.headers["location"]).json()
    assert deletion["state"] == "blocked"
    assert deletion["blockers"] == [{
        "kind": "provider_operation",
        "id": operation_id,
        "state": "outcome_unknown",
    }]
    assert client.get(f"/api/v1/sessions/{session['id']}").status_code == 200

    operation = client.get(f"/api/v1/operations/{operation_id}")
    resolution = client.post(
        f"/api/v1/operations/{operation_id}/resolution",
        headers={
            "Idempotency-Key": "resolve-provider-outcome",
            "If-Match": operation.headers["etag"],
        },
        json={"outcome": "not_executed"},
    )

    assert resolution.status_code == 200
    assert resolution.json()["state"] == "cancelled"
    assert client.get(f"/api/v1/sessions/{session['id']}").status_code == 410


def test_session_delete_requests_cooperative_local_processing_cancellation(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    storage = ArtifactStorage(tmp_path / "artifacts")
    client = TestClient(create_app(store, artifact_storage=storage))
    session = _new_session(client)
    artifact_id, generation_id = _seed_raw_artifact(store, storage, session["id"])
    candidate_id = "cand_" + "b" * 32
    run_id = "run_" + "f" * 32
    now = _timestamp(_utc_now())
    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO processing_runs (
                id, candidate_id, generation_id, brief_revision, state, stage,
                settings_json, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'processing', 'local_processing', '{}', ?, ?)
            """,
            (run_id, candidate_id, generation_id, now, now),
        )
        connection.execute(
            "UPDATE candidates SET state = 'processing' WHERE id = ?",
            (candidate_id,),
        )

    deleted = client.delete(
        f"/api/v1/sessions/{session['id']}",
        headers={"Idempotency-Key": "delete-processing-session", "If-Match": '"session-1"'},
    )
    deletion = client.get(deleted.headers["location"]).json()
    assert deletion["state"] == "waiting"
    assert store.get_processing_run(run_id)["cancellation_requested"] is True

    store.fail_processing_run(run_id, "processing_stopped", "Processing stopped.")
    DeletionService(store, storage).process_pending_deletions(session["id"])

    assert client.get(f"/api/v1/sessions/{session['id']}").status_code == 410
    assert not storage.path(artifact_id).exists()


def test_session_delete_prevents_a_queued_provider_handoff(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    session = _new_session(client)
    approved = client.post(
        f"/api/v1/sessions/{session['id']}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approved.status_code == 200
    target = f"/api/v1/sessions/{session['id']}/generations"
    reserved, replayed = store.reserve_generation(
        "queued-generation",
        "POST",
        target,
        "sha256:queued-generation",
        session["id"],
        2,
        1,
        {"close_small_cutouts": False},
    )
    assert replayed is False
    operation_id = reserved.body["operation_id"]
    current = client.get(f"/api/v1/sessions/{session['id']}").json()

    deletion = client.delete(
        f"/api/v1/sessions/{session['id']}",
        headers={
            "Idempotency-Key": "delete-before-handoff",
            "If-Match": f'"session-{current["session_version"]}"',
        },
    )

    assert deletion.status_code == 202
    assert store.begin_provider_handoff(operation_id) is False
    operation = store.get_operation(operation_id)
    assert operation["state"] == "cancelled"
    assert operation["provider_handoff_started"] is False


def test_session_delete_waits_for_running_provider_without_publishing_results(tmp_path):
    class BlockingProvider:
        def __init__(self) -> None:
            self.started = Event()
            self.finish = Event()
            self.calls = 0

        def generate(self, prompt: str, count: int) -> list[Image.Image]:
            self.calls += 1
            self.started.set()
            assert self.finish.wait(timeout=5)
            image = Image.new("RGB", (200, 200), "white")
            ImageDraw.Draw(image).rectangle((20, 20, 180, 180), fill="black")
            return [image]

    store = SQLiteStore(tmp_path / "api.sqlite3")
    app = create_app(store)
    client = TestClient(app)
    session = _new_session(client)
    approval = client.post(
        f"/api/v1/sessions/{session['id']}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-running", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approval.status_code == 200
    target = f"/api/v1/sessions/{session['id']}/generations"
    reservation, replayed = store.reserve_generation(
        "running-generation",
        "POST",
        target,
        "sha256:running-generation",
        session["id"],
        2,
        1,
        {"close_small_cutouts": False},
    )
    assert replayed is False
    generation_id = str(reservation.body["id"])
    provider = BlockingProvider()
    service = GenerationService(
        store,
        app.state.artifact_storage,
        provider,
        app.state.deletion_service,
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        generation_future = executor.submit(service.run_generation, generation_id)
        assert provider.started.wait(timeout=5)
        current = client.get(f"/api/v1/sessions/{session['id']}").json()
        deletion = client.delete(
            f"/api/v1/sessions/{session['id']}",
            headers={
                "Idempotency-Key": "delete-running-provider",
                "If-Match": f'"session-{current["session_version"]}"',
            },
        )
        assert deletion.status_code == 202
        deletion_state = client.get(deletion.headers["location"]).json()
        assert deletion_state["state"] == "waiting"
        operation = client.get(
            f"/api/v1/operations/{reservation.body['operation_id']}"
        ).json()
        assert operation["state"] == "running"
        assert operation["cancellation_requested"] is True
        provider.finish.set()
        generation_future.result(timeout=5)

    deletion_result = client.get(deletion.headers["location"]).json()
    generation = store.get_generation(generation_id)

    assert deletion_result["state"] == "succeeded"
    assert provider.calls == 1
    assert generation is None
    assert client.get(f"/api/v1/sessions/{session['id']}").status_code == 410


def test_startup_resumes_a_persisted_session_deletion(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    setup = TestClient(create_app(store))
    session = _new_session(setup)
    target = f"/api/v1/sessions/{session['id']}"
    result, replayed = store.reserve_session_deletion(
        "restart-delete",
        target,
        "sha256:restart-delete",
        session["id"],
        session["session_version"],
    )
    assert replayed is False
    deletion_id = result.body["id"]

    with TestClient(create_app(store)) as restarted:
        assert restarted.get(f"/api/v1/deletion-operations/{deletion_id}").json()["state"] == "succeeded"
        assert restarted.get(target).status_code == 410


def test_startup_retention_removes_stable_sessions_older_than_thirty_days(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    setup = TestClient(create_app(store))
    session = _new_session(setup)
    with store._connect() as connection:
        connection.execute(
            "UPDATE sessions SET updated_at = '2000-01-01T00:00:00.000Z' WHERE id = ?",
            (session["id"],),
        )

    with TestClient(create_app(store)) as restarted:
        response = restarted.get(f"/api/v1/sessions/{session['id']}")

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "session_deleted"


def test_retention_removes_old_artifacts_from_a_recent_session(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    storage = ArtifactStorage(tmp_path / "artifacts")
    client = TestClient(create_app(store, artifact_storage=storage))
    session = _new_session(client)
    artifact_id, generation_id = _seed_raw_artifact(store, storage, session["id"])
    with store._connect() as connection:
        connection.execute(
            "UPDATE artifacts SET created_at = '2000-01-01T00:00:00.000Z' WHERE id = ?",
            (artifact_id,),
        )

    DeletionService(store, storage).run_maintenance()

    assert client.get(f"/api/v1/artifacts/{artifact_id}").status_code == 410
    generation = store.get_generation(generation_id)
    assert generation["candidates"][0]["raw_image"] is None
    assert client.get(f"/api/v1/sessions/{session['id']}").status_code == 200
