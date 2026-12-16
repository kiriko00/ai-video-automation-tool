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


def test_cost_and_create_send_complete_multiline_story_prompt(monkeypatch):
    calls = []

    def fake_command(args, **kwargs):
        calls.append(args)
        return '{"credits_exact": null, "credits": 2}' if args[2] == "cost" else f'["{JOB}"]'

    monkeypatch.setattr(providers, "command", fake_command)
    provider = Higgsfield("test-cli")
    request = Request(
        stage="voice",
        key="voice:scene",
        model="text2speech_v2",
        args=["--prompt", "The first sentence.\n\nHere is the payoff.", "--voice_id", "voice-1"],
    )
    assert provider.estimate(request) == 2
    assert provider.submit(request) == JOB
    assert all(args[5] == "The first sentence. Here is the payoff." for args in calls)
    assert "\n\n" in request.args[1]


def test_unpriced_result_is_distinct_from_invalid_credit_response(monkeypatch):
    provider = Higgsfield("test-cli")
    request = Request(stage="reference", key="reference", model="nano_banana_2", args=[])
    monkeypatch.setattr(providers, "command", lambda *args, **kwargs: '{"credits":null}')
    with pytest.raises(providers.CostUnavailable):
        provider.estimate(request)
    monkeypatch.setattr(providers, "command", lambda *args, **kwargs: '{"credits":true}')
    with pytest.raises(ProviderError, match="readable") as error:
        provider.estimate(request)
    assert not isinstance(error.value, providers.CostUnavailable)


@pytest.mark.parametrize(
    "url",
    ["http://cdn.example/image", "https://@cdn.example/image", "https://cdn.example:8190/image"],
)
def test_asset_links_require_standard_https_without_userinfo(monkeypatch, url):
    def unexpected_lookup(*args, **kwargs):
        pytest.fail("A malformed or unusable link must be rejected before DNS.")

    monkeypatch.setattr(providers.socket, "getaddrinfo", unexpected_lookup)
    with pytest.raises(ProviderError, match="HTTPS"):
        providers.validate_asset_url(url)


def test_asset_link_resolution_requires_public_addresses(monkeypatch):
    monkeypatch.setattr(
        providers.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (0, 0, 0, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(ProviderError, match="public HTTPS"):
        providers.validate_asset_url("https://assets.example/image")


def test_provider_errors_remove_urls_and_bearer_values():
    message = providers.safe_provider_detail(
        "Expired https://assets.example/file?signature=fake and Bearer fixture-secret"
    )
    assert message == "Expired [provider URL] and Bearer [redacted]"
