"""Monitor local or Google Drive cloud rendering progress and frame health."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import render_recovery


def monitor_local_project(
    project_dir: str | Path,
    min_bytes: int = 512,
) -> dict[str, Any]:
    """Inspect local staging project frames, status, and output video."""
    root = Path(project_dir).resolve()
    manifest = common.load_json(root / "project_manifest.json")
    eff = manifest["render_settings"]["effective"]
    expected = common.expected_frame_numbers(
        int(eff["frame_start"]),
        int(eff["frame_end"]),
        int(eff.get("frame_step", 1)),
    )
    exp_size = common.effective_resolution(
        int(eff["resolution_x"]),
        int(eff["resolution_y"]),
        int(eff.get("resolution_percentage", 100)),
    )
    scan = render_recovery.scan_frames_directory(
        root / "frames",
        expected_frames=expected,
        expected_size=exp_size,
        min_bytes=min_bytes,
        quarantine_dir=None,
    )

    colab_status_path = root / "logs" / "colab_status.json"
    colab_status = common.load_json(colab_status_path) if colab_status_path.exists() else {}

    total = len(expected)
    done = len(scan["valid_frames"])
    pct = round((done / total) * 100.0, 2) if total else 0.0
    video_path = root / manifest.get("output", {}).get("video_relpath", "output/final_video.mp4")

    return {
        "source": "local",
        "project_id": manifest["project_id"],
        "status": manifest.get("status", "unknown"),
        "total_frames": total,
        "completed_count": done,
        "missing_count": len(scan["missing_frames"]),
        "corrupted_count": len(scan["corrupted_frames"]),
        "progress_percent": pct,
        "first_missing_frame": scan["frames_to_render"][0] if scan["frames_to_render"] else None,
        "missing_frames": scan["missing_frames"],
        "corrupted_frames": scan["corrupted_frames"],
        "colab_status": colab_status,
        "output_video_exists": video_path.exists(),
        "output_video_path": str(video_path) if video_path.exists() else None,
    }


def monitor_drive_project(
    project_id: str,
    config_path: str | Path | None = None,
    drive_client: Any | None = None,
) -> dict[str, Any]:
    """Inspect remote project frames, colab_status.json, and output MP4 on Google Drive."""
    import drive_transfer

    cfg = common.load_config(config_path)
    client = drive_client or drive_transfer.DriveClient(cfg)
    min_bytes = int(cfg["colab"].get("min_valid_png_bytes", 512))

    folders = client.ensure_project_folders(project_id)
    remote_manifest = client.read_remote_json(folders["project_folder_id"], "project_manifest.json")
    if not remote_manifest:
        raise FileNotFoundError(f"project_manifest.json not found on Google Drive for {project_id}")

    eff = remote_manifest["render_settings"]["effective"]
    expected = common.expected_frame_numbers(
        int(eff["frame_start"]),
        int(eff["frame_end"]),
        int(eff.get("frame_step", 1)),
    )

    remote_frames = client.list_children(folders["subfolders"]["frames"])
    by_name = {f["name"]: f for f in remote_frames if f.get("mimeType") != drive_transfer.DRIVE_FOLDER_MIME}

    valid_frames: list[int] = []
    missing_frames: list[int] = []
    corrupted_frames: list[dict[str, Any]] = []

    for frame_num in expected:
        fname = common.expected_frame_filename(frame_num)
        meta = by_name.get(fname)
        if not meta:
            missing_frames.append(frame_num)
            continue
        size = int(meta.get("size", 0))
        if size < min_bytes:
            corrupted_frames.append(
                {"frame": frame_num, "filename": fname, "reason": f"remote_file_too_small ({size} bytes)"}
            )
        else:
            valid_frames.append(frame_num)

    colab_status = client.read_remote_json(folders["subfolders"]["logs"], "colab_status.json") or {}
    output_files = client.list_children(folders["subfolders"]["output"])
    video_name = cfg["render_defaults"]["video_encoding"].get("output_filename", "final_video.mp4")
    video_entry = next((f for f in output_files if f["name"] == video_name), None)

    to_render = sorted(set(missing_frames) | {c["frame"] for c in corrupted_frames})
    total = len(expected)
    done = len(valid_frames)
    pct = round((done / total) * 100.0, 2) if total else 0.0

    avg_spf = colab_status.get("avg_seconds_per_frame")
    eta_seconds = round(float(avg_spf) * len(to_render), 1) if avg_spf and to_render else None

    return {
        "source": "drive",
        "project_id": project_id,
        "status": colab_status.get("phase") or remote_manifest.get("status", "unknown"),
        "total_frames": total,
        "completed_count": done,
        "missing_count": len(missing_frames),
        "corrupted_count": len(corrupted_frames),
        "progress_percent": pct,
        "eta_seconds": eta_seconds,
        "first_missing_frame": to_render[0] if to_render else None,
        "missing_frames": missing_frames,
        "corrupted_frames": corrupted_frames,
        "colab_status": colab_status,
        "output_video_exists": video_entry is not None,
        "output_video_drive_id": video_entry["id"] if video_entry else None,
        "output_video_size_bytes": int(video_entry.get("size", 0)) if video_entry else None,
        "drive_folder_path": f"Google Drive/{cfg['google_drive']['root_folder_name']}/{project_id}/output/{video_name}",
    }


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Blender cloud render progress.")
    parser.add_argument("--source", choices=["local", "drive"], default="local")
    parser.add_argument("--project-dir", default=None, help="Required for --source local.")
    parser.add_argument("--project-id", default=None, help="Required for --source drive.")
    parser.add_argument("--config", default=None)
    args = parser.parse_args()

    if args.source == "local":
        if not args.project_dir:
            parser.error("--project-dir is required with --source local")
        report = monitor_local_project(args.project_dir)
    else:
        if not args.project_id:
            parser.error("--project-id is required with --source drive")
        report = monitor_drive_project(args.project_id, config_path=args.config)

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
