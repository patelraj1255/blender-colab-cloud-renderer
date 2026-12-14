"""Shared configuration, logging, hashing, and path utilities."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PACKAGE_ROOT / "config" / "render_config.json"
DEFAULT_TEMPLATE_PATH = PACKAGE_ROOT / "templates" / "project_template.json"

FRAME_FILENAME_PATTERN = re.compile(r"^frame_(-?\d+)\.png$", re.IGNORECASE)
PROJECT_ID_PATTERN = re.compile(r"^Project_(\d+)$")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def resolve_path(path_value: str | Path, base_dir: Path = PACKAGE_ROOT) -> Path:
    """Resolve a relative or absolute path safely without mutating CWD."""
    p = Path(path_value)
    if p.is_absolute():
        return p
    return (base_dir / p).resolve()


def load_json(path: str | Path) -> dict[str, Any]:
    """Load JSON file with UTF-8 encoding."""
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def save_json_atomic(path: str | Path, data: dict[str, Any]) -> Path:
    """Atomically write JSON to disk using a temp file in the target directory."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.stem}_", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load render_config.json and return configuration dictionary."""
    path = resolve_path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    return load_json(path)


def load_template(template_path: str | Path | None = None) -> dict[str, Any]:
    """Load project_template.json."""
    path = resolve_path(template_path) if template_path else DEFAULT_TEMPLATE_PATH
    if not path.exists():
        raise FileNotFoundError(f"Project template file not found: {path}")
    return load_json(path)


def setup_logger(
    name: str,
    log_dir: str | Path | None = None,
    project_id: str | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure a UTF-8 file + console logger inside blender_cloud_renderer/logs."""
    logger_name = f"{name}.{project_id}" if project_id else name
    logger = logging.getLogger(logger_name)
    if logger.handlers:
        return logger
    logger.setLevel(level)
    logger.propagate = False

    resolved_log_dir = resolve_path(log_dir) if log_dir else (PACKAGE_ROOT / "logs")
    resolved_log_dir.mkdir(parents=True, exist_ok=True)

    log_filename = f"{project_id}.log" if project_id else "blender_cloud_renderer.log"
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    file_handler = logging.FileHandler(resolved_log_dir / log_filename, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def compute_sha256(file_path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest of a file incrementally."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def check_disk_space(path: str | Path, min_mb: float) -> dict[str, Any]:
    """Check free disk space on the filesystem containing path."""
    target = Path(path)
    probe = target if target.exists() else target.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    free_mb = round(usage.free / (1024 * 1024), 2)
    return {
        "path": str(probe),
        "free_mb": free_mb,
        "min_required_mb": min_mb,
        "ok": free_mb >= min_mb,
    }


def find_executable(configured_path: str | None, fallback_names: list[str]) -> str | None:
    """Resolve an executable path from env vars, explicit config, PATH, or standard install dirs."""
    for name in fallback_names:
        env_key = f"{name.upper()}_EXECUTABLE"
        env_val = os.environ.get(env_key)
        if env_val and Path(env_val).is_file():
            return env_val
    if configured_path:
        cfg = Path(configured_path)
        if cfg.exists() and cfg.is_file():
            return str(cfg)
        resolved = shutil.which(configured_path)
        if resolved:
            return resolved
    for candidate in fallback_names:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    if "blender" in fallback_names:
        candidates: list[Path] = []
        if os.name == "nt":
            pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation"
            if pf.exists():
                candidates.extend(sorted(pf.glob("Blender */blender.exe"), reverse=True))
        else:
            candidates.extend(
                [
                    Path("/Applications/Blender.app/Contents/MacOS/Blender"),
                    Path("/usr/bin/blender"),
                    Path("/usr/local/bin/blender"),
                    Path("/snap/bin/blender"),
                ]
            )
        for cand in candidates:
            if cand.exists() and cand.is_file():
                return str(cand)
    return None


def expected_frame_numbers(frame_start: int, frame_end: int, frame_step: int = 1) -> list[int]:
    """Return ordered list of frame integers for the configured range."""
    if frame_step <= 0:
        raise ValueError(f"frame_step must be positive, got {frame_step}")
    if frame_end < frame_start:
        raise ValueError(f"frame_end ({frame_end}) cannot be less than frame_start ({frame_start})")
    return list(range(frame_start, frame_end + 1, frame_step))


def expected_frame_filename(frame_num: int) -> str:
    """Format canonical PNG frame filename matching Blender frame_###### pattern."""
    if frame_num < 0:
        return f"frame_-{abs(frame_num):06d}.png"
    return f"frame_{frame_num:06d}.png"


def parse_frame_filename(filename: str) -> int | None:
    """Parse integer frame number from frame_######.png, or return None."""
    match = FRAME_FILENAME_PATTERN.match(Path(filename).name)
    if not match:
        return None
    return int(match.group(1))


def effective_resolution(res_x: int, res_y: int, res_pct: int) -> tuple[int, int]:
    """Compute Blender's actual pixel output dimensions given resolution percentage."""
    width = max(1, (res_x * res_pct) // 100)
    height = max(1, (res_y * res_pct) // 100)
    return width, height


def next_project_id(existing_ids: list[str]) -> str:
    """Allocate the next sequential unique Project_NNN identifier."""
    max_num = 0
    for item in existing_ids:
        match = PROJECT_ID_PATTERN.match(item.strip())
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"Project_{max_num + 1:03d}"


def collect_local_project_ids(config: dict[str, Any]) -> list[str]:
    """Collect known project IDs from local staging directory and registry."""
    found: set[str] = set()
    staging_dir = resolve_path(config["local"]["staging_dir"])
    if staging_dir.exists():
        for entry in staging_dir.iterdir():
            if entry.is_dir() and PROJECT_ID_PATTERN.match(entry.name):
                found.add(entry.name)
    registry_path = resolve_path(config["local"]["registry_file"])
    if registry_path.exists():
        try:
            reg = load_json(registry_path)
            for pid in reg.get("projects", {}).keys():
                if PROJECT_ID_PATTERN.match(pid):
                    found.add(pid)
        except Exception:
            pass
    return sorted(found)


def register_project_locally(config: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Record project metadata in local project_registry.json."""
    registry_path = resolve_path(config["local"]["registry_file"])
    if registry_path.exists():
        reg = load_json(registry_path)
    else:
        reg = {"projects": {}}
    pid = manifest["project_id"]
    reg.setdefault("projects", {})[pid] = {
        "project_name": manifest.get("project_name", ""),
        "created_at_utc": manifest.get("created_at_utc", ""),
        "updated_at_utc": utc_now_iso(),
        "status": manifest.get("status", "prepared"),
        "source_blend": manifest.get("source_blend", {}).get("original_path", ""),
        "manifest_path": str(
            resolve_path(config["local"]["staging_dir"]) / pid / "project_manifest.json"
        ),
    }
    save_json_atomic(registry_path, reg)
