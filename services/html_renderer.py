"""HTML + Jinja2 + AstrBot t2i 渲染服务（复刻海龟汤日系印刷票据风）。

- 全部动态字段由 Jinja2 autoescape=True 转义，并对输出执行 escape_remote_jinja，
  避免远端 t2i 服务的 SandboxedEnvironment 误解析花括号。
- 曲绘封面先缩至 160px JPEG Data URI 内联，渲染零外部请求。
- 若 html_render 不可用或超时，返回 None 由调用方平滑回退 Pillow 渲染。
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import jinja2
from PIL import Image

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import GAME_LABELS, GAME_SCORE_COMMANDS, mask_user_id

_REMOTE_JINJA_OPEN_RE = re.compile(r"\{(?=[{%#])")

PJSK_THEME: dict[str, str] = {
    "name": "世界计划",
    "wordmark": "PROJECT SEKAI",
    "accent": "#0F86C2",
    "accent_dark": "#0A5D89",
    "accent_soft": "#E9F4FA",
    "accent_ink": "#0B2433",
    "paper": "#FFFFFF",
    "paper_alt": "#F4F6F9",
    "canvas": "#E7ECF2",
    "ink": "#14181F",
    "muted": "#5E6673",
    "subtle": "#8891A0",
    "line": "#DCE1E8",
    "tone_bg": "#0F86C2",
    "tone_fg": "#FFFFFF",
}

_WORDLE_HEADERS = ("曲名", "上线时间", "书下曲", "分类", "作者", "BPM", "MAS", "APD")

_DEFAULT_OPTIONS = {
    "type": "png",
    "full_page": True,
    "viewport_width": 860,
    "viewport_height": 200,
}

_RENDER_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _get_render_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _RENDER_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _RENDER_LOCKS[loop] = lock
    return lock


def _is_blank_image(path: Path) -> bool:
    """检测远端 t2i 在并发下偶发返回的纯白/纯色空图或损坏空文件。"""
    try:
        with Image.open(path) as im:
            with im.convert("RGB") as rgb:
                extrema = rgb.getextrema()
                return all((hi - lo) <= 3 for lo, hi in extrema)
    except Exception:
        return True


def escape_remote_jinja(html: str) -> str:
    if not html:
        return ""
    return _REMOTE_JINJA_OPEN_RE.sub("&#123;", html)


def image_to_data_uri(img: Optional[Image.Image], max_side: int = 160, quality: int = 80) -> str:
    if img is None:
        return ""
    work = img.copy()
    try:
        work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        rgb = work.convert("RGB")
        try:
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{b64}"
        finally:
            rgb.close()
    except Exception:
        return ""
    finally:
        work.close()


class HtmlRenderer:
    def __init__(self, templates_dir: Path) -> None:
        self.templates_dir = Path(templates_dir)
        self.env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(self.templates_dir)),
            autoescape=True,
            undefined=jinja2.StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def render_html(self, template_name: str, data: dict[str, Any]) -> str:
        tpl = self.env.get_template(template_name)
        return escape_remote_jinja(tpl.render(**data))

    async def render_image(
        self,
        html_render_func: Any,
        template_name: str,
        data: dict[str, Any],
        *,
        viewport_width: int = 860,
        umo: Optional[str] = None,
        timeout: float = 25.0,
    ) -> Optional[str]:
        if not callable(html_render_func):
            return None
        try:
            html = self.render_html(template_name, data)
        except Exception as exc:
            logger.warning(f"[pjsk_games] 模板渲染失败 ({template_name}): {exc}")
            return None

        opts = dict(_DEFAULT_OPTIONS)
        opts["viewport_width"] = int(viewport_width)
        lock = _get_render_lock()
        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                async with lock:
                    try:
                        coro = html_render_func(html, {}, return_url=False, options=opts, umo=umo)
                    except TypeError:
                        coro = html_render_func(html, {}, return_url=False, options=opts)
                    result = await asyncio.wait_for(coro, timeout=max(5.0, float(timeout)))
                if not result:
                    return None
                res_str = str(result)
                if res_str.startswith(("http://", "https://")):
                    return res_str
                res_path = Path(res_str)
                if not res_path.is_file():
                    return None
                is_blank = await asyncio.to_thread(_is_blank_image, res_path)
                if is_blank:
                    logger.warning(
                        f"[pjsk_games] t2i 返回纯色空图 ({template_name}, 第 {attempt}/{max_attempts} 次): {res_path.name}"
                    )
                    try:
                        res_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if attempt < max_attempts:
                        await asyncio.sleep(0.2)
                        continue
                    return None
                return res_str
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[pjsk_games] t2i 渲染 {template_name} 失败，回退 Pillow: {type(exc).__name__}: {exc}")
                return None
        return None

    # ---------- 数据构造 ----------

    @staticmethod
    def build_options_data(
        options: list[dict[str, Any]],
        jackets: list[Optional[Image.Image]],
        *,
        title: str = "猜歌选项",
        subtitle: str = "根据音频片段选择正确曲目",
        tag: str = "猜歌",
        mode_label: str = "",
        colophon: str = "PJSK 娱乐 · 猜歌",
    ) -> dict[str, Any]:
        items = []
        for idx, opt in enumerate(options):
            cn = str(opt.get("cn") or "").strip()
            orig = str(opt.get("title") or "").strip()
            main_t = cn or orig
            sub_t = orig if (cn and orig and cn != orig) else str(opt.get("category") or "")
            jk = jackets[idx] if idx < len(jackets) else None
            items.append(
                {
                    "main_title": main_t,
                    "sub_title": sub_t,
                    "cover_uri": image_to_data_uri(jk, max_side=160, quality=80),
                }
            )
        return {
            "theme": PJSK_THEME,
            "title": title,
            "subtitle": subtitle,
            "tag": tag,
            "mode_label": mode_label,
            "colophon": colophon,
            "options": items,
        }

    @staticmethod
    def build_lyrics_data(
        pairs: list[tuple[str, str]],
        *,
        credit_text: str = "歌词和翻译来自 Moesekai，歌词翻译：雪莹ちゃん",
        options_count: int = 10,
    ) -> dict[str, Any]:
        return {
            "theme": PJSK_THEME,
            "pairs": [{"jp": jp, "zh": zh} for jp, zh in pairs],
            "credit_text": credit_text,
            "options_count": max(1, int(options_count)),
        }

    @staticmethod
    def build_ranking_data(
        game: str,
        rows: list[dict[str, Any]],
        *,
        is_group: bool = False,
        title: str = "",
    ) -> dict[str, Any]:
        label = GAME_LABELS.get(game, game)
        heading = title or f"PJSK {'群' if is_group else ''}{label}排行榜"
        is_wordle = game == "wordle"
        norm_rows = []
        for i, r in enumerate(rows, 1):
            att = int(r.get("attempts") or 0)
            cor = int(r.get("correct_attempts") or 0)
            if is_wordle:
                best = int(r.get("best_guesses") or 0)
                last_val = f"{best}次" if best > 0 else "—"
            else:
                last_val = f"{(cor * 100.0 / att):.1f}%" if att > 0 else "—"
            uid_masked = mask_user_id(r.get("user_id", ""))
            norm_rows.append(
                {
                    "rank": i,
                    "display_name": str(r.get("display_name") or "未知"),
                    "sub_id": f"ID: {uid_masked}" if uid_masked else "",
                    "score": int(r.get("score") or 0),
                    "attempts": att,
                    "correct": cor,
                    "last_val": last_val,
                }
            )
        return {
            "theme": PJSK_THEME,
            "title": heading,
            "scope_label": f"{'本群排行' if is_group else '全服总榜'} · {label}",
            "desc": "按累计积分 · 胜场 · 正确率排序" if not is_wordle else "按积分 · 胜场 · 最佳步数排序",
            "col_attempts": "局数" if is_wordle else "作答",
            "col_correct": "胜场" if is_wordle else "猜中",
            "col_last": "最佳" if is_wordle else "正确率",
            "rows": norm_rows,
            "score_cmd": GAME_SCORE_COMMANDS.get(game, "pjsk分数"),
            "colophon": f"PJSK 娱乐 · {label}排行",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    @staticmethod
    def build_wordle_data(
        rows: list[list[dict[str, Any]]],
        *,
        max_guesses: int = 12,
        reveal_row: Optional[list[dict[str, Any]]] = None,
        server_label: str = "日服",
    ) -> dict[str, Any]:
        return {
            "theme": PJSK_THEME,
            "headers": _WORDLE_HEADERS,
            "rows": rows,
            "max_guesses": max_guesses,
            "remaining": max(0, max_guesses - len(rows)),
            "reveal_row": reveal_row,
            "show_empty_slot": (not reveal_row and len(rows) < max_guesses),
            "server_label": server_label,
        }

    @staticmethod
    def build_help_data(server_label: str = "日服") -> dict[str, Any]:
        return {
            "theme": PJSK_THEME,
            "server_label": server_label,
        }

    @staticmethod
    def build_mode_stats_data(stats: list[dict[str, Any]]) -> dict[str, Any]:
        items = []
        for s in stats:
            tot = int(s["total_attempts"])
            cor = int(s["correct_attempts"])
            acc = (cor * 100.0 / tot) if tot > 0 else 0.0
            level = "high" if acc >= 70 else ("mid" if acc >= 40 else "low")
            items.append(
                {
                    "mode": str(s["mode"]),
                    "total": tot,
                    "correct": cor,
                    "pct": round(min(100.0, max(0.0, acc)), 1),
                    "pct_text": f"{acc:.1f}%",
                    "level": level,
                }
            )
        return {
            "theme": PJSK_THEME,
            "items": items,
        }

    @staticmethod
    def build_all_scores_data(
        player_name: str,
        user_id: str,
        all_scores: dict[str, dict[str, Any]],
        *,
        daily_line: str = "",
    ) -> dict[str, Any]:
        order = ("song", "card", "jacket", "lyrics", "wordle")
        total_score = 0
        total_att = 0
        total_cor = 0
        played_games = 0
        rows = []
        for g in order:
            s = all_scores.get(g) or {}
            sc = int(s.get("score") or 0)
            att = int(s.get("attempts") or 0)
            cor = int(s.get("correct_attempts") or 0)
            rk = int(s.get("rank") or 0)
            total_score += sc
            total_att += att
            total_cor += cor
            if att > 0 or sc > 0:
                played_games += 1
            is_wordle = g == "wordle"
            acc = (cor * 100.0 / att) if att > 0 else 0.0
            if is_wordle:
                best = int(s.get("best_guesses") or 0)
                metric = f"最佳 {best} 次" if best > 0 else "—"
            else:
                metric = f"{acc:.1f}%" if att > 0 else "—"
            level = "high" if acc >= 70 else ("mid" if acc >= 40 else "low")
            rows.append(
                {
                    "label": GAME_LABELS.get(g, g),
                    "score": sc,
                    "ratio": f"{cor} / {att}",
                    "metric": metric,
                    "rank_text": f"#{rk}" if rk > 0 else "未上榜",
                    "ranked": rk > 0,
                    "is_top3": 0 < rk <= 3,
                    "has_bar": (not is_wordle and att > 0),
                    "pct": round(min(100.0, max(0.0, acc)), 1),
                    "level": level,
                }
            )
        overall_acc = f"{(total_cor * 100.0 / total_att):.1f}%" if total_att > 0 else "—"
        masked = mask_user_id(user_id)
        return {
            "theme": PJSK_THEME,
            "title": f"{player_name} 的 PJSK 战绩",
            "player_name": player_name,
            "scope_label": "个人战绩 · 五款汇总",
            "sub_id": f"ID: {masked}" if masked else "",
            "subtitle": "五款 PJSK 娱乐项目共用题库、昵称与统计账号",
            "kpis": [
                {"label": "累计总分", "value": f"{total_score:,}", "sub": "分", "highlight": True},
                {"label": "猜中 / 作答", "value": f"{total_cor} / {total_att}", "sub": "五款合计", "highlight": False},
                {"label": "综合正确率", "value": overall_acc, "sub": "按作答次数计", "highlight": False},
                {"label": "已参与项目", "value": f"{played_games} / 5", "sub": "猜歌/卡/曲绘/歌词/Wordle", "highlight": False},
            ],
            "rows": rows,
            "extra_line": "",
            "daily_line": daily_line,
            "footer_cmds": [
                {"cmd": "猜歌", "desc": "开一局"},
                {"cmd": "猜歌排行榜", "desc": "看榜单"},
                {"cmd": "自定义名称", "desc": "改昵称"},
            ],
            "colophon": "PJSK 娱乐 · 战绩汇总",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    @staticmethod
    def build_single_score_data(
        game: str,
        player_name: str,
        user_id: str,
        stats: dict[str, Any],
        *,
        daily_line: str = "",
    ) -> dict[str, Any]:
        label = GAME_LABELS.get(game, game)
        sc = int(stats.get("score") or 0)
        att = int(stats.get("attempts") or 0)
        cor = int(stats.get("correct_attempts") or 0)
        rk = int(stats.get("rank") or 0)
        rk_txt = f"第 {rk} 名" if rk > 0 else "未上榜"
        extra_line = ""
        if game == "wordle":
            best = int(stats.get("best_guesses") or 0)
            sum_g = int(stats.get("sum_guesses") or 0)
            avg = f"{(sum_g / cor):.1f} 次" if cor > 0 else "—"
            best_txt = f"{best} 次" if best > 0 else "—"
            kpis = [
                {"label": "积分", "value": f"{sc:,}", "sub": "分", "highlight": True},
                {"label": "全局排名", "value": rk_txt, "sub": label, "highlight": False},
                {"label": "胜场 / 总局", "value": f"{cor} / {att}", "sub": "Wordle", "highlight": False},
                {"label": "最佳 / 平均", "value": best_txt, "sub": f"平均 {avg}", "highlight": False},
            ]
        else:
            acc = f"{(cor * 100.0 / att):.1f}%" if att > 0 else "—"
            kpis = [
                {"label": "积分", "value": f"{sc:,}", "sub": "分", "highlight": True},
                {"label": "全局排名", "value": rk_txt, "sub": label, "highlight": False},
                {"label": "猜中 / 作答", "value": f"{cor} / {att}", "sub": "累计", "highlight": False},
                {"label": "正确率", "value": acc, "sub": "累计命中率", "highlight": False},
            ]
            if game == "song":
                cur_st = int(stats.get("correct_streak") or 0)
                max_st = int(stats.get("max_correct_streak") or 0)
                extra_line = f"当前连胜 {cur_st} 局 · 历史最高连胜 {max_st} 局"
        masked = mask_user_id(user_id)
        return {
            "theme": PJSK_THEME,
            "title": f"{player_name} 的{label}战绩",
            "player_name": player_name,
            "scope_label": f"个人战绩 · {label}",
            "sub_id": f"ID: {masked}" if masked else "",
            "subtitle": f"PJSK {label}个人数据",
            "kpis": kpis,
            "rows": [],
            "extra_line": extra_line,
            "daily_line": daily_line,
            "footer_cmds": [
                {"cmd": "pjsk分数", "desc": "五款汇总"},
                {"cmd": f"{label}排行榜", "desc": "看榜单"},
                {"cmd": "自定义名称", "desc": "改昵称"},
            ],
            "colophon": f"PJSK 娱乐 · {label}战绩",
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
