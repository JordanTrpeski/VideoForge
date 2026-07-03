# VideoForge — Fresh-Machine Setup

This file is what you read the first time you clone VideoForge onto a new
computer. It gets you from an empty checkout to a working local pipeline.

## 1. Install Python 3.12

VideoForge is **pinned to Python 3.12**. It does not work on 3.13 or 3.15
because Kokoro (the local TTS provider) pulls in `numpy==1.26.4`, which has
no prebuilt wheels for Python 3.13+ on Windows.

The last 3.12.x with a Windows installer at time of writing is **3.12.10**.
Later 3.12 point releases (3.12.11+) are source-only security patches and are
not needed for VideoForge.

### Windows

```powershell
winget install --id Python.Python.3.12
```

Or download the installer from
https://www.python.org/downloads/release/python-31210/ and run it with
"Install launcher for all users" checked.

Verify:

```powershell
py -3.12 --version    # expect Python 3.12.10
py -0                 # expect 3.12 to appear in the list
```

### macOS / Linux

Use `pyenv`, `brew install python@3.12`, or your distro's `python3.12`
package. Verify with `python3.12 --version`.

## 2. Install ffmpeg

`modules/assembly_engine.py` and `pydub` both need `ffmpeg` and `ffprobe` on
`PATH`. Download from https://ffmpeg.org/download.html and add the `bin/`
folder to `PATH`. Verify with `ffmpeg -version`.

## 3. Bootstrap the project

From the repo root:

```bash
python setup.py
```

That script:

- Confirms Python 3.12 is reachable via the `py` launcher (Windows) or
  `python3.12` (Unix)
- Creates `venv312/` at the repo root
- Installs everything in `requirements.txt`
- Verifies the critical packages import (kokoro, anthropic,
  google-api-python-client, praw, flask, numpy, soundfile)
- Writes a `.env.example` template if `.env` doesn't exist

The first run takes several minutes because Kokoro pulls in torch, spacy, and
huggingface_hub. Subsequent runs are idempotent and much faster.

## 4. Activate the venv

Every terminal that touches VideoForge Python must activate the venv first:

```bash
# Windows PowerShell / cmd
venv312\Scripts\activate

# Mac / Linux
source venv312/bin/activate
```

You'll know it worked when your prompt shows `(venv312)`.

## 5. Fill in `.env`

Copy `.env.example` to `.env` and fill in whatever keys you actually need for
the channels you plan to run. `ANTHROPIC_API_KEY` is required; the rest are
optional and skip cleanly when missing.

Key groups:

| Group          | Variables                                                    |
|----------------|--------------------------------------------------------------|
| Claude         | `ANTHROPIC_API_KEY`                                          |
| Voice          | `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, `OPENAI_API_KEY`|
| Images         | `LEONARDO_API_KEY`, `PEXELS_API_KEY`                         |
| Reddit         | `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT` |
| YouTube        | `YOUTUBE_CLIENT_SECRETS_FILE`                                |
| TikTok         | `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`, `TIKTOK_ACCESS_TOKEN` |
| Cloudflare R2  | `R2_ACCOUNT_ID`, `R2_ACCESS_KEY`, `R2_SECRET`, `R2_BUCKET`   |
| Flask          | `FLASK_SECRET_KEY`, `FLASK_PORT`                             |
| DB sync        | `VIDEOFORGE_DB_PATH`                                         |

`VIDEOFORGE_DB_PATH` is the Phase 11.v1.A cross-device hook — set it to a
Dropbox or Drive path to share `videoforge.db` across machines. Leave blank
to use the local `videoforge.db` in the repo root.

Per-channel OAuth token JSON belongs in `channels/<slug>/`, never committed.

## 6. Smoke test

```bash
python main.py test-connections
```

Should report Claude green and everything else you left blank as skipped
(not errored).

To confirm the voice pipeline works end-to-end without hitting the DB, run a
5-second Kokoro synth directly:

```bash
python -c "import json; from modules.voice_engine import _tts_kokoro; \
  c = json.load(open('config.json')); c.setdefault('voice',{})['kokoro_voice']='af_heart'; \
  open('kokoro_smoke.mp3','wb').write(_tts_kokoro('smoke test','t',c,'SMOKE'))"
```

The first Kokoro call downloads the Kokoro-82M model (~330 MB) and
`en_core_web_sm` spacy model (~13 MB) into your local HuggingFace cache. Give
it a minute.

## 7. Launch the dashboard

```bash
python app.py
```

Then open http://localhost:5000.

## Troubleshooting

- **`py -3.12` says "no suitable Python runtime found"** — the winget install
  triggered a UAC prompt that was cancelled. Retry with `--scope user` or
  rerun the installer manually.
- **`setup.py` fails during pip install of numpy or torch** — you're not on
  Python 3.12. Re-check with `venv312\Scripts\python.exe --version`. If it's
  wrong, delete `venv312/` and re-run `setup.py`.
- **Kokoro import fails** — `venv312` was created with the wrong Python
  version. Delete and recreate.
- **ffmpeg errors from moviepy or pydub** — `ffmpeg`/`ffprobe` not on `PATH`.
  Reopen the terminal after installing them.
