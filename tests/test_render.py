import json
import math
from pathlib import Path
from zipfile import ZipFile

import av
import pytest
from conftest import write_tone
from PIL import Image
from test_pipeline import produce

from video_tool import providers
from video_tool.media import FPS, LEAD, TAIL, normalize_audio
from video_tool.models import Request
from video_tool.pipeline import Pipeline, render_inputs
from video_tool.providers import CodexPlanner, Higgsfield
from video_tool.render import EXPORT_FILES, preview_path, render_preview, render_project


@pytest.mark.parametrize(
    ("aspect", "mode", "burn", "video_model"),
    [
        ("16:9", "illustrated", False, "kling3_0"),
        ("9:16", "hybrid", True, "veo3_1"),
        ("16:9", "animated", False, "kling3_0"),
    ],
)
def test_ffmpeg_render_smoke(studio, tmp_path, monkeypatch, aspect, mode, burn, video_model):
    store, project, provider = studio

    def updates(item):
        item.settings.aspect = aspect
        item.settings.mode = mode
        item.settings.video_model = video_model
        item.settings.burn_captions = burn
        item.settings.transition = "dip" if burn else "cut"
        if burn:
            source = tmp_path / "licensed-test-tone.wav"
            write_tone(source, 0.4, 245)
            item.music_id = "1" * 32
            target = store.music(item)
            target.parent.mkdir(exist_ok=True)
            normalize_audio(source, target, music=True)

    store.edit(project.id, updates)
    client = provider
    if mode == "animated":
        # Run the production adapters. Mock just the CLI executables and remote asset bytes.
        planned = project.storyboard.model_dump_json()

        def mock_cli(args, **kwargs):
            if args[0] == "fixture-codex":
                assert project.concept in kwargs["stdin"]
                Path(args[args.index("--output-last-message") + 1]).write_text(
                    planned, encoding="utf-8"
                )
                return ""
            assert args[0] == "fixture-higgsfield"
            if args[1:3] == ["account", "status"]:
                return "Fixture account, 100 credits"
            if args[1:3] == ["workspace", "status"]:
                return "Fixture workspace"
            if args[1:3] == ["generate", "cost"]:
                return '{"credits": 2.5}'
            if args[1:3] == ["generate", "get"]:
                return json.dumps(provider.inspect(args[3]))
            assert args[1:3] == ["generate", "create"]
            stage = (
                "voice"
                if args[3] == "text2speech_v2"
                else (
                    "video"
                    if "--start-image" in args
                    else ("image" if "--image" in args else "reference")
                )
            )
            return json.dumps(
                [
                    provider.submit(
                        Request(
                            stage=stage,
                            key=f"fixture:{stage}",
                            model=args[3],
                            args=args[4:-2],
                        )
                    )
                ]
            )

        monkeypatch.setattr(providers, "command", mock_cli)
        monkeypatch.setattr(
            Higgsfield, "download", lambda self, url, path: provider.download(url, path)
        )
        plan = CodexPlanner("fixture-codex").create(store.load(project.id))
        store.edit(project.id, lambda item: item.replace_plan(plan))
        client = Higgsfield("fixture-higgsfield")

    pipeline = Pipeline(store, client)
    produce(pipeline, project, "reference")
    produce(pipeline, project, "image", project.scene_ids)
    produce(pipeline, project, "voice", project.scene_ids)
    current = store.load(project.id)
    for scene_id in project.scene_ids:
        assert (
            current.jobs[f"image:{scene_id}"].request.args[-1] == current.jobs["reference"].job_id
        )
    if mode != "illustrated":
        animated_ids = project.scene_ids if mode == "animated" else project.scene_ids[:1]
        produce(pipeline, project, "video", animated_ids)
        assert provider.requests[-1].model == video_model
        assert "--start-image" in provider.requests[-1].args
        last_args = provider.requests[-1].args
        assert last_args[last_args.index("--duration") + 1] == ("4" if mode == "hybrid" else "5")
        assert (
            last_args[last_args.index("--start-image") + 1]
            == current.jobs[f"image:{animated_ids[-1]}"].job_id
        )

    rendered = render_project(store, project.id)
    snapshot = store.load(project.id)
    folder = store.export(snapshot)
    assert rendered == render_project(store, project.id)
    assert len(list(folder.parent.iterdir())) == 1
    assert all((folder / item).stat().st_size > 0 for item in EXPORT_FILES)
    with ZipFile(folder / "youtube-package.zip") as package:
        assert set(package.namelist()) == set(EXPORT_FILES)
        assert package.testzip() is None
    with Image.open(folder / "thumbnail.jpg") as image:
        assert image.size == (1280, 720)

    with av.open(str(folder / "video.mp4")) as output:
        video = output.streams.video[0]
        audio = output.streams.audio[0]
        assert video.codec_context.name == "h264"
        assert audio.codec_context.name == "aac"
        assert (video.width, video.height) == snapshot.settings.frame_size
        assert output.streams.subtitles[0].codec_context.name == "mov_text"
        assert float(video.duration * video.time_base) == pytest.approx(rendered.seconds, abs=0.04)
        assert float(audio.duration * audio.time_base) == pytest.approx(rendered.seconds, abs=0.05)
        assert video.frames == round(rendered.seconds * 30)
        assert next(output.decode(video)).width == video.width

    captions = (folder / "subtitles.srt").read_text(encoding="utf-8")
    assert "00:00:00,120 -->" in captions
    expected_seconds = 2 * math.ceil((0.9 + LEAD + TAIL) * FPS) / FPS
    assert rendered.seconds == pytest.approx(expected_seconds, abs=1 / FPS)
    assert "00:00:01,320 -->" in captions
    caption_text = " ".join(
        line
        for line in captions.splitlines()
        if line and not line.isdecimal() and "-->" not in line
    )
    assert caption_text == " ".join(scene.narration for scene in snapshot.storyboard.scenes)
    assert "Scene 2" in (folder / "script.md").read_text(encoding="utf-8")
    assert (folder / "title.txt").read_text(encoding="utf-8").strip() == snapshot.storyboard.title
    assert (folder / "description.txt").read_text(
        encoding="utf-8"
    ).strip() == snapshot.storyboard.description

    if mode == "illustrated":
        entry = render_inputs(store, snapshot)[0]
        render_preview(store, project.id, entry[0].id)
        with av.open(str(preview_path(store, snapshot, entry))) as preview:
            assert preview.streams.video[0].width == 640
            assert preview.streams.audio
