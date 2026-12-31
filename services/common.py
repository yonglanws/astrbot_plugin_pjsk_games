"""共享基础设施：原子写、配置转换、身份归一化、权限校验、指令装饰器与 QQ 官机适配。

集中承接原 5 个 PJSK 插件中完全重复的胶水代码，避免状态分裂与行为漂移。
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
import re
import threading
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote, unquote

try:
    from astrbot.api import logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.core.utils.session_waiter import SessionFilter
    import astrbot.api.message_components as Comp
except ImportError:  # pragma: no cover - 单元测试 stub 兜底
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")
    AstrMessageEvent = Any  # type: ignore[misc,assignment]
    filter = None  # type: ignore[assignment]
    Comp = None  # type: ignore[assignment]

    class SessionFilter:  # type: ignore[no-redef]
        def filter(self, event: Any) -> str:
            return ""


# ---------- 常量 ----------

PLUGIN_NAME = "astrbot_plugin_pjsk_games"
DEFAULT_PLATFORM_NAME = "aiocqhttp"
OFFICIAL_PLATFORM_NAME = "qq_official"
OFFICIAL_PLATFORM_NAMES = frozenset({OFFICIAL_PLATFORM_NAME, "qq_official_webhook"})
MAX_BINDINGS_PER_QQ = 2
OFFICIAL_QID_PATTERN = re.compile(r"^[0-9a-fA-F]{32}$")
SERVER_JP = "jp"
SERVER_SC = "sc"
SERVER_LABELS = {
    SERVER_JP: "日服",
    SERVER_SC: "国服",
}
DEFAULT_CONNECT_TEMPLATE = (
    '<qqbot-cmd-input text="{encoded_command}" show="{encoded_name}" />'
)
LEGACY_TEMPLATE_MARKERS = ("{encoded_at_text}", "{at_text}", "mqqapi://")

# QQ 官方被动回复条数上限（按单条入站消息 msg_id 计）
QQ_OFFICIAL_PASSIVE_LIMIT = 5
PASSIVE_SENDS_EXTRA_KEY = "_passive_sends_used"

STRIP_PREFIXES = ("/", "／", "!", "！")
QUIT_ROUND_WORDS = frozenset({"退出本局", "仅退出本局"})
QUIT_AUTO_WORDS = frozenset({"退出自动模式"})
QUIT_COMPAT_WORDS = frozenset({"退出"})
AUTO_STOP_ALIASES = frozenset(
    {
        "退出自动猜歌",
        "停止自动猜歌",
        "停止自动猜卡",
        "停止自动猜卡面",
        "停止自动猜曲绘",
        "停止自动歌词猜曲",
        "停止自动wordle",
    }
)
ALL_EXIT_WORDS = QUIT_ROUND_WORDS | QUIT_AUTO_WORDS | QUIT_COMPAT_WORDS | AUTO_STOP_ALIASES

_GAMES_META = (
    ("song", "猜歌", "猜歌分数", "猜歌排行榜"),
    ("card", "猜卡面", "猜卡面分数", "猜卡面排行榜"),
    ("jacket", "猜曲绘", "猜曲绘分数", "猜曲绘排行榜"),
    ("lyrics", "歌词猜曲", "歌词猜曲分数", "歌词猜曲排行榜"),
    ("wordle", "Wordle", "wordle分数", "wordle排行榜"),
)
GAME_LABELS = {gid: label for gid, label, _, _ in _GAMES_META}
GAME_SCORE_COMMANDS = {gid: scmd for gid, _, scmd, _ in _GAMES_META}
GAME_RANK_COMMANDS = {gid: rcmd for gid, _, _, rcmd in _GAMES_META}
VALID_GAMES = tuple(gid for gid, _, _, _ in _GAMES_META)

# 避免在单局进行中误吞其他 PJSK 娱乐指令
RESERVED_COMMAND_PREFIXES = (
    "pjsk猜歌", "猜歌", "2倍速猜歌", "二倍速猜歌", "倒放猜歌", "随机猜歌", "rgs", "自动猜歌", "连续猜歌", "autogs",
    "pjsk猜卡面", "猜卡面", "猜卡", "猜卡牌", "gc", "pjsk自动猜卡面", "自动猜卡", "自动猜卡面", "agc", "测试猜卡",
    "pjsk猜曲绘", "猜曲绘", "曲绘猜曲", "猜封面", "自动猜曲绘", "自动猜封面",
    "pjsk歌词猜曲", "歌词猜曲", "猜歌词", "歌词识曲", "歌词猜歌", "自动歌词猜曲", "pjsk自动歌词猜曲", "自动猜歌词",
    "wordle", "pjskwordle", "pjsk_wordle", "自动wordle", "自动pjskwordle",
    "切换国服", "切换日服", "pjsk切换", "猜歌切换", "猜卡面切换", "猜卡切换", "猜曲绘切换", "歌词猜曲切换", "wordle切换",
    "pjsk分数", "pjsk帮助", "pjsk娱乐帮助", "pjsk刷新题库", "pjsk题库状态", "pjsk重置次数", "pjsk自定义名称",
    "猜歌分数", "猜卡面分数", "猜曲绘分数", "歌词猜曲分数", "wordle分数",
    "猜歌排行榜", "猜卡面排行榜", "猜曲绘排行榜", "歌词猜曲排行榜", "wordle排行榜",
    "自定义名称", "刷新本地数据", "重载本地数据", "刷新数据", "更新wordle题库", "刷新wordle题库",
    "绑定qq", "验证qq", "解绑qq", "查看统计", "mode_stats", "题型统计", "群猜歌排行榜", "群wordle排行榜",
    "重置猜歌次数", "重置猜卡面次数", "重置题型统计", "同步分数",
)


# ---------- 文件与文本辅助 ----------


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f"{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path | str, text: str, encoding: str = "utf-8") -> None:
    atomic_write_bytes(path, text.encode(encoding))


def cfg_int(config: Any, key: str, default: int, *, min_val: Optional[int] = None, max_val: Optional[int] = None) -> int:
    raw = config.get(key, default) if hasattr(config, "get") else default
    try:
        if raw is None or isinstance(raw, bool):
            val = int(default)
        else:
            val = int(str(raw).strip())
    except (TypeError, ValueError):
        val = int(default)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def cfg_float(
    config: Any,
    key: str,
    default: float,
    *,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> float:
    raw = config.get(key, default) if hasattr(config, "get") else default
    try:
        if raw is None or isinstance(raw, bool):
            val = float(default)
        else:
            val = float(str(raw).strip())
    except (TypeError, ValueError):
        val = float(default)
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def cfg_bool(config: Any, key: str, default: bool) -> bool:
    raw = config.get(key, default) if hasattr(config, "get") else default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return bool(default) if raw is None else bool(raw)


def sanitize_single_line(text: Any, max_len: int = 80) -> str:
    s = str(text or "")
    s = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len]
    return s


def escape_markdown_inline(text: Any, max_len: int = 40) -> str:
    """防止用户昵称注入 `<qqbot-cmd-input ...>` 或破坏官方 markdown 排版。"""
    s = sanitize_single_line(text, max_len=max_len)
    for ch in ("\\", "<", ">", "`", "[", "]", "(", ")", "*"):
        s = s.replace(ch, "")
    return s or "玩家"


def mask_user_id(user_id: Any) -> str:
    uid = str(user_id or "").strip()
    if OFFICIAL_QID_PATTERN.match(uid):
        return f"{uid[:4]}…{uid[-4:]}"
    return uid


def strip_command_prefix(text: str) -> str:
    s = str(text or "").strip()
    while s and s[0] in STRIP_PREFIXES:
        s = s[1:].strip()
    return s


def normalize_text(text: str) -> str:
    """NFKC + 小写 + 去除空白与常见标点。"""
    s = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    return re.sub(
        r"[\s\-_/·・:：!！?？'\"“”‘’()（）\[\]【】{}<>《》,，.。~～`、;；]+",
        "",
        s,
    )


def has_emoji_or_non_bmp(text: str) -> bool:
    for ch in str(text or ""):
        cp = ord(ch)
        if cp > 0xFFFF or 0x2600 <= cp <= 0x27BF or 0x2300 <= cp <= 0x23FF or cp in (0x200D, 0xFE0F):
            return True
    return False


# ---------- 有界会话工具（不驱逐持锁/活跃项） ----------


class SessionLockRegistry:
    """按会话保存 asyncio.Lock，永不在持有或等待期间驱逐，避免双锁并发。"""

    def __init__(self, max_idle: int = 1000) -> None:
        self._locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._refs: dict[str, int] = {}
        self._max_idle = max(64, int(max_idle))

    def acquire_ref(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        else:
            self._locks.move_to_end(session_id)
        self._refs[session_id] = self._refs.get(session_id, 0) + 1
        return lock

    def release_ref(self, session_id: str, lock: asyncio.Lock) -> None:
        if self._locks.get(session_id) is not lock:
            return
        rem = self._refs.get(session_id, 0) - 1
        if rem <= 0:
            self._refs.pop(session_id, None)
            self._maybe_prune()
        else:
            self._refs[session_id] = rem

    def get(self, session_id: str) -> asyncio.Lock:
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        else:
            self._locks.move_to_end(session_id)
        return lock

    def _maybe_prune(self) -> None:
        if len(self._locks) <= self._max_idle:
            return
        for key in list(self._locks.keys()):
            if len(self._locks) <= self._max_idle:
                break
            lock = self._locks.get(key)
            if lock is not None and not lock.locked() and self._refs.get(key, 0) <= 0:
                self._locks.pop(key, None)

    def clear(self) -> None:
        self._locks.clear()
        self._refs.clear()


# ---------- 平台、身份、权限与会话 ----------


def normalize_platform_name(platform_name: Optional[str]) -> str:
    raw = str(platform_name or DEFAULT_PLATFORM_NAME).strip().lower()
    if raw in OFFICIAL_PLATFORM_NAMES:
        return OFFICIAL_PLATFORM_NAME
    return raw


def get_event_platform_name(event: Any) -> str:
    try:
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            name = getter()
            if name:
                return normalize_platform_name(str(name))
    except Exception:
        pass
    # 兜底尝试从 unified_msg_origin 提取平台前缀（避免官机误退化为 aiocqhttp）
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if ":" in umo:
        prefix = umo.split(":", 1)[0].strip().lower()
        if prefix in OFFICIAL_PLATFORM_NAMES or "qq_official" in prefix or "qqofficial" in prefix:
            return OFFICIAL_PLATFORM_NAME
    return DEFAULT_PLATFORM_NAME


def is_official_event(event: Any) -> bool:
    return get_event_platform_name(event) == OFFICIAL_PLATFORM_NAME


def get_event_openid(event: Any) -> str:
    try:
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            val = getter("mzkbot_openid")
            if val:
                return str(val).strip()
    except Exception:
        pass
    return ""


def get_normalized_session_id(event: Any) -> str:
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if umo:
        return umo
    plat = get_event_platform_name(event)
    try:
        gid = event.get_group_id()
        if gid:
            return f"{plat}:GroupMessage:{gid}"
    except Exception:
        pass
    try:
        uid = str(event.get_sender_id() or "").strip()
    except Exception:
        uid = ""
    return f"{plat}:FriendMessage:{uid}"


def get_group_id(event: Any) -> str:
    try:
        gid = event.get_group_id()
        return str(gid).strip() if gid else ""
    except Exception:
        return ""


def is_group_allowed(event: Any, config: Any) -> bool:
    raw = config.get("group_whitelist", []) if hasattr(config, "get") else []
    whitelist = {str(x).strip() for x in (raw or []) if str(x).strip()}
    if not whitelist:
        return True
    gid = get_group_id(event)
    if not gid:
        # 私聊/C2C 默认放行，避免配置群白名单后私聊全部被误拒
        return True
    return gid in whitelist


def normalize_id_set(raw: Iterable[Any]) -> frozenset[str]:
    return frozenset(str(x).strip().casefold() for x in (raw or []) if str(x).strip())


def is_user_blacklisted(event: Any, config: Any, *, resolved_user_id: str = "") -> bool:
    raw = config.get("blacklist", []) if hasattr(config, "get") else []
    blocked = normalize_id_set(raw)
    if not blocked:
        return False
    candidates = [str(event.get_sender_id() or ""), get_event_openid(event), resolved_user_id]
    return any(c.strip().casefold() in blocked for c in candidates if c and c.strip())


def is_event_super_user(event: Any, config: Any, *, resolved_user_id: str = "") -> bool:
    raw = config.get("super_users", []) if hasattr(config, "get") else []
    admins = normalize_id_set(raw)
    if admins:
        candidates = [str(event.get_sender_id() or ""), get_event_openid(event), resolved_user_id]
        if any(c.strip().casefold() in admins for c in candidates if c and c.strip()):
            return True
    # 兼容 AstrBot 原生管理员判定（注意是方法 event.is_admin()）
    try:
        fn = getattr(event, "is_admin", None)
        if callable(fn):
            return bool(fn())
        return bool(fn)
    except Exception:
        return False


def is_at_bot_event(event: Any, *, allow_private: bool = True) -> bool:
    if allow_private and not get_group_id(event):
        return True
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is None:
        return bool(getattr(event, "is_at_or_wake_command", False))
    self_id = str(getattr(msg_obj, "self_id", "") or "").strip()
    chain = getattr(msg_obj, "message", None) or []
    at_cls = getattr(Comp, "At", None) if Comp is not None else None
    found_any_at = False
    for seg in chain:
        is_at = (at_cls is not None and isinstance(seg, at_cls)) or type(seg).__name__ == "At"
        if not is_at:
            continue
        found_any_at = True
        qq = str(getattr(seg, "qq", "") or "").strip()
        if not self_id or self_id.lower() in OFFICIAL_PLATFORM_NAMES:
            if getattr(event, "is_at_or_wake_command", False):
                return True
            continue
        if qq == self_id or qq.casefold() == self_id.casefold():
            return True
    # 某些官机适配器只在 text 前缀或 extra 里标注被 @，保留 is_at_or_wake_command 检查
    if not found_any_at and getattr(event, "is_at_or_wake_command", False):
        return True
    return False


def is_unrelated_command_event(event: Any) -> bool:
    """检查 AstrBot 4.30 activated_handlers，避免吞掉其他插件的 / 指令。"""
    try:
        getter = getattr(event, "get_extra", None)
        handlers = getter("activated_handlers") if callable(getter) else None
        if handlers:
            for h in handlers:
                filters = getattr(h, "event_filters", None) or ()
                for flt in filters:
                    tname = type(flt).__name__
                    if tname in ("CommandFilter", "CommandGroupFilter", "RegexFilter"):
                        return True
    except Exception:
        pass
    raw = str(getattr(event, "message_str", "") or "").strip()
    if raw.startswith(STRIP_PREFIXES):
        cleaned = strip_command_prefix(raw)
        if cleaned in ALL_EXIT_WORDS:
            return False
        if cleaned and not (cleaned.isascii() and cleaned.isdigit()):
            low = cleaned.lower()
            for pref in RESERVED_COMMAND_PREFIXES:
                if low == pref or low.startswith(pref + " "):
                    return True
                if pref.endswith("切换") and low.startswith(pref):
                    return True
    return False


# ---------- AstrBot 指令注册与 LLM 抑制 ----------


def suppress_default_llm(event: Any) -> None:
    """AstrBot 4.30 语义：event.should_call_llm(True) 才是抑制默认 LLM 回复。"""
    try:
        fn = getattr(event, "should_call_llm", None)
        if callable(fn):
            fn(True)
    except Exception:
        pass


def expand_slash_aliases(cmd_name: str, aliases: Iterable[str] = ()) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for base in [cmd_name, *aliases]:
        b = str(base or "").strip()
        if not b:
            continue
        if b not in seen and b != cmd_name:
            seen.add(b)
            ordered.append(b)
        slashed = f"/{b}" if not b.startswith("/") else b
        if slashed != cmd_name and slashed not in seen:
            seen.add(slashed)
            ordered.append(slashed)
    return ordered


def command(name: str, *, alias: Iterable[str] = ()) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """统一指令装饰器：确定性顺序补全 `/` 前缀别名，并在触发时抑制默认 LLM。"""
    alias_list = expand_slash_aliases(name, alias)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.isasyncgenfunction(func):
            @functools.wraps(func)
            async def gen_wrapper(self: Any, event: Any, *args: Any, **kwargs: Any):
                suppress_default_llm(event)
                async for item in func(self, event, *args, **kwargs):
                    yield item

            wrapped = gen_wrapper
        else:
            @functools.wraps(func)
            async def coro_wrapper(self: Any, event: Any, *args: Any, **kwargs: Any):
                suppress_default_llm(event)
                return await func(self, event, *args, **kwargs)

            wrapped = coro_wrapper

        if filter is not None:
            return filter.command(name, alias=alias_list)(wrapped)
        return wrapped

    return decorator


# ---------- QQ 官方机器人 Markdown 与被动回复预算 ----------


def get_official_self_id(event: Any) -> str:
    msg_obj = getattr(event, "message_obj", None)
    sid = str(getattr(msg_obj, "self_id", "") or "").strip() if msg_obj else ""
    if sid.lower() in OFFICIAL_PLATFORM_NAMES:
        return ""
    return sid


def get_connect_template(config: Any) -> str:
    raw = str(config.get("connect_link_template", DEFAULT_CONNECT_TEMPLATE) or "").strip() if hasattr(config, "get") else DEFAULT_CONNECT_TEMPLATE
    if not raw:
        return ""
    if any(m in raw for m in LEGACY_TEMPLATE_MARKERS):
        return DEFAULT_CONNECT_TEMPLATE
    return raw


def build_connect_link(command_text: str, config: Any, *, show: str = "", self_id: str = "") -> str:
    label = sanitize_single_line(show or command_text, max_len=30)
    cmd = str(command_text or "").strip()
    if not cmd:
        return label
    template = get_connect_template(config)
    if not template:
        return f"（{label}：{cmd}）"
    try:
        return template.format(
            name=label,
            command=cmd,
            self_id=self_id,
            encoded_name=quote(label, safe=""),
            encoded_command=quote(cmd, safe=""),
        )
    except Exception:
        return f"（{label}：{cmd}）"


def get_quick_entries(config: Any) -> list[str]:
    raw = config.get("quick_entries", []) if hasattr(config, "get") else []
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = sanitize_single_line(item, max_len=24)
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            result.append(name)
    return result


def get_passive_sends_used(event: Any) -> int:
    try:
        getter = getattr(event, "get_extra", None)
        return max(0, int(getter(PASSIVE_SENDS_EXTRA_KEY) or 0)) if callable(getter) else 0
    except Exception:
        return 0


def bump_passive_sends(event: Any, delta: int = 1) -> int:
    cur = get_passive_sends_used(event) + max(0, int(delta))
    try:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(PASSIVE_SENDS_EXTRA_KEY, cur)
    except Exception:
        pass
    return cur


def can_send_passive(event: Any, *, reserve: int = 0) -> bool:
    if not is_official_event(event):
        return True
    return get_passive_sends_used(event) + reserve < QQ_OFFICIAL_PASSIVE_LIMIT


async def send_markdown_with_fallback(
    event: Any,
    markdown_text: str,
    plain_fallback: Optional[str] = None,
    *,
    force_plain: bool = False,
) -> bool:
    """发送官机 Markdown 消息；无权限或失败时自动降级为纯文本，并累加被动回复计数。"""
    plain_text = plain_fallback if plain_fallback is not None else re.sub(r"<qqbot-cmd-input[^>]*show=\"([^\"]+)\"[^>]*/>", lambda m: f"[{unquote(m.group(1))}]", markdown_text)
    if not is_official_event(event) or force_plain:
        try:
            await event.send(event.plain_result(plain_text))
            if is_official_event(event):
                bump_passive_sends(event, 1)
            return True
        except Exception as exc:
            logger.warning(f"[pjsk_games] 发送纯文本消息失败: {exc}")
            return False

    try:
        res = event.make_result()
        res.chain = [Comp.Plain(markdown_text)] if Comp is not None else [markdown_text]
        if hasattr(res, "use_markdown"):
            res.use_markdown(True)
        await event.send(res)
        bump_passive_sends(event, 1)
        return True
    except Exception as exc:
        logger.warning(f"[pjsk_games] 官机 Markdown 发送失败，降级纯文本: {exc}")
        try:
            await event.send(event.plain_result(plain_text))
            bump_passive_sends(event, 1)
            return True
        except Exception as exc2:
            logger.warning(f"[pjsk_games] 纯文本降级发送也失败: {exc2}")
            return False


async def send_result_safe(event: Any, result: Any) -> bool:
    try:
        await event.send(result)
        if is_official_event(event):
            bump_passive_sends(event, 1)
        return True
    except Exception as exc:
        logger.warning(f"[pjsk_games] 发送消息失败: {exc}")
        return False


def build_official_footer(
    config: Any,
    game: str,
    current_server: str,
    self_id: str = "",
) -> str:
    next_server = SERVER_SC if current_server == SERVER_JP else SERVER_JP
    switch_cmd = f"pjsk切换{SERVER_LABELS[next_server]}题库"
    score_cmd = GAME_SCORE_COMMANDS.get(game, "pjsk分数")
    rank_cmd = GAME_RANK_COMMANDS.get(game, "猜歌排行榜")
    line1 = "  ".join(
        [
            build_connect_link(switch_cmd, config, show=f"切换{SERVER_LABELS[next_server]}", self_id=self_id),
            build_connect_link(score_cmd, config, show="个人分数", self_id=self_id),
            build_connect_link(rank_cmd, config, show="排行榜", self_id=self_id),
        ]
    )
    parts = [f"当前题库：{SERVER_LABELS.get(current_server, current_server)}", line1]
    quick = get_quick_entries(config)
    if quick:
        q_links = "  ".join(
            build_connect_link(entry, config, show=entry, self_id=self_id)
            for entry in quick
        )
        parts.append(q_links)
    return "\n".join(parts)


def build_plain_footer(game: str, current_server: str) -> str:
    return ""
