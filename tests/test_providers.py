from pathlib import Path

import pytest

from video_tool import providers
from video_tool.models import Project, Request
from video_tool.providers import (
    CodexPlanner,
    Higgsfield,
    ProviderError,
    import_plan,
    storyboard_schema,
)

JOB = "12345678-1234-5678-abcd-123456789abc"


def test_cli_contract_uses_documented_async_create_get_and_cost(monkeypatch):
    calls = []

    def fake_command(args, **kwargs):
        calls.append(args)
        if args[1:3] == ["generate", "cost"]:
            return '{"credits": 3, "credits_exact": 2.5}'
        if args[1:3] == ["generate", "create"]:
            return f'["{JOB}"]'
        return f'{{"id":"{JOB}","status":"completed","result_url":"https://fixtures.invalid/file"}}'

    monkeypatch.setattr(providers, "command", fake_command)
    provider = Higgsfield("test-cli")
    request = Request(
        stage="image",
        key="image:a",
        model="nano_banana_2",
        args=["--prompt", "Ink drawing", "--image", JOB],
    )
    assert provider.estimate(request) == 2.5
    assert provider.submit(request) == JOB
    assert provider.inspect(JOB)["status"] == "completed"
    assert calls == [
        ["test-cli", "generate", "cost", request.model, *request.args, "--json", "--no-color"],
        ["test-cli", "generate", "create", request.model, *request.args, "--json", "--no-color"],
        ["test-cli", "generate", "get", JOB, "--json", "--no-color"],
    ]


def test_cost_and_bad_submission_fail_closed(monkeypatch):
    provider = Higgsfield("test-cli")
    request = Request(stage="reference", key="reference", model="nano_banana_2", args=[])
    monkeypatch.setattr(providers, "command", lambda *args, **kwargs: '{"balance":99}')
    with pytest.raises(ProviderError, match="credit estimate"):
        provider.estimate(request)
    with pytest.raises(ProviderError, match="exactly one"):
        provider.submit(request)
    with pytest.raises(ProviderError, match="full Higgsfield"):
        provider.inspect("--help")


def test_codex_uses_schema_output_file_and_isolated_cwd(monkeypatch):
    plan = Path("examples/storyboard.json").read_bytes()
    captured = {}

    def fake_command(args, **kwargs):
        captured.update(args=args, **kwargs)
        output = Path(args[args.index("--output-last-message") + 1])
        schema = Path(args[args.index("--output-schema") + 1])
        assert output.parent == kwargs["cwd"] == schema.parent
        assert '"title"' in schema.read_text(encoding="utf-8")
        output.write_bytes(plan)
        return ""

    monkeypatch.setattr(providers, "command", fake_command)
    project = Project(name="Example", concept="Explain task switching.")
    result = CodexPlanner("test-codex").create(project, "configured-model")
    assert result == import_plan(plan)
    assert "Explain task switching." in captured["stdin"]
    assert captured["args"][-3:] == ["--model", "configured-model", "-"]
    assert "read-only" in captured["args"]
    schema = storyboard_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    assert "title" in schema["properties"]


def test_manual_import_reports_required_fields():
    with pytest.raises(ValueError):
        # Pydantic must also reject extra provider fields when loading structured projects.
        Project.model_validate({"name": "Example", "concept": "A story", "token": "fake"})
    with pytest.raises(providers.StudioError, match="scenes"):
        import_plan(b'{"title":"Missing scenes"}')
