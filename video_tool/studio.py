"""Streamlit interface for planning, production, review and export."""

from __future__ import annotations

import json
import logging
import mimetypes
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

import streamlit as st
from filelock import Timeout
from pydantic import ValidationError

from .media import ffmpeg, normalize_audio, wav_seconds
from .models import (
    BEATS,
    CAMERAS,
    IMAGE_MODELS,
    MODES,
    STAGES,
    STYLES,
    VIDEO_MODELS,
    VOICE_ENGINES,
    Project,
    Quote,
    Scene,
    SceneEntry,
    Settings,
    Storyboard,
    new_id,
    now,
)
from .pipeline import (
    QUOTE_LIFETIME,
    Pipeline,
    ready_job,
    render_inputs,
    render_signature,
    request_for,
    restorable_attempt,
)
from .providers import CodexPlanner, Higgsfield, import_plan, storyboard_schema
from .render import EXPORT_FILES, preview_path, render_preview, render_project
from .storage import ROOT, Store, StudioError

LOGGER = logging.getLogger(__name__)
MIME = {"subtitles.srt": "application/x-subrip", "script.md": "text/markdown"}


@dataclass
class Task:
    id: str
    label: str
    progress: str
    future: Future | None = None


class Workers:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="production")
        self.tasks: dict[str, Task] = {}
        self.guard = Lock()

    def current(self, project_id: str) -> Task | None:
        with self.guard:
            return self.tasks.get(project_id)

    def start(self, project_id: str, label: str, operation, *args, **kwargs) -> None:
        with self.guard:
            previous = self.tasks.get(project_id)
            if previous and not previous.future.done():
                raise StudioError("A production task is already running for this project.")
            task = Task(str(uuid4()), label, label)

            def progress(message: str) -> None:
                task.progress = message

            task.future = self.pool.submit(operation, *args, progress=progress, **kwargs)
            self.tasks[project_id] = task


@st.cache_resource
def workers() -> Workers:
    return Workers()


def user_error(exc: Exception) -> None:
    if isinstance(exc, (StudioError, OSError)):
        st.error(str(exc))
    elif isinstance(exc, Timeout):
        st.error("This project is busy in another session.")
    elif isinstance(exc, ValidationError):
        st.error(
            " · ".join(
                f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in exc.errors()[:5]
            )
        )
    else:
        LOGGER.exception("Studio operation failed", exc_info=exc)
        st.error("The operation failed unexpectedly. Check the Streamlit terminal log.")


def apply_change(store: Store, project: Project, change) -> None:
    try:
        store.edit(project.id, change, expected=project.updated)
    except (StudioError, OSError, ValidationError, Timeout) as exc:
        user_error(exc)
    else:
        st.rerun()


def start(project: Project, label: str, operation, *args, **kwargs) -> None:
    try:
        workers().start(project.id, label, operation, *args, **kwargs)
    except StudioError as exc:
        user_error(exc)
    else:
        st.rerun()


def report_task(project_id: str) -> bool:
    task = workers().current(project_id)
    if not task:
        return False
    if not task.future.done():
        st.info(task.progress, icon="⏳")
        return True
    try:
        result = task.future.result()
    except Exception as exc:  # noqa: BLE001 -- workers must report failures to the UI
        user_error(exc)
    else:
        if isinstance(result, Quote):
            seen = f"seen-quote-{project_id}"
            if st.session_state.get(seen) != result.id:
                st.session_state[seen] = result.id
                st.session_state[f"quote-{project_id}"] = result
        st.caption(f"{task.label} · {task.progress if task.progress != task.label else 'Complete'}")
    return False


def launch() -> None:
    store = Store()
    projects, unreadable = store.list()
    st.sidebar.title("Video Studio")
    st.sidebar.caption("AI Video Automation Tool")
    project_ids = [project.id for project in projects]
    names = {project.id: project.name for project in projects}
    if unreadable:
        st.sidebar.warning(f"{len(unreadable)} project file(s) could not be read.")
    if not projects:
        st.title("AI Video Automation Tool")
        st.write("Turn a concept into a narrated stick-figure video for YouTube.")
        new_project(store)
        return

    if st.sidebar.button("New project", icon="➕", width="stretch"):
        st.session_state["new-project"] = not st.session_state.get("new-project", False)
    if st.session_state.get("new-project"):
        st.title("New video project")
        new_project(store)
        if st.button("Back to studio"):
            st.session_state["new-project"] = False
            st.rerun()
        return

    preferred = st.session_state.pop("open-project", None)
    if preferred in project_ids:
        st.session_state["active-project"] = preferred
        st.session_state["workspace-page"] = "Setup"
    project_id = st.sidebar.selectbox(
        "Project", project_ids, format_func=names.__getitem__, key="active-project"
    )
    page = st.sidebar.radio(
        "Workspace", ("Setup", "Storyboard", "Production", "Export"), key="workspace-page"
    )
    with st.sidebar.expander("Project files"):
        st.caption(str(store.folder(project_id)))
    workspace(store, project_id, page)


def new_project(store: Store) -> None:
    with st.form("new-project-form", border=True):
        name = st.text_input(
            "Project name", placeholder="The cost of switching tasks", max_chars=100
        )
        concept = st.text_area(
            "Video concept",
            max_chars=5000,
            height=135,
            placeholder="Explain why switching between tasks feels productive…",
        )
        duration, layout, mode = st.columns(3)
        seconds = duration.slider("Target duration (seconds)", 15, 300, 45, step=5)
        aspect = layout.radio("Frame", ("16:9", "9:16"), horizontal=True)
        production_mode = mode.selectbox(
            "Production mode", MODES, index=1, format_func=MODES.__getitem__
        )
        style = st.selectbox("Art direction", (*STYLES, "Custom"))
        custom = st.text_area(
            "Custom art direction",
            max_chars=1500,
            placeholder="Optional. Used when you select Custom.",
        )
        submitted = st.form_submit_button("Create project", type="primary")
    if submitted:
        try:
            settings = Settings(
                seconds=seconds,
                aspect=aspect,
                mode=production_mode,
                style=style,
                custom_style=custom,
            )
            project = Project(name=name, concept=concept, settings=settings)
            store.save(project)
        except (StudioError, OSError, ValidationError) as exc:
            user_error(exc)
        else:
            st.session_state["open-project"] = project.id
            st.session_state["new-project"] = False
            st.rerun()


@st.fragment(run_every=3)
def workspace(store: Store, project_id: str, page: str) -> None:
    try:
        project = store.load(project_id)
    except (StudioError, OSError, ValidationError) as exc:
        user_error(exc)
        return
    st.title(project.name)
    st.caption(
        f"{MODES[project.settings.mode]}  ·  {project.settings.aspect}  ·  "
        f"{project.settings.seconds}s target  ·  {project.settings.style}"
    )
    busy = report_task(project_id)
    {"Setup": setup, "Storyboard": storyboard, "Production": production, "Export": export_page}[
        page
    ](store, project, busy)


def choice(container, label, options, current, **kwargs):
    return container.selectbox(label, list(options), index=list(options).index(current), **kwargs)


def setup(store: Store, project: Project, busy: bool) -> None:
    st.header("Setup")
    settings = project.settings
    with st.form(f"setup-{project.id}", border=True):
        concept = st.text_area("Video concept", project.concept, max_chars=5000, height=125)
        left, middle, right = st.columns(3)
        seconds = left.number_input("Target duration (seconds)", 15, 300, settings.seconds)
        aspect = choice(middle, "Frame", ("16:9", "9:16"), settings.aspect)
        mode = choice(right, "Production mode", MODES, settings.mode, format_func=MODES.__getitem__)
        style = choice(st, "Art direction", (*STYLES, "Custom"), settings.style)
        custom_style = st.text_area(
            "Custom style notes",
            settings.custom_style,
            max_chars=1500,
            help="Used with the Custom art direction.",
        )
        left, middle, right = st.columns(3)
        image_model = choice(
            left,
            "Image model",
            IMAGE_MODELS,
            settings.image_model,
            format_func=IMAGE_MODELS.__getitem__,
        )
        image_resolution = choice(
            middle, "Image resolution", ("1k", "2k", "4k"), settings.image_resolution
        )
        video_model = choice(
            right,
            "Animation model",
            VIDEO_MODELS,
            settings.video_model,
            format_func=VIDEO_MODELS.__getitem__,
        )
        left, middle, right = st.columns(3)
        voice_engine = choice(
            left,
            "Speech engine",
            VOICE_ENGINES,
            settings.voice_engine,
            format_func=VOICE_ENGINES.__getitem__,
        )
        voice_type = choice(middle, "Voice type", ("preset", "element"), settings.voice_type)
        voice_id = right.text_input(
            "Higgsfield voice ID",
            settings.voice_id,
            max_chars=200,
            help="Use an ID and type from the signed-in voice catalog.",
        )
        left, middle, right = st.columns(3)
        resolution = choice(left, "Export resolution", ("1080p", "720p"), settings.resolution)
        transition = choice(
            middle,
            "Scene transition",
            ("cut", "dip"),
            settings.transition,
            format_func={"cut": "Clean cut", "dip": "Short color dip"}.__getitem__,
        )
        burn = right.checkbox("Burn captions into video", settings.burn_captions)
        level = st.slider("Background music level (%)", 0, 35, settings.music_level)
        save = st.form_submit_button("Save setup", type="primary", disabled=busy)
    if save:
        payload = {
            "seconds": seconds,
            "aspect": aspect,
            "mode": mode,
            "style": style,
            "custom_style": custom_style,
            "image_model": image_model,
            "image_resolution": image_resolution,
            "video_model": video_model,
            "voice_engine": voice_engine,
            "voice_type": voice_type,
            "voice_id": voice_id.strip(),
            "resolution": resolution,
            "transition": transition,
            "burn_captions": burn,
            "music_level": level,
        }

        def change(item: Project):
            validated = Project.model_validate(
                {**item.model_dump(), "concept": concept, "settings": payload}
            )
            item.concept = validated.concept
            item.settings = validated.settings

        apply_change(store, project, change)

    with st.expander("Connections and voice catalog"):
        st.write(
            "Sign in using `higgsfield auth login`, then select a workspace with "
            "`higgsfield workspace set <workspace_id>`. Codex planning uses `codex login`."
        )
        diagnostics, voices = st.columns(2)
        if diagnostics.button("Check dependencies and authentication"):
            results = {}
            for label, check in [
                ("FFmpeg", lambda: ffmpeg("-version", timeout=15).splitlines()[0]),
                ("Higgsfield CLI", Higgsfield().version),
                ("Higgsfield account", Higgsfield().account),
                ("Higgsfield workspace", Higgsfield().workspace),
                ("Codex authentication", CodexPlanner().auth),
            ]:
                try:
                    results[label] = check()
                except StudioError as exc:
                    results[label] = str(exc)
            st.session_state["diagnostics"] = results
        if voices.button("Load Higgsfield voices"):
            try:
                st.session_state["voice-catalog"] = Higgsfield().voices()
            except StudioError as exc:
                user_error(exc)
        if "diagnostics" in st.session_state:
            for label, result in st.session_state["diagnostics"].items():
                st.text(f"{label}\n{result}")
        if "voice-catalog" in st.session_state:
            st.caption(
                "Copy a voice's ID and choose the corresponding type and compatible speech engine."
            )
            st.json(st.session_state["voice-catalog"], expanded=1)

    with st.expander("Background music"):
        music = store.music(project)
        if music and music.is_file():
            st.audio(str(music))
            if st.button("Remove music from project", disabled=busy):
                apply_change(store, project, lambda item: setattr(item, "music_id", None))
        uploaded = st.file_uploader(
            "Upload a music track",
            type=("wav", "mp3", "m4a", "aac", "ogg", "flac"),
            key=f"music-{project.id}",
        )
        permitted = st.checkbox(
            "I have permission to use this track in the published video.",
            key=f"music-rights-{project.id}",
        )
        if st.button("Save music track", disabled=busy or not (uploaded and permitted)):
            start(project, "Importing music", import_music, store, project, uploaded.getvalue())


def import_music(store: Store, project: Project, content: bytes, *, progress) -> None:
    music_id = new_id()
    assets = store.folder(project.id) / "assets"
    assets.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="music-", dir=assets) as scratch:
        source = Path(scratch) / "source"
        source.write_bytes(content)
        output = Path(scratch) / "normalized.wav"
        progress("Checking and normalizing the uploaded track")
        normalize_audio(source, output, music=True)

        def change(item: Project):
            output.replace(assets / f"{music_id}-music.wav")
            item.music_id = music_id

        store.edit(project.id, change, expected=project.updated)


def run_planner(store: Store, project: Project, model: str, *, progress) -> None:
    planner = CodexPlanner()
    planner.auth()
    progress("Writing the script and storyboard with Codex")
    plan = planner.create(project, model)
    store.edit(project.id, lambda item: item.replace_plan(plan), expected=project.updated)


def storyboard(store: Store, project: Project, busy: bool) -> None:
    st.header("Storyboard")
    plan = project.storyboard
    with st.expander("Generate or import a storyboard", expanded=plan is None):
        codex_tab, import_tab = st.tabs(("Codex planner", "Import JSON"))
        with codex_tab:
            model = st.text_input(
                "Codex model (optional)",
                max_chars=150,
                key=f"model-{project.id}",
                help="Leave blank to use the Codex CLI default.",
            )
            consent = st.checkbox(
                "Generate a plan using my Codex account and usage allowance.",
                key=f"plan-consent-{project.id}",
            )
            if st.button(
                "Write script and storyboard", type="primary", disabled=busy or not consent
            ):
                start(project, "Generating storyboard", run_planner, store, project, model)
        with import_tab:
            sample, schema = st.columns(2)
            sample.download_button(
                "Download example JSON",
                (ROOT / "examples" / "storyboard.json").read_bytes(),
                "storyboard-example.json",
                "application/json",
                on_click="ignore",
            )
            schema.download_button(
                "Download planner schema",
                json.dumps(storyboard_schema(), indent=2),
                "storyboard-schema.json",
                "application/json",
                on_click="ignore",
            )
            uploaded = st.file_uploader(
                "Upload storyboard JSON", type="json", key=f"plan-upload-{project.id}"
            )
            pasted = st.text_area("Or paste storyboard JSON", key=f"json-{project.id}")
            if st.button("Import storyboard", disabled=busy or not (uploaded or pasted.strip())):
                try:
                    imported = import_plan(uploaded.getvalue() if uploaded else pasted.encode())
                except StudioError as exc:
                    user_error(exc)
                else:
                    apply_change(store, project, lambda item: item.replace_plan(imported))

    if not plan:
        return
    count, runtime, words = st.columns(3)
    count.metric("Scenes", len(plan.scenes))
    runtime.metric("Storyboard duration", f"{sum(scene.seconds for scene in plan.scenes):.0f}s")
    words.metric("Narration words", sum(len(scene.narration.split()) for scene in plan.scenes))
    fast = [
        str(index)
        for index, scene in enumerate(plan.scenes, 1)
        if len(scene.narration.split()) > max(7, 2.9 * scene.seconds)
    ]
    if fast:
        st.caption(f"Scenes {', '.join(fast)} may need more time for the narration to breathe.")
    with st.expander("Character, art direction and publishing copy"):
        with st.form(f"art-direction-{project.id}"):
            character = st.text_area("Character description", plan.character, max_chars=1800)
            style_notes = st.text_area("Storyboard style notes", plan.style_notes, max_chars=1800)
            title = st.text_input("Suggested title", plan.title, max_chars=100)
            description = st.text_area("Suggested description", plan.description, max_chars=5000)
            thumbnail_text = st.text_input("Thumbnail headline", plan.thumbnail_text, max_chars=45)
            save = st.form_submit_button("Save character and publishing copy", disabled=busy)
        if save:

            def change(item: Project):
                item.storyboard = Storyboard.model_validate(
                    {
                        **item.storyboard.model_dump(),
                        "title": title,
                        "description": description,
                        "thumbnail_text": thumbnail_text,
                        "character": character,
                        "style_notes": style_notes,
                    }
                )

            apply_change(store, project, change)
    entries = project.scenes()
    labels = scene_labels(project)
    selected = st.selectbox(
        "Scene to review",
        list(labels),
        format_func=labels.__getitem__,
        key=f"scene-editor-{project.id}",
    )
    index = next(i for i, entry in enumerate(entries) if entry.id == selected)
    entry = entries[index]
    scene_editor(store, project, entry, index, busy)
    st.download_button(
        "Download storyboard JSON",
        plan.model_dump_json(indent=2),
        "storyboard.json",
        "application/json",
        on_click="ignore",
    )


def scene_labels(project: Project) -> dict[str, str]:
    return {
        entry.id: f"{index + 1:02d}  ·  {entry.scene.beat.title()}  ·  {entry.scene.narration[:62]}"
        for index, entry in enumerate(project.scenes())
    }


def scene_editor(store: Store, project: Project, entry: SceneEntry, index: int, busy: bool) -> None:
    scene = entry.scene
    entries = project.scenes()
    with st.form(f"scene-form-{entry.id}", border=True):
        beat_column, seconds_column, camera_column = st.columns(3)
        beat = choice(beat_column, "Narrative beat", BEATS, scene.beat, format_func=str.title)
        seconds = seconds_column.number_input(
            "Planned scene length (seconds)", 2.0, 120.0, float(scene.seconds), step=0.5
        )
        camera = choice(
            camera_column, "Local camera motion", CAMERAS, scene.camera, format_func=str.title
        )
        narration = st.text_area("Narration", scene.narration, max_chars=5000, height=105)
        illustration = st.text_area("Illustration prompt", scene.illustration, max_chars=2200)
        animation = st.text_area("Animation prompt", scene.animation, max_chars=1800)
        animate = st.checkbox("Generate animation in Hybrid mode", scene.animate)
        save = st.form_submit_button("Save scene", type="primary", disabled=busy)
    if save:

        def change(item: Project):
            updated = item.scenes()
            updated[index] = SceneEntry(
                id=entry.id,
                scene=Scene(
                    beat=beat,
                    narration=narration,
                    illustration=illustration,
                    animation=animation,
                    camera=camera,
                    animate=animate,
                    seconds=seconds,
                ),
            )
            item.set_scenes(updated)

        apply_change(store, project, change)
    up, down, copy, remove = st.columns(4)
    if up.button("Move earlier", disabled=busy or index == 0, width="stretch"):
        entries[index - 1], entries[index] = entries[index], entries[index - 1]
        apply_change(store, project, lambda item: item.set_scenes(entries))
    if down.button("Move later", disabled=busy or index == len(entries) - 1, width="stretch"):
        entries[index + 1], entries[index] = entries[index], entries[index + 1]
        apply_change(store, project, lambda item: item.set_scenes(entries))
    if copy.button("Duplicate scene", disabled=busy or len(entries) >= 60, width="stretch"):
        entries.insert(index + 1, SceneEntry(scene=scene))
        apply_change(store, project, lambda item: item.set_scenes(entries))
    if remove.button("Remove scene", disabled=busy or len(entries) == 1, width="stretch"):
        entries.pop(index)
        apply_change(store, project, lambda item: item.set_scenes(entries))


def current_asset(store: Store, project: Project, stage: str, scene_id: str | None = None):
    try:
        request = request_for(store, project, stage, scene_id)
        return ready_job(store, project, request)
    except StudioError:
        return None


def submit_and_monitor(
    pipeline: Pipeline, project_id: str, quote: Quote, unknown: bool, *, progress
):
    pipeline.submit(project_id, quote, approved=True, accept_unknown=unknown, progress=progress)
    pipeline.monitor(project_id, progress=progress)


def production(store: Store, project: Project, busy: bool) -> None:
    st.header("Production")
    if not project.storyboard:
        st.info("Create or import a storyboard in the Storyboard workspace.")
        return
    pipeline = Pipeline(store, Higgsfield())
    entries = project.scenes()
    labels = scene_labels(project)
    stage = st.radio(
        "Generation stage",
        list(STAGES),
        horizontal=True,
        format_func=STAGES.__getitem__,
        key=f"production-stage-{project.id}",
    )
    hint = {
        "reference": "Review this model sheet before generating the storyboard illustrations.",
        "image": "Every shot uses the current character reference. Select only the scenes you want to make.",
        "voice": "Voice clips are generated per scene. Their actual lengths determine the edit timing.",
        "video": "Generate motion from scene illustrations after narration is ready.",
    }
    st.caption(hint[stage])
    all_ids = (
        []
        if stage == "reference"
        else [
            entry.id
            for entry in entries
            if stage != "video" or project.settings.animate_scene(entry.scene)
        ]
    )
    replace = st.checkbox(
        "Regenerate completed assets in this selection",
        key=f"replace-{project.id}-{stage}",
        disabled=busy,
    )
    blocked = {}
    available = []
    for scene_id in [None] if stage == "reference" else all_ids:
        try:
            request_for(store, project, stage, scene_id)
        except StudioError as exc:
            blocked[labels.get(scene_id, "Character reference")] = str(exc)
        else:
            available.append(scene_id)
    if blocked:
        reasons = list(dict.fromkeys(blocked.values()))
        if len(reasons) == 1 and not available:
            st.info(reasons[0])
        else:
            with st.expander(f"{len(blocked)} item(s) waiting on prerequisites"):
                for label, reason in blocked.items():
                    st.caption(f"{label} · {reason}")
    if stage == "video" and not all_ids:
        st.info("The current mode and storyboard use local camera motion for every scene.")
    if stage == "reference":
        selected = []
    else:
        selected = st.multiselect(
            "Scenes to quote",
            available,
            default=[] if replace else available,
            format_func=labels.__getitem__,
            key=f"stage-scenes-{project.id}-{stage}-{replace}",
        )
    left, right = st.columns(2)
    if left.button(
        "Get credit estimate",
        type="primary",
        disabled=busy or (not available if stage == "reference" else not selected),
    ):
        st.session_state.pop(f"quote-{project.id}", None)
        start(
            project,
            "Estimating Higgsfield credits",
            pipeline.quote,
            project.id,
            stage,
            selected,
            replace,
        )
    if right.button("Refresh saved jobs", disabled=busy or not project.jobs):
        start(project, "Refreshing saved jobs", pipeline.monitor, project.id)

    quote_key = f"quote-{project.id}"
    quote = st.session_state.get(quote_key)
    if quote and quote.stage == stage and quote.keys == selected and quote.replace == replace:
        show_quote(project, pipeline, quote, busy)

    preview_assets(store, project, labels, busy)
    show_job_log(project, pipeline, busy)


def show_quote(project: Project, pipeline: Pipeline, quote: Quote, busy: bool) -> None:
    labels = scene_labels(project)
    with st.container(border=True):
        st.subheader("Credit approval")
        for line in quote.lines:
            request = line.request
            label = labels.get(request.key.partition(":")[2], "Character reference")
            cost = (
                f"{line.credits:g} credits" if line.credits is not None else "Estimate unavailable"
            )
            args = dict(zip(request.args[::2], request.args[1::2], strict=True))
            options = [args[flag] for flag in ("--aspect_ratio", "--resolution") if flag in args]
            if "--duration" in args:
                options.append(f"{args['--duration']}s")
            if "--variant" in args:
                options.append(args["--variant"])
            st.text("   ·   ".join([label, request.model, *options, cost]))
            if line.warning:
                st.caption(line.warning)
        unknown = sum(line.credits is None for line in quote.lines)
        known_sum = sum(line.credits for line in quote.lines if line.credits is not None)
        st.write(
            f"**{known_sum:g} estimated credits** across {len(quote.lines) - unknown} "
            f"priced jobs. {unknown} unpriced."
        )
        if now() - quote.created > QUOTE_LIFETIME:
            st.warning("This estimate expired. Get a fresh quote to continue.")
            return
        approved = st.checkbox(
            "Approve these jobs to spend credits in my Higgsfield workspace.",
            key=f"approve-{quote.id}",
            disabled=busy,
        )
        accept_unknown = not unknown or st.checkbox(
            "Approve the unpriced jobs even though their credit costs are unknown.",
            key=f"unknown-{quote.id}",
            disabled=busy,
        )
        if st.button(
            "Submit approved jobs",
            type="primary",
            disabled=busy or not (approved and accept_unknown),
            key=f"submit-{quote.id}",
        ):
            st.session_state.pop(f"quote-{project.id}", None)
            start(
                project,
                "Processing Higgsfield jobs",
                submit_and_monitor,
                pipeline,
                project.id,
                quote,
                bool(unknown and accept_unknown),
            )


def preview_assets(store: Store, project: Project, labels: dict[str, str], busy: bool) -> None:
    st.subheader("Asset review")
    reference = current_asset(store, project, "reference")
    ready_counts = {stage: 0 for stage in ("image", "voice", "video")}
    animated = 0
    for entry in project.scenes():
        for stage in ("image", "voice"):
            ready_counts[stage] += current_asset(store, project, stage, entry.id) is not None
        if project.settings.animate_scene(entry.scene):
            animated += 1
            ready_counts["video"] += current_asset(store, project, "video", entry.id) is not None
    a, b, c, d = st.columns(4)
    a.metric("Character reference", "Ready" if reference else "Pending")
    b.metric("Illustrations", f"{ready_counts['image']}/{len(labels)}")
    c.metric("Narration", f"{ready_counts['voice']}/{len(labels)}")
    d.metric("Animation", f"{ready_counts['video']}/{animated}" if animated else "Local motion")
    if reference:
        with st.expander("Preview character reference"):
            st.image(str(store.asset(project.id, reference)), width=420)
    selected = st.selectbox(
        "Preview a scene", list(labels), format_func=labels.__getitem__, key=f"preview-{project.id}"
    )
    entry = next(entry for entry in project.scenes() if entry.id == selected)
    picture, narration = st.columns([3, 2])
    image = current_asset(store, project, "image", selected)
    video = current_asset(store, project, "video", selected)
    voice = current_asset(store, project, "voice", selected)
    preview = None
    if image and voice and (video or not project.settings.animate_scene(entry.scene)):
        preview = preview_path(store, project, (entry, image, voice, video))
    with picture:
        if preview and preview.is_file():
            st.video(str(preview))
        elif video:
            st.video(str(store.asset(project.id, video)))
            if image:
                with st.expander("Source illustration"):
                    st.image(str(store.asset(project.id, image)), width=500)
        elif image:
            st.image(str(store.asset(project.id, image)), width=500)
        else:
            st.caption("The current scene illustration is pending.")
    with narration:
        st.write(entry.scene.narration)
        if voice:
            track = store.asset(project.id, voice)
            try:
                st.caption(f"{wav_seconds(track):.1f}s narration")
                st.audio(str(track), format="audio/wav")
            except StudioError as exc:
                user_error(exc)
        else:
            st.caption("The current scene narration is pending.")
        if preview and not preview.is_file() and st.button("Render scene preview", disabled=busy):
            start(project, "Rendering scene preview", render_preview, store, project.id, selected)


def show_job_log(project: Project, pipeline: Pipeline, busy: bool) -> None:
    if not project.jobs:
        return
    problems = any(job.error or job.state == "submitting" for job in project.jobs.values())
    with st.expander("Generation log and recovery", expanded=problems):
        rows = [
            {
                "Asset": key,
                "Model": job.request.model,
                "State": job.state,
                "Job ID": job.job_id or "Awaiting confirmation",
                "Credits quoted": job.estimate,
                "Detail": job.error or job.provider_status,
            }
            for key, job in project.jobs.items()
        ]
        st.dataframe(rows, hide_index=True, width="stretch")
        if project.job_history:
            st.caption(
                f"{len(project.job_history)} previous attempt(s) are preserved in project.json."
            )
        labels = scene_labels(project)
        restorable = {
            key: f"{STAGES[job.request.stage]} · {labels.get(key.partition(':')[2], 'Character reference')}"
            for key, job in project.jobs.items()
            if restorable_attempt(pipeline.store, project, key)
        }
        if restorable:
            picked = st.selectbox(
                "Asset with a compatible previous version",
                list(restorable),
                format_func=restorable.__getitem__,
                key=f"restore-{project.id}",
            )
            if st.button("Restore previous asset", disabled=busy):
                try:
                    pipeline.restore(project.id, picked)
                except (StudioError, OSError, ValidationError) as exc:
                    user_error(exc)
                else:
                    st.rerun()
        for key, job in project.jobs.items():
            if job.state != "submitting":
                continue
            st.warning(
                f"Check the Higgsfield generation history for {key} before submitting again."
            )
            with st.form(f"recover-{job.attempt}"):
                job_id = st.text_input("Matching Higgsfield job UUID")
                checked = st.checkbox(
                    "I checked provider history and confirmed no matching job was created."
                )
                adopt, clear = st.columns(2)
                recover = adopt.form_submit_button("Resume matching job", disabled=busy)
                discard = clear.form_submit_button("Clear uncertain attempt", disabled=busy)
            if recover or discard:
                try:
                    if discard and not checked:
                        raise StudioError("Confirm that you checked the provider history first.")
                    pipeline.reconcile(project.id, key, job_id.strip() if recover else None)
                except (StudioError, OSError, ValidationError) as exc:
                    user_error(exc)
                else:
                    st.rerun()


def export_page(store: Store, project: Project, busy: bool) -> None:
    st.header("Export")
    try:
        inputs = render_inputs(store, project)
        signature = render_signature(project, inputs)
        eligible = True
    except StudioError as exc:
        signature = None
        eligible = False
        st.info(str(exc))
    if st.button("Render YouTube package", type="primary", disabled=busy or not eligible):
        start(project, "Rendering YouTube package", render_project, store, project.id)
    if not project.export:
        return
    folder = store.export(project)
    if project.export.signature != signature:
        st.warning("This export reflects an earlier revision of the project.")
    st.caption(f"{project.export.seconds:.1f}s rendered  ·  {folder}")
    if (folder / "video.mp4").is_file():
        captions = folder / "subtitles.srt"
        st.video(str(folder / "video.mp4"), subtitles=str(captions) if captions.is_file() else None)
    package = folder / "youtube-package.zip"
    if package.is_file():
        st.download_button(
            "Download YouTube package",
            package.read_bytes,
            package.name,
            "application/zip",
            type="primary",
            on_click="ignore",
        )
    with st.expander("Individual export files"):
        for filename, label in EXPORT_FILES.items():
            path = folder / filename
            if path.is_file():
                mime = MIME.get(filename, mimetypes.guess_type(filename)[0])
                st.download_button(label, path.read_bytes, filename, mime, on_click="ignore")
