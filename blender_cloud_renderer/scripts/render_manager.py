"""Unified orchestrator for Blender-to-Google-Colab cloud rendering."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import blender_export
import common
import drive_transfer
import project_validator
import render_monitor
import render_recovery
import video_encoder


def _assert_no_local_render_fallback(config: dict[str, Any]) -> None:
    if config.get("local", {}).get("allow_local_render", False):
        raise RuntimeError(
            "Safety policy violation: local.allow_local_render must remain false. "
            "Heavy rendering on the local PC is forbidden."
        )


def _resolve_project_dir(config: dict[str, Any], project_id: str) -> Path:
    staging_root = common.resolve_path(config["local"]["staging_dir"])
    project_dir = staging_root / project_id
    if not project_dir.exists():
        raise FileNotFoundError(f"Local staging project not found: {project_dir}")
    return project_dir


def _build_overrides_from_args(args: argparse.Namespace) -> dict[str, Any]:
    preset = getattr(args, "preset", None)
    if getattr(args, "p1080_60", False):
        preset = "1080p60"
    elif getattr(args, "p4k", False):
        preset = "4k60"
    return {
        "preset": preset,
        "preserve_project": not getattr(args, "use_default_profile", False),
        "resolution_x": getattr(args, "res_x", None),
        "resolution_y": getattr(args, "res_y", None),
        "resolution_percentage": getattr(args, "res_pct", None),
        "fps": getattr(args, "fps", None),
        "frame_start": getattr(args, "frame_start", None),
        "frame_end": getattr(args, "frame_end", None),
        "frame_step": getattr(args, "frame_step", None),
        "engine": getattr(args, "engine", None),
        "samples": getattr(args, "samples", None),
        "scene_name": getattr(args, "scene", None),
        "retime_to_fps": getattr(args, "retime_to_fps", False),
    }


def prepare_project(
    blend_path: str | Path,
    config_path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    audio_path: str | Path | None = None,
    project_id: str | None = None,
    allow_missing_deps: bool = False,
    check_remote_ids: bool = False,
) -> dict[str, Any]:
    """Export, package, and validate a Blender project without starting local rendering."""
    config = common.load_config(config_path)
    _assert_no_local_render_fallback(config)

    remote_ids: list[str] = []
    if check_remote_ids:
        try:
            client = drive_transfer.DriveClient(config)
            remote_ids = client.list_remote_project_ids()
        except Exception:
            remote_ids = []

    export_res = blender_export.export_blender_project(
        blend_path=blend_path,
        config_path=config_path,
        project_id=project_id,
        overrides=overrides,
        audio_path=audio_path,
        remote_project_ids=remote_ids,
    )
    validation = project_validator.validate_project_package(
        export_res["project_dir"],
        allow_missing_deps=allow_missing_deps,
    )
    if not validation.ok:
        raise RuntimeError(
            f"Project validation failed for {export_res['project_id']}: "
            + "; ".join(validation.errors)
        )

    return {
        "project_id": export_res["project_id"],
        "project_dir": export_res["project_dir"],
        "manifest_path": export_res["manifest_path"],
        "validation": validation.to_dict(),
    }


def upload_project(
    project_id: str,
    config_path: str | Path | None = None,
    upload_notebook: bool = True,
    allow_missing_deps: bool = False,
    drive_client: Any | None = None,
) -> dict[str, Any]:
    """Validate a staged project and upload it to Google Drive."""
    config = common.load_config(config_path)
    _assert_no_local_render_fallback(config)
    project_dir = _resolve_project_dir(config, project_id)

    validation = project_validator.validate_project_package(
        project_dir, allow_missing_deps=allow_missing_deps
    )
    if not validation.ok:
        raise RuntimeError(
            f"Refusing to upload invalid project {project_id}: " + "; ".join(validation.errors)
        )

    client = drive_client or drive_transfer.DriveClient(config)
    upload_res = client.upload_project(project_dir, upload_notebook=upload_notebook)

    configured_url = config.get("colab", {}).get("notebook_url") or ""
    notebook_url = (
        (upload_res.get("notebook") or {}).get("colab_url")
        or configured_url
        or "https://colab.research.google.com/"
    )

    return {
        "status": "uploaded_ready_for_colab",
        "project_id": project_id,
        "upload": upload_res,
        "colab_notebook_url": notebook_url,
        "interactive_steps_required": [
            f"Open the reusable Colab notebook: {notebook_url}",
            "Confirm a GPU runtime (Runtime -> Change runtime type -> T4/L4/A100 GPU).",
            f"Set PROJECT_ID='{project_id}' (or leave 'LATEST') and run all cells.",
            "Authorize Google Drive mount when prompted in Colab.",
        ],
    }


def submit_project(
    blend_path: str | Path,
    config_path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    audio_path: str | Path | None = None,
    dry_run: bool = False,
    allow_missing_deps: bool = False,
    upload_notebook: bool = True,
    drive_client: Any | None = None,
) -> dict[str, Any]:
    """One-command pipeline: prepare, validate, and upload to Google Drive for Colab."""
    config = common.load_config(config_path)
    _assert_no_local_render_fallback(config)

    prep = prepare_project(
        blend_path=blend_path,
        config_path=config_path,
        overrides=overrides,
        audio_path=audio_path,
        allow_missing_deps=allow_missing_deps,
        check_remote_ids=not dry_run,
    )
    if dry_run:
        return {"status": "dry_run_prepared", "prepared": prep}

    uploaded = upload_project(
        project_id=prep["project_id"],
        config_path=config_path,
        upload_notebook=upload_notebook,
        allow_missing_deps=allow_missing_deps,
        drive_client=drive_client,
    )
    return {"prepared": prep, **uploaded}


def finalize_and_verify_output(
    project_id: str,
    source: str = "drive",
    config_path: str | Path | None = None,
    fps_override: float | None = None,
    audio_path: str | Path | None = None,
    drive_client: Any | None = None,
) -> dict[str, Any]:
    """Download/verify Drive MP4 or encode from verified PNG frames, and verify final MP4."""
    config = common.load_config(config_path)
    _assert_no_local_render_fallback(config)
    project_dir = _resolve_project_dir(config, project_id)
    manifest_path = project_dir / "project_manifest.json"
    manifest = common.load_json(manifest_path)

    eff = manifest["render_settings"]["effective"]
    expected_frames = common.expected_frame_numbers(
        int(eff["frame_start"]), int(eff["frame_end"]), int(eff.get("frame_step", 1))
    )
    fps = float(fps_override or eff.get("effective_fps") or eff["fps"])
    exp_size = common.effective_resolution(
        int(eff["resolution_x"]),
        int(eff["resolution_y"]),
        int(eff.get("resolution_percentage", 100)),
    )
    ffprobe_exe = common.find_executable(config["local"].get("ffprobe_executable"), ["ffprobe"])
    video_name = config["render_defaults"]["video_encoding"].get("output_filename", "final_video.mp4")

    if source == "local":
        meta = video_encoder.encode_project_video(
            project_dir=project_dir,
            config_path=config_path,
            audio_path=audio_path,
            fps_override=fps,
        )
        return {"source": "local", "project_id": project_id, "video_metadata": meta}

    client = drive_client or drive_transfer.DriveClient(config)
    folders = client.ensure_project_folders(project_id)
    out_files = client.list_children(folders["subfolders"]["output"])
    remote_mp4 = next((f for f in out_files if f["name"] == video_name), None)

    has_audio = bool(audio_path) or bool(manifest.get("scene_inspection", {}).get("audio_tracks"))
    local_output = project_dir / "output" / video_name

    if remote_mp4 is not None:
        client.download_file(remote_mp4["id"], local_output)
        meta = video_encoder.verify_mp4(
            local_output,
            expected_frame_count=len(expected_frames),
            expected_fps=fps,
            expected_size=exp_size,
            expect_audio=has_audio,
            ffprobe_exe=ffprobe_exe,
        )
        manifest["status"] = "completed"
        manifest["updated_at_utc"] = common.utc_now_iso()
        manifest["output"] = {
            "video_relpath": f"output/{video_name}",
            "video_drive_file_id": remote_mp4["id"],
            "video_verified": True,
            "video_metadata": meta,
        }
        common.save_json_atomic(manifest_path, manifest)
        common.register_project_locally(config, manifest)
        return {
            "source": "drive_preencoded",
            "project_id": project_id,
            "drive_location": f"Google Drive/{config['google_drive']['root_folder_name']}/{project_id}/output/{video_name}",
            "local_verified_copy": str(local_output),
            "video_metadata": meta,
        }

    # Otherwise sync frames from Drive and encode cleanly via FFmpeg
    remote_frames = client.list_children(folders["subfolders"]["frames"])
    frames_dir = project_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    for item in remote_frames:
        if item.get("mimeType") == drive_transfer.DRIVE_FOLDER_MIME:
            continue
        dest = frames_dir / item["name"]
        if dest.exists() and item.get("md5Checksum") == drive_transfer._compute_md5(dest):
            continue
        client.download_file(item["id"], dest)

    meta = video_encoder.encode_project_video(
        project_dir=project_dir,
        config_path=config_path,
        audio_path=audio_path,
        fps_override=fps,
    )
    uploaded_mp4 = client.upload_file(local_output, folders["subfolders"]["output"], remote_name=video_name)
    manifest = common.load_json(manifest_path)
    manifest["output"]["video_drive_file_id"] = uploaded_mp4["id"]
    common.save_json_atomic(manifest_path, manifest)
    client.upload_file(manifest_path, folders["project_folder_id"])

    return {
        "source": "drive_frames_encoded",
        "project_id": project_id,
        "drive_location": f"Google Drive/{config['google_drive']['root_folder_name']}/{project_id}/output/{video_name}",
        "local_verified_copy": str(local_output),
        "video_metadata": meta,
    }


def _add_render_override_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preset", default=None, help="Named preset from config (e.g. 1080p60, 4k60).")
    parser.add_argument("--1080p60", dest="p1080_60", action="store_true", help="Shortcut for 1920x1080 @ 60 FPS.")
    parser.add_argument("--4k", dest="p4k", action="store_true", help="Shortcut for 3840x2160 @ 60 FPS.")
    parser.add_argument("--use-default-profile", action="store_true", help="Use default 1080p60 profile instead of .blend settings.")
    parser.add_argument("--res-x", type=int, default=None)
    parser.add_argument("--res-y", type=int, default=None)
    parser.add_argument("--res-pct", type=int, default=None)
    parser.add_argument("--fps", type=int, default=None)
    parser.add_argument("--frame-start", type=int, default=None)
    parser.add_argument("--frame-end", type=int, default=None)
    parser.add_argument("--frame-step", type=int, default=None)
    parser.add_argument("--engine", default=None)
    parser.add_argument("--samples", type=int, default=None)
    parser.add_argument("--scene", default=None)
    parser.add_argument("--retime-to-fps", action="store_true")
    parser.add_argument("--audio", default=None, help="Optional audio track path.")
    parser.add_argument("--allow-missing-deps", action="store_true")


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Blender-to-Google-Colab Render Manager.")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth-check", help="Check Google Drive OAuth status and storage quota.")

    mcp_p = sub.add_parser("mcp-snippet", help="Print Blender MCP inspection+save Python snippet.")
    mcp_p.add_argument("--save-untitled-to", default=None)

    prep_p = sub.add_parser("prepare", help="Package and validate a .blend project locally.")
    prep_p.add_argument("--blend", required=True)
    prep_p.add_argument("--project-id", default=None)
    _add_render_override_flags(prep_p)

    up_p = sub.add_parser("upload", help="Upload an already-prepared project to Google Drive.")
    up_p.add_argument("--project", required=True)
    up_p.add_argument("--no-notebook", action="store_true")
    up_p.add_argument("--allow-missing-deps", action="store_true")

    sub_p = sub.add_parser("submit", help="One-command prepare + validate + upload to Google Drive.")
    sub_p.add_argument("--blend", required=True)
    sub_p.add_argument("--dry-run", action="store_true")
    sub_p.add_argument("--no-notebook", action="store_true")
    _add_render_override_flags(sub_p)

    stat_p = sub.add_parser("status", help="Monitor render status on Drive or local staging.")
    stat_p.add_argument("--project", required=True)
    stat_p.add_argument("--source", choices=["drive", "local"], default="drive")

    rec_p = sub.add_parser("recover", help="Detect missing/corrupted frames and generate resume plan.")
    rec_p.add_argument("--project", required=True)
    rec_p.add_argument("--source", choices=["drive", "local"], default="local")
    rec_p.add_argument("--batch-size", type=int, default=None)

    enc_p = sub.add_parser("encode", help="Verify/encode final H.264 MP4 from completed frames.")
    enc_p.add_argument("--project", required=True)
    enc_p.add_argument("--source", choices=["drive", "local"], default="drive")
    enc_p.add_argument("--fps", type=float, default=None)
    enc_p.add_argument("--audio", default=None)

    args = parser.parse_args()
    cfg = common.load_config(args.config)

    if args.command == "auth-check":
        res = drive_transfer.DriveClient(cfg).check_account_and_quota()
        print(json.dumps(res, indent=2))
    elif args.command == "mcp-snippet":
        print(blender_export.build_mcp_inspect_and_save_code(args.save_untitled_to))
    elif args.command == "prepare":
        res = prepare_project(
            blend_path=args.blend,
            config_path=args.config,
            overrides=_build_overrides_from_args(args),
            audio_path=args.audio,
            project_id=args.project_id,
            allow_missing_deps=args.allow_missing_deps,
        )
        print(json.dumps(res, indent=2))
    elif args.command == "upload":
        res = upload_project(
            project_id=args.project,
            config_path=args.config,
            upload_notebook=not args.no_notebook,
            allow_missing_deps=args.allow_missing_deps,
        )
        print(json.dumps(res, indent=2))
    elif args.command == "submit":
        res = submit_project(
            blend_path=args.blend,
            config_path=args.config,
            overrides=_build_overrides_from_args(args),
            audio_path=args.audio,
            dry_run=args.dry_run,
            allow_missing_deps=args.allow_missing_deps,
            upload_notebook=not args.no_notebook,
        )
        print(json.dumps(res, indent=2))
    elif args.command == "status":
        if args.source == "local":
            res = render_monitor.monitor_local_project(_resolve_project_dir(cfg, args.project))
        else:
            res = render_monitor.monitor_drive_project(args.project, config_path=args.config)
        print(json.dumps(res, indent=2))
    elif args.command == "recover":
        if args.source == "local":
            res = render_recovery.build_recovery_plan(
                _resolve_project_dir(cfg, args.project), batch_size=args.batch_size
            )
            print(json.dumps({k: v for k, v in res.items() if k != "valid_frames"}, indent=2))
        else:
            mon = render_monitor.monitor_drive_project(args.project, config_path=args.config)
            to_render = sorted(set(mon["missing_frames"]) | {c["frame"] for c in mon["corrupted_frames"]})
            bs = args.batch_size or int(cfg["colab"].get("batch_size", 20))
            batches = render_recovery.group_frames_into_batches(to_render, batch_size=bs)
            plan = {
                "project_id": args.project,
                "generated_at_utc": common.utc_now_iso(),
                "total_expected": mon["total_frames"],
                "valid_count": mon["completed_count"],
                "missing_count": mon["missing_count"],
                "corrupted_count": mon["corrupted_count"],
                "resume_from_frame": to_render[0] if to_render else None,
                "batches": batches,
            }
            pdir = _resolve_project_dir(cfg, args.project)
            plan_path = pdir / "logs" / "recovery_plan.json"
            common.save_json_atomic(plan_path, plan)
            client = drive_transfer.DriveClient(cfg)
            folders = client.ensure_project_folders(args.project)
            client.upload_file(plan_path, folders["subfolders"]["logs"])
            print(json.dumps(plan, indent=2))
    elif args.command == "encode":
        res = finalize_and_verify_output(
            project_id=args.project,
            source=args.source,
            config_path=args.config,
            fps_override=args.fps,
            audio_path=args.audio,
        )
        print(json.dumps(res, indent=2))

    return 0


def main() -> int:
    try:
        return _cli_main()
    except (drive_transfer.DriveAuthError, drive_transfer.DriveStorageError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
