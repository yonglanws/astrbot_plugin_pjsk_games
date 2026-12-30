"""可选远程统计上报服务（仅猜歌配置 stats_server_url/api_key 时启用）。"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .http_client import HttpClient


class StatsService:
    def __init__(self, config: Any, http: HttpClient) -> None:
        self.config = config
        self.http = http

    @property
    def url(self) -> str:
        return str(self.config.get("stats_server_url", "") or "").strip().rstrip("/") if hasattr(self.config, "get") else ""

    @property
    def api_key(self) -> str:
        return str(self.config.get("stats_server_api_key", "") or "").strip() if hasattr(self.config, "get") else ""

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.api_key)

    async def report_scores(self, payload: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        endpoint = f"{self.url}/api/score_update"
        headers = {"X-API-Key": self.api_key, "Content-Type": "application/json"}
        for attempt in range(2):
            try:
                session = await self.http.get_session()
                async with session.post(endpoint, json=payload, headers=headers, timeout=5) as resp:
                    if 200 <= resp.status < 300:
                        return True
                    logger.warning(f"[pjsk_games] 远程统计上报 HTTP {resp.status}")
            except Exception as exc:
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                logger.warning(f"[pjsk_games] 远程统计上报失败: {exc}")
        return False
