"""PJSK Wordle 核心引擎：数学等价相似度剪枝、线程安全构建索引、非覆盖 forfeit。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from .common import normalize_text


def score_for_guess_count(guesses: int, max_guesses: int) -> int:
    mg = max(1, int(max_guesses))
    g = max(1, int(guesses))
    q = mg / 4.0
    if g <= q:
        return 4
    if g <= q * 2:
        return 3
    if g <= q * 3:
        return 2
    return 1


def _bigrams(text: str) -> frozenset[str]:
    if len(text) < 2:
        return frozenset({text}) if text else frozenset()
    return frozenset(text[i : i + 2] for i in range(len(text) - 1))


def _dice(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return (2.0 * inter) / (len(a) + len(b))


def _edit_distance(a: str, b: str, limit: Optional[int] = None) -> int:
    la, lb = len(a), len(b)
    if abs(la - lb) > (limit if limit is not None else max(la, lb)):
        return (limit + 1) if limit is not None else abs(la - lb)
    if la == 0:
        return lb
    if lb == 0:
        return la
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * lb
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if limit is not None and row_min > limit:
            return limit + 1
        prev = curr
    return prev[lb]


def similarity_ratio(query: str, cand: str, q_bg: frozenset[str], c_bg: frozenset[str], *, min_score: float = 0.0) -> float:
    """结合 bigram Dice 与归一化编辑距离；使用严格小于 `< min_score` 剪枝，保证并列时 ID 较小者胜出。"""
    if not query or not cand:
        return 0.0
    if query == cand:
        return 1.0
    lq, lc = len(query), len(cand)
    max_len = max(lq, lc)
    len_ratio = min(lq, lc) / float(max_len)
    if 0.5 + 0.5 * len_ratio < min_score:
        return 0.0
    dice = _dice(q_bg, c_bg)
    # 编辑距离上界为 len_ratio；若连 0.5*dice + 0.5*len_ratio < min_score，必不达标
    if 0.5 * dice + 0.5 * len_ratio < min_score:
        return 0.0
    max_dist = int((1.0 - max(0.0, 2.0 * min_score - dice)) * max_len) + 1
    dist = _edit_distance(query, cand, limit=max(1, max_dist))
    if dist > max(1, max_dist):
        return 0.0
    lev = max(0.0, 1.0 - dist / float(max_len))
    return 0.5 * dice + 0.5 * lev


def check_song_answer_text(
    target_song: dict[str, Any],
    answer: str,
    all_songs_exact_map: dict[str, set[int]],
    *,
    mode: str = "permissive",
) -> tuple[bool, str]:
    """统一曲名判定（用于猜曲绘 / 歌词猜曲 / 猜歌文本作答）。

    - permissive: 保留短缩写与半截标题宽松容错（尊重猜曲绘 v1.4.3 回滚），
      但若玩家输入的归一化文本**精确命中了其他歌曲**且不是当前曲目，则拒绝误判！
    - strict: 精确 -> 子串（短侧 >=3 且 >=45% 长度）-> 相似度 >=0.75。
    """
    raw = str(answer or "").strip()
    norm_ans = normalize_text(raw)
    if not norm_ans:
        return False, ""
    tid = int(target_song["id"])
    names = [str(target_song.get("cn") or ""), str(target_song.get("title") or "")] + [
        str(x) for x in (target_song.get("aliases") or [])
    ]
    names = [n for n in names if n]

    # 1. 精确匹配当前歌曲
    for n in names:
        if norm_ans == normalize_text(n):
            return True, n

    # 2. 若精确命中了其他歌曲（且未精确命中当前歌曲），绝不误判给当前歌
    exact_hits = all_songs_exact_map.get(norm_ans)
    if exact_hits and tid not in exact_hits:
        return False, ""

    if mode == "strict":
        for n in names:
            nn = normalize_text(n)
            if not nn:
                continue
            short, long_s = sorted((norm_ans, nn), key=len)
            if len(short) >= 3 and short in long_s and len(short) / float(len(long_s)) >= 0.45:
                return True, n
        if len(norm_ans) >= 3:
            q_bg = _bigrams(norm_ans)
            for n in names:
                nn = normalize_text(n)
                if len(nn) < 3:
                    continue
                if similarity_ratio(norm_ans, nn, q_bg, _bigrams(nn), min_score=0.75) >= 0.75:
                    return True, n
        return False, ""

    # permissive（尊重猜曲绘 v1.4.3 用户要求）
    for n in names:
        nn = normalize_text(n)
        if nn and (norm_ans in nn or nn in norm_ans):
            return True, n
    if len(norm_ans) >= 2:
        q_bg = _bigrams(norm_ans)
        for n in names:
            nn = normalize_text(n)
            if not nn:
                continue
            if similarity_ratio(norm_ans, nn, q_bg, _bigrams(nn), min_score=0.55) >= 0.55:
                return True, n
    return False, ""


class SongMatcher:
    """线程安全的不可变歌曲索引（在工作线程构建完成后整体替换）。"""

    def __init__(self, songs: list[dict[str, Any]]) -> None:
        self.songs = list(songs)
        self.by_id: dict[int, dict[str, Any]] = {}
        self.exact_map: dict[str, list[dict[str, Any]]] = {}
        self.exact_ids: dict[str, set[int]] = {}
        self._candidates: list[tuple[int, str, frozenset[str], dict[str, Any]]] = []

        for s in self.songs:
            mid = int(s["id"])
            self.by_id[mid] = s
            fields = [str(s.get("title") or ""), str(s.get("cn") or "")] + [
                str(a) for a in (s.get("aliases") or [])
            ]
            seen_local: set[str] = set()
            for f in fields:
                nf = normalize_text(f)
                if not nf or nf in seen_local:
                    continue
                seen_local.add(nf)
                self.exact_map.setdefault(nf, []).append(s)
                self.exact_ids.setdefault(nf, set()).add(mid)
                self._candidates.append((mid, nf, _bigrams(nf), s))

    def _select_best(self, query_norm: str, matches: list[dict[str, Any]]) -> dict[str, Any]:
        for m in matches:
            if normalize_text(m.get("title", "")) == query_norm or normalize_text(m.get("cn", "")) == query_norm:
                return m
        return min(matches, key=lambda x: int(x["id"]))

    def find_exact(self, query: str) -> Optional[dict[str, Any]]:
        nq = normalize_text(query)
        if not nq:
            return None
        hits = self.exact_map.get(nq)
        if not hits:
            return None
        return self._select_best(nq, hits)

    def find(
        self,
        query: str,
        *,
        always_match: bool = True,
        min_similarity: float = 0.60,
    ) -> tuple[Optional[dict[str, Any]], float]:
        nq = normalize_text(query)
        if not nq:
            return None, 0.0
        exact = self.exact_map.get(nq)
        if exact:
            return self._select_best(nq, exact), 1.0

        q_bg = _bigrams(nq)
        best_song: Optional[dict[str, Any]] = None
        best_score = -1.0
        best_id = 10**9

        # 子串高分优先
        for mid, nf, c_bg, s in self._candidates:
            if len(nq) >= 2 and (nq in nf or nf in nq):
                ratio = min(len(nq), len(nf)) / float(max(len(nq), len(nf)))
                score = 0.55 + 0.40 * ratio
            else:
                score = similarity_ratio(nq, nf, q_bg, c_bg, min_score=max(0.0, best_score))
            if score > best_score or (score == best_score and mid < best_id):
                best_score = score
                best_id = mid
                best_song = s

        if best_song is None:
            return None, 0.0
        if best_score >= min_similarity:
            return best_song, best_score
        # 保底模式仍拒绝对明显闲聊（<0.35）做胡乱猜测
        if always_match and best_score >= 0.35:
            return best_song, best_score
        return None, best_score


def _parse_date(date_str: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(date_str or "")[:10], "%Y-%m-%d")
    except ValueError:
        return None


def compare_songs(
    guess: dict[str, Any],
    target: dict[str, Any],
    *,
    close_days: int = 180,
    close_bpm: int = 10,
    close_master: int = 1,
) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    # 1. 曲名
    g_title = str(guess.get("cn") or guess.get("title") or "")
    same_id = int(guess["id"]) == int(target["id"])
    cells.append({"key": "title", "value": g_title, "status": "exact" if same_id else "miss", "arrow": ""})

    # 2. 上线时间
    gd = _parse_date(guess.get("publishedAt", ""))
    td = _parse_date(target.get("publishedAt", ""))
    d_val = str(guess.get("publishedAt") or "未知")
    if gd and td:
        diff = (td - gd).days
        if diff == 0:
            cells.append({"key": "date", "value": d_val, "status": "exact", "arrow": ""})
        else:
            st = "close" if abs(diff) <= close_days else "miss"
            cells.append({"key": "date", "value": d_val, "status": st, "arrow": "↑" if diff > 0 else "↓"})
    else:
        cells.append({"key": "date", "value": d_val, "status": "miss", "arrow": ""})

    # 3. 书下曲
    gn = bool(guess.get("newlyWritten"))
    tn = bool(target.get("newlyWritten"))
    cells.append({"key": "newly", "value": "是" if gn else "否", "status": "exact" if gn == tn else "miss", "arrow": ""})

    # 4. 乐曲分类
    gc = str(guess.get("category") or "未知")
    tc = str(target.get("category") or "未知")
    cells.append({"key": "category", "value": gc, "status": "exact" if gc == tc else "miss", "arrow": ""})

    # 5. 作者
    ga = str(guess.get("composer") or "未知")
    ta = str(target.get("composer") or "未知")
    cells.append({"key": "composer", "value": ga, "status": "exact" if ga == ta else "miss", "arrow": ""})

    # 6. BPM
    gb = int(guess.get("bpm") or 0)
    tb = int(target.get("bpm") or 0)
    if gb > 0 and tb > 0:
        diff = tb - gb
        st = "exact" if diff == 0 else ("close" if abs(diff) <= close_bpm else "miss")
        arrow = "" if diff == 0 else ("↑" if diff > 0 else "↓")
        cells.append({"key": "bpm", "value": str(gb), "status": st, "arrow": arrow})
    else:
        cells.append({"key": "bpm", "value": str(gb) if gb > 0 else "?", "status": "miss", "arrow": ""})

    # 7. MASTER
    gm = int(guess.get("master") or 0)
    tm = int(target.get("master") or 0)
    if gm > 0 and tm > 0:
        diff = tm - gm
        st = "exact" if diff == 0 else ("close" if abs(diff) <= close_master else "miss")
        arrow = "" if diff == 0 else ("↑" if diff > 0 else "↓")
        cells.append({"key": "master", "value": str(gm), "status": st, "arrow": arrow})
    else:
        cells.append({"key": "master", "value": str(gm) if gm > 0 else "?", "status": "miss", "arrow": ""})

    # 8. APPEND
    gap = bool(guess.get("append"))
    tap = bool(target.get("append"))
    cells.append({"key": "append", "value": "有" if gap else "无", "status": "exact" if gap == tap else "miss", "arrow": ""})
    return cells


@dataclass
class WordleGame:
    target: dict[str, Any]
    server: str
    max_guesses: int = 12
    close_days: int = 180
    close_bpm: int = 10
    close_master: int = 1
    guesses: list[dict[str, Any]] = field(default_factory=list)
    rows: list[list[dict[str, Any]]] = field(default_factory=list)
    guessed_ids: set[int] = field(default_factory=set)
    won: bool = False
    finished: bool = False
    end_reason: str = ""

    @property
    def guess_count(self) -> int:
        return len(self.guesses)

    def submit_guess(self, song: dict[str, Any]) -> tuple[str, Optional[list[dict[str, Any]]]]:
        if self.finished:
            return "finished", None
        mid = int(song["id"])
        if mid in self.guessed_ids:
            return "duplicate", None
        self.guessed_ids.add(mid)
        self.guesses.append(song)
        row = compare_songs(
            song,
            self.target,
            close_days=self.close_days,
            close_bpm=self.close_bpm,
            close_master=self.close_master,
        )
        self.rows.append(row)
        if mid == int(self.target["id"]):
            self.won = True
            self.finished = True
            self.end_reason = "win"
            return "win", row
        if len(self.guesses) >= self.max_guesses:
            self.finished = True
            self.end_reason = "fail"
            return "fail", row
        return "continue", row

    def forfeit(self, reason: str = "quit") -> bool:
        """绝不覆盖已结束（won / fail / timeout）的终局状态。"""
        if self.finished or self.won:
            return False
        self.finished = True
        self.end_reason = reason
        return True
