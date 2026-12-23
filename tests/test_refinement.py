import json

import pytest

from shapejourney.brief import build_brief
from shapejourney.cli import main
from shapejourney.refinement import refine_step


def response(ready, question="Which pose?", choices=None, issues=None):
    return json.dumps({
        "ready": ready,
        "brief": {
            "subject": "fox",
            "characteristic_features": ["pointed ears"],
            "pose_description": "facing left",
            "style": "playful",
            "internal_cutouts": True,
        },
        "question": "" if ready else question,
        "choices": [] if ready else (choices or ["Sitting", "Standing", "Running"]),
        "validation_issues": issues or [],
    })


class FakeChat:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.contexts = []

    def complete(self, system, context):
        self.contexts.append(context)
        return next(self.replies)


@pytest.fixture
def configured_chat(monkeypatch):
    for key, value in {
        "LITELLM_BASE_URL": "http://localhost:4000/v1",
        "LITELLM_API_KEY": "test-token",
        "LITELLM_REFINEMENT_MODEL": "chat-model",
    }.items():
        monkeypatch.setenv(key, value)


def test_rejection_does_not_save_brief(tmp_path, monkeypatch, configured_chat):
    chat = FakeChat([response(True)])
    monkeypatch.setattr("shapejourney.cli.LiteLLMChatProvider", lambda *args: chat)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    output = tmp_path / "brief.json"
    assert main(["refine", "--prompt", "a fox", "--output", str(output)]) == 1
    assert not output.exists()


def test_early_finish_and_free_text(tmp_path, monkeypatch, configured_chat):
    chat = FakeChat([response(False), response(False, question="Which style?"), response(True)])
    monkeypatch.setattr("shapejourney.cli.LiteLLMChatProvider", lambda *args: chat)
    answers = iter(["D", "red fox sitting", "fertig", "ja"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    output = tmp_path / "brief.json"
    assert main(["refine", "--prompt", "fox", "--output", str(output)]) == 0
    saved = json.loads(output.read_text())
    assert saved["refinement"]["history"][0]["answer"] == "red fox sitting"
    assert len(saved["refinement"]["history"]) == 1
    assert chat.contexts[-1]["force_final"] is True


def test_three_round_limit_and_decide_for_me(tmp_path, monkeypatch, configured_chat):
    chat = FakeChat([response(False), response(False, question="Which style?"),
                     response(False, question="Which viewpoint?"), response(True)])
    monkeypatch.setattr("shapejourney.cli.LiteLLMChatProvider", lambda *args: chat)
    answers = iter(["A", "decide for me", "a mix of B and C", "y"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    output = tmp_path / "brief.json"
    assert main(["refine", "--prompt", "fox", "--output", str(output)]) == 0
    history = json.loads(output.read_text())["refinement"]["history"]
    assert [entry["answer"] for entry in history] == [
        "A. Sitting", "decide for me", "a mix of B and C",
    ]
    assert chat.contexts[-1]["force_final"] is True
    assert len(chat.contexts[-1]["history"]) == 3


@pytest.mark.parametrize("reply", [
    "not json",
    json.dumps({"ready": "yes"}),
    response(False, choices=["same", "same", "other"]),
    response(True, issues=["conflicting poses"]),
])
def test_invalid_model_response_fails(reply):
    with pytest.raises(ValueError):
        refine_step(FakeChat([reply]), "fox", 120, 100, [], False)


def test_unapproved_or_conflicting_brief_never_generates(tmp_path, monkeypatch, capsys):
    brief = build_brief("fox", 120, 100).to_dict()
    brief["refinement"]["user_approved"] = False
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(brief))
    assert main(["generate", "--brief", str(path), "--output", str(tmp_path / "design.svg")]) == 2
    assert "approved" in capsys.readouterr().err
    assert not (tmp_path / "design.svg").exists()
    brief["refinement"]["user_approved"] = True
    brief["pose_description"] = "facing left and facing right"
    path.write_text(json.dumps(brief))
    assert main(["generate", "--brief", str(path), "--output", str(tmp_path / "design.svg")]) == 2
    assert "conflicting" in capsys.readouterr().err


def test_brief_dimensions_cannot_be_overridden(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main(["generate", "--brief", str(tmp_path / "brief.json"), "--width", "80",
              "--output", str(tmp_path / "design.svg")])
    assert exc.value.code == 2


def test_refinement_preserves_cutout_decision():
    data = json.loads(response(True))
    data["brief"]["internal_cutouts"] = False
    result = refine_step(FakeChat([json.dumps(data)]), "fox without cutouts", 120, 100, [], False)
    assert result.brief.constraints.internal_cutouts is False
    assert result.brief.refinement["user_approved"] is False


def test_refinement_rejects_repeated_question():
    history = [{"question": "Which pose?", "choices": ["A", "B", "C"], "answer": "A"}]
    with pytest.raises(ValueError, match="repeated"):
        refine_step(FakeChat([response(False, question="  Which   pose? ")]),
                    "fox", 120, 100, history, False)


def test_work_title_is_optional_and_rejects_paths_or_file_extensions():
    valid = json.loads(response(True))
    valid["work_title"] = "  Sitting   Fox  "
    available = refine_step(
        FakeChat([json.dumps(valid)]),
        "fox",
        120,
        100,
        [],
        False,
    )
    assert available.work_title == "Sitting Fox"
    assert available.work_title_reason is None

    invalid = json.loads(response(True))
    invalid["work_title"] = "../Sitting Fox.svg"
    unavailable = refine_step(
        FakeChat([json.dumps(invalid)]),
        "fox",
        120,
        100,
        [],
        False,
    )
    assert unavailable.work_title is None
    assert unavailable.work_title_reason == "invalid_format"

    too_long = json.loads(response(True))
    too_long["work_title"] = "x" * 121
    rejected = refine_step(
        FakeChat([json.dumps(too_long)]),
        "fox",
        120,
        100,
        [],
        False,
    )
    assert rejected.work_title is None
    assert rejected.work_title_reason == "invalid_format"
