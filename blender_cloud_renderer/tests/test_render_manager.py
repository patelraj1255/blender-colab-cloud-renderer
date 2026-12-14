"""Tests for render_manager safety guards, dry-run submit, and MCP snippet."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PACKAGE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import blender_export
import common
import render_manager


def test_mcp_inspect_and_save_snippet_is_valid_python() -> None:
    snippet = blender_export.build_mcp_inspect_and_save_code("D:/test/untitled.blend")
    ast.parse(snippet)
    assert "bpy.ops.wm.save_mainfile" in snippet
    assert "bpy.ops.render.render" not in snippet


def test_local_render_fallback_blocked(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(common.load_config()))
    cfg["local"]["allow_local_render"] = True
    cfg_path = tmp_path / "bad_cfg.json"
    common.save_json_atomic(cfg_path, cfg)

    with pytest.raises(RuntimeError, match="allow_local_render must remain false"):
        render_manager.prepare_project(blend_path=tmp_path / "a.blend", config_path=cfg_path)


def test_dry_run_submit_on_copied_workspace_blend(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(common.load_config()))
    cfg["local"]["staging_dir"] = str(tmp_path / "staging")
    cfg["local"]["logs_dir"] = str(tmp_path / "logs")
    cfg["local"]["registry_file"] = str(tmp_path / "project_registry.json")
    cfg_path = tmp_path / "cfg.json"
    common.save_json_atomic(cfg_path, cfg)

    blender_exe = common.find_executable(cfg["local"]["blender_executable"], ["blender"])
    assert blender_exe is not None
    # Create a clean self-contained test .blend inside tmp_path
    copy_blend = tmp_path / "copy_scene.blend"
    builder = (
        "import bpy; "
        "bpy.ops.wm.read_factory_settings(use_empty=True); "
        "bpy.ops.mesh.primitive_cube_add(); "
        "bpy.ops.object.camera_add(location=(0, -5, 2)); "
        "bpy.context.scene.camera = bpy.context.active_object; "
        f"bpy.ops.wm.save_as_mainfile(filepath={repr(str(copy_blend))})"
    )
    subprocess.run(
        [blender_exe, "--background", "--python-expr", builder],
        check=True,
        capture_output=True,
    )

    res = render_manager.submit_project(
        blend_path=copy_blend,
        config_path=cfg_path,
        overrides={"preset": "1080p60"},
        dry_run=True,
    )
    assert res["status"] == "dry_run_prepared"
    assert res["prepared"]["validation"]["ok"] is True
    assert res["prepared"]["project_id"] == "Project_001"
