import hashlib
from io import BytesIO

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from shapejourney.api import create_app
from shapejourney.api_store import SQLiteStore


def candidate_image(width: int = 200, *, small_cutout: bool = False) -> Image.Image:
    image = Image.new("RGB", (width, width), "white")
    draw = ImageDraw.Draw(image)
    inset = width // 10
    draw.rectangle((inset, inset, width - inset, width - inset), fill="black")
    if small_cutout:
        draw.point((width // 2, width // 2), fill="white")
    return image


class FakeImageProvider:
    def __init__(self, store: SQLiteStore, images: list[Image.Image]) -> None:
        self.store = store
        self.images = images
        self.calls = 0

    def generate(self, prompt: str, count: int) -> list[Image.Image]:
        self.calls += 1
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT id FROM generations ORDER BY created_at DESC LIMIT 1",
            ).fetchone()
        snapshot = self.store.get_generation(row["id"])
        assert snapshot["state"] == "generating"
        assert all(candidate["state"] == "pending" for candidate in snapshot["candidates"])
        assert all(candidate["raw_image"] is None for candidate in snapshot["candidates"])
        return self.images


def approved_session(client: TestClient) -> dict:
    created = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "session-key"},
        json={"idea": "A sitting fox", "width_mm": 120, "height_mm": 100},
    )
    assert created.status_code == 201
    approved = client.post(
        f"/api/v1/sessions/{created.json()['id']}/brief-revisions/1/approval",
        headers={"Idempotency-Key": "approve-key", "If-Match": '"session-1"'},
        json={"decision": "approve"},
    )
    assert approved.status_code == 200
    return created.json()


def start_generation(
    client: TestClient,
    session_id: str,
    *,
    key: str = "generation-key",
    candidate_count: int = 3,
    settings: dict | None = None,
):
    body = {"candidate_count": candidate_count, **(settings or {})}
    return client.post(
        f"/api/v1/sessions/{session_id}/generations",
        headers={"Idempotency-Key": key, "If-Match": '"session-2"'},
        json=body,
    )


def test_batch_arrival_processes_each_candidate_and_exposes_snapshots(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    provider = FakeImageProvider(
        store,
        [candidate_image(), candidate_image(202), candidate_image(204)],
    )
    client = TestClient(create_app(
        store,
        image_provider=provider,
    ))
    session = approved_session(client)

    accepted = start_generation(client, session["id"])
    replay = start_generation(client, session["id"])

    assert accepted.status_code == 202
    assert replay.json() == accepted.json()
    assert provider.calls == 1
    assert accepted.json()["state"] == "generating"
    assert all(candidate["state"] == "pending" for candidate in accepted.json()["candidates"])
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}")
    assert generation.status_code == 200
    snapshot = generation.json()
    assert snapshot["state"] == "completed"
    assert len(snapshot["candidates"]) == 3
    assert all(candidate["state"] == "completed" for candidate in snapshot["candidates"])
    assert all(candidate["intermediate"] is False for candidate in snapshot["candidates"])
    assert all(candidate["session_version"] == snapshot["session_version"] for candidate in snapshot["candidates"])
    assert snapshot["session_version"] > accepted.json()["session_version"]
    assert not {"progress", "progress_percent"} & snapshot.keys()

    for candidate in snapshot["candidates"]:
        assert len(candidate["processing_runs"]) == 1
        run = candidate["processing_runs"][0]
        assert run["state"] == "completed"
        assert run["brief_revision"] == 1
        assert run["session_version"] == snapshot["session_version"]
        assert run["check_status"] == "review_required"
        assert run["diagnostic"]["state"] == "available"
        assert run["diagnostic"]["artifact"]["run_id"] == run["id"]
        assert isinstance(run["findings"]["issues"], list)
        assert isinstance(run["findings"]["warnings"], list)
        assert run["report"]["measurements_are_approximate"] is True
        assert candidate["raw_image"]["session_id"] == session["id"]
        assert candidate["raw_image"]["generation_id"] == snapshot["id"]
        assert candidate["raw_image"]["candidate_id"] == candidate["id"]
        assert candidate["raw_image"]["run_id"] is None
        assert {artifact["kind"] for artifact in run["artifacts"]} >= {
            "mask",
            "svg",
            "preview",
            "diagnostic",
            "report",
        }
        raw_image = client.get(candidate["raw_image"]["download_url"])
        assert raw_image.status_code == 200
        assert raw_image.headers["content-type"] == "image/png"
        assert raw_image.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert all(artifact["run_id"] == run["id"] for artifact in run["artifacts"])
        assert all(artifact["session_id"] == session["id"] for artifact in run["artifacts"])
        assert all(artifact["generation_id"] == snapshot["id"] for artifact in run["artifacts"])
        assert all(artifact["candidate_id"] == candidate["id"] for artifact in run["artifacts"])
        for artifact in run["artifacts"]:
            downloaded = client.get(artifact["download_url"])
            assert downloaded.status_code == 200
            assert len(downloaded.content) == artifact["size_bytes"]
            assert hashlib.sha256(downloaded.content).hexdigest() == artifact["sha256"]
            assert downloaded.headers["content-type"] == artifact["content_type"]
            assert downloaded.headers["x-content-type-options"] == "nosniff"


def test_incomplete_provider_batch_is_not_published_or_retried(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    provider = FakeImageProvider(store, [candidate_image()])
    client = TestClient(create_app(store, image_provider=provider))
    session = approved_session(client)

    accepted = start_generation(client, session["id"], candidate_count=2)
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()
    replay = start_generation(client, session["id"], candidate_count=2)
    operation = client.get(f"/api/v1/operations/{generation['operation_id']}").json()
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "generation-key"},
    )

    assert generation["state"] == "failed"
    assert generation["error_code"] == "invalid_provider_response"
    assert all(candidate["raw_image"] is None for candidate in generation["candidates"])
    assert all(candidate["state"] == "failed" for candidate in generation["candidates"])
    assert all(
        candidate["error_code"] == "invalid_provider_response"
        for candidate in generation["candidates"]
    )
    assert operation["state"] == "failed"
    assert replay.json() == accepted.json()
    assert lookup.json()["operation"]["state"] == "failed"
    assert provider.calls == 1


def test_invalid_provider_candidate_does_not_hide_sibling_results(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    provider = FakeImageProvider(store, [candidate_image(), candidate_image(202)])
    provider.images[1] = "not-an-image"
    client = TestClient(create_app(store, image_provider=provider))
    session = approved_session(client)

    accepted = start_generation(client, session["id"], candidate_count=2)
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()

    assert generation["state"] == "completed"
    assert [candidate["state"] for candidate in generation["candidates"]] == ["completed", "failed"]
    assert generation["candidates"][0]["raw_image"]["state"] == "available"
    assert generation["candidates"][1]["raw_image"] is None
    assert generation["candidates"][1]["error_code"] == "candidate_arrival_failed"
    assert provider.calls == 1


def test_one_candidate_failure_does_not_hide_other_results(tmp_path, monkeypatch):
    import shapejourney.generation_service as generation_service

    original_process = generation_service.process_candidate

    def fail_middle_candidate(*args, **kwargs):
        if args[1].width == 202:
            raise RuntimeError("simulated tracing failure")
        return original_process(*args, **kwargs)

    monkeypatch.setattr(generation_service, "process_candidate", fail_middle_candidate)
    store = SQLiteStore(tmp_path / "api.sqlite3")
    provider = FakeImageProvider(
        store,
        [candidate_image(), candidate_image(202), candidate_image(204)],
    )
    client = TestClient(create_app(store, image_provider=provider))
    session = approved_session(client)

    accepted = start_generation(client, session["id"])
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()

    assert provider.calls == 1
    assert generation["state"] == "completed"
    assert [candidate["state"] for candidate in generation["candidates"]] == [
        "completed",
        "failed",
        "completed",
    ]
    failed = generation["candidates"][1]["processing_runs"][0]
    assert failed["state"] == "failed"
    assert failed["error_code"] == "candidate_processing_failed"
    assert failed["check_status"] == "check_error"
    assert failed["diagnostic"]["state"] == "failed"
    assert failed["findings"]["issues"]
    assert all(generation["candidates"][index]["state"] == "completed" for index in (0, 2))


def test_diagnostic_is_published_with_text_findings_when_report_has_issues(tmp_path, monkeypatch):
    import shapejourney.generation_service as generation_service

    original_process = generation_service.process_candidate

    def add_issue(*args, **kwargs):
        processed = original_process(*args, **kwargs)
        processed.report["issues"].append("Simulated technical check issue")
        processed.report["check_status"] = "failed"
        processed.report["status"] = "failed"
        processed.report["passed"] = False
        return processed

    monkeypatch.setattr(generation_service, "process_candidate", add_issue)
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=FakeImageProvider(store, [candidate_image()]),
    ))
    session = approved_session(client)

    accepted = start_generation(client, session["id"], candidate_count=1)
    run = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()["candidates"][0][
        "processing_runs"
    ][0]

    assert run["check_status"] == "failed"
    assert run["diagnostic"]["state"] == "available"
    assert run["diagnostic"]["artifact"]["run_id"] == run["id"]
    assert "Simulated technical check issue" in run["findings"]["issues"]


def test_diagnostic_failure_has_reason_and_keeps_report_findings(tmp_path, monkeypatch):
    import shapejourney.pipeline as pipeline

    def fail_diagnostic(*args, **kwargs):
        raise RuntimeError("simulated diagnostic failure")

    monkeypatch.setattr(pipeline, "create_diagnostic_preview", fail_diagnostic)
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=FakeImageProvider(store, [candidate_image()]),
    ))
    session = approved_session(client)

    accepted = start_generation(client, session["id"], candidate_count=1)
    run = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()["candidates"][0][
        "processing_runs"
    ][0]

    assert run["state"] == "completed"
    assert run["diagnostic"] == {
        "state": "failed",
        "reason": "diagnostic_generation_failed",
        "message": "RuntimeError: simulated diagnostic failure",
    }
    assert run["findings"]["warnings"]
    assert {artifact["kind"] for artifact in run["artifacts"]} >= {"mask", "svg", "preview", "report"}
    assert "diagnostic" not in {artifact["kind"] for artifact in run["artifacts"]}


def test_reprocessing_uses_saved_image_without_provider_call_and_repairs_only_on_request(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    provider = FakeImageProvider(store, [candidate_image(400, small_cutout=True)])
    client = TestClient(create_app(store, image_provider=provider))
    session = approved_session(client)

    accepted = start_generation(client, session["id"], candidate_count=1)
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()
    candidate = generation["candidates"][0]
    initial_run = candidate["processing_runs"][0]
    assert initial_run["settings"]["close_small_cutouts"] is False
    assert initial_run["check_status"] == "review_required"
    assert "post_generation_repairs" not in initial_run["report"]

    current = client.get(f"/api/v1/sessions/{session['id']}").json()
    reprocessed = client.post(
        f"/api/v1/candidates/{candidate['id']}/processing-runs",
        headers={
            "Idempotency-Key": "reprocess-key",
            "If-Match": f'"session-{current["session_version"]}"',
        },
        json={"close_small_cutouts": True},
    )

    assert reprocessed.status_code == 202
    second_run = client.get(reprocessed.headers["location"]).json()
    assert second_run["id"] != initial_run["id"]
    assert second_run["state"] == "completed"
    assert second_run["brief_revision"] == 1
    assert second_run["settings"]["close_small_cutouts"] is True
    assert second_run["report"]["post_generation_repairs"][0]["count"] == 1
    assert any(artifact["kind"] == "original_svg" for artifact in second_run["artifacts"])
    assert provider.calls == 1
    repeated = client.post(
        f"/api/v1/candidates/{candidate['id']}/processing-runs",
        headers={
            "Idempotency-Key": "reprocess-key",
            "If-Match": f'"session-{current["session_version"]}"',
        },
        json={"close_small_cutouts": True},
    )
    assert repeated.status_code == 202
    assert repeated.json()["id"] == second_run["id"]

    final_generation = client.get(f"/api/v1/generations/{generation['id']}").json()
    assert len(final_generation["candidates"][0]["processing_runs"]) == 2
    raw = client.get(candidate["raw_image"]["download_url"])
    assert raw.status_code == 200
    with Image.open(BytesIO(raw.content)) as original_image:
        assert original_image.getpixel((200, 200)) == (255, 255, 255)


def test_artifact_download_rejects_corrupt_content(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=FakeImageProvider(store, [candidate_image()]),
    ))
    session = approved_session(client)
    generation = start_generation(client, session["id"], candidate_count=1).json()
    candidate = client.get(f"/api/v1/generations/{generation['id']}").json()["candidates"][0]
    artifact = candidate["raw_image"]
    (store.database_path.parent / "artifacts" / f"{artifact['id']}.bin").write_bytes(
        b"x" * artifact["size_bytes"],
    )

    response = client.get(artifact["download_url"])

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "artifact_corrupt"
    assert response.json()["error"]["details"]["actual_size_bytes"] == artifact["size_bytes"]
    assert response.json()["error"]["details"]["actual_sha256"] != artifact["sha256"]
    refreshed = client.get(f"/api/v1/generations/{generation['id']}").json()["candidates"][0]
    assert refreshed["raw_image"]["state"] == "corrupt"
    assert refreshed["raw_image"]["integrity"]["expected_sha256"]


def test_corrupt_png_svg_and_size_mismatch_are_reported(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=FakeImageProvider(store, [candidate_image()]),
    ))
    session = approved_session(client)
    accepted = start_generation(client, session["id"], candidate_count=1)
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()
    candidate = generation["candidates"][0]
    run = candidate["processing_runs"][0]
    svg = next(item for item in run["artifacts"] if item["kind"] == "svg")
    preview = next(item for item in run["artifacts"] if item["kind"] == "preview")
    corruptions = [
        (candidate["raw_image"], b"x" * candidate["raw_image"]["size_bytes"], "sha256"),
        (svg, b"x" * svg["size_bytes"], "sha256"),
        (preview, b"x", "size_bytes"),
    ]

    for artifact, content, mismatch in corruptions:
        path = store.database_path.parent / "artifacts" / f"{artifact['id']}.bin"
        path.write_bytes(content)
        response = client.get(artifact["download_url"])
        assert response.status_code == 410
        assert response.json()["error"]["code"] == "artifact_corrupt"
        assert response.json()["error"]["details"][f"actual_{mismatch}"] is not None
        refreshed = client.get(artifact["download_url"])
        assert refreshed.status_code == 410


def test_missing_diagnostic_artifact_has_snapshot_reason(tmp_path):
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=FakeImageProvider(store, [candidate_image()]),
    ))
    session = approved_session(client)
    generation = start_generation(client, session["id"], candidate_count=1).json()
    candidate = client.get(f"/api/v1/generations/{generation['id']}").json()["candidates"][0]
    run = candidate["processing_runs"][0]
    diagnostic = next(item for item in run["artifacts"] if item["kind"] == "diagnostic")
    artifact_path = store.database_path.parent / "artifacts" / f"{diagnostic['id']}.bin"
    artifact_path.unlink()

    response = client.get(diagnostic["download_url"])
    refreshed = client.get(f"/api/v1/processing-runs/{run['id']}").json()

    assert response.status_code == 410
    assert response.json()["error"]["code"] == "artifact_missing"
    assert refreshed["diagnostic"]["state"] == "missing"
    assert refreshed["diagnostic"]["reason"] == "artifact_file_missing"
    assert refreshed["diagnostic"]["integrity"]["expected_size_bytes"] > 0


def test_unconfigured_provider_does_not_reserve_or_replay_a_generation(tmp_path, monkeypatch):
    for name in ("LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_IMAGE_MODEL"):
        monkeypatch.delenv(name, raising=False)
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    session = approved_session(client)

    response = start_generation(client, session["id"])

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "image_provider_unavailable"
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "generation-key"},
    )
    assert lookup.json() == {"status": "not_found", "uncertain": False}


def test_restart_marks_interrupted_generation_unknown_and_keeps_candidate_reprocessable(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    provider = FakeImageProvider(store, [candidate_image()])
    client = TestClient(create_app(store, image_provider=provider))
    session = approved_session(client)
    accepted = start_generation(client, session["id"], candidate_count=1)
    generation = client.get(f"/api/v1/generations/{accepted.json()['id']}").json()
    candidate = generation["candidates"][0]
    run = candidate["processing_runs"][0]

    with store._connect() as connection:
        connection.execute(
            "UPDATE operations SET state = 'running', stage = 'provider_handoff', provider_handoff_started = 1 WHERE id = ?",
            (generation["operation_id"],),
        )
        connection.execute("UPDATE generations SET state = 'processing' WHERE id = ?", (generation["id"],))
        connection.execute("UPDATE processing_runs SET state = 'processing' WHERE id = ?", (run["id"],))
        connection.execute("UPDATE candidates SET state = 'processing' WHERE id = ?", (candidate["id"],))

    recovered = SQLiteStore(database)
    restored = recovered.get_generation(generation["id"])
    recovered_client = TestClient(create_app(recovered, image_provider=provider))
    lookup = recovered_client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "generation-key"},
    )
    assert restored["state"] == "outcome_unknown"
    assert restored["candidates"][0]["state"] == "failed"
    assert restored["candidates"][0]["raw_image"] is not None
    assert restored["candidates"][0]["processing_runs"][0]["error_code"] == "service_restarted"
    assert lookup.json()["operation"]["state"] == "outcome_unknown"
    assert provider.calls == 1

    current = recovered_client.get(f"/api/v1/sessions/{session['id']}").json()
    reprocessed = recovered_client.post(
        f"/api/v1/candidates/{candidate['id']}/processing-runs",
        headers={
            "Idempotency-Key": "reprocess-after-restart",
            "If-Match": f'"session-{current["session_version"]}"',
        },
        json={},
    )

    assert reprocessed.status_code == 202
    assert recovered_client.get(reprocessed.headers["location"]).json()["state"] == "completed"
    assert provider.calls == 1
