"""QQ 官方机器人原生指令按钮（inline keyboard）发送器与预设布局。

优先通过 ``astrbot_plugin_qqoffice_expand`` SDK v1（``for_event(event).send_rich()``）发送，
未安装/不可用时自动回退直连 ``botpy``（``post_group_message`` / ``post_c2c_message``）。

协议约束：
- 群聊/私聊内联 ``keyboard``（``action.type=2``）必须优先配合 ``msg_type=2``（Markdown）发送；
  ``msg_type=0`` 纯文本在群聊下可能返回 HTTP 200 但客户端静默隐藏按钮。
- 发送失败或被拒绝时返回 ``False``，由调用方降级到 ``<qqbot-cmd-input>`` markdown 或纯文本。
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Callable

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import (
    GAME_LABELS,
    GAME_RANK_COMMANDS,
    GAME_SCORE_COMMANDS,
    SERVER_JP,
    SERVER_LABELS,
    SERVER_SC,
    bump_passive_sends,
    get_group_id,
    get_quick_entries,
    is_official_event,
)

QQOFFICE_PLUGIN_NAME = "astrbot_plugin_qqoffice_expand"
_GUILD_RAW_CLASS_NAMES = frozenset({"Message", "DirectMessage"})
_CAPABILITY_CACHE_TTL = 600.0
_MAX_LABEL_CHARS = 14
_MAX_ROWS = 5
_MAX_PER_ROW = 5

_QQ_MD_ESCAPE_CHARS = frozenset("\\*_~`>#|")
_QQ_MD_REPLACEMENTS = str.maketrans({"[": "［", "]": "］", "<": "＜"})
_HTTP_ERR_RE = re.compile(r"http(?:\s+status)?\s*[:=]?\s*(?:400|403|304)\b")
_MESSAGE_SCOPED_CODE_RE = re.compile(r"(?<!\d)(?:40054\d{3}|40034[01]\d{2})(?!\d)")

_GAME_START_COMMANDS = {
    "song": "猜歌",
    "card": "猜卡面",
    "jacket": "猜曲绘",
    "lyrics": "歌词猜曲",
    "wordle": "wordle",
}


def escape_qq_markdown(text: str) -> str:
    if not text:
        return ""
    out: list[str] = []
    for ch in text.translate(_QQ_MD_REPLACEMENTS):
        out.append("\\" + ch if ch in _QQ_MD_ESCAPE_CHARS else ch)
    return "".join(out)


@dataclass(frozen=True, slots=True)
class NativeButton:
    """QQ 官方指令按钮（action.type=2）。"""

    label: str
    command: str
    enter: bool = True
    style: int = 0
    button_id: str = ""
    unsupport_tips: str = "请直接发送对应指令"


ButtonRows = tuple[tuple[NativeButton, ...], ...]


def is_guild_event(event: Any) -> bool:
    mo = getattr(event, "message_obj", None)
    raw = getattr(mo, "raw_message", None)
    if raw is None:
        return False
    if type(raw).__name__ in _GUILD_RAW_CLASS_NAMES:
        return True
    if getattr(raw, "scene", None) == "guild":
        return True
    guild_id = raw.get("guild_id") if isinstance(raw, dict) else getattr(raw, "guild_id", None)
    return bool(guild_id)


def can_use_native_keyboard(event: Any) -> bool:
    return is_official_event(event) and not is_guild_event(event)


def _resolve_c2c_openid(event: Any) -> str:
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            extra_oid = getter("mzkbot_openid")
            if extra_oid:
                return str(extra_oid).strip()
        except Exception:
            pass
    mo = getattr(event, "message_obj", None)
    sender = getattr(mo, "sender", None)
    orig = getattr(sender, "original_openid", None)
    if orig:
        return str(orig).strip()
    raw = getattr(mo, "raw_message", None)
    if raw is not None:
        author = raw.get("author") if isinstance(raw, dict) else getattr(raw, "author", None)
        oid = (
            (author.get("user_openid") if isinstance(author, dict) else getattr(author, "user_openid", None))
            if author is not None
            else None
        )
        if not oid:
            oid = raw.get("user_openid") if isinstance(raw, dict) else getattr(raw, "user_openid", None)
        if oid:
            return str(oid).strip()
    session_id = getattr(mo, "session_id", None)
    if session_id:
        return str(session_id).strip()
    get_sender = getattr(event, "get_sender_id", None)
    if callable(get_sender):
        try:
            return str(get_sender() or "").strip()
        except Exception:
            return ""
    return ""


def resolve_scene_and_target(event: Any) -> tuple[str, str]:
    if is_guild_event(event):
        return "", ""
    gid = get_group_id(event)
    if gid:
        return "group", gid
    is_private = getattr(event, "is_private_chat", None)
    if callable(is_private):
        try:
            if is_private() is True:
                oid = _resolve_c2c_openid(event)
                return ("c2c", oid) if oid else ("", "")
        except Exception:
            return "", ""
    get_type = getattr(event, "get_message_type", None)
    if callable(get_type):
        try:
            mtype = get_type()
            val = getattr(mtype, "value", mtype)
            if val == "FriendMessage":
                oid = _resolve_c2c_openid(event)
                return ("c2c", oid) if oid else ("", "")
        except Exception:
            pass
    return "", ""


def build_keyboard_payload(rows: Sequence[Sequence[NativeButton]]) -> dict[str, Any] | None:
    built_rows: list[dict[str, Any]] = []
    idx = 1
    for row in rows[:_MAX_ROWS]:
        items: list[dict[str, Any]] = []
        for btn in row[:_MAX_PER_ROW]:
            label = (btn.label or "").strip()[:_MAX_LABEL_CHARS]
            cmd = btn.command or ""
            if not label or not cmd.strip():
                continue
            items.append(
                {
                    "id": btn.button_id or f"pjsk_{idx}",
                    "render_data": {
                        "label": label,
                        "visited_label": label,
                        "style": int(btn.style),
                    },
                    "action": {
                        "type": 2,
                        "permission": {"type": 2},
                        "data": cmd,
                        "enter": bool(btn.enter),
                        "reply": False,
                        "unsupport_tips": btn.unsupport_tips,
                    },
                }
            )
            idx += 1
        if items:
            built_rows.append({"buttons": items})
    if not built_rows:
        return None
    return {"content": {"rows": built_rows}}


def _bot_key(event: Any) -> tuple[str, str]:
    pid = ""
    sid = ""
    for attr, is_pid in (("get_platform_id", True), ("get_self_id", False)):
        fn = getattr(event, attr, None)
        if callable(fn):
            try:
                val = str(fn() or "").strip()
            except Exception:
                val = ""
            if is_pid:
                pid = val
            else:
                sid = val
    return pid or "default", sid or "default"


def _safe_exc(exc: BaseException, *secrets: str) -> str:
    code = getattr(exc, "code", None) or getattr(exc, "status", None) or ""
    msg = str(exc)
    for sec in secrets:
        if sec:
            msg = msg.replace(sec, "***")
    msg = msg.replace("\n", " ")[:180]
    prefix = f"{type(exc).__name__}" + (f"(code={code})" if code else "")
    return f"{prefix}: {msg}" if msg else prefix


def _is_permanent_rejection(exc: BaseException) -> bool:
    code_str = str(getattr(exc, "code", "") or "")
    text = f"{code_str} {exc}".lower()
    if any(tok in text for tok in ("429", "rate limit", "timeout", "timed out", "500", "502", "503", "504")):
        return False
    if _MESSAGE_SCOPED_CODE_RE.search(text):
        return False
    status = (
        getattr(exc, "status", None)
        or getattr(exc, "http_status", None)
        or getattr(exc, "code_http", None)
    )
    if isinstance(status, int) and status > 0:
        return 400 <= status < 500 and status != 429
    if _HTTP_ERR_RE.search(text):
        return True
    return any(
        tok in text
        for tok in (
            "markdown",
            "keyboard",
            "permission",
            "forbidden",
            "not allow",
            "invalid",
            "不允许",
            "权限",
            "未开通",
        )
    )


class NativeKeyboardSender:
    """发送 QQ 官方原生指令按钮（md+kb 优先 → text+kb 降级）。"""

    def __init__(self, *, timeout: float = 6.0, capability_ttl: float = _CAPABILITY_CACHE_TTL) -> None:
        self.timeout = timeout
        self._ttl = capability_ttl
        self._blocked_until: dict[tuple[str, str, str], float] = {}

    def clear_cache(self) -> None:
        self._blocked_until.clear()

    def _is_blocked(self, bot_key: tuple[str, str], cap: str) -> bool:
        full_key = (bot_key[0], bot_key[1], cap)
        ts = self._blocked_until.get(full_key)
        if ts is None:
            return False
        if time.monotonic() >= ts:
            self._blocked_until.pop(full_key, None)
            return False
        return True

    def _mark_blocked(self, bot_key: tuple[str, str], cap: str) -> None:
        self._blocked_until[(bot_key[0], bot_key[1], cap)] = time.monotonic() + self._ttl

    def is_markdown_blocked(self, event: Any) -> bool:
        return self._is_blocked(_bot_key(event), "markdown")

    def _get_qqoffice_service(self, context: Any) -> Any | None:
        if context is None:
            return None
        getter = getattr(context, "get_registered_star", None)
        if not callable(getter):
            return None
        try:
            meta = getter(QQOFFICE_PLUGIN_NAME)
        except Exception:
            return None
        if not (meta and getattr(meta, "activated", False) and getattr(meta, "star_cls", None)):
            return None
        get_service = getattr(meta.star_cls, "get_service", None)
        if not callable(get_service):
            return None
        try:
            service = get_service(api_version=1)
            status = service.get_status()
            if not (isinstance(status, dict) and status.get("ready")):
                return None
            return service
        except Exception:
            return None

    async def send_text(
        self,
        context: Any,
        event: Any,
        text: str,
        rows: Sequence[Sequence[NativeButton]],
        *,
        markdown_text: str | None = None,
        on_sent: Callable[[], None] | None = None,
    ) -> bool:
        if event is None or not can_use_native_keyboard(event):
            return False
        keyboard = build_keyboard_payload(rows)
        if keyboard is None:
            return False
        scene, target = resolve_scene_and_target(event)
        if not scene or not target:
            return False
        bot_key = _bot_key(event)
        if self._is_blocked(bot_key, "buttons"):
            return False

        md_blocked = self._is_blocked(bot_key, "markdown")
        active_md = markdown_text if markdown_text is not None else escape_qq_markdown(text)
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")

        qqoffice = self._get_qqoffice_service(context)
        if qqoffice is not None:
            delivered = await self._send_via_qqoffice(
                qqoffice,
                event,
                text,
                active_md,
                keyboard,
                bot_key,
                md_blocked=md_blocked,
                target=target,
                msg_id=msg_id,
            )
            if delivered is not None:
                if delivered:
                    (on_sent or (lambda: bump_passive_sends(event, 1)))()
                return delivered

        delivered = await self._send_via_botpy(
            event,
            scene,
            target,
            text,
            active_md,
            keyboard,
            bot_key,
            md_blocked=md_blocked,
            msg_id=msg_id,
        )
        if delivered:
            (on_sent or (lambda: bump_passive_sends(event, 1)))()
        return delivered

    async def _send_via_qqoffice(
        self,
        qqoffice: Any,
        event: Any,
        text: str,
        active_md: str,
        keyboard: dict[str, Any],
        bot_key: tuple[str, str],
        *,
        md_blocked: bool,
        target: str,
        msg_id: str,
    ) -> bool | None:
        try:
            qq = qqoffice.for_event(event)
        except Exception as exc:
            logger.warning(
                "[pjsk_games] qqoffice_expand for_event 不可用，改走 botpy: %s",
                _safe_exc(exc, target, msg_id),
            )
            return None

        if not md_blocked and active_md:
            try:
                await asyncio.wait_for(
                    qq.send_rich(markdown=qqoffice.md(active_md), keyboard={"keyboard": keyboard}),
                    timeout=self.timeout,
                )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[pjsk_games] qqoffice md+kb 发送失败 (bot=%s): %s",
                    bot_key[0],
                    _safe_exc(exc, target, msg_id),
                )
                if _is_permanent_rejection(exc):
                    self._mark_blocked(bot_key, "markdown")
                elif "not supported" in str(exc).lower() or type(exc).__name__ == "QQOfficeNotSupported":
                    pass
                else:
                    return False

        try:
            await asyncio.wait_for(
                qq.send_rich(content=text, keyboard={"keyboard": keyboard}),
                timeout=self.timeout,
            )
            logger.warning(
                "[pjsk_games] keyboard 降级为 text+kb (qqoffice bot=%s，群聊客户端可能不显示按钮)",
                bot_key[0],
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "[pjsk_games] qqoffice text+kb 发送失败 (bot=%s): %s",
                bot_key[0],
                _safe_exc(exc, target, msg_id),
            )
            if _is_permanent_rejection(exc):
                self._mark_blocked(bot_key, "buttons")
            return False

    async def _send_via_botpy(
        self,
        event: Any,
        scene: str,
        target: str,
        text: str,
        active_md: str,
        keyboard: dict[str, Any],
        bot_key: tuple[str, str],
        *,
        md_blocked: bool,
        msg_id: str,
    ) -> bool:
        if scene == "group":
            api = getattr(getattr(event, "bot", None), "api", None)
            sender_fn = getattr(api, "post_group_message", None)
            id_key = "group_openid"
            always_seq = True
        else:
            sender_fn = getattr(event, "post_c2c_message", None)
            id_key = "openid"
            always_seq = False
        if not callable(sender_fn):
            logger.warning("[pjsk_games] botpy 发送入口不可用 (scene=%s bot=%s)", scene, bot_key[0])
            return False

        base_seq = random.randint(1, 9000)
        attempts: list[tuple[str, dict[str, Any]]] = []
        if not md_blocked and active_md:
            attempts.append(("md+kb", {"msg_type": 2, "markdown": {"content": active_md}}))
        attempts.append(("text+kb", {"msg_type": 0, "content": text}))

        for index, (mode, extra) in enumerate(attempts):
            payload: dict[str, Any] = {
                id_key: target,
                "keyboard": keyboard,
                **extra,
            }
            if msg_id:
                payload["msg_id"] = msg_id
            if always_seq or msg_id:
                payload["msg_seq"] = base_seq + index
            try:
                res = await asyncio.wait_for(sender_fn(**payload), timeout=self.timeout)
                if not res:
                    raise RuntimeError("QQ API returned empty result")
                if mode != "md+kb":
                    logger.warning(
                        "[pjsk_games] keyboard 降级为 %s (botpy:%s bot=%s)",
                        mode,
                        scene,
                        bot_key[0],
                    )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[pjsk_games] botpy %s(%s) 发送失败 (bot=%s): %s",
                    scene,
                    mode,
                    bot_key[0],
                    _safe_exc(exc, target, msg_id),
                )
                if not _is_permanent_rejection(exc):
                    return False
                if mode == "md+kb":
                    self._mark_blocked(bot_key, "markdown")

        self._mark_blocked(bot_key, "buttons")
        return False


# ---------- PJSK 五合一游戏按钮预设 ----------


def round_intro_buttons(
    *,
    options_count: int = 0,
    auto_mode: bool = False,
    game: str = "",
) -> ButtonRows:
    rows: list[tuple[NativeButton, ...]] = []
    n = max(0, int(options_count))
    if 0 < n <= 20:
        per_row = 4 if n == 12 else (5 if n % 5 == 0 or n > 12 else 4)
        for start in range(1, n + 1, per_row):
            end = min(n, start + per_row - 1)
            rows.append(
                tuple(
                    NativeButton(str(i), f"/{i}", enter=True, style=0, button_id=f"pjsk_opt_{i}")
                    for i in range(start, end + 1)
                )
            )
    ctrl: list[NativeButton] = []
    if n == 0 and game in ("card", "jacket", "wordle"):
        input_label = "输入角色" if game == "card" else "输入歌名"
        ctrl.append(
            NativeButton(input_label, "/答 ", enter=False, style=1, button_id=f"pjsk_input_{game}")
        )
    ctrl.append(
        NativeButton("退出本局", "/退出本局", enter=True, style=0, button_id="pjsk_quit_round")
    )
    if auto_mode:
        ctrl.append(
            NativeButton("退出自动", "/退出自动模式", enter=True, style=0, button_id="pjsk_quit_auto")
        )
    rows.append(tuple(ctrl))
    return tuple(rows)


def round_settlement_buttons(config: Any, game: str, current_server: str) -> ButtonRows:
    start_cmd = _GAME_START_COMMANDS.get(game, "猜歌")
    next_server = SERVER_SC if current_server == SERVER_JP else SERVER_JP
    switch_cmd = f"pjsk切换{SERVER_LABELS[next_server]}题库"
    score_cmd = GAME_SCORE_COMMANDS.get(game, "pjsk分数")
    rank_cmd = GAME_RANK_COMMANDS.get(game, "猜歌排行榜")

    row1 = (
        NativeButton("再来一局", f"/{start_cmd}", enter=True, style=1, button_id=f"pjsk_again_{game}"),
        NativeButton(f"切{SERVER_LABELS[next_server]}", f"/{switch_cmd}", enter=True, style=0, button_id="pjsk_switch"),
        NativeButton("个人分数", f"/{score_cmd}", enter=True, style=0, button_id=f"pjsk_score_{game}"),
        NativeButton("排行榜", f"/{rank_cmd}", enter=True, style=0, button_id=f"pjsk_rank_{game}"),
    )
    quick = get_quick_entries(config)
    if quick:
        row2 = tuple(
            NativeButton(entry.lstrip("/"), f"/{entry.lstrip('/')}", enter=True, style=0, button_id=f"pjsk_q_{i}")
            for i, entry in enumerate(quick[:5], 1)
            if entry.lstrip("/")
        )
        return (row1, row2) if row2 else (row1,)
    return (row1,)


def score_buttons(config: Any, game: str | None = None) -> ButtonRows:
    if game and game in GAME_RANK_COMMANDS:
        start_cmd = _GAME_START_COMMANDS.get(game, "猜歌")
        label = GAME_LABELS.get(game, game)
        row1 = (
            NativeButton(f"玩{label}", f"/{start_cmd}", enter=True, style=1, button_id=f"pjsk_play_{game}"),
            NativeButton(f"{label}排行", f"/{GAME_RANK_COMMANDS[game]}", enter=True, style=0, button_id=f"pjsk_rk_{game}"),
            NativeButton("全部战绩", "/pjsk分数", enter=True, style=0, button_id="pjsk_all_score"),
        )
    else:
        row1 = (
            NativeButton("猜歌", "/猜歌", enter=True, style=1, button_id="pjsk_g_song"),
            NativeButton("猜卡面", "/猜卡面", enter=True, style=0, button_id="pjsk_g_card"),
            NativeButton("猜曲绘", "/猜曲绘", enter=True, style=0, button_id="pjsk_g_jacket"),
            NativeButton("歌词猜曲", "/歌词猜曲", enter=True, style=0, button_id="pjsk_g_lyrics"),
            NativeButton("Wordle", "/wordle", enter=True, style=0, button_id="pjsk_g_wordle"),
        )
    quick = get_quick_entries(config)
    if game and quick:
        row2 = tuple(
            NativeButton(entry.lstrip("/"), f"/{entry.lstrip('/')}", enter=True, style=0, button_id=f"pjsk_sq_{i}")
            for i, entry in enumerate(quick[:5], 1)
            if entry.lstrip("/")
        )
        return (row1, row2) if row2 else (row1,)
    return (row1,)


def ranking_buttons(config: Any, game: str, current_server: str) -> ButtonRows:
    start_cmd = _GAME_START_COMMANDS.get(game, "猜歌")
    next_server = SERVER_SC if current_server == SERVER_JP else SERVER_JP
    switch_cmd = f"pjsk切换{SERVER_LABELS[next_server]}题库"
    score_cmd = GAME_SCORE_COMMANDS.get(game, "pjsk分数")
    row1 = (
        NativeButton(f"玩{GAME_LABELS.get(game, game)}", f"/{start_cmd}", enter=True, style=1, button_id=f"pjsk_rp_{game}"),
        NativeButton("个人分数", f"/{score_cmd}", enter=True, style=0, button_id=f"pjsk_rs_{game}"),
        NativeButton(f"切{SERVER_LABELS[next_server]}", f"/{switch_cmd}", enter=True, style=0, button_id="pjsk_rsw"),
        NativeButton("全部战绩", "/pjsk分数", enter=True, style=0, button_id="pjsk_rall"),
    )
    return (row1,)
