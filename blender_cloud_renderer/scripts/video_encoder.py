"""PNG sequence validation, FFmpeg H.264 MP4 encoding, and FFprobe verification."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import render_recovery


def validate_frame_sequence(
    frames_dir: str | Path,
    expected_frames: list[int],
    expected_size: tuple[int, int] | None = None,
    min_bytes: int = 512,
) -> dict[str, Any]:
    """Strictly validate every PNG frame before encoding (continuity + pixel decode + dimensions)."""
    fdir = Path(frames_dir).resolve()
    if not fdir.exists():
        raise FileNotFoundError(f"Frames directory not found: {fdir}")
    if not expected_frames:
        raise ValueError("Expected frame list is empty.")

    scan = render_recovery.scan_frames_directory(
        fdir,
        expected_frames=expected_frames,
        expected_size=expected_size,
        min_bytes=min_bytes,
        quarantine_dir=None,
    )
    if scan["missing_frames"] or scan["corrupted_frames"]:
        raise RuntimeError(
            f"Cannot encode video: {len(scan['missing_frames'])} missing frames "
            f"({scan['missing_frames'][:10]}), {len(scan['corrupted_frames'])} corrupted frames "
            f"({[c['frame'] for c in scan['corrupted_frames'][:10]]})."
        )

    # Confirm all frame dimensions match the first frame even if expected_size was None
    detected_size = expected_size
    try:
        from PIL import Image

        for frame_num in expected_frames:
            fpath = fdir / common.expected_frame_filename(frame_num)
            with Image.open(fpath) as img:
                if detected_size is None:
                    detected_size = img.size
                elif img.size != detected_size:
                    raise RuntimeError(
                        f"Frame dimension mismatch on {fpath.name}: {img.size} != {detected_size}"
                    )
    except ImportError:
        pass

    return {
        "ok": True,
        "frame_count": len(expected_frames),
        "dimensions": list(detected_size) if detected_size else None,
    }


def verify_mp4(
    video_path: str | Path,
    expected_frame_count: int,
    expected_fps: float,
    expected_size: tuple[int, int] | None = None,
    expect_audio: bool = False,
    ffprobe_exe: str | None = None,
) -> dict[str, Any]:
    """Verify encoded MP4 stream metadata and duration using ffprobe."""
    vpath = Path(video_path).resolve()
    if not vpath.exists() or vpath.stat().st_size <= 0:
        raise RuntimeError(f"Encoded MP4 does not exist or is empty: {vpath}")

    probe = ffprobe_exe or common.find_executable(None, ["ffprobe"])
    if not probe:
        raise FileNotFoundError("ffprobe executable not found for MP4 verification.")

    cmd = [
        probe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(vpath),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe verification failed: {proc.stderr}")

    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        raise RuntimeError(f"No video stream found in {vpath}")
    vs = video_streams[0]

    width = int(vs.get("width", 0))
    height = int(vs.get("height", 0))
    if expected_size and (width, height) != expected_size:
        raise RuntimeError(f"MP4 resolution {(width, height)} does not match expected {expected_size}")

    if expect_audio and not audio_streams:
        raise RuntimeError("Audio track was supplied, but resulting MP4 contains no audio stream.")

    nb_frames_raw = vs.get("nb_frames")
    nb_frames = int(nb_frames_raw) if nb_frames_raw and str(nb_frames_raw).isdigit() else None
    if nb_frames is not None and nb_frames != expected_frame_count:
        raise RuntimeError(f"MP4 frame count {nb_frames} != expected {expected_frame_count}")

    duration = float(data.get("format", {}).get("duration", 0.0))
    expected_duration = expected_frame_count / float(expected_fps)
    if duration <= 0 or abs(duration - expected_duration) > max(0.25, 2.0 / float(expected_fps)):
        raise RuntimeError(
            f"MP4 duration {duration:.3f}s diverges from expected {expected_duration:.3f}s"
        )

    return {
        "verified": True,
        "path": str(vpath),
        "size_bytes": vpath.stat().st_size,
        "codec": vs.get("codec_name"),
        "pix_fmt": vs.get("pix_fmt"),
        "width": width,
        "height": height,
        "nb_frames": nb_frames,
        "duration_seconds": round(duration, 4),
        "has_audio": len(audio_streams) > 0,
    }


def _write_concat_file(
    frames_dir: Path,
    frame_numbers: list[int],
    fps: float,
    concat_path: Path,
) -> Path:
    """Write FFmpeg concat demuxer script for stepped or negative frame sequences."""
    duration = 1.0 / float(fps)
    lines = ["ffconcat version 1.0"]
    for fnum in frame_numbers:
        fpath = (frames_dir / common.expected_frame_filename(fnum)).resolve()
        escaped = str(fpath).replace("\\", "/").replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {duration:.9f}")
    # Repeat final file entry per FFmpeg concat image duration specification
    last_path = (frames_dir / common.expected_frame_filename(frame_numbers[-1])).resolve()
    escaped_last = str(last_path).replace("\\", "/").replace("'", "'\\''")
    lines.append(f"file '{escaped_last}'")
    concat_path.parent.mkdir(parents=True, exist_ok=True)
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return concat_path


def encode_project_video(
    project_dir: str | Path,
    config_path: str | Path | None = None,
    audio_path: str | Path | None = None,
    fps_override: float | None = None,
    output_path: str | Path | None = None,
) -> dict[str, Any]:
    """Validate all rendered frames, encode H.264 MP4 with FFmpeg, and verify output."""
    config = common.load_config(config_path)
    root = Path(project_dir).resolve()
    manifest_path = root / "project_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest not found: {manifest_path}")
    manifest = common.load_json(manifest_path)

    eff = manifest["render_settings"]["effective"]
    frame_start = int(eff["frame_start"])
    frame_end = int(eff["frame_end"])
    frame_step = int(eff.get("frame_step", 1))
    expected_frames = common.expected_frame_numbers(frame_start, frame_end, frame_step)
    fps = float(fps_override or eff.get("effective_fps") or eff["fps"])
    exp_size = common.effective_resolution(
        int(eff["resolution_x"]),
        int(eff["resolution_y"]),
        int(eff.get("resolution_percentage", 100)),
    )
    min_bytes = int(config["colab"].get("min_valid_png_bytes", 512))

    frames_dir = root / "frames"
    validate_frame_sequence(frames_dir, expected_frames, expected_size=exp_size, min_bytes=min_bytes)

    ffmpeg_exe = common.find_executable(config["local"].get("ffmpeg_executable"), ["ffmpeg"])
    ffprobe_exe = common.find_executable(config["local"].get("ffprobe_executable"), ["ffprobe"])
    if not ffmpeg_exe or not ffprobe_exe:
        raise FileNotFoundError("ffmpeg and ffprobe are required for video encoding and verification.")

    venc = config["render_defaults"]["video_encoding"]
    out_file = (
        Path(output_path).resolve()
        if output_path
        else (root / "output" / venc.get("output_filename", "final_video.mp4"))
    )
    out_file.parent.mkdir(parents=True, exist_ok=True)

    resolved_audio: Path | None = None
    if audio_path:
        resolved_audio = Path(audio_path).resolve()
        if not resolved_audio.exists():
            raise FileNotFoundError(f"Audio track not found: {resolved_audio}")
    else:
        for track in manifest.get("scene_inspection", {}).get("audio_tracks", []):
            candidate = root / track.get("relpath", "")
            if candidate.exists() and candidate.is_file():
                resolved_audio = candidate
                break

    use_pattern = frame_step == 1 and frame_start >= 0
    cmd = [ffmpeg_exe, "-y"]
    if use_pattern:
        cmd.extend(
            [
                "-framerate",
                f"{fps:g}",
                "-start_number",
                str(frame_start),
                "-i",
                str(frames_dir / "frame_%06d.png"),
            ]
        )
    else:
        concat_file = _write_concat_file(frames_dir, expected_frames, fps, root / "logs" / "frames_concat.txt")
        cmd.extend(["-f", "concat", "-safe", "0", "-i", str(concat_file)])

    if resolved_audio is not None:
        cmd.extend(["-i", str(resolved_audio)])

    expected_duration = len(expected_frames) / fps
    cmd.extend(
        [
            "-c:v",
            venc.get("codec", "libx264"),
            "-pix_fmt",
            venc.get("pixel_format", "yuv420p"),
            "-crf",
            str(venc.get("crf", 16)),
            "-preset",
            str(venc.get("preset", "slow")),
            "-r",
            f"{fps:g}",
            "-frames:v",
            str(len(expected_frames)),
            "-movflags",
            "+faststart",
        ]
    )
    if resolved_audio is not None:
        cmd.extend(
            [
                "-c:a",
                venc.get("audio_codec", "aac"),
                "-b:a",
                str(venc.get("audio_bitrate", "192k")),
                "-t",
                f"{expected_duration:.6f}",
            ]
        )
    cmd.append(str(out_file))

    logger = common.setup_logger("video_encoder", config["local"].get("logs_dir"), project_id=manifest["project_id"])
    logger.info("Encoding %d frames at %.3f FPS to %s", len(expected_frames), fps, out_file)

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (root / "logs" / "ffmpeg_encode.log").write_text(
        f"COMMAND: {' '.join(cmd)}\nRETURN CODE: {proc.returncode}\n\nSTDERR:\n{proc.stderr}\n",
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"FFmpeg encoding failed (exit {proc.returncode}). See {root / 'logs' / 'ffmpeg_encode.log'}"
        )

    meta = verify_mp4(
        out_file,
        expected_frame_count=len(expected_frames),
        expected_fps=fps,
        expected_size=exp_size,
        expect_audio=resolved_audio is not None,
        ffprobe_exe=ffprobe_exe,
    )

    manifest["status"] = "completed"
    manifest["updated_at_utc"] = common.utc_now_iso()
    manifest["output"] = {
        "video_relpath": out_file.relative_to(root).as_posix() if out_file.is_relative_to(root) else str(out_file),
        "video_drive_file_id": manifest.get("output", {}).get("video_drive_file_id", ""),
        "video_verified": True,
        "video_metadata": meta,
    }
    common.save_json_atomic(manifest_path, manifest)
    common.register_project_locally(config, manifest)
    return meta


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Validate PNG frames and encode final MP4 with FFmpeg.")
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--audio", default=None)
    parser.add_argument("--fps", type=float, default=None)
    parser.add_argument("--output", default=None)
    args = parser.parse_args()

    result = encode_project_video(
        project_dir=args.project_dir,
        config_path=args.config,
        audio_path=args.audio,
        fps_override=args.fps,
        output_path=args.output,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
