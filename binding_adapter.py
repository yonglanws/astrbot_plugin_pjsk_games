"""PJSK 娱乐插件统一绑定适配器（协议版本 1）。

中央 QQ 官方机器人绑定插件通过 duck typing 发现本实例 `binding_adapter` 属性。
关键修复：
- `bind(..., force: bool = False)` 默认严格遵守 MAX_BINDINGS_PER_QQ = 2。
- `PRAGMA quick_check` 仅在 `health()` 执行，避免 `preflight`/`bind`/`unbind` 每次全库扫描。
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any, ClassVar

from .services.common import MAX_BINDINGS_PER_QQ, OFFICIAL_PLATFORM_NAME, normalize_platform_name

BINDING_ADAPTER_VERSION = 1


def _result(
    status: str,
    message: str = "",
    *,
    rows_affected: int = 0,
    requires_reload: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "message": str(message or "")[:500],
        "rows_affected": max(0, int(rows_affected or 0)),
        "requires_reload": bool(requires_reload),
        "details": dict(details or {}),
    }


class BindingAdapter:
    plugin_name = "astrbot_plugin_pjsk_games"
    display_name = "PJSK娱乐插件"
    version = BINDING_ADAPTER_VERSION
    capabilities: ClassVar[set[str]] = {
        "bind",
        "unbind",
        "export",
        "has_binding",
        "preflight",
        "health",
    }

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    @property
    def _db(self) -> Any:
        return getattr(self.plugin, "db", None)

    def _db_path(self) -> str:
        db = self._db
        return str(getattr(db, "db_path", "") or "")

    async def has_binding(self, official_platform: str, official_user_id: str) -> dict[str, Any]:
        db = self._db
        if db is None:
            return _result("error", "数据库未初始化")
        try:
            target = await asyncio.to_thread(db.get_binding_target, official_platform, official_user_id)
            return _result(
                "ok",
                "已绑定" if target else "未绑定",
                details={"bound": bool(target), "qq_user_id": target or ""},
            )
        except Exception as exc:
            return _result("error", f"查询失败: {exc}")

    async def preflight(
        self,
        official_platform: str,
        official_user_id: str,
        qq_user_id: str = "",
        action: str = "bind",
    ) -> dict[str, Any]:
        db = self._db
        if db is None:
            return _result("error", "数据库未初始化")
        try:
            plat = normalize_platform_name(official_platform)
            off_id = str(official_user_id or "").strip()
            qq_id = str(qq_user_id or "").strip()
            existing = await asyncio.to_thread(db.get_binding_target, plat, off_id)
            cnt = await asyncio.to_thread(db.count_qq_bindings, qq_id, plat) if qq_id else 0
            would_hit = bool(
                action == "bind"
                and qq_id
                and existing != qq_id
                and cnt >= MAX_BINDINGS_PER_QQ
            )
            return _result(
                "ok",
                "预检通过" if not would_hit else f"目标 QQ 已绑定 {MAX_BINDINGS_PER_QQ} 个官机",
                details={
                    "existing_qq": existing or "",
                    "bound_count": cnt,
                    "local_limit": MAX_BINDINGS_PER_QQ,
                    "would_hit_local_limit": would_hit,
                },
            )
        except Exception as exc:
            return _result("error", f"预检失败: {exc}")

    async def bind(
        self,
        official_platform: str,
        official_user_id: str,
        qq_user_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        db = self._db
        if db is None:
            return _result("error", "数据库未初始化")
        try:
            ok, msg, moved = await asyncio.to_thread(
                db.bind_official_account,
                official_platform,
                official_user_id,
                qq_user_id,
                force=force,
            )
            return _result("ok" if ok else "rejected", msg, rows_affected=moved)
        except Exception as exc:
            return _result("error", f"绑定失败: {exc}")

    async def unbind(self, official_platform: str, official_user_id: str) -> dict[str, Any]:
        db = self._db
        if db is None:
            return _result("error", "数据库未初始化")
        try:
            ok, msg, affected = await asyncio.to_thread(
                db.unbind_official_account,
                official_platform,
                official_user_id,
            )
            return _result("ok" if ok else "rejected", msg, rows_affected=affected)
        except Exception as exc:
            return _result("error", f"解绑失败: {exc}")

    async def export_bindings(self) -> dict[str, Any]:
        db = self._db
        if db is None:
            return _result("error", "数据库未初始化")
        try:
            rows = await asyncio.to_thread(db.export_bindings)
            return _result("ok", f"已导出 {len(rows)} 条绑定", rows_affected=len(rows), details={"bindings": rows})
        except Exception as exc:
            return _result("error", f"导出失败: {exc}")

    async def health(self) -> dict[str, Any]:
        path = self._db_path()
        if not path or not Path(path).is_file():
            return _result("error", "数据库文件不存在")

        def _check() -> dict[str, Any]:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                ic = conn.execute("PRAGMA quick_check").fetchone()[0]
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                cnt = conn.execute("SELECT COUNT(*) FROM account_bindings").fetchone()[0] if "account_bindings" in tables else 0
                return {"quick_check": ic, "tables": sorted(tables), "bindings_count": int(cnt)}
            finally:
                conn.close()

        try:
            info = await asyncio.to_thread(_check)
            ok = info["quick_check"] == "ok" and "user_stats" in info["tables"] and "account_bindings" in info["tables"]
            return _result("ok" if ok else "error", "健康" if ok else "数据库异常", details=info)
        except Exception as exc:
            return _result("error", f"健康检查失败: {exc}")
