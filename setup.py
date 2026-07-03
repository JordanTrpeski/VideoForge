"""
setup.py
========
One-shot environment bootstrapper for VideoForge.

Creates a Python 3.12 virtualenv (venv312/), installs requirements.txt into
it, verifies critical packages import, and drops a .env.example next to the
project if no .env is present yet.

Usage:  python setup.py            (or:  py -3.12 setup.py  on Windows)

Idempotent — safe to run twice. Skips work already done. Not the same thing
as a setuptools packaging script; VideoForge is not a distributable package.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / "venv312"
REQUIREMENTS = ROOT / "requirements.txt"
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"

IS_WINDOWS = platform.system() == "Windows"
VENV_PY = VENV_DIR / ("Scripts" if IS_WINDOWS else "bin") / ("python.exe" if IS_WINDOWS else "python")
ACTIVATE_HINT = (
    r"venv312\Scripts\activate" if IS_WINDOWS else "source venv312/bin/activate"
)

CRITICAL_IMPORTS = [
    ("kokoro", "from kokoro import KPipeline"),
    ("anthropic", "import anthropic"),
    ("google-api-python-client", "from googleapiclient.discovery import build"),
    ("praw", "import praw"),
    ("flask", "import flask"),
    ("numpy", "import numpy"),
    ("soundfile", "import soundfile"),
]

ENV_TEMPLATE = """# VideoForge — API keys and runtime config
# Fill in the values, never commit this file.

# Anthropic Claude (required — script + metadata generation)
ANTHROPIC_API_KEY=

# ElevenLabs (optional — cloud TTS provider)
ELEVENLABS_API_KEY=
ELEVENLABS_VOICE_ID=

# OpenAI (optional — TTS provider tts-1)
OPENAI_API_KEY=

# Leonardo.AI (Phase 4 — image generation)
LEONARDO_API_KEY=

# Pexels (Phase 4 — stock image fallback)
PEXELS_API_KEY=

# YouTube Data API v3 (Phase 8)
YOUTUBE_CLIENT_SECRETS_FILE=client_secrets.json

# TikTok Content Posting API (Phase 8)
TIKTOK_CLIENT_KEY=
TIKTOK_CLIENT_SECRET=
TIKTOK_ACCESS_TOKEN=

# Reddit (Phase 15 — Reddit stories bank)
REDDIT_CLIENT_ID=
REDDIT_CLIENT_SECRET=
REDDIT_USER_AGENT=

# Flask dashboard
FLASK_SECRET_KEY=changethis
FLASK_PORT=5000

# Phase 11.v1.A — cross-device DB sync (leave blank for local videoforge.db)
VIDEOFORGE_DB_PATH=
"""


def log(msg: str) -> None:
    print(f"[setup] {msg}")


def fail(msg: str, code: int = 1) -> None:
    print(f"[setup] ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def find_python_312() -> list[str]:
    """
    Return the argv prefix that launches Python 3.12, or exit with instructions.

    Prefers the Windows py launcher because it's the standard way to select an
    interpreter version on Windows. Falls back to a discoverable python3.12 on
    other platforms.
    """
    if IS_WINDOWS:
        py = shutil.which("py")
        if py:
            try:
                out = subprocess.run(
                    [py, "-3.12", "--version"],
                    capture_output=True, text=True, check=False,
                )
                if out.returncode == 0 and "3.12" in (out.stdout + out.stderr):
                    return [py, "-3.12"]
            except OSError:
                pass
        fail(
            "Python 3.12 not found via the py launcher.\n"
            "  Install it with:  winget install --id Python.Python.3.12\n"
            "  Or download from: https://www.python.org/downloads/release/python-31210/\n"
            "  Then re-run:      python setup.py"
        )

    for name in ("python3.12", "python3"):
        exe = shutil.which(name)
        if not exe:
            continue
        try:
            out = subprocess.run(
                [exe, "--version"], capture_output=True, text=True, check=False,
            )
            if out.returncode == 0 and "3.12" in (out.stdout + out.stderr):
                return [exe]
        except OSError:
            continue

    fail(
        "Python 3.12 not found on PATH.\n"
        "  Install python3.12 via your package manager, then re-run: python setup.py"
    )
    return []  # unreachable


def create_venv(py_argv: list[str]) -> None:
    if VENV_PY.exists():
        log(f"venv already exists at {VENV_DIR} — skipping creation.")
        return
    log(f"Creating venv at {VENV_DIR} with {' '.join(py_argv)} ...")
    subprocess.run(py_argv + ["-m", "venv", str(VENV_DIR)], check=True)
    if not VENV_PY.exists():
        fail(f"venv creation appeared to succeed but {VENV_PY} is missing.")


def pip_install() -> None:
    if not REQUIREMENTS.exists():
        fail(f"{REQUIREMENTS} not found — cannot install dependencies.")
    log("Upgrading pip inside venv ...")
    subprocess.run(
        [str(VENV_PY), "-m", "pip", "install", "--upgrade", "pip"], check=True,
    )
    log("Installing requirements.txt (this can take several minutes on first run) ...")
    subprocess.run(
        [str(VENV_PY), "-m", "pip", "install", "-r", str(REQUIREMENTS)], check=True,
    )


def verify_imports() -> list[str]:
    log("Verifying critical package imports ...")
    failed: list[str] = []
    for name, stmt in CRITICAL_IMPORTS:
        result = subprocess.run(
            [str(VENV_PY), "-c", stmt],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            log(f"  OK  {name}")
        else:
            failed.append(name)
            log(f"  FAIL  {name}")
            err = (result.stderr or result.stdout).strip().splitlines()
            for line in err[-3:]:
                log(f"        {line}")
    return failed


def ensure_env_example() -> str:
    """Return a one-word status: created / exists / env-present."""
    if ENV_FILE.exists():
        return "env-present"
    if ENV_EXAMPLE.exists():
        return "exists"
    ENV_EXAMPLE.write_text(ENV_TEMPLATE, encoding="utf-8")
    return "created"


def print_summary(failed: list[str], env_status: str) -> None:
    print()
    print("=" * 60)
    print("VideoForge setup summary")
    print("=" * 60)
    print(f"venv:      {VENV_DIR}")
    print(f"activate:  {ACTIVATE_HINT}")
    print(f"python:    {VENV_PY}")

    if failed:
        print()
        print("Import checks FAILED for:")
        for name in failed:
            print(f"  - {name}")
        print("Fix by running:  pip install --force-reinstall <package>")

    print()
    print("Next steps:")
    if env_status == "created":
        print(f"  1. Fill in API keys in {ENV_EXAMPLE.name}, then rename to .env")
    elif env_status == "exists":
        print(f"  1. {ENV_EXAMPLE.name} already exists — copy to .env and fill in keys")
    else:
        print("  1. .env is already present — verify keys are current")
    print(f"  2. Activate the venv:   {ACTIVATE_HINT}")
    print("  3. Install ffmpeg on this machine (see requirements.txt note)")
    print("  4. Run the dashboard:   python app.py")
    print()


def main() -> int:
    py_argv = find_python_312()
    log(f"Using Python 3.12 via: {' '.join(py_argv)}")
    create_venv(py_argv)
    pip_install()
    failed = verify_imports()
    env_status = ensure_env_example()
    print_summary(failed, env_status)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
