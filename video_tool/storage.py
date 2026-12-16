"""Atomic JSON project storage with a per-project cross-process lock."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from filelock import FileLock, Timeout

from .models import Job, Project, now

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {"reference": ".png", "image": ".png", "voice": ".wav", "video": ".mp4"}


class StudioError(Exception):
    """An error that can be shown directly in the studio."""


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class Store:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or os.environ.get("AI_VIDEO_PROJECTS", ROOT / "projects")).resolve()

    def folder(self, project_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", project_id):
            raise StudioError("Invalid project identifier.")
        return self.root / project_id

    def lock(self, project_id: str, timeout: float = 0) -> FileLock:
        path = self.folder(project_id)
        path.mkdir(parents=True, exist_ok=True)
        return FileLock(str(path / "project.lock"), timeout=timeout)

    def load(self, project_id: str) -> Project:
        return Project.model_validate_json((self.folder(project_id) / "project.json").read_bytes())

    def list(self) -> tuple[list[Project], list[str]]:
        projects, unreadable = [], []
        for path in self.root.glob("*/project.json"):
            try:
                projects.append(self.load(path.parent.name))
            except (OSError, ValueError, StudioError):
                unreadable.append(path.parent.name)
        return sorted(projects, key=lambda project: project.updated, reverse=True), unreadable

    def save(self, project: Project) -> None:
        project.updated = now()
        atomic_write(
            self.folder(project.id) / "project.json", project.model_dump_json(indent=2).encode()
        )

    def edit(self, project_id: str, change, *, expected=None) -> Project:
        try:
            with self.lock(project_id):
                project = self.load(project_id)
                if expected is not None and project.updated != expected:
                    raise StudioError("The project changed. Reload it before saving your edit.")
                change(project)
                self.save(project)
        except Timeout as exc:
            raise StudioError(
                "This project is busy. Wait for the current operation to finish."
            ) from exc
        return project

    def asset(self, project_id: str, job: Job) -> Path:
        return self.folder(project_id) / "assets" / (job.attempt + SUFFIXES[job.request.stage])

    def music(self, project: Project) -> Path | None:
        if project.music_id is None:
            return None
        return self.folder(project.id) / "assets" / (project.music_id + "-music.wav")

    def export(self, project: Project) -> Path:
        if project.export is None:
            raise StudioError("Render a video to create an export.")
        return self.folder(project.id) / "exports" / project.export.id
