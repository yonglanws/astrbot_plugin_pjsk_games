"""统一音频与猜歌选项图服务（Popen 可终止 ffmpeg + pydub 回退 + ffprobe 时长缓存）。"""

from __future__ import annotations

import asyncio
import os
import random
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

try:
    from pydub import AudioSegment
except ImportError:  # pragma: no cover
    AudioSegment = None  # type: ignore[assignment]

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover
    imageio_ffmpeg = None  # type: ignore[assignment]

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

from .common import SERVER_JP, SERVER_SC, cfg_float


def _resolve_ffmpeg_bin() -> Optional[str]:
    found = shutil.which("ffmpeg")
    if found:
        return found
    if imageio_ffmpeg is not None:
        try:
            exe = imageio_ffmpeg.get_ffmpeg_exe()
            if exe and Path(exe).is_file():
                return exe
        except Exception:
            pass
    return None


def _resolve_ffprobe_bin() -> Optional[str]:
    return shutil.which("ffprobe")


def _run_popen_with_kill(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    """用 Popen + communicate 执行子进程，超时立刻 kill 防止占用线程池与僵尸进程。"""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return int(proc.returncode or 0), out or b"", err or b""
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=3)
        except Exception:
            pass
        return -9, b"", b"timeout"


class AudioService:
    """猜歌音频截取服务：支持远程 Range 切片与缓存/流式回退。"""

    def __init__(self, output_dir: Path, asset_service: Any, config: Any, http: Any) -> None:
        self.output_dir = Path(output_dir)
        self.assets = asset_service
        self.config = config
        self.http = http
        self._ffmpeg = _resolve_ffmpeg_bin()
        self._ffprobe = _resolve_ffprobe_bin()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._exec_lock = threading.Lock()
        self._duration_cache: dict[str, float] = {}
        self._dur_lock = threading.Lock()

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._exec_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pjsk-audio")
            return self._executor

    def vocal_audio_url(self, server: str, song: dict[str, Any]) -> tuple[str, str]:
        base = self.assets.get_resource_base(server)
        vocals = song.get("vocals") or []
        ab = ""
        if isinstance(vocals, list) and vocals:
            # 优先 sekai / original_song
            preferred = [
                v for v in vocals
                if isinstance(v, dict)
                and v.get("assetbundleName")
                and str(v.get("vocalType") or "").lower() in ("sekai", "original_song", "virtual_singer")
            ]
            pool = preferred or [v for v in vocals if isinstance(v, dict) and v.get("assetbundleName")]
            if pool:
                ab = str(random.choice(pool)["assetbundleName"]).strip()
        if not ab:
            ab = f"vs_{int(song['id']):04d}_01"
        return f"{base}/music/long/{ab}/{ab}.mp3", ab

    def _probe_duration_sync(self, src: str) -> float:
        if not self._ffprobe:
            return 0.0
        rc, out, _ = _run_popen_with_kill(
            [
                self._ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                src,
            ],
            timeout=20.0,
        )
        if rc != 0:
            return 0.0
        try:
            dur = float(out.decode("utf-8", errors="ignore").strip())
            return dur if dur > 0 else 0.0
        except ValueError:
            return 0.0

    def _cut_ffmpeg_sync(
        self,
        src: str,
        out_path: Path,
        start_sec: float,
        src_duration: float,
        speed: float,
        reverse: bool,
    ) -> bool:
        if not self._ffmpeg:
            return False
        filters: list[str] = []
        if abs(speed - 1.0) > 1e-3:
            filters.append(f"atempo={speed:.3f}")
        if reverse:
            filters.append("areverse")
        cmd = [
            self._ffmpeg, "-y",
            "-ss", f"{start_sec:.3f}",
            "-t", f"{src_duration:.3f}",
            "-i", src,
            "-vn",
        ]
        if filters:
            cmd += ["-filter:a", ",".join(filters)]
        cmd += ["-c:a", "libmp3lame", "-b:a", "128k", str(out_path)]
        rc, _, _ = _run_popen_with_kill(cmd, timeout=35.0)
        if rc != 0 or not out_path.is_file() or out_path.stat().st_size < 1024:
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        return True

    def _cut_pydub_sync(
        self,
        src_file: Path,
        out_path: Path,
        start_sec: float,
        src_duration: float,
        speed: float,
        reverse: bool,
    ) -> bool:
        if AudioSegment is None or not src_file.is_file():
            return False
        try:
            seg = AudioSegment.from_file(str(src_file))
            start_ms = max(0, int(start_sec * 1000))
            end_ms = min(len(seg), start_ms + int(src_duration * 1000))
            clip = seg[start_ms:end_ms]
            if abs(speed - 1.0) > 1e-3:
                orig_rate = clip.frame_rate
                clip = clip._spawn(
                    clip.raw_data,
                    overrides={"frame_rate": max(8000, int(orig_rate * speed))},
                ).set_frame_rate(orig_rate)
            if reverse:
                clip = clip.reverse()
            clip.export(str(out_path), format="mp3", bitrate="128k")
            return out_path.is_file() and out_path.stat().st_size >= 1024
        except Exception as exc:
            logger.warning(f"[pjsk_games] pydub 截取失败: {exc}")
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def choose_mode(self, mode_key: str) -> tuple[float, bool, int, str]:
        """返回 (speed, reverse, score, label)。"""
        if mode_key == "1" or mode_key == "2x":
            return 2.0, False, 2, "2倍速"
        if mode_key == "2" or mode_key == "reverse":
            return 1.0, True, 2, "倒放"
        if mode_key == "random":
            decay = cfg_float(self.config, "random_mode_decay_factor", 0.75, min_val=0.1, max_val=1.0)
            options = [
                (1.0, False, 1, "普通"),
                (2.0, False, 2, "2倍速"),
                (1.0, True, 2, "倒放"),
                (2.0, True, 3, "2倍速+倒放"),
            ]
            weights = [max(0.01, decay ** (sc - 1)) for _, _, sc, _ in options]
            return random.choices(options, weights=weights, k=1)[0]
        return 1.0, False, 1, "普通"

    async def prepare_clip(
        self,
        server: str,
        song: dict[str, Any],
        *,
        speed: float = 1.0,
        reverse: bool = False,
        clip_duration_sec: float = 10.0,
    ) -> Optional[Path]:
        await asyncio.to_thread(self.output_dir.mkdir, parents=True, exist_ok=True)
        url, vocal_ab = self.vocal_audio_url(server, song)
        candidates: list[tuple[str, str, str]] = [(server, vocal_ab, url)]
        if server == SERVER_SC:
            fb_url, fb_ab = self.vocal_audio_url(SERVER_JP, song)
            if fb_url != url:
                candidates.append((SERVER_JP, fb_ab, fb_url))

        loop = asyncio.get_running_loop()
        executor = self._get_executor()
        out_path = self.output_dir / f"clip_{uuid.uuid4().hex}.mp3"

        for cand_srv, cand_ab, cand_url in candidates:
            cache_key = f"{cand_srv}:{cand_ab}"
            with self._dur_lock:
                total_dur = self._duration_cache.get(cache_key, 0.0)
            if total_dur <= 0:
                total_dur = await loop.run_in_executor(executor, self._probe_duration_sync, cand_url)
                if total_dur > 0:
                    with self._dur_lock:
                        if len(self._duration_cache) >= 2000:
                            self._duration_cache.pop(next(iter(self._duration_cache)))
                        self._duration_cache[cache_key] = total_dur
            probed = total_dur > 0
            if not probed:
                total_dur = 95.0

            filler = max(0.0, float(song.get("fillerSec") or 0.0))
            eff_speed = max(0.5, float(speed or 1.0))
            src_dur = min(total_dur, max(3.0, clip_duration_sec) * eff_speed)
            min_start = min(filler + 2.0, max(0.0, total_dur - src_dur - 1.0))
            ratio_cap = 0.72 if probed else 0.60
            max_start = max(min_start, min(total_dur * ratio_cap, total_dur - src_dur - 2.0))
            start_sec = random.uniform(min_start, max_start) if max_start > min_start else min_start

            # 快速路径：ffmpeg 直接远程 Range 切片（不下载整首 MP3！）
            ok = await loop.run_in_executor(
                executor, self._cut_ffmpeg_sync, cand_url, out_path, start_sec, src_dur, eff_speed, reverse
            )
            if ok:
                return out_path

            # 回退路径：流式上限下载到临时文件再切片（完后立刻删除临时源文件）
            raw = await self.http.get_bytes(cand_url, retries=1, timeout=30, max_bytes=25 * 1024 * 1024, reject_html=True)
            if not raw:
                continue
            tmp_src = self.output_dir / f"tmp_src_{uuid.uuid4().hex}.mp3"
            try:
                await asyncio.to_thread(tmp_src.write_bytes, raw)
                ok = await loop.run_in_executor(
                    executor, self._cut_ffmpeg_sync, str(tmp_src), out_path, start_sec, src_dur, eff_speed, reverse
                )
                if not ok:
                    ok = await loop.run_in_executor(
                        executor, self._cut_pydub_sync, tmp_src, out_path, start_sec, src_dur, eff_speed, reverse
                    )
                if ok:
                    return out_path
            finally:
                try:
                    tmp_src.unlink(missing_ok=True)
                except OSError:
                    pass
        return None

    async def terminate(self) -> None:
        with self._exec_lock:
            if self._executor is not None:
                self._executor.shutdown(wait=False)
                self._executor = None
        with self._dur_lock:
            self._duration_cache.clear()
