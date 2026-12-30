"""歌词猜曲歌词服务：Moesekai 官方公开歌词源（主源，v1/v2/v3/v4）+ 本地 LRC 兜底。

Moesekai 公开歌词源（参考 StarMoe-org/Moesekai 与 NEXTmoetranslation）：
- 索引：{base_url}/index.json
- 详情：{base_url}/music_{music_id}.json?rev={revision}
- 仅在 Moesekai 缺失或网络异常时平滑回退内置 resources/lyrics/{id}.lrc。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from pathlib import Path
from typing import Any, Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import atomic_write_text, normalize_text

DEFAULT_MOESEKAI_LYRICS_BASE_URL = "https://translation.exmeaning.com/files/translation/lyrics"
MOESEKAI_ATTRIBUTION_TEXT = "歌词和翻译来自 Moesekai，歌词翻译：雪莹ちゃん"
_PLAYABLE_STATES = frozenset({"complete", "game_only"})
_RENDITION_PRIORITY = ("sekai", "vocaloid", "original", "alternate")
_PLACEHOLDER_LINE_RE = re.compile(r"^[xX×＊*?？…·.\-_=~～/\\|!！\s]+$")
_PAREN_VOCALIZE_RE = re.compile(r"^\s*[\(\[（【][a-zA-Z\s.,…·\-~～!！?？]+[\)\]）】]\s*$")


def build_moesekai_attribution(translator: str = "") -> str:
    cred = str(translator or "").strip()
    if cred and cred != "雪莹ちゃん":
        return f"歌词和翻译来自 Moesekai，歌词翻译：{cred}"
    return MOESEKAI_ATTRIBUTION_TEXT

_TIMESTAMP_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_META_TAG_RE = re.compile(r"^\s*\[(ti|ar|al|by|offset|re|ve|length):", re.IGNORECASE)
_CREDIT_LINE_RE = re.compile(
    r"^\s*(?:作词|作曲|编曲|词曲|词\s*[&/／]\s*曲|词|曲|填词|制作人?|混音|母带|翻译|译词|润色|校对|调教|调校|演唱|歌唱|演奏|和声|吉他|贝斯|鼓|键盘|弦乐|曲绘|绘师|插画|影像|字幕|后期|策划|监制|"
    r"lyric(?:s|ist)?|music|compos(?:er|ed)|arrang(?:e|ed|er)|produc(?:er|ed)|mix(?:ing|ed)?|master(?:ing|ed)?|"
    r"guitar|bass|drum(?:s)?|piano|keyboard|violin|strings|vocal(?:s)?|chorus|illust(?:ration)?|art|movie|pv|mv|video|tuning|edit(?:ed)?|translate(?:d|r)?|sub)"
    r"\s*[:：／/]",
    re.IGNORECASE,
)
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")


def decode_lrc_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="ignore")
    for enc in ("utf-8", "gbk", "shift_jis", "latin1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def _clean_lyric_text(text: Any) -> str:
    cleaned = _TIMESTAMP_RE.sub("", str(text or "")).strip()
    return " ".join(cleaned.split())


def _is_metadata_or_credit(text: str, title_norms: set[str]) -> bool:
    if not text:
        return True
    if _PLACEHOLDER_LINE_RE.match(text):
        return True
    if _CREDIT_LINE_RE.match(text):
        return True
    if " - " in text and title_norms:
        nt = normalize_text(text)
        if any(len(t) >= 3 and t in nt for t in title_norms):
            if "/" in text or "（" in text or "(" in text:
                return True
    nt = normalize_text(text)
    if not nt:
        return True
    if nt in title_norms:
        return True
    return False


def _line_script_hint(text: str) -> str:
    if _KANA_RE.search(text):
        return "jp"
    if _HAN_RE.search(text):
        return "zh"
    return "other"


def _pick_rendition(renditions: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    valid = [r for r in renditions if isinstance(r, dict)]
    if not valid:
        return None
    for want in _RENDITION_PRIORITY:
        for r in valid:
            rk = str(r.get("kind") or r.get("key") or "").strip().lower()
            if rk == want and (
                ((r.get("game") or {}).get("lines")) or ((r.get("full") or {}).get("lines"))
            ):
                return r
    for r in valid:
        if ((r.get("game") or {}).get("lines")) or ((r.get("full") or {}).get("lines")):
            return r
    return valid[0]


def _pick_side_name(rend: dict[str, Any], prefer_side: str = "game") -> str:
    other = "full" if prefer_side == "game" else "game"
    p_lines = (rend.get(prefer_side) or {}).get("lines") or []
    o_lines = (rend.get(other) or {}).get("lines") or []
    if len(p_lines) >= 4:
        return prefer_side
    if o_lines:
        return other
    if p_lines:
        return prefer_side
    return ""


def parse_moesekai_lyrics_doc(
    doc: Any,
    *,
    song_title: str = "",
    song_cn: str = "",
    prefer_side: str = "game",
) -> tuple[list[tuple[str, str]], str]:
    """解析 Moesekai 公开歌词文档（兼容 schema v1 / v2 / v3 / v4）。

    返回 ([(jp, zh), ...], translator_credit)。
    """
    if not isinstance(doc, dict):
        return [], ""
    ver = int(doc.get("version") or 0)
    title_norms = {normalize_text(x) for x in (song_title, song_cn) if x and normalize_text(x)}
    pairs: list[tuple[str, str]] = []
    translator = ""

    if ver >= 3 and isinstance(doc.get("renditions"), list):
        rend = _pick_rendition(doc["renditions"])
        if rend is None:
            return [], ""
        side_name = _pick_side_name(rend, prefer_side=prefer_side)
        if not side_name:
            return [], ""
        lines = (rend.get(side_name) or {}).get("lines") or []
        translations: list[str] = []

        if ver >= 4 and isinstance(doc.get("translationEditions"), list):
            eds = [e for e in doc["translationEditions"] if isinstance(e, dict)]
            def_key = str(doc.get("defaultTranslationEditionKey") or "")
            chosen_ed = next((e for e in eds if str(e.get("key") or "") == def_key), eds[0] if eds else None)
            if chosen_ed is not None:
                rk = str(rend.get("key") or "")
                er = next(
                    (x for x in (chosen_ed.get("renditions") or []) if isinstance(x, dict) and str(x.get("renditionKey") or "") == rk),
                    None,
                )
                if er is not None:
                    cred = er.get("translationCredits")
                    if isinstance(cred, dict):
                        translator = _clean_lyric_text(cred.get("translation") or "")
                    tside = er.get(side_name)
                    if isinstance(tside, dict) and isinstance(tside.get("translations"), list):
                        translations = [str(x or "") for x in tside["translations"]]
                    elif side_name == "game" and isinstance(er.get("full"), dict):
                        # exact_projection 兜底：按 relation.lineIds 从 full 译文中抽取
                        rel = rend.get("relation") or {}
                        full_lines = (rend.get("full") or {}).get("lines") or []
                        full_trans = (er.get("full") or {}).get("translations") or []
                        line_ids = rel.get("lineIds") or []
                        if rel.get("kind") == "exact_projection" and line_ids and len(full_lines) == len(full_trans):
                            id_to_zh = {str(fl.get("id") or ""): str(ft or "") for fl, ft in zip(full_lines, full_trans)}
                            translations = [id_to_zh.get(str(lid), "") for lid in line_ids]
        else:
            cred = rend.get("translationCredits")
            if isinstance(cred, dict):
                translator = _clean_lyric_text(cred.get("translation") or "")
            translations = [str(ln.get("zh-CN") or "") if isinstance(ln, dict) else "" for ln in lines]

        for idx, ln in enumerate(lines):
            if not isinstance(ln, dict):
                continue
            jp = _clean_lyric_text(ln.get("japanese") or "")
            zh = _clean_lyric_text(translations[idx] if idx < len(translations) else ln.get("zh-CN") or "")
            if not jp or _is_metadata_or_credit(jp, title_norms):
                continue
            if zh and zh == jp:
                zh = ""
            pairs.append((jp, zh))
        return pairs, translator

    # v1 / v2 扁平 lines
    raw_lines = doc.get("lines")
    if isinstance(raw_lines, list):
        cred = doc.get("translationCredits")
        if isinstance(cred, dict):
            translator = _clean_lyric_text(cred.get("translation") or "")
        for ln in raw_lines:
            if not isinstance(ln, dict):
                continue
            jp = _clean_lyric_text(ln.get("japanese") or "")
            zh = _clean_lyric_text(ln.get("zh-CN") or "")
            if not jp or _is_metadata_or_credit(jp, title_norms):
                continue
            if zh and zh == jp:
                zh = ""
            pairs.append((jp, zh))
    return pairs, translator


def parse_lrc_pairs(
    raw_text: str,
    *,
    song_title: str = "",
    song_cn: str = "",
) -> list[tuple[str, str]]:
    title_norms = {normalize_text(x) for x in (song_title, song_cn) if x and normalize_text(x)}
    entries: list[tuple[Optional[int], str]] = []
    for raw_line in raw_text.splitlines():
        if _META_TAG_RE.match(raw_line):
            continue
        stamps = list(_TIMESTAMP_RE.finditer(raw_line))
        text = _clean_lyric_text(raw_line)
        if not text:
            continue
        if _is_metadata_or_credit(text, title_norms):
            continue
        if stamps:
            m = stamps[0]
            ts_ms = int(m.group(1)) * 60000 + int(m.group(2)) * 1000
            frac = m.group(3)
            if frac:
                ts_ms += int(frac.ljust(3, "0")[:3])
            entries.append((ts_ms, text))
        else:
            entries.append((None, text))

    while entries and _CREDIT_LINE_RE.match(entries[0][1]):
        entries.pop(0)
    if not entries:
        return []

    ts_groups: list[list[str]] = []
    has_any_ts = any(ts is not None for ts, _ in entries)
    if has_any_ts:
        last_ts: Optional[int] = None
        for ts, txt in entries:
            if ts is not None and last_ts is not None and abs(ts - last_ts) <= 50 and ts_groups:
                if txt != ts_groups[-1][-1]:
                    ts_groups[-1].append(txt)
            else:
                ts_groups.append([txt])
                last_ts = ts
        paired_by_ts = [g for g in ts_groups if len(g) >= 2]
        if len(paired_by_ts) >= max(4, int(len(ts_groups) * 0.4)):
            pairs: list[tuple[str, str]] = []
            for g in paired_by_ts:
                a, b = g[0], g[1]
                if _line_script_hint(a) == "zh" and _line_script_hint(b) == "jp":
                    pairs.append((b, a))
                else:
                    pairs.append((a, b))
            return pairs

    lines = [t for _, t in entries]
    deduped: list[str] = []
    for ln in lines:
        if deduped and normalize_text(ln) == normalize_text(deduped[-1]) and _line_script_hint(ln) == "zh":
            continue
        deduped.append(ln)

    pairs = []
    i = 0
    while i + 1 < len(deduped):
        a, b = deduped[i], deduped[i + 1]
        ha, hb = _line_script_hint(a), _line_script_hint(b)
        if ha == "zh" and hb == "jp":
            if i + 2 < len(deduped) and _line_script_hint(deduped[i + 2]) == "zh":
                i += 1
                continue
            pairs.append((b, a))
        elif ha == "jp" and hb == "jp":
            pairs.append((a, ""))
            i += 1
            continue
        else:
            pairs.append((a, b))
        i += 2
    return pairs


def _pair_quality(pair: tuple[str, str], title_norms: set[str]) -> float:
    jp, zh = pair
    score = 0.0
    n_jp = len(normalize_text(jp))
    if n_jp >= 5:
        score += 1.2
    elif n_jp >= 3:
        score += 0.6
    else:
        score -= 1.5
    if zh and len(normalize_text(zh)) >= 3:
        score += 1.0
    elif not zh and (_PAREN_VOCALIZE_RE.match(jp) or not (_KANA_RE.search(jp) or _HAN_RE.search(jp))):
        score -= 3.5
    joined = normalize_text(jp) + normalize_text(zh)
    if any(len(t) >= 3 and t in joined for t in title_norms):
        score -= 2.5
    return score


def select_snippet_pairs(
    pairs: list[tuple[str, str]],
    *,
    count: int = 4,
    song_title: str = "",
    song_cn: str = "",
) -> list[tuple[str, str]]:
    if not pairs:
        return []
    n = max(1, min(count, len(pairs)))
    if len(pairs) <= n:
        return list(pairs)

    title_norms = {normalize_text(x) for x in (song_title, song_cn) if x and normalize_text(x)}
    best_windows: list[tuple[float, int]] = []
    for start in range(0, len(pairs) - n + 1):
        win = pairs[start : start + n]
        uniq = len({normalize_text(p[0]) for p in win})
        if uniq < max(1, n - 1):
            continue
        s = sum(_pair_quality(p, title_norms) for p in win) + uniq * 0.4
        best_windows.append((s, start))

    if not best_windows:
        return pairs[:n]
    best_windows.sort(key=lambda x: x[0], reverse=True)
    top_score = best_windows[0][0]
    candidates = [st for sc, st in best_windows if sc >= top_score - 1.5]
    chosen = random.choice(candidates)
    return pairs[chosen : chosen + n]


def format_snippet_text(
    pairs: list[tuple[str, str]],
    *,
    credit_text: str = "",
) -> str:
    blocks: list[str] = []
    for jp, zh in pairs:
        if zh:
            blocks.append(f"原：{jp}\n译：{zh}")
        else:
            blocks.append(f"原：{jp}")
    body = "\n\n".join(blocks)
    if credit_text:
        return f"{body}\n\n—— {credit_text}"
    return body


class LyricsService:
    """管理 Moesekai 公开歌词源（主源 + 磁盘缓存）与本地 LRC（兜底）。"""

    def __init__(
        self,
        lyrics_dir: Path,
        *,
        cache_dir: Optional[Path] = None,
        http: Any = None,
        base_url: str = DEFAULT_MOESEKAI_LYRICS_BASE_URL,
    ) -> None:
        self.lyrics_dir = Path(lyrics_dir)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.http = http
        self.base_url = str(base_url or DEFAULT_MOESEKAI_LYRICS_BASE_URL).rstrip("/")

        self._local_ids: set[int] = set()
        self._moesekai_index: dict[int, dict[str, Any]] = {}
        self._index_fetched_at: float = 0.0
        self._index_lock = asyncio.Lock()

        self._local_cache: dict[tuple[int, str, str], tuple[int, list[tuple[str, str]]]] = {}
        self._moe_mem_cache: dict[tuple[int, int, str, str], tuple[list[tuple[str, str]], str]] = {}
        self.scan()
        self.load_cached_index_sync()

    def set_base_url(self, base_url: str) -> None:
        val = str(base_url or DEFAULT_MOESEKAI_LYRICS_BASE_URL).rstrip("/")
        if val and val != self.base_url:
            self.base_url = val
            self._index_fetched_at = 0.0

    def scan(self) -> int:
        ids: set[int] = set()
        if self.lyrics_dir.is_dir():
            for p in self.lyrics_dir.iterdir():
                if p.is_file() and p.suffix.lower() == ".lrc" and p.stem.isdigit():
                    ids.add(int(p.stem))
        self._local_ids = ids
        return len(ids)

    def _index_cache_path(self) -> Optional[Path]:
        return (self.cache_dir / "index.json") if self.cache_dir else None

    def _load_index_obj(self, obj: Any) -> int:
        if not isinstance(obj, dict) or not isinstance(obj.get("songs"), list):
            return 0
        parsed: dict[int, dict[str, Any]] = {}
        for entry in obj["songs"]:
            if not isinstance(entry, dict):
                continue
            state = str(entry.get("state") or "complete").strip()
            if state not in _PLAYABLE_STATES:
                continue
            try:
                mid = int(entry["musicId"])
                rev = int(entry.get("revision") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if mid > 0:
                parsed[mid] = {"musicId": mid, "revision": rev, "state": state}
        if parsed:
            self._moesekai_index = parsed
        return len(parsed)

    def load_cached_index_sync(self) -> int:
        p = self._index_cache_path()
        if p is None or not p.is_file():
            return 0
        try:
            obj = json.loads(p.read_text("utf-8-sig"))
            cnt = self._load_index_obj(obj)
            if cnt > 0:
                self._index_fetched_at = float(p.stat().st_mtime)
            return cnt
        except Exception as exc:
            logger.warning(f"[pjsk_games] 读取 Moesekai 歌词索引缓存失败: {exc}")
            return 0

    async def refresh_index(self, *, force: bool = False, ttl_seconds: float = 6 * 3600) -> int:
        if self.http is None:
            return len(self._moesekai_index)
        if not force and self._moesekai_index and (time.time() - self._index_fetched_at) < ttl_seconds:
            return len(self._moesekai_index)
        async with self._index_lock:
            if not force and self._moesekai_index and (time.time() - self._index_fetched_at) < ttl_seconds:
                return len(self._moesekai_index)
            url = f"{self.base_url}/index.json"
            raw, obj = await self.http.get_json_bytes_and_obj(url, timeout=20, retries=2)
            if not raw or not isinstance(obj, dict):
                return len(self._moesekai_index)
            cnt = self._load_index_obj(obj)
            if cnt > 0:
                self._index_fetched_at = time.time()
                p = self._index_cache_path()
                if p is not None:
                    await asyncio.to_thread(
                        atomic_write_text,
                        p,
                        raw.decode("utf-8-sig", errors="ignore"),
                    )
                logger.info(f"[pjsk_games] Moesekai 歌词索引已更新：{cnt} 首可用曲目")
            return cnt

    @property
    def moesekai_count(self) -> int:
        return len(self._moesekai_index)

    @property
    def local_count(self) -> int:
        return len(self._local_ids)

    @property
    def available_ids(self) -> set[int]:
        return set(self._moesekai_index.keys()) | set(self._local_ids)

    def has_lyrics(self, music_id: int) -> bool:
        mid = int(music_id)
        return mid in self._moesekai_index or mid in self._local_ids

    def _detail_cache_path(self, music_id: int, revision: int) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"music_{int(music_id)}_r{int(revision)}.json"

    def _prune_old_revisions_sync(self, music_id: int, keep_name: str) -> None:
        if self.cache_dir is None or not self.cache_dir.is_dir():
            return
        prefix = f"music_{int(music_id)}_r"
        for f in self.cache_dir.iterdir():
            if f.is_file() and f.name.startswith(prefix) and f.name != keep_name:
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass

    async def fetch_pairs_with_source(
        self,
        music_id: int,
        *,
        song_title: str = "",
        song_cn: str = "",
        use_moesekai: bool = True,
    ) -> tuple[list[tuple[str, str]], str, str]:
        """优先获取 Moesekai 歌词，失败/缺失时回退本地 LRC。

        返回 (pairs, source, translator)，source ∈ {"moesekai", "local", ""}。
        """
        mid = int(music_id)
        if use_moesekai and self.http is not None:
            meta = self._moesekai_index.get(mid)
            if meta is None and not self._moesekai_index:
                await self.refresh_index(force=False)
                meta = self._moesekai_index.get(mid)
            if meta is not None:
                rev = int(meta.get("revision") or 0)
                ckey = (mid, rev, normalize_text(song_title), normalize_text(song_cn))
                mem = self._moe_mem_cache.get(ckey)
                if mem is not None:
                    return mem[0], "moesekai", mem[1]

                doc: Optional[dict[str, Any]] = None
                cp = self._detail_cache_path(mid, rev)
                if cp is not None and cp.is_file():
                    try:
                        loaded = json.loads(cp.read_text("utf-8-sig"))
                        if isinstance(loaded, dict):
                            doc = loaded
                    except Exception:
                        doc = None
                if doc is None:
                    url = f"{self.base_url}/music_{mid}.json"
                    if rev > 0:
                        url = f"{url}?rev={rev}"
                    raw, obj = await self.http.get_json_bytes_and_obj(url, timeout=15, retries=2)
                    if raw and isinstance(obj, dict):
                        doc = obj
                        if cp is not None:
                            await asyncio.to_thread(
                                atomic_write_text,
                                cp,
                                raw.decode("utf-8-sig", errors="ignore"),
                            )
                            await asyncio.to_thread(self._prune_old_revisions_sync, mid, cp.name)
                if doc is not None:
                    pairs, translator = parse_moesekai_lyrics_doc(
                        doc, song_title=song_title, song_cn=song_cn, prefer_side="game"
                    )
                    if len(pairs) >= 2:
                        if len(self._moe_mem_cache) >= 750:
                            self._moe_mem_cache.pop(next(iter(self._moe_mem_cache)))
                        self._moe_mem_cache[ckey] = (pairs, translator)
                        return pairs, "moesekai", translator

        local_pairs = await asyncio.to_thread(
            self.get_pairs_sync, mid, song_title=song_title, song_cn=song_cn
        )
        if local_pairs:
            return local_pairs, "local", ""
        return [], "", ""

    def get_pairs_sync(
        self,
        music_id: int,
        *,
        song_title: str = "",
        song_cn: str = "",
    ) -> list[tuple[str, str]]:
        """同步读取本地兜底 LRC（保留兼容）。"""
        path = self.lyrics_dir / f"{int(music_id)}.lrc"
        if not path.is_file():
            return []
        try:
            st = path.stat()
            ckey = (int(music_id), normalize_text(song_title), normalize_text(song_cn))
            cached = self._local_cache.get(ckey)
            if cached is not None and cached[0] == st.st_mtime_ns:
                return cached[1]
            text = decode_lrc_bytes(path.read_bytes())
            pairs = parse_lrc_pairs(text, song_title=song_title, song_cn=song_cn)
            if len(self._local_cache) >= 700:
                self._local_cache.pop(next(iter(self._local_cache)))
            self._local_cache[ckey] = (st.st_mtime_ns, pairs)
            return pairs
        except OSError:
            return []

    def clear_cache(self) -> None:
        self._local_cache.clear()
        self._moe_mem_cache.clear()
