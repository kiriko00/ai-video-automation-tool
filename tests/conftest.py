"""All provider media in this suite is produced inside temporary test folders."""

from __future__ import annotations

import math
import shutil
import struct
import wave
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw

from video_tool.media import ffmpeg
from video_tool.models import Project, Settings, Storyboard
from video_tool.providers import CostUnavailable, ProviderError
from video_tool.storage import Store


class MockHiggsfield:
    def __init__(self, fixture_folder: Path):
        self.folder = fixture_folder
        self.requests = []
        self.records = {}
        self.downloads = []
        self.scope = "test-workspace"
        self.fail_submit = False
        self.fail_download = False
        self.unknown_cost = False
        self.estimate_failure = False
        self.price = 2.5
        self.pending = False

    def context(self):
        return self.scope

    def workspace_scope(self):
        return self.scope

    def estimate(self, request):
        if self.estimate_failure:
            raise ProviderError("Higgsfield could not connect.")
        if self.unknown_cost:
            raise CostUnavailable("Estimate unavailable in the test account.")
        return self.price

    def submit(self, request):
        self.requests.append(request)
        job_id = str(uuid4())
        args = request.args
        self.records[job_id] = {
            "id": job_id,
            "job_type": request.model,
            "status": "in_progress" if self.pending else "completed",
            "result_url": f"https://fixtures.invalid/{job_id}",
            "params": {args[i][2:]: args[i + 1] for i in range(0, len(args), 2)},
            "stage": request.stage,
        }
        if self.fail_submit:
            raise ProviderError("Lost the create response.")
        return job_id

    def inspect(self, job_id):
        return self.records[job_id]

    def download(self, url, destination):
        job_id = url.rsplit("/", 1)[-1]
        self.downloads.append(job_id)
        if self.fail_download:
            raise ProviderError("Mock expired URL.")
        record = self.records[job_id]
        stage = record["stage"]
        portrait = record["params"].get("aspect_ratio") == "9:16"
        if stage in {"reference", "image"}:
            size = (240, 420) if portrait else (420, 240)
            image = Image.new("RGB", size, "#f6eddc")
            draw = ImageDraw.Draw(image)
            x, y = size[0] // 2, size[1] // 3
            draw.ellipse((x - 18, y - 32, x + 18, y + 4), width=4, outline="black")
            draw.line((x, y + 4, x, y + 66), width=4, fill="black")
            draw.line((x - 35, y + 36, x, y + 20, x + 35, y + 37), width=4, fill="#38231a")
            draw.line((x - 25, y + 105, x, y + 66, x + 27, y + 105), width=4, fill="black")
            image.save(destination, format="PNG")
        elif stage == "voice":
            write_tone(destination, 0.9)
        else:
            movie = self.folder / f"{'portrait' if portrait else 'landscape'}.mp4"
            if not movie.is_file():
                size = "144x256" if portrait else "256x144"
                ffmpeg(
                    "-f",
                    "lavfi",
                    "-i",
                    f"testsrc2=size={size}:rate=30",
                    "-t",
                    "0.78",
                    "-f",
                    "mp4",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    movie,
                )
            shutil.copyfile(movie, destination)


def write_tone(path: Path, duration: float, frequency: int = 440):
    samples = [
        struct.pack("<h", int(2500 * math.sin(2 * math.pi * frequency * i / 24000)))
        for i in range(round(24000 * duration))
    ]
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        audio.writeframes(b"".join(samples))


@pytest.fixture
def studio(tmp_path):
    store = Store(tmp_path / "projects")
    plan = Storyboard.model_validate_json(Path("examples/storyboard.json").read_bytes())
    project = Project(
        name="Fixture Studio",
        concept="Test the editing and recovery paths.",
        settings=Settings(voice_id="fixture-voice", resolution="720p"),
    )
    project.replace_plan(plan.model_copy(update={"scenes": plan.scenes[:2]}))
    store.save(project)
    provider = MockHiggsfield(tmp_path)
    return store, project, provider
