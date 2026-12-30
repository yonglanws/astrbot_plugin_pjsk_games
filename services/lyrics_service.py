"""歌词猜曲 LRC 解析与片段抽取服务。

修复旧版核心缺陷：
1. 编码探测顺序修正：utf-8-sig -> utf-8 -> gbk -> shift_jis -> 仅带 BOM 才试 utf-16，防止乱码吞错。
2. 扩展制作人员过滤正则（词：/曲：/词曲：/Guitar：/Mix：/Illustration：等），并过滤纯歌名泄露行。
3. 修复奇偶错位：检测行文字符集合与重复翻译行，尽量保留纯净 JP/CN 配对，避免 484.lrc / 100.lrc 全曲反置。
4. 按文件 mtime 缓存在内存中，无需每局重读重解磁盘。
5. 降低无意义拟声词/过短感叹行被抽中为片段的概率。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

from .common import normalize_text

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


def _clean_lyric_text(text: str) -> str:
    # 剥离内联时间戳残留
    cleaned = _TIMESTAMP_RE.sub("", text).strip()
    return " ".join(cleaned.split())


def _is_metadata_or_credit(text: str, title_norms: set[str]) -> bool:
    if not text:
        return True
    if _CREDIT_LINE_RE.match(text):
        return True
    # 如 "Henceforth - Orangestar / IA" 且包含歌名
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
    has_kana = bool(_KANA_RE.search(text))
    if has_kana:
        return "jp"
    if _HAN_RE.search(text):
        return "zh"
    return "other"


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

    # 跳过开头残余的英文/符号制作人行（最多检查前 4 行）
    while entries and _CREDIT_LINE_RE.match(entries[0][1]):
        entries.pop(0)

    if not entries:
        return []

    # 按相同时间戳分组（标准双语 LRC 同时间戳必为 原文+译文）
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
                # 若检测到中文在前、假名在后，自动纠正
                if _line_script_hint(a) == "zh" and _line_script_hint(b) == "jp":
                    pairs.append((b, a))
                else:
                    pairs.append((a, b))
            return pairs

    # 回退：顺序双行配对 + 重复中文去重与脚本对齐修正
    lines = [t for _, t in entries]
    # 去除连续完全相同行（修复 100.lrc 类重复译文导致奇偶错位）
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
            # 若跳过一行后能对齐 jp->zh，说明当前多出了一行错位译文/说明
            if i + 2 < len(deduped) and _line_script_hint(deduped[i + 2]) == "zh":
                i += 1
                continue
            pairs.append((b, a))
        elif ha == "jp" and hb == "jp":
            # 缺译文的单行原文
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
    # 轻度扣分：包含歌名本身（降低直接剧透概率）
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
    # 评估所有连续窗口，优先选无剧透、信息丰富且不重复的片段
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
    import random

    candidates = [st for sc, st in best_windows if sc >= top_score - 1.5]
    chosen = random.choice(candidates)
    return pairs[chosen : chosen + n]


def format_snippet_text(pairs: list[tuple[str, str]]) -> str:
    blocks: list[str] = []
    for jp, zh in pairs:
        if zh:
            blocks.append(f"原：{jp}\n译：{zh}")
        else:
            blocks.append(f"原：{jp}")
    return "\n\n".join(blocks)


class LyricsService:
    """管理本地 LRC 文件索引与 mtime 缓存。"""

    def __init__(self, lyrics_dir: Path) -> None:
        self.lyrics_dir = Path(lyrics_dir)
        self._available_ids: set[int] = set()
        self._cache: dict[tuple[int, str, str], tuple[int, list[tuple[str, str]]]] = {}
        self.scan()

    def scan(self) -> int:
        ids: set[int] = set()
        if self.lyrics_dir.is_dir():
            for p in self.lyrics_dir.iterdir():
                if p.is_file() and p.suffix.lower() == ".lrc" and p.stem.isdigit():
                    ids.add(int(p.stem))
        self._available_ids = ids
        return len(ids)

    @property
    def available_ids(self) -> set[int]:
        return set(self._available_ids)

    def has_lyrics(self, music_id: int) -> bool:
        return int(music_id) in self._available_ids

    def get_pairs_sync(
        self,
        music_id: int,
        *,
        song_title: str = "",
        song_cn: str = "",
    ) -> list[tuple[str, str]]:
        path = self.lyrics_dir / f"{int(music_id)}.lrc"
        if not path.is_file():
            return []
        try:
            st = path.stat()
            ckey = (int(music_id), normalize_text(song_title), normalize_text(song_cn))
            cached = self._cache.get(ckey)
            if cached is not None and cached[0] == st.st_mtime_ns:
                return cached[1]
            text = decode_lrc_bytes(path.read_bytes())
            pairs = parse_lrc_pairs(text, song_title=song_title, song_cn=song_cn)
            if len(self._cache) >= 700:
                self._cache.pop(next(iter(self._cache)))
            self._cache[ckey] = (st.st_mtime_ns, pairs)
            return pairs
        except OSError:
            return []

    def clear_cache(self) -> None:
        self._cache.clear()
