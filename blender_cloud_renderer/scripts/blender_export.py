"""Universal Blender project inspector, packager, and MCP integration helper.

This script never runs local rendering. It supports:
1. Generating read-only/save Python snippets for existing local Blender MCP.
2. Packaging any saved .blend file via headless `blender --background` (no rendering)
   into an isolated self-contained staging folder with manifest and SHA-256 hashes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# Support running inside Blender's bundled Python (which doesn't know package root)
if __name__ == "__main__" and "--internal-package" in sys.argv:
    pass
else:
    SCRIPTS_DIR = Path(__file__).resolve().parent
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    import common


def build_mcp_inspect_and_save_code(save_if_untitled_to: str | None = None) -> str:
    """Return a Python snippet for Blender MCP `execute_blender_code`.

    Inspects the active Blender scene and saves the current .blend file cleanly
    without altering scene appearance, materials, lighting, camera, or animation.
    """
    fallback_repr = repr(save_if_untitled_to) if save_if_untitled_to else "None"
    return f"""import bpy, json, os

fallback_path = {fallback_repr}
scene = bpy.context.scene

if not bpy.data.filepath:
    if not fallback_path:
        raise RuntimeError("Current Blender project has not been saved yet. Provide a target .blend path.")
    os.makedirs(os.path.dirname(os.path.abspath(fallback_path)), exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=fallback_path)
elif bpy.data.is_dirty:
    bpy.ops.wm.save_mainfile()

samples = None
if scene.render.engine == "CYCLES" and hasattr(scene, "cycles"):
    samples = getattr(scene.cycles, "samples", None)
elif hasattr(scene, "eevee"):
    samples = getattr(scene.eevee, "taa_render_samples", None)

seq_ed = getattr(scene, "sequence_editor", None)
strips = []
if seq_ed is not None:
    strips = list(getattr(seq_ed, "strips_all", None) or getattr(seq_ed, "sequences_all", None) or [])

info = {{
    "filepath": bpy.data.filepath,
    "is_dirty": bpy.data.is_dirty,
    "blender_version": bpy.app.version_string,
    "active_scene": scene.name,
    "scenes": [s.name for s in bpy.data.scenes],
    "active_camera": scene.camera.name if scene.camera else None,
    "frame_start": scene.frame_start,
    "frame_end": scene.frame_end,
    "frame_step": scene.frame_step,
    "fps": scene.render.fps,
    "fps_base": scene.render.fps_base,
    "render_engine": scene.render.engine,
    "resolution_x": scene.render.resolution_x,
    "resolution_y": scene.render.resolution_y,
    "resolution_percentage": scene.render.resolution_percentage,
    "samples": samples,
    "external_images": [img.filepath for img in bpy.data.images if img.filepath and not img.packed_file],
    "fonts": [f.filepath for f in bpy.data.fonts if f.filepath and f.filepath != "<builtin>"],
    "libraries": [lib.filepath for lib in bpy.data.libraries],
    "audio_strips": [getattr(s, "name", "") for s in strips if getattr(s, "type", "") == "SOUND"],
}}
print(json.dumps(info, indent=2))
"""


def _compute_effective_settings(
    project_original: dict[str, Any],
    config: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], list[str]]:
    """Compute effective cloud render settings from project defaults + explicit overrides."""
    overrides = dict(overrides or {})
    warnings: list[str] = []
    defaults = config["render_defaults"]
    preserve = bool(overrides.pop("preserve_project", defaults.get("preserve_project_settings", True)))
    preset_name = overrides.pop("preset", None)

    effective = dict(project_original)
    # Intermediate and output format defaults always target PNG frames -> H.264 MP4
    effective["file_format"] = defaults["default_profile"].get("file_format", "PNG")
    effective["color_mode"] = project_original.get("color_mode") or defaults["default_profile"].get("color_mode", "RGBA")
    effective["color_depth"] = project_original.get("color_depth") or defaults["default_profile"].get("color_depth", "8")
    effective["retime_to_fps"] = bool(overrides.pop("retime_to_fps", False))

    mode = "preserve_project"
    if not preserve and not preset_name:
        preset_name = "1080p60"

    if preset_name:
        presets = defaults.get("presets", {})
        if preset_name not in presets:
            raise ValueError(f"Unknown render preset '{preset_name}'. Valid presets: {sorted(presets)}")
        for key, val in presets[preset_name].items():
            effective[key] = val
        mode = f"preset:{preset_name}"

    allowed_keys = {
        "scene_name",
        "resolution_x",
        "resolution_y",
        "resolution_percentage",
        "fps",
        "fps_base",
        "frame_start",
        "frame_end",
        "frame_step",
        "engine",
        "samples",
        "file_format",
        "color_mode",
        "color_depth",
    }
    applied_overrides: dict[str, Any] = {}
    for key, val in overrides.items():
        if val is None:
            continue
        if key not in allowed_keys:
            raise ValueError(f"Unsupported render setting override: '{key}'")
        effective[key] = val
        applied_overrides[key] = val

    if applied_overrides:
        mode = "custom_override" if mode == "preserve_project" else f"{mode}+override"

    fps_val = float(effective["fps"])
    fps_base = float(effective.get("fps_base") or 1.0)
    effective["effective_fps"] = round(fps_val / fps_base, 6)

    orig_eff_fps = float(project_original.get("effective_fps") or project_original["fps"])
    if abs(effective["effective_fps"] - orig_eff_fps) > 1e-3 and not effective["retime_to_fps"]:
        warnings.append(
            f"Effective FPS overridden from {orig_eff_fps} to {effective['effective_fps']} without retiming; "
            f"rendered frames ({effective['frame_start']}..{effective['frame_end']}) will play at {effective['effective_fps']} FPS."
        )

    return mode, effective, warnings


def _build_files_index(project_dir: Path) -> list[dict[str, Any]]:
    """Index all source and asset files with size and SHA-256."""
    files_list: list[dict[str, Any]] = []
    for sub in ("source", "assets"):
        root = project_dir / sub
        if not root.exists():
            continue
        for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
            rel = file_path.relative_to(project_dir).as_posix()
            files_list.append(
                {
                    "relpath": rel,
                    "size_bytes": file_path.stat().st_size,
                    "sha256": common.compute_sha256(file_path),
                }
            )
    return files_list


def export_blender_project(
    blend_path: str | Path,
    config_path: str | Path | None = None,
    project_id: str | None = None,
    overrides: dict[str, Any] | None = None,
    audio_path: str | Path | None = None,
    remote_project_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Package a saved .blend file and all dependencies into an isolated staging directory."""
    config = common.load_config(config_path)
    source_blend = Path(blend_path).resolve()
    if not source_blend.exists() or not source_blend.is_file():
        raise FileNotFoundError(f"Blender file not found: {source_blend}")
    if source_blend.suffix.lower() != ".blend":
        raise ValueError(f"Expected a .blend file, got: {source_blend.name}")

    if config["local"].get("allow_local_render", False):
        raise RuntimeError("Safety configuration violation: local.allow_local_render must remain false.")

    c_space = (
        common.check_disk_space("C:\\", config["local"].get("min_free_disk_mb_c", 500))
        if os.name == "nt" and Path("C:\\").exists()
        else {"ok": True, "free_mb": 99999}
    )
    staging_root = common.resolve_path(config["local"]["staging_dir"])
    staging_root.mkdir(parents=True, exist_ok=True)
    ws_space = common.check_disk_space(staging_root, config["local"].get("min_free_disk_mb_workspace", 1024))
    if not ws_space["ok"]:
        raise RuntimeError(
            f"Insufficient workspace disk space on {ws_space['path']}: "
            f"{ws_space['free_mb']} MB free < {ws_space['min_required_mb']} MB required."
        )

    blender_exe = common.find_executable(
        config["local"].get("blender_executable"),
        ["blender"],
    )
    if not blender_exe:
        raise FileNotFoundError(
            "Blender executable not found. Configure local.blender_executable in config/render_config.json."
        )

    known_ids = set(common.collect_local_project_ids(config))
    if remote_project_ids:
        known_ids.update(remote_project_ids)
    allocated_id = project_id or common.next_project_id(sorted(known_ids))

    project_dir = staging_root / allocated_id
    if project_dir.exists() and any(project_dir.iterdir()):
        raise FileExistsError(f"Staging directory already exists and is non-empty: {project_dir}")

    for sub in ("source", "assets", "frames", "output", "logs"):
        (project_dir / sub).mkdir(parents=True, exist_ok=True)

    logger = common.setup_logger("blender_export", config["local"].get("logs_dir"), project_id=allocated_id)
    if not c_space["ok"]:
        logger.warning(
            "Low free space on C: drive (%.1f MB). Keeping all staging/logs on workspace drive.",
            c_space["free_mb"],
        )

    staged_blend = project_dir / "source" / source_blend.name
    if staged_blend.resolve() == source_blend:
        raise RuntimeError("Safety abort: staged .blend path matches original .blend path.")

    supplied_audio_relpath = None
    if audio_path:
        src_audio = Path(audio_path).resolve()
        if not src_audio.exists() or not src_audio.is_file():
            raise FileNotFoundError(f"Supplied audio track not found: {src_audio}")
        dst_audio = project_dir / "assets" / "audio" / src_audio.name
        dst_audio.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_audio, dst_audio)
        supplied_audio_relpath = dst_audio.relative_to(project_dir).as_posix()

    fd, report_tmp = tempfile.mkstemp(dir=str(project_dir / "logs"), prefix="package_report_", suffix=".json")
    os.close(fd)

    overrides_copy = dict(overrides or {})
    requested_scene = overrides_copy.get("scene_name")

    cmd = [
        blender_exe,
        "--background",
        str(source_blend),
        "--python",
        str(Path(__file__).resolve()),
        "--",
        "--internal-package",
        "--project-dir",
        str(project_dir),
        "--blend-out",
        str(staged_blend),
        "--report",
        str(report_tmp),
    ]
    if requested_scene:
        cmd.extend(["--scene", str(requested_scene)])
    if supplied_audio_relpath:
        cmd.extend(["--has-external-audio"])

    logger.info("Running background Blender dependency packager on copy for %s", source_blend.name)
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    (project_dir / "logs" / "blender_export_subprocess.log").write_text(
        f"COMMAND: {' '.join(cmd)}\nRETURN CODE: {proc.returncode}\n\nSTDOUT:\n{proc.stdout}\n\nSTDERR:\n{proc.stderr}\n",
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Blender background packaging failed (exit {proc.returncode}). "
            f"See {project_dir / 'logs' / 'blender_export_subprocess.log'}"
        )

    report = common.load_json(report_tmp)
    try:
        os.unlink(report_tmp)
    except OSError:
        pass

    scene_info = report["scene_inspection"]
    if supplied_audio_relpath:
        scene_info["audio_tracks"].insert(
            0,
            {"source": "external_supplied", "relpath": supplied_audio_relpath},
        )

    project_original = {
        "scene_name": scene_info["active_scene"],
        "resolution_x": scene_info["resolution_x"],
        "resolution_y": scene_info["resolution_y"],
        "resolution_percentage": scene_info["resolution_percentage"],
        "fps": scene_info["fps"],
        "fps_base": scene_info["fps_base"],
        "effective_fps": scene_info["effective_fps"],
        "frame_start": scene_info["frame_start"],
        "frame_end": scene_info["frame_end"],
        "frame_step": scene_info["frame_step"],
        "engine": scene_info["render_engine"],
        "samples": scene_info["samples"],
        "file_format": scene_info["file_format"],
        "color_mode": scene_info["color_mode"],
        "color_depth": scene_info["color_depth"],
    }

    mode, effective, override_warnings = _compute_effective_settings(
        project_original, config, overrides=overrides_copy
    )

    manifest = common.load_template()
    now = common.utc_now_iso()
    manifest["project_id"] = allocated_id
    manifest["project_name"] = source_blend.stem
    manifest["created_at_utc"] = now
    manifest["updated_at_utc"] = now
    manifest["status"] = "prepared"
    manifest["source_blend"] = {
        "original_path": str(source_blend),
        "packaged_relpath": staged_blend.relative_to(project_dir).as_posix(),
        "sha256": common.compute_sha256(staged_blend),
        "size_bytes": staged_blend.stat().st_size,
        "blender_version": report["blender_version"],
        "is_packed": report["is_packed"],
    }
    manifest["scene_inspection"] = scene_info
    manifest["render_settings"] = {
        "mode": mode,
        "project_original": project_original,
        "overrides": {k: v for k, v in (overrides or {}).items() if v is not None},
        "effective": effective,
    }
    deps = report["dependencies"]
    deps["warnings"].extend(override_warnings)
    manifest["dependencies"] = deps
    manifest["files"] = _build_files_index(project_dir)
    manifest["drive"]["root_folder_name"] = config["google_drive"]["root_folder_name"]
    manifest["rendering"]["batch_size"] = int(config["colab"].get("batch_size", 20))

    manifest_path = project_dir / "project_manifest.json"
    common.save_json_atomic(manifest_path, manifest)
    common.register_project_locally(config, manifest)
    logger.info(
        "Packaged %s as %s (%d files, %d unresolved dependencies)",
        source_blend.name,
        allocated_id,
        len(manifest["files"]),
        len(deps["unresolved"]),
    )
    return {
        "project_id": allocated_id,
        "project_dir": str(project_dir),
        "manifest_path": str(manifest_path),
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# Internal Blender-side packaging code (runs ONLY inside `blender --background`)
# ---------------------------------------------------------------------------

def _unique_dest_path(target_dir: Path, filename: str, used: set[Path]) -> Path:
    """Create a collision-free destination path inside target_dir."""
    target_dir.mkdir(parents=True, exist_ok=True)
    candidate = target_dir / filename
    counter = 1
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    while candidate in used or candidate.exists():
        candidate = target_dir / f"{stem}_{counter}{suffix}"
        counter += 1
    used.add(candidate)
    return candidate


def _copy_and_record(
    src: Path,
    dst_dir: Path,
    project_dir: Path,
    datablock_type: str,
    name: str,
    used_paths: set[Path],
    copied_list: list[dict[str, Any]],
) -> Path:
    """Copy an external dependency into staging assets/ and record metadata."""
    dst = _unique_dest_path(dst_dir, src.name, used_paths)
    shutil.copy2(src, dst)
    copied_list.append(
        {
            "datablock_type": datablock_type,
            "name": name,
            "original_path": str(src),
            "packaged_relpath": dst.relative_to(project_dir).as_posix(),
            "size_bytes": dst.stat().st_size,
        }
    )
    return dst


def _copy_tree_contents(
    src_dir: Path,
    dst_dir: Path,
    project_dir: Path,
    datablock_type: str,
    name: str,
    copied_list: list[dict[str, Any]],
) -> None:
    """Copy a directory (such as a physics or fluid cache) into assets/."""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    for item in sorted(p for p in dst_dir.rglob("*") if p.is_file()):
        copied_list.append(
            {
                "datablock_type": datablock_type,
                "name": name,
                "original_path": str(src_dir / item.relative_to(dst_dir)),
                "packaged_relpath": item.relative_to(project_dir).as_posix(),
                "size_bytes": item.stat().st_size,
            }
        )


def _find_matching_udim_or_sequence_files(abs_path: Path, is_udim: bool) -> list[Path]:
    """Find UDIM tile files or image sequence frames matching an image path."""
    parent = abs_path.parent
    if not parent.exists():
        return []
    name = abs_path.name
    if is_udim:
        if "<UDIM>" in name:
            pattern = "^" + re.escape(name).replace(re.escape("<UDIM>"), r"\d{4}") + "$"
        else:
            pattern = "^" + re.sub(r"\d{4}", r"\\d{4}", re.escape(name)) + "$"
    else:
        pattern = "^" + re.sub(r"\\d+", r"\\d+", re.escape(name)) + "$"
    regex = re.compile(pattern, re.IGNORECASE)
    return sorted(p for p in parent.iterdir() if p.is_file() and regex.match(p.name))


def _copy_point_cache(
    pc: Any,
    label: str,
    blend_out: Path,
    project_dir: Path,
    assets_dir: Path,
    copied_list: list[dict[str, Any]],
    unresolved: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    """Copy an external or internal disk point cache into staging if present."""
    import bpy  # noqa: PLC0415

    if not getattr(pc, "use_disk_cache", False):
        return
    if getattr(pc, "use_external", False) and getattr(pc, "filepath", ""):
        abs_pc = Path(bpy.path.abspath(pc.filepath))
        if abs_pc.exists() and abs_pc.is_dir():
            safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", label)
            dst_pc = assets_dir / "caches" / "point_caches" / safe_label
            _copy_tree_contents(abs_pc, dst_pc, project_dir, "point_cache", label, copied_list)
            pc.filepath = bpy.path.relpath(str(dst_pc), start=str(blend_out.parent))
        else:
            unresolved.append(
                {
                    "datablock_type": "point_cache",
                    "name": label,
                    "raw_path": pc.filepath,
                    "reason": "External point cache directory not found on disk",
                }
            )
    elif bpy.data.filepath:
        orig_blend = Path(bpy.data.filepath)
        internal_cache = orig_blend.parent / f"blendcache_{orig_blend.stem}"
        if internal_cache.exists() and internal_cache.is_dir():
            dst_internal = blend_out.parent / f"blendcache_{blend_out.stem}"
            if not dst_internal.exists():
                _copy_tree_contents(
                    internal_cache, dst_internal, project_dir, "blendcache", orig_blend.stem, copied_list
                )
        elif not getattr(pc, "is_baked", False):
            warnings.append(f"Disk cache enabled on '{label}' but no baked cache directory was found.")


def _run_internal_blender_package(argv: list[str]) -> int:
    """Run inside Blender `--background` to inspect, pack, remap, and copy assets."""
    import bpy  # noqa: PLC0415

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--internal-package", action="store_true")
    parser.add_argument("--project-dir", required=True)
    parser.add_argument("--blend-out", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--scene", default=None)
    parser.add_argument("--has-external-audio", action="store_true")
    args, _ = parser.parse_known_args(argv)

    project_dir = Path(args.project_dir).resolve()
    blend_out = Path(args.blend_out).resolve()
    if bpy.data.filepath and Path(bpy.data.filepath).resolve() == blend_out:
        raise RuntimeError("Internal safety check failed: blend_out equals opened blend file.")

    if args.scene:
        if args.scene not in bpy.data.scenes:
            raise RuntimeError(f"Scene '{args.scene}' not found. Available: {[s.name for s in bpy.data.scenes]}")
        scene = bpy.data.scenes[args.scene]
    else:
        scene = bpy.context.scene

    assets_dir = project_dir / "assets"
    used_paths: set[Path] = set()
    external_copied: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    warnings: list[str] = []

    # Collect scene metadata before modifying paths on the staging copy
    samples = None
    if scene.render.engine == "CYCLES" and hasattr(scene, "cycles"):
        samples = getattr(scene.cycles, "samples", None)
    elif hasattr(scene, "eevee"):
        samples = getattr(scene.eevee, "taa_render_samples", None)

    seq_ed = getattr(scene, "sequence_editor", None)
    strips = []
    if seq_ed is not None:
        strips = list(getattr(seq_ed, "strips_all", None) or getattr(seq_ed, "sequences_all", None) or [])
    sound_strips = [
        {
            "name": getattr(s, "name", ""),
            "frame_start": getattr(s, "frame_start", None),
            "frame_final_duration": getattr(s, "frame_final_duration", None),
            "filepath": getattr(getattr(s, "sound", None), "filepath", ""),
        }
        for s in strips
        if getattr(s, "type", "") == "SOUND"
    ]

    audio_tracks: list[dict[str, Any]] = []
    if sound_strips and not args.has_external_audio:
        mixdown_path = assets_dir / "audio" / "vse_mixdown.wav"
        mixdown_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            bpy.ops.sound.mixdown(
                filepath=str(mixdown_path),
                check_existing=False,
                container="WAV",
                codec="PCM",
                format="S16",
            )
            if mixdown_path.exists() and mixdown_path.stat().st_size > 44:
                audio_tracks.append(
                    {
                        "source": "vse_mixdown",
                        "relpath": mixdown_path.relative_to(project_dir).as_posix(),
                        "strips": sound_strips,
                    }
                )
        except Exception as exc:
            warnings.append(f"Detected VSE audio strips but could not export mixdown: {exc}")

    # Feature detection
    armatures = [obj.name for obj in bpy.data.objects if obj.type == "ARMATURE"]
    actions = [act.name for act in bpy.data.actions]
    particle_systems = []
    geometry_nodes = []
    caches_info = []

    for obj in bpy.data.objects:
        for psys in obj.particle_systems:
            pc = psys.point_cache
            p_info = {
                "object": obj.name,
                "system": psys.name,
                "type": psys.settings.type if psys.settings else "",
                "is_baked": bool(getattr(pc, "is_baked", False)),
                "use_disk_cache": bool(getattr(pc, "use_disk_cache", False)),
                "filepath": getattr(pc, "filepath", ""),
            }
            particle_systems.append(p_info)
            _copy_point_cache(
                pc,
                f"{obj.name}.{psys.name}",
                blend_out,
                project_dir,
                assets_dir,
                external_copied,
                unresolved,
                warnings,
            )
            if not p_info["is_baked"] and not p_info["use_disk_cache"]:
                warnings.append(
                    f"Particle system '{psys.name}' on '{obj.name}' is not baked; bake before cloud batch rendering."
                )

        for mod in obj.modifiers:
            if mod.type == "NODES" and getattr(mod, "node_group", None):
                ng = mod.node_group
                has_sim_or_bake = any(
                    n.type in {"SIMULATION_INPUT", "SIMULATION_OUTPUT", "BAKE"}
                    for n in ng.nodes
                )
                geometry_nodes.append(
                    {
                        "object": obj.name,
                        "modifier": mod.name,
                        "node_group": ng.name,
                        "has_simulation_or_bake": has_sim_or_bake,
                    }
                )
                if has_sim_or_bake:
                    warnings.append(
                        f"Geometry Nodes '{ng.name}' on '{obj.name}' uses Simulation/Bake nodes; ensure caches are baked."
                    )

            if mod.type == "FLUID" and getattr(mod, "fluid_type", "") == "DOMAIN":
                dom = mod.domain_settings
                cache_dir_raw = getattr(dom, "cache_directory", "")
                caches_info.append({"kind": "FLUID", "object": obj.name, "filepath": cache_dir_raw})
                if cache_dir_raw:
                    abs_cache = Path(bpy.path.abspath(cache_dir_raw))
                    if abs_cache.exists() and abs_cache.is_dir():
                        dst_cache = assets_dir / "caches" / "fluid" / obj.name
                        _copy_tree_contents(
                            abs_cache, dst_cache, project_dir, "fluid_cache", obj.name, external_copied
                        )
                        dom.cache_directory = bpy.path.relpath(str(dst_cache), start=str(blend_out.parent))
                    else:
                        unresolved.append(
                            {
                                "datablock_type": "fluid_cache",
                                "name": obj.name,
                                "raw_path": cache_dir_raw,
                                "reason": "Fluid cache directory does not exist on disk",
                            }
                        )

            if hasattr(mod, "point_cache") and mod.point_cache is not None:
                _copy_point_cache(
                    mod.point_cache,
                    f"{obj.name}.{mod.name}",
                    blend_out,
                    project_dir,
                    assets_dir,
                    external_copied,
                    unresolved,
                    warnings,
                )

    # Attempt standard Blender packing (packs single FILE images, supported fonts/sounds)
    try:
        bpy.ops.file.pack_all()
    except Exception as exc:
        warnings.append(f"pack_all reported non-fatal notice: {exc}")

    packed_count = 0
    external_textures = []
    for img in bpy.data.images:
        if img.source in {"GENERATED", "VIEWER"}:
            continue
        if img.packed_file is not None:
            packed_count += 1
            external_textures.append({"name": img.name, "source": img.source, "packed": True})
            continue
        raw_fp = img.filepath
        if not raw_fp:
            continue
        abs_fp = Path(bpy.path.abspath(raw_fp, library=img.library))
        external_textures.append({"name": img.name, "source": img.source, "packed": False, "path": raw_fp})
        if img.source in {"TILED", "SEQUENCE"}:
            matched = _find_matching_udim_or_sequence_files(abs_fp, is_udim=(img.source == "TILED"))
            if matched:
                sub = "textures" if img.source == "TILED" else "sequences"
                target_dir = assets_dir / sub / re.sub(r"[^A-Za-z0-9._-]+", "_", img.name)
                copied_first = None
                for item in matched:
                    dst = _copy_and_record(
                        item, target_dir, project_dir, f"image_{img.source.lower()}", img.name, used_paths, external_copied
                    )
                    if item.name == abs_fp.name or copied_first is None:
                        copied_first = dst
                if copied_first is not None:
                    new_name = abs_fp.name if img.source == "TILED" and "<UDIM>" in abs_fp.name else copied_first.name
                    img.filepath = bpy.path.relpath(str(target_dir / new_name), start=str(blend_out.parent))
            else:
                unresolved.append(
                    {
                        "datablock_type": f"image_{img.source.lower()}",
                        "name": img.name,
                        "raw_path": raw_fp,
                        "reason": "Matching UDIM/sequence files not found on disk",
                    }
                )
        elif abs_fp.exists() and abs_fp.is_file():
            sub = "movies" if img.source == "MOVIE" else "textures"
            dst = _copy_and_record(
                abs_fp, assets_dir / sub, project_dir, f"image_{img.source.lower()}", img.name, used_paths, external_copied
            )
            img.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {
                    "datablock_type": "image",
                    "name": img.name,
                    "raw_path": raw_fp,
                    "reason": f"Image file missing at {abs_fp}",
                }
            )

    fonts_info = []
    for fnt in bpy.data.fonts:
        if not fnt.filepath or fnt.filepath == "<builtin>":
            continue
        fonts_info.append(fnt.filepath)
        if fnt.packed_file is not None:
            packed_count += 1
            continue
        abs_fp = Path(bpy.path.abspath(fnt.filepath, library=fnt.library))
        if abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "fonts", project_dir, "font", fnt.name, used_paths, external_copied
            )
            fnt.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {"datablock_type": "font", "name": fnt.name, "raw_path": fnt.filepath, "reason": "Font file missing"}
            )

    sounds_info = []
    for snd in bpy.data.sounds:
        if not snd.filepath:
            continue
        sounds_info.append(snd.filepath)
        if snd.packed_file is not None:
            packed_count += 1
            continue
        abs_fp = Path(bpy.path.abspath(snd.filepath, library=snd.library))
        if abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "sounds", project_dir, "sound", snd.name, used_paths, external_copied
            )
            snd.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {"datablock_type": "sound", "name": snd.name, "raw_path": snd.filepath, "reason": "Sound file missing"}
            )

    movies_info = []
    for clip in bpy.data.movieclips:
        if not clip.filepath:
            continue
        movies_info.append(clip.filepath)
        abs_fp = Path(bpy.path.abspath(clip.filepath, library=clip.library))
        if abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "movies", project_dir, "movieclip", clip.name, used_paths, external_copied
            )
            clip.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {
                    "datablock_type": "movieclip",
                    "name": clip.name,
                    "raw_path": clip.filepath,
                    "reason": "MovieClip file missing",
                }
            )

    volumes_info = []
    for vol in getattr(bpy.data, "volumes", []):
        if not vol.filepath:
            continue
        volumes_info.append(vol.filepath)
        abs_fp = Path(bpy.path.abspath(vol.filepath, library=vol.library))
        if getattr(vol, "is_sequence", False) and abs_fp.parent.exists():
            matched = _find_matching_udim_or_sequence_files(abs_fp, is_udim=False)
            if matched:
                vdir = assets_dir / "volumes" / re.sub(r"[^A-Za-z0-9._-]+", "_", vol.name)
                first_dst = None
                for item in matched:
                    dst = _copy_and_record(
                        item, vdir, project_dir, "volume_sequence", vol.name, used_paths, external_copied
                    )
                    if item.name == abs_fp.name or first_dst is None:
                        first_dst = dst
                if first_dst is not None:
                    vol.filepath = bpy.path.relpath(str(first_dst), start=str(blend_out.parent))
            else:
                unresolved.append(
                    {"datablock_type": "volume_sequence", "name": vol.name, "raw_path": vol.filepath, "reason": "Volume sequence missing"}
                )
        elif abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "volumes", project_dir, "volume", vol.name, used_paths, external_copied
            )
            vol.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {"datablock_type": "volume", "name": vol.name, "raw_path": vol.filepath, "reason": "Volume file missing"}
            )

    for cf in getattr(bpy.data, "cache_files", []):
        if not cf.filepath:
            continue
        caches_info.append({"kind": "CACHE_FILE", "name": cf.name, "filepath": cf.filepath})
        abs_fp = Path(bpy.path.abspath(cf.filepath, library=cf.library))
        if abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "caches" / "alembic_usd", project_dir, "cache_file", cf.name, used_paths, external_copied
            )
            cf.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
        else:
            unresolved.append(
                {"datablock_type": "cache_file", "name": cf.name, "raw_path": cf.filepath, "reason": "Cache file missing"}
            )

    linked_libraries_info = []
    for lib in bpy.data.libraries:
        if not lib.filepath:
            continue
        linked_libraries_info.append({"name": lib.name, "filepath": lib.filepath})
        abs_fp = Path(bpy.path.abspath(lib.filepath))
        if abs_fp.exists() and abs_fp.is_file():
            dst = _copy_and_record(
                abs_fp, assets_dir / "libraries", project_dir, "library", lib.name, used_paths, external_copied
            )
            lib.filepath = bpy.path.relpath(str(dst), start=str(blend_out.parent))
            warnings.append(
                f"Linked library '{lib.name}' was copied to {dst.name}; ensure assets inside that library are packed or self-contained."
            )
        else:
            unresolved.append(
                {"datablock_type": "library", "name": lib.name, "raw_path": lib.filepath, "reason": "Linked .blend file missing"}
            )

    blend_out.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(blend_out), compress=True)

    total_frames = len(range(scene.frame_start, scene.frame_end + 1, max(1, scene.frame_step)))
    eff_fps = round(float(scene.render.fps) / float(scene.render.fps_base or 1.0), 6)

    report = {
        "blender_version": bpy.app.version_string,
        "is_packed": packed_count > 0 or (len(unresolved) == 0 and len(external_copied) == 0),
        "scene_inspection": {
            "active_scene": scene.name,
            "scenes": [s.name for s in bpy.data.scenes],
            "active_camera": scene.camera.name if scene.camera else None,
            "cameras": [obj.name for obj in scene.objects if obj.type == "CAMERA"],
            "frame_start": int(scene.frame_start),
            "frame_end": int(scene.frame_end),
            "frame_step": int(scene.frame_step),
            "total_frames": total_frames,
            "fps": int(scene.render.fps),
            "fps_base": float(scene.render.fps_base),
            "effective_fps": eff_fps,
            "render_engine": scene.render.engine,
            "resolution_x": int(scene.render.resolution_x),
            "resolution_y": int(scene.render.resolution_y),
            "resolution_percentage": int(scene.render.resolution_percentage),
            "samples": samples,
            "file_format": scene.render.image_settings.file_format,
            "color_mode": scene.render.image_settings.color_mode,
            "color_depth": scene.render.image_settings.color_depth,
            "has_audio_strips": len(sound_strips) > 0,
            "audio_tracks": audio_tracks,
            "features_detected": {
                "armatures": armatures,
                "actions": actions,
                "particle_systems": particle_systems,
                "geometry_nodes": geometry_nodes,
                "linked_libraries": linked_libraries_info,
                "caches": caches_info,
                "external_textures": external_textures,
                "fonts": fonts_info,
                "sounds": sounds_info,
                "movies": movies_info,
                "volumes": volumes_info,
            },
        },
        "dependencies": {
            "packed_count": packed_count,
            "external_copied": external_copied,
            "unresolved": unresolved,
            "warnings": warnings,
        },
    }

    with open(args.report, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    return 0


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Package a Blender .blend project for cloud rendering.")
    parser.add_argument("--blend", required=True, help="Path to saved .blend file.")
    parser.add_argument("--config", default=None, help="Path to render_config.json.")
    parser.add_argument("--project-id", default=None, help="Explicit project ID (default: auto-increment).")
    parser.add_argument("--preset", default=None, help="Render preset (e.g. 1080p60, 4k60).")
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
    parser.add_argument("--audio", default=None, help="Optional external audio track path.")
    args = parser.parse_args()

    overrides = {
        "preset": args.preset,
        "resolution_x": args.res_x,
        "resolution_y": args.res_y,
        "resolution_percentage": args.res_pct,
        "fps": args.fps,
        "frame_start": args.frame_start,
        "frame_end": args.frame_end,
        "frame_step": args.frame_step,
        "engine": args.engine,
        "samples": args.samples,
        "scene_name": args.scene,
    }
    result = export_blender_project(
        blend_path=args.blend,
        config_path=args.config,
        project_id=args.project_id,
        overrides=overrides,
        audio_path=args.audio,
    )
    print(json.dumps({"project_id": result["project_id"], "manifest_path": result["manifest_path"]}, indent=2))
    return 0


if __name__ == "__main__":
    if "--internal-package" in sys.argv:
        idx = sys.argv.index("--") + 1 if "--" in sys.argv else 1
        sys.exit(_run_internal_blender_package(sys.argv[idx:]))
    sys.exit(_cli_main())
