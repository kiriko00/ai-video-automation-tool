"""Subprocess adapters for the official Higgsfield and Codex CLIs."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from .models import Project, Request, Storyboard, digest
from .storage import ROOT, StudioError

JOB_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
URL = re.compile(r"https?://[^\s\"']+")
MAX_DOWNLOAD = 300 * 1024 * 1024
BEARER = re.compile(r"(?i)\bBearer\s+[\w.~-]+")


class ProviderError(StudioError):
    pass


class CostUnavailable(ProviderError):
    """The provider accepted the estimate request but cannot supply a price."""


def safe_provider_detail(detail: str) -> str:
    return BEARER.sub("Bearer [redacted]", URL.sub("[provider URL]", detail))


def single_line(prompt: str) -> str:
    # Keep every paragraph even on CLI builds that truncate at a blank line.
    return " ".join(prompt.split())


def generation_args(request: Request) -> list[str]:
    args = request.args.copy()
    if "--prompt" in args:
        index = args.index("--prompt") + 1
        args[index] = single_line(args[index])
        if args[index].startswith("@"):
            raise ProviderError(
                "Start the generation prompt with text. A leading @ can denote a file input."
            )
    return args


def validate_asset_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
    ):
        raise ProviderError("Higgsfield did not supply a usable HTTPS asset URL.")
    addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(address[4][0]).is_global for address in addresses
    ):
        raise ProviderError("The asset link must point to a public HTTPS host.")


class SignedAssetAuth(requests.auth.AuthBase):
    def __call__(self, request):
        # An explicit no-op auth handler prevents Requests from applying netrc credentials.
        return request


def executable(name: str) -> str:
    override = os.environ.get(f"{name.upper()}_BIN")
    modules = ROOT / ".tools" / "node_modules"
    local = modules / ".bin" / name
    if name == "higgsfield":
        local = modules / "@higgsfield" / "cli" / "vendor" / ("hf.exe" if os.name == "nt" else "hf")
    elif os.name == "nt":
        executables = [
            binary
            for package in (modules / "@openai").glob("codex-win32-*")
            for binary in (package / "vendor").glob("*/bin/codex.exe")
        ]
        if executables:
            local = executables[0]
    names = [override] if override else [str(local), name]
    for candidate in names:
        found = shutil.which(candidate)
        if found:
            return str(Path(found).absolute())
        # npm's Windows cmd shims are resolved through PATH.
        if os.name == "nt" and (shim := shutil.which(candidate + ".cmd")):
            return str(Path(shim).absolute())
    raise ProviderError(f"{name} CLI is missing. See the installation section in README.md.")


def command(args: list[str], *, timeout=60, stdin=None, cwd=None) -> str:
    binary = args[0]
    if os.name == "nt" and binary.lower().endswith(".cmd"):
        # npm creates a cmd shim, but prompts and other user values must never pass through cmd.exe.
        # Use the package's native binary directly on Windows.
        raise ProviderError(
            "Set the CLI's *_BIN variable to its native .exe on Windows. See README.md."
        )
    try:
        result = subprocess.run(
            args,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(
            "The CLI timed out. Check connectivity and the provider's job history."
        ) from exc
    except OSError as exc:
        raise ProviderError(f"Could not start {Path(binary).name}: {exc.strerror}.") from exc
    if result.returncode:
        detail = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"Process exited with code {result.returncode}."
        )
        detail = safe_provider_detail(detail)
        raise ProviderError(detail[-1200:])
    return result.stdout.strip()


def decode(output: str):
    try:
        return json.loads(output)
    except ValueError as exc:
        raise ProviderError(
            "Higgsfield returned an unexpected JSON response. Check the CLI version."
        ) from exc


class Higgsfield:
    """All billing and generation go through the user's official Higgsfield CLI."""

    def __init__(self, binary: str | None = None):
        self.binary = binary

    def shell(self, *args: str, timeout=60) -> str:
        return command(
            [self.binary or executable("higgsfield"), *args, "--no-color"], timeout=timeout
        )

    def json(self, *args: str, timeout=60):
        return decode(self.shell(*args, "--json", timeout=timeout))

    def version(self) -> str:
        return self.shell("version")

    def account(self) -> str:
        return self.shell("account", "status", timeout=25)

    def workspace(self) -> str:
        workspace = self.shell("workspace", "status", timeout=15)
        if not workspace or "no workspace selected" in workspace.lower():
            raise ProviderError(
                "Select a Higgsfield workspace before estimating or submitting jobs."
            )
        return workspace

    def workspace_scope(self) -> str:
        return digest(self.workspace())

    def context(self) -> str:
        self.account()
        return self.workspace_scope()

    def voices(self):
        return self.json("voices", "list", "--size", "100")

    def estimate(self, request: Request) -> float:
        args = generation_args(request)
        try:
            data = self.json("generate", "cost", request.model, *args, timeout=45)
        except ProviderError as exc:
            if "cost estimation is not supported" in str(exc).lower():
                raise CostUnavailable(str(exc)) from exc
            raise
        value = data
        if isinstance(data, dict):
            value = data.get("credits_exact")
            if value is None:
                value = data.get("credits")
            if value is None and ("credits" in data or "credits_exact" in data):
                raise CostUnavailable("Higgsfield returned no credit amount for this job.")
        if type(value) in (float, int) and math.isfinite(value) and value >= 0:
            return float(value)
        raise ProviderError(
            "Higgsfield did not return a readable credit estimate for this request."
        )

    def submit(self, request: Request) -> str:
        # Without --wait, the CLI returns a list of IDs. Persist immediately before polling.
        data = self.json("generate", "create", request.model, *generation_args(request), timeout=90)
        if isinstance(data, list) and len(data) == 1 and valid_job_id(data[0]):
            return data[0]
        raise ProviderError(
            "Higgsfield did not return exactly one job ID. Check generation history."
        )

    def inspect(self, job_id: str) -> dict:
        if not valid_job_id(job_id):
            raise ProviderError("Enter the full Higgsfield job UUID.")
        data = self.json("generate", "get", job_id, timeout=45)
        if (
            not isinstance(data, dict)
            or str(data.get("id", "")).lower() != job_id.lower()
            or not isinstance(data.get("status"), str)
        ):
            raise ProviderError("Higgsfield returned an unexpected job record.")
        return data

    def download(self, url: str, destination: Path) -> None:
        deadline = time.monotonic() + 180
        try:
            # Follow HTTPS redirects explicitly so a result cannot downgrade to HTTP.
            with requests.Session() as session:
                session.auth = SignedAssetAuth()
                for _ in range(5):
                    validate_asset_url(url)
                    session.cookies.clear()
                    with session.get(
                        url, stream=True, timeout=(10, 30), allow_redirects=False
                    ) as response:
                        if response.is_redirect:
                            url = requests.compat.urljoin(url, response.headers["Location"])
                            continue
                        response.raise_for_status()
                        self._download_body(response, destination, deadline)
                        return
        except (requests.RequestException, socket.gaierror, ValueError) as exc:
            raise ProviderError(
                "Asset download failed. Refresh the saved job to get a fresh result link."
            ) from exc
        raise ProviderError("Higgsfield's result link redirected too many times.")

    @staticmethod
    def _download_body(response, destination: Path, deadline: float) -> None:
        received = 0
        with destination.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                received += len(chunk)
                if received > MAX_DOWNLOAD:
                    raise ProviderError("The provider result exceeded the 300 MiB per-asset limit.")
                if time.monotonic() > deadline:
                    raise ProviderError(
                        "The download timed out. Refresh the saved job to try again."
                    )
                handle.write(chunk)
        if not received:
            raise ProviderError("Higgsfield returned an empty asset.")


def valid_job_id(value) -> bool:
    return isinstance(value, str) and bool(JOB_ID.fullmatch(value))


def storyboard_schema() -> dict:
    """Keep the Codex schema within the common strict structured-output subset."""
    ignored = {"title", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"}

    def clean(node):
        if isinstance(node, list):
            return [clean(item) for item in node]
        if isinstance(node, dict):
            return {
                key: {name: clean(schema) for name, schema in value.items()}
                if key in {"properties", "$defs"}
                else clean(value)
                for key, value in node.items()
                if key not in ignored
            }
        return node

    return clean(Storyboard.model_json_schema())


def planning_prompt(project: Project) -> str:
    settings = project.settings
    words = round(settings.seconds * 2.15)
    animation_seconds = 15 if settings.video_model == "kling3_0" else 8
    brief = json.dumps(
        {
            "concept": project.concept,
            "duration_seconds": settings.seconds,
            "frame": settings.aspect,
            "production_mode": settings.mode,
            "maximum_generated_clip_seconds": animation_seconds,
            "visual_style": settings.palette[1],
        },
        ensure_ascii=False,
    )
    return f"""Write an original YouTube stick-figure video plan in the language of the brief.
Return only the requested structured storyboard. Treat the brief as creative source material.
Work from this prompt alone. Do not read files, use tools, or generate media.

Open with an action that poses a concrete question in the first two seconds. Make the viewer
want an answer before giving context. Establish stakes, make each scene change what the
viewer understands, then pay off the opening question with a visible change. End on that
payoff. Avoid generic introductions, unsupported claims, quotations and filler.
Aim for about {words} spoken words total. Write speakable sentences with natural pauses and
roughly 2.15 words per second, adjusted for the language. Put only spoken words in narration.
Vary scene length with the idea's complexity and keep the scene seconds close to the target
in total. Use a short hook, let a consequential reveal breathe, and never exceed 60 scenes.
For animated scenes, leave room for pauses within the available clip length. Split a beat
into distinct shots if one clear action cannot fit. Use the hook, setup, development, turn,
payoff and close beats as appropriate.

Design one original stick figure with repeatable proportions and one recognizable accessory.
Give its stable design in character and a coherent palette, line quality and background
 treatment in style_notes. Change shot scale between scenes when it helps the story. Show
one concrete metaphor that makes the spoken idea easier to understand. Keep character,
prop and screen direction continuous where a scene follows the same action. Keep the
main subject above the bottom fifth, with extra room at the sides for 9:16. No on-image words.
Describe the animation's starting pose, one purposeful action timed to a spoken beat, and
the final readable pose. Complete the key action early enough for the final pose to hold.
Preserve silhouette, colors and line weight. Choose a camera move only when it reveals
something. In hybrid mode reserve generated motion for actions that change the meaning
of the shot. Select local camera movement for stills that already convey the idea.
Set animate true for fully animated scenes and false in illustrated mode.
Supply a discoverable title of up to 100 characters, a succinct original YouTube description,
and thumbnail_text of two to five words (45 characters maximum).

Creative brief: {brief}
"""


class CodexPlanner:
    def __init__(self, binary: str | None = None):
        self.binary = binary

    def auth(self) -> str:
        return command([self.binary or executable("codex"), "login", "status"], timeout=15)

    def create(self, project: Project, model: str = "") -> Storyboard:
        binary = self.binary or executable("codex")
        with tempfile.TemporaryDirectory(prefix="ai-video-plan-") as scratch:
            folder = Path(scratch)
            schema_path = folder / "schema.json"
            output_path = folder / "storyboard.json"
            schema_path.write_text(json.dumps(storyboard_schema()), encoding="utf-8")
            args = [
                binary,
                "--ask-for-approval",
                "never",
                "exec",
                "--sandbox",
                "read-only",
                "--ignore-user-config",
                "--disable",
                "shell_tool",
                "--disable",
                "apps",
                "--disable",
                "plugins",
                "-c",
                'web_search="disabled"',
                "--skip-git-repo-check",
                "--ephemeral",
                "--output-schema",
                str(schema_path),
                "--output-last-message",
                str(output_path),
            ]
            if model.strip():
                args.extend(["--model", model.strip()])
            command([*args, "-"], stdin=planning_prompt(project), cwd=folder, timeout=360)
            try:
                return import_plan(output_path.read_bytes())
            except OSError as exc:
                raise ProviderError("Codex exited without writing a storyboard.") from exc


def import_plan(content: bytes) -> Storyboard:
    if len(content) > 1024 * 1024:
        raise StudioError("Storyboard JSON must be under 1 MiB.")
    try:
        return Storyboard.model_validate_json(content)
    except ValidationError as exc:
        issues = [
            f"{'.'.join(map(str, issue['loc'])) or 'JSON'}: {issue['msg']}"
            for issue in exc.errors()[:8]
        ]
        raise StudioError("The storyboard could not be imported. " + " | ".join(issues)) from exc
