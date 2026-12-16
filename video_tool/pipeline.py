"""Stage dependencies, credit approval, and resumable generation."""

from __future__ import annotations

import math
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from filelock import Timeout

from .media import LEAD, TAIL, ingest, wav_seconds
from .models import Job, Project, Quote, QuoteLine, Request, digest, now
from .providers import CostUnavailable, Higgsfield, ProviderError, safe_provider_detail, single_line
from .storage import Store, StudioError

QUOTE_LIFETIME = timedelta(minutes=10)
ACTIVE = {"queued", "in_progress", "download"}
TERMINAL_FAILURE = {"failed", "canceled", "cancelled", "rejected", "nsfw", "error"}


def reference_request(project: Project) -> Request:
    plan, settings = project.storyboard, project.settings
    if plan is None:
        raise StudioError("Create or import a storyboard first.")
    if not settings.palette[1]:
        raise StudioError("Describe the custom visual style before generating imagery.")
    prompt = (
        "Create an original animation model sheet on a clean background. Show the same "
        "stick-figure character as a centered full-body front view and smaller three-quarter "
        "and side views. Match proportions, line weight, color, expression, and the recurring "
        "accessory exactly across views. Use no lettering, labels, watermark, or logos. "
        f"Character design: {plan.character}. House style: {settings.palette[1]}. "
        f"Project art direction: {plan.style_notes}."
    )
    return Request(
        stage="reference",
        key="reference",
        model=settings.image_model,
        args=[
            "--prompt",
            prompt,
            "--aspect_ratio",
            "1:1",
            "--resolution",
            settings.image_resolution,
        ],
    )


def ready_job(store: Store, project: Project, request: Request) -> Job | None:
    job = project.jobs.get(request.key)
    if (
        job
        and job.state == "ready"
        and job.job_id
        and job.request.signature == request.signature
        and store.asset(project.id, job).is_file()
    ):
        return job
    return None


def request_for(store: Store, project: Project, stage: str, scene_id: str | None = None) -> Request:
    if stage == "reference":
        return reference_request(project)
    plan, settings = project.storyboard, project.settings
    if plan is None:
        raise StudioError("Create or import a storyboard first.")
    entry = next((entry for entry in project.scenes() if entry.id == scene_id), None)
    if entry is None:
        raise StudioError("This scene is no longer in the storyboard.")
    scene = entry.scene
    key = f"{stage}:{entry.id}"
    if stage == "voice":
        if not settings.voice_id:
            raise StudioError("Save a Higgsfield voice ID in Setup before generating narration.")
        return Request(
            stage=stage,
            key=key,
            model="text2speech_v2",
            args=[
                "--prompt",
                scene.narration,
                "--variant",
                settings.voice_engine,
                "--voice_id",
                settings.voice_id,
                "--voice_type",
                settings.voice_type,
            ],
        )
    if stage == "image":
        reference = ready_job(store, project, reference_request(project))
        if reference is None:
            raise StudioError(
                "Generate the current character reference before quoting illustrations."
            )
        prompt = (
            "Illustrate one original stick-figure animation shot. Use the supplied model sheet "
            "strictly as the recurring character identity, and draw a single scene, with no "
            "model-sheet layout, letters, typography, logos, or watermarks. Match the line "
            "weight, silhouette, face and accessory. Keep important content above the "
            f"bottom fifth for captions. Art direction: {settings.palette[1]}. "
            f"Project style: {plan.style_notes}. Shot: {scene.illustration}."
        )
        return Request(
            stage=stage,
            key=key,
            model=settings.image_model,
            args=[
                "--prompt",
                prompt,
                "--aspect_ratio",
                settings.aspect,
                "--resolution",
                settings.image_resolution,
                "--image",
                reference.job_id,
            ],
        )
    if stage == "video":
        if not settings.animate_scene(scene):
            raise StudioError(
                "This scene is set to local camera motion in the current production mode."
            )
        image = ready_job(store, project, request_for(store, project, "image", scene_id))
        voice = ready_job(store, project, request_for(store, project, "voice", scene_id))
        if image is None or voice is None:
            raise StudioError(
                "Complete the current illustration and narration before quoting animation."
            )
        seconds = wav_seconds(store.asset(project.id, voice)) + LEAD + TAIL
        prompt = (
            "Use the supplied illustration as the exact first frame. Preserve character "
            "identity, thin linework, palette and proportions throughout. No invented text, "
            "cuts, new characters, transformations or dialogue. Compose a single stable "
            f"animated shot. Direction: {scene.animation}."
        )
        if settings.video_model == "kling3_0":
            duration = min(15, max(5, math.ceil(seconds)))
            options = ["--mode", "pro", "--sound", "off"]
        else:
            duration = next((length for length in (4, 6, 8) if length >= seconds), 8)
            options = ["--variant", "veo-3-1-fast", "--quality", "basic"]
        if seconds > duration * 1.5:
            limit = 15 if settings.video_model == "kling3_0" else 8
            raise StudioError(
                f"Scene narration is {seconds:.1f}s for a model with {limit}s clips. "
                "Shorten or split the scene, or choose a longer model before quoting animation."
            )
        return Request(
            stage=stage,
            key=key,
            model=settings.video_model,
            args=[
                "--prompt",
                prompt,
                "--start-image",
                image.job_id,
                "--aspect_ratio",
                settings.aspect,
                "--duration",
                str(duration),
                *options,
            ],
        )
    raise StudioError("Unknown production stage.")


def render_inputs(store: Store, project: Project):
    if not project.storyboard:
        raise StudioError("Create or import a storyboard first.")
    inputs = []
    for index, entry in enumerate(project.scenes(), start=1):
        try:
            inputs.append(scene_inputs(store, project, entry))
        except StudioError as exc:
            raise StudioError(f"Scene {index} — {exc}") from exc
    return inputs


def scene_inputs(store: Store, project: Project, entry):
    image = ready_job(store, project, request_for(store, project, "image", entry.id))
    voice = ready_job(store, project, request_for(store, project, "voice", entry.id))
    if image is None or voice is None:
        raise StudioError("Illustration or narration is missing or out of date.")
    animation = None
    if project.settings.animate_scene(entry.scene):
        animation = ready_job(store, project, request_for(store, project, "video", entry.id))
        if animation is None:
            raise StudioError("Animation is missing or out of date.")
    return entry, image, voice, animation


def restorable_attempt(store: Store, project: Project, key: str) -> Job | None:
    current = project.jobs.get(key)
    if current is None or current.state in {"queued", "in_progress", "submitting"}:
        return None
    if current.state == "download" and not current.error:
        return None
    stage, _, scene_id = key.partition(":")
    try:
        request = request_for(store, project, stage, scene_id or None)
    except StudioError:
        return None
    return next(
        (
            job
            for job in reversed(project.job_history)
            if job.state == "ready"
            and job.job_id
            and job.request.signature == request.signature
            and store.asset(project.id, job).is_file()
        ),
        None,
    )


def render_signature(project: Project, inputs) -> str:
    return digest(
        {
            "plan": project.storyboard.model_dump(mode="json"),
            "settings": project.settings.model_dump(mode="json"),
            "music": project.music_id,
            "assets": [[job.attempt if job else None for job in assets] for _, *assets in inputs],
        }
    )


class Pipeline:
    def __init__(self, store: Store, provider: Higgsfield):
        self.store = store
        self.provider = provider

    @staticmethod
    def _version(project: Project) -> str:
        return digest(
            {
                "settings": project.settings.model_dump(mode="json"),
                "plan": project.storyboard.model_dump(mode="json") if project.storyboard else None,
                "ids": project.scene_ids,
            }
        )

    @staticmethod
    def _check_scope(project: Project, context: str) -> None:
        if any(job.scope != context for job in project.jobs.values()):
            raise StudioError(
                "Select the Higgsfield workspace that owns this project's existing jobs."
            )

    @staticmethod
    def _prior_attempts(project: Project, requests: list[Request]) -> dict[str, str | None]:
        return {
            request.key: project.jobs[request.key].attempt if request.key in project.jobs else None
            for request in requests
        }

    def _requests(self, project: Project, stage, scene_ids: list[str], replace: bool):
        scene_ids = list(dict.fromkeys(scene_ids))
        requests = []
        for scene_id in [None] if stage == "reference" else scene_ids:
            request = request_for(self.store, project, stage, scene_id)
            existing = project.jobs.get(request.key)
            if existing:
                if existing.state == "submitting":
                    raise StudioError(
                        "Resolve the uncertain submission before requesting another generation."
                    )
                replace_broken_download = (
                    replace and existing.state == "download" and bool(existing.error)
                )
                if existing.state in ACTIVE and not replace_broken_download:
                    if replace or existing.request.signature != request.signature:
                        raise StudioError(
                            "Refresh the existing job before replacing or updating it."
                        )
                    continue
                if existing.state == "ready" and existing.request.signature == request.signature:
                    if not self.store.asset(project.id, existing).is_file():
                        if not replace:
                            raise StudioError(
                                "A saved asset is missing. Refresh its existing provider job."
                            )
                    elif not replace:
                        continue
            requests.append(request)
        if not requests:
            raise StudioError("There are no new jobs to estimate for this selection.")
        return requests

    def quote(
        self, project_id: str, stage, scene_ids: list[str], replace=False, progress=lambda _: None
    ):
        project = self.store.load(project_id)
        requests = self._requests(project, stage, scene_ids, replace)
        scope = self.provider.context()
        self._check_scope(project, scope)
        started = now()
        lines = []
        for index, request in enumerate(requests, start=1):
            progress(f"Checking credit estimate {index}/{len(requests)}")
            try:
                lines.append(QuoteLine(request=request, credits=self.provider.estimate(request)))
            except CostUnavailable as exc:
                lines.append(QuoteLine(request=request, warning=str(exc)))
            except ProviderError as exc:
                raise StudioError(f"Estimate failed for {request.key}. {exc}") from exc
        if self.provider.workspace_scope() != scope:
            raise StudioError(
                "The Higgsfield workspace changed while checking costs. Get a new quote."
            )
        return Quote(
            scope=scope,
            created=started,
            stage=stage,
            keys=scene_ids,
            replace=replace,
            project_version=self._version(project),
            prior_attempts=self._prior_attempts(project, requests),
            lines=lines,
        )

    def submit(
        self,
        project_id: str,
        quote: Quote,
        *,
        approved: bool,
        accept_unknown=False,
        progress=lambda _: None,
    ):
        if not approved or (
            any(line.credits is None for line in quote.lines) and not accept_unknown
        ):
            raise StudioError("Approve the quoted jobs and any unknown costs before submitting.")
        try:
            with self.store.lock(project_id):
                if now() - quote.created > QUOTE_LIFETIME:
                    raise StudioError("This estimate expired. Get a new quote before submitting.")
                project = self.store.load(project_id)
                if quote.id in project.used_quotes:
                    raise StudioError("This approval has already been used. Get a fresh estimate.")
                if quote.project_version != self._version(project):
                    raise StudioError("The storyboard or settings changed. Get a new quote.")
                requests = self._requests(project, quote.stage, quote.keys, quote.replace)
                if requests != [
                    line.request for line in quote.lines
                ] or quote.prior_attempts != self._prior_attempts(project, requests):
                    raise StudioError("The production state changed. Get a new quote.")
                scope = self.provider.context()
                self._check_scope(project, scope)
                if scope != quote.scope:
                    raise StudioError("The active Higgsfield workspace changed. Get a new quote.")
                self._verify_prices(quote, progress)
                project.used_quotes.append(quote.id)
                self.store.save(project)
                for index, line in enumerate(quote.lines, start=1):
                    if now() - quote.created > QUOTE_LIFETIME:
                        raise StudioError(
                            "The quote expired during this batch. Requote remaining jobs."
                        )
                    if self.provider.workspace_scope() != scope:
                        raise StudioError(
                            "The Higgsfield workspace changed. Remaining jobs were not submitted."
                        )
                    progress(f"Submitting approved job {index}/{len(quote.lines)}")
                    self._submit_line(project, scope, line)
        except Timeout as exc:
            raise StudioError("Another operation is using this project.") from exc

    def _verify_prices(self, quote: Quote, progress) -> None:
        priced = [line for line in quote.lines if line.credits is not None]
        for index, line in enumerate(priced, start=1):
            progress(f"Rechecking approved price {index}/{len(priced)}")
            try:
                current = self.provider.estimate(line.request)
            except ProviderError as exc:
                raise StudioError(
                    f"Could not recheck an approved price. Get a new quote. {exc}"
                ) from exc
            if current > line.credits and not math.isclose(current, line.credits, abs_tol=1e-7):
                raise StudioError(
                    f"Higgsfield's estimate increased from {line.credits:g} to {current:g} credits. "
                    "Get a new quote and approve the updated price."
                )
        if now() - quote.created > QUOTE_LIFETIME:
            raise StudioError("The estimate expired during the price check. Get a new quote.")

    def _submit_line(self, project: Project, scope: str, line: QuoteLine) -> None:
        request = line.request
        if old := project.jobs.get(request.key):
            project.job_history.append(old)
        job = Job(request=request, scope=scope, estimate=line.credits)
        project.jobs[request.key] = job
        self.store.save(project)
        try:
            job.job_id = self.provider.submit(request)
            job.state = "queued"
        except ProviderError as exc:
            job.error = str(exc)
            self.store.save(project)
            raise StudioError(
                f"Submission status is uncertain for {request.key}. Check Higgsfield's job history "
                f"before retrying. {exc}"
            ) from exc
        self.store.save(project)

    def refresh(self, project_id: str, *, progress=lambda _: None) -> int:
        try:
            with self.store.lock(project_id):
                project = self.store.load(project_id)
                # Installation is atomic after validation. A crash after that rename needs
                # only a local JSON update, even if the user's remote session expired.
                recovered = [
                    job
                    for job in project.jobs.values()
                    if job.state == "download"
                    and job.job_id
                    and self.store.asset(project_id, job).is_file()
                ]
                for job in recovered:
                    job.state = "ready"
                    job.error = ""
                if recovered:
                    self.store.save(project)
                jobs = [
                    job
                    for job in project.jobs.values()
                    if job.job_id
                    and (
                        job.state in ACTIVE
                        or (
                            job.state == "ready" and not self.store.asset(project.id, job).is_file()
                        )
                    )
                ]
                if not jobs:
                    return 0
                self._check_scope(project, self.provider.context())
                for index, job in enumerate(jobs, start=1):
                    progress(f"Checking saved job {index}/{len(jobs)}")
                    try:
                        self._refresh_job(project, job)
                    except (StudioError, OSError) as exc:
                        job.error = str(exc)
                    self.store.save(project)
                return sum(job.state in {"queued", "in_progress"} and not job.error for job in jobs)
        except Timeout as exc:
            raise StudioError("Another operation is using this project.") from exc

    def monitor(self, project_id: str, *, progress=lambda _: None, timeout=900) -> None:
        deadline = time.monotonic() + timeout
        while self.refresh(project_id, progress=progress):
            if time.monotonic() >= deadline:
                progress("Provider jobs are still running. Resume monitoring later.")
                return
            progress("Waiting for Higgsfield")
            time.sleep(5)
        progress("Saved the latest job and asset status")

    def _refresh_job(self, project: Project, job: Job) -> None:
        result = self.provider.inspect(job.job_id)
        if result.get("job_type") and result["job_type"] != job.request.model:
            raise ProviderError("The provider returned a job for a different model.")
        status = result["status"].strip().casefold()
        job.provider_status = status
        job.error = ""
        if status in TERMINAL_FAILURE:
            job.state = "failed"
            reason = result.get("fail_reason")
            job.error = f"Higgsfield reported {status}." + (
                f" {safe_provider_detail(reason)[:400]}" if isinstance(reason, str) else ""
            )
            return
        if status != "completed":
            if status in {"queued", "pending", "created", "scheduled"}:
                job.state = "queued"
            elif status in {"in_progress", "processing", "running"}:
                job.state = "in_progress"
            else:
                job.error = f"Unrecognized provider status: {status[:100]}"
            return
        job.state = "download"
        self.store.save(project)
        url = result.get("result_url")
        if not isinstance(url, str) or not url.strip():
            raise ProviderError(
                "The completed job has no result URL. Refresh later or check Higgsfield Assets."
            )
        target = self.store.asset(project.id, job)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="incoming-", dir=target.parent) as folder:
            scratch = Path(folder)
            source = scratch / "result"
            self.provider.download(url, source)
            normalized = scratch / target.name
            ingest(source, normalized, job.request.stage)
            normalized.replace(target)
        job.state = "ready"

    def reconcile(self, project_id: str, key: str, job_id: str | None) -> None:
        def change(project: Project):
            job = project.jobs.get(key)
            if not job or job.state != "submitting":
                raise StudioError("This job no longer has an uncertain submission.")
            if job_id is None:
                job.state = "failed"
                job.error = "Cleared by the operator after checking Higgsfield history."
                return
            self._check_scope(project, self.provider.context())
            if any(
                item.job_id and item.job_id.lower() == job_id.lower()
                for item in [*project.jobs.values(), *project.job_history]
            ):
                raise StudioError("This Higgsfield job ID is already recorded in the project.")
            result = self.provider.inspect(job_id)
            params = result.get("params")
            expected_prompt = job.request.args[job.request.args.index("--prompt") + 1]
            if (
                result.get("job_type") != job.request.model
                or not isinstance(params, dict)
                or not isinstance(params.get("prompt"), str)
                or single_line(params["prompt"]) != single_line(expected_prompt)
            ):
                raise StudioError("The provider job does not match the saved model and prompt.")
            # Check provider-recorded aspect, duration, voice and any other supplied scalar params.
            for flag, value in zip(job.request.args[::2], job.request.args[1::2], strict=True):
                name = flag.removeprefix("--")
                if name != "prompt" and name in params and str(params[name]) != value:
                    raise StudioError(f"The provider job has a different {name} parameter.")
            if isinstance(result.get("created_at"), str):
                try:
                    created = datetime.fromisoformat(result["created_at"])
                except ValueError:
                    created = None
                if created and created.tzinfo and created < job.started - timedelta(minutes=2):
                    raise StudioError("The provider job predates this submission attempt.")
            job.job_id = job_id
            job.state = "queued"
            job.error = ""

        self.store.edit(project_id, change)

    def restore(self, project_id: str, key: str) -> None:
        def change(project: Project):
            previous = restorable_attempt(self.store, project, key)
            if previous is None:
                raise StudioError(
                    "There is no compatible previous asset to restore for this request."
                )
            project.job_history.remove(previous)
            project.job_history.append(project.jobs[key])
            project.jobs[key] = previous

        self.store.edit(project_id, change)
