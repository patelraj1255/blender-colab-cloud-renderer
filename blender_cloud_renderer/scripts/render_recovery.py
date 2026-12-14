"""Smart frame validation, batch grouping, and interruption recovery."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def is_valid_png(
    file_path: str | Path,
    min_bytes: int = 512,
    expected_size: tuple[int, int] | None = None,
) -> tuple[bool, str]:
    """Validate that a PNG frame exists, is non-truncated, decodes cleanly, and matches resolution."""
    path = Path(file_path)
    if not path.exists() or not path.is_file():
        return False, "missing"
    size = path.stat().st_size
    if size < min_bytes:
        return False, f"file_too_small ({size} bytes < {min_bytes})"

    with open(path, "rb") as handle:
        head = handle.read(8)
        if head != PNG_SIGNATURE:
            return False, "invalid_png_signature"
        if size >= 12:
            handle.seek(-12, 2)
            tail = handle.read(12)
            if b"IEND" not in tail:
                return False, "missing_png_iend"

    try:
        from PIL import Image

        with Image.open(path) as img:
            img.verify()
        with Image.open(path) as img:
            img.load()
            if expected_size is not None and img.size != expected_size:
                return False, f"dimension_mismatch (got {img.size}, expected {expected_size})"
    except ImportError:
        pass
    except Exception as exc:
        return False, f"corrupted_image ({exc})"

    return True, "ok"


def scan_frames_directory(
    frames_dir: str | Path,
    expected_frames: list[int],
    expected_size: tuple[int, int] | None = None,
    min_bytes: int = 512,
    quarantine_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Scan local frames directory and classify valid, missing, and corrupted frames."""
    fdir = Path(frames_dir)
    valid_frames: list[int] = []
    missing_frames: list[int] = []
    corrupted_frames: list[dict[str, Any]] = []

    for frame_num in expected_frames:
        fname = common.expected_frame_filename(frame_num)
        fpath = fdir / fname
        if not fpath.exists():
            missing_frames.append(frame_num)
            continue
        ok, reason = is_valid_png(fpath, min_bytes=min_bytes, expected_size=expected_size)
        if ok:
            valid_frames.append(frame_num)
        else:
            corrupted_frames.append({"frame": frame_num, "filename": fname, "reason": reason})
            if quarantine_dir is not None:
                qdir = Path(quarantine_dir)
                qdir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(fpath), str(qdir / fname))

    return {
        "valid_frames": valid_frames,
        "missing_frames": missing_frames,
        "corrupted_frames": corrupted_frames,
        "frames_to_render": sorted(set(missing_frames) | {c["frame"] for c in corrupted_frames}),
    }


def group_frames_into_batches(frame_numbers: list[int], batch_size: int = 20) -> list[dict[str, Any]]:
    """Group sorted frame numbers into contiguous chunks up to batch_size."""
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")
    if not frame_numbers:
        return []

    sorted_frames = sorted(set(frame_numbers))
    batches: list[dict[str, Any]] = []
    current: list[int] = [sorted_frames[0]]

    for num in sorted_frames[1:]:
        if num == current[-1] + 1 and len(current) < batch_size:
            current.append(num)
        else:
            batches.append(
                {
                    "batch_index": len(batches) + 1,
                    "start": current[0],
                    "end": current[-1],
                    "count": len(current),
                    "frames": current,
                }
            )
            current = [num]

    batches.append(
        {
            "batch_index": len(batches) + 1,
            "start": current[0],
            "end": current[-1],
            "count": len(current),
            "frames": current,
        }
    )
    return batches


def build_recovery_plan(
    project_dir: str | Path,
    batch_size: int | None = None,
    min_bytes: int = 512,
    quarantine_corrupted: bool = True,
) -> dict[str, Any]:
    """Inspect rendered frames and generate a safe resume plan without touching valid frames."""
    root = Path(project_dir).resolve()
    manifest_path = root / "project_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    manifest = common.load_json(manifest_path)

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
    quarantine = (root / "logs" / "corrupted") if quarantine_corrupted else None
    scan = scan_frames_directory(
        root / "frames",
        expected_frames=expected,
        expected_size=exp_size,
        min_bytes=min_bytes,
        quarantine_dir=quarantine,
    )

    bs = batch_size or int(manifest.get("rendering", {}).get("batch_size", 20))
    batches = group_frames_into_batches(scan["frames_to_render"], batch_size=bs)

    plan = {
        "project_id": manifest["project_id"],
        "generated_at_utc": common.utc_now_iso(),
        "total_expected": len(expected),
        "valid_count": len(scan["valid_frames"]),
        "missing_count": len(scan["missing_frames"]),
        "corrupted_count": len(scan["corrupted_frames"]),
        "resume_from_frame": scan["frames_to_render"][0] if scan["frames_to_render"] else None,
        "valid_frames": scan["valid_frames"],
        "missing_frames": scan["missing_frames"],
        "corrupted_frames": scan["corrupted_frames"],
        "batches": batches,
    }

    plan_path = root / "logs" / "recovery_plan.json"
    common.save_json_atomic(plan_path, plan)

    manifest["rendering"]["completed_frames"] = scan["valid_frames"]
    manifest["rendering"]["missing_frames"] = scan["missing_frames"]
    manifest["rendering"]["corrupted_frames"] = scan["corrupted_frames"]
    manifest["rendering"]["last_checkpoint_utc"] = plan["generated_at_utc"]
    if not scan["frames_to_render"] and expected:
        manifest["status"] = "frames_complete"
    common.save_json_atomic(manifest_path, manifest)

    return plan


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Analyze frames and generate a smart resume plan.")
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--min-bytes", type=int, default=512)
    parser.add_argument("--no-quarantine", action="store_true")
    args = parser.parse_args()

    plan = build_recovery_plan(
        args.project_dir,
        batch_size=args.batch_size,
        min_bytes=args.min_bytes,
        quarantine_corrupted=not args.no_quarantine,
    )
    print(json.dumps({k: v for k, v in plan.items() if k != "valid_frames"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
