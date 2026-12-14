"""Automated tests for Blender export packaging and project validation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from PIL import Image

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PACKAGE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import blender_export
import common
import project_validator


def _make_test_config(tmp_path: Path) -> Path:
    base_cfg = common.load_config()
    cfg = json.loads(json.dumps(base_cfg))
    cfg["local"]["staging_dir"] = str(tmp_path / "staging")
    cfg["local"]["logs_dir"] = str(tmp_path / "logs")
    cfg["local"]["registry_file"] = str(tmp_path / "project_registry.json")
    cfg_path = tmp_path / "test_render_config.json"
    common.save_json_atomic(cfg_path, cfg)
    return cfg_path


def _create_sample_blend(
    blender_exe: str,
    blend_path: Path,
    tex_path: Path | None = None,
    with_camera: bool = True,
) -> None:
    tex_repr = repr(str(tex_path)) if tex_path else "None"
    script = f"""
import bpy
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.frame_start = 1
scene.frame_end = 10
scene.render.fps = 24
scene.render.resolution_x = 320
scene.render.resolution_y = 240
scene.render.resolution_percentage = 100
scene.render.engine = 'BLENDER_EEVEE'

bpy.ops.mesh.primitive_cube_add()
cube = bpy.context.active_object
cube.location = (0, 0, 0)
cube.keyframe_insert(data_path='location', frame=1)
cube.location = (2, 0, 0)
cube.keyframe_insert(data_path='location', frame=10)

# Geometry Nodes modifier
geo_mod = cube.modifiers.new(name='GeoTest', type='NODES')
ng = bpy.data.node_groups.new('TestGeoGroup', 'GeometryNodeTree')
geo_mod.node_group = ng

# Armature
bpy.ops.object.armature_add()

if {tex_repr}:
    img = bpy.data.images.load({tex_repr})
    mat = bpy.data.materials.new('TexMat')
    mat.use_nodes = True
    bsdf = next(n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED')
    tex_node = mat.node_tree.nodes.new('ShaderNodeTexImage')
    tex_node.image = img
    mat.node_tree.links.new(tex_node.outputs['Color'], bsdf.inputs['Base Color'])
    cube.data.materials.append(mat)

if {with_camera!r}:
    bpy.ops.object.camera_add(location=(0, -5, 2))
    scene.camera = bpy.context.active_object

bpy.ops.wm.save_as_mainfile(filepath={repr(str(blend_path))})
"""
    proc = subprocess.run(
        [blender_exe, "--background", "--python-expr", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Failed to create sample blend:\n{proc.stdout}\n{proc.stderr}"


def test_export_and_validate_with_external_texture_and_overrides(tmp_path: Path) -> None:
    cfg_path = _make_test_config(tmp_path)
    cfg = common.load_config(cfg_path)
    blender_exe = common.find_executable(cfg["local"]["blender_executable"], ["blender"])
    assert blender_exe is not None

    tex_path = tmp_path / "albedo.png"
    Image.new("RGBA", (64, 64), (200, 100, 50, 255)).save(tex_path)
    blend_path = tmp_path / "hero_scene.blend"
    _create_sample_blend(blender_exe, blend_path, tex_path=tex_path, with_camera=True)
    orig_hash = common.compute_sha256(blend_path)

    res = blender_export.export_blender_project(
        blend_path=blend_path,
        config_path=cfg_path,
        overrides={"preset": "1080p60"},
    )
    assert res["project_id"] == "Project_001"
    # Original .blend file must remain untouched
    assert common.compute_sha256(blend_path) == orig_hash

    manifest = res["manifest"]
    assert manifest["scene_inspection"]["active_camera"] is not None
    assert manifest["scene_inspection"]["features_detected"]["armatures"]
    assert manifest["scene_inspection"]["features_detected"]["geometry_nodes"]
    assert manifest["scene_inspection"]["features_detected"]["actions"]
    assert manifest["render_settings"]["effective"]["resolution_x"] == 1920
    assert manifest["render_settings"]["effective"]["resolution_y"] == 1080
    assert manifest["render_settings"]["effective"]["fps"] == 60
    assert manifest["dependencies"]["packed_count"] >= 1
    assert manifest["dependencies"]["unresolved"] == []

    val = project_validator.validate_project_package(res["project_dir"])
    assert val.ok is True
    assert val.errors == []

    # Second export increments unique ID without overwriting Project_001
    res2 = blender_export.export_blender_project(blend_path=blend_path, config_path=cfg_path)
    assert res2["project_id"] == "Project_002"

    # Tamper check: corrupt staged .blend -> validator must fail
    staged_blend = Path(res["project_dir"]) / manifest["source_blend"]["packaged_relpath"]
    staged_blend.write_bytes(b"corrupted")
    val_bad = project_validator.validate_project_package(res["project_dir"])
    assert val_bad.ok is False
    assert any("SHA-256 mismatch" in e for e in val_bad.errors)


def test_validator_rejects_missing_camera_and_missing_texture(tmp_path: Path) -> None:
    cfg_path = _make_test_config(tmp_path)
    cfg = common.load_config(cfg_path)
    blender_exe = common.find_executable(cfg["local"]["blender_executable"], ["blender"])
    assert blender_exe is not None

    tex_path = tmp_path / "temp_tex.png"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(tex_path)
    blend_path = tmp_path / "broken_scene.blend"
    _create_sample_blend(blender_exe, blend_path, tex_path=tex_path, with_camera=False)
    # Remove external texture before export to simulate broken dependency
    tex_path.unlink()

    res = blender_export.export_blender_project(blend_path=blend_path, config_path=cfg_path)
    assert len(res["manifest"]["dependencies"]["unresolved"]) == 1

    val = project_validator.validate_project_package(res["project_dir"])
    assert val.ok is False
    assert any("no active camera" in e.lower() for e in val.errors)
    assert any("unresolved external dependencies" in e.lower() for e in val.errors)
