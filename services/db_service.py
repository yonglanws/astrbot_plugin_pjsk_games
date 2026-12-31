"""统一 SQLite 数据层（pjsk_games.db）：五款 PJSK 游戏共享绑定、自定义名称与原子事务统计。

特性：
- 仅在 init_db() 设置 PRAGMA journal_mode=WAL。
- 线程局部持久连接池，避免热路径反复建连与重跑 6 条 PRAGMA。
- 原子 BEGIN IMMEDIATE 迁移与预约式每日次数（reserve -> commit/release），杜绝跨群 TOCTOU。
- 排行榜过滤 0 分/0 次行，并统一用 UPPER(official_user_id) 关联排除已绑定官机残留行。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any, Optional

from .common import (
    DEFAULT_PLATFORM_NAME,
    MAX_BINDINGS_PER_QQ,
    OFFICIAL_PLATFORM_NAME,
    VALID_GAMES,
    normalize_platform_name,
)


def _today() -> str:
    return date.today().isoformat()


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        obj = json.loads(str(raw))
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


class DatabaseService:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._local = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._write_lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        conn: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                self._discard_local_conn(conn)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA mmap_size=0")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("PRAGMA cache_size=-2048")
        conn.execute("PRAGMA journal_size_limit=67108864")
        self._local.conn = conn
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def _discard_local_conn(self, conn: sqlite3.Connection) -> None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        if getattr(self._local, "conn", None) is conn:
            self._local.conn = None
        with self._conns_lock:
            if conn in self._conns:
                self._conns.remove(conn)

    def close_all(self) -> None:
        with self._write_lock:
            with self._conns_lock:
                conns = list(self._conns)
                self._conns.clear()
            for c in conns:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            if hasattr(self._local, "conn"):
                self._local.conn = None

    def init_db(self) -> None:
        with self._write_lock:
            conn = self._connect()
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS account_bindings (
                        official_platform TEXT NOT NULL,
                        official_user_id TEXT NOT NULL,
                        qq_user_id TEXT NOT NULL,
                        bound_at TEXT NOT NULL,
                        PRIMARY KEY (official_platform, official_user_id)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_profiles (
                        user_id TEXT NOT NULL,
                        platform_name TEXT NOT NULL,
                        user_name TEXT,
                        custom_name TEXT,
                        PRIMARY KEY (user_id, platform_name)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_stats (
                        user_id TEXT NOT NULL,
                        platform_name TEXT NOT NULL,
                        game TEXT NOT NULL,
                        user_name TEXT,
                        score INTEGER NOT NULL DEFAULT 0,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        correct_attempts INTEGER NOT NULL DEFAULT 0,
                        correct_streak INTEGER NOT NULL DEFAULT 0,
                        max_correct_streak INTEGER NOT NULL DEFAULT 0,
                        sum_guesses INTEGER NOT NULL DEFAULT 0,
                        best_guesses INTEGER NOT NULL DEFAULT 0,
                        group_scores TEXT NOT NULL DEFAULT '{}',
                        group_daily_plays TEXT NOT NULL DEFAULT '{}',
                        last_listen_date TEXT DEFAULT '',
                        daily_listen_songs INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_id, platform_name, game)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_plays (
                        user_id TEXT NOT NULL,
                        platform_name TEXT NOT NULL,
                        game TEXT NOT NULL,
                        play_date TEXT NOT NULL,
                        plays INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (user_id, platform_name, game, play_date)
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS song_mode_stats (
                        mode TEXT PRIMARY KEY,
                        total_attempts INTEGER NOT NULL DEFAULT 0,
                        correct_attempts INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bindings_qq ON account_bindings(official_platform, qq_user_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_bindings_qq_user ON account_bindings(qq_user_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_stats_game_rank ON user_stats(game, score DESC, correct_attempts DESC, attempts ASC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_plays(play_date)")
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # ---------- 账号绑定与身份解析 ----------

    def resolve_user_id(self, platform_name: str, raw_user_id: str) -> tuple[str, str]:
        plat = normalize_platform_name(platform_name)
        uid = str(raw_user_id or "").strip()
        if not uid:
            return "", plat
        if plat == OFFICIAL_PLATFORM_NAME:
            conn = self._connect()
            row = conn.execute(
                "SELECT qq_user_id FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?) LIMIT 1",
                (OFFICIAL_PLATFORM_NAME, uid),
            ).fetchone()
            if row and row["qq_user_id"]:
                return str(row["qq_user_id"]).strip(), DEFAULT_PLATFORM_NAME
        return uid, plat

    def is_official_bound(self, official_user_id: str, official_platform: str = OFFICIAL_PLATFORM_NAME) -> bool:
        conn = self._connect()
        row = conn.execute(
            "SELECT 1 FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?) LIMIT 1",
            (normalize_platform_name(official_platform), str(official_user_id or "").strip()),
        ).fetchone()
        return row is not None

    def count_qq_bindings(self, qq_user_id: str, official_platform: str = OFFICIAL_PLATFORM_NAME) -> int:
        conn = self._connect()
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM account_bindings WHERE official_platform = ? AND qq_user_id = ?",
            (normalize_platform_name(official_platform), str(qq_user_id or "").strip()),
        ).fetchone()
        return int(row["cnt"] if row else 0)

    def get_binding_target(self, official_platform: str, official_user_id: str) -> Optional[str]:
        conn = self._connect()
        row = conn.execute(
            "SELECT qq_user_id FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?) LIMIT 1",
            (normalize_platform_name(official_platform), str(official_user_id or "").strip()),
        ).fetchone()
        return str(row["qq_user_id"]).strip() if row else None

    def _merge_json_int_maps(self, src_raw: str, dst_raw: str) -> str:
        src = _parse_json_dict(src_raw)
        dst = _parse_json_dict(dst_raw)
        for k, v in src.items():
            try:
                dst[str(k)] = int(dst.get(str(k), 0) or 0) + int(v or 0)
            except (TypeError, ValueError):
                continue
        return json.dumps(dst, ensure_ascii=False)

    def bind_official_account(
        self,
        official_platform: str,
        official_user_id: str,
        qq_user_id: str,
        *,
        force: bool = False,
    ) -> tuple[bool, str, int]:
        """事务内绑定官机并把 5 款游戏全部历史分数合并迁移到 QQ 号。"""
        plat = normalize_platform_name(official_platform)
        off_id = str(official_user_id or "").strip()
        qq_id = str(qq_user_id or "").strip()
        if not off_id or not qq_id:
            return False, "账号 ID 不能为空", 0

        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT qq_user_id FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?)",
                    (plat, off_id),
                ).fetchone()
                if existing and str(existing["qq_user_id"]).strip() == qq_id:
                    conn.execute("COMMIT")
                    return True, "已绑定该 QQ 号", 0
                if existing and not force:
                    conn.execute("ROLLBACK")
                    return False, f"该官机账号已绑定 QQ {existing['qq_user_id']}", 0

                if not force:
                    cnt = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM account_bindings WHERE official_platform = ? AND qq_user_id = ? AND UPPER(official_user_id) != UPPER(?)",
                        (plat, qq_id, off_id),
                    ).fetchone()["cnt"]
                    if int(cnt) >= MAX_BINDINGS_PER_QQ:
                        conn.execute("ROLLBACK")
                        return False, f"该 QQ 号已绑定 {MAX_BINDINGS_PER_QQ} 个官机账号（已达上限）", 0

                rows_moved = 0
                # 1. 合并 user_stats（全部 5 款游戏）
                off_stats = conn.execute(
                    "SELECT * FROM user_stats WHERE platform_name = ? AND UPPER(user_id) = UPPER(?)",
                    (plat, off_id),
                ).fetchall()
                for src in off_stats:
                    game = src["game"]
                    dst = conn.execute(
                        "SELECT * FROM user_stats WHERE platform_name = ? AND user_id = ? AND game = ?",
                        (DEFAULT_PLATFORM_NAME, qq_id, game),
                    ).fetchone()
                    if dst is None:
                        conn.execute(
                            """
                            INSERT INTO user_stats (
                                user_id, platform_name, game, user_name, score, attempts, correct_attempts,
                                correct_streak, max_correct_streak, sum_guesses, best_guesses,
                                group_scores, group_daily_plays, last_listen_date, daily_listen_songs
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                qq_id, DEFAULT_PLATFORM_NAME, game, src["user_name"],
                                int(src["score"] or 0), int(src["attempts"] or 0), int(src["correct_attempts"] or 0),
                                int(src["correct_streak"] or 0), int(src["max_correct_streak"] or 0),
                                int(src["sum_guesses"] or 0), int(src["best_guesses"] or 0),
                                src["group_scores"] or "{}", src["group_daily_plays"] or "{}",
                                src["last_listen_date"] or "", int(src["daily_listen_songs"] or 0),
                            ),
                        )
                    else:
                        new_best = 0
                        sb, db_b = int(src["best_guesses"] or 0), int(dst["best_guesses"] or 0)
                        if sb > 0 and db_b > 0:
                            new_best = min(sb, db_b)
                        else:
                            new_best = sb or db_b
                        merged_gs = self._merge_json_int_maps(src["group_scores"], dst["group_scores"])
                        merged_gdp = src["group_daily_plays"] or "{}"
                        # group_daily_plays 是 {date: {gid: count}} 或 {gid: count}，仅保守保留较新或合并整数字典
                        try:
                            sd = _parse_json_dict(src["group_daily_plays"])
                            dd = _parse_json_dict(dst["group_daily_plays"])
                            for dk, dv in sd.items():
                                if isinstance(dv, dict) and isinstance(dd.get(dk), dict):
                                    for gk, gv in dv.items():
                                        dd[dk][gk] = int(dd[dk].get(gk, 0) or 0) + int(gv or 0)
                                elif isinstance(dv, (int, float)) and not isinstance(dv, bool):
                                    dd[dk] = int(dd.get(dk, 0) or 0) + int(dv)
                                elif dk not in dd:
                                    dd[dk] = dv
                            merged_gdp = json.dumps(dd, ensure_ascii=False)
                        except Exception:
                            merged_gdp = dst["group_daily_plays"] or "{}"

                        conn.execute(
                            """
                            UPDATE user_stats SET
                                user_name = COALESCE(NULLIF(user_name, ''), ?),
                                score = score + ?,
                                attempts = attempts + ?,
                                correct_attempts = correct_attempts + ?,
                                correct_streak = MAX(correct_streak, ?),
                                max_correct_streak = MAX(max_correct_streak, ?),
                                sum_guesses = sum_guesses + ?,
                                best_guesses = ?,
                                group_scores = ?,
                                group_daily_plays = ?
                            WHERE user_id = ? AND platform_name = ? AND game = ?
                            """,
                            (
                                src["user_name"],
                                int(src["score"] or 0),
                                int(src["attempts"] or 0),
                                int(src["correct_attempts"] or 0),
                                int(src["correct_streak"] or 0),
                                int(src["max_correct_streak"] or 0),
                                int(src["sum_guesses"] or 0),
                                new_best,
                                merged_gs,
                                merged_gdp,
                                qq_id, DEFAULT_PLATFORM_NAME, game,
                            ),
                        )
                    conn.execute(
                        "DELETE FROM user_stats WHERE user_id = ? AND platform_name = ? AND game = ?",
                        (src["user_id"], src["platform_name"], game),
                    )
                    rows_moved += 1

                # 2. 合并 daily_plays
                off_dp = conn.execute(
                    "SELECT * FROM daily_plays WHERE platform_name = ? AND UPPER(user_id) = UPPER(?)",
                    (plat, off_id),
                ).fetchall()
                for dp in off_dp:
                    conn.execute(
                        """
                        INSERT INTO daily_plays (user_id, platform_name, game, play_date, plays)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, platform_name, game, play_date) DO UPDATE SET
                            plays = daily_plays.plays + excluded.plays
                        """,
                        (qq_id, DEFAULT_PLATFORM_NAME, dp["game"], dp["play_date"], int(dp["plays"] or 0)),
                    )
                    conn.execute(
                        "DELETE FROM daily_plays WHERE user_id = ? AND platform_name = ? AND game = ? AND play_date = ?",
                        (dp["user_id"], dp["platform_name"], dp["game"], dp["play_date"]),
                    )
                    rows_moved += 1

                # 3. 合并 user_profiles（不覆盖 QQ 已有自定义名；合并所有大小写变体行）
                off_profs = conn.execute(
                    "SELECT * FROM user_profiles WHERE platform_name = ? AND UPPER(user_id) = UPPER(?)",
                    (plat, off_id),
                ).fetchall()
                for off_prof in off_profs:
                    conn.execute(
                        """
                        INSERT INTO user_profiles (user_id, platform_name, user_name, custom_name)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(user_id, platform_name) DO UPDATE SET
                            user_name = COALESCE(NULLIF(user_profiles.user_name, ''), excluded.user_name),
                            custom_name = COALESCE(NULLIF(user_profiles.custom_name, ''), excluded.custom_name)
                        """,
                        (qq_id, DEFAULT_PLATFORM_NAME, off_prof["user_name"], off_prof["custom_name"]),
                    )
                    conn.execute(
                        "DELETE FROM user_profiles WHERE user_id = ? AND platform_name = ?",
                        (off_prof["user_id"], off_prof["platform_name"]),
                    )

                # 4. 写入绑定记录
                conn.execute(
                    "DELETE FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?)",
                    (plat, off_id),
                )
                conn.execute(
                    "INSERT INTO account_bindings (official_platform, official_user_id, qq_user_id, bound_at) VALUES (?, ?, ?, ?)",
                    (plat, off_id, qq_id, time.strftime("%Y-%m-%d %H:%M:%S")),
                )
                conn.execute("COMMIT")
                return True, "绑定成功，历史分数已合并", rows_moved
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def unbind_official_account(self, official_platform: str, official_user_id: str) -> tuple[bool, str, int]:
        plat = normalize_platform_name(official_platform)
        off_id = str(official_user_id or "").strip()
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "DELETE FROM account_bindings WHERE official_platform = ? AND UPPER(official_user_id) = UPPER(?)",
                    (plat, off_id),
                )
                conn.execute("COMMIT")
                return True, "已解除绑定" if cur.rowcount else "当前未绑定", int(cur.rowcount or 0)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def export_bindings(self) -> list[dict[str, str]]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT official_platform, official_user_id, qq_user_id, bound_at FROM account_bindings ORDER BY official_platform, official_user_id"
        ).fetchall()
        return [
            {
                "official_platform": r["official_platform"],
                "official_user_id": r["official_user_id"],
                "qq_user_id": r["qq_user_id"],
                "bound_at": r["bound_at"],
            }
            for r in rows
        ]

    # ---------- 每日次数（原子预约 / 退回） ----------

    def reserve_daily_play(
        self,
        user_id: str,
        platform_name: str,
        game: str,
        daily_limit: int,
        *,
        per_game: bool = True,
    ) -> tuple[bool, int]:
        """原子校验并预占一次今日开局次数。返回 (是否允许, 占用后今日次数)。"""
        if daily_limit < 0:
            return True, 0
        plat = normalize_platform_name(platform_name)
        uid = str(user_id or "").strip()
        if plat == OFFICIAL_PLATFORM_NAME:
            uid = uid.upper()
        today = _today()
        scope_game = game if per_game else "__shared__"

        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if per_game:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(plays), 0) AS total FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND game = ? AND play_date = ?",
                        (uid, plat, game, today),
                    ).fetchone()
                    cur = int(row["total"]) if row else 0
                else:
                    row = conn.execute(
                        "SELECT COALESCE(SUM(plays), 0) AS total FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND play_date = ?",
                        (uid, plat, today),
                    ).fetchone()
                    cur = int(row["total"]) if row else 0
                if cur >= daily_limit:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    return False, cur
                conn.execute(
                    """
                    INSERT INTO daily_plays (user_id, platform_name, game, play_date, plays)
                    VALUES (?, ?, ?, ?, 1)
                    ON CONFLICT(user_id, platform_name, game, play_date) DO UPDATE SET
                        plays = daily_plays.plays + 1
                    """,
                    (uid, plat, scope_game, today),
                )
                conn.execute("COMMIT")
                return True, cur + 1
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def release_daily_play(
        self,
        user_id: str,
        platform_name: str,
        game: str,
        *,
        per_game: bool = True,
    ) -> None:
        plat = normalize_platform_name(platform_name)
        uid = str(user_id or "").strip()
        if plat == OFFICIAL_PLATFORM_NAME:
            uid = uid.upper()
        today = _today()
        scope_game = game if per_game else "__shared__"
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "UPDATE daily_plays SET plays = MAX(0, plays - 1) WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND game = ? AND play_date = ?",
                    (uid, plat, scope_game, today),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def get_today_plays(self, user_id: str, platform_name: str, game: str, *, per_game: bool = True) -> int:
        conn = self._connect()
        plat = normalize_platform_name(platform_name)
        uid = str(user_id or "").strip()
        today = _today()
        if per_game:
            row = conn.execute(
                "SELECT COALESCE(SUM(plays), 0) AS total FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND game = ? AND play_date = ?",
                (uid, plat, game, today),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(SUM(plays), 0) AS total FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND play_date = ?",
                (uid, plat, today),
            ).fetchone()
        return int(row["total"]) if row else 0

    def reset_daily_limit(self, target_id: str, game: Optional[str] = None) -> int:
        tid = str(target_id or "").strip()
        today = _today()
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                # 同步查绑定 QQ
                bound = conn.execute(
                    "SELECT qq_user_id FROM account_bindings WHERE UPPER(official_user_id) = UPPER(?)",
                    (tid,),
                ).fetchall()
                ids = {tid} | {str(r["qq_user_id"]) for r in bound if r["qq_user_id"]}
                # 反向查该 QQ 绑定的官机
                offs = conn.execute(
                    "SELECT official_user_id FROM account_bindings WHERE qq_user_id = ?",
                    (tid,),
                ).fetchall()
                ids |= {str(r["official_user_id"]) for r in offs if r["official_user_id"]}

                deleted = 0
                for uid in ids:
                    if game:
                        cur = conn.execute(
                            "DELETE FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND (game = ? OR game = '__shared__') AND play_date = ?",
                            (uid, game, today),
                        )
                    else:
                        cur = conn.execute(
                            "DELETE FROM daily_plays WHERE UPPER(user_id) = UPPER(?) AND play_date = ?",
                            (uid, today),
                        )
                    deleted += int(cur.rowcount or 0)
                conn.execute("COMMIT")
                return deleted
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # ---------- 批量结算与个人档案 ----------

    def set_custom_name(self, user_id: str, platform_name: str, user_name: str, custom_name: Optional[str]) -> None:
        plat = normalize_platform_name(platform_name)
        uid = str(user_id or "").strip()
        cn = str(custom_name).strip() if custom_name else None
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO user_profiles (user_id, platform_name, user_name, custom_name)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id, platform_name) DO UPDATE SET
                        user_name = COALESCE(NULLIF(excluded.user_name, ''), user_profiles.user_name),
                        custom_name = excluded.custom_name
                    """,
                    (uid, plat, str(user_name or "").strip(), cn),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def get_profile(self, user_id: str, platform_name: str) -> tuple[str, str]:
        conn = self._connect()
        plat = normalize_platform_name(platform_name)
        row = conn.execute(
            "SELECT user_name, custom_name FROM user_profiles WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? ORDER BY (custom_name IS NOT NULL AND custom_name != '') DESC LIMIT 1",
            (str(user_id), plat),
        ).fetchone()
        if not row:
            return "", ""
        return str(row["user_name"] or ""), str(row["custom_name"] or "")

    def record_round_results(
        self,
        game: str,
        records: list[dict[str, Any]],
        *,
        group_id: str = "",
        song_mode: str = "",
        song_mode_total_inc: int = 0,
        song_mode_correct_inc: int = 0,
    ) -> None:
        """在单个 BEGIN IMMEDIATE 事务内批量落库整局结果（避免逐条建连）。"""
        if not records and not song_mode:
            return
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for rec in records:
                    uid = str(rec.get("user_id") or "").strip()
                    plat = normalize_platform_name(rec.get("platform_name"))
                    uname = str(rec.get("user_name") or "").strip()
                    if not uid:
                        continue
                    if plat == OFFICIAL_PLATFORM_NAME:
                        uid = uid.upper()
                    score_delta = int(rec.get("score_delta") or 0)
                    att_delta = int(rec.get("attempts_delta") or 0)
                    cor_delta = int(rec.get("correct_delta") or 0)
                    guesses = int(rec.get("guesses") or 0)
                    is_win = bool(rec.get("is_win", False))

                    if uname:
                        conn.execute(
                            """
                            INSERT INTO user_profiles (user_id, platform_name, user_name)
                            VALUES (?, ?, ?)
                            ON CONFLICT(user_id, platform_name) DO UPDATE SET
                                user_name = excluded.user_name
                            """,
                            (uid, plat, uname),
                        )

                    cur_row = conn.execute(
                        "SELECT * FROM user_stats WHERE user_id = ? AND platform_name = ? AND game = ?",
                        (uid, plat, game),
                    ).fetchone()

                    if cur_row is None:
                        gs_map = {group_id: score_delta} if group_id and score_delta > 0 else {}
                        streak = 1 if cor_delta > 0 else 0
                        best_g = guesses if (is_win and guesses > 0) else 0
                        conn.execute(
                            """
                            INSERT INTO user_stats (
                                user_id, platform_name, game, user_name, score, attempts, correct_attempts,
                                correct_streak, max_correct_streak, sum_guesses, best_guesses, group_scores
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                uid, plat, game, uname, score_delta, att_delta, cor_delta,
                                streak, streak, guesses if is_win else 0, best_g,
                                json.dumps(gs_map, ensure_ascii=False),
                            ),
                        )
                    else:
                        gs_map = _parse_json_dict(cur_row["group_scores"])
                        if group_id and score_delta > 0:
                            gs_map[group_id] = int(gs_map.get(group_id, 0) or 0) + score_delta
                        if game == "song" and att_delta > 0:
                            new_streak = (int(cur_row["correct_streak"] or 0) + 1) if cor_delta > 0 else 0
                            new_max = max(int(cur_row["max_correct_streak"] or 0), new_streak)
                        else:
                            new_streak = int(cur_row["correct_streak"] or 0)
                            new_max = int(cur_row["max_correct_streak"] or 0)
                        old_best = int(cur_row["best_guesses"] or 0)
                        if is_win and guesses > 0:
                            new_best = min(old_best, guesses) if old_best > 0 else guesses
                            new_sum_g = int(cur_row["sum_guesses"] or 0) + guesses
                        else:
                            new_best = old_best
                            new_sum_g = int(cur_row["sum_guesses"] or 0)
                        conn.execute(
                            """
                            UPDATE user_stats SET
                                user_name = COALESCE(NULLIF(?, ''), user_name),
                                score = score + ?,
                                attempts = attempts + ?,
                                correct_attempts = correct_attempts + ?,
                                correct_streak = ?,
                                max_correct_streak = ?,
                                sum_guesses = ?,
                                best_guesses = ?,
                                group_scores = ?
                            WHERE user_id = ? AND platform_name = ? AND game = ?
                            """,
                            (
                                uname, score_delta, att_delta, cor_delta,
                                new_streak, new_max, new_sum_g, new_best,
                                json.dumps(gs_map, ensure_ascii=False),
                                uid, plat, game,
                            ),
                        )

                if game == "song" and song_mode and (song_mode_total_inc or song_mode_correct_inc):
                    conn.execute(
                        """
                        INSERT INTO song_mode_stats (mode, total_attempts, correct_attempts)
                        VALUES (?, ?, ?)
                        ON CONFLICT(mode) DO UPDATE SET
                            total_attempts = song_mode_stats.total_attempts + excluded.total_attempts,
                            correct_attempts = song_mode_stats.correct_attempts + excluded.correct_attempts
                        """,
                        (song_mode, int(song_mode_total_inc), int(song_mode_correct_inc)),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    # ---------- 统计查询与排行榜 ----------

    def get_user_stats(self, user_id: str, platform_name: str, game: str) -> dict[str, Any]:
        conn = self._connect()
        plat = normalize_platform_name(platform_name)
        uid = str(user_id or "").strip()
        row = conn.execute(
            "SELECT * FROM user_stats WHERE UPPER(user_id) = UPPER(?) AND platform_name = ? AND game = ? ORDER BY score DESC, attempts DESC LIMIT 1",
            (uid, plat, game),
        ).fetchone()
        if not row:
            return {
                "score": 0, "attempts": 0, "correct_attempts": 0,
                "correct_streak": 0, "max_correct_streak": 0,
                "sum_guesses": 0, "best_guesses": 0, "rank": 0,
            }
        # 计算全局排名（排除已绑定官机残留行，大小写无关，与 get_ranking 三段排序完全一致）
        my_score = int(row["score"] or 0)
        my_corr = int(row["correct_attempts"] or 0)
        my_att = int(row["attempts"] or 0)
        rank = 0
        if my_score > 0 or my_att > 0:
            better = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM user_stats s
                LEFT JOIN account_bindings b
                  ON UPPER(b.official_user_id) = UPPER(s.user_id)
                 AND b.official_platform = s.platform_name
                WHERE s.game = ?
                  AND b.official_user_id IS NULL
                  AND (s.score > 0 OR s.attempts > 0)
                  AND (
                      s.score > ?
                      OR (s.score = ? AND s.correct_attempts > ?)
                      OR (s.score = ? AND s.correct_attempts = ? AND s.attempts < ?)
                  )
                """,
                (game, my_score, my_score, my_corr, my_score, my_corr, my_att),
            ).fetchone()["cnt"]
            rank = int(better) + 1
        return {
            "score": my_score,
            "attempts": int(row["attempts"] or 0),
            "correct_attempts": my_corr,
            "correct_streak": int(row["correct_streak"] or 0),
            "max_correct_streak": int(row["max_correct_streak"] or 0),
            "sum_guesses": int(row["sum_guesses"] or 0),
            "best_guesses": int(row["best_guesses"] or 0),
            "rank": rank,
        }

    def get_all_user_scores(self, user_id: str, platform_name: str) -> dict[str, dict[str, Any]]:
        return {g: self.get_user_stats(user_id, platform_name, g) for g in VALID_GAMES}

    def get_ranking(
        self,
        game: str,
        limit: int = 20,
        *,
        group_id: str = "",
        blacklist: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            """
            SELECT
                s.user_id, s.platform_name, s.score, s.attempts, s.correct_attempts,
                s.sum_guesses, s.best_guesses, s.group_scores,
                COALESCE(NULLIF(p.custom_name, ''), NULLIF(p.user_name, ''), NULLIF(s.user_name, ''), '未知用户') AS display_name
            FROM user_stats s
            LEFT JOIN user_profiles p
              ON UPPER(p.user_id) = UPPER(s.user_id) AND p.platform_name = s.platform_name
            LEFT JOIN account_bindings b
              ON UPPER(b.official_user_id) = UPPER(s.user_id)
             AND b.official_platform = s.platform_name
            WHERE s.game = ?
              AND b.official_user_id IS NULL
              AND (s.score > 0 OR s.attempts > 0)
            ORDER BY s.score DESC, s.correct_attempts DESC, s.attempts ASC
            """,
            (game,),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            uid = str(r["user_id"])
            if group_id:
                gs = _parse_json_dict(r["group_scores"])
                g_score = int(gs.get(group_id, 0) or 0)
                if g_score <= 0:
                    continue
                score_val = g_score
            else:
                score_val = int(r["score"] or 0)
            is_bl = uid.casefold() in blacklist
            results.append(
                {
                    "user_id": uid,
                    "platform_name": str(r["platform_name"]),
                    "display_name": "[此用户已被BOT拉黑]" if is_bl else str(r["display_name"]),
                    "score": score_val,
                    "attempts": int(r["attempts"] or 0),
                    "correct_attempts": int(r["correct_attempts"] or 0),
                    "sum_guesses": int(r["sum_guesses"] or 0),
                    "best_guesses": int(r["best_guesses"] or 0),
                    "is_unbound_official": str(r["platform_name"]) == OFFICIAL_PLATFORM_NAME,
                }
            )
        if group_id:
            results.sort(key=lambda x: (-x["score"], -x["correct_attempts"], x["attempts"]))
        return results[: max(1, int(limit))]

    def get_song_mode_stats(self) -> list[dict[str, Any]]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT mode, total_attempts, correct_attempts FROM song_mode_stats ORDER BY total_attempts DESC"
        ).fetchall()
        return [
            {
                "mode": str(r["mode"]),
                "total_attempts": int(r["total_attempts"] or 0),
                "correct_attempts": int(r["correct_attempts"] or 0),
            }
            for r in rows
        ]

    def reset_song_mode_stats(self) -> int:
        with self._write_lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM song_mode_stats")
                conn.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
