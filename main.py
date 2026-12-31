"""PJSK 五合一娱乐插件（猜歌 / 猜卡面 / 猜曲绘 / 歌词猜曲 / Wordle）。

统一架构：
- 一份 JP/SC MasterData 同步与派生题库（消除五插件版本撕裂）
- 一份曲绘/卡面 LRU 磁盘缓存与资源下载连接池
- 一份 SQLite 数据库（pjsk_games.db）、一套账号绑定适配器、一个全局自定义昵称
- 统一的会话锁、防连开/防重复出题、自动模式状态机与 QQ 官机被动回复预算保护
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
import weakref
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Optional

try:
    from astrbot.api import logger
    from astrbot.api.star import Star, register
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.core.utils.session_waiter import (
        SessionController,
        SessionFilter,
        session_waiter,
    )
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path
    import astrbot.api.message_components as Comp
except ImportError:  # pragma: no cover - 单元测试 stub 兜底
    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context
    Comp = None  # type: ignore[assignment]
    SessionController = Any  # type: ignore[misc,assignment]
    session_waiter = None  # type: ignore[assignment]
    get_astrbot_data_path = None  # type: ignore[assignment]
    filter = None  # type: ignore[assignment]

    def register(*args: Any, **kwargs: Any):
        def _dec(cls: Any) -> Any:
            return cls
        return _dec

    import logging
    logger = logging.getLogger("astrbot_plugin_pjsk_games")
    AstrMessageEvent = Any  # type: ignore[misc,assignment]

    class SessionFilter:  # type: ignore[no-redef]
        def filter(self, event: Any) -> str:
            return ""

try:
    from astrbot.api.star import StarTools
except ImportError:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]

try:
    from astrbot.core.message.message_event_result import MessageChain
except ImportError:  # pragma: no cover
    MessageChain = None  # type: ignore[assignment]

from .binding_adapter import BindingAdapter
from .services.asset_service import AssetService
from .services.audio_service import AudioService
from .services.common import (
    ALL_EXIT_WORDS,
    AUTO_STOP_ALIASES,
    DEFAULT_PLATFORM_NAME,
    GAME_LABELS,
    OFFICIAL_PLATFORM_NAME,
    PLUGIN_NAME,
    QUIT_AUTO_WORDS,
    QUIT_COMPAT_WORDS,
    QUIT_ROUND_WORDS,
    SERVER_JP,
    SERVER_LABELS,
    SERVER_SC,
    SessionLockRegistry,
    atomic_write_text,
    build_connect_link,
    build_official_footer,
    build_plain_footer,
    can_send_passive,
    cfg_bool,
    cfg_int,
    command,
    escape_markdown_inline,
    get_event_openid,
    get_event_platform_name,
    get_group_id,
    get_normalized_session_id,
    get_official_self_id,
    is_at_bot_event,
    is_event_super_user,
    is_group_allowed,
    is_official_event,
    is_unrelated_command_event,
    is_user_blacklisted,
    normalize_id_set,
    normalize_text,
    sanitize_single_line,
    send_markdown_with_fallback,
    send_result_safe,
    strip_command_prefix,
)
from .services.db_service import DatabaseService
from .services.effect_service import EFFECT_LABELS, apply_effect_sync, choose_effect
from .services.html_renderer import HtmlRenderer
from .services.http_client import HttpClient
from .services.lyrics_service import (
    DEFAULT_MOESEKAI_LYRICS_BASE_URL,
    MOESEKAI_ATTRIBUTION_TEXT,
    LyricsService,
    build_moesekai_attribution,
    format_snippet_text,
    select_snippet_pairs,
)
from .services.master_data_service import MasterDataService
from .services.migrate_legacy import auto_migrate_if_empty
from .services.qq_buttons import (
    NativeKeyboardSender,
    can_use_native_keyboard,
    ranking_buttons,
    round_intro_buttons,
    round_settlement_buttons,
    score_buttons,
)
from .services.render_service import RenderService
from .services.runtime_state import (
    MAX_SNAPSHOT_AGE_SEC,
    RuntimeStateStore,
    clear_stale_waiters,
    decode_user_key,
    encode_user_key,
)
from .services.stats_service import StatsService
from .services.wordle_service import (
    SongMatcher,
    WordleGame,
    check_song_answer_text,
    compare_songs,
    score_for_guess_count,
)

PLUGIN_VERSION = "1.0.0"
_RECENT_HISTORY_SIZE = 20


def _strip_answer_prefix(text: str) -> str:
    s = str(text or "").strip()
    if len(s) >= 2 and s[0] == "答" and s[1] in (" ", "　", ":", "："):
        return s[2:].strip()
    return s


_PJSK_PLUGIN_REF: Optional["weakref.ref[PjskGamesPlugin]"] = None
_CustomFilterBase: Any = getattr(filter, "CustomFilter", object) if filter is not None else object


def _register_custom_input_filter(cls: Any):
    if filter is not None and hasattr(filter, "custom_filter"):
        return filter.custom_filter(cls, False, priority=5)
    return lambda fn: fn


class PjskGameInputFilter(_CustomFilterBase):
    """仅在会话存在活跃对局且消息为退出指令或候选答案时唤醒插件，避免吞掉无关群聊或指令。"""

    def filter(self, event: Any, cfg: Any = None) -> bool:
        plugin = _PJSK_PLUGIN_REF() if _PJSK_PLUGIN_REF is not None else None
        if plugin is None or plugin._stopping:
            return False
        try:
            if callable(getattr(event, "is_stopped", None)) and event.is_stopped():
                return False
            try:
                if str(event.get_sender_id()) == str(event.get_self_id()):
                    return False
            except Exception:
                pass
            sid = get_normalized_session_id(event)
            r = plugin._active_rounds.get(sid)
            if not r:
                return False
            raw = str(getattr(event, "message_str", "") or "").strip()
            if not raw or len(raw) > 60:
                return False
            cleaned = strip_command_prefix(raw)
            if not cleaned:
                return False
            if cleaned in ALL_EXIT_WORDS:
                return True
            if r.get("is_official") and get_group_id(event) and not is_at_bot_event(event):
                return False
            game = r.get("game")
            if game in ("song", "lyrics"):
                if cleaned.isascii() and cleaned.isdigit():
                    return 1 <= int(cleaned) <= 20
                if raw.startswith(("/", "／")):
                    return False
                norm = normalize_text(cleaned)
                if len(norm) < 2:
                    return False
                for o in r.get("options") or ():
                    for field in (o.get("cn"), o.get("title"), *(o.get("aliases") or ())):
                        if normalize_text(str(field or "")) == norm:
                            return True
                return False
            ans = _strip_answer_prefix(cleaned)
            if not ans:
                return False
            if raw.startswith(("/", "／")) and not strip_command_prefix(raw).startswith(("答 ", "答　", "答:", "答：")):
                return False
            if game == "card":
                cid = plugin._char_answer_to_id.get(normalize_text(ans))
                if cid is None:
                    return False
                target_cid = int(r.get("target_cid", 0) or 0)
                return cid == target_cid or len(normalize_text(ans)) >= 2
            if game == "jacket":
                srv = str(r.get("server") or SERVER_JP)
                exact_ids = plugin._matchers.get(srv, SongMatcher([])).exact_ids
                norm = normalize_text(ans)
                if norm in exact_ids:
                    return True
                ok, _ = check_song_answer_text(
                    r.get("target") or {}, ans, exact_ids, mode=str(r.get("match_mode") or "permissive")
                )
                return ok
            if game == "wordle":
                if cleaned.startswith(("答 ", "答　", "答:", "答：")):
                    return True
                srv = str(r.get("server") or SERVER_JP)
                other_srv = SERVER_SC if srv == SERVER_JP else SERVER_JP
                matcher = plugin._matchers.get(srv)
                if matcher and matcher.songs and matcher.find_exact(ans) is not None:
                    return True
                other_matcher = plugin._matchers.get(other_srv)
                if other_matcher and other_matcher.songs and other_matcher.find_exact(ans) is not None:
                    return True
                # 当开启 wordle_fuzzy_always_match 时，模糊匹配放在异步 _handle_round_input（to_thread）中判定，
                # 避免在主事件循环同步扫全曲库，同时不漏掉得分在 [0.35, 0.60) 的猜测。
                if matcher and matcher.songs and bool(r.get("always_match", True)):
                    norm = normalize_text(ans)
                    if len(norm) >= 2:
                        return True
                return False
            return False
        except Exception as exc:
            logger.warning(f"[pjsk_games] 输入过滤器异常: {exc}")
            return False


class _PjskSessionFilter(SessionFilter):
    """命名空间隔离的 session_waiter 过滤器，避免跨插件会话键冲突与吞指令。"""

    def __init__(
        self,
        plugin_ns: str,
        target_session: str,
        *,
        is_official: bool,
        allow_gap_only: bool = False,
        origin_event: Any = None,
    ) -> None:
        self._ns = plugin_ns
        self._target = target_session
        self._is_official = is_official
        self._gap_only = allow_gap_only
        self._origin_event = origin_event
        self._registered = False

    def filter(self, event: Any) -> str:
        sid = get_normalized_session_id(event)
        skip_key = f"{self._ns}:skip:{id(event)}"
        if sid != self._target:
            return skip_key
        # 开局事件自身携带开局 CommandFilter；首次注册必须返回真实会话键，
        # 否则 SessionWaiter 会把会话注册到 skip 键导致后续作答全部漏给 LLM。
        if not self._registered or (
            self._origin_event is not None and event is self._origin_event
        ):
            self._registered = True
            return f"{self._ns}:{sid}"
        raw = str(getattr(event, "message_str", "") or "").strip()
        if not raw or len(raw) > 60:
            return skip_key
        cleaned = strip_command_prefix(raw)
        if not cleaned:
            return skip_key
        # 控制词（退出本局/退出自动模式/退出）优先放行（官机群聊兼容无 @ 控制词）
        if cleaned in ALL_EXIT_WORDS:
            return f"{self._ns}:{sid}"
        if self._gap_only:
            return skip_key
        if is_unrelated_command_event(event):
            return skip_key
        if self._is_official and get_group_id(event) and not is_at_bot_event(event):
            return skip_key
        return f"{self._ns}:{sid}"


def _resolve_data_dir() -> Path:
    if StarTools is not None:
        try:
            d = StarTools.get_data_dir(PLUGIN_NAME)
            if d:
                return Path(d)
        except Exception:
            pass
    if get_astrbot_data_path is not None:
        try:
            return Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        except Exception:
            pass
    return Path(__file__).parent / "data"


@register(
    PLUGIN_NAME,
    "慵懒午睡 & nichinichisou",
    "PJSK 五合一娱乐插件（猜歌/猜卡面/猜曲绘/歌词猜曲/Wordle）",
    PLUGIN_VERSION,
)
class PjskGamesPlugin(Star):
    def __init__(self, context: Any, config: Any = None) -> None:
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.plugin_dir = Path(__file__).parent
        self.resources_dir = self.plugin_dir / "resources"
        self.data_dir = _resolve_data_dir()
        self.output_dir = self.data_dir / "output"
        self.prefs_path = self.data_dir / "session_servers.json"

        self.http = HttpClient(timeout=30, concurrency=6, retries=3)
        self.db = DatabaseService(self.data_dir / "pjsk_games.db")
        self.assets = AssetService(self.data_dir, self.config, self.http)
        self.audio = AudioService(self.output_dir, self.assets, self.config, self.http)
        self.lyrics = LyricsService(
            self.resources_dir / "lyrics",
            cache_dir=self.data_dir / "lyrics_cache",
            http=self.http,
            base_url=str(self.config.get("moesekai_lyrics_base_url", DEFAULT_MOESEKAI_LYRICS_BASE_URL) or DEFAULT_MOESEKAI_LYRICS_BASE_URL),
        )
        self.render = RenderService(self.resources_dir, self.output_dir)
        self.html_renderer = HtmlRenderer(self.plugin_dir / "templates")
        self.qq_buttons = NativeKeyboardSender()
        self.stats = StatsService(self.config, self.http)
        self.master = MasterDataService(
            self.data_dir,
            self.resources_dir,
            self.config,
            self.http,
            on_updated=self._on_master_updated,
        )

        # 不可变索引（在工作线程构建后整体替换）
        self._characters_by_id: dict[int, dict[str, Any]] = {}
        self._char_answer_to_id: dict[str, int] = {}
        self._char_single_char_aliases: set[str] = set()
        self._matchers: dict[str, SongMatcher] = {
            SERVER_JP: SongMatcher([]),
            SERVER_SC: SongMatcher([]),
        }

        # 会话状态（持久化状态机，支持热重载不断局）
        global _PJSK_PLUGIN_REF
        _PJSK_PLUGIN_REF = weakref.ref(self)
        self.runtime_store = RuntimeStateStore(self.data_dir / "runtime_state.json")
        self._locks = SessionLockRegistry()
        self._prefs_lock = asyncio.Lock()
        self._server_prefs: dict[str, str] = {}
        self._active_sessions: set[str] = set()
        self._active_rounds: dict[str, dict[str, Any]] = {}
        self._round_events: dict[str, list[tuple[float, Any]]] = {}
        self._runtime_restored = False
        self._auto_sessions: dict[str, str] = {}  # session_id -> game_type
        self._auto_stop_events: dict[str, asyncio.Event] = {}
        self._round_done_events: dict[str, tuple[asyncio.Event, dict[str, Any]]] = {}
        self._last_end_time: OrderedDict[str, float] = OrderedDict()
        self._recent_ids: dict[tuple[str, str], deque[int]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._watchdog_event: Optional[asyncio.Event] = None
        self._watchdog_task: Optional[asyncio.Task[Any]] = None
        self._initialized = False
        self._stopping = False
        self._init_lock = asyncio.Lock()

        # 中央 QQ 绑定插件发现入口
        self.binding_adapter = BindingAdapter(self)

        # 若构造期已在运行事件循环内，异步启动 initialize
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                self._track_task(asyncio.create_task(self.initialize()))
        except RuntimeError:
            pass

    # ---------- 生命周期 ----------

    def _track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def initialize(self) -> None:
        async with self._init_lock:
            if self._initialized and not self._stopping:
                return
            self._stopping = False
            await asyncio.to_thread(self.assets.ensure_dirs)
            await asyncio.to_thread(self.db.init_db)
            try:
                await asyncio.to_thread(
                    auto_migrate_if_empty,
                    self.data_dir.parent,
                    Path(self.db.db_path),
                    self.prefs_path,
                    self.data_dir / "migration_done.json",
                )
            except Exception as exc:
                logger.warning(f"[pjsk_games] 自动迁移旧数据失败（不影响正常启动，可手动运行 migrate_legacy.py）: {exc}")
            await asyncio.to_thread(self._load_characters_sync)
            await asyncio.to_thread(self._load_server_prefs_sync)
            await self.master.start()
            if cfg_bool(self.config, "moesekai_lyrics_enabled", True):
                self._track_task(asyncio.create_task(self.lyrics.refresh_index(force=False)))
            await asyncio.to_thread(self.assets.cleanup_caches_sync)
            clear_stale_waiters(("pjsk_song:", "pjsk_card:", "pjsk_jacket:", "pjsk_lyrics:", "pjsk_wordle:"))
            self._restore_runtime_state()
            self._watchdog_event = asyncio.Event()
            self._watchdog_task = self._track_task(asyncio.create_task(self._round_watchdog_loop()))
            self._track_task(asyncio.create_task(self._periodic_cleanup_loop()))
            self._initialized = True
            logger.info(
                f"[pjsk_games] 已初始化 v{PLUGIN_VERSION} | "
                f"JP={self.master.get_song_count(SERVER_JP)}曲/{self.master.get_card_count(SERVER_JP)}卡 | "
                f"SC={self.master.get_song_count(SERVER_SC)}曲/{self.master.get_card_count(SERVER_SC)}卡 | "
                f"歌词={len(self.lyrics.available_ids)}首"
            )

    async def terminate(self) -> None:
        self._stopping = True
        self._save_runtime_state()
        if self._watchdog_event is not None:
            self._watchdog_event.set()
        for ev in list(self._auto_stop_events.values()):
            ev.set()
        for done_ev, _box in list(self._round_done_events.values()):
            done_ev.set()
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)
        self._background_tasks.clear()
        self._watchdog_task = None
        await self.master.terminate()
        await self.audio.terminate()
        await self.http.close()
        self.render.clear_fonts()
        self.lyrics.clear_cache()
        self.db.close_all()
        self._active_sessions.clear()
        self._active_rounds.clear()
        self._round_events.clear()
        self._auto_sessions.clear()
        self._auto_stop_events.clear()
        self._round_done_events.clear()
        self._locks.clear()

    async def _periodic_cleanup_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.sleep(900)
                if self._stopping:
                    break
                await asyncio.to_thread(self.assets.cleanup_caches_sync)
                # 清理长期不活跃的冷却时间缓存（最多保留 1000 个）
                while len(self._last_end_time) > 1000:
                    self._last_end_time.popitem(last=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[pjsk_games] 定期清理异常: {exc}")

    # ---------- 数据加载与索引 ----------

    def _load_characters_sync(self) -> None:
        p = self.resources_dir / "characters.json"
        if not p.is_file():
            return
        raw = json.loads(p.read_text("utf-8-sig"))
        by_id: dict[int, dict[str, Any]] = {}
        ans_map: dict[str, int] = {}
        single_chars: set[str] = set()
        for c in raw if isinstance(raw, list) else ():
            if not isinstance(c, dict) or c.get("characterId") is None:
                continue
            cid = int(c["characterId"])
            by_id[cid] = c
            fields = [c.get("name"), c.get("fullName"), c.get("fullNameChinese")] + list(c.get("aliases") or [])
            for f in fields:
                nf = normalize_text(str(f or ""))
                if not nf:
                    continue
                ans_map[nf] = cid
                if len(nf) == 1:
                    single_chars.add(nf)
        self._characters_by_id = by_id
        self._char_answer_to_id = ans_map
        self._char_single_char_aliases = single_chars

    async def _on_master_updated(self) -> None:
        def _build_all() -> dict[str, SongMatcher]:
            return {
                SERVER_JP: SongMatcher(self.master.get_songs(SERVER_JP)),
                SERVER_SC: SongMatcher(self.master.get_songs(SERVER_SC)),
            }

        self._matchers = await asyncio.to_thread(_build_all)

    def _load_server_prefs_sync(self) -> None:
        if not self.prefs_path.is_file():
            self._server_prefs = {}
            return
        try:
            obj = json.loads(self.prefs_path.read_text("utf-8-sig"))
            if isinstance(obj, dict):
                self._server_prefs = {
                    str(k): str(v) for k, v in obj.items() if str(v) in (SERVER_JP, SERVER_SC)
                }
            else:
                self._server_prefs = {}
        except Exception:
            self._server_prefs = {}

    def _default_server(self) -> str:
        val = str(self.config.get("default_server", SERVER_JP) or SERVER_JP).strip().lower()
        return SERVER_SC if val == SERVER_SC else SERVER_JP

    def _server_for_session(self, session_id: str) -> str:
        srv = self._server_prefs.get(session_id, self._default_server())
        return srv if srv in (SERVER_JP, SERVER_SC) else SERVER_JP

    async def _save_server_prefs(self, session_id: str, server: str) -> None:
        async with self._prefs_lock:
            self._server_prefs[session_id] = server
            if len(self._server_prefs) > 2000:
                oldest = next(iter(self._server_prefs))
                self._server_prefs.pop(oldest, None)
            snapshot = json.dumps(dict(self._server_prefs), ensure_ascii=False, indent=2)
            await asyncio.to_thread(atomic_write_text, self.prefs_path, snapshot)

    def _get_pool_songs(self, session_id: str) -> tuple[list[dict[str, Any]], str, bool]:
        """返回 (歌曲列表, 实际服务器, 是否发生回退)。"""
        req = self._server_for_session(session_id)
        songs = self.master.get_songs(req)
        if songs:
            return songs, req, False
        if req == SERVER_SC:
            jp = self.master.get_songs(SERVER_JP)
            if jp:
                return jp, SERVER_JP, True
        return [], req, False

    def _get_pool_cards(self, session_id: str) -> tuple[list[dict[str, Any]], str, bool]:
        req = self._server_for_session(session_id)
        known_chars = set(self._characters_by_id.keys())
        raw = [c for c in self.master.get_cards(req) if not known_chars or int(c.get("characterId") or 0) in known_chars]
        if raw:
            return raw, req, False
        if req == SERVER_SC:
            jp = [c for c in self.master.get_cards(SERVER_JP) if not known_chars or int(c.get("characterId") or 0) in known_chars]
            if jp:
                return jp, SERVER_JP, True
        return [], req, False

    def _pick_avoiding_recent(self, session_id: str, game: str, pool: list[dict[str, Any]]) -> dict[str, Any]:
        key = (session_id, game)
        dq = self._recent_ids.get(key)
        if dq is None:
            dq = deque(maxlen=_RECENT_HISTORY_SIZE)
            self._recent_ids[key] = dq
        recent_set = set(dq)
        filtered = [x for x in pool if int(x["id"]) not in recent_set]
        chosen = random.choice(filtered if filtered else pool)
        dq.append(int(chosen["id"]))
        return chosen

    # ---------- 身份与前置检查 ----------

    async def _resolve_identity(self, event: Any) -> tuple[str, str, str, bool]:
        """返回 (effective_user_id, effective_platform, raw_platform, is_bound_or_replaced)。"""
        raw_plat = get_event_platform_name(event)
        sender_id = str(event.get_sender_id() or "").strip()
        openid = get_event_openid(event)
        if openid and openid.casefold() != sender_id.casefold():
            # central bind plugin 已完成 per_user_replace，sender 已是绑定 QQ
            return sender_id, DEFAULT_PLATFORM_NAME, raw_plat, True
        if raw_plat == OFFICIAL_PLATFORM_NAME:
            uid, plat = await asyncio.to_thread(self.db.resolve_user_id, raw_plat, sender_id)
            return uid, plat, raw_plat, (plat == DEFAULT_PLATFORM_NAME and uid != sender_id)
        return sender_id, raw_plat, raw_plat, False

    def _display_sender_name(self, event: Any) -> str:
        try:
            getter = getattr(event, "get_sender_name", None)
            name = getter() if callable(getter) else ""
            if name and str(name).strip():
                return sanitize_single_line(name, max_len=32)
        except Exception:
            pass
        return sanitize_single_line(str(event.get_sender_id() or "玩家"), max_len=32)

    async def _guard_common(self, event: Any, *, need_whitelist: bool = True) -> tuple[bool, str, str, str, str]:
        """返回 (ok, reject_msg, session_id, user_id, platform)。"""
        if not self._initialized:
            await self.initialize()
        if need_whitelist and not is_group_allowed(event, self.config):
            msg = str(self.config.get("whitelist_reject_message", "") or "").strip()
            return False, msg, "", "", ""
        uid, plat, _, _ = await self._resolve_identity(event)
        if is_user_blacklisted(event, self.config, resolved_user_id=uid):
            return False, "你已被加入黑名单，无法使用此功能。", "", "", ""
        return True, "", get_normalized_session_id(event), uid, plat

    def _check_cooldown(self, session_id: str, *, skip: bool = False) -> tuple[bool, int]:
        if skip or cfg_bool(self.config, "debug_mode", False):
            return True, 0
        cd = cfg_int(self.config, "game_cooldown_seconds", 0, min_val=0)
        if cd <= 0:
            return True, 0
        last = self._last_end_time.get(session_id)
        if last is None:
            return True, 0
        rem = cd - (time.time() - last)
        if rem > 0:
            return False, max(1, int(rem + 0.99))
        return True, 0

    def _record_cooldown(self, session_id: str) -> None:
        self._last_end_time[session_id] = time.time()
        self._last_end_time.move_to_end(session_id)

    def _make_footer(self, event: Any, game: str, server: str) -> str:
        if is_official_event(event):
            return build_official_footer(self.config, game, server, get_official_self_id(event))
        return build_plain_footer(game, server)

    async def _send_round_intro(
        self,
        event: Any,
        game: str,
        server: str,
        text: str,
        *,
        auto_mode: bool = False,
        media_comp: Any = None,
        options_count: int = 0,
        require_media: bool = False,
    ) -> bool:
        """发送开局提示（QQ 官机优先发送原生指令按钮 keyboard，自动回退 markdown/纯文本）。"""
        official = is_official_event(event)
        if official:
            sid = get_official_self_id(event)
            btns = [build_connect_link("退出本局", self.config, show="退出本局", self_id=sid)]
            if auto_mode:
                btns.append(build_connect_link("退出自动模式", self.config, show="退出自动", self_id=sid))
            md = f"{text}\n" + "  ".join(btns)
            use_native = (
                cfg_bool(self.config, "native_buttons_enabled", True)
                and can_use_native_keyboard(event)
            )
            if media_comp is not None:
                if use_native and not auto_mode and can_send_passive(event, reserve=1):
                    img_ok = await send_result_safe(event, event.chain_result([media_comp]))
                    if img_ok:
                        kb_ok = await self.qq_buttons.send_text(
                            self.context,
                            event,
                            text,
                            round_intro_buttons(options_count=options_count, auto_mode=auto_mode, game=game),
                        )
                        if kb_ok:
                            return True
                        return await send_markdown_with_fallback(event, md, plain_fallback=text)
                # 兜底或自动模式：合为一条消息以节省被动回复额度
                ok = await send_result_safe(event, event.chain_result([Comp.Plain(text + "\n"), media_comp]))
                if ok:
                    return True
                if require_media:
                    return False
            if use_native:
                kb_ok = await self.qq_buttons.send_text(
                    self.context,
                    event,
                    text,
                    round_intro_buttons(options_count=options_count, auto_mode=auto_mode, game=game),
                )
                if kb_ok:
                    return True
            return await send_markdown_with_fallback(event, md, plain_fallback=text, force_plain=auto_mode)

        if media_comp is not None:
            return await send_result_safe(event, event.chain_result([Comp.Plain(text + "\n"), media_comp]))
        return await send_result_safe(event, event.plain_result(text))

    @staticmethod
    def _is_existing_media(path: Optional[Path | str]) -> bool:
        if not path:
            return False
        s = str(path)
        return s.startswith(("http://", "https://")) or Path(s).is_file()

    async def _try_t2i(
        self,
        template_name: str,
        data: dict[str, Any],
        *,
        viewport_width: int = 860,
        umo: Optional[str] = None,
    ) -> Optional[str]:
        if not cfg_bool(self.config, "t2i_render_enabled", True):
            return None
        render_fn = getattr(self, "html_render", None)
        if not callable(render_fn):
            return None
        timeout = float(self.config.get("t2i_timeout_seconds", 25.0) or 25.0)
        return await self.html_renderer.render_image(
            render_fn,
            template_name,
            data,
            viewport_width=viewport_width,
            umo=umo,
            timeout=timeout,
        )

    async def _send_round_settlement(
        self,
        event: Any,
        game: str,
        server: str,
        result_text: str,
        *,
        auto_mode: bool = False,
        answer_image_path: Optional[Path | str] = None,
    ) -> bool:
        official = is_official_event(event)
        has_img = self._is_existing_media(answer_image_path)
        if auto_mode:
            msg = f"{result_text}\n马上开下一局，发「退出自动模式」可以停"
            if has_img and Comp is not None and (not official or can_send_passive(event, reserve=0)):
                return await send_result_safe(event, event.chain_result([Comp.Plain(msg + "\n"), Comp.Image(file=str(answer_image_path))]))
            return await send_result_safe(event, event.plain_result(msg))

        if official:
            cd = cfg_int(self.config, "game_cooldown_seconds", 0, min_val=0)
            settlement_text = (
                f"{result_text}\n冷却 {cd} 秒后可再来一局"
                if cd > 0
                else result_text
            )
            ok = False
            if cfg_bool(self.config, "native_buttons_enabled", True) and can_use_native_keyboard(event):
                ok = await self.qq_buttons.send_text(
                    self.context,
                    event,
                    settlement_text,
                    round_settlement_buttons(self.config, game, server),
                )
            if not ok:
                footer = self._make_footer(event, game, server)
                md = f"{settlement_text}\n{footer}"
                pf = build_plain_footer(game, server)
                plain = f"{settlement_text}\n{pf}" if pf else settlement_text
                ok = await send_markdown_with_fallback(event, md, plain_fallback=plain)
            if has_img and can_send_passive(event, reserve=0):
                await send_result_safe(event, event.image_result(str(answer_image_path)))
            return ok

        pf = build_plain_footer(game, server)
        full = f"{result_text}\n{pf}" if pf else result_text
        if has_img and Comp is not None:
            return await send_result_safe(
                event,
                event.chain_result([Comp.Plain(full + "\n"), Comp.Image(file=str(answer_image_path))]),
            )
        return await send_result_safe(event, event.plain_result(full))

    def _cleanup_files(self, *paths: Optional[Path | str]) -> None:
        try:
            out_root = self.output_dir.resolve()
        except OSError:
            out_root = self.output_dir
        for p in paths:
            if p is None:
                continue
            s = str(p)
            if s.startswith(("http://", "https://")):
                continue
            try:
                fp = Path(s)
                if fp.resolve().is_relative_to(out_root):
                    fp.unlink(missing_ok=True)
            except (OSError, ValueError):
                pass

    # ---------- 通用多局自动模式状态机 ----------

    async def _run_auto_loop(self, event: Any, game: str, mode_arg: str = "") -> None:
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                await send_result_safe(event, event.plain_result(msg))
            return
        if cfg_bool(self.config, "debug_mode", False):
            await send_result_safe(event, event.plain_result("调试模式下不能开自动模式"))
            return
        if sid in self._auto_sessions:
            await send_result_safe(event, event.plain_result(f"正在自动{GAME_LABELS.get(self._auto_sessions[sid], '')}中，发「退出自动模式」可以停"))
            return
        if sid in self._active_sessions:
            await send_result_safe(event, event.plain_result("当前已有对局在进行，请先结束"))
            return

        stop_ev = asyncio.Event()
        self._auto_sessions[sid] = game
        self._auto_stop_events[sid] = stop_ev
        consecutive_empty = 0
        cur_event = event
        try:
            while not self._stopping and not stop_ev.is_set():
                done_ev = asyncio.Event()
                result_box: dict[str, Any] = {}
                self._round_done_events[sid] = (done_ev, result_box)
                if game == "song":
                    outcome = await self._play_song_round(cur_event, sid, uid, plat, mode_arg=mode_arg, auto_mode=True)
                elif game == "card":
                    outcome = await self._play_card_round(cur_event, sid, uid, plat, auto_mode=True)
                elif game == "jacket":
                    outcome = await self._play_jacket_round(cur_event, sid, uid, plat, auto_mode=True)
                elif game == "lyrics":
                    outcome = await self._play_lyrics_round(cur_event, sid, uid, plat, auto_mode=True)
                elif game == "wordle":
                    outcome = await self._play_wordle_round(cur_event, sid, uid, plat, auto_mode=True)
                else:
                    self._round_done_events.pop(sid, None)
                    break

                if outcome.get("async_round"):
                    if self._stopping:
                        self._round_done_events.pop(sid, None)
                        break
                    await done_ev.wait()
                    self._round_done_events.pop(sid, None)
                    if self._stopping:
                        break
                    outcome = result_box or {"ok": True, "no_answer": False}
                    next_ev = outcome.get("last_event")
                    if next_ev is not None:
                        cur_event = next_ev
                else:
                    self._round_done_events.pop(sid, None)

                if not outcome.get("ok"):
                    reason = outcome.get("reason", "")
                    if reason:
                        await send_result_safe(cur_event, cur_event.plain_result(f"自动{GAME_LABELS[game]}已停止：{reason}"))
                    break
                if outcome.get("no_answer"):
                    consecutive_empty += 1
                else:
                    consecutive_empty = 0
                if consecutive_empty >= 3:
                    await send_result_safe(cur_event, cur_event.plain_result(f"连续 3 局没人作答，已退出自动{GAME_LABELS[game]}"))
                    break
                if stop_ev.is_set():
                    break
                # 局间等待：支持提前发送「退出自动模式」
                gap = max(0, cfg_int(self.config, "wordle_auto_next_delay_seconds", 0) if game == "wordle" else 3)
                if gap > 0:
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=float(gap))
                        break
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._round_done_events.pop(sid, None)
            self._auto_sessions.pop(sid, None)
            self._auto_stop_events.pop(sid, None)

    # ---------- 1. 猜歌 ----------

    async def _play_song_round(
        self,
        event: Any,
        sid: str,
        starter_uid: str,
        starter_plat: str,
        *,
        mode_arg: str = "",
        auto_mode: bool = False,
    ) -> dict[str, Any]:
        lock = self._locks.acquire_ref(sid)
        reserved = False
        per_game = cfg_bool(self.config, "daily_limit_per_game", True)
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        clip_path: Optional[Path] = None
        options_path: Optional[Path] = None
        answer_path: Optional[Path] = None
        acquired_session = False
        round_ok = False
        try:
            async with lock:
                if sid in self._active_sessions:
                    return {"ok": False, "reason": "当前有正在进行的游戏"}
                ok_cd, rem = self._check_cooldown(sid, skip=auto_mode)
                if not ok_cd:
                    await send_result_safe(event, event.plain_result(f"冷却中，请 {rem} 秒后再试"))
                    return {"ok": False, "reason": "冷却中"}
                ok_lim, cur_cnt = await asyncio.to_thread(
                    self.db.reserve_daily_play, starter_uid, starter_plat, "song", daily_limit, per_game=per_game
                )
                if not ok_lim:
                    await send_result_safe(event, event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）"))
                    return {"ok": False, "reason": "今日次数已达上限"}
                reserved = True
                self._active_sessions.add(sid)
                acquired_session = True

            pool, srv, fell_back = self._get_pool_songs(sid)
            if len(pool) < 12:
                return {"ok": False, "reason": "题库歌曲不足 12 首，请稍后重试"}
            target = self._pick_avoiding_recent(sid, "song", pool)
            distractors = random.sample([s for s in pool if int(s["id"]) != int(target["id"])], 11)
            options = [target] + distractors
            random.shuffle(options)
            ans_idx = next(i for i, o in enumerate(options) if int(o["id"]) == int(target["id"])) + 1

            speed, reverse, score_val, mode_label = self.audio.choose_mode(mode_arg)
            clip_dur = cfg_int(self.config, "clip_duration_seconds", 10, min_val=3, max_val=30)

            clip_task = asyncio.create_task(
                self.audio.prepare_clip(srv, target, speed=speed, reverse=reverse, clip_duration_sec=float(clip_dur))
            )
            jk_results = await asyncio.gather(
                *[self.assets.fetch_jacket(srv, str(o.get("jacket") or o["assetbundleName"])) for o in options],
                return_exceptions=True,
            )
            jackets = [r[0] if isinstance(r, tuple) else None for r in jk_results]
            try:
                opt_data = await asyncio.to_thread(
                    self.html_renderer.build_options_data,
                    options,
                    jackets,
                    title="猜歌选项",
                    subtitle=f"{SERVER_LABELS[srv]}题库 · 根据音频片段选择曲目",
                    tag="猜歌",
                    mode_label=mode_label if mode_label != "普通" else "",
                    colophon="PJSK 娱乐 · 猜歌",
                )
                options_path = await self._try_t2i(
                    "options_card.html", opt_data, viewport_width=860, umo=sid
                )
                if not options_path:
                    options_path = await asyncio.to_thread(self.render.render_song_options_sync, options, jackets)
                clip_path = await asyncio.wait_for(clip_task, timeout=60.0)
            except Exception:
                if not clip_task.done():
                    clip_task.cancel()
                    try:
                        await clip_task
                    except (asyncio.CancelledError, Exception):
                        pass
                raise
            finally:
                for jk in jackets:
                    if jk is not None:
                        jk.close()

            if clip_path is None:
                return {"ok": False, "reason": "音频片段生成失败，请稍后重试"}

            # 发送音频与选项图（选项图渲染失败时自动降级为纯文本编号清单）
            fb_tip = "暂用日服" if fell_back else ""
            srv_desc = f"{SERVER_LABELS[srv]}，{fb_tip}" if fb_tip else SERVER_LABELS[srv]
            timeout = cfg_int(self.config, "answer_timeout", 30, min_val=5, max_val=300)
            per_user_max = cfg_int(self.config, "max_guesses_per_user", 2, min_val=1, max_val=10)
            intro = f"猜歌（{srv_desc}，{mode_label}，{score_val} 分），{timeout} 秒，每人 {per_user_max} 次"
            if not options_path:
                opt_lines = [f"{i}. {o.get('cn') or o.get('title')}" for i, o in enumerate(options, 1)]
                intro += "\n\n" + "\n".join(opt_lines)
            if is_official_event(event) and not can_send_passive(event, reserve=1):
                return {"ok": False, "reason": "官机被动回复额度不足，请重新发指令开局"}
            audio_sent = await send_result_safe(event, event.chain_result([Comp.Record(file=str(clip_path))]))
            if not audio_sent:
                return {"ok": False, "reason": "音频消息发送失败"}
            sent = await self._send_round_intro(
                event, "song", srv, intro,
                auto_mode=auto_mode,
                media_comp=Comp.Image(file=str(options_path)) if options_path else None,
                options_count=len(options),
            )
            if not sent:
                return {"ok": False, "reason": "开局消息发送失败"}
            if self._stopping:
                return {"ok": False, "reason": ""}

            if cfg_bool(self.config, "debug_mode", False):
                t_name = str(target.get("cn") or target.get("title"))
                await self._send_round_settlement(event, "song", srv, f"【调试】答案：{ans_idx}. {t_name}", auto_mode=auto_mode)
                return {"ok": True, "no_answer": False}

            now = time.time()
            state: dict[str, Any] = {
                "game": "song",
                "session_id": sid,
                "umo": str(getattr(event, "unified_msg_origin", "") or sid),
                "group_id": get_group_id(event),
                "server": srv,
                "is_official": is_official_event(event),
                "auto_mode": auto_mode,
                "is_test": False,
                "reserved": reserved,
                "per_game": per_game,
                "starter_uid": starter_uid,
                "starter_plat": starter_plat,
                "score_val": score_val,
                "mode_label": mode_label,
                "target": target,
                "options": [
                    {
                        "id": o.get("id"),
                        "title": o.get("title", ""),
                        "cn": o.get("cn", ""),
                        "aliases": list(o.get("aliases") or ()),
                    }
                    for o in options
                ],
                "ans_idx": ans_idx,
                "per_user_max": per_user_max,
                "max_total": cfg_int(self.config, "max_guess_attempts", 10),
                "bonus_sec": cfg_int(self.config, "bonus_time_after_first_answer", 5, min_val=0, max_val=60),
                "end_after_bonus": cfg_bool(self.config, "end_game_after_bonus_time", True),
                "deadline_ts": now + timeout,
                "first_win_ts": None,
                "bonus_deadline_ts": 0.0,
                "winners": [],
                "winner_keys": [],
                "user_attempts": {},
                "user_tried_opts": {},
                "user_wrong_recorded": [],
                "user_names": {},
                "total_wrong": 0,
            }
            self._register_round(sid, state, event=event)
            round_ok = True
            return {"ok": True, "async_round": True}
        finally:
            self._cleanup_files(clip_path, options_path, answer_path)
            if acquired_session and sid not in self._active_rounds:
                if reserved and not round_ok and not self._stopping:
                    await asyncio.to_thread(self.db.release_daily_play, starter_uid, starter_plat, "song", per_game=per_game)
                if round_ok and not self._stopping:
                    self._record_cooldown(sid)
                    self._save_runtime_state()
                self._active_sessions.discard(sid)
            self._locks.release_ref(sid, lock)

    # ---------- 2. 猜卡面 ----------

    async def _play_card_round(
        self,
        event: Any,
        sid: str,
        starter_uid: str,
        starter_plat: str,
        *,
        auto_mode: bool = False,
        test_effect: str = "",
        is_test: bool = False,
    ) -> dict[str, Any]:
        lock = self._locks.acquire_ref(sid)
        reserved = False
        per_game = cfg_bool(self.config, "daily_limit_per_game", True)
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        q_path: Optional[Path] = None
        ans_path: Optional[Path] = None
        acquired_session = False
        round_ok = False
        try:
            async with lock:
                if sid in self._active_sessions:
                    return {"ok": False, "reason": "当前有正在进行的游戏"}
                if not is_test:
                    ok_cd, rem = self._check_cooldown(sid, skip=auto_mode)
                    if not ok_cd:
                        await send_result_safe(event, event.plain_result(f"冷却中，请 {rem} 秒后再试"))
                        return {"ok": False, "reason": "冷却中"}
                    ok_lim, _ = await asyncio.to_thread(
                        self.db.reserve_daily_play, starter_uid, starter_plat, "card", daily_limit, per_game=per_game
                    )
                    if not ok_lim:
                        await send_result_safe(event, event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）"))
                        return {"ok": False, "reason": "今日次数已达上限"}
                    reserved = True
                self._active_sessions.add(sid)
                acquired_session = True

            pool, srv, fell_back = self._get_pool_cards(sid)
            if not pool:
                return {"ok": False, "reason": "卡面题库未就绪"}

            effect_name, score_val, params = choose_effect(self.config, "card", force_effect=test_effect)
            chosen_card: Optional[dict[str, Any]] = None
            trained = False
            card_img = None
            tried: set[int] = set()
            for _ in range(5):
                cands = [c for c in pool if int(c["id"]) not in tried]
                if not cands:
                    break
                cand = self._pick_avoiding_recent(sid, "card", cands)
                tried.add(int(cand["id"]))
                tr = random.choice([True, False]) if cand.get("rarity") in ("rarity_3", "rarity_4") else False
                img, _ = await self.assets.fetch_card(srv, str(cand["assetbundleName"]), trained=tr)
                if img is not None:
                    chosen_card = cand
                    trained = tr
                    card_img = img
                    break
            if chosen_card is None or card_img is None:
                return {"ok": False, "reason": "卡面图片加载失败，请稍后重试"}

            try:
                eff_img = await asyncio.to_thread(apply_effect_sync, card_img, effect_name, params)
                try:
                    q_path = await asyncio.to_thread(self.render.save_round_image_sync, eff_img, "card_q")
                finally:
                    eff_img.close()
                ans_path = await asyncio.to_thread(self.render.save_round_image_sync, card_img, "card_ans")
            finally:
                card_img.close()

            target_cid = int(chosen_card["characterId"])
            char_info = self._characters_by_id.get(target_cid, {})
            char_name = str(char_info.get("fullNameChinese") or char_info.get("fullName") or f"角色{target_cid}")
            eff_label = self._clean_effect_label(EFFECT_LABELS.get(effect_name, effect_name))
            fb_tip = "暂用日服" if fell_back else ""
            srv_desc = f"{SERVER_LABELS[srv]}，{fb_tip}" if fb_tip else SERVER_LABELS[srv]
            hint_parts = []
            if random.random() < 0.5:
                hint_parts.append("花后" if trained else "花前")
            if random.random() < 0.5:
                hint_parts.append("四星" if chosen_card.get("rarity") == "rarity_4" else "三星")
            hint_str = "，" + " / ".join(hint_parts) if hint_parts else ""
            timeout = cfg_int(self.config, "answer_timeout", 30, min_val=5, max_val=300)
            intro = f"猜卡面{'测试' if is_test else ''}（{srv_desc}，{eff_label}，{score_val} 分），{timeout} 秒{hint_str}"
            sent = await self._send_round_intro(
                event, "card", srv, intro,
                auto_mode=auto_mode,
                media_comp=Comp.Image(file=str(q_path)),
                require_media=True,
            )
            if not sent:
                return {"ok": False, "reason": "开局消息发送失败"}
            if self._stopping:
                return {"ok": False, "reason": ""}

            if cfg_bool(self.config, "debug_mode", False):
                await self._send_round_settlement(event, "card", srv, f"【调试】答案：{char_name}", auto_mode=auto_mode, answer_image_path=ans_path)
                return {"ok": True, "no_answer": False}

            now = time.time()
            state: dict[str, Any] = {
                "game": "card",
                "session_id": sid,
                "umo": str(getattr(event, "unified_msg_origin", "") or sid),
                "group_id": get_group_id(event),
                "server": srv,
                "is_official": is_official_event(event),
                "auto_mode": auto_mode,
                "is_test": is_test,
                "reserved": reserved,
                "per_game": per_game,
                "starter_uid": starter_uid,
                "starter_plat": starter_plat,
                "score_val": score_val,
                "target_cid": target_cid,
                "char_name": char_name,
                "chosen_card": chosen_card,
                "trained": trained,
                "per_user_max": max(3, cfg_int(self.config, "max_guesses_per_user", 2, min_val=1, max_val=10)),
                "max_total": cfg_int(self.config, "max_guess_attempts", 10),
                "bonus_sec": cfg_int(self.config, "bonus_time_after_first_answer", 5, min_val=0, max_val=60),
                "end_after_bonus": cfg_bool(self.config, "end_game_after_bonus_time", True),
                "deadline_ts": now + timeout,
                "first_win_ts": None,
                "bonus_deadline_ts": 0.0,
                "winners": [],
                "winner_keys": [],
                "user_guess_counts": {},
                "user_tried_chars": {},
                "user_wrong_burned": [],
                "user_names": {},
                "total_attempts": 0,
            }
            self._register_round(sid, state, event=event)
            round_ok = True
            return {"ok": True, "async_round": True}
        finally:
            self._cleanup_files(q_path, ans_path)
            if acquired_session and sid not in self._active_rounds:
                if reserved and not round_ok and not self._stopping:
                    await asyncio.to_thread(self.db.release_daily_play, starter_uid, starter_plat, "card", per_game=per_game)
                if round_ok and not is_test and not self._stopping:
                    self._record_cooldown(sid)
                    self._save_runtime_state()
                self._active_sessions.discard(sid)
            self._locks.release_ref(sid, lock)

    # ---------- 3. 猜曲绘 ----------

    async def _play_jacket_round(
        self,
        event: Any,
        sid: str,
        starter_uid: str,
        starter_plat: str,
        *,
        auto_mode: bool = False,
    ) -> dict[str, Any]:
        lock = self._locks.acquire_ref(sid)
        reserved = False
        per_game = cfg_bool(self.config, "daily_limit_per_game", True)
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        q_path: Optional[Path] = None
        ans_path: Optional[Path] = None
        acquired_session = False
        round_ok = False
        try:
            async with lock:
                if sid in self._active_sessions:
                    return {"ok": False, "reason": "当前有正在进行的游戏"}
                ok_cd, rem = self._check_cooldown(sid, skip=auto_mode)
                if not ok_cd:
                    await send_result_safe(event, event.plain_result(f"冷却中，请 {rem} 秒后再试"))
                    return {"ok": False, "reason": "冷却中"}
                ok_lim, _ = await asyncio.to_thread(
                    self.db.reserve_daily_play, starter_uid, starter_plat, "jacket", daily_limit, per_game=per_game
                )
                if not ok_lim:
                    await send_result_safe(event, event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）"))
                    return {"ok": False, "reason": "今日次数已达上限"}
                reserved = True
                self._active_sessions.add(sid)
                acquired_session = True

            pool, srv, fell_back = self._get_pool_songs(sid)
            if not pool:
                return {"ok": False, "reason": "曲绘题库未就绪"}

            effect_name, score_val, params = choose_effect(self.config, "jacket")
            chosen_song: Optional[dict[str, Any]] = None
            jk_img = None
            tried: set[int] = set()
            for _ in range(5):
                cands = [s for s in pool if int(s["id"]) not in tried]
                if not cands:
                    break
                cand = self._pick_avoiding_recent(sid, "jacket", cands)
                tried.add(int(cand["id"]))
                img, _ = await self.assets.fetch_jacket(srv, str(cand.get("jacket") or cand["assetbundleName"]))
                if img is not None:
                    chosen_song = cand
                    jk_img = img
                    break
            if chosen_song is None or jk_img is None:
                return {"ok": False, "reason": "曲绘加载失败，请稍后重试"}

            try:
                eff_img = await asyncio.to_thread(apply_effect_sync, jk_img, effect_name, params)
                try:
                    q_path = await asyncio.to_thread(self.render.save_round_image_sync, eff_img, "jk_q")
                finally:
                    eff_img.close()
                ans_path = await asyncio.to_thread(self.render.save_round_image_sync, jk_img, "jk_ans")
            finally:
                jk_img.close()

            eff_label = self._clean_effect_label(EFFECT_LABELS.get(effect_name, effect_name))
            fb_tip = "暂用日服" if fell_back else ""
            srv_desc = f"{SERVER_LABELS[srv]}，{fb_tip}" if fb_tip else SERVER_LABELS[srv]
            timeout = cfg_int(self.config, "answer_timeout", 30, min_val=5, max_val=300)
            intro = f"猜曲绘（{srv_desc}，{eff_label}，{score_val} 分），{timeout} 秒"
            sent = await self._send_round_intro(
                event, "jacket", srv, intro,
                auto_mode=auto_mode,
                media_comp=Comp.Image(file=str(q_path)),
                require_media=True,
            )
            if not sent:
                return {"ok": False, "reason": "开局消息发送失败"}
            if self._stopping:
                return {"ok": False, "reason": ""}

            match_mode = str(self.config.get("jacket_matching_mode", "permissive") or "permissive").strip().lower()
            exact_ids = self._matchers.get(srv, SongMatcher([])).exact_ids
            t_cn = str(chosen_song.get("cn") or "").strip()
            t_orig = str(chosen_song.get("title") or "").strip()
            name_disp = f"{t_cn} ({t_orig})" if t_cn and t_cn != t_orig else t_orig

            if cfg_bool(self.config, "debug_mode", False):
                await self._send_round_settlement(event, "jacket", srv, f"【调试】答案：{name_disp}", auto_mode=auto_mode, answer_image_path=ans_path)
                return {"ok": True, "no_answer": False}

            now = time.time()
            state: dict[str, Any] = {
                "game": "jacket",
                "session_id": sid,
                "umo": str(getattr(event, "unified_msg_origin", "") or sid),
                "group_id": get_group_id(event),
                "server": srv,
                "is_official": is_official_event(event),
                "auto_mode": auto_mode,
                "is_test": False,
                "reserved": reserved,
                "per_game": per_game,
                "starter_uid": starter_uid,
                "starter_plat": starter_plat,
                "score_val": score_val,
                "target": chosen_song,
                "match_mode": match_mode,
                "max_total": cfg_int(self.config, "max_guess_attempts", 10),
                "bonus_sec": cfg_int(self.config, "bonus_time_after_first_answer", 5, min_val=0, max_val=60),
                "end_after_bonus": cfg_bool(self.config, "end_game_after_bonus_time", True),
                "deadline_ts": now + timeout,
                "first_win_ts": None,
                "bonus_deadline_ts": 0.0,
                "winners": [],
                "winner_keys": [],
                "user_wrong_burned": [],
                "user_names": {},
                "total_attempts": 0,
                "wrong_msgs": 0,
                "hint_sent": False,
            }
            self._register_round(sid, state, event=event)
            round_ok = True
            return {"ok": True, "async_round": True}
        finally:
            self._cleanup_files(q_path, ans_path)
            if acquired_session and sid not in self._active_rounds:
                if reserved and not round_ok and not self._stopping:
                    await asyncio.to_thread(self.db.release_daily_play, starter_uid, starter_plat, "jacket", per_game=per_game)
                if round_ok and not self._stopping:
                    self._record_cooldown(sid)
                    self._save_runtime_state()
                self._active_sessions.discard(sid)
            self._locks.release_ref(sid, lock)

    # ---------- 4. 歌词猜曲 ----------

    async def _play_lyrics_round(
        self,
        event: Any,
        sid: str,
        starter_uid: str,
        starter_plat: str,
        *,
        auto_mode: bool = False,
    ) -> dict[str, Any]:
        lock = self._locks.acquire_ref(sid)
        reserved = False
        per_game = cfg_bool(self.config, "daily_limit_per_game", True)
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        lyrics_img: Optional[Path] = None
        options_path: Optional[Path] = None
        answer_path: Optional[Path] = None
        created_tmp_paths: list[Path | str] = []
        acquired_session = False
        round_ok = False
        try:
            async with lock:
                if sid in self._active_sessions:
                    return {"ok": False, "reason": "当前有正在进行的游戏"}
                ok_cd, rem = self._check_cooldown(sid, skip=auto_mode)
                if not ok_cd:
                    await send_result_safe(event, event.plain_result(f"冷却中，请 {rem} 秒后再试"))
                    return {"ok": False, "reason": "冷却中"}
                ok_lim, _ = await asyncio.to_thread(
                    self.db.reserve_daily_play, starter_uid, starter_plat, "lyrics", daily_limit, per_game=per_game
                )
                if not ok_lim:
                    await send_result_safe(event, event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）"))
                    return {"ok": False, "reason": "今日次数已达上限"}
                reserved = True
                self._active_sessions.add(sid)
                acquired_session = True

            all_songs, srv, fell_back = self._get_pool_songs(sid)
            avail_ids = self.lyrics.available_ids
            pool = [s for s in all_songs if int(s["id"]) in avail_ids]
            if len(pool) < 10:
                return {"ok": False, "reason": "可用歌词曲目不足 10 首"}

            target: Optional[dict[str, Any]] = None
            snippet: list[tuple[str, str]] = []
            lyric_source = "moesekai"
            lyric_translator = ""
            use_moe = cfg_bool(self.config, "moesekai_lyrics_enabled", True)
            tried: set[int] = set()
            for _ in range(5):
                cands = [s for s in pool if int(s["id"]) not in tried]
                if not cands:
                    break
                cand = self._pick_avoiding_recent(sid, "lyrics", cands)
                tried.add(int(cand["id"]))
                pairs, src, cred = await self.lyrics.fetch_pairs_with_source(
                    int(cand["id"]),
                    song_title=str(cand.get("title") or ""),
                    song_cn=str(cand.get("cn") or ""),
                    use_moesekai=use_moe,
                )
                if len(pairs) >= 2:
                    snippet = select_snippet_pairs(
                        pairs,
                        count=min(4, len(pairs)),
                        song_title=str(cand.get("title") or ""),
                        song_cn=str(cand.get("cn") or ""),
                    )
                    target = cand
                    lyric_source = src
                    lyric_translator = cred
                    break
            if target is None or not snippet:
                return {"ok": False, "reason": "歌词加载失败，请稍后重试"}
            credit_text = (
                build_moesekai_attribution(lyric_translator)
                if lyric_source == "moesekai"
                else "歌词来源：本地备用歌词库"
            )

            distractor_pool = [s for s in all_songs if int(s["id"]) != int(target["id"])]
            options = [target] + random.sample(distractor_pool, min(9, len(distractor_pool)))
            random.shuffle(options)
            ans_idx = next(i for i, o in enumerate(options) if int(o["id"]) == int(target["id"])) + 1

            display_mode = str(self.config.get("lyrics_display_mode", "image") or "image").strip().lower()

            async def _build_options_img() -> Optional[Path | str]:
                jk_results = await asyncio.gather(
                    *[self.assets.fetch_jacket(srv, str(o.get("jacket") or o["assetbundleName"])) for o in options],
                    return_exceptions=True,
                )
                jackets = [r[0] if isinstance(r, tuple) else None for r in jk_results]
                try:
                    opt_data = await asyncio.to_thread(
                        self.html_renderer.build_options_data,
                        options,
                        jackets,
                        title="歌词猜曲选项",
                        subtitle=f"{SERVER_LABELS[srv]}题库 · 根据歌词片段选择曲目",
                        tag="歌词猜曲",
                        colophon="PJSK 娱乐 · 歌词猜曲",
                    )
                    out = await self._try_t2i(
                        "options_card.html", opt_data, viewport_width=860, umo=sid
                    )
                    if not out:
                        out = await asyncio.to_thread(self.render.render_song_options_sync, options, jackets)
                    if out:
                        created_tmp_paths.append(out)
                    return out
                finally:
                    for jk in jackets:
                        if jk is not None:
                            jk.close()

            async def _build_lyrics_card() -> Optional[Path | str]:
                if display_mode != "image":
                    return None
                out = await self._try_t2i(
                    "lyrics_card.html",
                    self.html_renderer.build_lyrics_data(
                        snippet,
                        credit_text=credit_text,
                        options_count=len(options),
                    ),
                    viewport_width=860,
                    umo=sid,
                )
                if not out:
                    out = await asyncio.to_thread(
                        self.render.render_lyrics_card_sync, snippet, credit_text=credit_text
                    )
                if out:
                    created_tmp_paths.append(out)
                return out

            options_path, lyrics_img = await asyncio.gather(
                _build_options_img(),
                _build_lyrics_card(),
            )

            fb_tip = "暂用日服" if fell_back else ""
            srv_desc = f"{SERVER_LABELS[srv]}，{fb_tip}" if fb_tip else SERVER_LABELS[srv]
            timeout = cfg_int(self.config, "answer_timeout", 30, min_val=5, max_val=300)
            per_user_max = cfg_int(self.config, "max_guesses_per_user", 2, min_val=1, max_val=10)
            intro = f"歌词猜曲（{srv_desc}），{timeout} 秒，每人 {per_user_max} 次"
            if display_mode == "text" or lyrics_img is None or (is_official_event(event) and not can_send_passive(event, reserve=1)):
                intro = f"{intro}\n\n{format_snippet_text(snippet, credit_text=credit_text)}"
            else:
                sent_lyrics = await send_result_safe(event, event.image_result(str(lyrics_img)))
                if not sent_lyrics:
                    intro = f"{intro}\n\n{format_snippet_text(snippet, credit_text=credit_text)}"
            if not options_path:
                opt_lines = [f"{i}. {o.get('cn') or o.get('title')}" for i, o in enumerate(options, 1)]
                intro += "\n\n" + "\n".join(opt_lines)
            sent = await self._send_round_intro(
                event, "lyrics", srv, intro,
                auto_mode=auto_mode,
                media_comp=Comp.Image(file=str(options_path)) if options_path else None,
                options_count=len(options),
            )
            if not sent:
                return {"ok": False, "reason": "开局消息发送失败"}
            if self._stopping:
                return {"ok": False, "reason": ""}

            t_cn = str(target.get("cn") or "").strip()
            t_orig = str(target.get("title") or "").strip()
            name_disp = f"{t_cn} ({t_orig})" if t_cn and t_cn != t_orig else t_orig
            if cfg_bool(self.config, "debug_mode", False):
                await self._send_round_settlement(event, "lyrics", srv, f"【调试】答案：{ans_idx}. {name_disp}", auto_mode=auto_mode)
                return {"ok": True, "no_answer": False}

            now = time.time()
            state: dict[str, Any] = {
                "game": "lyrics",
                "session_id": sid,
                "umo": str(getattr(event, "unified_msg_origin", "") or sid),
                "group_id": get_group_id(event),
                "server": srv,
                "is_official": is_official_event(event),
                "auto_mode": auto_mode,
                "is_test": False,
                "reserved": reserved,
                "per_game": per_game,
                "starter_uid": starter_uid,
                "starter_plat": starter_plat,
                "score_val": 1,
                "target": target,
                "options": [
                    {
                        "id": o.get("id"),
                        "title": o.get("title", ""),
                        "cn": o.get("cn", ""),
                        "aliases": list(o.get("aliases") or ()),
                    }
                    for o in options
                ],
                "ans_idx": ans_idx,
                "per_user_max": per_user_max,
                "max_total": cfg_int(self.config, "lyrics_max_attempts_total", 6),
                "bonus_sec": cfg_int(self.config, "bonus_time_after_first_answer", 5, min_val=0, max_val=60),
                "end_after_bonus": cfg_bool(self.config, "end_game_after_bonus_time", True),
                "deadline_ts": now + timeout,
                "first_win_ts": None,
                "bonus_deadline_ts": 0.0,
                "winners": [],
                "winner_keys": [],
                "user_attempts": {},
                "user_tried_opts": {},
                "user_wrong_recorded": [],
                "user_names": {},
                "total_wrong": 0,
            }
            self._register_round(sid, state, event=event)
            round_ok = True
            return {"ok": True, "async_round": True}
        finally:
            self._cleanup_files(lyrics_img, options_path, answer_path, *created_tmp_paths)
            if acquired_session and sid not in self._active_rounds:
                if reserved and not round_ok and not self._stopping:
                    await asyncio.to_thread(self.db.release_daily_play, starter_uid, starter_plat, "lyrics", per_game=per_game)
                if round_ok and not self._stopping:
                    self._record_cooldown(sid)
                    self._save_runtime_state()
                self._active_sessions.discard(sid)
            self._locks.release_ref(sid, lock)

    # ---------- 5. Wordle ----------

    async def _play_wordle_round(
        self,
        event: Any,
        sid: str,
        starter_uid: str,
        starter_plat: str,
        *,
        auto_mode: bool = False,
    ) -> dict[str, Any]:
        lock = self._locks.acquire_ref(sid)
        reserved = False
        per_game = cfg_bool(self.config, "daily_limit_per_game", True)
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        board_paths: list[Path] = []
        acquired_session = False
        round_ok = False
        try:
            async with lock:
                if sid in self._active_sessions:
                    return {"ok": False, "reason": "当前有正在进行的游戏"}
                ok_cd, rem = self._check_cooldown(sid, skip=auto_mode)
                if not ok_cd:
                    await send_result_safe(event, event.plain_result(f"冷却中，请 {rem} 秒后再试"))
                    return {"ok": False, "reason": "冷却中"}
                ok_lim, _ = await asyncio.to_thread(
                    self.db.reserve_daily_play, starter_uid, starter_plat, "wordle", daily_limit, per_game=per_game
                )
                if not ok_lim:
                    await send_result_safe(event, event.plain_result(f"今日次数已用完（上限 {daily_limit} 次）"))
                    return {"ok": False, "reason": "今日次数已达上限"}
                reserved = True
                self._active_sessions.add(sid)
                acquired_session = True

            pool, srv, fell_back = self._get_pool_songs(sid)
            if not pool:
                return {"ok": False, "reason": "Wordle 题库未就绪"}
            target = self._pick_avoiding_recent(sid, "wordle", pool)
            max_g = cfg_int(self.config, "wordle_max_guesses", 12, min_val=1, max_val=20)
            close_days = cfg_int(self.config, "wordle_close_days", 180, min_val=0)
            close_bpm = cfg_int(self.config, "wordle_close_bpm", 10, min_val=0)
            close_master = cfg_int(self.config, "wordle_close_master", 1, min_val=0)
            always_match = cfg_bool(self.config, "wordle_fuzzy_always_match", True)
            idle_timeout = cfg_int(self.config, "wordle_idle_timeout_seconds", 3000, min_val=30, max_val=3600)
            bonus_sec = cfg_int(self.config, "bonus_time_after_first_answer", 5, min_val=0, max_val=60)

            game = WordleGame(
                target=target,
                server=srv,
                max_guesses=max_g,
                close_days=close_days,
                close_bpm=close_bpm,
                close_master=close_master,
            )
            matcher = self._matchers.get(srv)
            if matcher is None or not matcher.songs:
                matcher = await asyncio.to_thread(SongMatcher, pool)
                self._matchers[srv] = matcher
            other_srv = SERVER_SC if srv == SERVER_JP else SERVER_JP
            other_matcher = self._matchers.get(other_srv)

            init_wd = self.html_renderer.build_wordle_data(
                [],
                max_guesses=max_g,
                server_label=SERVER_LABELS[srv],
            )
            init_bp = await self._try_t2i("wordle_card.html", init_wd, viewport_width=1010, umo=sid)
            if not init_bp:
                init_bp = await asyncio.to_thread(
                    self.render.render_wordle_board_sync,
                    [],
                    max_guesses=max_g,
                    server_label=SERVER_LABELS[srv],
                )
            if init_bp:
                board_paths.append(init_bp)

            fb_tip = "暂用日服" if fell_back else ""
            srv_desc = f"{SERVER_LABELS[srv]}，{fb_tip}" if fb_tip else SERVER_LABELS[srv]
            intro = f"Wordle（{srv_desc}），共 {max_g} 次机会"
            if not await self._send_round_intro(
                event,
                "wordle",
                srv,
                intro,
                auto_mode=auto_mode,
                media_comp=Comp.Image(file=str(init_bp)) if init_bp else None,
            ):
                return {"ok": False, "reason": "开局消息发送失败"}

            t_cn = str(target.get("cn") or "").strip()
            t_orig = str(target.get("title") or "").strip()
            name_disp = f"{t_cn} ({t_orig})" if t_cn and t_cn != t_orig else t_orig
            if cfg_bool(self.config, "debug_mode", False):
                await self._send_round_settlement(event, "wordle", srv, f"【调试】答案：{name_disp}", auto_mode=auto_mode)
                return {"ok": True, "no_answer": False}

            now = time.time()
            state: dict[str, Any] = {
                "game": "wordle",
                "session_id": sid,
                "umo": str(getattr(event, "unified_msg_origin", "") or sid),
                "group_id": get_group_id(event),
                "server": srv,
                "other_srv": other_srv,
                "is_official": is_official_event(event),
                "auto_mode": auto_mode,
                "is_test": False,
                "reserved": reserved,
                "per_game": per_game,
                "starter_uid": starter_uid,
                "starter_plat": starter_plat,
                "score_val": 0,
                "target": target,
                "max_g": max_g,
                "close_days": close_days,
                "close_bpm": close_bpm,
                "close_master": close_master,
                "always_match": always_match,
                "idle_timeout": idle_timeout,
                "bonus_sec": bonus_sec,
                "deadline_ts": now + idle_timeout,
                "first_win_ts": None,
                "bonus_deadline_ts": 0.0,
                "rows": [],
                "guessed_ids": [],
                "guess_count": 0,
                "won": False,
                "finished": False,
                "end_reason": "",
                "winners": [],
                "winner_keys": [],
                "participants": {},
            }
            if self._stopping:
                return {"ok": False, "reason": ""}
            self._register_round(sid, state, event=event)
            round_ok = True
            return {"ok": True, "async_round": True}
        finally:
            self._cleanup_files(*board_paths)
            if acquired_session and sid not in self._active_rounds:
                if reserved and not round_ok and not self._stopping:
                    await asyncio.to_thread(self.db.release_daily_play, starter_uid, starter_plat, "wordle", per_game=per_game)
                if round_ok and not self._stopping:
                    self._record_cooldown(sid)
                    self._save_runtime_state()
                self._active_sessions.discard(sid)
            self._locks.release_ref(sid, lock)

    # ---------- 通用等待器（选项题 / 角色题 / 曲绘文本题） ----------

    @staticmethod
    def _clean_effect_label(label: str) -> str:
        return label.replace("(", "·").replace(")", "").replace("（", "·").replace("）", "")

    @staticmethod
    def _format_song_meta(song: dict[str, Any], *, include_bpm: bool = True, include_date: bool = False) -> str:
        parts: list[str] = []
        cat = str(song.get("category") or "").strip()
        comp = str(song.get("composer") or "").strip()
        if cat and cat != "未知":
            parts.append(cat)
        if comp and comp != "未知":
            parts.append(comp)
        if include_bpm and int(song.get("bpm") or 0) > 0:
            parts.append(f"BPM {int(song['bpm'])}")
        if int(song.get("master") or 0) > 0:
            apd = "/APD" if song.get("append") else ""
            parts.append(f"MAS {int(song['master'])}{apd}")
        if include_date and song.get("publishedAt"):
            parts.append(str(song["publishedAt"])[:10])
        return " · ".join(parts)

    @staticmethod
    def _format_round_header(result_info: dict[str, Any], answer_line: str, *, score_val: int = 0) -> str:
        ans = answer_line.replace("正确答案：", "", 1)
        winners = result_info.get("winners") or []
        if winners:
            names = "、".join(w["name"] for w in winners)
            if score_val > 0:
                bonus = f"+{score_val} 分" if len(winners) == 1 else f"每人 +{score_val} 分"
                return f"{names}答对了（{bonus}）\n答案是 {ans}"
            return f"{names}答对了\n答案是 {ans}"
        if result_info.get("quit_round"):
            return f"本局已结束，答案是 {ans}"
        if result_info.get("timed_out"):
            return f"时间到了，答案是 {ans}"
        if result_info.get("max_wrong_reached"):
            return f"没人答对，答案是 {ans}"
        return f"答案是 {ans}"

    # ---------- 持久化状态机（热重载不断局） ----------

    def _save_runtime_state(self) -> None:
        try:
            recent_ser = {
                f"{sid}\t{game}": list(dq)
                for (sid, game), dq in self._recent_ids.items()
                if dq
            }
            payload: dict[str, Any] = {
                "last_end_time": {k: float(v) for k, v in self._last_end_time.items()},
                "recent_ids": recent_ser,
                "active_rounds": self._active_rounds,
            }
            self.runtime_store.save_sync(payload)
        except Exception as exc:
            logger.warning(f"[pjsk_games] 序列化运行时状态失败: {exc}")

    def _restore_runtime_state(self) -> None:
        if self._runtime_restored:
            return
        self._runtime_restored = True
        data = self.runtime_store.load()
        if not data:
            return
        now = time.time()
        saved_at = float(data.get("saved_at", 0) or 0)
        last_map = data.get("last_end_time") or {}
        if isinstance(last_map, dict):
            cd_keep = max(300, cfg_int(self.config, "game_cooldown_seconds", 0, min_val=0) * 2)
            for sid, ts in last_map.items():
                try:
                    t = float(ts)
                    if now - t <= cd_keep:
                        self._last_end_time[str(sid)] = t
                except (TypeError, ValueError):
                    pass
        recent = data.get("recent_ids") or {}
        if isinstance(recent, dict):
            for raw_k, vals in recent.items():
                if "\t" not in str(raw_k) or not isinstance(vals, list):
                    continue
                sid, game = str(raw_k).split("\t", 1)
                dq: deque[int] = deque(maxlen=_RECENT_HISTORY_SIZE)
                for v in vals[-_RECENT_HISTORY_SIZE:]:
                    try:
                        dq.append(int(v))
                    except (TypeError, ValueError):
                        pass
                if dq:
                    self._recent_ids[(sid, game)] = dq

        restored = 0
        rounds = data.get("active_rounds") or {}
        if isinstance(rounds, dict) and (now - saved_at) <= MAX_SNAPSHOT_AGE_SEC:
            for sid, r in rounds.items():
                if not isinstance(r, dict) or r.get("game") not in ("song", "card", "jacket", "lyrics", "wordle"):
                    continue
                sid_s = str(sid)
                if sid_s in self._active_rounds:
                    continue
                if r.get("auto_mode"):
                    r["reloaded_auto"] = True
                r["reloaded"] = True
                self._active_rounds[sid_s] = r
                self._active_sessions.add(sid_s)
                restored += 1
        if restored:
            logger.info(f"[pjsk_games] 已从快照恢复 {restored} 个进行中对局")
            self._wake_watchdog()

    def _wake_watchdog(self) -> None:
        if self._watchdog_event is not None:
            self._watchdog_event.set()

    def _remember_round_event(self, sid: str, event: Any) -> None:
        if event is None:
            return
        bucket = self._round_events.setdefault(sid, [])
        msg_obj = getattr(event, "message_obj", None)
        msg_id = str(getattr(msg_obj, "message_id", "") or "").strip() if msg_obj is not None else ""
        bucket[:] = [
            (ts, ev)
            for ts, ev in bucket
            if ev is not event
            and not (
                msg_id
                and str(getattr(getattr(ev, "message_obj", None), "message_id", "") or "").strip() == msg_id
            )
        ]
        bucket.append((time.time(), event))
        if len(bucket) > 6:
            del bucket[:-6]

    def _pick_settlement_event(self, sid: str) -> Any:
        bucket = self._round_events.get(sid)
        if not bucket:
            return None
        now = time.time()
        candidates = [
            ev
            for ts, ev in reversed(bucket)
            if not is_official_event(ev) or (now - ts) < 270.0
        ]
        if not candidates:
            return None
        for reserve in (2, 1, 0):
            for ev in candidates:
                if can_send_passive(ev, reserve=reserve):
                    return ev
        return None

    def _register_round(self, sid: str, state: dict[str, Any], *, event: Any = None) -> None:
        self._active_rounds[sid] = state
        self._active_sessions.add(sid)
        self._remember_round_event(sid, event)
        self._save_runtime_state()
        self._wake_watchdog()

    async def _round_watchdog_loop(self) -> None:
        while not self._stopping:
            try:
                if not self._active_rounds:
                    if self._watchdog_event is None:
                        await asyncio.sleep(0.5)
                        continue
                    self._watchdog_event.clear()
                    await self._watchdog_event.wait()
                    continue
                now = time.time()
                due: list[tuple[str, str]] = []
                for sid, r in list(self._active_rounds.items()):
                    if r.get("first_win_ts") is not None:
                        bd = float(r.get("bonus_deadline_ts") or 0)
                        if bd > 0 and now >= bd:
                            due.append((sid, "bonus"))
                        elif bd <= 0:
                            dd = float(r.get("deadline_ts") or 0)
                            if dd > 0 and now >= dd:
                                due.append((sid, "win"))
                    else:
                        dd = float(r.get("deadline_ts") or 0)
                        if dd > 0 and now >= dd:
                            due.append((sid, "timeout"))
                for sid, reason in due:
                    if self._stopping:
                        break
                    settle_ev = self._pick_settlement_event(sid)
                    await self._finalize_round(sid, event=settle_ev, reason=reason)
                await asyncio.sleep(0.4)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[pjsk_games] 对局看门狗异常: {exc}")
                await asyncio.sleep(1.0)

    def _restore_wordle_game(self, r: dict[str, Any]) -> WordleGame:
        rows = list(r.get("rows") or ())
        guessed_ids = {int(x) for x in (r.get("guessed_ids") or ())}
        game = WordleGame(
            target=r["target"],
            server=str(r.get("server") or SERVER_JP),
            max_guesses=int(r.get("max_g", 12) or 12),
            close_days=int(r.get("close_days", 180) or 0),
            close_bpm=int(r.get("close_bpm", 10) or 0),
            close_master=int(r.get("close_master", 1) or 0),
        )
        game.guesses = [{"id": gid} for gid in list(r.get("guessed_ids") or ())][:len(rows)]
        while len(game.guesses) < len(rows):
            game.guesses.append({"id": 0})
        game.rows = rows
        game.guessed_ids = guessed_ids
        game.won = bool(r.get("won", False))
        game.finished = bool(r.get("finished", False))
        game.end_reason = str(r.get("end_reason") or "")
        return game

    async def _send_proactive_settlement(
        self, r: dict[str, Any], text: str, answer_image_path: Optional[Path | str] = None
    ) -> None:
        if r.get("is_official"):
            tag = "重载后结算" if r.get("reloaded") else "结算跳过"
            logger.info(
                f"[pjsk_games] 官机对局 {r.get('session_id')} {tag}（无可用被动回复 msg_id，战绩已落库）"
            )
            return
        send_fn = getattr(self.context, "send_message", None)
        if not callable(send_fn) or MessageChain is None or Comp is None:
            return
        items: list[Any] = [Comp.Plain(text)]
        if self._is_existing_media(answer_image_path):
            items.append(Comp.Image(file=str(answer_image_path)))
        try:
            await send_fn(r["umo"], MessageChain(chain=items))
        except Exception as exc:
            logger.warning(f"[pjsk_games] 主动发送结算失败: {exc}")

    async def _finalize_round(
        self,
        sid: str,
        *,
        event: Any = None,
        reason: str = "timeout",
    ) -> Optional[str]:
        lock = self._locks.acquire_ref(sid)
        try:
            async with lock:
                r = self._active_rounds.pop(sid, None)
                if r is None:
                    return None
                self._round_events.pop(sid, None)
                if not r.get("is_test"):
                    self._record_cooldown(sid)
                self._save_runtime_state()
        finally:
            self._locks.release_ref(sid, lock)

        game = str(r.get("game") or "")
        srv = str(r.get("server") or SERVER_JP)
        auto_mode = bool(r.get("auto_mode", False))
        is_test = bool(r.get("is_test", False))
        score_val = int(r.get("score_val", 0) or 0)
        group_id = str(r.get("group_id") or "")
        winners = list(r.get("winners") or ())
        winner_keys = set(r.get("winner_keys") or ())
        answer_path: Optional[Path | str] = None
        board_to_clean: Optional[Path | str] = None
        no_answer = False

        try:
            if game == "wordle":
                wgame = self._restore_wordle_game(r)
                if not wgame.won and reason == "quit":
                    wgame.forfeit("quit")
                elif not wgame.won and reason == "timeout":
                    wgame.forfeit("timeout")
                max_g = int(r.get("max_g", 12) or 12)
                score_val = score_for_guess_count(wgame.guess_count, max_g) if wgame.won else 0
                participants: dict[str, dict[str, Any]] = dict(r.get("participants") or {})
                records: list[dict[str, Any]] = []
                for key, info in participants.items():
                    is_w = key in winner_keys
                    records.append(
                        {
                            "user_id": info["user_id"],
                            "platform_name": info["platform_name"],
                            "user_name": info["name"],
                            "score_delta": score_val if is_w else 0,
                            "attempts_delta": 1,
                            "correct_delta": 1 if is_w else 0,
                            "guesses": wgame.guess_count if is_w else 0,
                            "is_win": is_w,
                        }
                    )
                no_answer = not participants
                if records:
                    await asyncio.to_thread(self.db.record_round_results, "wordle", records, group_id=group_id)

                target = r["target"]
                reveal = compare_songs(
                    target,
                    target,
                    close_days=int(r.get("close_days", 180) or 0),
                    close_bpm=int(r.get("close_bpm", 10) or 0),
                    close_master=int(r.get("close_master", 1) or 0),
                )
                rv_data = self.html_renderer.build_wordle_data(
                    wgame.rows,
                    max_guesses=max_g,
                    reveal_row=reveal,
                    server_label=SERVER_LABELS[srv],
                )
                final_bp = await self._try_t2i("wordle_card.html", rv_data, viewport_width=1010, umo=sid)
                if not final_bp:
                    final_bp = await asyncio.to_thread(
                        self.render.render_wordle_board_sync,
                        wgame.rows,
                        max_guesses=max_g,
                        reveal_row=reveal,
                        server_label=SERVER_LABELS[srv],
                    )
                board_to_clean = final_bp
                answer_path = final_bp
                t_cn = str(target.get("cn") or "").strip()
                t_orig = str(target.get("title") or "").strip()
                name_disp = f"{t_cn} ({t_orig})" if t_cn and t_cn != t_orig else t_orig
                res_info = {
                    "winners": winners,
                    "quit_round": reason == "quit",
                    "timed_out": reason == "timeout" and not winners,
                    "max_wrong_reached": reason == "fail" and not winners,
                }
                wordle_ans = f"{name_disp}，第 {wgame.guess_count}/{max_g} 次猜中" if winners else name_disp
                lines = [self._format_round_header(res_info, wordle_ans, score_val=score_val)]
                w_meta = self._format_song_meta(target, include_date=True)
                if w_meta:
                    lines.append(w_meta)
            else:
                user_names: dict[str, str] = dict(r.get("user_names") or {})
                no_answer = not user_names
                records = []
                for k, uname in user_names.items():
                    uid, plat = decode_user_key(k)
                    is_w = k in winner_keys
                    records.append(
                        {
                            "user_id": uid,
                            "platform_name": plat,
                            "user_name": uname,
                            "score_delta": score_val if is_w else 0,
                            "attempts_delta": 1,
                            "correct_delta": 1 if is_w else 0,
                        }
                    )
                if not is_test and records:
                    if game == "song":
                        mode_label = str(r.get("mode_label") or "")
                        await asyncio.to_thread(
                            self.db.record_round_results,
                            "song",
                            records,
                            group_id=group_id,
                            song_mode=mode_label,
                            song_mode_total_inc=sum(int(rec["attempts_delta"]) for rec in records),
                            song_mode_correct_inc=sum(int(rec["correct_delta"]) for rec in records),
                        )
                        if self.stats.enabled:
                            self._track_task(
                                asyncio.create_task(
                                    self.stats.report_scores(
                                        {"game": "song", "mode": mode_label, "server": srv, "records": records}
                                    )
                                )
                            )
                    else:
                        await asyncio.to_thread(self.db.record_round_results, game, records, group_id=group_id)

                res_info = {
                    "winners": winners,
                    "quit_round": reason == "quit",
                    "timed_out": reason == "timeout" and not winners,
                    "max_wrong_reached": reason == "max_wrong" and not winners,
                }
                if game == "card":
                    chosen_card = r.get("chosen_card") or {}
                    trained = bool(r.get("trained", False))
                    char_name = str(r.get("char_name") or "")
                    c_img, _ = await self.assets.fetch_card(srv, str(chosen_card.get("assetbundleName") or ""), trained=trained)
                    if c_img is not None:
                        try:
                            answer_path = await asyncio.to_thread(self.render.save_round_image_sync, c_img, "card_ans")
                            board_to_clean = answer_path
                        finally:
                            c_img.close()
                    state_tag = "花后" if trained else "花前"
                    rarity_tag = "4★" if chosen_card.get("rarity") == "rarity_4" else ("3★" if chosen_card.get("rarity") == "rarity_3" else "")
                    prefix = str(chosen_card.get("prefix") or "").strip()
                    detail_parts = [p for p in (prefix, rarity_tag, state_tag) if p]
                    ans_line = f"{char_name}（{' · '.join(detail_parts)}）"
                    lines = [self._format_round_header(res_info, ans_line, score_val=score_val)]
                else:
                    target = r.get("target") or {}
                    ans_jk, _ = await self.assets.fetch_jacket(srv, str(target.get("jacket") or target.get("assetbundleName") or ""))
                    if ans_jk is not None:
                        try:
                            answer_path = await asyncio.to_thread(self.render.save_round_image_sync, ans_jk, f"ans_{game}")
                            board_to_clean = answer_path
                        finally:
                            ans_jk.close()
                    t_cn = str(target.get("cn") or "").strip()
                    t_orig = str(target.get("title") or "").strip()
                    name_disp = f"{t_cn} ({t_orig})" if t_cn and t_cn != t_orig else t_orig
                    if game in ("song", "lyrics"):
                        ans_idx = int(r.get("ans_idx", 0) or 0)
                        disp = f"{ans_idx}. {name_disp}"
                    else:
                        disp = name_disp
                    lines = [self._format_round_header(res_info, disp, score_val=score_val)]
                    meta_line = self._format_song_meta(target, include_bpm=(game != "lyrics"))
                    if meta_line:
                        lines.append(meta_line)

            if r.get("reloaded_auto"):
                lines.append("插件已重载，本局结束后自动模式已暂停，需要请重新开启")
            text = "\n".join(lines)
            if event is not None:
                await self._send_round_settlement(
                    event,
                    game,
                    srv,
                    text,
                    auto_mode=(auto_mode and not r.get("reloaded_auto")),
                    answer_image_path=answer_path,
                )
            else:
                await self._send_proactive_settlement(r, text, answer_image_path=answer_path)
            return text
        finally:
            self._cleanup_files(board_to_clean)
            if sid not in self._active_rounds:
                self._active_sessions.discard(sid)
            done_pair = self._round_done_events.get(sid)
            if done_pair is not None:
                done_ev, result_box = done_pair
                result_box.update({"ok": True, "no_answer": no_answer, "last_event": event})
                done_ev.set()

    async def _handle_round_input(self, ev: Any) -> bool:
        sid = get_normalized_session_id(ev)
        lock = self._locks.acquire_ref(sid)
        finalize_reason: Optional[str] = None
        board_to_send: Optional[Path | str] = None
        try:
            async with lock:
                r = self._active_rounds.get(sid)
                if not r:
                    return False
                game = str(r.get("game") or "")
                raw = str(getattr(ev, "message_str", "") or "").strip()
                cleaned_cmd = strip_command_prefix(raw)
                if not cleaned_cmd:
                    return False
                cleaned = cleaned_cmd if game in ("song", "lyrics") else _strip_answer_prefix(cleaned_cmd)
                if not cleaned:
                    return False

                uid, plat, _, _ = await self._resolve_identity(ev)
                if is_user_blacklisted(ev, self.config, resolved_user_id=uid):
                    return True

                official = bool(r.get("is_official", False))
                want_wrong_fb = cfg_bool(self.config, "wrong_answer_feedback", True) and not official
                starter_uid = str(r.get("starter_uid") or "")
                auto_mode = bool(r.get("auto_mode", False))
                bonus_sec = int(r.get("bonus_sec", 0) or 0)
                end_after_bonus = bool(r.get("end_after_bonus", True))
                now = time.time()

                # 控制词
                if cleaned_cmd in QUIT_AUTO_WORDS or cleaned_cmd in AUTO_STOP_ALIASES or (cleaned_cmd in QUIT_COMPAT_WORDS and sid in self._auto_sessions):
                    if sid in self._auto_sessions:
                        stop_ev = self._auto_stop_events.get(sid)
                        if stop_ev:
                            stop_ev.set()
                        await send_result_safe(ev, ev.plain_result(f"已停止自动{GAME_LABELS.get(game, '')}，这局结束后不再续局"))
                    elif r.get("reloaded_auto"):
                        await send_result_safe(ev, ev.plain_result("自动模式已停止"))
                    else:
                        await send_result_safe(ev, ev.plain_result("当前没有开启自动模式"))
                    return True
                if cleaned_cmd in QUIT_ROUND_WORDS or cleaned_cmd in QUIT_COMPAT_WORDS:
                    if uid == starter_uid or is_event_super_user(ev, self.config, resolved_user_id=uid):
                        if r.get("first_win_ts") is None:
                            finalize_reason = "quit"
                    elif want_wrong_fb and r.get("first_win_ts") is None:
                        await send_result_safe(ev, ev.plain_result("只有发起者可以结束本局"))
                    if finalize_reason is None:
                        return True

                if finalize_reason is None and official and get_group_id(ev) and not is_at_bot_event(ev):
                    return False

                key = encode_user_key(uid, plat)

                if finalize_reason is not None:
                    pass
                elif game in ("song", "lyrics"):
                    options = list(r.get("options") or ())
                    max_opt = len(options)
                    chosen_idx: Optional[int] = None
                    if cleaned.isascii() and cleaned.isdigit():
                        val = int(cleaned)
                        if 1 <= val <= max_opt:
                            chosen_idx = val
                        else:
                            if want_wrong_fb and r.get("first_win_ts") is None:
                                await send_result_safe(ev, ev.plain_result(f"请输入 1 到 {max_opt} 之间的编号"))
                            return True
                    else:
                        norm = normalize_text(cleaned)
                        if len(norm) < 2:
                            return False
                        for i, o in enumerate(options, 1):
                            for field in (o.get("cn"), o.get("title"), *(o.get("aliases") or ())):
                                if normalize_text(str(field or "")) == norm:
                                    chosen_idx = i
                                    break
                            if chosen_idx is not None:
                                break
                        if chosen_idx is None:
                            return False

                    self._remember_round_event(sid, ev)
                    winner_keys = r.setdefault("winner_keys", [])
                    if key in winner_keys:
                        return True
                    if r.get("first_win_ts") is not None and (now - float(r["first_win_ts"])) > bonus_sec:
                        return True

                    uname = self._display_sender_name(ev)
                    is_correct = chosen_idx == int(r.get("ans_idx", 0) or 0)
                    if not is_correct and r.get("first_win_ts") is not None:
                        return True

                    per_user_max = int(r.get("per_user_max", 2) or 2)
                    user_attempts = r.setdefault("user_attempts", {})
                    user_tried = r.setdefault("user_tried_opts", {})
                    cnt = int(user_attempts.get(key, 0) or 0)
                    if cnt >= per_user_max:
                        if want_wrong_fb and r.get("first_win_ts") is None:
                            await send_result_safe(ev, ev.plain_result(f"{uname}，你本轮的 {per_user_max} 次机会已用完"))
                        return True
                    if not is_correct and chosen_idx in user_tried.get(key, []):
                        if want_wrong_fb:
                            await send_result_safe(ev, ev.plain_result(f"{chosen_idx} 号已经猜过了，换一个吧"))
                        return True

                    r.setdefault("user_names", {})[key] = uname
                    user_attempts[key] = cnt + 1
                    if is_correct:
                        winner_keys.append(key)
                        r.setdefault("winners", []).append({"user_id": uid, "platform_name": plat, "name": uname})
                        if r.get("first_win_ts") is None:
                            r["first_win_ts"] = now
                            if bonus_sec > 0 and end_after_bonus:
                                r["bonus_deadline_ts"] = now + bonus_sec
                                self._wake_watchdog()
                            elif bonus_sec == 0:
                                finalize_reason = "win"
                    else:
                        user_tried.setdefault(key, []).append(chosen_idx)
                        r["total_wrong"] = int(r.get("total_wrong", 0) or 0) + 1
                        wrong_rec = r.setdefault("user_wrong_recorded", [])
                        if key not in wrong_rec:
                            wrong_rec.append(key)
                        max_total = int(r.get("max_total", 0) or 0)
                        hits_limit = max_total > 0 and r["total_wrong"] >= max_total
                        if want_wrong_fb and not hits_limit:
                            rem = max(0, per_user_max - user_attempts[key])
                            rem_tip = f"还剩 {rem} 次" if rem > 0 else "次数用完了"
                            await send_result_safe(ev, ev.plain_result(f"没猜对，{rem_tip}"))
                        if hits_limit:
                            finalize_reason = "max_wrong"
                    self._save_runtime_state()

                elif game == "card":
                    norm = normalize_text(cleaned)
                    cid = self._char_answer_to_id.get(norm)
                    if cid is None:
                        return False
                    winner_keys = r.setdefault("winner_keys", [])
                    if key in winner_keys:
                        return True
                    if r.get("first_win_ts") is not None and (now - float(r["first_win_ts"])) > bonus_sec:
                        return True
                    target_cid = int(r.get("target_cid", 0) or 0)
                    if cid != target_cid and len(norm) < 2:
                        return False
                    self._remember_round_event(sid, ev)
                    uname = self._display_sender_name(ev)
                    is_correct = cid == target_cid
                    if not is_correct and r.get("first_win_ts") is not None:
                        return True
                    per_user_cap = int(r.get("per_user_max", 3) or 3)
                    user_counts = r.setdefault("user_guess_counts", {})
                    user_tried = r.setdefault("user_tried_chars", {})
                    used = int(user_counts.get(key, 0) or 0)
                    if used >= per_user_cap:
                        if want_wrong_fb and r.get("first_win_ts") is None:
                            await send_result_safe(ev, ev.plain_result(f"{uname}，你本轮的 {per_user_cap} 次机会已用完"))
                        return True
                    guessed_info = self._characters_by_id.get(cid, {})
                    guessed_label = str(guessed_info.get("fullNameChinese") or guessed_info.get("fullName") or cleaned)
                    if not is_correct and cid in user_tried.get(key, []):
                        if want_wrong_fb:
                            await send_result_safe(ev, ev.plain_result(f"已经猜过「{guessed_label}」了，换一个吧"))
                        return True

                    r.setdefault("user_names", {})[key] = uname
                    user_counts[key] = used + 1
                    if is_correct:
                        winner_keys.append(key)
                        r.setdefault("winners", []).append({"user_id": uid, "platform_name": plat, "name": uname})
                        if r.get("first_win_ts") is None:
                            r["first_win_ts"] = now
                            if bonus_sec > 0 and end_after_bonus:
                                r["bonus_deadline_ts"] = now + bonus_sec
                                self._wake_watchdog()
                            elif bonus_sec == 0:
                                finalize_reason = "win"
                    else:
                        user_tried.setdefault(key, []).append(cid)
                        burned = r.setdefault("user_wrong_burned", [])
                        hits_limit = False
                        if key not in burned:
                            burned.append(key)
                            r["total_attempts"] = int(r.get("total_attempts", 0) or 0) + 1
                            max_total = int(r.get("max_total", 0) or 0)
                            hits_limit = max_total > 0 and r["total_attempts"] >= max_total
                        if want_wrong_fb and not hits_limit:
                            rem = max(0, per_user_cap - user_counts[key])
                            rem_tip = f"还剩 {rem} 次" if rem > 0 else "次数用完了"
                            await send_result_safe(ev, ev.plain_result(f"不是「{guessed_label}」，{rem_tip}"))
                        if hits_limit:
                            finalize_reason = "max_wrong"
                    self._save_runtime_state()

                elif game == "jacket":
                    winner_keys = r.setdefault("winner_keys", [])
                    if key in winner_keys:
                        return True
                    if r.get("first_win_ts") is not None and (now - float(r["first_win_ts"])) > bonus_sec:
                        return True
                    srv = str(r.get("server") or SERVER_JP)
                    exact_ids = self._matchers.get(srv, SongMatcher([])).exact_ids
                    target_song = r.get("target") or {}
                    ok, _ = check_song_answer_text(
                        target_song, cleaned, exact_ids, mode=str(r.get("match_mode") or "permissive")
                    )
                    if ok:
                        self._remember_round_event(sid, ev)
                        uname = self._display_sender_name(ev)
                        r.setdefault("user_names", {})[key] = uname
                        winner_keys.append(key)
                        r.setdefault("winners", []).append({"user_id": uid, "platform_name": plat, "name": uname})
                        if r.get("first_win_ts") is None:
                            r["first_win_ts"] = now
                            if bonus_sec > 0 and end_after_bonus:
                                r["bonus_deadline_ts"] = now + bonus_sec
                                self._wake_watchdog()
                            elif bonus_sec == 0:
                                finalize_reason = "win"
                        self._save_runtime_state()
                    else:
                        if r.get("first_win_ts") is not None:
                            return True
                        norm = normalize_text(cleaned)
                        if norm not in exact_ids:
                            return False
                        self._remember_round_event(sid, ev)
                        uname = self._display_sender_name(ev)
                        r.setdefault("user_names", {})[key] = uname
                        r["wrong_msgs"] = int(r.get("wrong_msgs", 0) or 0) + 1
                        burned = r.setdefault("user_wrong_burned", [])
                        hits_limit = False
                        if key not in burned:
                            burned.append(key)
                            r["total_attempts"] = int(r.get("total_attempts", 0) or 0) + 1
                            max_total = int(r.get("max_total", 0) or 0)
                            hits_limit = max_total > 0 and r["total_attempts"] >= max_total
                        if want_wrong_fb and not hits_limit:
                            hint_line = ""
                            cat = str(target_song.get("category") or "").strip()
                            if r["wrong_msgs"] >= 3 and not r.get("hint_sent") and cat and cat != "未知":
                                r["hint_sent"] = True
                                hint_line = f"\n提示：乐曲分类是「{cat}」"
                            await send_result_safe(ev, ev.plain_result(f"不是《{cleaned}》{hint_line}"))
                        if hits_limit:
                            finalize_reason = "max_wrong"
                        self._save_runtime_state()

                elif game == "wordle":
                    wgame = self._restore_wordle_game(r)
                    srv = str(r.get("server") or SERVER_JP)
                    other_srv = str(r.get("other_srv") or (SERVER_SC if srv == SERVER_JP else SERVER_JP))
                    matcher = self._matchers.get(srv)
                    other_matcher = self._matchers.get(other_srv)
                    if matcher is None or not matcher.songs:
                        return False
                    target = r["target"]
                    max_g = int(r.get("max_g", 12) or 12)
                    always_match = bool(r.get("always_match", True))
                    winner_keys = r.setdefault("winner_keys", [])

                    if wgame.won:
                        if r.get("first_win_ts") is not None and (now - float(r["first_win_ts"])) <= bonus_sec:
                            hit = await asyncio.to_thread(matcher.find_exact, cleaned)
                            if hit and int(hit["id"]) == int(target["id"]) and key not in winner_keys:
                                self._remember_round_event(sid, ev)
                                uname = self._display_sender_name(ev)
                                r.setdefault("participants", {}).setdefault(
                                    key, {"user_id": uid, "platform_name": plat, "name": uname}
                                )
                                winner_keys.append(key)
                                r.setdefault("winners", []).append({"user_id": uid, "platform_name": plat, "name": uname})
                                self._save_runtime_state()
                        return True

                    guess_song = await asyncio.to_thread(matcher.find_exact, cleaned)
                    if guess_song is None and other_matcher and other_matcher.songs:
                        other_hit = await asyncio.to_thread(other_matcher.find_exact, cleaned)
                        if other_hit is not None:
                            if want_wrong_fb:
                                await send_result_safe(
                                    ev,
                                    ev.plain_result(f"「{other_hit.get('cn') or other_hit.get('title')}」只在{SERVER_LABELS[other_srv]}题库里，换一首{SERVER_LABELS[srv]}的吧"),
                                )
                            return True
                    if guess_song is None:
                        guess_song, _ = await asyncio.to_thread(matcher.find, cleaned, always_match=always_match)
                        if guess_song is None:
                            if want_wrong_fb:
                                await send_result_safe(ev, ev.plain_result("没找到这首歌，不计次数"))
                            return True

                    status, _ = wgame.submit_guess(guess_song)
                    if status == "duplicate":
                        if want_wrong_fb:
                            await send_result_safe(ev, ev.plain_result("这首歌已经猜过了，不计次数"))
                        return True
                    if status == "finished":
                        return True

                    self._remember_round_event(sid, ev)
                    r["rows"] = wgame.rows
                    r["guessed_ids"] = list(r.get("guessed_ids") or ()) + [int(guess_song["id"])]
                    r["guess_count"] = wgame.guess_count
                    r["won"] = wgame.won
                    r["finished"] = wgame.finished
                    r["end_reason"] = wgame.end_reason
                    r.setdefault("participants", {}).setdefault(
                        key, {"user_id": uid, "platform_name": plat, "name": self._display_sender_name(ev)}
                    )
                    if status == "win":
                        r["first_win_ts"] = now
                        winner_keys.append(key)
                        r.setdefault("winners", []).append({"user_id": uid, "platform_name": plat, "name": self._display_sender_name(ev)})
                        if bonus_sec > 0:
                            r["bonus_deadline_ts"] = now + bonus_sec
                            self._wake_watchdog()
                        else:
                            finalize_reason = "win"
                        self._save_runtime_state()
                    elif status == "fail":
                        finalize_reason = "fail"
                        self._save_runtime_state()
                    else:
                        idle_timeout = int(r.get("idle_timeout") or 0)
                        if idle_timeout > 0:
                            r["deadline_ts"] = now + idle_timeout
                        self._save_runtime_state()
                        wd_data = self.html_renderer.build_wordle_data(
                            wgame.rows,
                            max_guesses=max_g,
                            server_label=SERVER_LABELS[srv],
                        )
                        bp = await self._try_t2i("wordle_card.html", wd_data, viewport_width=1010, umo=sid)
                        if not bp:
                            bp = await asyncio.to_thread(
                                self.render.render_wordle_board_sync,
                                wgame.rows,
                                max_guesses=max_g,
                                server_label=SERVER_LABELS[srv],
                            )
                        board_to_send = bp
                        if bp and (not official or can_send_passive(ev, reserve=0)):
                            await send_result_safe(ev, ev.image_result(str(bp)))
                        if (
                            official
                            and cfg_bool(self.config, "native_buttons_enabled", True)
                            and can_use_native_keyboard(ev)
                            and can_send_passive(ev, reserve=0)
                        ):
                            await self.qq_buttons.send_text(
                                self.context,
                                ev,
                                f"第 {wgame.guess_count}/{max_g} 次",
                                round_intro_buttons(auto_mode=auto_mode, game="wordle"),
                            )
        finally:
            self._cleanup_files(board_to_send)
            self._locks.release_ref(sid, lock)

        if finalize_reason is not None:
            await self._finalize_round(sid, event=ev, reason=finalize_reason)
        return True

    @_register_custom_input_filter(PjskGameInputFilter)
    async def on_game_input(self, event: AstrMessageEvent):
        raw = str(getattr(event, "message_str", "") or "").strip()
        cleaned = strip_command_prefix(raw)
        is_exit = cleaned in ALL_EXIT_WORDS
        is_num = cleaned.isascii() and cleaned.isdigit()
        if not is_exit and not is_num and is_unrelated_command_event(event):
            return
        handled = await self._handle_round_input(event)
        if handled and callable(getattr(event, "stop_event", None)):
            event.stop_event()

    # ---------- 指令注册（完整保留五款插件全部历史指令与 / 别名，解决冲突） ----------

    # 猜歌
    @command("pjsk猜歌", alias=("猜歌", "pjsk猜歌1", "猜歌1", "2倍速猜歌", "二倍速猜歌", "pjsk猜歌2", "猜歌2", "倒放猜歌"))
    async def cmd_guess_song(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        raw = strip_command_prefix(str(getattr(event, "message_str", "") or ""))
        mode_arg = ""
        if "随机" in raw:
            mode_arg = "random"
        elif "2倍速" in raw or "二倍速" in raw or raw.endswith("1"):
            mode_arg = "1"
        elif "倒放" in raw or raw.endswith("2"):
            mode_arg = "2"
        await self._play_song_round(event, sid, uid, plat, mode_arg=mode_arg)

    @command("随机猜歌", alias=("rgs",))
    async def cmd_random_song(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        await self._play_song_round(event, sid, uid, plat, mode_arg="random")

    @command("自动猜歌", alias=("连续猜歌", "autogs", "自动随机猜歌", "自动2倍速猜歌", "自动倒放猜歌"))
    async def cmd_auto_song(self, event: AstrMessageEvent):
        raw = strip_command_prefix(str(getattr(event, "message_str", "") or ""))
        mode_arg = "random" if "随机" in raw else ("1" if ("1" in raw or "倍速" in raw) else ("2" if ("2" in raw or "倒放" in raw) else ""))
        await self._run_auto_loop(event, "song", mode_arg=mode_arg)

    # 猜卡面
    @command("pjsk猜卡面", alias=("猜卡", "gc", "猜卡面", "猜卡牌"))
    async def cmd_guess_card(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        await self._play_card_round(event, sid, uid, plat)

    @command("pjsk自动猜卡面", alias=("自动猜卡", "自动猜卡面", "agc"))
    async def cmd_auto_card(self, event: AstrMessageEvent):
        await self._run_auto_loop(event, "card")

    @command("测试猜卡")
    async def cmd_test_card(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if not is_event_super_user(event, self.config, resolved_user_id=uid):
            yield event.plain_result("仅管理员可用")
            return
        parts = strip_command_prefix(str(getattr(event, "message_str", "") or "")).split(maxsplit=1)
        eff = parts[1].strip() if len(parts) > 1 else ""
        await self._play_card_round(event, sid, uid, plat, test_effect=eff, is_test=True)

    # 猜曲绘
    @command("猜曲绘", alias=("pjsk猜曲绘", "曲绘猜曲", "猜封面"))
    async def cmd_guess_jacket(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        await self._play_jacket_round(event, sid, uid, plat)

    @command("自动猜曲绘", alias=("自动猜封面",))
    async def cmd_auto_jacket(self, event: AstrMessageEvent):
        await self._run_auto_loop(event, "jacket")

    # 歌词猜曲
    @command("歌词猜曲", alias=("pjsk歌词猜曲", "猜歌词", "歌词识曲", "歌词猜歌"))
    async def cmd_guess_lyrics(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        await self._play_lyrics_round(event, sid, uid, plat)

    @command("自动歌词猜曲", alias=("pjsk自动歌词猜曲", "自动猜歌词"))
    async def cmd_auto_lyrics(self, event: AstrMessageEvent):
        await self._run_auto_loop(event, "lyrics")

    # Wordle
    @command("wordle", alias=("Wordle", "pjskwordle", "pjsk_wordle"))
    async def cmd_wordle(self, event: AstrMessageEvent):
        ok, msg, sid, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        await self._play_wordle_round(event, sid, uid, plat)

    @command("自动wordle", alias=("自动Wordle", "自动pjskwordle"))
    async def cmd_auto_wordle(self, event: AstrMessageEvent):
        await self._run_auto_loop(event, "wordle")

    # 统一退出自动模式（刻意去掉裸全局别名「退出」，防止误吞日常聊天并抑制 LLM）
    @command(
        "退出自动模式",
        alias=("退出自动猜歌", "停止自动猜歌", "停止自动猜卡", "停止自动猜卡面", "停止自动猜曲绘", "停止自动歌词猜曲", "停止自动wordle"),
    )
    async def cmd_quit_auto(self, event: AstrMessageEvent):
        ok, msg, sid, _, _ = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        game = self._auto_sessions.get(sid)
        if not game:
            yield event.plain_result("当前没有开启自动模式")
            return
        ev = self._auto_stop_events.get(sid)
        if ev is not None:
            ev.set()
        yield event.plain_result(f"已停止自动{GAME_LABELS.get(game, '')}，这局结束后不再续局")

    # 统一题库切换（五款游戏同步生效）
    @command(
        "pjsk切换国服题库",
        alias=("切换国服题库", "切换国服", "猜歌切换国服题库", "猜歌切换国服", "猜卡面切换国服题库", "猜卡切换国服题库", "猜曲绘切换国服题库", "猜曲绘切换国服", "歌词猜曲切换国服题库", "歌词猜曲切换国服", "Wordle切换国服题库", "wordle切换国服题库"),
    )
    async def cmd_switch_sc(self, event: AstrMessageEvent):
        async for r in self._do_switch_server(event, SERVER_SC):
            yield r

    @command(
        "pjsk切换日服题库",
        alias=("切换日服题库", "切换日服", "猜歌切换日服题库", "猜歌切换日服", "猜卡面切换日服题库", "猜卡切换日服题库", "猜曲绘切换日服题库", "猜曲绘切换日服", "歌词猜曲切换日服题库", "歌词猜曲切换日服", "Wordle切换日服题库", "wordle切换日服题库"),
    )
    async def cmd_switch_jp(self, event: AstrMessageEvent):
        async for r in self._do_switch_server(event, SERVER_JP):
            yield r

    async def _do_switch_server(self, event: AstrMessageEvent, target: str):
        ok, msg, sid, _, _ = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if sid in self._active_sessions:
            yield event.plain_result("对局进行中，结束后再切换题库")
            return
        await self._save_server_prefs(sid, target)
        cnt = self.master.get_song_count(target)
        cards_cnt = self.master.get_card_count(target)
        ver = self.master.get_server_version(target)
        if cnt == 0:
            yield event.plain_result(f"已切换到{SERVER_LABELS[target]}，该服题库还在加载，暂时先用日服")
            return
        yield event.plain_result(
            f"已切换到{SERVER_LABELS[target]}（五款共用）：{cnt} 首歌，{cards_cnt} 张卡（版本 {ver}）"
        )

    # 分数查询
    @command("pjsk分数", alias=("pjsk个人分数", "我的pjsk分数"))
    async def cmd_all_scores(self, event: AstrMessageEvent):
        ok, msg, _, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        all_s = await asyncio.to_thread(self.db.get_all_user_scores, uid, plat)
        _, cname = await asyncio.to_thread(self.db.get_profile, uid, plat)
        title = cname or self._display_sender_name(event)
        lines = [f"{title} 的 PJSK 战绩"]
        for g in ("song", "card", "jacket", "lyrics", "wordle"):
            s = all_s[g]
            rank_txt = f"第 {s['rank']} 名" if s["rank"] else "未上榜"
            if g == "wordle":
                best = f"{s['best_guesses']} 次" if s["best_guesses"] > 0 else "—"
                lines.append(f"{GAME_LABELS[g]}：{s['score']} 分，胜 {s['correct_attempts']}/{s['attempts']}，最佳 {best}，{rank_txt}")
            else:
                acc = f"{(s['correct_attempts'] * 100.0 / s['attempts']):.1f}%" if s["attempts"] > 0 else "—"
                lines.append(f"{GAME_LABELS[g]}：{s['score']} 分，{s['correct_attempts']}/{s['attempts']}（{acc}），{rank_txt}")
        daily_line = ""
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        if daily_limit >= 0:
            per_game = cfg_bool(self.config, "daily_limit_per_game", True)
            if per_game:
                parts = []
                for g in ("song", "card", "jacket", "lyrics", "wordle"):
                    used_g = await asyncio.to_thread(self.db.get_today_plays, uid, plat, g, per_game=True)
                    parts.append(f"{GAME_LABELS[g]} {max(0, daily_limit - used_g)} 次")
                daily_line = "今日剩余：" + "，".join(parts)
            else:
                used_all = await asyncio.to_thread(self.db.get_today_plays, uid, plat, "song", per_game=False)
                daily_line = f"今日剩余：{max(0, daily_limit - used_all)} 次"
            lines.append(daily_line)
        text = "\n".join(lines)
        sc_data = self.html_renderer.build_all_scores_data(title, uid, all_s, daily_line=daily_line)
        path = await self._try_t2i("score_card.html", sc_data, viewport_width=860, umo=get_normalized_session_id(event))
        official_kb = (
            is_official_event(event)
            and cfg_bool(self.config, "native_buttons_enabled", True)
            and can_use_native_keyboard(event)
        )
        if path:
            try:
                if official_kb:
                    await send_result_safe(event, event.image_result(str(path)))
                    await self.qq_buttons.send_text(
                        self.context, event, f"{title} 的 PJSK 战绩", score_buttons(self.config)
                    )
                    return
                yield event.image_result(str(path))
                return
            finally:
                self._cleanup_files(path)
        if official_kb:
            if await self.qq_buttons.send_text(self.context, event, text, score_buttons(self.config)):
                return
        yield event.plain_result(text)

    async def _show_single_score(self, event: AstrMessageEvent, game: str):
        ok, msg, _, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        s = await asyncio.to_thread(self.db.get_user_stats, uid, plat, game)
        _, cname = await asyncio.to_thread(self.db.get_profile, uid, plat)
        label = GAME_LABELS[game]
        title = cname or self._display_sender_name(event)
        rank_txt = f"第 {s['rank']} 名" if s["rank"] else "未上榜"
        lines = [f"{title} 的{label}战绩", f"积分：{s['score']} 分", f"排名：{rank_txt}"]
        if game == "wordle":
            avg = f"{(s['sum_guesses'] / s['correct_attempts']):.1f} 次" if s["correct_attempts"] > 0 else "—"
            best = f"{s['best_guesses']} 次" if s["best_guesses"] > 0 else "—"
            lines += [f"胜场：{s['correct_attempts']}/{s['attempts']}", f"平均 {avg}，最佳 {best}"]
        else:
            acc = f"{(s['correct_attempts'] * 100.0 / s['attempts']):.1f}%" if s["attempts"] > 0 else "—"
            lines += [f"作答：{s['attempts']} 次，猜中 {s['correct_attempts']} 次（{acc}）"]
            if game == "song":
                lines.append(f"连胜：当前 {s['correct_streak']}，最高 {s['max_correct_streak']}")
        daily_line = ""
        daily_limit = cfg_int(self.config, "daily_play_limit", -1)
        if daily_limit >= 0:
            per_game = cfg_bool(self.config, "daily_limit_per_game", True)
            used_g = await asyncio.to_thread(self.db.get_today_plays, uid, plat, game, per_game=per_game)
            daily_line = f"今日剩余：{max(0, daily_limit - used_g)} 次"
            lines.append(daily_line)
        text = "\n".join(lines)
        sc_data = self.html_renderer.build_single_score_data(game, title, uid, s, daily_line=daily_line)
        path = await self._try_t2i("score_card.html", sc_data, viewport_width=860, umo=get_normalized_session_id(event))
        official_kb = (
            is_official_event(event)
            and cfg_bool(self.config, "native_buttons_enabled", True)
            and can_use_native_keyboard(event)
        )
        if path:
            try:
                if official_kb:
                    await send_result_safe(event, event.image_result(str(path)))
                    await self.qq_buttons.send_text(
                        self.context, event, f"{title} 的{label}战绩", score_buttons(self.config, game=game)
                    )
                    return
                yield event.image_result(str(path))
                return
            finally:
                self._cleanup_files(path)
        if official_kb:
            if await self.qq_buttons.send_text(self.context, event, text, score_buttons(self.config, game=game)):
                return
        yield event.plain_result(text)

    @command("猜歌分数", alias=("gsscore", "我的猜歌分数", "猜歌个人分数"))
    async def cmd_song_score(self, event: AstrMessageEvent):
        async for r in self._show_single_score(event, "song"):
            yield r

    @command("猜卡面分数", alias=("pjsk猜卡面分数", "猜卡分数", "猜卡面个人分数"))
    async def cmd_card_score(self, event: AstrMessageEvent):
        async for r in self._show_single_score(event, "card"):
            yield r

    @command("猜曲绘分数", alias=("pjsk猜曲绘分数", "曲绘猜曲分数", "猜曲绘个人分数"))
    async def cmd_jacket_score(self, event: AstrMessageEvent):
        async for r in self._show_single_score(event, "jacket"):
            yield r

    @command("歌词猜曲分数", alias=("pjsk歌词猜曲分数", "猜歌词分数", "歌词猜曲查分", "歌词猜曲个人分数"))
    async def cmd_lyrics_score(self, event: AstrMessageEvent):
        async for r in self._show_single_score(event, "lyrics"):
            yield r

    @command("wordle分数", alias=("Wordle个人分数", "我的wordle分数"))
    async def cmd_wordle_score(self, event: AstrMessageEvent):
        async for r in self._show_single_score(event, "wordle"):
            yield r

    # 排行榜
    async def _show_ranking(self, event: AstrMessageEvent, game: str, *, is_group: bool = False):
        ok, msg, _, _, _ = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        gid = get_group_id(event) if is_group else ""
        if is_group and not gid:
            yield event.plain_result("请在群聊中查看群排行")
            return
        limit = cfg_int(self.config, "ranking_display_count", 20, min_val=5, max_val=100)
        bl = normalize_id_set(self.config.get("blacklist", []))
        rows = await asyncio.to_thread(self.db.get_ranking, game, limit, group_id=gid, blacklist=bl)
        rk_data = self.html_renderer.build_ranking_data(game, rows, is_group=is_group)
        path = await self._try_t2i(
            "ranking_card.html", rk_data, viewport_width=860, umo=get_normalized_session_id(event)
        )
        if not path:
            path = await asyncio.to_thread(self.render.render_ranking_sync, game, rows, is_group=is_group)
        try:
            if (
                is_official_event(event)
                and cfg_bool(self.config, "native_buttons_enabled", True)
                and can_use_native_keyboard(event)
            ):
                await send_result_safe(event, event.image_result(str(path)))
                srv = self._server_for_session(get_normalized_session_id(event))
                await self.qq_buttons.send_text(
                    self.context,
                    event,
                    f"{GAME_LABELS.get(game, game)}{'群' if is_group else ''}排行",
                    ranking_buttons(self.config, game, srv),
                )
            else:
                yield event.image_result(str(path))
        finally:
            self._cleanup_files(path)

    @command("猜歌排行榜", alias=("本地猜歌排行榜",))
    async def cmd_song_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "song"):
            yield r

    @command("群猜歌排行榜", alias=("gssrank", "gstop"))
    async def cmd_group_song_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "song", is_group=True):
            yield r

    @command("猜卡面排行榜", alias=("猜卡排行榜", "本地猜卡排行榜"))
    async def cmd_card_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "card"):
            yield r

    @command("猜曲绘排行榜", alias=("猜曲绘排行", "pjsk猜曲绘排行榜", "本地猜曲绘排行榜"))
    async def cmd_jacket_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "jacket"):
            yield r

    @command("歌词猜曲排行榜", alias=("歌词猜曲排行", "pjsk歌词猜曲排行榜"))
    async def cmd_lyrics_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "lyrics"):
            yield r

    @command("wordle排行榜", alias=("Wordle排行榜", "pjskwordle排行榜"))
    async def cmd_wordle_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "wordle"):
            yield r

    @command("群wordle排行榜", alias=("群Wordle排行榜",))
    async def cmd_group_wordle_rank(self, event: AstrMessageEvent):
        async for r in self._show_ranking(event, "wordle", is_group=True):
            yield r

    # 自定义名称（所有 PJSK 排行榜共享）
    @command(
        "自定义名称",
        alias=("pjsk自定义名称", "猜卡面自定义名称", "猜卡自定义名称", "猜曲绘自定义名称", "猜曲绘昵称", "曲绘自定义名称", "歌词猜曲自定义名称", "歌词猜曲昵称", "歌词猜曲名称", "歌词猜曲起名"),
    )
    async def cmd_custom_name(self, event: AstrMessageEvent):
        ok, msg, _, uid, plat = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        raw = strip_command_prefix(str(getattr(event, "message_str", "") or ""))
        parts = raw.split(maxsplit=1)
        new_name = sanitize_single_line(parts[1], max_len=20) if len(parts) > 1 else ""
        await asyncio.to_thread(self.db.set_custom_name, uid, plat, self._display_sender_name(event), new_name or None)
        if new_name:
            yield event.plain_result(f"昵称已设为 {new_name}（五款共用）")
        else:
            yield event.plain_result("已清除自定义昵称")

    # 帮助 & 题型统计
    @command("pjsk帮助", alias=("pjsk娱乐帮助", "猜歌帮助", "猜卡面帮助", "猜曲绘帮助", "pjsk猜曲绘帮助", "歌词猜曲帮助", "wordle帮助", "wordle玩法"))
    async def cmd_help(self, event: AstrMessageEvent):
        ok, msg, sid, _, _ = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        srv = self._server_for_session(sid)
        hlp_data = self.html_renderer.build_help_data(SERVER_LABELS[srv])
        path = await self._try_t2i("help_card.html", hlp_data, viewport_width=860, umo=sid)
        if not path:
            path = await asyncio.to_thread(self.render.render_help_sync, SERVER_LABELS[srv])
        try:
            if (
                is_official_event(event)
                and cfg_bool(self.config, "native_buttons_enabled", True)
                and can_use_native_keyboard(event)
            ):
                await send_result_safe(event, event.image_result(str(path)))
                await self.qq_buttons.send_text(
                    self.context,
                    event,
                    f"PJSK 五合一（{SERVER_LABELS[srv]}）",
                    score_buttons(self.config),
                )
            else:
                yield event.image_result(str(path))
        finally:
            self._cleanup_files(path)

    @command("查看统计", alias=("mode_stats", "题型统计"))
    async def cmd_mode_stats(self, event: AstrMessageEvent):
        ok, msg, sid, _, _ = await self._guard_common(event)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        stats = await asyncio.to_thread(self.db.get_song_mode_stats)
        ms_data = self.html_renderer.build_mode_stats_data(stats)
        path = await self._try_t2i("mode_stats_card.html", ms_data, viewport_width=860, umo=sid)
        if not path:
            path = await asyncio.to_thread(self.render.render_mode_stats_sync, stats)
        try:
            yield event.image_result(str(path))
        finally:
            self._cleanup_files(path)

    # 管理员指令（彻底消除猜曲绘/歌词猜曲的「刷新本地数据」碰撞）
    @command("pjsk刷新题库", alias=("刷新本地数据", "重载本地数据", "刷新数据", "更新wordle题库", "刷新wordle题库"))
    async def cmd_refresh_data(self, event: AstrMessageEvent):
        ok, msg, sid, uid, _ = await self._guard_common(event, need_whitelist=False)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if not is_event_super_user(event, self.config, resolved_user_id=uid):
            yield event.plain_result("仅管理员可用")
            return
        if self._active_sessions:
            yield event.plain_result("还有对局在进行，结束后再刷新题库")
            return
        yield event.plain_result("正在刷新题库和歌词索引，请稍候…")
        await asyncio.to_thread(self.lyrics.scan)
        if cfg_bool(self.config, "moesekai_lyrics_enabled", True):
            await self.lyrics.refresh_index(force=True)
        res = await self.master.refresh_if_stale(force=True)
        st = res.get("status") or {}
        jp = st.get(SERVER_JP, {})
        sc = st.get(SERVER_SC, {})
        err_tip = f"\n部分失败：{'; '.join(res['errors'])}" if res.get("errors") else ""
        yield event.plain_result(
            f"刷新{'完成' if res.get('ok') else '结束，但有异常'}\n"
            f"日服：{jp.get('songs', 0)} 首歌，{jp.get('cards', 0)} 张卡（{jp.get('version', 'unknown')}）\n"
            f"国服：{sc.get('songs', 0)} 首歌，{sc.get('cards', 0)} 张卡（{sc.get('version', 'unknown')}）\n"
            f"歌词：Moesekai {self.lyrics.moesekai_count} 首，本地兜底 {self.lyrics.local_count} 首{err_tip}"
        )

    @command("pjsk题库状态")
    async def cmd_data_status(self, event: AstrMessageEvent):
        ok, msg, _, _, _ = await self._guard_common(event, need_whitelist=False)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        st = self.master.get_status_summary()
        jp, sc = st[SERVER_JP], st[SERVER_SC]
        yield event.plain_result(
            "PJSK 题库状态\n"
            f"日服：{jp['songs']} 首歌，{jp['cards']} 张卡（版本 {jp['version']}）\n"
            f"国服：{sc['songs']} 首歌，{sc['cards']} 张卡（版本 {sc['version']}）\n"
            f"歌词：Moesekai {self.lyrics.moesekai_count} 首，本地兜底 {self.lyrics.local_count} 首，角色 {len(self._characters_by_id)} 位"
        )

    @command("pjsk重置次数", alias=("重置猜歌次数", "resetgs", "重置猜卡面次数", "resetgl"))
    async def cmd_reset_limit(self, event: AstrMessageEvent):
        ok, msg, _, uid, _ = await self._guard_common(event, need_whitelist=False)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if not is_event_super_user(event, self.config, resolved_user_id=uid):
            yield event.plain_result("仅管理员可用")
            return
        parts = strip_command_prefix(str(getattr(event, "message_str", "") or "")).split()
        target = ""
        if len(parts) > 1:
            arg = parts[1].strip()
            if arg.startswith("@"):
                msg_obj = getattr(event, "message_obj", None)
                chain = getattr(msg_obj, "message", None) or []
                at_cls = getattr(Comp, "At", None) if Comp is not None else None
                for seg in chain:
                    if (at_cls is not None and isinstance(seg, at_cls)) or type(seg).__name__ == "At":
                        qq = str(getattr(seg, "qq", "") or "").strip()
                        if qq and qq != str(getattr(msg_obj, "self_id", "") or "").strip():
                            target = qq
                            break
                if not target:
                    yield event.plain_result("请直接填写要重置的玩家 QQ/openid（不要只用 @）")
                    return
            else:
                target = arg
        else:
            target = uid
        deleted = await asyncio.to_thread(self.db.reset_daily_limit, target)
        yield event.plain_result(f"已重置 {target} 的今日次数（{deleted} 条）")

    @command("重置题型统计", alias=("resetmodestats",))
    async def cmd_reset_mode_stats(self, event: AstrMessageEvent):
        ok, msg, _, uid, _ = await self._guard_common(event, need_whitelist=False)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if not is_event_super_user(event, self.config, resolved_user_id=uid):
            yield event.plain_result("仅管理员可用")
            return
        cnt = await asyncio.to_thread(self.db.reset_song_mode_stats)
        yield event.plain_result(f"已清空 {cnt} 条题型统计")

    @command("同步分数", alias=("syncscore", "migrategs"))
    async def cmd_sync_score(self, event: AstrMessageEvent):
        ok, msg, _, uid, _ = await self._guard_common(event, need_whitelist=False)
        if not ok:
            if msg:
                yield event.plain_result(msg)
            return
        if not is_event_super_user(event, self.config, resolved_user_id=uid):
            yield event.plain_result("仅管理员可用")
            return
        if not self.stats.enabled:
            yield event.plain_result("尚未配置远程统计地址或密钥，当前仅保存在本地")
            return
        rows = await asyncio.to_thread(self.db.get_ranking, "song", 500)
        sent = await self.stats.report_scores({"game": "song", "full_sync": True, "rows": rows})
        yield event.plain_result("远程分数已同步" if sent else "远程分数同步失败，请查看日志")
