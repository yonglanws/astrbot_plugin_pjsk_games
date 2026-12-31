"""统一异步 HTTP 客户端：循环感知重建、真并发信号量、退避重试与 GitHub 多通道拉取。"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import sys
from typing import Any, Optional

import aiohttp

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class HttpClient:
    """共享连接池、事件循环安全重建、真实并发上限控制。"""

    def __init__(
        self,
        *,
        timeout: int = 30,
        concurrency: int = 6,
        retries: int = 3,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.timeout = max(5, int(timeout))
        self.concurrency = max(1, int(concurrency))
        self.retries = max(1, int(retries))
        self.user_agent = user_agent
        self._session: Optional[aiohttp.ClientSession] = None
        self._session_loop: Optional[asyncio.AbstractEventLoop] = None
        self._session_lock: Optional[asyncio.Lock] = None
        self._session_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sem: Optional[asyncio.Semaphore] = None
        self._sem_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_lock(self, loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
        if self._session_lock is None or self._session_lock_loop is not loop:
            self._session_lock = asyncio.Lock()
            self._session_lock_loop = loop
        return self._session_lock

    def _get_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self.concurrency)
            self._sem_loop = loop
        return self._sem

    async def get_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if (
            self._session is not None
            and not self._session.closed
            and self._session_loop is loop
        ):
            return self._session
        async with self._get_lock(loop):
            if (
                self._session is None
                or self._session.closed
                or self._session_loop is not loop
            ):
                if self._session is not None and not self._session.closed:
                    if self._session_loop is loop:
                        try:
                            await self._session.close()
                        except Exception:
                            pass
                connector_kwargs: dict[str, Any] = {
                    "limit": max(8, self.concurrency * 2),
                    "limit_per_host": max(4, self.concurrency),
                    "ttl_dns_cache": 300,
                    "force_close": False,
                }
                if sys.version_info < (3, 12, 7):
                    connector_kwargs["enable_cleanup_closed"] = True
                self._session = aiohttp.ClientSession(
                    connector=aiohttp.TCPConnector(**connector_kwargs),
                    timeout=aiohttp.ClientTimeout(
                        total=self.timeout,
                        connect=min(15, self.timeout),
                        sock_read=self.timeout,
                    ),
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": "*/*",
                        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
                    },
                )
                self._session_loop = loop
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            loop = asyncio.get_running_loop()
            if not self._session.closed and self._session_loop is loop:
                try:
                    await self._session.close()
                except Exception:
                    pass
        self._session = None
        self._session_loop = None

    @staticmethod
    def _is_cf_403(headers: Any) -> bool:
        try:
            server = str(headers.get("server", "")).lower()
            return "cloudflare" in server or bool(headers.get("cf-ray"))
        except Exception:
            return False

    async def get_bytes(
        self,
        url: str,
        *,
        retries: Optional[int] = None,
        timeout: Optional[int] = None,
        headers: Optional[dict[str, str]] = None,
        max_bytes: Optional[int] = None,
        reject_html: bool = False,
        quiet_404: bool = True,
    ) -> Optional[bytes]:
        attempts = max(1, int(retries if retries is not None else self.retries))
        total_timeout = max(5, int(timeout if timeout is not None else self.timeout))
        loop = asyncio.get_running_loop()
        sem = self._get_semaphore(loop)
        cf_403_retried = False

        async with sem:
            session = await self.get_session()
            attempt = 0
            while attempt < attempts:
                attempt += 1
                try:
                    async with session.get(
                        url,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(
                            total=total_timeout,
                            connect=min(15, total_timeout),
                            sock_read=total_timeout,
                        ),
                    ) as resp:
                        if resp.status == 404:
                            if not quiet_404:
                                logger.debug(f"[pjsk_games] 404: {url}")
                            return None
                        if resp.status == 403 and not cf_403_retried and self._is_cf_403(resp.headers):
                            cf_403_retried = True
                            attempt -= 1
                            await asyncio.sleep(0.8 + random.uniform(0.0, 0.5))
                            continue
                        if resp.status in _RETRYABLE_STATUS:
                            if attempt < attempts:
                                await asyncio.sleep(min(6.0, 0.6 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.3))
                                continue
                            logger.warning(f"[pjsk_games] HTTP {resp.status}: {url}")
                            return None
                        if resp.status >= 400:
                            logger.warning(f"[pjsk_games] HTTP {resp.status}: {url}")
                            return None

                        if max_bytes and resp.content_length and resp.content_length > max_bytes:
                            logger.warning(f"[pjsk_games] 响应过大 ({resp.content_length}B): {url}")
                            return None

                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.content.iter_chunked(65536):
                            total += len(chunk)
                            if max_bytes and total > max_bytes:
                                logger.warning(f"[pjsk_games] 响应流超出上限 ({max_bytes}B): {url}")
                                return None
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if not data:
                            return None
                        if reject_html:
                            head = data[:64].lstrip().lower()
                            if head.startswith((b"<!doctype", b"<html")):
                                return None
                        return data
                except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
                    if attempt < attempts:
                        await asyncio.sleep(min(6.0, 0.5 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.3))
                        continue
                    logger.warning(f"[pjsk_games] 下载失败 {url}: {exc}")
                    return None
        return None

    async def get_json_bytes_and_obj(
        self,
        url: str,
        *,
        retries: int = 2,
        timeout: int = 45,
        headers: Optional[dict[str, str]] = None,
        max_bytes: int = 80 * 1024 * 1024,
    ) -> tuple[Optional[bytes], Any]:
        raw = await self.get_bytes(
            url,
            retries=retries,
            timeout=timeout,
            headers=headers,
            max_bytes=max_bytes,
            reject_html=True,
        )
        if not raw:
            return None, None
        try:
            obj = await asyncio.to_thread(lambda b: json.loads(b.decode("utf-8-sig")), raw)
            return raw, obj
        except Exception as exc:
            logger.warning(f"[pjsk_games] JSON 解析失败 {url}: {exc}")
            return None, None

    async def fetch_github_json(
        self,
        repo: str,
        rel_path: str,
        *,
        branch: str = "main",
        timeout: int = 60,
    ) -> tuple[Optional[bytes], Any, str]:
        """按 raw.githubusercontent -> Contents API -> raw media -> jsDelivr 顺序拉取。

        返回 (原始字节, 已解析对象, 通道名)。
        """
        rel = rel_path.lstrip("/")
        channels = [
            (
                "raw",
                f"https://raw.githubusercontent.com/{repo}/{branch}/{rel}",
                None,
                False,
            ),
            (
                "github-api-raw",
                f"https://api.github.com/repos/{repo}/contents/{rel}?ref={branch}",
                {"Accept": "application/vnd.github.raw"},
                False,
            ),
            (
                "github-api-b64",
                f"https://api.github.com/repos/{repo}/contents/{rel}?ref={branch}",
                {"Accept": "application/vnd.github+json"},
                True,
            ),
            (
                "jsdelivr",
                f"https://cdn.jsdelivr.net/gh/{repo}@{branch}/{rel}",
                None,
                False,
            ),
        ]
        for via, url, hdrs, is_b64 in channels:
            if not is_b64:
                raw, obj = await self.get_json_bytes_and_obj(
                    url, retries=1, timeout=timeout, headers=hdrs
                )
                if raw is not None and obj is not None:
                    return raw, obj, via
            else:
                meta_bytes = await self.get_bytes(
                    url, retries=1, timeout=timeout, headers=hdrs, reject_html=True
                )
                if not meta_bytes:
                    continue
                try:
                    def _decode_b64(buf: bytes) -> tuple[bytes, Any]:
                        envelope = json.loads(buf.decode("utf-8-sig"))
                        if not isinstance(envelope, dict) or "content" not in envelope:
                            raise ValueError("missing content")
                        raw_inner = base64.b64decode(envelope["content"])
                        return raw_inner, json.loads(raw_inner.decode("utf-8-sig"))

                    raw_inner, obj = await asyncio.to_thread(_decode_b64, meta_bytes)
                    return raw_inner, obj, via
                except Exception:
                    continue
        return None, None, ""
