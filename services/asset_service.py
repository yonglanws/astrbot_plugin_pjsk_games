"""统一资源磁盘缓存服务：一份曲绘缓存 + 一份卡面缓存，LRU 有界淘汰、原子写、直读零双份内存。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image, UnidentifiedImageError

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import SERVER_JP, SERVER_SC, atomic_write_bytes, cfg_int
from .http_client import HttpClient

DEFAULT_JP_BASE = "https://storage.exmeaning.com/sekai-jp-assets"
DEFAULT_SC_BASE = "https://storage.exmeaning.com/sekai-cn-assets"
MAX_IMAGE_BYTES = 15 * 1024 * 1024


class AssetService:
    """共享曲绘与卡面下载、磁盘缓存、LRU 清理。"""

    def __init__(self, data_dir: Path, config: Any, http: HttpClient) -> None:
        self.data_dir = Path(data_dir)
        self.jacket_dir = self.data_dir / "jacket_cache"
        self.card_dir = self.data_dir / "card_cache"
        self.output_dir = self.data_dir / "output"
        self.config = config
        self.http = http
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_refs: dict[str, int] = {}

    def ensure_dirs(self) -> None:
        self.jacket_dir.mkdir(parents=True, exist_ok=True)
        self.card_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def get_resource_base(self, server: str) -> str:
        if server == SERVER_SC:
            val = str(self.config.get("sc_resource_url_base", DEFAULT_SC_BASE) or DEFAULT_SC_BASE)
        else:
            val = str(self.config.get("jp_resource_url_base", DEFAULT_JP_BASE) or DEFAULT_JP_BASE)
        return val.strip().rstrip("/")

    def _base_tag(self, server: str) -> str:
        base = self.get_resource_base(server)
        return hashlib.sha1(base.encode("utf-8")).hexdigest()[:6]

    def jacket_url(self, server: str, assetbundle_name: str) -> str:
        base = self.get_resource_base(server)
        ab = str(assetbundle_name or "").strip()
        return f"{base}/music/jacket/{ab}/{ab}.png"

    def card_url(self, server: str, assetbundle_name: str, *, trained: bool) -> str:
        base = self.get_resource_base(server)
        ab = str(assetbundle_name or "").strip()
        suffix = "card_after_training.png" if trained else "card_normal.png"
        return f"{base}/character/member/{ab}/{suffix}"

    def _jacket_path(self, server: str, assetbundle_name: str) -> Path:
        ab = str(assetbundle_name or "").strip().replace("/", "_").replace("\\", "_")
        return self.jacket_dir / f"jk_{server}_{self._base_tag(server)}_{ab}.png"

    def _card_path(self, server: str, assetbundle_name: str, *, trained: bool) -> Path:
        ab = str(assetbundle_name or "").strip().replace("/", "_").replace("\\", "_")
        tag = "trained" if trained else "normal"
        return self.card_dir / f"cd_{server}_{self._base_tag(server)}_{ab}_{tag}.png"

    def _acquire_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        self._lock_refs[key] = self._lock_refs.get(key, 0) + 1
        return lock

    def _release_lock(self, key: str, lock: asyncio.Lock) -> None:
        rem = self._lock_refs.get(key, 0) - 1
        if rem <= 0:
            self._lock_refs.pop(key, None)
            if self._locks.get(key) is lock and not lock.locked():
                self._locks.pop(key, None)
        else:
            self._lock_refs[key] = rem

    @staticmethod
    def _open_cached_image_sync(path: Path) -> Optional[Image.Image]:
        if not path.is_file():
            return None
        try:
            st = path.stat()
            if st.st_size <= 0:
                return None
            with path.open("rb") as fh:
                head = fh.read(64).lstrip().lower()
            if head.startswith((b"<!doctype", b"<html")):
                path.unlink(missing_ok=True)
                return None
            with Image.open(path) as img:
                img.load()
                copy_img = img.copy()
            now = time.time()
            if now - st.st_mtime > 3600:
                try:
                    os.utime(path, (now, now))
                except OSError:
                    pass
            return copy_img
        except (UnidentifiedImageError, OSError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    async def _fetch_cached_image(
        self,
        cache_path: Path,
        url: str,
        *,
        fallback_urls: tuple[str, ...] = (),
        timeout: int = 20,
    ) -> tuple[Optional[Image.Image], Optional[Path]]:
        cached = await asyncio.to_thread(self._open_cached_image_sync, cache_path)
        if cached is not None:
            return cached, cache_path

        lock_key = str(cache_path)
        lock = self._acquire_lock(lock_key)
        try:
            async with lock:
                cached = await asyncio.to_thread(self._open_cached_image_sync, cache_path)
                if cached is not None:
                    return cached, cache_path

                for cand in (url, *fallback_urls):
                    data = await self.http.get_bytes(
                        cand,
                        retries=2,
                        timeout=timeout,
                        max_bytes=MAX_IMAGE_BYTES,
                        reject_html=True,
                    )
                    if not data:
                        continue
                    try:
                        await asyncio.to_thread(atomic_write_bytes, cache_path, data)
                        img = await asyncio.to_thread(self._open_cached_image_sync, cache_path)
                        if img is not None:
                            return img, cache_path
                    except UnidentifiedImageError:
                        # 解码错误不重试同源 URL
                        try:
                            cache_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        continue
                    except OSError as exc:
                        logger.warning(f"[pjsk_games] 写入图片缓存失败 {cache_path}: {exc}")
                        continue
                return None, None
        finally:
            self._release_lock(lock_key, lock)

    async def fetch_jacket(
        self,
        server: str,
        assetbundle_name: str,
        *,
        timeout: int = 20,
    ) -> tuple[Optional[Image.Image], Optional[Path]]:
        url = self.jacket_url(server, assetbundle_name)
        fallback = (self.jacket_url(SERVER_JP, assetbundle_name),) if server == SERVER_SC else ()
        return await self._fetch_cached_image(
            self._jacket_path(server, assetbundle_name),
            url,
            fallback_urls=fallback,
            timeout=timeout,
        )

    async def fetch_card(
        self,
        server: str,
        assetbundle_name: str,
        *,
        trained: bool,
        timeout: int = 25,
    ) -> tuple[Optional[Image.Image], Optional[Path]]:
        url = self.card_url(server, assetbundle_name, trained=trained)
        fallback = (self.card_url(SERVER_JP, assetbundle_name, trained=trained),) if server == SERVER_SC else ()
        return await self._fetch_cached_image(
            self._card_path(server, assetbundle_name, trained=trained),
            url,
            fallback_urls=fallback,
            timeout=timeout,
        )

    def _prune_dir_sync(self, directory: Path, prefix: str, max_mb: int) -> int:
        if max_mb <= 0 or not directory.is_dir():
            return 0
        limit = max_mb * 1024 * 1024
        target = int(limit * 0.8)
        now = time.time()
        files: list[tuple[float, int, Path]] = []
        total = 0
        for p in directory.iterdir():
            if not p.is_file():
                continue
            if p.name.endswith(".tmp"):
                try:
                    if now - p.stat().st_mtime > 600:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if not p.name.startswith(prefix):
                continue
            try:
                st = p.stat()
                total += st.st_size
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
        if total <= limit:
            return 0
        files.sort(key=lambda x: x[0])
        removed = 0
        for _, sz, p in files:
            if total <= target:
                break
            try:
                p.unlink(missing_ok=True)
                total -= sz
                removed += 1
            except OSError:
                pass
        return removed

    def cleanup_caches_sync(self, *, output_max_age: int = 3600) -> None:
        self.ensure_dirs()
        self._prune_dir_sync(
            self.jacket_dir,
            "jk_",
            cfg_int(self.config, "jacket_cache_max_mb", 300, min_val=0),
        )
        self._prune_dir_sync(
            self.card_dir,
            "cd_",
            cfg_int(self.config, "card_cache_max_mb", 250, min_val=0),
        )
        now = time.time()
        for p in self.output_dir.iterdir():
            if not p.is_file():
                continue
            try:
                if now - p.stat().st_mtime > output_max_age:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
