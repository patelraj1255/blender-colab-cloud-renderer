"""Pre-upload validation for packaged Blender cloud rendering projects."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common

SUPPORTED_ENGINES = {"CYCLES", "BLENDER_EEVEE", "BLENDER_EEVEE_NEXT", "BLENDER_WORKBENCH"}
SUPPORTED_IMAGE_FORMATS = {"PNG", "OPEN_EXR", "OPEN_EXR_MULTILAYER", "JPEG", "TIFF"}


@dataclass
class ValidationResult:
    """Structured result of project package validation."""

    ok: bool
    project_id: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_size_bytes: int = 0
    file_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "project_id": self.project_id,
            "errors": self.errors,
            "warnings": self.warnings,
            "total_size_bytes": self.total_size_bytes,
            "file_count": self.file_count,
        }


def validate_project_package(
    project_dir: str | Path,
    allow_missing_deps: bool = False,
) -> ValidationResult:
    """Validate staged project directory, manifest schema, hashes, and render settings."""
    root = Path(project_dir).resolve()
    manifest_path = root / "project_manifest.json"
    if not manifest_path.exists():
        return ValidationResult(
            ok=False,
            project_id=root.name,
            errors=[f"Missing project_manifest.json in {root}"],
        )

    manifest = common.load_json(manifest_path)
    pid = manifest.get("project_id", root.name)
    errors: list[str] = []
    warnings: list[str] = list(manifest.get("dependencies", {}).get("warnings", []))

    for key in ("source_blend", "scene_inspection", "render_settings", "dependencies", "files"):
        if key not in manifest:
            errors.append(f"Manifest missing required top-level key: '{key}'")

    if errors:
        return ValidationResult(ok=False, project_id=pid, errors=errors, warnings=warnings)

    # Validate .blend file existence and integrity
    blend_info = manifest["source_blend"]
    blend_rel = blend_info.get("packaged_relpath", "")
    blend_file = root / blend_rel
    if not blend_rel or not blend_file.exists():
        errors.append(f"Packaged .blend file missing: {blend_rel}")
    else:
        actual_size = blend_file.stat().st_size
        if actual_size <= 0:
            errors.append(f"Packaged .blend file is empty: {blend_file}")
        elif blend_info.get("sha256") and common.compute_sha256(blend_file) != blend_info["sha256"]:
            errors.append(f"SHA-256 mismatch on packaged .blend file: {blend_rel}")

    # Validate scene camera & render settings
    scene = manifest["scene_inspection"]
    if not scene.get("active_camera"):
        errors.append(
            f"Scene '{scene.get('active_scene', 'Scene')}' has no active camera. "
            "Assign an active camera in Blender before rendering."
        )

    eff = manifest["render_settings"].get("effective", {})
    engine = eff.get("engine")
    if engine not in SUPPORTED_ENGINES:
        errors.append(f"Unsupported render engine '{engine}'. Supported: {sorted(SUPPORTED_ENGINES)}")

    img_fmt = eff.get("file_format", "PNG")
    if img_fmt not in SUPPORTED_IMAGE_FORMATS:
        errors.append(f"Unsupported intermediate image format '{img_fmt}'.")

    try:
        frame_start = int(eff["frame_start"])
        frame_end = int(eff["frame_end"])
        frame_step = int(eff.get("frame_step", 1))
        common.expected_frame_numbers(frame_start, frame_end, frame_step)
    except Exception as exc:
        errors.append(f"Invalid frame range configuration: {exc}")

    for dim_key in ("resolution_x", "resolution_y", "resolution_percentage"):
        if int(eff.get(dim_key, 0)) <= 0:
            errors.append(f"Invalid {dim_key}: {eff.get(dim_key)} (must be > 0)")

    if float(eff.get("effective_fps", 0)) <= 0:
        errors.append(f"Invalid FPS: {eff.get('effective_fps')} (must be > 0)")

    # Validate unresolved dependencies
    unresolved = manifest["dependencies"].get("unresolved", [])
    if unresolved:
        details = "; ".join(
            f"{d.get('datablock_type')}:{d.get('name')} ({d.get('raw_path')})" for d in unresolved
        )
        msg = f"{len(unresolved)} unresolved external dependencies detected: {details}"
        if allow_missing_deps:
            warnings.append(f"ALLOWED MISSING DEPS: {msg}")
        else:
            errors.append(msg)

    # Validate every packaged file hash and size
    total_size = 0
    files_index = manifest.get("files", [])
    for entry in files_index:
        rel = entry.get("relpath", "")
        target = root / rel
        if not target.exists() or not target.is_file():
            errors.append(f"Packaged file missing from staging: {rel}")
            continue
        size = target.stat().st_size
        total_size += size
        if size != entry.get("size_bytes"):
            errors.append(f"Size mismatch for {rel}: expected {entry.get('size_bytes')}, got {size}")
        elif common.compute_sha256(target) != entry.get("sha256"):
            errors.append(f"SHA-256 mismatch for packaged file: {rel}")

    return ValidationResult(
        ok=len(errors) == 0,
        project_id=pid,
        errors=errors,
        warnings=warnings,
        total_size_bytes=total_size,
        file_count=len(files_index),
    )


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Validate a staged Blender cloud project package.")
    parser.add_argument("--project-dir", required=True, help="Path to staging/Project_XXX folder.")
    parser.add_argument("--allow-missing-deps", action="store_true", help="Downgrade missing deps to warnings.")
    args = parser.parse_args()

    result = validate_project_package(args.project_dir, allow_missing_deps=args.allow_missing_deps)
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
