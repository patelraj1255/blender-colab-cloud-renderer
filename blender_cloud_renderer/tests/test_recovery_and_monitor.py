"""Tests for frame recovery, corruption quarantine, and render monitoring."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PACKAGE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import render_monitor
import render_recovery


def _create_dummy_project(tmp_path: Path, frame_start: int = 1, frame_end: int = 10) -> Path:
    pdir = tmp_path / "staging" / "Project_001"
    for sub in ("source", "assets", "frames", "output", "logs"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    manifest = common.load_template()
    manifest["project_id"] = "Project_001"
    manifest["render_settings"]["effective"].update(
        {
            "resolution_x": 64,
            "resolution_y": 64,
            "resolution_percentage": 100,
            "fps": 24,
            "effective_fps": 24.0,
            "frame_start": frame_start,
            "frame_end": frame_end,
            "frame_step": 1,
        }
    )
    manifest["rendering"]["batch_size"] = 3
    common.save_json_atomic(pdir / "project_manifest.json", manifest)
    return pdir


def test_recovery_preserves_valid_and_quarantines_corrupt_frames(tmp_path: Path) -> None:
    pdir = _create_dummy_project(tmp_path, 1, 8)
    frames_dir = pdir / "frames"

    # Valid frames: 1, 2, 3, 6
    for f in (1, 2, 3, 6):
        Image.new("RGBA", (64, 64), (f * 20, 100, 150, 255)).save(
            frames_dir / common.expected_frame_filename(f)
        )
    # Corrupted frame 4 (truncated bytes) and wrong resolution frame 5
    (frames_dir / common.expected_frame_filename(4)).write_bytes(b"\x89PNG\r\n\x1a\nbad")
    Image.new("RGBA", (32, 32), (0, 0, 0, 255)).save(
        frames_dir / common.expected_frame_filename(5)
    )
    # Missing frames: 7, 8

    # Record mtime of frame 1 to confirm valid frames are never overwritten
    f1_mtime = (frames_dir / common.expected_frame_filename(1)).stat().st_mtime_ns

    plan = render_recovery.build_recovery_plan(pdir, min_bytes=64, quarantine_corrupted=True)
    assert plan["valid_frames"] == [1, 2, 3, 6]
    assert plan["missing_frames"] == [7, 8]
    assert [c["frame"] for c in plan["corrupted_frames"]] == [4, 5]
    assert plan["resume_from_frame"] == 4
    # Batches group [4, 5] (before 6) and [7, 8]
    assert [(b["start"], b["end"]) for b in plan["batches"]] == [(4, 5), (7, 8)]

    # Corrupted frames moved to logs/corrupted, valid frames untouched
    assert (pdir / "logs" / "corrupted" / common.expected_frame_filename(4)).exists()
    assert (pdir / "logs" / "corrupted" / common.expected_frame_filename(5)).exists()
    assert not (frames_dir / common.expected_frame_filename(4)).exists()
    assert (frames_dir / common.expected_frame_filename(1)).stat().st_mtime_ns == f1_mtime

    mon = render_monitor.monitor_local_project(pdir, min_bytes=64)
    assert mon["completed_count"] == 4
    assert mon["total_frames"] == 8
    assert mon["progress_percent"] == 50.0
    assert mon["first_missing_frame"] == 4
