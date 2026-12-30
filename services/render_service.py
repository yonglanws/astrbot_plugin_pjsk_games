"""统一 Pillow / Pilmoji 图片渲染服务：排行榜、选项图、歌词卡片、Wordle 棋盘、帮助卡与模式统计。

特性：
- 线程安全懒加载字体缓存（上限 16），无跨线程竞争。
- Pilmoji 远程 emoji SSL/网络异常降级与 120s 熔断冷却，纯 ASCII/CJK 直接走 PIL。
- 严格释放中间 PIL Image，排行榜自动脱敏 32-hex 官机 openid。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

try:
    from pilmoji import Pilmoji  # type: ignore
except ImportError:  # pragma: no cover
    Pilmoji = None  # type: ignore[assignment]

from .common import GAME_LABELS, has_emoji_or_non_bmp, mask_user_id, sanitize_single_line

_BG_COLOR = (245, 247, 252)
_CARD_BG = (255, 255, 255)
_ACCENT = (58, 130, 246)
_TEXT_MAIN = (30, 35, 45)
_TEXT_MUTED = (108, 117, 132)
_BORDER = (224, 229, 238)

_WORDLE_COLORS = {
    "exact": (46, 160, 67),
    "close": (217, 119, 6),
    "miss": (71, 85, 105),
}
_WORDLE_HEADERS = ("曲名", "上线时间", "书下曲", "分类", "作者", "BPM", "MAS", "APD")
_WORDLE_WIDTHS = (250, 140, 82, 160, 170, 96, 84, 82)


class RenderService:
    def __init__(self, resources_dir: Path, output_dir: Path) -> None:
        self.resources_dir = Path(resources_dir)
        self.output_dir = Path(output_dir)
        self.font_path = self.resources_dir / "font.ttf"
        self._font_cache: OrderedDict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = OrderedDict()
        self._font_lock = threading.Lock()
        self._pilmoji_down_until = 0.0
        self._pilmoji_lock = threading.Lock()

    def clear_fonts(self) -> None:
        with self._font_lock:
            self._font_cache.clear()

    def _get_font(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        sz = max(10, int(size))
        with self._font_lock:
            cached = self._font_cache.get(sz)
            if cached is not None:
                self._font_cache.move_to_end(sz)
                return cached
            try:
                font = ImageFont.truetype(str(self.font_path), sz) if self.font_path.is_file() else ImageFont.load_default()
            except OSError:
                font = ImageFont.load_default()
            if len(self._font_cache) >= 16:
                self._font_cache.popitem(last=False)
            self._font_cache[sz] = font
            return font

    def _pilmoji_allowed(self) -> bool:
        if Pilmoji is None:
            return False
        with self._pilmoji_lock:
            return time.monotonic() >= self._pilmoji_down_until

    def _trip_pilmoji(self) -> None:
        with self._pilmoji_lock:
            self._pilmoji_down_until = time.monotonic() + 120.0

    def _draw_text(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        xy: tuple[float, float],
        text: str,
        font: Any,
        fill: tuple[int, int, int],
    ) -> None:
        clean = sanitize_single_line(text, max_len=120)
        if not clean:
            return
        if has_emoji_or_non_bmp(clean) and self._pilmoji_allowed():
            try:
                with Pilmoji(img) as pm:
                    pm.text((int(xy[0]), int(xy[1])), clean, font=font, fill=fill)
                return
            except Exception:
                self._trip_pilmoji()
        draw.text(xy, clean, font=font, fill=fill)

    def _measure_w(self, draw: ImageDraw.ImageDraw, text: str, font: Any) -> float:
        single = sanitize_single_line(text, max_len=200)
        if not single:
            return 0.0
        try:
            return float(draw.textlength(single, font=font))
        except Exception:
            bb = draw.textbbox((0, 0), single, font=font)
            return float(bb[2] - bb[0])

    def _truncate(self, draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float) -> str:
        s = sanitize_single_line(text, max_len=200)
        if self._measure_w(draw, s, font) <= max_w:
            return s
        ell = "…"
        lo, hi = 0, len(s)
        best = ell
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = s[:mid] + ell
            if self._measure_w(draw, cand, font) <= max_w:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    def _wrap_line(self, draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float) -> list[str]:
        s = sanitize_single_line(text, max_len=200)
        if not s:
            return []
        lines: list[str] = []
        cur = ""
        for ch in s:
            cand = cur + ch
            if cur and self._measure_w(draw, cand, font) > max_w:
                lines.append(cur)
                cur = ch
            else:
                cur = cand
        if cur:
            lines.append(cur)
        return lines

    def _save_image(self, img: Image.Image, prefix: str, *, fmt: str = "JPEG", quality: int = 88) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        ext = "jpg" if fmt.upper() == "JPEG" else "png"
        out = self.output_dir / f"{prefix}_{uuid.uuid4().hex}.{ext}"
        try:
            if fmt.upper() == "JPEG":
                rgb = img.convert("RGB")
                try:
                    rgb.save(str(out), format="JPEG", quality=quality)
                finally:
                    rgb.close()
            else:
                img.save(str(out), format="PNG")
            return out
        finally:
            img.close()

    # ---------- 1. 压缩 / 保存单图 ----------

    def save_round_image_sync(self, image: Image.Image, prefix: str, *, max_side: int = 900) -> Path:
        work = image.convert("RGB")
        try:
            if max(work.size) > max_side:
                work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            return self._save_image(work, prefix, fmt="JPEG", quality=86)
        except Exception:
            work.close()
            raise

    # ---------- 2. 猜歌 / 歌词 选项图（2 列卡片布局，编号+中文/原名+副标题+曲绘） ----------

    def render_song_options_sync(
        self,
        options: list[dict[str, Any]],
        jackets: list[Optional[Image.Image]],
        *,
        title: str = "请发送正确答案编号",
    ) -> Path:
        count = len(options)
        cols = 2
        rows = (count + 1) // 2
        pad = 24
        card_w = 480
        card_h = 104
        gap = 16
        header_h = 68
        w = pad * 2 + cols * card_w + gap
        h = header_h + rows * card_h + max(0, rows - 1) * gap + pad

        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        f_hdr = self._get_font(28)
        f_num = self._get_font(26)
        f_title = self._get_font(22)
        f_sub = self._get_font(17)

        draw.text((pad, 18), f"{title} (1-{count})", font=f_hdr, fill=_TEXT_MAIN)

        thumb_size = 80
        for idx, opt in enumerate(options):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * (card_w + gap)
            y0 = header_h + r * (card_h + gap)
            draw.rounded_rectangle((x0, y0, x0 + card_w, y0 + card_h), radius=14, fill=_CARD_BG, outline=_BORDER, width=2)

            num_text = f"{idx + 1}."
            draw.text((x0 + 16, y0 + 22), num_text, font=f_num, fill=_ACCENT)
            text_x = x0 + 62
            max_tw = card_w - (text_x - x0) - thumb_size - 24

            cn = str(opt.get("cn") or "").strip()
            orig = str(opt.get("title") or "").strip()
            main_t = cn or orig
            # 无译名时副标题展示乐曲分类而非重复原名
            sub_t = orig if (cn and orig and cn != orig) else str(opt.get("category") or "")
            draw.text((text_x, y0 + 20), self._truncate(draw, main_t, f_title, max_tw), font=f_title, fill=_TEXT_MAIN)
            if sub_t:
                draw.text((text_x, y0 + 54), self._truncate(draw, sub_t, f_sub, max_tw), font=f_sub, fill=_TEXT_MUTED)

            jk = jackets[idx] if idx < len(jackets) else None
            jx = x0 + card_w - thumb_size - 12
            jy = y0 + (card_h - thumb_size) // 2
            if jk is not None:
                thumb = jk.copy()
                try:
                    thumb.thumbnail((thumb_size, thumb_size), Image.Resampling.LANCZOS)
                    rgb_t = thumb.convert("RGB")
                    try:
                        img.paste(rgb_t, (jx + (thumb_size - rgb_t.width) // 2, jy + (thumb_size - rgb_t.height) // 2))
                    finally:
                        rgb_t.close()
                finally:
                    thumb.close()
            else:
                draw.rounded_rectangle((jx, jy, jx + thumb_size, jy + thumb_size), radius=8, fill=(226, 232, 240))
                draw.text((jx + 26, jy + 26), "?", font=f_num, fill=_TEXT_MUTED)

        return self._save_image(img, "song_options", fmt="JPEG", quality=86)

    # ---------- 3. 歌词卡片（严格按 1.35x 行高排版，杜绝 CJK 裁切/重叠） ----------

    def render_lyrics_card_sync(self, pairs: list[tuple[str, str]]) -> Path:
        pad = 36
        img_w = 780
        inner_w = img_w - pad * 2
        f_hdr = self._get_font(24)
        f_jp = self._get_font(26)
        f_zh = self._get_font(22)
        jp_lh = 36
        zh_lh = 31
        pair_gap = 18

        # 预测量高度
        probe = Image.new("RGB", (img_w, 100), _BG_COLOR)
        pd = ImageDraw.Draw(probe)
        layout: list[tuple[list[str], list[str]]] = []
        total_h = 80 + pad
        try:
            for jp, zh in pairs:
                jlines = self._wrap_line(pd, jp, f_jp, inner_w)
                zlines = self._wrap_line(pd, zh, f_zh, inner_w) if zh else []
                layout.append((jlines, zlines))
                total_h += len(jlines) * jp_lh + len(zlines) * zh_lh + pair_gap
        finally:
            probe.close()

        img = Image.new("RGB", (img_w, max(220, total_h)), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        draw.text((pad, 24), "根据以下歌词猜曲目", font=f_hdr, fill=_ACCENT)
        draw.line((pad, 62, img_w - pad, 62), fill=_BORDER, width=2)

        y = 82
        for jlines, zlines in layout:
            for ln in jlines:
                draw.text((pad, y), ln, font=f_jp, fill=_TEXT_MAIN)
                y += jp_lh
            for ln in zlines:
                draw.text((pad, y), ln, font=f_zh, fill=_TEXT_MUTED)
                y += zh_lh
            y += pair_gap
        return self._save_image(img, "lyrics", fmt="JPEG", quality=88)

    # ---------- 4. 统一排行榜 ----------

    def render_ranking_sync(
        self,
        game: str,
        rows: list[dict[str, Any]],
        *,
        title: str = "",
        is_group: bool = False,
    ) -> Path:
        label = GAME_LABELS.get(game, game)
        heading = title or f"PJSK {'群' if is_group else ''}{label}排行榜"
        w = 980
        pad = 28
        header_h = 112
        row_h = 62
        foot_h = 36
        h = header_h + max(1, len(rows)) * row_h + foot_h

        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        f_title = self._get_font(34)
        f_hdr = self._get_font(20)
        f_row = self._get_font(22)
        f_small = self._get_font(16)

        draw.rectangle((0, 0, w, 74), fill=_ACCENT)
        self._draw_text(img, draw, (pad, 18), heading, f_title, (255, 255, 255))

        col_x = (pad, 110, 480, 620, 760, 875)
        headers = ("排名", "玩家", "积分", "次数", "胜场/猜中", "最佳/正确率")
        for cx, ht in zip(col_x, headers):
            draw.text((cx, 82), ht, font=f_hdr, fill=_TEXT_MUTED)

        if not rows:
            draw.text((pad, header_h + 16), "暂无上榜记录", font=f_row, fill=_TEXT_MUTED)
        else:
            for i, r in enumerate(rows):
                y = header_h + i * row_h
                bg = _CARD_BG if i % 2 == 0 else (249, 250, 253)
                draw.rounded_rectangle((pad - 8, y, w - pad + 8, y + row_h - 6), radius=10, fill=bg, outline=_BORDER, width=1)
                rank_s = {0: "🥇 1", 1: "🥈 2", 2: "🥉 3"}.get(i, f"#{i + 1}")
                self._draw_text(img, draw, (col_x[0], y + 14), rank_s, f_row, _TEXT_MAIN)

                name = self._truncate(draw, str(r.get("display_name") or "未知"), f_row, 310)
                self._draw_text(img, draw, (col_x[1], y + 14), name, f_row, _TEXT_MAIN)
                id_tag = mask_user_id(r.get("user_id", ""))
                badge = " · 未绑QQ" if r.get("is_unbound_official") else ""
                draw.text((col_x[1], y + 39), f"ID: {id_tag}{badge}", font=f_small, fill=_TEXT_MUTED)

                draw.text((col_x[2], y + 14), str(int(r.get("score") or 0)), font=f_row, fill=_ACCENT)
                att = int(r.get("attempts") or 0)
                cor = int(r.get("correct_attempts") or 0)
                draw.text((col_x[3], y + 14), str(att), font=f_row, fill=_TEXT_MAIN)
                draw.text((col_x[4], y + 14), str(cor), font=f_row, fill=_TEXT_MAIN)
                if game == "wordle":
                    best = int(r.get("best_guesses") or 0)
                    last_col = f"{best}步" if best > 0 else "—"
                else:
                    last_col = f"{(cor * 100.0 / att):.1f}%" if att > 0 else "—"
                draw.text((col_x[5], y + 14), last_col, font=f_row, fill=_TEXT_MAIN)

        return self._save_image(img, f"rank_{game}", fmt="JPEG", quality=88)

    # ---------- 5. Wordle 棋盘 ----------

    def render_wordle_board_sync(
        self,
        rows: list[list[dict[str, Any]]],
        *,
        max_guesses: int = 12,
        reveal_row: Optional[list[dict[str, Any]]] = None,
        server_label: str = "日服",
    ) -> Path:
        pad = 20
        gap = 6
        hdr_h = 46
        title_h = 56
        row_h = 58
        disp_rows = list(rows)
        total_slots = max(len(disp_rows), min(max_guesses, len(disp_rows) + (1 if not reveal_row else 0)))
        if reveal_row:
            total_slots = len(disp_rows) + 1
        table_w = sum(_WORDLE_WIDTHS) + gap * (len(_WORDLE_WIDTHS) - 1)
        w = pad * 2 + table_w
        h = title_h + hdr_h + max(1, total_slots) * (row_h + gap) + pad

        img = Image.new("RGB", (w, h), (15, 23, 42))
        draw = ImageDraw.Draw(img)
        f_title = self._get_font(26)
        f_hdr = self._get_font(18)
        f_cell = self._get_font(18)

        draw.text((pad, 14), f"PJSK Wordle · {server_label} ({len(rows)}/{max_guesses})", font=f_title, fill=(241, 245, 249))

        x = pad
        for label, cw in zip(_WORDLE_HEADERS, _WORDLE_WIDTHS):
            draw.rounded_rectangle((x, title_h, x + cw, title_h + hdr_h - 6), radius=6, fill=(30, 41, 59))
            tw = self._measure_w(draw, label, f_hdr)
            draw.text((x + (cw - tw) / 2, title_h + 10), label, font=f_hdr, fill=(203, 213, 225))
            x += cw + gap

        def _draw_row(row_cells: list[dict[str, Any]], ry: int, *, is_reveal: bool = False) -> None:
            cx = pad
            for cell, cw in zip(row_cells, _WORDLE_WIDTHS):
                color = (37, 99, 235) if is_reveal else _WORDLE_COLORS.get(str(cell.get("status")), _WORDLE_COLORS["miss"])
                draw.rounded_rectangle((cx, ry, cx + cw, ry + row_h), radius=8, fill=color)
                txt = str(cell.get("value") or "")
                arrow = str(cell.get("arrow") or "")
                full = f"{txt}{arrow}"
                fitted = self._truncate(draw, full, f_cell, cw - 12)
                tw = self._measure_w(draw, fitted, f_cell)
                draw.text((cx + (cw - tw) / 2, ry + 18), fitted, font=f_cell, fill=(255, 255, 255))
                cx += cw + gap

        y = title_h + hdr_h
        for r in disp_rows:
            _draw_row(r, y)
            y += row_h + gap
        if reveal_row:
            _draw_row(reveal_row, y, is_reveal=True)
        elif len(disp_rows) < total_slots:
            cx = pad
            for cw in _WORDLE_WIDTHS:
                draw.rounded_rectangle((cx, y, cx + cw, y + row_h), radius=8, outline=(51, 65, 85), width=2)
                cx += cw + gap

        return self._save_image(img, "wordle_board", fmt="JPEG", quality=88)

    # ---------- 6. 统一帮助图 ----------

    def render_help_sync(self, current_server_label: str = "日服") -> Path:
        w = 900
        lines = [
            ("PJSK 五合一娱乐插件", 34, _ACCENT),
            (f"当前会话题库：{current_server_label}（五款游戏共用同一题库与战绩库）", 20, _TEXT_MUTED),
            ("", 12, _TEXT_MUTED),
            ("【开始游戏】（全部支持 / 前缀）", 24, _TEXT_MAIN),
            ("• 猜歌 / pjsk猜歌 / 2倍速猜歌 / 倒放猜歌 / 随机猜歌 / 自动猜歌", 20, _TEXT_MAIN),
            ("• 猜卡面 / 猜卡 / gc / 自动猜卡面", 20, _TEXT_MAIN),
            ("• 猜曲绘 / 猜封面 / 自动猜曲绘", 20, _TEXT_MAIN),
            ("• 歌词猜曲 / 猜歌词 / 自动歌词猜曲", 20, _TEXT_MAIN),
            ("• wordle / 自动wordle", 20, _TEXT_MAIN),
            ("", 10, _TEXT_MUTED),
            ("【局内操作】", 24, _TEXT_MAIN),
            ("• 猜歌与歌词猜曲均支持输入编号或直接输入歌名/别名作答", 20, _TEXT_MAIN),
            ("• 发送「退出本局」结束本局（仅发起者或管理员）；「退出自动模式」停续局", 20, _TEXT_MAIN),
            ("• QQ 官方机器人群聊需 @机器人 作答", 20, _TEXT_MUTED),
            ("", 10, _TEXT_MUTED),
            ("【题库 / 分数 / 排行榜 / 账号】", 24, _TEXT_MAIN),
            ("• 切换国服题库 / 切换日服题库（五款游戏同步生效）", 20, _TEXT_MAIN),
            ("• pjsk分数（总览）或 猜歌/猜卡面/猜曲绘/歌词猜曲/wordle分数", 20, _TEXT_MAIN),
            ("• 猜歌/猜卡面/猜曲绘/歌词猜曲/wordle排行榜（猜歌/wordle 支持群榜）", 20, _TEXT_MAIN),
            ("• 自定义名称 [昵称]（所有排行榜共用）", 20, _TEXT_MAIN),
            ("• QQ 官机绑定请使用中央命令：/绑定QQ、/验证QQ、/解绑QQ", 20, _TEXT_MUTED),
        ]
        pad = 36
        h = 90 + sum(sz + 14 for _, sz, _ in lines)
        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        y = 32
        for text, sz, col in lines:
            if text:
                draw.text((pad, y), text, font=self._get_font(sz), fill=col)
            y += sz + 14
        return self._save_image(img, "pjsk_help", fmt="JPEG", quality=88)

    # ---------- 7. 猜歌题型统计图 ----------

    def render_mode_stats_sync(self, stats: list[dict[str, Any]]) -> Path:
        w = 720
        pad = 32
        h = 120 + max(1, len(stats)) * 54
        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        draw.text((pad, 24), "PJSK 猜歌题型正确率统计", font=self._get_font(28), fill=_ACCENT)
        y = 84
        if not stats:
            draw.text((pad, y), "暂无题型统计数据", font=self._get_font(22), fill=_TEXT_MUTED)
        else:
            f_row = self._get_font(22)
            for s in stats:
                tot = int(s["total_attempts"])
                cor = int(s["correct_attempts"])
                acc = (cor * 100.0 / tot) if tot > 0 else 0.0
                draw.rounded_rectangle((pad, y, w - pad, y + 44), radius=8, fill=_CARD_BG, outline=_BORDER)
                draw.text((pad + 16, y + 10), f"{s['mode']}", font=f_row, fill=_TEXT_MAIN)
                draw.text((340, y + 10), f"{cor}/{tot} ({acc:.1f}%)", font=f_row, fill=_ACCENT)
                y += 54
        return self._save_image(img, "mode_stats", fmt="JPEG", quality=88)
