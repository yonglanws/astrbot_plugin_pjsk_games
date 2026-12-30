"""统一 Pillow / Pilmoji 图片渲染服务：排行榜、选项图、歌词卡片、Wordle 棋盘、帮助卡与模式统计。

特性：
- 线程安全懒加载字体缓存（上限 16），无跨线程竞争。
- Pilmoji 远程 emoji SSL/网络异常降级与 120s 熔断冷却，纯 ASCII/CJK 直接走 PIL。
- 严格释放中间 PIL Image，排行榜自动脱敏 32-hex 官机 openid。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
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
    "exact": (34, 150, 74),
    "close": (217, 119, 6),
    "miss": (71, 85, 105),
}
_WORDLE_LEGEND = (
    ((34, 150, 74), "完全一致"),
    ((217, 119, 6), "接近 (±阈值)"),
    ((71, 85, 105), "不同"),
)
_WORDLE_HEADERS = ("曲名", "上线时间", "书下曲", "分类", "作者", "BPM", "MAS", "APD")
_WORDLE_WIDTHS = (260, 146, 82, 200, 176, 98, 86, 82)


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

    # ---------- 2. 猜歌 / 歌词 选项图（2 列卡片布局，编号+中文/原名+副标题+圆角曲绘） ----------

    def _rounded_thumb(self, image: Image.Image, size: int, radius: int = 10) -> Image.Image:
        work = image.copy()
        try:
            work.thumbnail((size, size), Image.Resampling.LANCZOS)
            w, h = work.size
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            sq = work.crop((left, top, left + side, top + side)) if w != h else work.copy()
        finally:
            work.close()
        try:
            resized = sq.resize((size, size), Image.Resampling.LANCZOS)
        finally:
            sq.close()
        try:
            rgba = resized.convert("RGBA")
        finally:
            resized.close()
        mask = Image.new("L", (size, size), 0)
        try:
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), radius=radius, fill=255)
            out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            out.paste(rgba, (0, 0))
            out.putalpha(mask)
            return out
        finally:
            rgba.close()
            mask.close()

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
        card_w = 500
        card_h = 114
        gap = 16
        header_h = 72
        w = pad * 2 + cols * card_w + gap
        h = header_h + rows * card_h + max(0, rows - 1) * gap + pad

        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        f_hdr = self._get_font(28)
        f_hdr_sub = self._get_font(18)
        f_num = self._get_font(26)
        f_title = self._get_font(22)
        f_sub = self._get_font(17)

        draw.text((pad, 20), f"{title} (1-{count})", font=f_hdr, fill=_TEXT_MAIN)
        hint_t = "可发送编号或直接发歌名作答"
        hint_w = self._measure_w(draw, hint_t, f_hdr_sub)
        draw.text((w - pad - hint_w, 28), hint_t, font=f_hdr_sub, fill=_TEXT_MUTED)

        thumb_size = 86
        for idx, opt in enumerate(options):
            r = idx // cols
            c = idx % cols
            x0 = pad + c * (card_w + gap)
            y0 = header_h + r * (card_h + gap)
            draw.rounded_rectangle((x0, y0, x0 + card_w, y0 + card_h), radius=14, fill=_CARD_BG, outline=_BORDER, width=2)

            jx = x0 + card_w - thumb_size - 14
            jy = y0 + (card_h - thumb_size) // 2
            num_x = x0 + 16
            text_x = x0 + 70
            max_tw = max(100, jx - text_x - 14)

            cn = str(opt.get("cn") or "").strip()
            orig = str(opt.get("title") or "").strip()
            main_t = cn or orig
            # 无译名时副标题展示乐曲分类而非重复原名
            sub_t = orig if (cn and orig and cn != orig) else str(opt.get("category") or "")

            t_lines = self._wrap_line(draw, main_t, f_title, max_tw)
            if len(t_lines) > 2:
                t_lines = [t_lines[0], self._truncate(draw, "".join(t_lines[1:]), f_title, max_tw)]
            elif len(t_lines) == 2 and self._measure_w(draw, t_lines[1], f_title) > max_tw:
                t_lines[1] = self._truncate(draw, t_lines[1], f_title, max_tw)
            t_lh = 29
            block_h = len(t_lines) * t_lh + (24 if sub_t else 0)
            ty = y0 + max(12, (card_h - block_h) // 2)

            draw.text((num_x, ty - 1), f"{idx + 1}.", font=f_num, fill=_ACCENT)
            for li, ln in enumerate(t_lines):
                draw.text((text_x, ty + li * t_lh), ln, font=f_title, fill=_TEXT_MAIN)
            if sub_t:
                draw.text((text_x, ty + len(t_lines) * t_lh + 3), self._truncate(draw, sub_t, f_sub, max_tw), font=f_sub, fill=_TEXT_MUTED)

            jk = jackets[idx] if idx < len(jackets) else None
            if jk is not None:
                try:
                    rounded = self._rounded_thumb(jk, thumb_size, radius=10)
                    try:
                        img.paste(rounded, (jx, jy), rounded)
                    finally:
                        rounded.close()
                except Exception:
                    jk = None
            if jk is None:
                draw.rounded_rectangle((jx, jy, jx + thumb_size, jy + thumb_size), radius=10, fill=(226, 232, 240))
                draw.text((jx + thumb_size // 2, jy + thumb_size // 2), "?", font=f_num, fill=_TEXT_MUTED, anchor="mm")

        return self._save_image(img, "song_options", fmt="JPEG", quality=86)

    # ---------- 3. 歌词卡片（卡片容器+左侧强调条+严格行高排版） ----------

    def render_lyrics_card_sync(
        self,
        pairs: list[tuple[str, str]],
        *,
        credit_text: str = "歌词和翻译来自 Moesekai，歌词翻译：雪莹ちゃん",
    ) -> Path:
        outer_pad = 24
        card_pad = 28
        img_w = 820
        inner_w = img_w - outer_pad * 2 - card_pad * 2 - 14
        f_hdr = self._get_font(26)
        f_hint = self._get_font(17)
        f_jp = self._get_font(26)
        f_zh = self._get_font(21)
        jp_lh = 36
        zh_lh = 30
        pair_gap = 22

        probe = Image.new("RGB", (img_w, 100), _BG_COLOR)
        pd = ImageDraw.Draw(probe)
        layout: list[tuple[list[str], list[str]]] = []
        content_h = 0
        try:
            for i, (jp, zh) in enumerate(pairs):
                jlines = self._wrap_line(pd, jp, f_jp, inner_w)
                zlines = self._wrap_line(pd, zh, f_zh, inner_w) if zh else []
                layout.append((jlines, zlines))
                content_h += len(jlines) * jp_lh + len(zlines) * zh_lh
                if i < len(pairs) - 1:
                    content_h += pair_gap
        finally:
            probe.close()

        card_top = outer_pad
        credit_h = 38 if credit_text else 0
        card_h = 84 + content_h + credit_h + 54
        img_h = max(260, outer_pad * 2 + card_h)
        img = Image.new("RGB", (img_w, img_h), _BG_COLOR)
        draw = ImageDraw.Draw(img)

        draw.rounded_rectangle(
            (outer_pad, card_top, img_w - outer_pad, card_top + card_h),
            radius=18,
            fill=_CARD_BG,
            outline=_BORDER,
            width=2,
        )
        draw.rounded_rectangle(
            (outer_pad, card_top, outer_pad + 8, card_top + card_h),
            radius=4,
            fill=_ACCENT,
        )

        x_text = outer_pad + card_pad + 10
        draw.text((x_text, card_top + 24), "歌词猜曲", font=f_hdr, fill=_ACCENT)
        draw.line((x_text, card_top + 66, img_w - outer_pad - card_pad, card_top + 66), fill=_BORDER, width=2)

        y = card_top + 86
        for i, (jlines, zlines) in enumerate(layout):
            for ln in jlines:
                draw.text((x_text, y), ln, font=f_jp, fill=_TEXT_MAIN)
                y += jp_lh
            for ln in zlines:
                draw.text((x_text, y), ln, font=f_zh, fill=_TEXT_MUTED)
                y += zh_lh
            if i < len(layout) - 1:
                div_y = y + pair_gap // 2 - 2
                draw.line((x_text, div_y, img_w - outer_pad - card_pad, div_y), fill=(238, 242, 248), width=1)
                y += pair_gap

        if credit_text:
            draw.rounded_rectangle(
                (x_text, card_top + card_h - 76, img_w - outer_pad - card_pad, card_top + card_h - 44),
                radius=6,
                fill=(233, 244, 250),
            )
            draw.text((x_text + 12, card_top + card_h - 68), credit_text, font=self._get_font(15), fill=(10, 93, 137))

        hint = "请结合选项图发送编号或歌名作答"
        hw = self._measure_w(draw, hint, f_hint)
        draw.text((img_w - outer_pad - card_pad - hw, card_top + card_h - 32), hint, font=f_hint, fill=_TEXT_MUTED)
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
        w = 1040
        pad = 32
        header_h = 120
        row_h = 66
        foot_h = 46
        h = header_h + max(1, len(rows)) * row_h + foot_h

        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        f_title = self._get_font(34)
        f_sub = self._get_font(18)
        f_hdr = self._get_font(20)
        f_row = self._get_font(22)
        f_small = self._get_font(16)

        draw.rectangle((0, 0, w, 76), fill=_ACCENT)
        self._draw_text(img, draw, (pad, 19), heading, f_title, (255, 255, 255))
        tag = f"TOP {len(rows)}" if rows else "暂无记录"
        tag_w = self._measure_w(draw, tag, f_sub)
        draw.text((w - pad - tag_w, 29), tag, font=f_sub, fill=(219, 234, 254))

        col_x = (pad + 4, 126, 515, 650, 785, 915)
        if game == "wordle":
            headers = ("排名", "玩家", "积分", "局数", "胜场", "最佳")
        else:
            headers = ("排名", "玩家", "积分", "作答", "猜中", "正确率")
        for cx, ht in zip(col_x, headers):
            draw.text((cx, 88), ht, font=f_hdr, fill=_TEXT_MUTED)

        medal_tints = ((255, 250, 235), (244, 247, 252), (252, 244, 237))
        if not rows:
            draw.rounded_rectangle((pad - 6, header_h, w - pad + 6, header_h + row_h - 6), radius=12, fill=_CARD_BG, outline=_BORDER, width=1)
            msg = "暂无上榜记录，快来玩一局吧！"
            mw = self._measure_w(draw, msg, f_row)
            draw.text(((w - mw) / 2, header_h + 18), msg, font=f_row, fill=_TEXT_MUTED)
        else:
            for i, r in enumerate(rows):
                y = header_h + i * row_h
                bg = medal_tints[i] if i < 3 else (_CARD_BG if i % 2 == 0 else (249, 250, 253))
                draw.rounded_rectangle((pad - 6, y, w - pad + 6, y + row_h - 6), radius=10, fill=bg, outline=_BORDER, width=1)
                rank_s = {0: "🥇 1", 1: "🥈 2", 2: "🥉 3"}.get(i, f"#{i + 1}")
                self._draw_text(img, draw, (col_x[0], y + 16), rank_s, f_row, _TEXT_MAIN)

                name = self._truncate(draw, str(r.get("display_name") or "未知"), f_row, 355)
                self._draw_text(img, draw, (col_x[1], y + 11), name, f_row, _TEXT_MAIN)
                id_tag = mask_user_id(r.get("user_id", ""))
                draw.text((col_x[1], y + 38), f"ID: {id_tag}", font=f_small, fill=_TEXT_MUTED)

                draw.text((col_x[2], y + 16), str(int(r.get("score") or 0)), font=f_row, fill=_ACCENT)
                att = int(r.get("attempts") or 0)
                cor = int(r.get("correct_attempts") or 0)
                draw.text((col_x[3], y + 16), str(att), font=f_row, fill=_TEXT_MAIN)
                draw.text((col_x[4], y + 16), str(cor), font=f_row, fill=_TEXT_MAIN)
                if game == "wordle":
                    best = int(r.get("best_guesses") or 0)
                    last_col = f"{best}步" if best > 0 else "—"
                else:
                    last_col = f"{(cor * 100.0 / att):.1f}%" if att > 0 else "—"
                draw.text((col_x[5], y + 16), last_col, font=f_row, fill=_TEXT_MAIN)

        foot = f"更新于 {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        fw = self._measure_w(draw, foot, f_small)
        draw.text(((w - fw) / 2, h - 28), foot, font=f_small, fill=_TEXT_MUTED)
        return self._save_image(img, f"rank_{game}", fmt="JPEG", quality=88)

    # ---------- 5. Wordle 棋盘（含图例与箭头说明） ----------

    def render_wordle_board_sync(
        self,
        rows: list[list[dict[str, Any]]],
        *,
        max_guesses: int = 12,
        reveal_row: Optional[list[dict[str, Any]]] = None,
        server_label: str = "日服",
    ) -> Path:
        pad = 22
        gap = 6
        title_h = 56
        hdr_h = 46
        row_h = 58
        legend_h = 44
        disp_rows = list(rows)
        total_slots = max(len(disp_rows), min(max_guesses, len(disp_rows) + (1 if not reveal_row else 0)))
        if reveal_row:
            total_slots = len(disp_rows) + 1
        table_w = sum(_WORDLE_WIDTHS) + gap * (len(_WORDLE_WIDTHS) - 1)
        w = pad * 2 + table_w
        h = title_h + hdr_h + max(1, total_slots) * (row_h + gap) + legend_h + pad

        img = Image.new("RGB", (w, h), (15, 23, 42))
        draw = ImageDraw.Draw(img)
        f_title = self._get_font(26)
        f_sub = self._get_font(17)
        f_hdr = self._get_font(18)
        f_cell = self._get_font(18)
        f_leg = self._get_font(16)

        draw.text((pad, 14), f"PJSK Wordle · {server_label} ({len(rows)}/{max_guesses})", font=f_title, fill=(241, 245, 249))
        right_tip = "本局已揭晓" if reveal_row else f"剩余 {max(0, max_guesses - len(rows))} 次机会"
        rtw = self._measure_w(draw, right_tip, f_sub)
        draw.text((w - pad - rtw, 21), right_tip, font=f_sub, fill=(148, 163, 184))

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
                full = f"{txt} {arrow}" if arrow else txt
                fitted = self._truncate(draw, full, f_cell, cw - 18)
                tw = self._measure_w(draw, fitted, f_cell)
                draw.text((cx + (cw - tw) / 2, ry + 18), fitted, font=f_cell, fill=(255, 255, 255))
                cx += cw + gap

        y = title_h + hdr_h
        for r in disp_rows:
            _draw_row(r, y)
            y += row_h + gap
        if reveal_row:
            _draw_row(reveal_row, y, is_reveal=True)
            y += row_h + gap
        elif len(disp_rows) < total_slots:
            cx = pad
            for cw in _WORDLE_WIDTHS:
                draw.rounded_rectangle((cx, y, cx + cw, y + row_h), radius=8, outline=(51, 65, 85), width=2)
                cx += cw + gap
            y += row_h + gap

        # 底部图例与操作提示
        lx = pad
        ly = y + 10
        for color, lbl in _WORDLE_LEGEND:
            draw.rounded_rectangle((lx, ly + 2, lx + 18, ly + 20), radius=4, fill=color)
            draw.text((lx + 25, ly), lbl, font=f_leg, fill=(203, 213, 225))
            lx += int(self._measure_w(draw, lbl, f_leg)) + 44
        arrow_leg = "↑ 目标更大/更晚    ↓ 目标更小/更早"
        draw.text((lx, ly), arrow_leg, font=f_leg, fill=(148, 163, 184))
        if reveal_row:
            draw.rounded_rectangle((w - pad - 104, ly - 1, w - pad, ly + 23), radius=6, fill=(37, 99, 235))
            tag_t = "蓝框=答案"
            tw = self._measure_w(draw, tag_t, f_leg)
            draw.text((w - pad - 104 + (104 - tw) / 2, ly + 1), tag_t, font=f_leg, fill=(255, 255, 255))
        else:
            op_tip = "发送歌名/别名继续猜测，或「退出本局」结束"
            ow = self._measure_w(draw, op_tip, f_leg)
            draw.text((w - pad - ow, ly), op_tip, font=f_leg, fill=(148, 163, 184))

        return self._save_image(img, "wordle_board", fmt="JPEG", quality=88)

    # ---------- 6. 统一帮助图（分组卡片式排版） ----------

    def render_help_sync(self, current_server_label: str = "日服") -> Path:
        w = 920
        pad = 28
        sections = [
            (
                "开始游戏（全部支持 / 前缀）",
                (
                    "• 猜歌 / 猜歌 2倍速 / 猜歌 倒放 / 猜歌 随机 / 自动猜歌（含自动随机）",
                    "• 猜卡面 / 猜卡 / gc / 自动猜卡面",
                    "• 猜曲绘 / 猜封面 / 自动猜曲绘",
                    "• 歌词猜曲 / 猜歌词 / 自动歌词猜曲",
                    "• wordle / 自动wordle",
                ),
            ),
            (
                "局内操作",
                (
                    "• 猜歌与歌词猜曲均支持输入编号或直接发歌名/别名作答",
                    "• 发送「退出本局」结束本局（发起者/管理员）；「退出自动模式」停续局",
                    "• QQ 官方机器人群聊需 @机器人 作答",
                ),
            ),
            (
                "题库 / 分数 / 排行榜",
                (
                    "• 切换国服题库 / 切换日服题库（五款游戏同步生效）",
                    "• pjsk分数（总览）或 猜歌/猜卡面/猜曲绘/歌词猜曲/wordle分数",
                    "• 猜歌/猜卡面/猜曲绘/歌词猜曲/wordle排行榜（猜歌/wordle 支持群榜）",
                    "• 查看统计（猜歌题型正确率）/ 自定义名称 [昵称]（五款排行榜共用）",
                ),
            ),
        ]
        f_title = self._get_font(32)
        f_sub = self._get_font(19)
        f_sec = self._get_font(22)
        f_item = self._get_font(19)

        sec_heights = [54 + len(items) * 32 + 18 for _, items in sections]
        h = 98 + sum(sec_heights) + len(sections) * 16 + pad
        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)

        draw.rectangle((0, 0, w, 78), fill=_ACCENT)
        draw.text((pad, 19), "PJSK 五合一娱乐指南", font=f_title, fill=(255, 255, 255))
        srv_tip = f"当前题库：{current_server_label}"
        sw = self._measure_w(draw, srv_tip, f_sub)
        draw.text((w - pad - sw, 28), srv_tip, font=f_sub, fill=(219, 234, 254))

        y = 96
        for (sec_title, items), sh in zip(sections, sec_heights):
            draw.rounded_rectangle((pad, y, w - pad, y + sh), radius=14, fill=_CARD_BG, outline=_BORDER, width=2)
            draw.rounded_rectangle((pad + 18, y + 18, pad + 24, y + 44), radius=3, fill=_ACCENT)
            draw.text((pad + 34, y + 16), sec_title, font=f_sec, fill=_TEXT_MAIN)
            iy = y + 54
            for line in items:
                draw.text((pad + 26, iy), line, font=f_item, fill=_TEXT_MUTED)
                iy += 32
            y += sh + 16

        return self._save_image(img, "pjsk_help", fmt="JPEG", quality=88)

    # ---------- 7. 猜歌题型统计图（含彩色进度条） ----------

    def render_mode_stats_sync(self, stats: list[dict[str, Any]]) -> Path:
        w = 780
        pad = 30
        row_h = 68
        h = 112 + max(1, len(stats)) * (row_h + 10) + 20
        img = Image.new("RGB", (w, h), _BG_COLOR)
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 0, w, 72), fill=_ACCENT)
        draw.text((pad, 20), "PJSK 猜歌题型正确率统计", font=self._get_font(28), fill=(255, 255, 255))

        y = 92
        if not stats:
            draw.rounded_rectangle((pad, y, w - pad, y + 58), radius=12, fill=_CARD_BG, outline=_BORDER, width=2)
            draw.text((pad + 20, y + 16), "暂无题型统计数据，快去猜一首吧！", font=self._get_font(22), fill=_TEXT_MUTED)
        else:
            f_mode = self._get_font(22)
            f_val = self._get_font(20)
            bar_x = pad + 18
            bar_w = w - pad * 2 - 36
            for s in stats:
                tot = int(s["total_attempts"])
                cor = int(s["correct_attempts"])
                acc = (cor * 100.0 / tot) if tot > 0 else 0.0
                bar_color = (34, 150, 74) if acc >= 70 else ((217, 119, 6) if acc >= 40 else (225, 29, 72))

                draw.rounded_rectangle((pad, y, w - pad, y + row_h), radius=12, fill=_CARD_BG, outline=_BORDER, width=2)
                draw.text((bar_x, y + 10), f"{s['mode']}", font=f_mode, fill=_TEXT_MAIN)
                val_txt = f"{acc:.1f}%  ({cor}/{tot})"
                vw = self._measure_w(draw, val_txt, f_val)
                draw.text((w - pad - 18 - vw, y + 12), val_txt, font=f_val, fill=bar_color)

                by0 = y + 46
                draw.rounded_rectangle((bar_x, by0, bar_x + bar_w, by0 + 10), radius=5, fill=(226, 232, 240))
                fill_w = max(10, int(bar_w * min(100.0, max(0.0, acc)) / 100.0)) if acc > 0 else 0
                if fill_w > 0:
                    draw.rounded_rectangle((bar_x, by0, bar_x + fill_w, by0 + 10), radius=5, fill=bar_color)
                y += row_h + 10
        return self._save_image(img, "mode_stats", fmt="JPEG", quality=88)
