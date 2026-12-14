"""Tests for frame sequence validation, FFmpeg H.264 MP4 encoding, and FFprobe verification."""

from __future__ import annotations

import json
import math
import struct
import sys
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PACKAGE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import video_encoder


def _make_wav(path: Path, duration_sec: float = 0.5, sample_rate: int = 44100) -> None:
    n_samples = int(duration_sec * sample_rate)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            val = int(10000 * math.sin(2 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def _make_encoder_project(tmp_path: Path, num_frames: int = 12, fps: int = 24) -> tuple[Path, Path]:
    base_cfg = common.load_config()
    cfg = json.loads(json.dumps(base_cfg))
    cfg["local"]["staging_dir"] = str(tmp_path / "staging")
    cfg["local"]["logs_dir"] = str(tmp_path / "logs")
    cfg["local"]["registry_file"] = str(tmp_path / "project_registry.json")
    cfg["colab"]["min_valid_png_bytes"] = 64
    cfg_path = tmp_path / "cfg.json"
    common.save_json_atomic(cfg_path, cfg)

    pdir = tmp_path / "staging" / "Project_001"
    for sub in ("source", "assets", "frames", "output", "logs"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    manifest = common.load_template()
    manifest["project_id"] = "Project_001"
    manifest["render_settings"]["effective"].update(
        {
            "resolution_x": 320,
            "resolution_y": 180,
            "resolution_percentage": 100,
            "fps": fps,
            "effective_fps": float(fps),
            "frame_start": 1,
            "frame_end": num_frames,
            "frame_step": 1,
        }
    )
    common.save_json_atomic(pdir / "project_manifest.json", manifest)

    for idx in range(1, num_frames + 1):
        img = Image.new("RGBA", (320, 180), ((idx * 20) % 255, 80, 160, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([idx * 10, 40, idx * 10 + 40, 120], fill=(255, 255, 255, 255))
        img.save(pdir / "frames" / common.expected_frame_filename(idx))

    return pdir, cfg_path


def test_encode_and_verify_mp4_with_audio_preserves_frames(tmp_path: Path) -> None:
    pdir, cfg_path = _make_encoder_project(tmp_path, num_frames=12, fps=24)
    audio_path = pdir / "assets" / "audio" / "tone.wav"
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    _make_wav(audio_path, duration_sec=0.5)

    meta = video_encoder.encode_project_video(pdir, config_path=cfg_path, audio_path=audio_path)
    assert meta["verified"] is True
    assert meta["codec"] == "h264"
    assert meta["width"] == 320
    assert meta["height"] == 180
    assert meta["nb_frames"] == 12
    assert meta["has_audio"] is True
    assert Path(meta["path"]).exists()

    # Source frames must never be deleted automatically
    for idx in range(1, 13):
        assert (pdir / "frames" / common.expected_frame_filename(idx)).exists()

    manifest = common.load_json(pdir / "project_manifest.json")
    assert manifest["status"] == "completed"
    assert manifest["output"]["video_verified"] is True


def test_encode_refuses_missing_frame(tmp_path: Path) -> None:
    pdir, cfg_path = _make_encoder_project(tmp_path, num_frames=6, fps=24)
    (pdir / "frames" / common.expected_frame_filename(4)).unlink()

    with pytest.raises(RuntimeError, match="missing frames"):
        video_encoder.encode_project_video(pdir, config_path=cfg_path)


def test_encode_stepped_frames_uses_concat_and_verifies(tmp_path: Path) -> None:
    pdir, cfg_path = _make_encoder_project(tmp_path, num_frames=10, fps=24)
    manifest = common.load_json(pdir / "project_manifest.json")
    manifest["render_settings"]["effective"]["frame_step"] = 2
    common.save_json_atomic(pdir / "project_manifest.json", manifest)

    meta = video_encoder.encode_project_video(pdir, config_path=cfg_path)
    assert meta["verified"] is True
    assert meta["nb_frames"] == 5
    assert (pdir / "logs" / "frames_concat.txt").exists()

