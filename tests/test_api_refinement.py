import json

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from shapejourney.api import create_app
from shapejourney.api_store import SQLiteStore


def refinement_response(
    *,
    ready: bool,
    question: str = "Which pose?",
    title: object = None,
    include_title: bool = False,
) -> str:
    response = {
        "ready": ready,
        "brief": {
            "subject": "fox",
            "characteristic_features": ["pointed ears"],
            "pose_description": "sitting",
            "style": "playful",
            "internal_cutouts": True,
        },
        "question": "" if ready else question,
        "choices": [] if ready else ["Sitting", "Standing", "Running"],
        "validation_issues": [],
    }
    if include_title:
        response["work_title"] = title
    return json.dumps(response)


class FakeChatProvider:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def complete(self, system, context):
        self.calls.append(context)
        result = next(self.replies)
        if isinstance(result, Exception):
            raise result
        return result


class FakeImageProvider:
    def __init__(self):
        self.calls = 0

    def generate(self, prompt, count):
        self.calls += 1
        image = Image.new("RGB", (64, 64), "white")
        ImageDraw.Draw(image).rectangle((8, 8, 56, 56), fill="black")
        return [image] * count


def create_session(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": "create-session"},
        json={"idea": "A sitting fox", "width_mm": 120, "height_mm": 100},
    )
    assert response.status_code == 201
    return response.json()


def start_refinement(client: TestClient, session_id: str, version: int, key: str, body: dict):
    return client.post(
        f"/api/v1/sessions/{session_id}/refinement",
        headers={"If-Match": f'"session-{version}"', "Idempotency-Key": key},
        json=body,
    )


def test_refinement_steps_return_optional_title_without_extra_chat_call(tmp_path):
    chat = FakeChatProvider([
        refinement_response(ready=False),
        refinement_response(ready=True, title="Sitting Fox", include_title=True),
    ])
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store, chat_provider=chat))
    session = create_session(client)

    first = start_refinement(client, session["id"], 1, "refine-first", {})
    assert first.status_code == 202
    first_operation = client.get(first.headers["location"]).json()
    assert first_operation["state"] == "succeeded"
    first_revision = client.get(first_operation["result_resource_id"]).json()
    assert first_revision["work_title"] == {
        "state": "unavailable",
        "reason": "not_provided",
    }
    assert first_revision["brief"]["refinement"]["pending_question"] == "Which pose?"
    assert first_revision["brief"]["refinement"]["pending_choices"] == [
        "Sitting",
        "Standing",
        "Running",
    ]

    replay = start_refinement(client, session["id"], 1, "refine-first", {})
    assert replay.json() == first.json()
    assert len(chat.calls) == 1

    second = start_refinement(
        client,
        session["id"],
        first_revision["session_version"],
        "refine-answer",
        {"answer": "Standing"},
    )
    assert second.status_code == 202
    second_operation = client.get(second.headers["location"]).json()
    second_revision = client.get(second_operation["result_resource_id"]).json()
    assert second_revision["brief"]["refinement"]["completed"] is True
    assert second_revision["work_title"] == {"state": "available", "value": "Sitting Fox"}
    assert chat.calls[1]["history"] == [{
        "question": "Which pose?",
        "choices": ["Sitting", "Standing", "Running"],
        "answer": "Standing",
    }]
    assert len(chat.calls) == 2


def test_missing_work_title_does_not_block_generation(tmp_path):
    chat = FakeChatProvider([
        refinement_response(ready=True, include_title=False),
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    session = create_session(client)

    refinement = start_refinement(client, session["id"], 1, "refine-no-title", {})
    operation = client.get(refinement.headers["location"]).json()
    revision = client.get(operation["result_resource_id"]).json()
    assert revision["work_title"] == {
        "state": "unavailable",
        "reason": "not_provided",
    }

    approved = client.post(
        f"/api/v1/sessions/{session['id']}/brief-revisions/2/approval",
        headers={
            "If-Match": f'"session-{revision["session_version"]}"',
            "Idempotency-Key": "approve-refined-brief",
        },
        json={"decision": "approve"},
    )
    generated = client.post(
        f"/api/v1/sessions/{session['id']}/generations",
        headers={
            "If-Match": f'"session-{approved.json()["session_version"]}"',
            "Idempotency-Key": "generate-without-title",
        },
        json={"candidate_count": 1},
    )

    assert approved.status_code == 200
    assert generated.status_code == 202
    assert image_provider.calls == 1
    assert client.get(generated.headers["location"]).json()["state"] == "completed"


def test_uncertain_refinement_is_not_retried_on_idempotent_replay(tmp_path):
    chat = FakeChatProvider([RuntimeError("connection lost")])
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store, chat_provider=chat))
    session = create_session(client)

    first = start_refinement(client, session["id"], 1, "refine-uncertain", {})
    operation = client.get(first.headers["location"]).json()
    replay = start_refinement(client, session["id"], 1, "refine-uncertain", {})
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "refine-uncertain"},
    )

    assert operation["state"] == "outcome_unknown"
    assert replay.json() == first.json()
    assert lookup.json()["operation"]["state"] == "outcome_unknown"
    assert len(chat.calls) == 1


def test_unconfigured_refinement_provider_does_not_reserve_request(tmp_path, monkeypatch):
    for name in ("LITELLM_BASE_URL", "LITELLM_API_KEY", "LITELLM_REFINEMENT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    session = create_session(client)

    response = start_refinement(client, session["id"], 1, "refine-unconfigured", {})
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": "refine-unconfigured"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "refinement_provider_unavailable"
    assert lookup.json() == {"status": "not_found", "uncertain": False}


def test_restart_reconciles_refinement_result_committed_before_operation_completion(tmp_path):
    database = tmp_path / "api.sqlite3"
    store = SQLiteStore(database)
    client = TestClient(create_app(store))
    session = create_session(client)
    target = f"/api/v1/sessions/{session['id']}/refinement"
    reserved, replayed = store.reserve_refinement(
        "refinement-recovery",
        target,
        "sha256:refinement-recovery",
        session["id"],
        1,
        None,
        False,
        True,
    )
    assert replayed is False
    operation_id = reserved.body["operation_id"]
    assert store.begin_provider_handoff(operation_id) is True

    brief = dict(session["brief_revision"]["brief"])
    brief["refinement"] = {
        "completed": True,
        "user_approved": False,
        "original_idea": session["idea"],
        "history": [],
    }
    revision = store.complete_refinement_step(
        operation_id,
        session["id"],
        1,
        1,
        brief,
        {"state": "unavailable", "reason": "not_provided"},
    )
    recovered = SQLiteStore(database)

    operation = recovered.get_operation(operation_id)
    assert revision == 2
    assert operation["state"] == "succeeded"
    assert operation["result_resource_id"] == (
        f"/api/v1/sessions/{session['id']}/brief-revisions/2"
    )


def test_refinement_finishes_early_and_caps_answers_at_three(tmp_path):
    chat = FakeChatProvider([
        refinement_response(ready=False),
        refinement_response(ready=True),
    ])
    store = SQLiteStore(tmp_path / "early.sqlite3")
    client = TestClient(create_app(store, chat_provider=chat))
    session = create_session(client)
    first = start_refinement(client, session["id"], 1, "early-first", {})
    first_operation = client.get(first.headers["location"]).json()
    first_revision = client.get(first_operation["result_resource_id"]).json()

    finished = start_refinement(
        client,
        session["id"],
        first_revision["session_version"],
        "early-finish",
        {"finish_early": True},
    )
    finished_operation = client.get(finished.headers["location"]).json()
    finished_revision = client.get(finished_operation["result_resource_id"]).json()

    assert finished_revision["brief"]["refinement"]["completed"] is True
    assert chat.calls[-1]["force_final"] is True

    answers = [
        refinement_response(ready=False, question="Which pose?"),
        refinement_response(ready=False, question="Which style?"),
        refinement_response(ready=False, question="Which view?"),
        refinement_response(ready=True),
    ]
    capped_chat = FakeChatProvider(answers)
    capped_store = SQLiteStore(tmp_path / "capped.sqlite3")
    capped_client = TestClient(create_app(capped_store, chat_provider=capped_chat))
    capped_session = create_session(capped_client)
    current = start_refinement(capped_client, capped_session["id"], 1, "cap-start", {})
    revision = capped_client.get(
        capped_client.get(current.headers["location"]).json()["result_resource_id"],
    ).json()
    for index in range(3):
        current = start_refinement(
            capped_client,
            capped_session["id"],
            revision["session_version"],
            f"cap-answer-{index}",
            {"answer": "Standing"},
        )
        operation = capped_client.get(current.headers["location"]).json()
        revision = capped_client.get(operation["result_resource_id"]).json()

    assert len(capped_chat.calls) == 4
    assert capped_chat.calls[-1]["force_final"] is True
    assert revision["brief"]["refinement"]["completed"] is True
    assert len(revision["brief"]["refinement"]["history"]) == 3


def test_refinement_with_reference_ids(tmp_path):
    """Test refinement with reference images selected."""
    from PIL import Image, ImageDraw
    
    chat = FakeChatProvider([
        refinement_response(ready=True),
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    session = create_session(client)
    
    # Upload a reference image
    from io import BytesIO
    from PIL import Image, ImageDraw, PngImagePlugin
    
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload_response = client.post(
        f"/api/v1/sessions/{session['id']}/references",
        headers={"If-Match": f'"session-{session["session_version"]}"', "Idempotency-Key": "upload-ref-1", "Content-Type": "image/png"},
        content=img_bytes,
    )
    assert upload_response.status_code == 201
    ref_id = upload_response.json()["id"]
    session_version_after_upload = upload_response.json()["session_version"]
    
    # Start refinement with reference_ids
    response = start_refinement(
        client,
        session["id"],
        session_version_after_upload,
        "refine-with-refs",
        {"reference_ids": [ref_id]},
    )
    assert response.status_code == 202
    
    # Check operation completed successfully
    operation = client.get(response.headers["location"]).json()
    assert operation["state"] == "succeeded"
    
    # Verify chat was called with reference images
    assert len(chat.calls) == 1
    context = chat.calls[0]
    assert "reference_images" in context
    assert len(context["reference_images"]) == 1
    assert context["reference_images"][0]["id"] == ref_id


def test_refinement_rejects_duplicate_reference_ids(tmp_path):
    """Test that duplicate reference_ids are rejected."""
    chat = FakeChatProvider([
        refinement_response(ready=True),
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    session = create_session(client)
    
    # Upload reference images
    from io import BytesIO
    from PIL import Image, PngImagePlugin
    
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload1 = client.post(
        f"/api/v1/sessions/{session['id']}/references",
        headers={"If-Match": f'"session-{session["session_version"]}"', "Idempotency-Key": "upload-ref-1", "Content-Type": "image/png"},
        content=img_bytes,
    )
    assert upload1.status_code == 201
    ref1 = upload1.json()["id"]
    
    upload2 = client.post(
        f"/api/v1/sessions/{session['id']}/references",
        headers={"If-Match": f'"session-{upload1.json()["session_version"]}"', "Idempotency-Key": "upload-ref-2", "Content-Type": "image/png"},
        content=img_bytes,
    )
    assert upload2.status_code == 201
    ref2 = upload2.json()["id"]
    
    # Try with duplicate IDs
    response = start_refinement(
        client,
        session["id"],
        upload2.json()["session_version"],
        "refine-dup-refs",
        {"reference_ids": [ref1, ref1, ref2]},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "duplicate" in error["message"].lower()


def test_refinement_rejects_empty_reference_ids_array(tmp_path):
    """Test that empty reference_ids array is rejected."""
    chat = FakeChatProvider([
        refinement_response(ready=True),
    ])
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store, chat_provider=chat))
    session = create_session(client)
    
    response = start_refinement(
        client,
        session["id"],
        1,
        "refine-empty-refs",
        {"reference_ids": []},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert "empty" in error["message"].lower()


def test_refinement_with_invalid_reference_id(tmp_path):
    """Test that invalid reference_id is rejected."""
    chat = FakeChatProvider([
        refinement_response(ready=True),
    ])
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store, chat_provider=chat))
    session = create_session(client)
    
    response = start_refinement(
        client,
        session["id"],
        1,
        "refine-invalid-ref",
        {"reference_ids": ["invalid-id"]},
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_reference_selection"


def test_capabilities_include_refinement_vision(tmp_path):
    """Test that capabilities endpoint includes refinement_vision."""
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    
    response = client.get("/api/v1/capabilities")
    assert response.status_code == 200
    data = response.json()
    
    assert "reference_images" in data
    assert "refinement_vision" in data["reference_images"]
    vision = data["reference_images"]["refinement_vision"]
    
    assert vision["contract"] == "refinement-vision-v1"
    assert vision["state"] == "supported"
    assert "reason" in vision
    assert "max_references" in vision
    assert vision["max_references"] > 0


def test_get_refinement_capability_for_session(tmp_path):
    """Test getting refinement capability for a specific session."""
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    session = create_session(client)
    
    response = client.get(f"/api/v1/sessions/{session['id']}/refinement/capability")
    assert response.status_code == 200
    data = response.json()
    
    assert "refinement_vision" in data
    vision = data["refinement_vision"]
    assert vision["contract"] == "refinement-vision-v1"
    assert vision["state"] == "supported"
    assert "max_references" in vision


def test_get_refinement_capability_session_not_found(tmp_path):
    """Test that non-existent session returns 404."""
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(store))
    
    response = client.get("/api/v1/sessions/non-existent/refinement/capability")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "session_not_found"


def test_refinement_with_answer_and_reference_ids(tmp_path):
    """Test refinement answer with reference images."""
    chat = FakeChatProvider([
        refinement_response(ready=False),
        refinement_response(ready=True),
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    session = create_session(client)
    
    # Upload a reference image
    from io import BytesIO
    from PIL import Image, PngImagePlugin
    
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload_response = client.post(
        f"/api/v1/sessions/{session['id']}/references",
        headers={"If-Match": f'"session-{session["session_version"]}"', "Idempotency-Key": "upload-ref-1", "Content-Type": "image/png"},
        content=img_bytes,
    )
    assert upload_response.status_code == 201
    ref_id = upload_response.json()["id"]
    session_version_after_upload = upload_response.json()["session_version"]
    
    # First refinement step with reference
    response = start_refinement(
        client,
        session["id"],
        session_version_after_upload,
        "refine-1",
        {"reference_ids": [ref_id]},
    )
    assert response.status_code == 202
    
    operation = client.get(response.headers["location"]).json()
    assert operation["state"] == "succeeded"
    
    # Second step with answer and reference
    revision = client.get(operation["result_resource_id"]).json()
    response = start_refinement(
        client,
        session["id"],
        revision["session_version"],
        "refine-2",
        {"answer": "Standing", "reference_ids": [ref_id]},
    )
    assert response.status_code == 202
    
    operation2 = client.get(response.headers["location"]).json()
    assert operation2["state"] == "succeeded"
    
    # Verify history includes answer and context
    assert len(chat.calls) == 2
    assert chat.calls[0].get("reference_images") is not None
    assert chat.calls[1].get("reference_images") is not None
    assert chat.calls[1]["history"][0]["answer"] == "Standing"
