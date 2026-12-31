"""统一 MasterData 同步服务：一份数据同时服务猜歌、猜卡面、猜曲绘、歌词猜曲与 Wordle。

关键改进：
1. 仅下载一份 JP/SC 题库（musics / musicDifficulties / musicVocals / musicArtists /
   cards / events / eventMusics / current_version），消除五款插件版本撕裂与重复流量。
2. 分离 checked_at（上次检查时间）与 updated_at（上次数据变更时间），修复 30 分钟探测失效问题。
3. 先校验后落盘：raw 文件直接写入原始字节（避免重序列化 34MB cards.json），派生校验通过再提交。
4. Haruki 逐曲别名仅对缺失/新增 ID 或超过 48h 刷新，且单曲失败保留旧别名，不再清空已有别名。
5. 事件循环零 gc.collect()，全部大文件解析/派生重建在工作线程完成后原子替换快照。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import SERVER_JP, SERVER_SC, atomic_write_bytes, atomic_write_text, cfg_float, normalize_text
from .http_client import HttpClient

DERIVED_RULE = 11

_GITHUB_REPOS = {
    SERVER_JP: "Team-Haruki/haruki-sekai-master",
    SERVER_SC: "Team-Haruki/haruki-sekai-sc-master",
}
_REQUIRED_MUSIC_FILES = {
    SERVER_JP: (
        "master/musics.json",
        "master/musicDifficulties.json",
        "master/musicVocals.json",
        "master/musicArtists.json",
        "master/events.json",
        "master/eventMusics.json",
    ),
    SERVER_SC: (
        "master/musics.json",
        "master/musicDifficulties.json",
        "master/musicVocals.json",
        "master/events.json",
        "master/eventMusics.json",
    ),
}
_CARD_FILE = "master/cards.json"
_VERSION_FILE = "versions/current_version.json"

_EXTRA_SOURCES = {
    "translation": "https://translation.exmeaning.com/files/translation/music.json",
    "alias": "https://moe.exmeaning.com/data/music_alias/music_aliases.json",
    "bpm": "https://moe.exmeaning.com/data/music_bpm/music_bpms.json",
}
_HARUKI_ALIAS_API = "https://neo-api.haruki.seiunx.com/api/bot/v2/pjsk/alias/music/{music_id}"

_SERVER_TZ = {
    SERVER_JP: timezone(timedelta(hours=9)),
    SERVER_SC: timezone(timedelta(hours=8)),
}
_SERVER_LAUNCH_DATE = {
    SERVER_JP: "2020-09-30",
    SERVER_SC: "2025-03-27",
}

_UNIT_BY_CHAR = {
    1: "ln", 2: "ln", 3: "ln", 4: "ln",
    5: "mmj", 6: "mmj", 7: "mmj", 8: "mmj",
    9: "vbs", 10: "vbs", 11: "vbs", 12: "vbs",
    13: "wxs", 14: "wxs", 15: "wxs", 16: "wxs",
    17: "niigo", 18: "niigo", 19: "niigo", 20: "niigo",
    21: "vs", 22: "vs", 23: "vs", 24: "vs", 25: "vs", 26: "vs",
}
_UNIT_DISPLAY = {
    "ln": "Leo/need",
    "mmj": "MORE MORE JUMP!",
    "vbs": "Vivid BAD SQUAD",
    "wxs": "Wonderlands×Showtime",
    "niigo": "25时、Nightcord见。",
    "vs": "虚拟歌手",
    "mixed": "多人vocal",
    "worldlink": "WorldLink",
}
_WORLDLINK_EVENTS_KEYWORDS = ("world link", "ワールドリンク", "世界连接")


def _clean_line(text: Any) -> str:
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split()).strip()


def _extract_version(obj: Any) -> str:
    if isinstance(obj, dict):
        for key in ("dataVersion", "version", "assetVersion"):
            val = obj.get(key)
            if val:
                return str(val).strip()
    return ""


def _parse_translation_map(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    # 兼容 translation.exmeaning.com 的 {"artist": {...}, "title": {...}, "vocalCaption": {...}} 封装格式
    maybe_titles = raw.get("title")
    if isinstance(maybe_titles, dict) and not any(k in maybe_titles for k in ("zh", "cn", "zh-CN")):
        src = maybe_titles
    else:
        src = raw
    for k, v in src.items():
        if isinstance(v, dict):
            cn = v.get("zh") or v.get("cn") or v.get("zh-CN") or ""
        else:
            cn = v
        if isinstance(cn, str) and cn.strip():
            out[str(k).strip()] = _clean_line(cn)
    return out


def _extract_music_id(item: dict[str, Any]) -> Optional[int]:
    for key in ("music_id", "musicId", "id"):
        raw_mid = item.get(key)
        if raw_mid is not None:
            try:
                return int(raw_mid)
            except (TypeError, ValueError):
                return None
    return None


def _parse_moesekai_alias_map(raw: Any) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    # 兼容 moesekai / 内置 aliases.json 的 {"generated_at": ..., "source": ..., "musics": [...]} 封装格式
    items = raw["musics"] if isinstance(raw, dict) and isinstance(raw.get("musics"), list) else raw
    if isinstance(items, dict):
        for k, v in items.items():
            try:
                mid = int(k)
            except (TypeError, ValueError):
                continue
            vals: list[str] = []
            if isinstance(v, list):
                vals = [_clean_line(x) for x in v if isinstance(x, str) and _clean_line(x)]
            elif isinstance(v, dict):
                al = v.get("aliases") or v.get("alias") or []
                if isinstance(al, list):
                    vals = [_clean_line(x) for x in al if isinstance(x, str) and _clean_line(x)]
            if vals:
                out[mid] = vals
    elif isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = _extract_music_id(item)
            if mid is None:
                continue
            al = item.get("aliases") or item.get("alias") or []
            if isinstance(al, list):
                vals = [_clean_line(x) for x in al if isinstance(x, str) and _clean_line(x)]
                if vals:
                    out[mid] = vals
    return out


def _parse_bpm_map(raw: Any) -> dict[int, int]:
    out: dict[int, int] = {}
    # 兼容 moesekai 的 {"generated_at": ..., "songs": [{"music_id": ..., "bpm": ...}]} 封装格式
    items = raw["songs"] if isinstance(raw, dict) and isinstance(raw.get("songs"), list) else raw
    if isinstance(items, dict):
        for k, v in items.items():
            try:
                mid = int(k)
                if isinstance(v, dict):
                    val = v.get("bpm") or v.get("value")
                    if val is None and isinstance(v.get("bpms"), list) and v["bpms"]:
                        val = v["bpms"][0]
                else:
                    val = v
                bpm = int(round(float(val)))
                if bpm > 0:
                    out[mid] = bpm
            except (TypeError, ValueError):
                continue
    elif isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = _extract_music_id(item)
            if mid is None:
                continue
            try:
                val = item.get("bpm")
                if val is None and isinstance(item.get("bpms"), list) and item["bpms"]:
                    val = item["bpms"][0]
                bpm = int(round(float(val or 0)))
                if bpm > 0:
                    out[mid] = bpm
            except (TypeError, ValueError):
                continue
    return out


def _derive_category(
    music: dict[str, Any],
    vocals: list[dict[str, Any]],
    is_worldlink: bool,
) -> str:
    if is_worldlink:
        return _UNIT_DISPLAY["worldlink"]
    # 收集非 VS 真人角色
    human_units: set[str] = set()
    has_vs = False
    for v in vocals:
        if not isinstance(v, dict):
            continue
        chars = v.get("characters") or []
        for ch in chars:
            if not isinstance(ch, dict):
                continue
            ctype = str(ch.get("characterType") or "")
            try:
                cid = int(ch.get("characterId") or 0)
            except (TypeError, ValueError):
                cid = 0
            if ctype == "game_character" and cid in _UNIT_BY_CHAR:
                unit = _UNIT_BY_CHAR[cid]
                if unit == "vs":
                    has_vs = True
                else:
                    human_units.add(unit)
            elif ctype == "outside_character":
                pass
    if len(human_units) == 1:
        return _UNIT_DISPLAY[next(iter(human_units))]
    if len(human_units) > 1:
        return _UNIT_DISPLAY["mixed"]
    if has_vs:
        return _UNIT_DISPLAY["vs"]
    # 兜底看 vocalType
    categories = music.get("categories") or []
    if isinstance(categories, list) and "original" in categories:
        return _UNIT_DISPLAY["vs"]
    return _UNIT_DISPLAY["vs"]


def _build_derived_songs_sync(
    server: str,
    musics: list[Any],
    difficulties: list[Any],
    vocals: list[Any],
    artists: list[Any],
    events: list[Any],
    event_musics: list[Any],
    translations: dict[str, str],
    aliases_map: dict[int, list[str]],
    bpm_map: dict[int, int],
) -> list[dict[str, Any]]:
    if not isinstance(musics, list):
        raise ValueError("musics.json must be a list")

    artist_map: dict[int, str] = {}
    if isinstance(artists, list):
        for a in artists:
            if isinstance(a, dict) and a.get("id") is not None:
                try:
                    artist_map[int(a["id"])] = _clean_line(a.get("name"))
                except (TypeError, ValueError):
                    pass

    diff_map: dict[int, dict[str, int]] = {}
    if isinstance(difficulties, list):
        for d in difficulties:
            if not isinstance(d, dict):
                continue
            try:
                mid = int(d["musicId"])
            except (KeyError, TypeError, ValueError):
                continue
            md = str(d.get("musicDifficulty") or "").lower()
            lvl = int(d.get("playLevel") or 0)
            diff_map.setdefault(mid, {})[md] = lvl

    vocal_map: dict[int, list[dict[str, Any]]] = {}
    if isinstance(vocals, list):
        for v in vocals:
            if not isinstance(v, dict):
                continue
            try:
                mid = int(v["musicId"])
            except (KeyError, TypeError, ValueError):
                continue
            vocal_map.setdefault(mid, []).append(v)

    wl_music_ids: set[int] = set()
    wl_event_ids: set[int] = set()
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("eventType") or "").lower()
            ename = str(ev.get("name") or "").lower()
            if etype == "world_bloom" or any(kw in ename for kw in _WORLDLINK_EVENTS_KEYWORDS):
                try:
                    wl_event_ids.add(int(ev["id"]))
                except (KeyError, TypeError, ValueError):
                    pass
    if isinstance(event_musics, list) and wl_event_ids:
        for em in event_musics:
            if not isinstance(em, dict):
                continue
            try:
                if int(em.get("eventId") or 0) in wl_event_ids:
                    wl_music_ids.add(int(em["musicId"]))
            except (KeyError, TypeError, ValueError):
                pass

    tz = _SERVER_TZ.get(server, timezone(timedelta(hours=9)))
    launch_str = _SERVER_LAUNCH_DATE.get(server, "2020-09-30")

    derived: list[dict[str, Any]] = []
    for m in musics:
        if not isinstance(m, dict) or m.get("id") is None:
            continue
        try:
            mid = int(m["id"])
        except (TypeError, ValueError):
            continue
        title = _clean_line(m.get("title"))
        if not title:
            continue
        cn_raw = translations.get(title) or translations.get(str(mid)) or ""
        # 无中文译名时保留空字符串（避免选项卡片两行重复显示同一日文标题）
        cn = _clean_line(cn_raw) if cn_raw and _clean_line(cn_raw) != title else ""

        m_vocals = vocal_map.get(mid, [])
        vocal_assets: list[dict[str, Any]] = []
        for v in m_vocals:
            ab = str(v.get("assetbundleName") or "").strip()
            if ab:
                vocal_assets.append(
                    {
                        "id": v.get("id"),
                        "vocalType": str(v.get("musicVocalType") or ""),
                        "caption": _clean_line(v.get("caption")),
                        "assetbundleName": ab,
                    }
                )

        # 上线日期（毫秒时间戳 -> 本地化 YYYY-MM-DD，不早于开服日）
        pub_ms = m.get("publishedAt")
        pub_date = launch_str
        if isinstance(pub_ms, (int, float)) and pub_ms > 0:
            try:
                dt = datetime.fromtimestamp(float(pub_ms) / 1000.0, tz=tz)
                dstr = dt.strftime("%Y-%m-%d")
                pub_date = max(dstr, launch_str)
            except (OSError, OverflowError, ValueError):
                pub_date = launch_str

        # 作者（仅显示作曲/编曲或 JP artists）
        composer = ""
        cid = m.get("composerId")
        if cid is not None:
            try:
                composer = artist_map.get(int(cid), "")
            except (TypeError, ValueError):
                pass
        if not composer:
            composer = _clean_line(m.get("composer") or "")
        lyricist = _clean_line(m.get("lyricist") or "")
        if not lyricist and m.get("lyricistId") is not None:
            try:
                lyricist = artist_map.get(int(m["lyricistId"]), "")
            except (TypeError, ValueError):
                pass
        arranger = _clean_line(m.get("arranger") or "")
        if not arranger and m.get("arrangerId") is not None:
            try:
                arranger = artist_map.get(int(m["arrangerId"]), "")
            except (TypeError, ValueError):
                pass

        m_diffs = diff_map.get(mid, {})
        master_lvl = int(m_diffs.get("master") or 0)
        has_append = bool(m_diffs.get("append", 0) > 0)
        cats = m.get("categories") or []
        newly_written = bool("original" in cats or m.get("isNewlyWrittenMusic")) if isinstance(cats, list) else False
        # 保留 fillerSec 供音频切片避开开头静音
        filler_sec = 0.0
        try:
            filler_sec = max(0.0, float(m.get("fillerSec") or 0.0))
        except (TypeError, ValueError):
            filler_sec = 0.0

        raw_aliases = aliases_map.get(mid, [])
        dedup_aliases: list[str] = []
        seen_norm: set[str] = set()
        for a in raw_aliases:
            clean = _clean_line(a)
            nk = normalize_text(clean)
            if clean and nk and nk not in seen_norm:
                seen_norm.add(nk)
                dedup_aliases.append(clean)

        derived.append(
            {
                "id": mid,
                "title": title,
                "cn": cn,
                "aliases": dedup_aliases,
                "assetbundleName": str(m.get("assetbundleName") or f"jacket_s_{mid:03d}").strip(),
                "jacket": str(m.get("assetbundleName") or f"jacket_s_{mid:03d}").strip(),
                "fillerSec": filler_sec,
                "publishedAt": pub_date,
                "newlyWritten": newly_written,
                "category": _derive_category(m, m_vocals, mid in wl_music_ids),
                "composer": composer or lyricist or arranger or "未知",
                "lyricist": lyricist,
                "arranger": arranger,
                "bpm": int(bpm_map.get(mid, 0)),
                "master": master_lvl,
                "append": has_append,
                "difficulties": m_diffs,
                "vocals": vocal_assets,
            }
        )

    derived.sort(key=lambda x: x["id"])
    return derived


def _build_derived_cards_sync(cards: list[Any]) -> list[dict[str, Any]]:
    if not isinstance(cards, list):
        raise ValueError("cards.json must be a list")
    out: list[dict[str, Any]] = []
    for c in cards:
        if not isinstance(c, dict) or c.get("id") is None:
            continue
        rarity = str(c.get("cardRarityType") or "")
        if rarity not in ("rarity_3", "rarity_4"):
            continue
        ab = str(c.get("assetbundleName") or "").strip()
        if not ab:
            continue
        try:
            cid = int(c["id"])
            char_id = int(c["characterId"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append(
            {
                "id": cid,
                "characterId": char_id,
                "rarity": rarity,
                "attr": str(c.get("attr") or ""),
                "prefix": _clean_line(c.get("prefix")),
                "assetbundleName": ab,
                "cardSupplyId": c.get("cardSupplyId"),
            }
        )
    out.sort(key=lambda x: x["id"])
    return out


class MasterDataService:
    """统一 PJSK JP/SC 主数据与补充数据服务。"""

    def __init__(
        self,
        data_dir: Path,
        resources_dir: Path,
        config: Any,
        http: HttpClient,
        *,
        on_updated: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.config = config
        self.http = http
        self.resources_dir = Path(resources_dir)
        shared = str(config.get("shared_masterdata_dir", "") or "").strip() if hasattr(config, "get") else ""
        self.base_dir = Path(shared) if shared else Path(data_dir) / "masterdata"
        self.meta_path = self.base_dir / "meta.json"
        self.on_updated = on_updated

        self._songs: dict[str, list[dict[str, Any]]] = {SERVER_JP: [], SERVER_SC: []}
        self._cards: dict[str, list[dict[str, Any]]] = {SERVER_JP: [], SERVER_SC: []}
        self._translations: dict[str, str] = {}
        self._aliases: dict[int, list[str]] = {}
        self._bpms: dict[int, int] = {}
        self._meta: dict[str, Any] = {"servers": {}, "extras": {}}

        self._fetch_lock = asyncio.Lock()
        self._update_task: Optional[asyncio.Task[None]] = None
        self._stopping = False
        self._loaded_from_bundle = False

    # ---------- 路径 ----------

    def _server_dir(self, server: str) -> Path:
        return self.base_dir / server

    def _extras_dir(self) -> Path:
        return self.base_dir / "extras"

    # ---------- 对外只读快照 ----------

    def get_songs(self, server: str) -> list[dict[str, Any]]:
        srv = server if server in (SERVER_JP, SERVER_SC) else SERVER_JP
        return list(self._songs.get(srv) or [])

    def get_cards(self, server: str) -> list[dict[str, Any]]:
        srv = server if server in (SERVER_JP, SERVER_SC) else SERVER_JP
        return list(self._cards.get(srv) or [])

    def get_song_count(self, server: str) -> int:
        return len(self._songs.get(server, ()))

    def get_card_count(self, server: str) -> int:
        return len(self._cards.get(server, ()))

    def get_server_version(self, server: str) -> str:
        info = (self._meta.get("servers") or {}).get(server) or {}
        return str(info.get("data_version") or info.get("version") or "unknown")

    def is_server_ready(self, server: str) -> bool:
        return bool(self._songs.get(server))

    def get_status_summary(self) -> dict[str, Any]:
        return {
            srv: {
                "songs": len(self._songs.get(srv) or ()),
                "cards": len(self._cards.get(srv) or ()),
                "version": self.get_server_version(srv),
                "updated_at": ((self._meta.get("servers") or {}).get(srv) or {}).get("updated_at"),
                "checked_at": ((self._meta.get("servers") or {}).get(srv) or {}).get("checked_at"),
            }
            for srv in (SERVER_JP, SERVER_SC)
        }

    # ---------- 启动与后台刷新 ----------

    def _load_startup_sync(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._extras_dir().mkdir(parents=True, exist_ok=True)
        if self.meta_path.is_file():
            try:
                loaded = json.loads(self.meta_path.read_text("utf-8-sig"))
                if isinstance(loaded, dict):
                    loaded.setdefault("servers", {})
                    loaded.setdefault("extras", {})
                    self._meta = loaded
            except Exception as exc:
                logger.warning(f"[pjsk_games] 读取 meta.json 失败: {exc}")

        # 读取 extras 缓存（兼容原始封装格式与归一化平铺字典）
        for key, target_name in (("translation", "translation_music.json"), ("alias", "alias.json"), ("bpm", "bpm.json")):
            p = self._extras_dir() / target_name
            if not p.is_file():
                continue
            try:
                obj = json.loads(p.read_text("utf-8-sig"))
                if key == "translation":
                    parsed_t = _parse_translation_map(obj)
                    if parsed_t:
                        self._translations = parsed_t
                elif key == "alias":
                    parsed_a = _parse_moesekai_alias_map(obj)
                    if parsed_a:
                        self._aliases = parsed_a
                elif key == "bpm":
                    parsed_b = _parse_bpm_map(obj)
                    if parsed_b:
                        self._bpms = parsed_b
            except Exception as exc:
                logger.warning(f"[pjsk_games] 读取 extras/{target_name} 失败: {exc}")

        # 读取每个服务器的 derived 缓存；缺失或 rule 过期时从本地 raw 重建
        for srv in (SERVER_JP, SERVER_SC):
            sdir = self._server_dir(srv)
            songs_p = sdir / "derived_songs.json"
            cards_p = sdir / "derived_cards.json"
            srv_meta = (self._meta.get("servers") or {}).get(srv) or {}
            rule_ok = srv_meta.get("derived_rule") == DERIVED_RULE

            loaded_songs: Optional[list[dict[str, Any]]] = None
            loaded_cards: Optional[list[dict[str, Any]]] = None
            if rule_ok and songs_p.is_file():
                try:
                    data = json.loads(songs_p.read_text("utf-8-sig"))
                    if isinstance(data, list) and data:
                        loaded_songs = data
                except Exception:
                    loaded_songs = None
            if rule_ok and cards_p.is_file():
                try:
                    data = json.loads(cards_p.read_text("utf-8-sig"))
                    if isinstance(data, list) and data:
                        loaded_cards = data
                except Exception:
                    loaded_cards = None

            if loaded_songs is None or loaded_cards is None:
                rebuilt_s, rebuilt_c = self._rebuild_from_local_sync(srv)
                if rebuilt_s is not None:
                    loaded_songs = rebuilt_s
                if rebuilt_c is not None:
                    loaded_cards = rebuilt_c

            if loaded_songs:
                self._songs[srv] = loaded_songs
            if loaded_cards:
                self._cards[srv] = loaded_cards

        # 内置兜底（仅当对应服务器完全无数据时填充）
        self._load_bundled_fallbacks_sync()

    def _load_bundled_fallbacks_sync(self) -> None:
        if not self._aliases:
            p = self.resources_dir / "aliases.json"
            if p.is_file():
                try:
                    obj = json.loads(p.read_text("utf-8-sig"))
                    self._aliases = _parse_moesekai_alias_map(obj)
                except Exception:
                    pass
        if not self._songs[SERVER_JP]:
            bundled_songs = self.resources_dir / "songs.json"
            if bundled_songs.is_file():
                try:
                    raw = json.loads(bundled_songs.read_text("utf-8-sig"))
                    items: list[dict[str, Any]] = []
                    if isinstance(raw, list):
                        for s in raw:
                            if isinstance(s, dict) and s.get("id") is not None:
                                mid = int(s["id"])
                                title = _clean_line(s.get("title") or s.get("name"))
                                cn_raw = _clean_line(s.get("cn") or s.get("cn_title") or "")
                                items.append(
                                    {
                                        "id": mid,
                                        "title": title,
                                        "cn": cn_raw if cn_raw != title else "",
                                        "aliases": list(self._aliases.get(mid, [])),
                                        "assetbundleName": str(s.get("assetbundleName") or f"jacket_s_{mid:03d}"),
                                        "jacket": str(s.get("assetbundleName") or f"jacket_s_{mid:03d}"),
                                        "fillerSec": float(s.get("fillerSec") or 0.0),
                                        "publishedAt": _SERVER_LAUNCH_DATE[SERVER_JP],
                                        "newlyWritten": False,
                                        "category": "未知",
                                        "composer": "未知",
                                        "lyricist": "",
                                        "arranger": "",
                                        "bpm": int(self._bpms.get(mid, 0)),
                                        "master": 0,
                                        "append": False,
                                        "difficulties": {},
                                        "vocals": [],
                                    }
                                )
                    if items:
                        self._songs[SERVER_JP] = items
                        self._loaded_from_bundle = True
                except Exception as exc:
                    logger.warning(f"[pjsk_games] 加载内置 songs.json 失败: {exc}")
        if not self._cards[SERVER_JP]:
            bundled_cards = self.resources_dir / "guess_cards.json"
            if bundled_cards.is_file():
                try:
                    raw = json.loads(bundled_cards.read_text("utf-8-sig"))
                    items = []
                    src = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, list) else ())
                    for c in src:
                        if not isinstance(c, dict) or c.get("id") is None:
                            continue
                        ab = str(c.get("assetbundleName") or "").strip()
                        if not ab:
                            continue
                        items.append(
                            {
                                "id": int(c["id"]),
                                "characterId": int(c.get("characterId") or 0),
                                "rarity": str(c.get("cardRarityType") or c.get("rarity") or "rarity_4"),
                                "attr": str(c.get("attr") or ""),
                                "prefix": _clean_line(c.get("prefix")),
                                "assetbundleName": ab,
                            }
                        )
                    if items:
                        self._cards[SERVER_JP] = items
                except Exception as exc:
                    logger.warning(f"[pjsk_games] 加载内置 guess_cards.json 失败: {exc}")

    def _rebuild_from_local_sync(self, server: str) -> tuple[Optional[list[dict[str, Any]]], Optional[list[dict[str, Any]]]]:
        sdir = self._server_dir(server)
        songs_out: Optional[list[dict[str, Any]]] = None
        cards_out: Optional[list[dict[str, Any]]] = None
        musics_p = sdir / "musics.json"
        if musics_p.is_file():
            try:
                def _rd(name: str, default: Any) -> Any:
                    fp = sdir / name
                    return json.loads(fp.read_text("utf-8-sig")) if fp.is_file() else default

                songs_out = _build_derived_songs_sync(
                    server,
                    _rd("musics.json", []),
                    _rd("musicDifficulties.json", []),
                    _rd("musicVocals.json", []),
                    _rd("musicArtists.json", []),
                    _rd("events.json", []),
                    _rd("eventMusics.json", []),
                    self._translations,
                    self._aliases,
                    self._bpms,
                )
                atomic_write_text(sdir / "derived_songs.json", json.dumps(songs_out, ensure_ascii=False))
            except Exception as exc:
                logger.warning(f"[pjsk_games] 离线重建 {server} 歌曲派生缓存失败: {exc}")
        cards_p = sdir / "cards.json"
        if cards_p.is_file():
            try:
                raw_cards = json.loads(cards_p.read_text("utf-8-sig"))
                cards_out = _build_derived_cards_sync(raw_cards)
                atomic_write_text(sdir / "derived_cards.json", json.dumps(cards_out, ensure_ascii=False))
            except Exception as exc:
                logger.warning(f"[pjsk_games] 离线重建 {server} 卡牌派生缓存失败: {exc}")
        if songs_out is not None or cards_out is not None:
            meta_srv = self._meta.setdefault("servers", {}).setdefault(server, {})
            meta_srv["derived_rule"] = DERIVED_RULE
            if songs_out is not None:
                meta_srv["count"] = len(songs_out)
            if cards_out is not None:
                meta_srv["card_count"] = len(cards_out)
            self._save_meta_sync()
        return songs_out, cards_out

    def _save_meta_sync(self) -> None:
        atomic_write_text(self.meta_path, json.dumps(self._meta, ensure_ascii=False, indent=2))

    async def start(self) -> None:
        self._stopping = False
        await asyncio.to_thread(self._load_startup_sync)
        await self._notify_updated()
        if self._update_task is None or self._update_task.done():
            self._update_task = asyncio.create_task(self._update_loop())

    async def terminate(self) -> None:
        self._stopping = True
        if self._update_task is not None and not self._update_task.done():
            self._update_task.cancel()
            try:
                await self._update_task
            except (asyncio.CancelledError, Exception):
                pass
        self._update_task = None

    async def _notify_updated(self) -> None:
        if self.on_updated is None:
            return
        try:
            res = self.on_updated()
            if asyncio.iscoroutine(res):
                await res
        except Exception as exc:
            logger.warning(f"[pjsk_games] master 更新回调失败: {exc}")

    async def _update_loop(self) -> None:
        # 错峰启动，避免刚启动时抢占 CPU/网络
        await asyncio.sleep(random.uniform(3.0, 12.0))
        while not self._stopping:
            try:
                await self.refresh_if_stale(force=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[pjsk_games] 后台题库刷新异常: {exc}")
            try:
                await asyncio.sleep(1800)
            except asyncio.CancelledError:
                raise

    # ---------- 在线刷新 ----------

    def _is_check_due(self, last_checked: Optional[float], interval_sec: float) -> bool:
        if not last_checked:
            return True
        return (time.time() - float(last_checked)) >= interval_sec

    async def refresh_if_stale(self, *, force: bool = False) -> dict[str, Any]:
        if self._stopping:
            return {"ok": False, "updated": False, "reason": "stopping"}
        async with self._fetch_lock:
            now = time.time()
            interval_sec = max(3600.0, cfg_float(self.config, "update_interval_hours", 24.0) * 3600.0)
            # 版本轻量探测间隔 = 30 分钟；数据未变化只更新 checked_at，不动 updated_at
            probe_sec = 0.0 if force else min(1800.0, interval_sec)
            updated_any = False
            errors: list[str] = []

            extras_changed = await self._refresh_extras(force=force, interval_sec=interval_sec, now=now)
            if extras_changed:
                updated_any = True
            servers_updated: set[str] = set()

            for srv in (SERVER_JP, SERVER_SC):
                if self._stopping:
                    break
                srv_meta = (self._meta.get("servers") or {}).get(srv) or {}
                last_checked = srv_meta.get("checked_at")
                if not force and self._songs.get(srv) and self._cards.get(srv):
                    if not self._is_check_due(last_checked, probe_sec):
                        continue
                try:
                    srv_changed = await self._update_server(srv, force=force or extras_changed)
                    if srv_changed:
                        updated_any = True
                        servers_updated.add(srv)
                except Exception as exc:
                    errors.append(f"{srv}: {exc}")
                    logger.warning(f"[pjsk_games] 更新 {srv} 题库失败: {exc}")

            if extras_changed:
                for srv in (SERVER_JP, SERVER_SC):
                    if srv in servers_updated:
                        continue
                    rs, rc = await asyncio.to_thread(self._rebuild_from_local_sync, srv)
                    if rs:
                        self._songs[srv] = rs
                    if rc:
                        self._cards[srv] = rc

            if updated_any:
                self._loaded_from_bundle = False
                await self._notify_updated()

            return {
                "ok": len(errors) == 0,
                "updated": updated_any,
                "errors": errors,
                "status": self.get_status_summary(),
            }

    async def _refresh_extras(self, *, force: bool, interval_sec: float, now: float) -> bool:
        changed = False
        extras_meta = self._meta.setdefault("extras", {})

        # translation
        t_meta = extras_meta.setdefault("translation", {})
        if force or not self._translations or self._is_check_due(t_meta.get("updated_at"), interval_sec):
            _, obj = await self.http.get_json_bytes_and_obj(_EXTRA_SOURCES["translation"], timeout=30)
            parsed = _parse_translation_map(obj)
            if parsed:
                self._translations = parsed
                t_meta["updated_at"] = now
                await asyncio.to_thread(
                    atomic_write_text,
                    self._extras_dir() / "translation_music.json",
                    json.dumps(parsed, ensure_ascii=False),
                )
                changed = True

        # bpm
        b_meta = extras_meta.setdefault("bpm", {})
        if force or not self._bpms or self._is_check_due(b_meta.get("updated_at"), interval_sec):
            _, obj = await self.http.get_json_bytes_and_obj(_EXTRA_SOURCES["bpm"], timeout=30)
            parsed_bpm = _parse_bpm_map(obj)
            if parsed_bpm:
                self._bpms = parsed_bpm
                b_meta["updated_at"] = now
                await asyncio.to_thread(
                    atomic_write_text,
                    self._extras_dir() / "bpm.json",
                    json.dumps({str(k): v for k, v in parsed_bpm.items()}, ensure_ascii=False),
                )
                changed = True

        # moesekai alias + incremental haruki alias (preserving old entries on partial failure!)
        a_meta = extras_meta.setdefault("alias", {})
        if force or not self._aliases or self._is_check_due(a_meta.get("updated_at"), interval_sec):
            merged: dict[int, list[str]] = {k: list(v) for k, v in self._aliases.items()}
            got_any = False
            _, obj = await self.http.get_json_bytes_and_obj(_EXTRA_SOURCES["alias"], timeout=30)
            moe_map = _parse_moesekai_alias_map(obj)
            if moe_map:
                got_any = True
                for mid, vals in moe_map.items():
                    existing = list(merged.get(mid, []))
                    seen = {normalize_text(x) for x in existing}
                    for v in vals:
                        nv = normalize_text(v)
                        if nv and nv not in seen:
                            seen.add(nv)
                            existing.append(v)
                    merged[mid] = existing

            # Haruki 逐曲别名：默认只补缺失 ID，或强制刷新时才全量拉取（并发 12 + 超时 5s），绝不抹掉失败 ID 的旧别名
            known_ids = sorted({int(s["id"]) for srv in (SERVER_JP, SERVER_SC) for s in self._songs.get(srv, ())})
            haruki_full_due = force or self._is_check_due(a_meta.get("haruki_full_at"), 7 * 86400)
            target_ids = known_ids if haruki_full_due else [mid for mid in known_ids if mid not in merged]
            if target_ids:
                h_res = await self._fetch_haruki_aliases_bounded(target_ids[:900])
                if h_res:
                    got_any = True
                    for mid, vals in h_res.items():
                        existing = list(merged.get(mid, []))
                        seen = {normalize_text(x) for x in existing}
                        for v in vals:
                            nv = normalize_text(v)
                            if nv and nv not in seen:
                                seen.add(nv)
                                existing.append(v)
                        merged[mid] = existing
                    if haruki_full_due and len(h_res) >= max(1, int(len(target_ids) * 0.5)):
                        a_meta["haruki_full_at"] = now

            if got_any:
                self._aliases = merged
                a_meta["updated_at"] = now
                await asyncio.to_thread(
                    atomic_write_text,
                    self._extras_dir() / "alias.json",
                    json.dumps({str(k): v for k, v in merged.items()}, ensure_ascii=False),
                )
                changed = True

        if changed:
            await asyncio.to_thread(self._save_meta_sync)
        return changed

    async def _fetch_haruki_aliases_bounded(self, song_ids: list[int]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        sem = asyncio.Semaphore(10)

        async def _one(mid: int) -> None:
            async with sem:
                raw = await self.http.get_bytes(
                    _HARUKI_ALIAS_API.format(music_id=mid),
                    retries=1,
                    timeout=5,
                    reject_html=True,
                )
                if not raw:
                    return
                try:
                    data = json.loads(raw.decode("utf-8-sig"))
                    al = data.get("aliases") if isinstance(data, dict) else None
                    if isinstance(al, list):
                        vals = [_clean_line(x) for x in al if isinstance(x, str) and _clean_line(x)]
                        if vals:
                            out[mid] = vals
                except Exception:
                    return

        await asyncio.gather(*[_one(mid) for mid in song_ids], return_exceptions=True)
        return out

    async def _update_server(self, server: str, *, force: bool = False) -> bool:
        repo = _GITHUB_REPOS[server]
        sdir = self._server_dir(server)
        srv_meta = self._meta.setdefault("servers", {}).setdefault(server, {})
        now = time.time()

        # 1. 轻量版本探测
        ver_raw, ver_obj, ver_via = await self.http.fetch_github_json(repo, _VERSION_FILE, timeout=20)
        remote_ver = _extract_version(ver_obj)
        local_ver = str(srv_meta.get("data_version") or srv_meta.get("version") or "")
        srv_meta["checked_at"] = now

        if (
            not force
            and remote_ver
            and remote_ver == local_ver
            and self._songs.get(server)
            and self._cards.get(server)
            and srv_meta.get("derived_rule") == DERIVED_RULE
        ):
            await asyncio.to_thread(self._save_meta_sync)
            return False

        # 如果仅 extras 更新且版本相同，本地重建即可
        if (
            remote_ver
            and remote_ver == local_ver
            and (sdir / "musics.json").is_file()
            and (sdir / "cards.json").is_file()
        ):
            rebuilt_s, rebuilt_c = await asyncio.to_thread(self._rebuild_from_local_sync, server)
            if rebuilt_s and rebuilt_c:
                self._songs[server] = rebuilt_s
                self._cards[server] = rebuilt_c
                srv_meta["checked_at"] = now
                await asyncio.to_thread(self._save_meta_sync)
                return True

        # 2. 拉取全部必要原始文件（内存先校验，不提前覆盖旧 raw！）
        raw_blobs: dict[str, bytes] = {}
        parsed_objs: dict[str, Any] = {}
        degraded = False
        used_via = ver_via
        for rel in (*_REQUIRED_MUSIC_FILES[server], _CARD_FILE):
            raw_b, obj, via = await self.http.fetch_github_json(repo, rel, timeout=60)
            fname = rel.rsplit("/", 1)[-1]
            if raw_b is None or obj is None:
                if fname in ("musics.json", "cards.json"):
                    raise RuntimeError(f"无法获取 {repo}/{rel}")
                local_fb = sdir / fname
                if local_fb.is_file():
                    try:
                        parsed_objs[fname] = json.loads(local_fb.read_text(encoding="utf-8-sig"))
                        degraded = True
                        logger.warning(f"[pjsk_games] {repo}/{rel} 拉取失败，暂用本地缓存 {fname}")
                        continue
                    except Exception:
                        pass
                raise RuntimeError(f"无法获取 {repo}/{rel} 且无可用本地缓存")
            raw_blobs[fname] = raw_b
            parsed_objs[fname] = obj
            used_via = via or used_via

        # 3. 先在线程中构建并校验派生结果，再一次性原子写原始字节 + 派生文件
        def _validate_and_commit() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            derived_songs = _build_derived_songs_sync(
                server,
                parsed_objs["musics.json"],
                parsed_objs.get("musicDifficulties.json", []),
                parsed_objs.get("musicVocals.json", []),
                parsed_objs.get("musicArtists.json", []),
                parsed_objs.get("events.json", []),
                parsed_objs.get("eventMusics.json", []),
                self._translations,
                self._aliases,
                self._bpms,
            )
            derived_cards = _build_derived_cards_sync(parsed_objs["cards.json"])
            if not derived_songs or not derived_cards:
                raise ValueError("derived songs/cards empty")

            sdir.mkdir(parents=True, exist_ok=True)
            for fname, blob in raw_blobs.items():
                atomic_write_bytes(sdir / fname, blob)
            if ver_raw is not None and not degraded:
                atomic_write_bytes(sdir / "current_version.json", ver_raw)
            atomic_write_text(sdir / "derived_songs.json", json.dumps(derived_songs, ensure_ascii=False))
            atomic_write_text(sdir / "derived_cards.json", json.dumps(derived_cards, ensure_ascii=False))
            return derived_songs, derived_cards

        derived_songs, derived_cards = await asyncio.to_thread(_validate_and_commit)

        # 4. 原子替换内存快照
        self._songs[server] = derived_songs
        self._cards[server] = derived_cards
        srv_meta.update(
            {
                "version": remote_ver or local_ver or "unknown",
                "data_version": remote_ver or local_ver or "unknown",
                "updated_at": now,
                "checked_at": now,
                "via": used_via,
                "count": len(derived_songs),
                "card_count": len(derived_cards),
                "derived_rule": DERIVED_RULE,
            }
        )
        await asyncio.to_thread(self._save_meta_sync)
        logger.info(
            f"[pjsk_games] 题库已更新 ({server}): {len(derived_songs)} 首 / {len(derived_cards)} 张卡 (ver={srv_meta['data_version']}, via={used_via})"
        )
        return True
