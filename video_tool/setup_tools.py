"""Install official provider executables into the repository's ignored .tools directory."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys

from .media import ffmpeg
from .providers import Higgsfield, executable
from .storage import ROOT, StudioError

HIGGSFIELD_PACKAGE = "@higgsfield/cli@1.2.2"
CODEX_PACKAGE = "@openai/codex@0.178.0"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--with-codex", action="store_true", help="Also install the Codex planning CLI."
    )
    args = parser.parse_args()
    npm = shutil.which("npm")
    if not npm:
        parser.error(
            "npm is required to install provider CLIs. Install Node.js or use the manual setup."
        )
    packages = [HIGGSFIELD_PACKAGE]
    if args.with_codex:
        packages.append(CODEX_PACKAGE)
    directory = ROOT / ".tools"
    try:
        subprocess.run(
            [
                npm,
                "install",
                "--prefix",
                str(directory),
                "--no-audit",
                "--no-fund",
                "--save-exact",
                *packages,
            ],
            check=True,
            timeout=300,
        )
        print(Higgsfield().version())
        if args.with_codex:
            subprocess.run([executable("codex"), "--version"], check=True, timeout=20)
        print(ffmpeg("-version", timeout=20).splitlines()[0])
    except (StudioError, OSError, subprocess.SubprocessError) as exc:
        print(f"Tool setup could not finish: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
