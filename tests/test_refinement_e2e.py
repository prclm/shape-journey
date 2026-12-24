"""
End-to-end tests for refinement with reference images.
"""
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
    """Generate a refinement response payload."""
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
    """Fake chat provider that tracks calls and their context."""
    
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def complete(self, system, context):
        """Track the call and return next reply."""
        self.calls.append(context)
        result = next(self.replies)
        if isinstance(result, Exception):
            raise result
        return result


class FakeImageProvider:
    """Fake image provider that generates simple images."""
    
    def __init__(self):
        self.calls = 0

    def generate(self, prompt, count):
        """Generate simple test images."""
        self.calls += 1
        image = Image.new("RGB", (64, 64), "white")
        ImageDraw.Draw(image).rectangle((8, 8, 56, 56), fill="black")
        return [image] * count


def create_session(client: TestClient, key: str = "create-session") -> dict:
    """Create a new session via the API."""
    response = client.post(
        "/api/v1/sessions",
        headers={"Idempotency-Key": key},
        json={"idea": "A sitting fox", "width_mm": 120, "height_mm": 100},
    )
    assert response.status_code == 201
    return response.json()


def upload_reference(
    client: TestClient,
    session_id: str,
    session_version: int,
    key: str,
    image_bytes: bytes,
) -> dict:
    """Upload a reference image with If-Match header."""
    response = client.post(
        f"/api/v1/sessions/{session_id}/references",
        headers={
            "If-Match": f'"session-{session_version}"',
            "Idempotency-Key": key,
            "Content-Type": "image/png",
        },
        content=image_bytes,
    )
    assert response.status_code == 201
    return response.json()


def start_refinement(
    client: TestClient,
    session_id: str,
    version: int,
    key: str,
    body: dict,
) -> tuple:
    """Start a refinement step with If-Match header. Returns (response, key)."""
    response = client.post(
        f"/api/v1/sessions/{session_id}/refinement",
        headers={"If-Match": f'"session-{version}"', "Idempotency-Key": key},
        json=body,
    )
    assert response.status_code == 202
    return response, key


def get_operation(client: TestClient, location: str, idempotency_key: str) -> dict:
    """Get operation status from location header."""
    operation = client.get(location).json()
    assert operation["state"] == "succeeded"
    
    # Lookup operation by idempotency key to get operation_id
    lookup = client.post(
        "/api/v1/requests/lookup",
        json={"idempotency_key": idempotency_key},
    )
    assert lookup.status_code == 200
    operation_data = lookup.json()
    if operation_data["status"] == "found":
        operation_id = operation_data["response"]["operation_id"]
    else:
        operation_id = operation_data["uncertain_operation_id"]
    
    operation["operation_id"] = operation_id
    return operation


def get_revision(client: TestClient, resource_id: str) -> dict:
    """Get revision from resource ID."""
    revision = client.get(resource_id).json()
    return revision


def test_refinement_e2e_with_references(tmp_path):
    """Test complete refinement flow with reference images."""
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
    
    # Step 1: Create a session
    session = create_session(client)
    session_id = session["id"]
    initial_version = session["session_version"]
    assert initial_version == 1
    
    # Step 2: Upload a reference image with If-Match header
    from io import BytesIO
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload1 = upload_reference(
        client,
        session_id,
        initial_version,
        "upload-ref-1",
        img_bytes,
    )
    ref_id_1 = upload1["id"]
    version_after_upload = upload1["session_version"]
    assert version_after_upload == 2
    
    # Step 3: Create an initial brief (refinement completes with ready=True)
    refine_response, refine_key = start_refinement(
        client,
        session_id,
        version_after_upload,
        "refine-initial",
        {"reference_ids": [ref_id_1]},
    )
    operation = get_operation(client, refine_response.headers["location"], refine_key)
    
    # Verify operation state
    assert operation["state"] == "succeeded"
    assert operation["result_resource_id"].startswith("/api/v1/sessions/")
    
    # Step 4: Get the revision
    revision = get_revision(client, operation["result_resource_id"])
    assert revision["brief"]["refinement"]["completed"] is True
    
    # Step 5: Verify provider received references in context
    assert len(chat.calls) == 1
    context = chat.calls[0]
    assert "reference_images" in context
    assert len(context["reference_images"]) == 1
    assert context["reference_images"][0]["id"] == ref_id_1
    
    # Step 6: Verify operation stored references
    op_refs = store.get_operation_references(operation["operation_id"])
    assert len(op_refs) == 1
    assert op_refs[0]["reference_id"] == ref_id_1


def test_refinement_e2e_with_multiple_references(tmp_path):
    """Test refinement with multiple reference images."""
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
    
    # Create session
    session = create_session(client)
    session_id = session["id"]
    
    # Upload two reference images
    from io import BytesIO
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload1 = upload_reference(
        client,
        session_id,
        session["session_version"],
        "upload-ref-1",
        img_bytes,
    )
    ref_id_1 = upload1["id"]
    version_1 = upload1["session_version"]
    
    upload2 = upload_reference(
        client,
        session_id,
        version_1,
        "upload-ref-2",
        img_bytes,
    )
    ref_id_2 = upload2["id"]
    version_2 = upload2["session_version"]
    
    # Start refinement with multiple references
    refine_response, refine_key = start_refinement(
        client,
        session_id,
        version_2,
        "refine-multiple",
        {"reference_ids": [ref_id_1, ref_id_2]},
    )
    operation = get_operation(client, refine_response.headers["location"], refine_key)
    
    # Verify provider received both references
    assert len(chat.calls) == 1
    context = chat.calls[0]
    assert "reference_images" in context
    assert len(context["reference_images"]) == 2
    assert context["reference_images"][0]["id"] == ref_id_1
    assert context["reference_images"][1]["id"] == ref_id_2
    
    # Verify operation stored both references in order
    op_refs = store.get_operation_references(operation["operation_id"])
    assert len(op_refs) == 2
    assert op_refs[0]["reference_id"] == ref_id_1
    assert op_refs[1]["reference_id"] == ref_id_2


def test_refinement_e2e_two_step_with_answer_and_reference(tmp_path):
    """Test two-step refinement: first with references, second with answer + reference."""
    chat = FakeChatProvider([
        refinement_response(ready=False),  # First call - asks question
        refinement_response(ready=True, title="Final Result", include_title=True),
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    
    # Create session
    session = create_session(client)
    session_id = session["id"]
    
    # Upload reference image
    from io import BytesIO
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload = upload_reference(
        client,
        session_id,
        session["session_version"],
        "upload-ref-1",
        img_bytes,
    )
    ref_id = upload["id"]
    version_after_upload = upload["session_version"]
    
    # First refinement step with reference_ids
    refine1, refine1_key = start_refinement(
        client,
        session_id,
        version_after_upload,
        "refine-step-1",
        {"reference_ids": [ref_id]},
    )
    operation1 = get_operation(client, refine1.headers["location"], refine1_key)
    revision1 = get_revision(client, operation1["result_resource_id"])
    
    # Verify first call context
    assert len(chat.calls) == 1
    assert chat.calls[0]["reference_images"] is not None
    assert len(chat.calls[0]["reference_images"]) == 1
    assert chat.calls[0]["reference_images"][0]["id"] == ref_id
    assert chat.calls[0]["history"] == []
    
    # Verify operation stored references
    op_refs1 = store.get_operation_references(operation1["operation_id"])
    assert len(op_refs1) == 1
    assert op_refs1[0]["reference_id"] == ref_id
    
    # Second refinement step with answer + reference_ids
    refine2, refine2_key = start_refinement(
        client,
        session_id,
        revision1["session_version"],
        "refine-step-2",
        {"answer": "Standing", "reference_ids": [ref_id]},
    )
    operation2 = get_operation(client, refine2.headers["location"], refine2_key)
    revision2 = get_revision(client, operation2["result_resource_id"])
    
    # Verify second call has history and references
    assert len(chat.calls) == 2
    assert chat.calls[1]["reference_images"] is not None
    assert len(chat.calls[1]["reference_images"]) == 1
    assert chat.calls[1]["reference_images"][0]["id"] == ref_id
    assert chat.calls[1]["history"] == [
        {
            "question": "Which pose?",
            "choices": ["Sitting", "Standing", "Running"],
            "answer": "Standing",
        }
    ]
    
    # Verify second operation stored references
    op_refs2 = store.get_operation_references(operation2["operation_id"])
    assert len(op_refs2) == 1
    assert op_refs2[0]["reference_id"] == ref_id
    
    # Verify refinement completed
    assert revision2["brief"]["refinement"]["completed"] is True
    assert revision2["work_title"]["value"] == "Final Result"


def test_refinement_e2e_history_persists_with_references(tmp_path):
    """Test that conversation history persists across refinement steps with references."""
    chat = FakeChatProvider([
        refinement_response(ready=False),  # Step 1 - asks question
        refinement_response(ready=True, title="Final", include_title=True),  # Step 2 - completes with answer
    ])
    image_provider = FakeImageProvider()
    store = SQLiteStore(tmp_path / "api.sqlite3")
    client = TestClient(create_app(
        store,
        image_provider=image_provider,
        chat_provider=chat,
    ))
    
    # Create session
    session = create_session(client)
    session_id = session["id"]
    
    # Upload reference
    from io import BytesIO
    output = BytesIO()
    Image.new("RGB", (64, 64), "white").save(output, "PNG")
    img_bytes = output.getvalue()
    
    upload = upload_reference(
        client,
        session_id,
        session["session_version"],
        "upload-ref",
        img_bytes,
    )
    ref_id = upload["id"]
    version = upload["session_version"]
    
    # Step 1: First refinement with reference (no answer)
    refine1, refine1_key = start_refinement(
        client,
        session_id,
        version,
        "refine-1",
        {"reference_ids": [ref_id]},
    )
    operation1 = get_operation(client, refine1.headers["location"], refine1_key)
    revision1 = get_revision(client, operation1["result_resource_id"])
    
    # Verify first call has reference and no history
    assert len(chat.calls) == 1
    assert chat.calls[0]["reference_images"] is not None
    assert len(chat.calls[0]["reference_images"]) == 1
    assert chat.calls[0]["reference_images"][0]["id"] == ref_id
    assert chat.calls[0]["history"] == []
    
    # Verify operation stored references
    op_refs1 = store.get_operation_references(operation1["operation_id"])
    assert len(op_refs1) == 1
    assert op_refs1[0]["reference_id"] == ref_id
    
    # Step 2: Second refinement with answer + reference (completes)
    refine2, refine2_key = start_refinement(
        client,
        session_id,
        revision1["session_version"],
        "refine-2",
        {"answer": "Standing", "reference_ids": [ref_id]},
    )
    operation2 = get_operation(client, refine2.headers["location"], refine2_key)
    revision2 = get_revision(client, operation2["result_resource_id"])
    
    # Verify second call has reference and history with answer
    assert len(chat.calls) == 2
    assert chat.calls[1]["reference_images"] is not None
    assert len(chat.calls[1]["reference_images"]) == 1
    assert chat.calls[1]["reference_images"][0]["id"] == ref_id
    assert len(chat.calls[1]["history"]) == 1
    assert chat.calls[1]["history"][0]["question"] == "Which pose?"
    assert chat.calls[1]["history"][0]["answer"] == "Standing"
    
    # Verify second operation stored references
    op_refs2 = store.get_operation_references(operation2["operation_id"])
    assert len(op_refs2) == 1
    assert op_refs2[0]["reference_id"] == ref_id
    
    # Verify refinement completed
    assert revision2["brief"]["refinement"]["completed"] is True
    assert revision2["work_title"]["value"] == "Final"
