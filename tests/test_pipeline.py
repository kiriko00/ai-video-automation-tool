import pytest

from video_tool.pipeline import QUOTE_LIFETIME, Pipeline, ready_job, render_inputs, request_for
from video_tool.storage import StudioError


def produce(pipeline, project, stage, scene_ids=(), *, replace=False):
    quote = pipeline.quote(project.id, stage, list(scene_ids), replace=replace)
    pipeline.submit(project.id, quote, approved=True)
    pipeline.refresh(project.id)
    return quote


def test_approval_scope_expiry_and_duplicate_guard(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    quote = pipeline.quote(project.id, "reference", [])
    with pytest.raises(StudioError, match="Approve"):
        pipeline.submit(project.id, quote, approved=False)
    provider.scope = "different-account"
    with pytest.raises(StudioError, match="workspace changed"):
        pipeline.submit(project.id, quote, approved=True)
    provider.scope = "test-workspace"
    expired = quote.model_copy(update={"created": quote.created - QUOTE_LIFETIME})
    with pytest.raises(StudioError, match="expired"):
        pipeline.submit(project.id, expired, approved=True)
    assert not provider.requests
    pipeline.submit(project.id, quote, approved=True)
    pipeline.refresh(project.id)
    with pytest.raises(StudioError, match="already been used"):
        pipeline.submit(project.id, quote, approved=True)
    assert len(provider.requests) == 1


def test_unknown_cost_requires_explicit_approval_and_edited_plan_rejects_quote(studio):
    store, project, provider = studio
    provider.unknown_cost = True
    pipeline = Pipeline(store, provider)
    quote = pipeline.quote(project.id, "reference", [])
    assert quote.lines[0].credits is None
    with pytest.raises(StudioError, match="unknown"):
        pipeline.submit(project.id, quote, approved=True)
    store.edit(project.id, lambda item: setattr(item.settings, "style", "Blueprint"))
    with pytest.raises(StudioError, match="settings changed"):
        pipeline.submit(project.id, quote, approved=True, accept_unknown=True)
    assert not provider.requests
    current = pipeline.quote(project.id, "reference", [])
    pipeline.submit(project.id, current, approved=True, accept_unknown=True)
    assert len(provider.requests) == 1


def test_restart_polls_known_id_and_recovers_missing_download_without_submitting(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    provider.pending = True
    quote = pipeline.quote(project.id, "reference", [])
    pipeline.submit(project.id, quote, approved=True)
    job_id = store.load(project.id).jobs["reference"].job_id
    assert job_id in provider.records
    restored = Pipeline(type(store)(store.root), provider)
    assert restored.refresh(project.id) == 1
    provider.records[job_id]["status"] = "completed"
    provider.fail_download = True
    assert restored.refresh(project.id) == 0
    assert store.load(project.id).jobs["reference"].state == "download"
    provider.fail_download = False
    restored.refresh(project.id)
    job = store.load(project.id).jobs["reference"]
    assert job.state == "ready"
    assert job.job_id == job_id
    store.asset(project.id, job).unlink()
    restored.refresh(project.id)
    assert store.asset(project.id, job).is_file()
    assert len(provider.requests) == 1


def test_unknown_submission_adopts_matching_job_with_no_second_create(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    provider.fail_submit = True
    quote = pipeline.quote(project.id, "reference", [])
    with pytest.raises(StudioError, match="uncertain"):
        pipeline.submit(project.id, quote, approved=True)
    with pytest.raises(StudioError, match="uncertain"):
        pipeline.quote(project.id, "reference", [])
    assert store.load(project.id).jobs["reference"].state == "submitting"
    matching = next(iter(provider.records))
    provider.records[matching]["params"]["prompt"] = "Different prompt"
    with pytest.raises(StudioError, match="does not match"):
        pipeline.reconcile(project.id, "reference", matching)
    provider.records[matching]["params"]["prompt"] = quote.lines[0].request.args[1]
    pipeline.reconcile(project.id, "reference", matching)
    pipeline.refresh(project.id)
    assert store.load(project.id).jobs["reference"].state == "ready"
    assert len(provider.requests) == 1


def test_selective_regeneration_preserves_sibling_and_references_provider_job(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    first, second = project.scene_ids
    produce(pipeline, project, "reference")
    reference = store.load(project.id).jobs["reference"].job_id
    produce(pipeline, project, "image", [first, second])
    before = store.load(project.id)
    assert before.jobs[f"image:{first}"].request.args[-2:] == ["--image", reference]
    produce(pipeline, project, "image", [first], replace=True)
    after = store.load(project.id)
    assert after.jobs[f"image:{first}"].job_id != before.jobs[f"image:{first}"].job_id
    assert after.jobs[f"image:{second}"] == before.jobs[f"image:{second}"]
    assert after.job_history[-1] == before.jobs[f"image:{first}"]

    def edit(item):
        entries = item.scenes()
        entries[0].scene.illustration = "A different composition"
        item.set_scenes(entries[::-1])

    store.edit(project.id, edit)
    current = store.load(project.id)
    assert current.scene_ids == [second, first]
    assert not ready_job(store, current, request_for(store, current, "image", first))
    assert ready_job(store, current, request_for(store, current, "image", second))


def test_fully_animated_mode_requires_animation_for_every_scene(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    store.edit(project.id, lambda item: setattr(item.settings, "mode", "animated"))
    produce(pipeline, project, "reference")
    produce(pipeline, project, "image", project.scene_ids)
    produce(pipeline, project, "voice", project.scene_ids)
    produce(pipeline, project, "video", project.scene_ids[:1])
    with pytest.raises(StudioError, match="Scene 2.*Animation is missing"):
        render_inputs(store, store.load(project.id))
    produce(pipeline, project, "video", project.scene_ids[1:])
    assert all(video for _, _, _, video in render_inputs(store, store.load(project.id)))


def test_concurrent_replacement_quotes_cannot_charge_for_the_same_prior_attempt(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    produce(pipeline, project, "reference")
    first = pipeline.quote(project.id, "reference", [], replace=True)
    second = pipeline.quote(project.id, "reference", [], replace=True)
    pipeline.submit(project.id, first, approved=True)
    pipeline.refresh(project.id)
    with pytest.raises(StudioError, match="production state changed"):
        pipeline.submit(project.id, second, approved=True)
    assert len(provider.requests) == 2


def test_broken_completed_download_can_be_replaced_with_new_approval(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    provider.fail_download = True
    produce(pipeline, project, "reference")
    assert store.load(project.id).jobs["reference"].state == "download"
    with pytest.raises(StudioError, match="no new jobs"):
        pipeline.quote(project.id, "reference", [])
    provider.fail_download = False
    produce(pipeline, project, "reference", replace=True)
    snapshot = store.load(project.id)
    assert snapshot.jobs["reference"].state == "ready"
    assert snapshot.job_history[0].state == "download"
    assert len(provider.requests) == 2


def test_known_cost_increase_or_estimation_failure_prevents_paid_batch(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    quote = pipeline.quote(project.id, "reference", [])
    provider.price = 3
    with pytest.raises(StudioError, match="estimate increased"):
        pipeline.submit(project.id, quote, approved=True)
    provider.estimate_failure = True
    with pytest.raises(StudioError, match="Could not recheck"):
        pipeline.submit(project.id, quote, approved=True)
    with pytest.raises(StudioError, match="Estimate failed"):
        pipeline.quote(project.id, "reference", [])
    assert not provider.requests
    assert not store.load(project.id).jobs


def test_failed_replacement_can_restore_compatible_image_without_credits(studio):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    produce(pipeline, project, "reference")
    first = project.scene_ids[0]
    key = f"image:{first}"
    produce(pipeline, project, "image", [first])
    original = store.load(project.id).jobs[key]
    quote = pipeline.quote(project.id, "image", [first], replace=True)
    pipeline.submit(project.id, quote, approved=True)
    with pytest.raises(StudioError, match="no compatible"):
        pipeline.restore(project.id, key)
    job_id = store.load(project.id).jobs[key].job_id
    provider.records[job_id].update(
        status="failed", fail_reason="Result https://cdn.example/signed?key=test"
    )
    pipeline.refresh(project.id)
    assert "key=test" not in store.load(project.id).jobs[key].error
    pipeline.restore(project.id, key)
    latest = store.load(project.id)
    assert latest.jobs[key] == original
    assert latest.job_history[-1].job_id == job_id
    assert len(provider.requests) == 3


def test_refresh_repairs_completed_local_file_without_provider_auth(studio, monkeypatch):
    store, project, provider = studio
    pipeline = Pipeline(store, provider)
    produce(pipeline, project, "reference")
    store.edit(project.id, lambda item: setattr(item.jobs["reference"], "state", "download"))

    def unauthenticated():
        pytest.fail("A validated local file should not require remote credentials.")

    monkeypatch.setattr(provider, "context", unauthenticated)
    assert pipeline.refresh(project.id) == 0
    assert store.load(project.id).jobs["reference"].state == "ready"
    assert len(provider.downloads) == 1
