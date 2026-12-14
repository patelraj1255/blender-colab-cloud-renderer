# Blender Colab Cloud Renderer

Offload heavy Blender animation rendering from any local PC (including low-end laptops) to **Google Colab GPUs** via **Google Drive** and **FFmpeg**, while keeping your local Blender workflow clean and untouched.

---

## Table of Contents
1. [What You Must Bring vs. What to Change (And Where)](#what-you-must-bring-vs-what-to-change-and-where)
2. [Architecture & How It Works](#architecture--how-it-works)
3. [Repository Structure & Auto-Generated Files](#repository-structure--auto-generated-files)
4. [Prerequisites](#prerequisites)
5. [Step-by-Step First-Time Setup](#step-by-step-first-time-setup)
6. [Preparing Your Blender Scene (Checklist)](#preparing-your-blender-scene-checklist)
7. [Usage: Step-by-Step Render Workflow](#usage-step-by-step-render-workflow)
8. [Complete CLI Command Reference](#complete-cli-command-reference)
9. [Google Colab Notebook Parameters Explained](#google-colab-notebook-parameters-explained)
10. [Video Quality Guide (Increase or Decrease Quality)](#video-quality-guide-increase-or-decrease-quality)
11. [Configuration Reference (`render_config.json`)](#configuration-reference-render_configjson)
12. [Using with Any Blender MCP (or No MCP at All)](#using-with-any-blender-mcp-or-no-mcp-at-all)
13. [Low-End PC Tips](#low-end-pc-tips)
14. [Running Tests](#running-tests)
15. [Troubleshooting](#troubleshooting)
16. [Frequently Asked Questions (FAQ)](#frequently-asked-questions-faq)
17. [License](#license)

---

## What You Must Bring vs. What to Change (And Where)

Read this quick checklist before starting so there is zero guesswork.

### 1. What You Must Bring / Install Yourself (Not Included in This Repo)
| Item | Why You Need It |
| --- | --- |
| **Blender** (`3.x` / `4.x` / `5.x`) | Saves `.blend` scenes & runs lightweight background asset packaging locally (Colab auto-downloads the matching Linux version) |
| **Python 3.10+** + `pip install -r requirements.txt` | Runs local packaging, validation, Google Drive upload, monitoring, and encoding scripts |
| **FFmpeg & FFprobe** (`winget install Gyan.FFmpeg` / `brew` / `apt`) | Verifies and encodes final MP4 locally if needed |
| **Google Account** (Drive storage + Colab access) | Stores project files/frames on Google Drive and runs GPU rendering on Google Colab |
| **Your own OAuth Client JSON** (`google_oauth_client.json`) | Required by Google Drive API (kept private per user; **never** included in public repos) |
| **Your `.blend` file** | With at least one active camera and baked simulations (if using physics/particles) |

### 2. What You Need to Change & Exact File Locations

#### Required (1 File You Must Add)
- **Where**: `blender_cloud_renderer/config/google_oauth_client.json`
- **What to do**: Download your Desktop App OAuth JSON from Google Cloud Console (see [Step 3](#step-3-create-google-drive-oauth-credentials-one-time-setup)) and save it at that exact path.

#### Optional Changes (Only Edit If Your Setup or Preferences Differ)
- **Where**: [`blender_cloud_renderer/config/render_config.json`](blender_cloud_renderer/config/render_config.json)
  - `local.blender_executable` / `local.ffmpeg_executable` / `local.ffprobe_executable` → **Only change** if Blender or FFmpeg is installed in a custom location and not on `PATH` (standard Blender folders auto-detect).
  - `local.min_free_disk_mb_workspace` → **Only change** (e.g. `1024` → `512`) if your local drive has limited free space.
  - `render_defaults.preserve_project_settings` / `presets` / `video_encoding.crf` → **Only change** if you want different default resolution, FPS, or MP4 compression quality.
  - `google_drive.auth_mode` → **Only change** from `"oauth_desktop"` to `"service_account"` if using a Google Service Account (`config/google_service_account.json`).
  - `colab.batch_size` → Default `5`; change if you want larger or smaller frame checkpoint batches.
- **Where**: Google Colab UI — Cell 1 of [`Blender_Cloud_Renderer.ipynb`](blender_cloud_renderer/colab/Blender_Cloud_Renderer.ipynb) (no code edit needed, just dropdown/input fields)
  - `PROJECT_ID` → Keep `"LATEST"` or change to `"Project_001"` etc.
  - `CYCLES_BACKEND_PREF` → `"AUTO"` (default), `"CUDA"`, or `"OPTIX"`.
  - `ALLOW_CPU_FALLBACK` → Change to `True` only if you want to allow CPU rendering when no GPU runtime is attached.
  - *(Optional Cell 7 code)* → Only edit `"-crf", "16"` / `"-preset", "slow"` if you want custom FFmpeg MP4 compression directly inside Colab.

### 3. What You Should NOT Change or Manually Create
- **Do NOT edit** `scripts/*.py` or `templates/project_template.json`.
- **Do NOT set** `local.allow_local_render` to `true` (safety lock preventing heavy renders on your local PC).
- **Do NOT manually create** `google_token.json`, `project_registry.json`, `staging/`, or `logs/` — all of these are generated automatically.

---

## Architecture & How It Works

```text
LOCAL PC (Lightweight Only — No Heavy Rendering)
  Blender (.blend + textures/caches/audio/linked libraries)
        │
        ▼
  blender_export.py + project_validator.py
  (Non-rendering background export: packs resources, copies external assets,
   validates camera/settings/dependencies, generates SHA-256 manifest)
        │
        ▼
  drive_transfer.py (Official Google OAuth 2.0 → Google Drive API v3)
        │
        ▼
CLOUD (Google Drive + Google Colab GPU)
  Google Drive/Blender_Cloud_Rendering/Project_NNN/
    ├── source/   (self-contained .blend + internal blendcache if any)
    ├── assets/   (UDIMs, image sequences, fonts, audio, caches, linked .blend libs)
    ├── frames/   (validated PNG checkpoints: frame_000001.png ...)
    ├── output/   (verified final_video.mp4)
    └── logs/     (colab_status.json, render_colab.log, recovery_plan.json, corrupted/)
        │
        ▼
  colab/Blender_Cloud_Renderer.ipynb (One reusable notebook for ALL projects)
    1. Mounts Google Drive & verifies SHA-256 of every uploaded file
    2. Checks NVIDIA GPU, system RAM & disk space (refuses silent CPU downgrade)
    3. Auto-downloads matching official Linux Blender (3.x / 4.x / 5.x)
    4. Probes Cycles (OPTIX / CUDA) or EEVEE headless compatibility before rendering
    5. Renders in smart batches (default 5 frames/batch) with GPU denoising
    6. Validates PNGs, encodes H.264 MP4 with FFmpeg, verifies via ffprobe
```

### Core Guarantees
- **Zero Local GPU Stress**: `local.allow_local_render` is locked to `false` — never falls back to local Cycles/animation rendering.
- **Automatic Blender Version Matching**: Colab reads `source_blend.blender_version` from `project_manifest.json` and installs the matching official Linux release from `download.blender.org/release/`.
- **Non-Destructive Exports**: Your original `.blend` file is never overwritten; packaging happens on an isolated staging copy.
- **Smart Interruption Recovery**: Every batch checkpoints validated PNG frames to Google Drive. If Colab disconnects mid-render, re-running the notebook skips valid frames, quarantines corrupted frames to `logs/corrupted/`, and resumes from the first missing frame.
- **Strict Final Verification**: `video_encoder.py` and Colab Cell 7 never report success until `ffprobe` verifies codec (`h264`), pixel format (`yuv420p`), dimensions, frame count, and duration. Source PNG frames are **never** deleted automatically.

---

## Repository Structure & Auto-Generated Files

```text
blender-colab-cloud-renderer/
├── .gitignore
├── LICENSE
├── README.md
├── requirements.txt
└── blender_cloud_renderer/
    ├── config/
    │   ├── render_config.json                 # Main configuration (portable defaults)
    │   └── google_oauth_client.example.json   # Reference template (not real secrets)
    ├── scripts/
    │   ├── __init__.py
    │   ├── common.py                          # Config, atomic JSON, SHA-256, tool auto-detection
    │   ├── blender_export.py                  # Scene inspector & universal dependency packager
    │   ├── project_validator.py               # Pre-upload validation (camera, hashes, deps)
    │   ├── drive_transfer.py                  # Google Drive API v3 auth, chunked upload/download
    │   ├── render_manager.py                  # Main unified CLI orchestrator
    │   ├── render_monitor.py                  # Local & Drive progress/ETA/frame monitor
    │   ├── render_recovery.py                 # Corrupted frame quarantine & resume batch planner
    │   └── video_encoder.py                   # Strict PNG validator, FFmpeg encoder, ffprobe verifier
    ├── colab/
    │   └── Blender_Cloud_Renderer.ipynb       # Single reusable Colab notebook for all projects
    ├── templates/
    │   └── project_template.json              # Schema template for project_manifest.json
    ├── tests/                                 # Automated pytest test suite (14 tests)
    └── logs/
        └── .gitkeep
```

### Files Created Automatically at Runtime (You Do NOT Create These Manually)
When you clone this repo, the files below will **not** exist initially (they are excluded by `.gitignore` for security and portability) and are generated automatically when you run commands:
- `blender_cloud_renderer/config/google_token.json` — Created automatically the first time you run `auth-check` and sign in via browser.
- `blender_cloud_renderer/config/project_registry.json` — Created automatically on your first `prepare` or `submit` run (`Project_001`, `Project_002`, ...).
- `blender_cloud_renderer/staging/Project_NNN/` — Created automatically during packaging with `source/`, `assets/`, `frames/`, `output/`, `logs/`.
- `blender_cloud_renderer/logs/*.log` — Created automatically during exports/uploads/encoding.

> **The ONLY file you must create manually** is `blender_cloud_renderer/config/google_oauth_client.json` (Step 3 below).

---

## Prerequisites

1. **Blender** (3.x, 4.x, or 5.x official release) installed locally.
   - Auto-detected on `PATH` and standard folders (`C:\Program Files\Blender Foundation\Blender *` on Windows, `/Applications/Blender.app` on macOS, `/usr/bin/blender` on Linux).
2. **Python 3.10+** (`python --version`). On Windows, check **"Add python.exe to PATH"** during installation.
3. **FFmpeg & FFprobe** installed on `PATH` (verify with `ffmpeg -version` and `ffprobe -version`):
   - **Windows**: `winget install Gyan.FFmpeg` (then restart your terminal)
   - **macOS**: `brew install ffmpeg`
   - **Linux (Debian/Ubuntu)**: `sudo apt-get update && sudo apt-get install -y ffmpeg`
4. **Google Account** with enough Google Drive free space and access to [Google Colab](https://colab.research.google.com/).

---

## Step-by-Step First-Time Setup

### Step 1: Clone Repository & Install Python Packages

```bash
git clone https://github.com/patelraj1255/blender-colab-cloud-renderer.git
cd blender-colab-cloud-renderer
pip install --no-cache-dir -r requirements.txt
```

### Step 2: Check Tool Paths (Usually Automatic)

[`blender_cloud_renderer/config/render_config.json`](blender_cloud_renderer/config/render_config.json) defaults to `"blender"`, `"ffmpeg"`, and `"ffprobe"` and auto-scans standard Blender install paths.

Only edit `local` in `render_config.json` if Blender or FFmpeg is installed in a custom directory and not on `PATH`:

```json
  "local": {
    "blender_executable": "C:\\Program Files\\Blender Foundation\\Blender 5.3\\blender.exe",
    "ffmpeg_executable": "ffmpeg",
    "ffprobe_executable": "ffprobe",
    "allow_local_render": false
  }
```
You can also override tool paths per session with environment variables `BLENDER_EXECUTABLE`, `FFMPEG_EXECUTABLE`, and `FFPROBE_EXECUTABLE`.

### Step 3: Create Google Drive OAuth Credentials (One-Time Setup)

> **Security Note**: This tool **never** asks for your Google password. Never share or commit `google_oauth_client.json` or `google_token.json`.

1. Open [Google Cloud Console](https://console.cloud.google.com/) and sign in with your Google account.
2. Click the project selector at the top → **New Project** (e.g. `BlenderCloudRender`) → **Create** → select that project.
3. Go to **APIs & Services → Library**, search for **Google Drive API**, and click **Enable**.
4. Go to **Google Auth platform** (or **APIs & Services → OAuth consent screen**):
   - Choose **External** → **Next**.
   - Enter an **App name** (e.g. `Blender Cloud Renderer`) and your **email** → **Next / Save**.
   - Accept the policy → **Create**.
   - **IMPORTANT**: Open **Audience** in the left menu → scroll to **Test users** → click **+ Add users** → enter **your own Gmail address** → **Save**. *(Without adding yourself as a test user, Google will show `Error 403: access_denied` during login.)*
5. Go to **Clients** (or **APIs & Services → Credentials**) → click **+ Create client** (or **+ Create Credentials → OAuth client ID**):
   - **Application type**: **Desktop app**
   - **Name**: `Desktop client 1` (leave AI-agent checkbox unchecked if shown)
   - Click **Create** → **Download JSON**.
6. Rename the downloaded file (`client_secret_...json`) and save it exactly here:
   ```text
   blender_cloud_renderer/config/google_oauth_client.json
   ```
   *(See [`google_oauth_client.example.json`](blender_cloud_renderer/config/google_oauth_client.example.json) for the expected JSON structure.)*

*(Alternative for headless servers: set `"auth_mode": "service_account"` in `render_config.json` and place your service account key at `blender_cloud_renderer/config/google_service_account.json`, sharing your target Drive folder with that service account email.)*

### Step 4: Authorize Google Drive Once

Run in your terminal:

```bash
python blender_cloud_renderer/scripts/render_manager.py auth-check
```

1. Your browser will open Google Sign-In (or click the URL printed in the terminal).
2. Select your Gmail account.
3. If you see **"Google hasn't verified this app"**, click **Continue** (or **Advanced → Go to ...**).
4. Grant Google Drive access (**Continue / Allow**).
5. The terminal will print your account name and available Drive storage quota, and save `blender_cloud_renderer/config/google_token.json` for future runs.

---

## Preparing Your Blender Scene (Checklist)

Before submitting a `.blend` file:
1. **Save your `.blend` file** (`Ctrl+S` in Blender).
2. **Active Camera required**: Make sure your scene has an active camera (`Scene Properties → Camera`). `project_validator.py` blocks uploads without an active camera.
3. **Bake Physics / Simulations**: If you use Particle Systems, Cloth, Soft Body, Fluid/Smoke (Mantaflow), or Geometry Nodes Simulation/Bake nodes, **bake them to disk before submitting** so every Colab batch produces deterministic frames.
4. **External Assets**: External textures, UDIM tiles, image sequences, fonts, sounds, movies, OpenVDB `.vdb` volumes, Alembic/USD caches, and linked `.blend` libraries are automatically packed or copied into `assets/`. If any file is missing on disk, validation stops and reports the exact missing file instead of silently rendering pink textures.
5. **Audio**:
   - Audio strips in Blender's Video Sequence Editor (VSE) are automatically exported as `assets/audio/vse_mixdown.wav`.
   - Or supply an external track using `--audio "path/to/audio.wav"`.

---

## Usage: Step-by-Step Render Workflow

### Step 1: Submit Your `.blend` Project to Google Drive

```bash
# Default: preserve your .blend file's resolution, FPS, frame range, engine & samples
python blender_cloud_renderer/scripts/render_manager.py submit --blend "path/to/your_scene.blend"

# Or override to 1080p @ 60 FPS
python blender_cloud_renderer/scripts/render_manager.py submit --blend "path/to/your_scene.blend" --1080p60
```

What happens automatically:
- Allocates a unique sequential ID (`Project_001`, `Project_002`, ...) so previous projects are never overwritten.
- Packages `.blend` + assets into `blender_cloud_renderer/staging/Project_NNN/`.
- Validates camera, settings, dependencies, and SHA-256 hashes.
- Uploads the package and `Blender_Cloud_Renderer.ipynb` to `Google Drive/Blender_Cloud_Rendering/`.
- Prints a direct **`colab_notebook_url`** (`https://colab.research.google.com/drive/...`).

### Step 2: Run the Reusable Colab Notebook

1. Open the printed `https://colab.research.google.com/drive/...` link.
2. In Colab's top menu, set a GPU runtime: **Runtime → Change runtime type → T4 GPU** (or L4 / A100 GPU) → **Save**.
3. Leave `PROJECT_ID = "LATEST"` (or type e.g. `"Project_001"` to re-run/resume an older project).
4. Click **Runtime → Run all**.
5. When prompted **"Permit this notebook to access your Google Drive files?"**, click **Connect to Google Drive → Allow**.

Colab will:
- Verify every uploaded file's SHA-256 hash.
- Detect GPU & VRAM and install the matching official Linux Blender version inside Colab (`/content/blender/`).
- Run a fast 16×16 GPU/engine probe (`OPTIX` with 45s timeout → `CUDA` fallback, or `EEVEE` headless check).
- Render in 5-frame checkpoints with live stdout progress and upload validated PNGs to Drive after every batch.
- Encode & `ffprobe`-verify `Google Drive/Blender_Cloud_Rendering/Project_NNN/output/final_video.mp4`.

### Step 3: Monitor Progress or Verify/Download Locally

```bash
# Check live Drive render progress, GPU, completed frames & ETA
python blender_cloud_renderer/scripts/render_manager.py status --project Project_001 --source drive

# Download and ffprobe-verify the final MP4 (or encode locally from Drive PNGs if needed)
python blender_cloud_renderer/scripts/render_manager.py encode --project Project_001 --source drive
```

Verified outputs are saved at:
- **Google Drive**: `Google Drive/Blender_Cloud_Rendering/Project_NNN/output/final_video.mp4`
- **Local Verified Copy**: `blender_cloud_renderer/staging/Project_NNN/output/final_video.mp4`
- **Source PNG Frames**: Preserved safely in `Google Drive/Blender_Cloud_Rendering/Project_NNN/frames/`

---

## Complete CLI Command Reference

All commands run from the repo root via `python blender_cloud_renderer/scripts/render_manager.py <command>`:

| Command | Purpose | Common Flags |
| --- | --- | --- |
| `auth-check` | Verify Google OAuth login & check Drive free storage | `--config` |
| `mcp-snippet` | Print non-destructive `bpy` inspection + save snippet | `--save-untitled-to` |
| `prepare` | Package & validate locally without uploading | `--blend` (required), `--project-id`, `--allow-missing-deps`, plus render overrides |
| `upload` | Upload an already-prepared `Project_NNN` to Drive | `--project` (required), `--no-notebook`, `--allow-missing-deps` |
| `submit` | One-command `prepare` + `validate` + `upload` | `--blend` (required), `--dry-run`, `--no-notebook`, `--allow-missing-deps`, plus render overrides |
| `status` | Inspect render progress, missing/corrupt frames & GPU info | `--project` (required), `--source drive\|local` |
| `recover` | Quarantine corrupt frames & build batch resume plan | `--project` (required), `--source drive\|local`, `--batch-size` |
| `encode` | Download/verify Drive MP4 or encode from verified PNG frames | `--project` (required), `--source drive\|local`, `--fps`, `--audio` |

---

## Google Colab Notebook Parameters Explained

In **Cell 1** (`1. Cloud Render Configuration`) of [`Blender_Cloud_Renderer.ipynb`](blender_cloud_renderer/colab/Blender_Cloud_Renderer.ipynb):

| Parameter | Default | Meaning |
| --- | --- | --- |
| `DRIVE_ROOT` | `/content/drive/MyDrive/Blender_Cloud_Rendering` | Root Google Drive folder containing `Project_NNN` folders |
| `PROJECT_ID` | `LATEST` | `"LATEST"` picks the highest `Project_NNN` with a manifest, or set e.g. `"Project_001"` |
| `BATCH_SIZE_OVERRIDE` | `0` | `0` uses manifest setting (`5` frames/batch); set `> 0` to override |
| `CYCLES_BACKEND_PREF` | `AUTO` | `AUTO` tries `OPTIX` (45s probe timeout) then `CUDA`; or force `CUDA` / `OPTIX` |
| `ALLOW_CPU_FALLBACK` | `False` | Safety lock: stops if no GPU is found unless you explicitly set `True` |
| `AUTO_ENCODE_MP4` | `True` | Validates 100% of frames and runs FFmpeg + `ffprobe` in Cell 7 |
| `FORCE_REENCODE_ONLY` | `False` | Skips rendering in Cell 6 and goes straight to Cell 7 MP4 encoding |
| `MIN_VALID_PNG_BYTES` | `512` | Minimum byte threshold when scanning PNG frames for truncation |

---

## Video Quality Guide (Increase or Decrease Quality)

### What Happens by Default?
When you run `submit --blend "scene.blend"` with **no quality flags**:
- Because `"preserve_project_settings": true` in `render_config.json`, your `.blend` file's **Resolution, FPS, Frame Range, Engine (`CYCLES`/`BLENDER_EEVEE`), and Samples** are preserved untouched.
- Intermediate frames are always rendered as lossless **`PNG`** (`RGBA`, `8-bit`), and the final output is **`H.264 MP4`** (`libx264`, `yuv420p`, `crf: 16`, `preset: slow`, `aac 192k`).
- Passing `--use-default-profile` (or setting `"preserve_project_settings": false`) applies the `1080p60` profile (`1920x1080`, `100%`, `60 FPS`).

### A. Built-In Quality Presets (`--1080p60`, `--4k`, `--preset <name>`)

| Flag | Resolution | FPS | Best For |
| --- | --- | --- | --- |
| *(no flag)* | From `.blend` | From `.blend` | Preserves your exact Blender scene settings |
| `--preset 720p30` | `1280x720` | `30` | Fast draft / low file size |
| `--preset 1080p24` | `1920x1080` | `24` | Cinematic 1080p |
| `--1080p60` | `1920x1080` | `60` | Smooth Full HD 60 FPS |
| `--preset 1440p60` | `2560x1440` | `60` | Crisp 2K (faster than 4K) |
| `--preset reels1080` | `1080x1920` | `60` | Vertical 9:16 Reels / Shorts |
| `--preset 4k30` | `3840x2160` | `30` | Ultra HD 4K @ 30 FPS |
| `--4k` | `3840x2160` | `60` | Ultra HD 4K @ 60 FPS |

You can add your own custom presets under `"render_defaults": { "presets": { ... } }` in `render_config.json`.

### B. Increase or Decrease Quality via CLI Flags

- **Decrease quality (fast test render / lower Colab GPU time)**:
  ```bash
  # Half-resolution (50% of 720p) + 16 Cycles samples + frames 1..30
  python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --preset 720p30 --res-pct 50 --samples 16 --frame-start 1 --frame-end 30
  ```
- **Increase quality (sharper image, cleaner shadows/reflections)**:
  ```bash
  # Full 4K @ 100% scale, Cycles 128-256 samples
  python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --4k --res-pct 100 --engine CYCLES --samples 128
  ```
- **Important FPS Note**: Overriding `--fps` (e.g. from `24` in your `.blend` to `60`) changes playback speed unless your animation was authored at that FPS or you pass `--retime-to-fps`.
- **All override flags**: `--res-x`, `--res-y`, `--res-pct`, `--fps`, `--retime-to-fps`, `--frame-start`, `--frame-end`, `--frame-step`, `--engine` (`CYCLES` / `BLENDER_EEVEE`), `--samples`, `--scene`, `--audio`.

### C. MP4 Compression & Color Depth (`render_config.json` & Re-Encoding)

In `blender_cloud_renderer/config/render_config.json`:
- **`render_defaults.default_profile.color_depth`**: `"8"` (standard) or `"16"` (16-bit PNGs to reduce gradient banding).
- **`render_defaults.video_encoding.crf`**:
  - `12–14` = Mastering / near-lossless (largest MP4 file)
  - `16` *(default)* = Visually lossless, YouTube-ready
  - `18–20` = High quality, noticeably smaller file size
  - `23` = Standard web/mobile compression
- **`render_defaults.video_encoding.preset`**: `"medium"` (faster), `"slow"` *(default)*, `"veryslow"` (best compression).
- **`render_defaults.video_encoding.audio_bitrate`**: `"192k"` *(default)* or `"320k"`.

> **Tip — Change MP4 quality WITHOUT re-rendering 3D frames:**
> Because source PNG frames are never deleted automatically, you can edit `crf` / `preset` in `render_config.json` and re-encode locally in seconds (`python blender_cloud_renderer/scripts/video_encoder.py --project-dir blender_cloud_renderer/staging/Project_001`). Note: Colab Cell 7 defaults to `-crf 16 -preset slow`; edit Cell 7 directly if you want a different CRF inside Colab itself.

---

## Configuration Reference (`render_config.json`)

| Section / Key | Default | Description |
| --- | --- | --- |
| `local.blender_executable` | `"blender"` | Path or command for local Blender (auto-scans standard dirs if `"blender"`) |
| `local.ffmpeg_executable` / `ffprobe_executable` | `"ffmpeg"` / `"ffprobe"` | Paths or commands for FFmpeg & FFprobe |
| `local.allow_local_render` | `false` | Hard safety lock blocking local heavy rendering |
| `local.min_free_disk_mb_workspace` | `1024` | Minimum free MB required in staging workspace |
| `google_drive.root_folder_name` | `"Blender_Cloud_Rendering"` | Top-level Google Drive folder |
| `google_drive.auth_mode` | `"oauth_desktop"` | `"oauth_desktop"` or `"service_account"` |
| `google_drive.chunk_size_mb` | `16` | Resumable upload chunk size in MB |
| `google_drive.max_retries` | `5` | Retry attempts on transient Drive network/HTTP errors |
| `colab.batch_size` | `5` | Frames rendered per Drive checkpoint batch |
| `colab.allow_cpu_fallback_without_prompt` | `false` | Prevents silent CPU fallback when no GPU is attached |

---

## Using with Any Blender MCP (or No MCP at All)

This project does **not** depend on any specific MCP server or AI agent. You can use it either **with an AI agent + any Blender MCP** or **completely standalone without any MCP/AI**.

| Mode | How Scene Is Saved | How Cloud Render Is Triggered | Requirements |
| --- | --- | --- | --- |
| **With AI Agent + Any Blender MCP** | AI agent runs `mcp-snippet` via MCP Python tool (or saves `.blend`) | AI agent runs `render_manager.py submit`, user clicks **Run all** in Colab | Any AI host + any Blender MCP + Python + Blender + FFmpeg |
| **Without MCP (Standalone CLI)** | You press `Ctrl+S` inside Blender UI | You run `render_manager.py submit` in terminal, click **Run all** in Colab | Only Blender + Python + FFmpeg (zero MCP/AI needed) |

---

### Mode A: Using with an AI Agent & Any Blender MCP

Works with `ahujasid/mcp-for-blender` (Antigravity, Claude Desktop, Cursor, Windsurf) **or any other Blender MCP server**.

1. **Keep Your Existing Local MCP Setup Unchanged**:
   - Do **not** install Blender MCP on Google Colab.
   - Do **not** create a second MCP server.
   - Do **not** run heavy Cycles animation rendering inside your local Blender MCP (`allow_local_render: false`).
2. **Build Your Scene Locally with AI + MCP**:
   - Create models, rigs, lighting, materials, and camera animation as usual.
   - When previewing via MCP, prefer instant viewport shading (`material` or `solid`) instead of heavy local Cycles renders.
3. **Save & Inspect Without Changing Scene Look**:
   - Print the safe non-destructive `bpy` save/inspect helper:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py mcp-snippet --save-untitled-to "path/to/scene.blend"
     ```
   - Have your AI agent execute that snippet through your Blender MCP's Python execution tool (e.g., `execute_blender_code` / `execute_code`), **or** if your MCP does not expose Python execution, simply ask it to save the `.blend` file (`Ctrl+S`).
4. **Package, Validate & Upload**:
   - Tell your AI agent **`RENDER CURRENT BLENDER PROJECT ON COLAB`** (or **`Render this Blender project in Google Colab at 1080p 60 FPS`**), or run:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "path/to/scene.blend" --1080p60
     ```
5. **Start Colab & Let Agent Monitor / Verify**:
   - Open the printed `colab_notebook_url` in your browser, select a GPU runtime (`T4`/`L4`/`A100`), leave `PROJECT_ID="LATEST"`, and click **Runtime → Run all** (interactive browser login/Drive mount is always done by you).
   - Afterward, your AI agent (or you) runs:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py status --project Project_001 --source drive
     python blender_cloud_renderer/scripts/render_manager.py encode --project Project_001 --source drive
     ```

---

### Mode B: Using Without Any MCP or AI Agent (Pure Manual + Copy-Paste CLI)

You do **not** need any AI assistant, Antigravity, Claude, or Blender MCP addon. Everything runs with standard Blender + copy-paste terminal commands:

1. **One-Time Setup Check (First Run Only)**
   Make sure dependencies are installed and Google Drive OAuth (`google_oauth_client.json`) is authorized:
   ```bash
   cd blender-colab-cloud-renderer
   pip install --no-cache-dir -r requirements.txt
   python blender_cloud_renderer/scripts/render_manager.py auth-check
   ```

2. **Create & Save Your Scene in Blender**
   - Open Blender normally and create or open your 3D project.
   - Confirm an **Active Camera** is set (`Scene Properties → Camera`).
   - If you use **Particles, Cloth, Fluid, Smoke, or Geometry Nodes Bake**, bake them to disk first.
   - Press **`Ctrl + S`** to save your file (for example: `D:\projects\my_scene.blend`).

3. **(Optional) Dry-Run Check Without Uploading**
   Test packaging, dependency detection, camera check, and SHA-256 validation locally before uploading:
   ```bash
   python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend" --dry-run
   ```

4. **Package, Validate & Upload to Google Drive** (copy whichever quality command you want):
   - **Option 1 — Preserve your exact `.blend` settings (default)**:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend"
     ```
   - **Option 2 — 1080p @ 60 FPS**:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend" --1080p60
     ```
   - **Option 3 — 4K @ 60 FPS**:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend" --4k
     ```
   - **Option 4 — Fast Draft Preview (720p, 50% scale, 16 Cycles samples)**:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend" --preset 720p30 --res-pct 50 --samples 16
     ```
   - **Option 5 — With External Audio Track**:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py submit --blend "D:\projects\my_scene.blend" --1080p60 --audio "D:\projects\music.wav"
     ```

5. **Render on Google Colab GPU**
   - Open the `https://colab.research.google.com/drive/...` link printed in your terminal.
   - Click **Runtime → Change runtime type → T4 GPU** (or L4 / A100 GPU) → **Save**.
   - Keep `PROJECT_ID = "LATEST"` (and `CYCLES_BACKEND_PREF = "AUTO"` or `"CUDA"`).
   - Click **Runtime → Run all**, then click **Connect to Google Drive → Allow** when prompted.

6. **Monitor Live Render Progress from Your PC**
   ```bash
   python blender_cloud_renderer/scripts/render_manager.py status --project Project_001 --source drive
   ```
   *(Replace `Project_001` with `Project_002`, etc. for later projects.)*

7. **If Colab Disconnects Mid-Render (Resume Safely)**
   - Simply re-open the same Colab notebook and click **Runtime → Run all** — valid frames are skipped and rendering resumes from the first missing frame.
   - Optionally inspect missing/corrupted frames and generate a recovery plan from your terminal:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py recover --project Project_001 --source drive
     ```

8. **Verify & Download Your Final MP4**
   - Either download directly from `Google Drive/Blender_Cloud_Rendering/Project_001/output/final_video.mp4`, **or** run locally to verify with `ffprobe` and save a verified copy into `blender_cloud_renderer/staging/Project_001/output/final_video.mp4`:
     ```bash
     python blender_cloud_renderer/scripts/render_manager.py encode --project Project_001 --source drive
     ```
   *(Your original PNG frames stay safely preserved in `Google Drive/Blender_Cloud_Rendering/Project_001/frames/`.)*

---

## Low-End PC Tips

- Local PC never runs 3D animation rendering (`allow_local_render: false`).
- On low-RAM PCs (`4–8 GB`), edit scenes in Blender's **Solid** viewport shading and let Colab handle **Cycles GPU** rendering.
- If your workspace disk has limited free space, lower `local.min_free_disk_mb_workspace` in `render_config.json` (e.g. `512`).
- Each user should keep their own `google_oauth_client.json` and `google_token.json` — never copy `google_token.json` or `project_registry.json` to another person's PC.

---

## Running Tests

```bash
python -m pytest blender_cloud_renderer/tests -v
```

---

## Troubleshooting

- **`Error 403: access_denied` during Google login**: You forgot to add your Gmail under **Google Auth platform → Audience → Test users**. Add it, save, and re-run `auth-check`.
- **`invalid_grant` / Token expired or revoked**: Delete `blender_cloud_renderer/config/google_token.json` and re-run `python blender_cloud_renderer/scripts/render_manager.py auth-check`.
- **`Blender executable not found`**: Install Blender or set its full `blender.exe` path in `render_config.json` (`local.blender_executable`).
- **Colab says `"No NVIDIA GPU detected"`**: Go to **Runtime → Change runtime type → T4 / L4 / A100 GPU → Save**, then re-run.
- **Colab shows `"Warning: you are connected to a GPU runtime, but not utilizing the GPU"`**: Do **not** click *"Change to a standard runtime"*; dismiss with `X`. This appears while `apt-get` or Blender downloads before Cycles begins.
- **EEVEE fails headless initialization in Colab**: Free Colab containers sometimes lack OpenGL/EGL support for headless EEVEE. Re-submit with `--engine CYCLES` for reliable T4/L4/A100 GPU rendering.
- **Colab disconnects mid-render**: Re-open the same Colab notebook and click **Runtime → Run all** with the same `PROJECT_ID` (or `"LATEST"`). Valid frames stay untouched on Drive and rendering resumes from the first missing frame.
- **Missing camera or missing texture error**: `project_validator.py` blocks uploads if no active camera is set or external assets cannot be found on disk — fix those in Blender before uploading.

---

## Frequently Asked Questions (FAQ)

### Q1: How do I set, increase, or decrease video quality?
You can control quality without editing your original `.blend` file using CLI flags or `render_config.json`:
- **Quick presets**:
  - Lower / faster draft: `--preset 720p30` (`1280x720`, 30 FPS)
  - Standard smooth HD: `--1080p60` (`1920x1080`, 60 FPS) or `--preset 1080p24`
  - Sharper 2K: `--preset 1440p60` (`2560x1440`, 60 FPS)
  - Ultra HD 4K: `--4k` (`3840x2160`, 60 FPS) or `--preset 4k30`
- **Decrease quality for fast test previews**:
  ```bash
  python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --preset 720p30 --res-pct 50 --samples 16 --frame-start 1 --frame-end 24
  ```
- **Increase quality for final production**:
  ```bash
  python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --4k --res-pct 100 --engine CYCLES --samples 128
  ```
- **MP4 compression quality (`crf`)**: In `blender_cloud_renderer/config/render_config.json`, change `render_defaults.video_encoding.crf`:
  - `12–14` = mastering / near-lossless (largest file)
  - `16` *(default)* = visually lossless
  - `18–23` = smaller file size for quick sharing
  *(Because PNG frames are never deleted, you can re-encode locally with a different `crf` in seconds using `video_encoder.py` without re-rendering 3D frames.)*

### Q2: What quality and settings are used by default if I pass no flags?
When you run `submit --blend "scene.blend"` with no quality flags:
- `"preserve_project_settings": true` preserves your `.blend` file's exact **resolution, FPS, frame range, engine, and samples**.
- Intermediate frames are always **`PNG`** (`RGBA`, `8-bit`) and final output is **`H.264 MP4`** (`libx264`, `yuv420p`, `crf: 16`, `preset: slow`, `aac 192k`).
- If you pass `--use-default-profile`, it applies `1920x1080`, `100%`, `60 FPS`, `PNG` → `H.264 MP4`.

### Q3: How do I render vertical videos (9:16 for YouTube Shorts / Instagram Reels)?
Use the built-in vertical preset or pass custom dimensions:
```bash
python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --preset reels1080
# Or 4K vertical:
python blender_cloud_renderer/scripts/render_manager.py submit --blend "scene.blend" --res-x 2160 --res-y 3840 --fps 60
```

### Q4: Will this ever run heavy 3D rendering on my low-end laptop/PC?
**No.** `local.allow_local_render` is locked to `false` in `render_config.json`, and `render_manager.py` / `blender_export.py` refuse to run if it is changed to `true`. Local Blender only runs a ~1-second `--background` metadata & asset packaging pass; all rendering happens on Google Colab's GPU.

### Q5: Do I have to install or match the Blender version manually on Google Colab?
**No.** `blender_export.py` records your exact Blender version in `project_manifest.json` (`source_blend.blender_version`). When Colab runs Cell 4, it automatically downloads and extracts the matching official Linux release (`3.x`, `4.x`, or `5.x`) from `download.blender.org/release/` onto Colab's `/content/` disk (it does not use your Google Drive quota or local PC disk).

### Q6: Why are `google_oauth_client.json`, `google_token.json`, `project_registry.json`, `staging/`, and `logs/` missing after cloning from GitHub?
By design (and enforced by `.gitignore`), private credentials and local runtime state are never shipped in the repo:
- **You only create 1 file manually**: `blender_cloud_renderer/config/google_oauth_client.json` (your own Desktop OAuth JSON from Google Cloud Console — see `google_oauth_client.example.json` for format).
- **Created automatically**: `google_token.json` (on `auth-check`), `project_registry.json` (on first `prepare`/`submit`), `staging/Project_NNN/`, and `logs/`.

### Q7: Do I have to use `ahujasid/mcp-for-blender`, or can I use another MCP or no MCP at all?
You can use **any** Blender MCP server or **no MCP at all**. The scripts never import or connect to any MCP server; they work with any saved `.blend` file via standard Blender CLI. If you use a Python-capable MCP, `render_manager.py mcp-snippet` prints a standard `bpy` save/inspect snippet you can run before calling `submit`.

### Q8: Do I need to create a new Google Colab notebook for each project?
**No.** One single reusable notebook (`Blender_Cloud_Renderer.ipynb`) works for every project (`Project_001`, `Project_002`, ...). Leaving `PROJECT_ID = "LATEST"` in Cell 1 automatically picks up your newest uploaded project.

### Q9: What happens if Google Colab disconnects in the middle of a long render?
Every batch (default 5 frames) immediately copies validated PNG frames to `Google Drive/Blender_Cloud_Rendering/Project_NNN/frames/`. When you reconnect and click **Runtime → Run all** again:
1. Valid completed frames on Drive are kept and skipped.
2. Any truncated or wrong-resolution frames are quarantined to `logs/corrupted/`.
3. Rendering automatically resumes from the **first missing frame**.

### Q10: Will submitting a new project overwrite my previous projects?
**No.** `render_manager.py` checks both local `project_registry.json` and existing `Project_*` folders on Google Drive, then allocates the next sequential ID (`Project_001`, `Project_002`, `Project_003`, ...).

### Q11: What happens to textures, UDIMs, fonts, simulations, linked libraries, and audio?
- **Standard images, fonts, sounds**: Packed into the staging `.blend` copy using `pack_all()`.
- **UDIMs (`TILED`), image sequences, movies, OpenVDB `.vdb`, Alembic/USD caches, fluid/point caches, linked `.blend` files**: Copied into `assets/` with relative paths remapped automatically.
- **Unbaked physics / Geometry Nodes simulations**: Validation logs a clear warning reminding you to bake caches before cloud batch rendering.
- **Missing external files**: Validation **stops** and reports the exact missing asset instead of silently uploading broken paths.
- **Audio**: VSE sound strips are mixed down to `assets/audio/vse_mixdown.wav`, or you can attach an external file via `--audio "track.wav"`.

### Q12: Why did changing `--fps` from 24 to 60 make my animation play faster?
If your animation was keyframed across frames `1..150` for 24 FPS (6.25 seconds) and you pass `--fps 60` without `--retime-to-fps`, those same 150 frames play at 60 FPS (2.5 seconds). `blender_export.py` warns you whenever this happens. Either author your timeline at 60 FPS, keep the `.blend` FPS, or pass `--retime-to-fps` when overriding FPS.

### Q13: Should I use Cycles or EEVEE on Colab, and why did `OPTIX` fall back to `CUDA`?
- **Cycles** is the most reliable choice for headless Colab GPUs (T4 / L4 / A100).
- In `CYCLES_BACKEND_PREF = "AUTO"`, Colab Cell 5 runs a 16×16 1-sample test with `OPTIX` (45s timeout). If the container's NVIDIA driver stalls on OptiX kernel compilation, Cell 5 automatically switches to **`CUDA`** with GPU denoising enabled.
- **EEVEE** (`BLENDER_EEVEE`) is probed headlessly via EGL / `xvfb-run` in Cell 5; if the free Colab container lacks OpenGL/EGL support, it stops with a clear message recommending `--engine CYCLES` instead of silently downgrading.

### Q14: Are my PNG frames deleted after `final_video.mp4` is encoded?
**Never.** `delete_source_frames` is `false` by default in both Colab Cell 7 and `video_encoder.py`. All PNG frames stay safe in `Google Drive/Blender_Cloud_Rendering/Project_NNN/frames/` so you can re-encode at a different FPS/CRF or inspect individual frames anytime.

### Q15: How do I share this workflow with a friend on another PC?
1. Have your friend clone this GitHub repo (`git clone ...`) and run `pip install --no-cache-dir -r requirements.txt` plus install Blender + FFmpeg.
2. Never share your personal `google_token.json` or `project_registry.json`.
3. Either let your friend create their own `google_oauth_client.json` in Google Cloud Console, or add their Gmail under **Test users** in your Google Cloud Console and give them `google_oauth_client.json` — when they run `auth-check`, they sign into **their own** Google Drive.

---

## License

[MIT](LICENSE)
