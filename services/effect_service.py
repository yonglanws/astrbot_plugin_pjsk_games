"""统一图片处理效果服务（猜卡面 / 猜曲绘共用）。

先将大图缩至 max_side=900 再执行模糊/分块/切割，显著降低 CPU 占用，
并严格关闭中间 PIL Image，消除内存泄漏。
"""

from __future__ import annotations

import random
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageStat

DEFAULT_CARD_EFFECTS: dict[str, dict[str, Any]] = {
    "light_blur": {"enabled": False, "difficulty": 1, "blur_radius": 30},
    "heavy_blur": {"enabled": True, "difficulty": 2, "blur_radius": 60},
    "shuffle_blocks_easy": {"enabled": True, "difficulty": 1, "block_size": 150},
    "shuffle_blocks_hard": {"enabled": True, "difficulty": 3, "block_size": 95},
    "horizontal_slice": {"enabled": False, "difficulty": 1, "slice_count": 40},
    "vertical_slice": {"enabled": False, "difficulty": 1, "slice_count": 58},
    "crop_area": {"enabled": True, "difficulty": 2, "crop_ratio": 0.3},
    "two_strips": {"enabled": True, "difficulty": 2},
    "three_strips": {"enabled": False, "difficulty": 2},
}

DEFAULT_JACKET_EFFECTS: dict[str, dict[str, Any]] = {
    "blur": {"enabled": True, "difficulty": 1, "blur_radius": 35},
    "random_crop": {"enabled": True, "difficulty": 1, "crop_ratio": 0.3},
    "shuffle_blocks_easy": {"enabled": True, "difficulty": 1, "block_size": 70},
    "shuffle_blocks_hard": {"enabled": True, "difficulty": 3, "block_size": 40},
}

EFFECT_LABELS = {
    "none": "无效果",
    "light_blur": "轻度模糊",
    "heavy_blur": "重度模糊",
    "blur": "模糊",
    "shuffle_blocks_easy": "分块打乱(简易)",
    "shuffle_blocks_hard": "分块打乱(困难)",
    "horizontal_slice": "横向切割",
    "vertical_slice": "纵向切割",
    "crop_area": "截取区域",
    "random_crop": "随机裁切",
    "two_strips": "两长条截取",
    "three_strips": "三长条截取",
}


def _safe_int(val: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        n = default
    return max(min_val, min(max_val, n))


def _safe_float(val: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        n = default
    return max(min_val, min(max_val, n))


def _prepare_rgb(img: Image.Image, max_side: int = 900) -> Image.Image:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        resized = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        rgb.close()
        return resized
    return rgb


def _pick_non_blank_crop(img: Image.Image, crop_w: int, crop_h: int) -> Image.Image:
    w, h = img.size
    max_x = max(0, w - crop_w)
    max_y = max(0, h - crop_h)
    best: Optional[Image.Image] = None
    best_var = -1.0
    # 采样 4 次挑信息量更高（非纯色角落）的区域
    for _ in range(4):
        x = random.randint(0, max_x) if max_x > 0 else 0
        y = random.randint(0, max_y) if max_y > 0 else 0
        cand = img.crop((x, y, x + crop_w, y + crop_h))
        stat = ImageStat.Stat(cand.convert("L"))
        var = float(stat.stddev[0]) if stat.stddev else 0.0
        if var > best_var:
            if best is not None:
                best.close()
            best = cand
            best_var = var
        else:
            cand.close()
    assert best is not None
    return best


def _shuffle_blocks(img: Image.Image, block_size: int) -> Image.Image:
    w, h = img.size
    bs = max(16, min(block_size, min(w, h) // 2))
    cols = max(1, w // bs)
    rows = max(1, h // bs)
    bw = w // cols
    bh = h // rows
    out = Image.new("RGB", (cols * bw, rows * bh))
    try:
        blocks: list[Image.Image] = []
        for r in range(rows):
            for c in range(cols):
                blocks.append(img.crop((c * bw, r * bh, (c + 1) * bw, (r + 1) * bh)))
        random.shuffle(blocks)
        idx = 0
        for r in range(rows):
            for c in range(cols):
                out.paste(blocks[idx], (c * bw, r * bh))
                blocks[idx].close()
                idx += 1
        return out
    except Exception:
        out.close()
        raise


def _slice_shuffle(img: Image.Image, slice_count: int, *, horizontal: bool) -> Image.Image:
    w, h = img.size
    count = max(4, min(slice_count, (h if horizontal else w) // 4))
    out = Image.new("RGB", (w, h))
    try:
        strips: list[Image.Image] = []
        if horizontal:
            sh = max(1, h // count)
            actual = h // sh
            for i in range(actual):
                strips.append(img.crop((0, i * sh, w, (i + 1) * sh)))
            random.shuffle(strips)
            for i, s in enumerate(strips):
                out.paste(s, (0, i * sh))
                s.close()
        else:
            sw = max(1, w // count)
            actual = w // sw
            for i in range(actual):
                strips.append(img.crop((i * sw, 0, (i + 1) * sw, h)))
            random.shuffle(strips)
            for i, s in enumerate(strips):
                out.paste(s, (i * sw, 0))
                s.close()
        return out
    except Exception:
        out.close()
        raise


def _multi_strips(img: Image.Image, strip_num: int) -> Image.Image:
    w, h = img.size
    frac = 0.24 if strip_num == 2 else 0.16
    sh = max(24, int(h * frac))
    sw = max(48, int(w * 0.65))
    divider = 4
    total_h = strip_num * sh + (strip_num - 1) * divider
    canvas = Image.new("RGB", (sw, total_h), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    try:
        for i in range(strip_num):
            x = random.randint(0, max(0, w - sw))
            y = random.randint(0, max(0, h - sh))
            band = img.crop((x, y, x + sw, y + sh))
            py = i * (sh + divider)
            canvas.paste(band, (0, py))
            band.close()
            if i < strip_num - 1:
                draw.rectangle((0, py + sh, sw, py + sh + divider), fill=(240, 240, 245))
        return canvas
    except Exception:
        canvas.close()
        raise


def _merged_effects(raw_cfg: Any, defaults: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in defaults.items()}
    if isinstance(raw_cfg, dict):
        for k, v in raw_cfg.items():
            if k in merged and isinstance(v, dict):
                merged[k].update(v)
    return merged


def choose_effect(
    config: Any,
    kind: str,
    *,
    force_effect: str = "",
) -> tuple[str, int, dict[str, Any]]:
    if kind == "card":
        effects = _merged_effects(config.get("card_effects", {}) if hasattr(config, "get") else {}, DEFAULT_CARD_EFFECTS)
    else:
        effects = _merged_effects(config.get("jacket_effects", {}) if hasattr(config, "get") else {}, DEFAULT_JACKET_EFFECTS)

    if force_effect:
        key = force_effect.strip()
        if key in effects:
            params = dict(effects[key])
            return key, max(1, _safe_int(params.get("difficulty", 1), 1, 1, 5)), params
        # 按中文标签反查
        for ek, ev in effects.items():
            if EFFECT_LABELS.get(ek) == key:
                params = dict(ev)
                return ek, max(1, _safe_int(params.get("difficulty", 1), 1, 1, 5)), params

    enabled = [(k, v) for k, v in effects.items() if bool(v.get("enabled", False))]
    if not enabled:
        return "none", 1, {}
    name, params = random.choice(enabled)
    score = max(1, _safe_int(params.get("difficulty", 1), 1, 1, 5))
    return name, score, dict(params)


def apply_effect_sync(
    image: Image.Image,
    effect_name: str,
    params: dict[str, Any],
    *,
    max_side: int = 900,
) -> Image.Image:
    base = _prepare_rgb(image, max_side=max_side)
    try:
        if effect_name == "none":
            return base
        if effect_name in ("light_blur", "heavy_blur", "blur"):
            default_r = 30 if effect_name == "light_blur" else (60 if effect_name == "heavy_blur" else 35)
            radius = _safe_int(params.get("blur_radius", default_r), default_r, 5, 100)
            # 按原图缩放比例换算模糊半径
            out = base.filter(ImageFilter.GaussianBlur(radius=radius))
            base.close()
            return out
        if effect_name in ("shuffle_blocks_easy", "shuffle_blocks_hard"):
            default_bs = 120 if effect_name == "shuffle_blocks_easy" else 60
            bs = _safe_int(params.get("block_size", default_bs), default_bs, 20, 300)
            out = _shuffle_blocks(base, bs)
            base.close()
            return out
        if effect_name == "horizontal_slice":
            sc = _safe_int(params.get("slice_count", 40), 40, 4, 120)
            out = _slice_shuffle(base, sc, horizontal=True)
            base.close()
            return out
        if effect_name == "vertical_slice":
            sc = _safe_int(params.get("slice_count", 58), 58, 4, 120)
            out = _slice_shuffle(base, sc, horizontal=False)
            base.close()
            return out
        if effect_name in ("crop_area", "random_crop"):
            ratio = _safe_float(params.get("crop_ratio", 0.3), 0.3, 0.15, 0.85)
            w, h = base.size
            cw = max(64, int(w * ratio))
            ch = max(64, int(h * ratio))
            out = _pick_non_blank_crop(base, cw, ch)
            base.close()
            return out
        if effect_name == "two_strips":
            out = _multi_strips(base, 2)
            base.close()
            return out
        if effect_name == "three_strips":
            out = _multi_strips(base, 3)
            base.close()
            return out
        return base
    except Exception:
        base.close()
        raise
