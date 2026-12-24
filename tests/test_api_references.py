import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json

from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
import pytest

from shapejourney.api import create_app
from shapejourney.api_store import SQLiteStore
from shapejourney.providers import ProviderRequestRejected, ReferenceCapability


class FakeReferenceProvider:
    def __init__(self, state="supported", max_request_bytes=1_000_000):
        self.capability = ReferenceCapability(
            state=state,
            reason="synthetic_test",
            route_id="fake-route",
            max_references=2,
            max_candidates=2,
            max_image_bytes=100_000,
            max_side_pixels=100,
            max_pixels=10_000,
            max_request_bytes=max_request_bytes,
        )
        self.requests = []

    def generate(self, prompt, count):
        return [Image.new("RGB", (50, 50), "white") for _ in range(count)]

    def reference_capability(self):
        return self.capability

    def prepare_reference_request(self, prompt, count, images, instruction):
        return json.dumps({
            "prompt": prompt,
            "count": count,
            "images": [base64.b64encode(image).decode("ascii") for image in images],
            "instruction": instruction,
        }).encode()

    def generate_prepared_reference_request(self, request):
        self.requests.append(json.loads(request))
        return self.generate("", self.requests[-1]["count"])


def image_bytes(color="red", size=(10, 10), *, metadata=False):
    output = BytesIO()
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("secret", "private metadata")
    Image.new("RGB", size, color).save(output, "PNG", pnginfo=info)
    return output.getvalue()


def session(client, key, *, approved=False):
    result = client.post(
        "/api/v1/sessions", headers={"Idempotency-Key": key}, json={"idea": "A fox"},
    )
    assert result.status_code == 201
    session_id = result.json()["id"]
    if approved:
        result = client.post(
            f"/api/v1/sessions/{session_id}/brief-revisions/1/approval",
            headers={"Idempotency-Key": key + "-approve", "If-Match": '"session-1"'},
            json={"decision": "approve"},
        )
        assert result.status_code == 200
    return session_id


def upload(client, session_id, key, version, data=None, media_type="image/png"):
    return client.post(
        f"/api/v1/sessions/{session_id}/references",
        headers={
            "Idempotency-Key": key, "If-Match": f'"session-{version}"', "Content-Type": media_type,
        },
        content=image_bytes() if data is None else data,
    )


def test_upload_validation_replay_metadata_and_restart(tmp_path):
    database = tmp_path / "api.sqlite3"
    client = TestClient(create_app(SQLiteStore(database)))
    session_id = session(client, "create")
    data = image_bytes(metadata=True)
    first = upload(client, session_id, "upload", 1, data)
    replay = upload(client, session_id, "upload", 1, data)
    assert first.status_code == 201
    assert replay.json() == first.json()
    assert upload(client, session_id, "upload", 1, image_bytes("blue")).status_code == 409
    assert upload(client, session_id, "stale", 1).status_code == 412
    assert upload(client, session_id, "mismatch", 2, data, "image/jpeg").status_code == 415
    assert upload(client, session_id, "bad", 2, b"not an image").status_code == 422
    assert upload(client, session_id, "truncated", 2, data[:-8]).status_code == 422
    animation = BytesIO()
    Image.new("RGB", (10, 10), "red").save(
        animation, "PNG", save_all=True, append_images=[Image.new("RGB", (10, 10), "blue")],
    )
    assert upload(client, session_id, "animated", 2, animation.getvalue()).status_code == 422
    reference = first.json()

    client = TestClient(create_app(SQLiteStore(database)))
    listed = client.get(f"/api/v1/sessions/{session_id}/references")
    assert listed.json()["references"] == [reference]
    downloaded = client.get(f"/api/v1/references/{reference['id']}/image")
    assert downloaded.status_code == 200
    assert reference["image"]["sha256"] == "sha256:" + sha256(downloaded.content).hexdigest()
    with Image.open(BytesIO(downloaded.content)) as image:
        assert "secret" not in image.info
    assert client.post("/api/v1/requests/lookup", json={"idempotency_key": "upload"}).json()["status"] == "found"


def test_limits_are_configurable_and_enforced(monkeypatch, tmp_path):
    monkeypatch.setenv("SHAPEJOURNEY_REFERENCE_MAX_SIDE_PIXELS", "10")
    monkeypatch.setenv("SHAPEJOURNEY_SESSION_REFERENCE_MAX_COUNT", "1")
    monkeypatch.setenv("SHAPEJOURNEY_GENERATION_REFERENCE_MAX_COUNT", "1")
    monkeypatch.setenv("SHAPEJOURNEY_REFERENCE_UPLOAD_MAX_BYTES", "500")
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3")))
    session_id = session(client, "create")
    caps = client.get("/api/v1/capabilities").json()["reference_images"]
    assert caps["generation"]["state"] == "unknown"
    assert caps["limits"]["session_references"] == 1
    assert caps["limits"]["upload_bytes"] == 500
    assert upload(client, session_id, "large", 1, image_bytes(size=(11, 10))).status_code == 422
    assert upload(client, session_id, "oversize", 1, b"x" * 501).status_code == 413
    assert upload(client, session_id, "first", 1).status_code == 201
    assert upload(client, session_id, "second", 2).json()["error"]["code"] == "reference_quota_exceeded"
    monkeypatch.setenv("SHAPEJOURNEY_SESSION_REFERENCE_MAX_COUNT", "0")
    with pytest.raises(ValueError):
        create_app(SQLiteStore(tmp_path / "other.sqlite3"))


@pytest.mark.parametrize(
    ("name", "placeholder"),
    [
        ("LITELLM_API_KEY", "replace-me"),
        ("LITELLM_IMAGE_MODEL", "your-image-model"),
        ("LITELLM_BASE_URL", "http://${LITELLM_HOST}/v1"),
        ("LITELLM_API_KEY", "${LITELLM_API_KEY}"),
        ("LITELLM_IMAGE_MODEL", "${LITELLM_IMAGE_MODEL}"),
    ],
)
def test_unresolved_litellm_configuration_rejected_before_handoff(tmp_path, monkeypatch, name, placeholder):
    monkeypatch.setenv("LITELLM_BASE_URL", "http://provider.test/v1")
    monkeypatch.setenv("LITELLM_API_KEY", "test-token")
    monkeypatch.setenv("LITELLM_IMAGE_MODEL", "test-model")
    monkeypatch.setenv("SHAPEJOURNEY_LITELLM_REFERENCE_EDITS", "true")
    monkeypatch.setenv(name, placeholder)
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3")))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    capability = client.get("/api/v1/capabilities").json()["reference_images"]["generation"]
    assert capability["state"] == "unknown"
    assert capability["reason"] == "image_provider_unavailable"
    result = client.post(
        f"/api/v1/sessions/{session_id}/generations",
        headers={"Idempotency-Key": "generate", "If-Match": '"session-3"'},
        json={"candidate_count": 1, "reference_ids": [ref]},
    )
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "image_provider_unavailable"
    assert "placeholder" in result.json()["error"]["message"]
    assert placeholder not in result.text
    lookup = client.post("/api/v1/requests/lookup", json={"idempotency_key": "generate"})
    assert lookup.json()["status"] == "not_found"


def test_reference_generation_snapshot_instruction_unlink_and_reuse(tmp_path):
    database = tmp_path / "api.sqlite3"
    provider = FakeReferenceProvider()
    client = TestClient(create_app(SQLiteStore(database), image_provider=provider))
    first_session = session(client, "first", approved=True)
    second_session = session(client, "second")
    red = upload(client, first_session, "red", 2, image_bytes("red")).json()
    blue = upload(client, first_session, "blue", 3, image_bytes("blue")).json()
    copy = client.post(
        f"/api/v1/sessions/{second_session}/references/copies",
        headers={"Idempotency-Key": "copy", "If-Match": '"session-1"'},
        json={"source_reference_id": red["id"]},
    )
    assert copy.status_code == 201
    original_red = client.get(f"/api/v1/references/{red['id']}/image").content
    original_blue = client.get(f"/api/v1/references/{blue['id']}/image").content
    target = f"/api/v1/sessions/{first_session}/generations"
    headers = {"Idempotency-Key": "generate", "If-Match": '"session-4"'}
    body = {
        "candidate_count": 1,
        "reference_ids": [blue["id"], red["id"]],
        "reference_instruction": "Use the style, but vary the subject.",
    }
    accepted = client.post(target, headers=headers, json=body)
    assert accepted.status_code == 202
    generation = accepted.json()
    assert [item["reference_id"] for item in generation["references"]] == [blue["id"], red["id"]]
    assert generation["reference_instruction"] == body["reference_instruction"]
    assert provider.requests[0]["instruction"] == body["reference_instruction"]
    assert [base64.b64decode(item) for item in provider.requests[0]["images"]] == [original_blue, original_red]
    current_version = client.get(f"/api/v1/sessions/{first_session}").json()["session_version"]
    removed = client.delete(
        f"/api/v1/references/{red['id']}",
        headers={"Idempotency-Key": "remove", "If-Match": f'"session-{current_version}"'},
    )
    assert removed.status_code == 204
    assert client.get(f"/api/v1/references/{red['id']}/image").status_code == 410
    assert client.get(generation["references"][1]["image_url"]).content == original_red
    assert client.get(f"/api/v1/references/{copy.json()['id']}/image").content == original_red
    assert client.post(target, headers=headers, json=body).json() == generation
    changed = {**body, "reference_instruction": "A different instruction"}
    assert client.post(target, headers=headers, json=changed).status_code == 409
    assert len(provider.requests) == 1

    client = TestClient(create_app(SQLiteStore(database), image_provider=provider))
    assert client.get(generation["references"][0]["image_url"]).content == original_blue
    assert client.get(generation["references"][1]["image_url"]).content == original_red
    current_version = client.get(f"/api/v1/sessions/{first_session}").json()["session_version"]
    deleted = client.delete(
        f"/api/v1/sessions/{first_session}",
        headers={"Idempotency-Key": "delete-session", "If-Match": f'"session-{current_version}"'},
    )
    assert deleted.status_code == 202
    assert client.get(deleted.headers["location"]).json()["state"] == "succeeded"
    assert client.get(f"/api/v1/references/{copy.json()['id']}/image").content == original_red
    assert client.get(generation["references"][1]["image_url"]).status_code == 410


@pytest.mark.parametrize("state", ["unknown", "unsupported"])
def test_unsupported_capability_never_calls_provider(tmp_path, state):
    provider = FakeReferenceProvider(state)
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3"), image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    assert client.get("/api/v1/capabilities").json()["reference_images"]["generation"]["state"] == state
    result = client.post(
        f"/api/v1/sessions/{session_id}/generations",
        headers={"Idempotency-Key": "generate", "If-Match": '"session-3"'},
        json={"candidate_count": 1, "reference_ids": [ref]},
    )
    assert result.status_code == 409
    assert result.json()["error"]["code"] == f"reference_capability_{state}"
    assert provider.requests == []


def test_encoded_provider_body_limit_and_route_change_are_safe(tmp_path):
    provider = FakeReferenceProvider(max_request_bytes=100)
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3"), image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    assert len(client.get(f"/api/v1/references/{ref}/image").content) < 100
    request = {
        "headers": {"Idempotency-Key": "generate", "If-Match": '"session-3"'},
        "json": {"candidate_count": 1, "reference_ids": [ref]},
    }
    result = client.post(f"/api/v1/sessions/{session_id}/generations", **request)
    assert result.status_code == 413
    assert result.json()["error"]["code"] == "provider_request_too_large"
    assert provider.requests == []

    provider.capability = replace(provider.capability, max_request_bytes=1_000_000)
    original_prepare = provider.prepare_reference_request
    preparations = []

    def change_route(*args):
        prepared = original_prepare(*args)
        preparations.append(prepared)
        if len(preparations) == 2:
            provider.capability = replace(provider.capability, route_id="different-route")
        return prepared

    provider.prepare_reference_request = change_route
    accepted = client.post(f"/api/v1/sessions/{session_id}/generations", **request)
    assert accepted.status_code == 202
    operation = client.get(f"/api/v1/operations/{accepted.json()['operation_id']}").json()
    assert operation["state"] == "failed"
    assert operation["provider_handoff_started"] is False
    assert operation["error_code"] == "reference_route_changed"
    assert provider.requests == []


def test_concurrent_uploads_require_current_session_version(tmp_path):
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3")))
    session_id = session(client, "create")
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(upload, client, session_id, key, 1, image_bytes(color))
            for key, color in [("red", "red"), ("blue", "blue")]
        ]
    assert sorted(future.result().status_code for future in futures) == [201, 412]
    assert len(client.get(f"/api/v1/sessions/{session_id}/references").json()["references"]) == 1


def test_storage_quota_and_retention_preserve_shared_images(monkeypatch, tmp_path):
    data = image_bytes()
    monkeypatch.setenv("SHAPEJOURNEY_INSTANCE_REFERENCE_MAX_BYTES", str(len(data)))
    store = SQLiteStore(tmp_path / "api.sqlite3")
    app = create_app(store)
    client = TestClient(app)
    first = session(client, "first")
    second = session(client, "second")
    reference = upload(client, first, "first-upload", 1, data).json()
    copied = client.post(
        f"/api/v1/sessions/{second}/references/copies",
        headers={"Idempotency-Key": "copy", "If-Match": '"session-1"'},
        json={"source_reference_id": reference["id"]},
    ).json()
    too_much = upload(client, second, "second-upload", 2, image_bytes("blue"))
    assert too_much.status_code == 409
    with store._connect() as connection:
        connection.execute("UPDATE sessions SET updated_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (first,))
    app.state.deletion_service.run_maintenance()
    assert client.get(f"/api/v1/sessions/{first}").status_code == 410
    assert client.get(f"/api/v1/references/{copied['id']}/image").status_code == 200
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM reference_images").fetchone()[0] == 1
    assert client.delete(
        f"/api/v1/references/{copied['id']}",
        headers={"Idempotency-Key": "unlink", "If-Match": '"session-2"'},
    ).status_code == 204
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM reference_images").fetchone()[0] == 0


def test_uncertain_reference_generation_is_not_repeated(tmp_path):
    provider = FakeReferenceProvider()
    calls = []

    def fail_after_handoff(request):
        calls.append(request)
        raise OSError("connection interrupted")

    provider.generate_prepared_reference_request = fail_after_handoff
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3"), image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    target = f"/api/v1/sessions/{session_id}/generations"
    headers = {"Idempotency-Key": "generate", "If-Match": '"session-3"'}
    body = {"candidate_count": 1, "reference_ids": [ref]}
    first = client.post(target, headers=headers, json=body)
    assert first.status_code == 202
    assert client.post(target, headers=headers, json=body).json() == first.json()
    operation = client.get(f"/api/v1/operations/{first.json()['operation_id']}").json()
    assert operation["state"] == "outcome_unknown"
    assert operation["provider_handoff_started"] is True
    assert len(calls) == 1
    current_version = client.get(f"/api/v1/sessions/{session_id}").json()["session_version"]
    deletion = client.delete(
        f"/api/v1/sessions/{session_id}",
        headers={"Idempotency-Key": "delete", "If-Match": f'"session-{current_version}"'},
    )
    assert client.get(deletion.headers["location"]).json()["state"] == "blocked"


def test_rejected_reference_generation_fails_without_repeating(tmp_path):
    provider = FakeReferenceProvider()
    calls = []

    def reject(request):
        calls.append(request)
        raise ProviderRequestRejected("The provider rejected the request.")

    provider.generate_prepared_reference_request = reject
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3"), image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    target = f"/api/v1/sessions/{session_id}/generations"
    headers = {"Idempotency-Key": "generate", "If-Match": '"session-3"'}
    body = {"candidate_count": 1, "reference_ids": [ref]}
    first = client.post(target, headers=headers, json=body)
    assert first.status_code == 202
    assert client.post(target, headers=headers, json=body).json() == first.json()
    operation = client.get(f"/api/v1/operations/{first.json()['operation_id']}").json()
    assert operation["state"] == "failed"
    assert operation["error_code"] == "provider_rejected"
    assert len(calls) == 1


def test_provider_limits_and_instruction_validation(tmp_path):
    provider = FakeReferenceProvider()
    client = TestClient(create_app(SQLiteStore(tmp_path / "api.sqlite3"), image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    caps = client.get("/api/v1/capabilities").json()["reference_images"]["generation"]
    assert caps["state"] == "supported"
    assert caps["max_references"] == 2
    assert caps["max_candidates"] == 2
    target = f"/api/v1/sessions/{session_id}/generations"
    headers = {"Idempotency-Key": "generate", "If-Match": '"session-3"'}
    invalid = client.post(target, headers=headers, json={"reference_instruction": "style"})
    assert invalid.status_code == 422
    invalid = client.post(target, headers=headers, json={
        "candidate_count": 1, "reference_ids": [ref, ref], "reference_instruction": "style",
    })
    assert invalid.status_code == 422
    limited = client.post(target, headers=headers, json={"candidate_count": 3, "reference_ids": [ref]})
    assert limited.status_code == 422
    assert limited.json()["error"]["code"] == "provider_reference_limit_exceeded"
    assert provider.requests == []


def test_missing_generation_image_fails_closed(tmp_path):
    database = tmp_path / "api.sqlite3"
    provider = FakeReferenceProvider()
    store = SQLiteStore(database)
    client = TestClient(create_app(store, image_provider=provider))
    session_id = session(client, "create", approved=True)
    ref = upload(client, session_id, "upload", 2).json()["id"]
    accepted = client.post(
        f"/api/v1/sessions/{session_id}/generations",
        headers={"Idempotency-Key": "generate", "If-Match": '"session-3"'},
        json={"candidate_count": 1, "reference_ids": [ref]},
    )
    generation_id = accepted.json()["id"]
    with store._connect() as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DELETE FROM reference_images")
    response = client.get(f"/api/v1/generations/{generation_id}")
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "reference_image_corrupt"
