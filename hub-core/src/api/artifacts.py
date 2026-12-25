"""临时产物下载与内联预览端点（供 echarts-viz PNG 与 office-doc 生成文件共享）。"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import shutil
import time
from pathlib import Path
from typing import Tuple
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from src.config import load_config

logger = logging.getLogger(__name__)

artifacts_router = APIRouter(prefix="/artifacts", tags=["artifacts"])

_ARTIFACT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_INLINE_SUFFIXES = frozenset({".png", ".svg", ".jpg", ".jpeg", ".pdf"})
_ATTACHMENT_SUFFIXES = frozenset({".docx", ".xlsx", ".pptx", ".csv"})
_ALLOWED_SUFFIXES = _INLINE_SUFFIXES | _ATTACHMENT_SUFFIXES
_CLEANUP_INTERVAL_SECONDS = 300.0
_last_cleanup_ts = 0.0

_MIME_OVERRIDES = {
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
    ".csv": "text/csv; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def resolve_artifacts_dir() -> Path:
    cfg = load_config()
    raw = (os.getenv("HUB_ARTIFACTS_DIR") or cfg.artifacts_dir or "/app/data/artifacts").strip()
    return Path(raw)


def resolve_artifacts_ttl_hours() -> int:
    cfg = load_config()
    raw = (os.getenv("HUB_ARTIFACTS_TTL_HOURS") or "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return max(1, int(getattr(cfg, "artifacts_ttl_hours", 24) or 24))


def resolve_public_artifacts_url() -> str:
    """零配置推导对外产物访问基址：优先 HUB_PUBLIC_ARTIFACTS_URL，其次从 HUB_PUBLIC_MCP_URL 推导 /mcp-artifacts。"""
    cfg = load_config()
    explicit = (os.getenv("HUB_PUBLIC_ARTIFACTS_URL") or getattr(cfg, "public_artifacts_url", None) or "").strip()
    if explicit:
        return explicit.rstrip("/")
    public_mcp = (os.getenv("HUB_PUBLIC_MCP_URL") or getattr(cfg, "public_mcp_url", None) or "").strip().rstrip("/")
    if public_mcp:
        if public_mcp.endswith("/mcp"):
            base = public_mcp[:-4].rstrip("/")
            return f"{base}/mcp-artifacts"
        return f"{public_mcp}/mcp-artifacts"
    port = (os.getenv("HUB_PORT") or str(getattr(cfg, "port", 8080))).strip()
    return f"http://127.0.0.1:{port}/artifacts"


def cleanup_expired_artifacts(artifacts_dir: Path, ttl_hours: int, *, force: bool = False) -> int:
    """清理超过 TTL 的产物目录，返回删除目录数量。"""
    global _last_cleanup_ts
    now = time.time()
    if not force and (now - _last_cleanup_ts) < _CLEANUP_INTERVAL_SECONDS:
        return 0
    _last_cleanup_ts = now
    if not artifacts_dir.is_dir():
        return 0
    cutoff = now - ttl_hours * 3600
    removed = 0
    root_resolved = artifacts_dir.resolve()
    try:
        for entry in list(artifacts_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not _ARTIFACT_ID_RE.fullmatch(entry.name):
                continue
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(root_resolved):
                    continue
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(resolved, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    except OSError as exc:
        logger.debug("Artifact cleanup skipped: %s", exc)
    return removed


def _validate_artifact_request(artifact_id: str, filename: str, base_dir: Path) -> Tuple[Path, str, str]:
    if not _ARTIFACT_ID_RE.fullmatch(artifact_id):
        raise HTTPException(status_code=400, detail="invalid artifact_id")
    if (
        not filename
        or filename in (".", "..")
        or ".." in filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
    ):
        raise HTTPException(status_code=400, detail="invalid filename")
    suffix = Path(filename).suffix.lower()
    if suffix not in _ALLOWED_SUFFIXES:
        raise HTTPException(status_code=400, detail="unsupported file type")

    root_resolved = base_dir.resolve()
    target = (base_dir / artifact_id / filename).resolve()
    if not target.is_relative_to(root_resolved):
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")

    media_type = _MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    disposition = "inline" if suffix in _INLINE_SUFFIXES else "attachment"
    return target, media_type, disposition


def _content_disposition_header(disposition: str, filename: str) -> str:
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename).strip("_") or "download"
    encoded = quote(filename, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


@artifacts_router.get("/{artifact_id}/{filename}")
async def get_artifact(artifact_id: str, filename: str) -> FileResponse:
    base_dir = resolve_artifacts_dir()
    cleanup_expired_artifacts(base_dir, resolve_artifacts_ttl_hours())
    target, media_type, disposition = _validate_artifact_request(artifact_id, filename, base_dir)
    headers = {
        "Content-Disposition": _content_disposition_header(disposition, filename),
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }
    return FileResponse(path=str(target), media_type=media_type, headers=headers)
