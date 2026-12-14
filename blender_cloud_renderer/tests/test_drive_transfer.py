"""Tests for Google Drive transfer logic, retry/resume, quota checks, and monitoring."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PACKAGE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import drive_transfer
import render_manager
import render_monitor


class _MockRequest:
    def __init__(self, fn):
        self._fn = fn
        self._done = False

    def execute(self):
        return self._fn()

    def next_chunk(self):
        if not self._done:
            self._done = True
            return None, self._fn()
        return None, {}


class _MockFilesResource:
    def __init__(self, store: dict[str, Any], free_bytes: int = 10 * 1024**3):
        self.store = store
        self.free_bytes = free_bytes
        self.upload_calls = 0

    def _next_id(self) -> str:
        self.store["seq"] += 1
        return f"id_{self.store['seq']}"

    def list(self, q: str = "", spaces: str = "drive", fields: str = "", pageSize: int = 100, pageToken=None):
        def _exec():
            items = []
            for fid, rec in self.store["items"].items():
                if rec.get("trashed"):
                    continue
                if f"'{rec['parent']}' in parents" not in q:
                    continue
                if "mimeType = 'application/vnd.google-apps.folder'" in q and rec["mimeType"] != drive_transfer.DRIVE_FOLDER_MIME:
                    continue
                if "name = '" in q:
                    wanted = q.split("name = '", 1)[1].split("'", 1)[0]
                    if rec["name"] != wanted:
                        continue
                items.append({k: v for k, v in rec.items() if k not in ("content", "parent", "trashed")})
            return {"files": items}
        return _MockRequest(_exec)

    def create(self, body: dict[str, Any], media_body: Any = None, fields: str = ""):
        def _exec():
            fid = self._next_id()
            parent = (body.get("parents") or ["root"])[0]
            content = b""
            if media_body is not None:
                self.upload_calls += 1
                content = Path(media_body._filename).read_bytes()
            rec = {
                "id": fid,
                "name": body["name"],
                "mimeType": body.get("mimeType", "application/octet-stream"),
                "parent": parent,
                "size": str(len(content)),
                "md5Checksum": hashlib.md5(content).hexdigest() if media_body is not None else "",
                "content": content,
                "trashed": False,
            }
            self.store["items"][fid] = rec
            return {k: v for k, v in rec.items() if k not in ("content", "parent", "trashed")}
        return _MockRequest(_exec)

    def update(self, fileId: str, media_body: Any, fields: str = ""):
        def _exec():
            self.upload_calls += 1
            content = Path(media_body._filename).read_bytes()
            rec = self.store["items"][fileId]
            rec["content"] = content
            rec["size"] = str(len(content))
            rec["md5Checksum"] = hashlib.md5(content).hexdigest()
            return {k: v for k, v in rec.items() if k not in ("content", "parent", "trashed")}
        return _MockRequest(_exec)

    def get_media(self, fileId: str):
        rec = self.store["items"][fileId]
        # Google MediaIoBaseDownload expects a request with .uri/.execute or next_chunk;
        # we provide a tiny shim compatible with _MockDownloader or monkeypatched download.
        return {"fileId": fileId, "bytes": rec["content"]}


class _MockAboutResource:
    def __init__(self, limit_bytes: int, usage_bytes: int):
        self.limit_bytes = limit_bytes
        self.usage_bytes = usage_bytes

    def get(self, fields: str = ""):
        return _MockRequest(
            lambda: {
                "user": {"emailAddress": "tester@example.com", "displayName": "Tester"},
                "storageQuota": {"limit": str(self.limit_bytes), "usage": str(self.usage_bytes)},
            }
        )


class _MockDriveService:
    def __init__(self, limit_bytes: int = 15 * 1024**3, usage_bytes: int = 1024**3):
        self.store: dict[str, Any] = {"seq": 0, "items": {}}
        self._files = _MockFilesResource(self.store)
        self._about = _MockAboutResource(limit_bytes, usage_bytes)

    def files(self):
        return self._files

    def about(self):
        return self._about


def _patch_downloader(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeMediaIoBaseDownload:
        def __init__(self, fd, request, chunksize=None):
            self.fd = fd
            self.data = request["bytes"]
            self.done = False

        def next_chunk(self):
            if not self.done:
                self.fd.write(self.data)
                self.done = True
            return None, True

    import googleapiclient.http
    monkeypatch.setattr(googleapiclient.http, "MediaIoBaseDownload", _FakeMediaIoBaseDownload)


def test_missing_oauth_client_secrets_raises_clear_error(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(common.load_config()))
    cfg["google_drive"]["client_secrets_file"] = str(tmp_path / "missing_client.json")
    cfg["google_drive"]["token_file"] = str(tmp_path / "missing_token.json")
    with pytest.raises(drive_transfer.DriveAuthError, match="client secrets file not found"):
        drive_transfer.build_drive_service(cfg)


def test_drive_upload_resume_skip_and_remote_monitoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_downloader(monkeypatch)
    cfg = json.loads(json.dumps(common.load_config()))
    cfg["local"]["staging_dir"] = str(tmp_path / "staging")
    cfg["local"]["logs_dir"] = str(tmp_path / "logs")
    cfg["local"]["registry_file"] = str(tmp_path / "project_registry.json")
    cfg["colab"]["notebook_path"] = str(PACKAGE_ROOT / "colab" / "Blender_Cloud_Renderer.ipynb")
    cfg["colab"]["min_valid_png_bytes"] = 10
    cfg_path = tmp_path / "cfg.json"
    common.save_json_atomic(cfg_path, cfg)

    pdir = tmp_path / "staging" / "Project_001"
    for sub in ("source", "assets/textures", "frames", "output", "logs"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    blend = pdir / "source" / "demo.blend"
    blend.write_bytes(b"BLENDER_TEST_PAYLOAD")
    tex = pdir / "assets" / "textures" / "wood.png"
    tex.write_bytes(b"PNG_TEXTURE_BYTES")

    manifest = common.load_template()
    manifest["project_id"] = "Project_001"
    manifest["source_blend"]["packaged_relpath"] = "source/demo.blend"
    manifest["render_settings"]["effective"].update({"frame_start": 1, "frame_end": 3, "frame_step": 1})
    manifest["files"] = [
        {"relpath": "source/demo.blend", "size_bytes": blend.stat().st_size, "sha256": common.compute_sha256(blend)},
        {"relpath": "assets/textures/wood.png", "size_bytes": tex.stat().st_size, "sha256": common.compute_sha256(tex)},
    ]
    common.save_json_atomic(pdir / "project_manifest.json", manifest)

    service = _MockDriveService()
    client = drive_transfer.DriveClient(cfg, service=service)
    res1 = client.upload_project(pdir, upload_notebook=True)
    assert res1["uploaded_count"] == 2
    first_uploads = service.files().upload_calls
    assert first_uploads >= 4  # blend + texture + notebook + manifest

    # Re-uploading identical project skips unchanged blend, texture, notebook (resumable skip!)
    res2 = client.upload_project(pdir, upload_notebook=True)
    assert res2["notebook"]["skipped"] is True

    # Simulate 2 frames uploaded to Drive by Colab
    folders = client.ensure_project_folders("Project_001")
    for fnum in (1, 2):
        tmp_f = tmp_path / common.expected_frame_filename(fnum)
        tmp_f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"X" * 32)
        client.upload_file(tmp_f, folders["subfolders"]["frames"])

    mon = render_monitor.monitor_drive_project("Project_001", config_path=cfg_path, drive_client=client)
    assert mon["completed_count"] == 2
    assert mon["missing_frames"] == [3]
    assert mon["first_missing_frame"] == 3


def test_drive_upload_rejects_insufficient_quota(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(common.load_config()))
    pdir = tmp_path / "staging" / "Project_001"
    (pdir / "source").mkdir(parents=True, exist_ok=True)
    blend = pdir / "source" / "big.blend"
    blend.write_bytes(b"X" * 2048)
    manifest = common.load_template()
    manifest["project_id"] = "Project_001"
    manifest["files"] = [{"relpath": "source/big.blend", "size_bytes": 2048, "sha256": "abc"}]
    common.save_json_atomic(pdir / "project_manifest.json", manifest)

    # Free quota is only 500 bytes
    service = _MockDriveService(limit_bytes=1000, usage_bytes=500)
    client = drive_transfer.DriveClient(cfg, service=service)
    with pytest.raises(drive_transfer.DriveStorageError, match="Insufficient Google Drive storage"):
        client.upload_project(pdir, upload_notebook=False)


def test_finalize_and_verify_output_from_drive_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PIL import Image

    _patch_downloader(monkeypatch)
    cfg = json.loads(json.dumps(common.load_config()))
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
            "resolution_x": 128,
            "resolution_y": 128,
            "resolution_percentage": 100,
            "fps": 24,
            "effective_fps": 24.0,
            "frame_start": 1,
            "frame_end": 6,
            "frame_step": 1,
        }
    )
    common.save_json_atomic(pdir / "project_manifest.json", manifest)

    service = _MockDriveService()
    client = drive_transfer.DriveClient(cfg, service=service)
    folders = client.ensure_project_folders("Project_001")

    remote_src = tmp_path / "remote_frames"
    remote_src.mkdir()
    for fnum in range(1, 7):
        fp = remote_src / common.expected_frame_filename(fnum)
        Image.new("RGBA", (128, 128), (fnum * 30, 120, 200, 255)).save(fp)
        client.upload_file(fp, folders["subfolders"]["frames"])

    res = render_manager.finalize_and_verify_output(
        "Project_001", source="drive", config_path=cfg_path, drive_client=client
    )
    assert res["source"] == "drive_frames_encoded"
    assert res["video_metadata"]["verified"] is True
    assert res["video_metadata"]["nb_frames"] == 6
    assert Path(res["local_verified_copy"]).exists()

