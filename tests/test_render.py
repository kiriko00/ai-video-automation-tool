from zipfile import ZipFile

import av
import pytest
from conftest import write_tone
from PIL import Image
from test_pipeline import produce

from video_tool.media import normalize_audio
from video_tool.pipeline import Pipeline, render_inputs
from video_tool.render import EXPORT_FILES, preview_path, render_preview, render_project


@pytest.mark.parametrize(
    ("aspect", "mode", "burn", "video_model"),
    [("16:9", "illustrated", False, "kling3_0"), ("9:16", "hybrid", True, "veo3_1")],
)
def test_ffmpeg_render_smoke(studio, tmp_path, aspect, mode, burn, video_model):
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
    pipeline = Pipeline(store, provider)
    produce(pipeline, project, "reference")
    produce(pipeline, project, "image", project.scene_ids)
    produce(pipeline, project, "voice", project.scene_ids)
    if mode == "hybrid":
        produce(pipeline, project, "video", project.scene_ids[:1])
        assert provider.requests[-1].model == video_model
        assert "--start-image" in provider.requests[-1].args
        assert provider.requests[-1].args[provider.requests[-1].args.index("--duration") + 1] == "4"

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
    caption_text = " ".join(
        line
        for line in captions.splitlines()
        if line and not line.isdecimal() and "-->" not in line
    )
    assert caption_text == " ".join(scene.narration for scene in snapshot.storyboard.scenes)
    assert "Scene 2" in (folder / "script.md").read_text(encoding="utf-8")

    if mode == "illustrated":
        entry = render_inputs(store, snapshot)[0]
        render_preview(store, project.id, entry[0].id)
        with av.open(str(preview_path(store, snapshot, entry))) as preview:
            assert preview.streams.video[0].width == 640
            assert preview.streams.audio
