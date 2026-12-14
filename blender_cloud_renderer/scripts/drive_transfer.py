"""Official Google Drive API v3 transfer layer with resumable uploads and verification."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common

DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}


class DriveAuthError(RuntimeError):
    """Raised when Google Drive credentials or OAuth authorization are missing/invalid."""


class DriveStorageError(RuntimeError):
    """Raised when Google Drive does not have enough free storage quota."""


def _compute_md5(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.md5()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def build_drive_service(config: dict[str, Any]) -> Any:
    """Authenticate using official Google OAuth2 Desktop or Service Account flow."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google.oauth2 import service_account
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise DriveAuthError(
            "Missing Google Drive client dependencies. Install google-api-python-client, "
            "google-auth, and google-auth-oauthlib."
        ) from exc

    drive_cfg = config["google_drive"]
    auth_mode = drive_cfg.get("auth_mode", "oauth_desktop")
    scopes = list(drive_cfg.get("scopes", ["https://www.googleapis.com/auth/drive"]))

    if auth_mode == "service_account":
        sa_path = common.resolve_path(drive_cfg["service_account_file"])
        if not sa_path.exists():
            raise DriveAuthError(
                f"Google Service Account JSON not found at {sa_path}. "
                "Place your service account key there or switch auth_mode to 'oauth_desktop'."
            )
        creds = service_account.Credentials.from_service_account_file(str(sa_path), scopes=scopes)
        return build("drive", "v3", credentials=creds, cache_discovery=False)

    if auth_mode != "oauth_desktop":
        raise DriveAuthError(f"Unsupported google_drive.auth_mode: '{auth_mode}'")

    token_path = common.resolve_path(drive_cfg["token_file"])
    secrets_path = common.resolve_path(drive_cfg["client_secrets_file"])

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), scopes)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None
        if not creds or not creds.valid:
            if not secrets_path.exists():
                raise DriveAuthError(
                    f"Google OAuth client secrets file not found at {secrets_path}.\n"
                    "Create a Desktop App OAuth 2.0 Client ID in Google Cloud Console "
                    "(with Google Drive API enabled), download the JSON file, and save it as:\n"
                    f"  {secrets_path}"
                )
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(line_buffering=True)
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets_path), scopes)
            creds = flow.run_local_server(
                port=0,
                authorization_prompt_message="Please open this URL in your browser to authorize Google Drive:\n{url}",
                success_message="Google Drive authorization succeeded! You may close this browser tab and return to Antigravity.",
            )

        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=creds, cache_discovery=False)


class DriveClient:
    """High-level wrapper over Google Drive API v3 with retries and verification."""

    def __init__(
        self,
        config: dict[str, Any],
        service: Any | None = None,
        logger: Any | None = None,
    ) -> None:
        self.config = config
        self.drive_cfg = config["google_drive"]
        self.service = service or build_drive_service(config)
        self.logger = logger or common.setup_logger("drive_transfer", config["local"].get("logs_dir"))
        self.chunk_size_bytes = int(self.drive_cfg.get("chunk_size_mb", 16)) * 1024 * 1024
        self.max_retries = int(self.drive_cfg.get("max_retries", 5))
        self.backoff_seconds = float(self.drive_cfg.get("retry_backoff_seconds", 2.0))

    def _run_with_retries(self, fn: Callable[[], Any], description: str) -> Any:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn()
            except Exception as exc:
                last_exc = exc
                status = getattr(getattr(exc, "resp", None), "status", None)
                is_transient = status in TRANSIENT_STATUS_CODES or isinstance(
                    exc, (TimeoutError, ConnectionError, OSError)
                )
                if not is_transient or attempt >= self.max_retries:
                    raise
                delay = self.backoff_seconds * (2**attempt)
                self.logger.warning(
                    "%s failed transiently (%s). Retrying in %.1fs (%d/%d)...",
                    description,
                    exc,
                    delay,
                    attempt + 1,
                    self.max_retries,
                )
                time.sleep(delay)
        raise last_exc  # pragma: no cover

    def check_account_and_quota(self) -> dict[str, Any]:
        """Verify Drive connectivity and return user + free quota bytes."""
        about = self._run_with_retries(
            lambda: self.service.about().get(fields="user(emailAddress,displayName),storageQuota").execute(),
            "Drive account check",
        )
        quota = about.get("storageQuota", {})
        limit = int(quota["limit"]) if "limit" in quota and quota["limit"] is not None else None
        usage = int(quota.get("usage", 0))
        free_bytes = (limit - usage) if limit is not None else None
        return {
            "user": about.get("user", {}),
            "limit_bytes": limit,
            "usage_bytes": usage,
            "free_bytes": free_bytes,
        }

    def list_children(
        self, parent_id: str, mime_type: str | None = None, name: str | None = None
    ) -> list[dict[str, Any]]:
        """List non-trashed children inside a Drive folder with pagination."""
        parts = [f"'{parent_id}' in parents", "trashed = false"]
        if mime_type:
            parts.append(f"mimeType = '{_escape_drive_query(mime_type)}'")
        if name:
            parts.append(f"name = '{_escape_drive_query(name)}'")
        query = " and ".join(parts)

        results: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            resp = self._run_with_retries(
                lambda pt=page_token: (
                    self.service.files()
                    .list(
                        q=query,
                        spaces="drive",
                        fields="nextPageToken, files(id, name, mimeType, size, md5Checksum, modifiedTime)",
                        pageSize=1000,
                        pageToken=pt,
                    )
                    .execute()
                ),
                f"List Drive folder {parent_id}",
            )
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def find_or_create_folder(self, name: str, parent_id: str = "root") -> str:
        """Find an existing non-trashed folder or create it."""
        existing = self.list_children(parent_id, mime_type=DRIVE_FOLDER_MIME, name=name)
        if existing:
            return existing[0]["id"]
        metadata = {"name": name, "mimeType": DRIVE_FOLDER_MIME}
        if parent_id != "root":
            metadata["parents"] = [parent_id]
        created = self._run_with_retries(
            lambda: self.service.files().create(body=metadata, fields="id").execute(),
            f"Create Drive folder '{name}'",
        )
        return created["id"]

    def ensure_root_folder(self) -> str:
        """Return folder ID of Blender_Cloud_Rendering/ in My Drive."""
        return self.find_or_create_folder(self.drive_cfg["root_folder_name"], parent_id="root")

    def list_remote_project_ids(self) -> list[str]:
        """List existing Project_NNN folders under Blender_Cloud_Rendering/."""
        root_id = self.ensure_root_folder()
        folders = self.list_children(root_id, mime_type=DRIVE_FOLDER_MIME)
        return sorted(
            f["name"] for f in folders if common.PROJECT_ID_PATTERN.match(f["name"])
        )

    def ensure_project_folders(self, project_id: str) -> dict[str, Any]:
        """Create Project_XXX and its source/assets/frames/output/logs subfolders."""
        root_id = self.ensure_root_folder()
        project_folder_id = self.find_or_create_folder(project_id, parent_id=root_id)
        subfolders: dict[str, str] = {}
        for sub in ("source", "assets", "frames", "output", "logs"):
            subfolders[sub] = self.find_or_create_folder(sub, parent_id=project_folder_id)
        return {
            "root_folder_id": root_id,
            "project_folder_id": project_folder_id,
            "subfolders": subfolders,
        }

    def _ensure_nested_folder(self, root_folder_id: str, rel_parts: tuple[str, ...]) -> str:
        current = root_folder_id
        for part in rel_parts:
            current = self.find_or_create_folder(part, parent_id=current)
        return current

    def upload_file(
        self,
        local_path: str | Path,
        parent_folder_id: str,
        remote_name: str | None = None,
        verify_hash: bool = True,
    ) -> dict[str, Any]:
        """Upload a file using resumable transfer, skipping if identical file exists."""
        from googleapiclient.http import MediaFileUpload

        src = Path(local_path).resolve()
        if not src.exists() or not src.is_file():
            raise FileNotFoundError(f"Upload file not found: {src}")

        target_name = remote_name or src.name
        local_md5 = _compute_md5(src)
        local_size = src.stat().st_size

        existing = [
            f for f in self.list_children(parent_folder_id, name=target_name)
            if f.get("mimeType") != DRIVE_FOLDER_MIME
        ]
        if existing:
            remote = existing[0]
            if remote.get("md5Checksum") == local_md5 and int(remote.get("size", -1)) == local_size:
                self.logger.info("Skipping already-verified remote file: %s", target_name)
                return {"id": remote["id"], "name": target_name, "skipped": True, "md5Checksum": local_md5}

        def _perform_upload() -> dict[str, Any]:
            media = MediaFileUpload(
                str(src),
                chunksize=max(256 * 1024, self.chunk_size_bytes),
                resumable=True,
            )
            if existing:
                request = self.service.files().update(
                    fileId=existing[0]["id"],
                    media_body=media,
                    fields="id, name, size, md5Checksum",
                )
            else:
                request = self.service.files().create(
                    body={"name": target_name, "parents": [parent_folder_id]},
                    media_body=media,
                    fields="id, name, size, md5Checksum",
                )
            response = None
            while response is None:
                _, response = request.next_chunk()
            return response

        uploaded = self._run_with_retries(_perform_upload, f"Upload {target_name}")
        if verify_hash and uploaded.get("md5Checksum") and uploaded["md5Checksum"] != local_md5:
            raise RuntimeError(
                f"Drive upload MD5 mismatch for {target_name}: local={local_md5}, remote={uploaded['md5Checksum']}"
            )
        uploaded["skipped"] = False
        return uploaded

    def download_file(self, file_id: str, local_dest: str | Path) -> Path:
        """Download a file from Google Drive to local_dest atomically."""
        from googleapiclient.http import MediaIoBaseDownload

        dest = Path(local_dest).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_name(f".{dest.name}.part")

        def _perform_download() -> None:
            request = self.service.files().get_media(fileId=file_id)
            with open(tmp_dest, "wb") as handle:
                downloader = MediaIoBaseDownload(handle, request, chunksize=self.chunk_size_bytes)
                done = False
                while not done:
                    _, done = downloader.next_chunk()

        try:
            self._run_with_retries(_perform_download, f"Download file {file_id}")
            tmp_dest.replace(dest)
        except Exception:
            if tmp_dest.exists():
                tmp_dest.unlink()
            raise
        return dest

    def read_remote_json(self, parent_folder_id: str, filename: str) -> dict[str, Any] | None:
        """Read a small JSON file directly from Drive into memory."""
        from googleapiclient.http import MediaIoBaseDownload

        matches = self.list_children(parent_folder_id, name=filename)
        if not matches:
            return None
        file_id = matches[0]["id"]

        def _fetch() -> dict[str, Any]:
            buf = io.BytesIO()
            request = self.service.files().get_media(fileId=file_id)
            downloader = MediaIoBaseDownload(buf, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return json.loads(buf.getvalue().decode("utf-8"))

        return self._run_with_retries(_fetch, f"Read JSON {filename}")

    def upload_notebook(self, notebook_path: str | Path | None = None) -> dict[str, Any]:
        """Upload or update the single reusable Colab notebook inside Blender_Cloud_Rendering/."""
        nb_path = (
            Path(notebook_path).resolve()
            if notebook_path
            else common.resolve_path(self.config["colab"]["notebook_path"])
        )
        if not nb_path.exists():
            raise FileNotFoundError(f"Colab notebook not found: {nb_path}")
        root_id = self.ensure_root_folder()
        result = self.upload_file(
            nb_path,
            parent_folder_id=root_id,
            remote_name=self.config["colab"].get("notebook_drive_name", "Blender_Cloud_Renderer.ipynb"),
        )
        return {
            "notebook_file_id": result["id"],
            "colab_url": f"https://colab.research.google.com/drive/{result['id']}",
            "skipped": result.get("skipped", False),
        }

    def upload_project(
        self,
        project_dir: str | Path,
        upload_notebook: bool = True,
    ) -> dict[str, Any]:
        """Upload validated project package to Google Drive and publish manifest last."""
        root = Path(project_dir).resolve()
        manifest_path = root / "project_manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")
        manifest = common.load_json(manifest_path)
        pid = manifest["project_id"]

        total_bytes = sum(int(f.get("size_bytes", 0)) for f in manifest.get("files", [])) + manifest_path.stat().st_size
        acct = self.check_account_and_quota()
        free_bytes = acct.get("free_bytes")
        if free_bytes is not None and free_bytes < total_bytes:
            raise DriveStorageError(
                f"Insufficient Google Drive storage: {free_bytes / (1024**2):.1f} MB free, "
                f"need {total_bytes / (1024**2):.1f} MB."
            )

        folders = self.ensure_project_folders(pid)
        folder_cache: dict[tuple[str, ...], str] = {
            ("source",): folders["subfolders"]["source"],
            ("assets",): folders["subfolders"]["assets"],
            ("frames",): folders["subfolders"]["frames"],
            ("output",): folders["subfolders"]["output"],
            ("logs",): folders["subfolders"]["logs"],
        }

        uploaded_files: list[dict[str, Any]] = []
        for entry in manifest.get("files", []):
            rel = entry["relpath"]
            rel_parts = Path(rel).parts
            top_sub = rel_parts[0]
            if top_sub not in ("source", "assets"):
                continue
            parent_tuple = rel_parts[:-1]
            if parent_tuple not in folder_cache:
                folder_cache[parent_tuple] = self._ensure_nested_folder(
                    folders["project_folder_id"], parent_tuple
                )
            res = self.upload_file(root / rel, parent_folder_id=folder_cache[parent_tuple])
            uploaded_files.append({"relpath": rel, "drive_id": res["id"], "skipped": res.get("skipped", False)})

        notebook_info = self.upload_notebook() if upload_notebook else None

        manifest["drive"] = {
            "root_folder_name": self.drive_cfg["root_folder_name"],
            "root_folder_id": folders["root_folder_id"],
            "project_folder_id": folders["project_folder_id"],
            "subfolders": folders["subfolders"],
            "manifest_file_id": manifest.get("drive", {}).get("manifest_file_id", ""),
        }
        manifest["status"] = "uploaded"
        manifest["updated_at_utc"] = common.utc_now_iso()
        common.save_json_atomic(manifest_path, manifest)

        # Upload manifest LAST so Colab only sees complete packages
        manifest_upload = self.upload_file(manifest_path, parent_folder_id=folders["project_folder_id"])
        manifest["drive"]["manifest_file_id"] = manifest_upload["id"]
        common.save_json_atomic(manifest_path, manifest)
        common.register_project_locally(self.config, manifest)

        return {
            "project_id": pid,
            "project_folder_id": folders["project_folder_id"],
            "uploaded_count": len(uploaded_files),
            "notebook": notebook_info,
            "manifest_file_id": manifest_upload["id"],
        }


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="Google Drive transfer operations for Blender Cloud Renderer.")
    parser.add_argument("--config", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth-check", help="Verify Google Drive authentication and storage quota.")
    sub.add_parser("list-projects", help="List existing projects in Google Drive.")
    sub.add_parser("upload-notebook", help="Upload reusable Blender_Cloud_Renderer.ipynb to Drive.")

    up_proj = sub.add_parser("upload-project", help="Upload a staged project to Google Drive.")
    up_proj.add_argument("--project-dir", required=True)
    up_proj.add_argument("--no-notebook", action="store_true")

    dl_frames = sub.add_parser("download-frames", help="Download rendered frames from Drive to local staging.")
    dl_frames.add_argument("--project-id", required=True)
    dl_frames.add_argument("--dest-dir", required=True)

    dl_out = sub.add_parser("download-output", help="Download final_video.mp4 from Drive.")
    dl_out.add_argument("--project-id", required=True)
    dl_out.add_argument("--dest-dir", required=True)

    args = parser.parse_args()
    cfg = common.load_config(args.config)
    client = DriveClient(cfg)

    if args.command == "auth-check":
        print(json.dumps(client.check_account_and_quota(), indent=2))
    elif args.command == "list-projects":
        print(json.dumps({"projects": client.list_remote_project_ids()}, indent=2))
    elif args.command == "upload-notebook":
        print(json.dumps(client.upload_notebook(), indent=2))
    elif args.command == "upload-project":
        res = client.upload_project(args.project_dir, upload_notebook=not args.no_notebook)
        print(json.dumps(res, indent=2))
    elif args.command == "download-frames":
        folders = client.ensure_project_folders(args.project_id)
        files = client.list_children(folders["subfolders"]["frames"])
        dest = Path(args.dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        downloaded = []
        for f in files:
            if f.get("mimeType") == DRIVE_FOLDER_MIME:
                continue
            target = dest / f["name"]
            if target.exists() and f.get("md5Checksum") == _compute_md5(target):
                continue
            client.download_file(f["id"], target)
            downloaded.append(f["name"])
        print(json.dumps({"downloaded": len(downloaded), "total_remote": len(files)}, indent=2))
    elif args.command == "download-output":
        folders = client.ensure_project_folders(args.project_id)
        files = client.list_children(folders["subfolders"]["output"])
        dest = Path(args.dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        paths = []
        for f in files:
            if f.get("mimeType") == DRIVE_FOLDER_MIME:
                continue
            out_path = client.download_file(f["id"], dest / f["name"])
            paths.append(str(out_path))
        print(json.dumps({"downloaded_files": paths}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
