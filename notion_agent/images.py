from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path


DEFAULT_IMAGE_CACHE_DAYS = 30
IMAGE_CACHE_PRUNE_INTERVAL = timedelta(hours=6)
MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_URL_REFRESH_MARGIN_SECONDS = 15

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"


class ImageError(ValueError):
    """Image reading, validation, capability, or download failure."""


class ImageDownloadError(ImageError):
    """Download failed; carries HTTP status when available for expiry refresh."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def detect_image_format(data: bytes) -> tuple[str, str] | None:
    if len(data) < 16:
        return None
    if data.startswith(PNG_SIGNATURE):
        return "image/png", ".png"
    if data.startswith(JPEG_SIGNATURE):
        return "image/jpeg", ".jpg"
    return None


def image_label(item: dict) -> str:
    prefix = "父卡图片" if item.get("source") == "parent" else "图片"
    index = item.get("index")
    block_id = item.get("block_id") or "未知块"
    base = f"{prefix} {index}（块 {block_id}）" if index is not None else f"{prefix}（块 {block_id}）"
    caption = (item.get("caption") or "").strip()
    if caption:
        short = caption[:40] + ("…" if len(caption) > 40 else "")
        return f"{base}「{short}」"
    return base


def format_image_placeholder(index: int, block_id: str, caption: str) -> str:
    clean = caption.strip()
    if clean:
        return f"[图片 {index} | 块ID: {block_id} | 图注: {clean}]"
    return f"[图片 {index} | 块ID: {block_id}]"


def image_capability_error(agent: str, agent_settings: dict, images: list[dict]) -> str:
    if not images:
        return ""
    from .executors import find_executor
    head = image_label(images[0])
    count = f"等 {len(images)} 张图片" if len(images) > 1 else ""
    executor = find_executor(agent)
    if executor is None or not executor.supports_images:
        return f"{head}{count}无法交给 {agent}：该执行器不支持图片输入"
    if not agent_settings.get("live_steer", True) and not executor.supports_oneshot_images:
        return f"{head}{count}无法交给 {agent}：当前配置关闭了 live_steer，旧版单次 CLI 路径不支持图片输入"
    return ""


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _url_expiring(expiry_time: str, current: datetime) -> bool:
    expires = _parse_iso(expiry_time)
    if expires is None:
        return False
    return expires <= current + timedelta(seconds=IMAGE_URL_REFRESH_MARGIN_SECONDS)


class ImageCache:
    """Content-addressed (SHA-256) image cache backed by Store metadata."""

    def __init__(self, cache_dir: Path, store):
        self.cache_dir = Path(cache_dir)
        self.store = store

    def blob_path(self, sha256: str, ext: str) -> Path:
        return self.cache_dir / f"{sha256}{ext}"

    def resolve(
        self,
        image: dict,
        *,
        download,
        refresh_url=None,
        now: datetime | None = None,
    ) -> dict:
        current = now or datetime.now(timezone.utc)
        now_iso = current.isoformat()
        block_id = image["block_id"]
        edited = image.get("last_edited_time") or ""
        label = image_label(image)

        if block_id and edited:
            hit = self.store.image_block_hit(block_id, edited)
            if hit:
                path = self.blob_path(hit["sha256"], hit["ext"])
                if path.is_file() and path.stat().st_size > 0:
                    self.store.touch_image_blob(hit["sha256"], now_iso)
                    return self._entry(image, edited, hit["sha256"], hit["media_type"], hit["ext"], hit["size"], path, cache_hit=True)

        url = image.get("url") or ""
        expiry = image.get("expiry_time") or ""
        refreshed = False
        if (not url or _url_expiring(expiry, current)) and refresh_url is not None:
            url, refreshed_edited = self._refresh(block_id, label, refresh_url)
            if refreshed_edited:
                edited = refreshed_edited
            refreshed = True
        if not url:
            raise ImageError(f"{label}缺少下载地址")

        data = self._download_with_refresh(url, block_id, label, download, refresh_url, already_refreshed=refreshed)
        detected = detect_image_format(data)
        if detected is None:
            raise ImageError(f"{label}格式不支持，首版仅支持直接上传到 Notion 的 PNG/JPEG")
        media_type, ext = detected
        sha256 = hashlib.sha256(data).hexdigest()
        target = self.blob_path(sha256, ext)
        self._store_file(target, data)
        self.store.record_image_cache(block_id, edited, sha256, media_type, ext, len(data), now_iso)
        return self._entry(image, edited, sha256, media_type, ext, len(data), target, cache_hit=False)

    def _refresh(self, block_id: str, label: str, refresh_url) -> tuple[str, str]:
        try:
            result = refresh_url(block_id)
        except ImageError:
            raise
        except Exception as error:
            raise ImageError(f"{label}重新获取下载地址失败：{error}") from None
        if isinstance(result, tuple):
            return result[0], result[1] or ""
        return str(result), ""

    def _download_with_refresh(self, url: str, block_id: str, label: str, download, refresh_url, *, already_refreshed: bool) -> bytes:
        try:
            return download(url)
        except ImageDownloadError as error:
            if not already_refreshed and refresh_url is not None and error.status in (403, 410):
                fresh_url, _ = self._refresh(block_id, label, refresh_url)
                if not fresh_url:
                    raise ImageError(f"{label}重新获取后仍缺少下载地址") from None
                try:
                    return download(fresh_url)
                except Exception as retry_error:
                    raise ImageError(f"{label}下载失败：{retry_error}") from None
            raise ImageError(f"{label}下载失败：{error}") from None
        except ImageError:
            raise
        except Exception as error:
            raise ImageError(f"{label}下载失败：{error}") from None

    def _store_file(self, target: Path, data: bytes):
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.is_file() and target.stat().st_size == len(data):
            return
        tmp = self.cache_dir / f".{target.name}.{uuid.uuid4().hex}.tmp"
        try:
            tmp.write_bytes(data)
            tmp.chmod(0o600)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    @staticmethod
    def _entry(image: dict, edited: str, sha256: str, media_type: str, ext: str, size: int, path: Path, *, cache_hit: bool) -> dict:
        return {
            "index": image["index"],
            "source": image.get("source", "body"),
            "block_id": image["block_id"],
            "last_edited_time": edited,
            "caption": image.get("caption", ""),
            "sha256": sha256,
            "media_type": media_type,
            "ext": ext,
            "size": size,
            "path": str(path),
            "cache_hit": cache_hit,
        }

    def prune(
        self,
        *,
        retention_days: int,
        protected_hashes: set[str] | frozenset[str] = frozenset(),
        now: datetime | None = None,
    ) -> list[str]:
        current = now or datetime.now(timezone.utc)
        cutoff = current - timedelta(days=retention_days)
        removed = []
        for blob in self.store.all_image_blobs():
            sha256 = blob["sha256"]
            if sha256 in protected_hashes:
                continue
            used = _parse_iso(blob["last_used_at"])
            if used is None or used <= cutoff:
                self.blob_path(sha256, blob["ext"]).unlink(missing_ok=True)
                self.store.delete_image_blob(sha256)
                removed.append(sha256)
        return removed

    def maybe_prune(
        self,
        *,
        retention_days: int,
        protected_hashes: set[str] | frozenset[str] = frozenset(),
        now: datetime | None = None,
        interval: timedelta = IMAGE_CACHE_PRUNE_INTERVAL,
    ) -> list[str] | None:
        current = now or datetime.now(timezone.utc)
        last = _parse_iso(self.store.metadata("image_cache_last_prune_at") or "")
        if last is not None and current - last < interval:
            return None
        removed = self.prune(retention_days=retention_days, protected_hashes=protected_hashes, now=current)
        self.store.save_metadata("image_cache_last_prune_at", current.isoformat())
        return removed
