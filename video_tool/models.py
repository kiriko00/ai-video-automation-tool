"""Validated project and storyboard formats, shared by the app and planner."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

STYLES = {
    "Paper & Ink": (
        "#f6eddc",
        (
            "Warm ivory paper, near-black monoline stick figures, vermilion accents, "
            "subtle paper texture and restrained editorial composition"
        ),
    ),
    "Blueprint": (
        "#101f37",
        (
            "Midnight navy background, ivory stick figures with precise cyan guide marks, "
            "electric amber accents and quiet technical drafting textures"
        ),
    ),
    "Chalk & Color": (
        "#141916",
        (
            "Forest-black chalkboard, crisp white stick figures, mint and peach chalk accents, "
            "hand-drawn texture with generous negative space"
        ),
    ),
}
IMAGE_MODELS = {"nano_banana_2": "Nano Banana Pro", "nano_banana_flash": "Nano Banana 2"}
VIDEO_MODELS = {"kling3_0": "Kling 3.0", "veo3_1": "Veo 3.1 Fast"}
VOICE_ENGINES = {
    "elevenlabs": "ElevenLabs",
    "minimax": "MiniMax",
    "seed_speech": "Seed Speech",
    "vibe_voice": "Vibe Voice",
    "cozy_voice": "Cozy Voice",
}
MODES = {"illustrated": "Illustrated", "hybrid": "Hybrid", "animated": "Fully Animated"}
CAMERAS = ("push in", "pull back", "pan left", "pan right", "rise", "locked")
BEATS = ("hook", "setup", "development", "turn", "payoff", "close")
STAGES = {
    "reference": "Character reference",
    "image": "Illustrations",
    "voice": "Narration",
    "video": "Animation",
}


def now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid4().hex


def digest(value: object) -> str:
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()


def short_text(length: int):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=length)]


Identifier = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
VoiceId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,199}$")]
Credit = Annotated[float, Field(ge=0, allow_inf_nan=False)]
JobState = Literal["submitting", "queued", "in_progress", "download", "ready", "failed"]
Stage = Literal["reference", "image", "voice", "video"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scene(Model):
    beat: Literal["hook", "setup", "development", "turn", "payoff", "close"]
    narration: short_text(5000)
    illustration: short_text(2200)
    animation: short_text(1800)
    camera: Literal["push in", "pull back", "pan left", "pan right", "rise", "locked"]
    animate: bool
    seconds: Annotated[float, Field(ge=2, le=120)]


class Storyboard(Model):
    title: short_text(100)
    description: short_text(5000)
    thumbnail_text: short_text(45)
    character: short_text(1800)
    style_notes: short_text(1800)
    scenes: Annotated[list[Scene], Field(min_length=1, max_length=60)]


class SceneEntry(Model):
    id: Identifier = Field(default_factory=new_id)
    scene: Scene


class Settings(Model):
    seconds: int = Field(default=45, ge=15, le=300)
    aspect: Literal["16:9", "9:16"] = "16:9"
    mode: Literal["illustrated", "hybrid", "animated"] = "hybrid"
    style: Literal["Paper & Ink", "Blueprint", "Chalk & Color", "Custom"] = "Paper & Ink"
    custom_style: str = Field(default="", max_length=1500)
    image_model: Literal["nano_banana_2", "nano_banana_flash"] = "nano_banana_2"
    image_resolution: Literal["1k", "2k", "4k"] = "2k"
    video_model: Literal["kling3_0", "veo3_1"] = "kling3_0"
    voice_engine: Literal["elevenlabs", "minimax", "seed_speech", "vibe_voice", "cozy_voice"] = (
        "elevenlabs"
    )
    voice_id: VoiceId | Literal[""] = ""
    voice_type: Literal["preset", "element"] = "preset"
    transition: Literal["cut", "dip"] = "cut"
    burn_captions: bool = False
    resolution: Literal["1080p", "720p"] = "1080p"
    music_level: int = Field(default=14, ge=0, le=35)

    @property
    def palette(self) -> tuple[str, str]:
        if self.style == "Custom":
            return "#20262e", self.custom_style.strip()
        return STYLES[self.style]

    @property
    def frame_size(self) -> tuple[int, int]:
        landscape = (1920, 1080) if self.resolution == "1080p" else (1280, 720)
        return landscape if self.aspect == "16:9" else landscape[::-1]

    def animate_scene(self, scene: Scene) -> bool:
        return self.mode == "animated" or (self.mode == "hybrid" and scene.animate)


class Request(Model):
    stage: Stage
    key: str
    model: str
    args: list[str]

    @property
    def signature(self) -> str:
        return digest(self.model_dump(mode="json"))


class Job(Model):
    request: Request
    scope: str
    attempt: Identifier = Field(default_factory=new_id)
    job_id: str | None = None
    state: JobState = "submitting"
    estimate: Credit | None = None
    started: datetime = Field(default_factory=now)
    provider_status: str = ""
    error: str = ""


class QuoteLine(Model):
    request: Request
    credits: Credit | None = None
    warning: str = ""


class Quote(Model):
    id: Identifier = Field(default_factory=new_id)
    scope: str
    created: datetime = Field(default_factory=now)
    stage: Stage
    keys: list[str]
    replace: bool
    project_version: str
    prior_attempts: dict[str, Identifier | None]
    lines: list[QuoteLine]


class Export(Model):
    id: Identifier = Field(default_factory=new_id)
    signature: str
    seconds: float
    created: datetime = Field(default_factory=now)


class Project(Model):
    version: Literal[1] = 1
    id: Identifier = Field(default_factory=new_id)
    name: short_text(100)
    concept: short_text(5000)
    created: datetime = Field(default_factory=now)
    updated: datetime = Field(default_factory=now)
    settings: Settings = Field(default_factory=Settings)
    storyboard: Storyboard | None = None
    scene_ids: list[Identifier] = Field(default_factory=list)
    jobs: dict[str, Job] = Field(default_factory=dict)
    job_history: list[Job] = Field(default_factory=list)
    used_quotes: list[Identifier] = Field(default_factory=list)
    music_id: Identifier | None = None
    export: Export | None = None

    @model_validator(mode="after")
    def validate_scene_ids(self):
        count = len(self.storyboard.scenes) if self.storyboard else 0
        if len(self.scene_ids) != count or len(set(self.scene_ids)) != count:
            raise ValueError("Storyboard scenes and stable scene identifiers are out of sync.")
        return self

    def replace_plan(self, plan: Storyboard) -> None:
        """Keep scene identities across imports when the scenes can be matched."""
        old = self.scenes()
        reused = {}
        used = set()
        for index, scene in enumerate(plan.scenes):
            for entry in old:
                if entry.id not in used and entry.scene == scene:
                    reused[index] = entry.id
                    used.add(entry.id)
                    break
        remaining = iter(entry.id for entry in old if entry.id not in used)
        self.scene_ids = [
            reused[index] if index in reused else next(remaining, new_id())
            for index in range(len(plan.scenes))
        ]
        self.storyboard = plan

    def scenes(self) -> list[SceneEntry]:
        if self.storyboard is None:
            return []
        return [
            SceneEntry(id=scene_id, scene=scene)
            for scene_id, scene in zip(self.scene_ids, self.storyboard.scenes, strict=True)
        ]

    def set_scenes(self, entries: list[SceneEntry]) -> None:
        self.storyboard = Storyboard.model_validate(
            {**self.storyboard.model_dump(), "scenes": [entry.scene for entry in entries]}
        )
        self.scene_ids = [entry.id for entry in entries]
