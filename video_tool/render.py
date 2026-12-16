"""Local editing, narration-led timing, captions and YouTube export packages."""

from __future__ import annotations

import math
import re
import tempfile
import textwrap
import wave
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .media import FPS, LEAD, SAMPLE_RATE, TAIL, ffmpeg, video_info, wav_seconds
from .models import Export, Project, digest
from .pipeline import render_inputs, render_signature, scene_inputs
from .storage import Store, StudioError

VIDEO_OPTIONS = [
    "-c:v",
    "libx264",
    "-pix_fmt",
    "yuv420p",
    "-preset",
    "fast",
    "-crf",
    "18",
    "-video_track_timescale",
    "30000",
]
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS


def covered(width: int, height: int) -> str:
    return f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"


def still_motion(camera: str, frames: int, width: int, height: int) -> str:
    # Supersample the pan viewport to reduce integer rounding jitter on fine line work.
    position = f"min(1,on/{max(1, frames - 1)})"
    ease = f"({position}*{position}*(3-2*{position}))"
    zoom, x, y = "1.12", "0.5", "0.5"
    if camera == "push in":
        zoom = f"1.015+0.13*{ease}"
    elif camera == "pull back":
        zoom = f"1.145-0.13*{ease}"
    elif camera == "pan left":
        x = f"0.88-0.76*{ease}"
    elif camera == "pan right":
        x = f"0.12+0.76*{ease}"
    elif camera == "rise":
        y = f"0.85-0.70*{ease}"
    else:
        zoom = "1"
    return (
        f"{covered(width * 2, height * 2)},"
        f"zoompan=z='{zoom}':x='(iw-iw/zoom)*({x})':y='(ih-ih/zoom)*({y})'"
        f":d={frames}:s={width}x{height}:fps={FPS}"
    )


def make_clip(
    source: Path,
    *,
    animation: bool,
    camera: str,
    frames: int,
    size: tuple[int, int],
    dip: bool,
    color: str,
    output: Path,
) -> None:
    duration = frames / FPS
    width, height = size
    if animation:
        source_duration, _, _ = video_info(source)
        speed = min(1.18, max(0.66, source_duration / duration))
        graph = (
            f"setpts=(PTS-STARTPTS)/{speed:.7f},{covered(width, height)},fps={FPS},"
            f"tpad=stop_mode=clone:stop_duration={duration:.6f}"
        )
    else:
        graph = still_motion(camera, frames, width, height)
    if dip:
        fade = min(0.12, duration / 4)
        graph += (
            f",fade=t=in:st=0:d={fade:.5f}:color={color},"
            f"fade=t=out:st={duration - fade:.5f}:d={fade:.5f}:color={color}"
        )
    graph += ",setsar=1,format=yuv420p"
    ffmpeg(
        "-filter_threads",
        "2",
        "-i",
        source,
        "-vf",
        graph,
        "-an",
        "-threads",
        "4",
        "-frames:v",
        frames,
        *VIDEO_OPTIONS,
        output,
    )


def srt_time(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    seconds, milliseconds = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def caption_blocks(narration: str, columns: int) -> list[str]:
    words = [
        piece
        for word in re.sub(r"[<>]", "", narration).split()
        for piece in textwrap.wrap(word, width=columns, break_on_hyphens=False)
    ]
    if not words:
        return ["…"]
    lines: list[str] = []
    line = ""
    for word in words:
        if line and len(line) + 1 + len(word) > columns:
            lines.append(line)
            line = ""
        line = f"{line} {word}".strip()
        if len(line) >= max(12, columns // 2) and re.search(r"[.!?。！？]$", word):
            lines.append(line)
            line = ""
    if line:
        lines.append(line)
    return ["\n".join(lines[index : index + 2]) for index in range(0, len(lines), 2)]


def caption_cues(
    text: str, scene_start: float, seconds: float, portrait: bool
) -> Iterator[tuple[float, float, str]]:
    blocks = caption_blocks(text, 28 if portrait else 42)
    weights = [max(1, len(block.replace("\n", ""))) for block in blocks]
    total = sum(weights)
    cumulative = 0
    base = scene_start + LEAD
    for block, weight in zip(blocks, weights, strict=True):
        start = base + seconds * cumulative / total
        cumulative += weight
        end = base + seconds * cumulative / total
        yield start, end, block


def write_srt(path: Path, cues: list[tuple[float, float, str]]) -> None:
    path.write_text(
        "\n".join(
            f"{i}\n{srt_time(start)} --> {srt_time(end)}\n{text}\n"
            for i, (start, end, text) in enumerate(cues, 1)
        ),
        encoding="utf-8",
    )


def preview_path(store: Store, project: Project, assets) -> Path:
    entry, image, voice, video = assets
    signature = digest(
        {
            "scene": entry.scene.model_dump(mode="json"),
            "assets": [job.attempt if job else None for job in (image, voice, video)],
            "settings": project.settings.model_dump(mode="json"),
        }
    )
    return store.folder(project.id) / "previews" / f"{signature}.mp4"


def render_preview(
    store: Store, project_id: str, scene_id: str, *, progress=lambda _: None
) -> None:
    with store.lock(project_id):
        project = store.load(project_id)
        entry = next((entry for entry in project.scenes() if entry.id == scene_id), None)
        if entry is None:
            raise StudioError("This scene is no longer in the storyboard.")
        assets = scene_inputs(store, project, entry)
        destination = preview_path(store, project, assets)
        if destination.is_file():
            return
        _, image, voice, animation = assets
        audio = store.asset(project_id, voice)
        speech = wav_seconds(audio)
        frames = math.ceil((speech + LEAD + TAIL) * FPS)
        width, height = project.settings.frame_size
        size = (width // 2, height // 2)
        destination.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".preview-", dir=destination.parent) as scratch:
            work = Path(scratch)
            progress("Rendering a narration-synced preview")
            make_clip(
                store.asset(project_id, animation or image),
                animation=animation is not None,
                camera=entry.scene.camera,
                frames=frames,
                size=size,
                dip=project.settings.transition == "dip",
                color=project.settings.palette[0],
                output=work / "clip-000.mp4",
            )
            edit_audio([audio], [frames], work / "narration.wav")
            write_srt(
                work / "subtitles.srt",
                list(
                    caption_cues(
                        entry.scene.narration,
                        0,
                        speech,
                        project.settings.aspect == "9:16",
                    )
                ),
            )
            assemble(work, 1, frames / FPS, project, None)
            (work / "video.mp4").replace(destination)


def edit_audio(files: list[Path], frames: list[int], output: Path) -> None:
    with wave.open(str(output), "wb") as timeline:
        timeline.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for source, frame_count in zip(files, frames, strict=True):
            with wave.open(str(source), "rb") as voice:
                if (voice.getnchannels(), voice.getsampwidth(), voice.getframerate()) != (
                    1,
                    2,
                    SAMPLE_RATE,
                ):
                    raise StudioError(
                        "A saved narration file needs to be refreshed before rendering."
                    )
                lead_samples = round(LEAD * SAMPLE_RATE)
                remainder = frame_count * SAMPLES_PER_FRAME - voice.getnframes() - lead_samples
                timeline.writeframesraw(b"\0\0" * lead_samples)
                timeline.writeframesraw(voice.readframes(voice.getnframes()))
                timeline.writeframesraw(b"\0\0" * remainder)


def assemble(
    folder: Path, count: int, seconds: float, project: Project, music: Path | None
) -> None:
    (folder / "clips.txt").write_text(
        "".join(f"file 'clip-{i:03}.mp4'\n" for i in range(count)),
        encoding="ascii",
    )
    inputs = [
        "-f",
        "concat",
        "-safe",
        "1",
        "-i",
        "clips.txt",
        "-i",
        "narration.wav",
        "-i",
        "subtitles.srt",
    ]
    audio = ["-map", "1:a:0"]
    if music is not None and project.settings.music_level:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        volume = project.settings.music_level / 100
        music_filter = (
            f"[3:a]atrim=duration={seconds:.6f},volume={volume},"
            f"afade=t=in:d=0.28,afade=t=out:st={max(0, seconds - 0.6):.5f}:d=0.6[music];"
            "[1:a]asplit[voice][side];"
            "[music][side]sidechaincompress=threshold=0.035:ratio=7:attack=25:release=320[duck];"
            "[voice][duck]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95:level=0:latency=1[audio]"
        )
        audio = ["-filter_complex", music_filter, "-map", "[audio]"]
    video = ["-c:v", "copy"]
    if project.settings.burn_captions:
        portrait = project.settings.aspect == "9:16"
        style = (
            "FontName=Arial,FontSize=20,Alignment=2,Outline=2,Shadow=0,BorderStyle=1,"
            f"MarginV={44 if portrait else 25}"
        )
        video = [
            "-filter_threads",
            "2",
            "-vf",
            f"subtitles=subtitles.srt:force_style='{style}'",
            "-threads",
            "4",
            *VIDEO_OPTIONS,
        ]
    ffmpeg(
        *inputs,
        "-map",
        "0:v:0",
        *audio,
        "-map",
        "2:s:0",
        *video,
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-c:s",
        "mov_text",
        "-disposition:s:0",
        "0",
        "-t",
        f"{seconds:.6f}",
        "-movflags",
        "+faststart",
        "video.mp4",
        cwd=folder,
        timeout=1200,
    )


def thumbnail_font(size: int):
    for candidate in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def thumbnail(source: Path, text: str, color: str, output: Path) -> None:
    with Image.open(source) as original:
        if original.height > original.width:
            result = Image.new("RGB", (1280, 720), color)
            shot = ImageOps.fit(original.convert("RGB"), (600, 720), centering=(0.5, 0.38))
            result.paste(shot, (680, 0))
            shade = Image.new("L", (1280, 1))
            shade.putdata(
                [240 if x < 630 else max(0, round(240 * (820 - x) / 190)) for x in range(1280)]
            )
        else:
            result = ImageOps.fit(original.convert("RGB"), (1280, 720))
            shade = Image.new("L", (1280, 1))
            shade.putdata([max(30, round(228 * (1 - x / 1150))) for x in range(1280)])
    result.paste("#0c1319", (0, 0, 1280, 720), shade.resize(result.size))
    draw = ImageDraw.Draw(result)
    words = text.replace("\n", " ").split()
    for size in range(104, 24, -4):
        font = thumbnail_font(size)
        lines = [""]
        for word in words:
            candidate = f"{lines[-1]} {word}".strip()
            if lines[-1] and draw.textlength(candidate, font=font) > 590:
                lines.append(word)
            else:
                lines[-1] = candidate
        if all(draw.textlength(line, font=font) <= 590 for line in lines) and len(lines) <= 4:
            break
    else:
        lines = textwrap.wrap(" ".join(words), width=16) or ["…"]
    phrase = "\n".join(lines)
    box = draw.multiline_textbbox((0, 0), phrase, font=font, spacing=10)
    y = 350 - (box[3] - box[1]) / 2 - box[1]
    draw.multiline_text(
        (64, y),
        phrase,
        font=font,
        fill="#ffffff",
        spacing=10,
        stroke_width=1,
        stroke_fill="#101419",
    )
    result.save(output, format="JPEG", quality=92, optimize=True)


EXPORT_FILES = {
    "video.mp4": "Finished video",
    "subtitles.srt": "Subtitles",
    "script.md": "Narration script",
    "storyboard.json": "Storyboard",
    "thumbnail.jpg": "YouTube thumbnail",
    "title.txt": "Suggested title",
    "description.txt": "Suggested description",
}


def render_project(store: Store, project_id: str, *, progress=lambda _: None) -> Export:
    with store.lock(project_id):
        project = store.load(project_id)
        inputs = render_inputs(store, project)
        signature = render_signature(project, inputs)
        if (
            project.export
            and project.export.signature == signature
            and all(
                (store.export(project) / name).is_file()
                for name in [*EXPORT_FILES, "youtube-package.zip"]
            )
        ):
            return project.export
        music = store.music(project)
        if music and not music.is_file():
            raise StudioError("The saved music file is missing. Upload it again or remove it.")
        audio_files = [store.asset(project_id, voice) for _, _, voice, _ in inputs]
        durations = [wav_seconds(path) for path in audio_files]
        frames = [math.ceil((length + LEAD + TAIL) * FPS) for length in durations]
        export = Export(signature=signature, seconds=sum(frames) / FPS)
        outputs = store.folder(project_id) / "exports"
        outputs.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".render-", dir=outputs) as scratch:
            work = Path(scratch)
            package = work / "package"
            package.mkdir()
            cues, cursor = [], 0
            for index, ((entry, image, _, animation), length, frame_count) in enumerate(
                zip(inputs, durations, frames, strict=True)
            ):
                progress(f"Editing scene {index + 1}/{len(inputs)}")
                make_clip(
                    store.asset(project_id, animation or image),
                    animation=animation is not None,
                    camera=entry.scene.camera,
                    frames=frame_count,
                    size=project.settings.frame_size,
                    dip=project.settings.transition == "dip",
                    color=project.settings.palette[0],
                    output=work / f"clip-{index:03}.mp4",
                )
                cues.extend(
                    caption_cues(
                        entry.scene.narration,
                        cursor / FPS,
                        length,
                        project.settings.aspect == "9:16",
                    )
                )
                cursor += frame_count
            progress("Mixing audio and writing the final MP4")
            edit_audio(audio_files, frames, work / "narration.wav")
            write_srt(work / "subtitles.srt", cues)
            assemble(work, len(inputs), export.seconds, project, music)
            (work / "video.mp4").replace(package / "video.mp4")
            (work / "subtitles.srt").replace(package / "subtitles.srt")
            write_package_metadata(project, package)
            thumbnail(
                store.asset(project_id, inputs[0][1]),
                project.storyboard.thumbnail_text,
                project.settings.palette[0],
                package / "thumbnail.jpg",
            )
            with ZipFile(package / "youtube-package.zip", "w", ZIP_STORED) as archive:
                for name in EXPORT_FILES:
                    archive.write(package / name, name)
            package.replace(outputs / export.id)
        project.export = export
        store.save(project)
        return export


def write_package_metadata(project: Project, package: Path) -> None:
    plan = project.storyboard
    (package / "storyboard.json").write_text(
        plan.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    (package / "title.txt").write_text(plan.title + "\n", encoding="utf-8")
    (package / "description.txt").write_text(plan.description + "\n", encoding="utf-8")
    paragraphs = [f"# {plan.title}"] + [
        f"## Scene {i} · {scene.beat.title()}\n\n{scene.narration}"
        for i, scene in enumerate(plan.scenes, 1)
    ]
    (package / "script.md").write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")
