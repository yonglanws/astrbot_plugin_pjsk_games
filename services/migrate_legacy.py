"""幂等无损迁移工具：将原 5 个 PJSK 娱乐插件 SQLite 与 session_servers.json 迁入 pjsk_games.db。

只读打开全部源库（mode=ro），绝不修改或删除旧库。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .common import DEFAULT_PLATFORM_NAME, atomic_write_text, normalize_platform_name
from .db_service import DatabaseService


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def migrate_all_legacy(
    plugin_data_root: Path,
    target_db_path: Path,
    target_prefs_path: Path,
) -> dict[str, Any]:
    """执行五合一无损迁移并校验每款游戏的行数与分数/次数/正确数总和。"""
    db = DatabaseService(target_db_path)
    db.init_db()
    summary: dict[str, Any] = {"games": {}, "bindings": 0, "profiles": 0, "mode_stats": 0, "prefs": 0}

    specs = [
        ("song", plugin_data_root / "pjsk_guess_song" / "guess_song_data.db", "user_stats", "account_bindings"),
        ("card", plugin_data_root / "pjsk_guess_card" / "guess_card_data.db", "user_stats", "account_bindings"),
        ("jacket", plugin_data_root / "astrbot_plugin_pjsk_guess_jacket" / "guess_jacket_data.db", "jacket_user_stats", "jacket_account_bindings"),
        ("lyrics", plugin_data_root / "astrbot_plugin_pjsk_guess_lyrics" / "guess_lyrics_data.db", "user_stats", "account_bindings"),
        ("wordle", plugin_data_root / "pjsk_wordle" / "wordle.db", "user_stats", "account_bindings"),
    ]

    with db._write_lock:
        dst = db._connect()
        dst.execute("BEGIN IMMEDIATE")
        try:
            # 1. account_bindings（并集去重，幂等）
            seen_b = 0
            for _, src_path, _, btbl in specs:
                if not src_path.is_file():
                    continue
                src = _open_ro(src_path)
                try:
                    for r in src.execute(f"SELECT official_platform, official_user_id, qq_user_id, bound_at FROM {btbl}"):
                        dst.execute(
                            """
                            INSERT INTO account_bindings (official_platform, official_user_id, qq_user_id, bound_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(official_platform, official_user_id) DO NOTHING
                            """,
                            (
                                normalize_platform_name(r["official_platform"]),
                                str(r["official_user_id"]).strip(),
                                str(r["qq_user_id"]).strip(),
                                str(r["bound_at"] or ""),
                            ),
                        )
                        seen_b += 1
                finally:
                    src.close()

            # 2. user_stats + user_profiles（自定义名称优先级：card > jacket > lyrics）
            for game, src_path, stbl, _ in specs:
                if not src_path.is_file():
                    summary["games"][game] = {"missing": True}
                    continue
                src = _open_ro(src_path)
                try:
                    cols = {r["name"] for r in src.execute(f"PRAGMA table_info({stbl})")}
                    rows = src.execute(f"SELECT * FROM {stbl}").fetchall()
                    src_score = 0
                    src_att = 0
                    src_cor = 0
                    for r in rows:
                        rd = dict(r)
                        uid = str(rd["user_id"]).strip()
                        plat = normalize_platform_name(rd.get("platform_name") or DEFAULT_PLATFORM_NAME)
                        uname = str(rd.get("user_name") or "").strip()
                        cname = str(rd.get("custom_name") or "").strip() or None
                        score = int(rd.get("score") or 0)
                        if game == "wordle":
                            att = int(rd.get("games") or 0)
                            cor = int(rd.get("wins") or 0)
                        else:
                            att = int(rd.get("attempts") or 0)
                            cor = int(rd.get("correct_attempts") or 0)
                        src_score += score
                        src_att += att
                        src_cor += cor

                        dst.execute(
                            """
                            INSERT INTO user_stats (
                                user_id, platform_name, game, user_name, score, attempts, correct_attempts,
                                correct_streak, max_correct_streak, sum_guesses, best_guesses,
                                group_scores, group_daily_plays, last_listen_date, daily_listen_songs
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(user_id, platform_name, game) DO UPDATE SET
                                user_name = COALESCE(NULLIF(excluded.user_name, ''), user_stats.user_name),
                                score = excluded.score,
                                attempts = excluded.attempts,
                                correct_attempts = excluded.correct_attempts,
                                correct_streak = excluded.correct_streak,
                                max_correct_streak = excluded.max_correct_streak,
                                sum_guesses = excluded.sum_guesses,
                                best_guesses = excluded.best_guesses,
                                group_scores = excluded.group_scores,
                                group_daily_plays = excluded.group_daily_plays,
                                last_listen_date = excluded.last_listen_date,
                                daily_listen_songs = excluded.daily_listen_songs
                            """,
                            (
                                uid,
                                plat,
                                game,
                                uname,
                                score,
                                att,
                                cor,
                                int(rd.get("correct_streak") or 0) if "correct_streak" in cols else 0,
                                int(rd.get("max_correct_streak") or 0) if "max_correct_streak" in cols else 0,
                                int(rd.get("sum_guesses") or 0) if "sum_guesses" in cols else 0,
                                int(rd.get("best_guesses") or 0) if "best_guesses" in cols else 0,
                                str(rd.get("group_scores") or "{}") if "group_scores" in cols else "{}",
                                str(rd.get("group_daily_plays") or "{}") if "group_daily_plays" in cols else "{}",
                                str(rd.get("last_listen_date") or "") if "last_listen_date" in cols else "",
                                int(rd.get("daily_listen_songs") or 0) if "daily_listen_songs" in cols else 0,
                            ),
                        )

                        if uname or cname:
                            # 仅在目标尚无 custom_name 时写入（按 card -> jacket -> lyrics 顺序优先保留）
                            dst.execute(
                                """
                                INSERT INTO user_profiles (user_id, platform_name, user_name, custom_name)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(user_id, platform_name) DO UPDATE SET
                                    user_name = COALESCE(NULLIF(user_profiles.user_name, ''), excluded.user_name),
                                    custom_name = COALESCE(NULLIF(user_profiles.custom_name, ''), excluded.custom_name)
                                """,
                                (uid, plat, uname, cname),
                            )

                    # mode_stats (song only)
                    if game == "song":
                        tbl_exists = src.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mode_stats'"
                        ).fetchone()
                        if tbl_exists:
                            for mr in src.execute("SELECT mode, total_attempts, correct_attempts FROM mode_stats"):
                                dst.execute(
                                    """
                                    INSERT INTO song_mode_stats (mode, total_attempts, correct_attempts)
                                    VALUES (?, ?, ?)
                                    ON CONFLICT(mode) DO UPDATE SET
                                        total_attempts = excluded.total_attempts,
                                        correct_attempts = excluded.correct_attempts
                                    """,
                                    (str(mr["mode"]), int(mr["total_attempts"] or 0), int(mr["correct_attempts"] or 0)),
                                )

                    chk = dst.execute(
                        "SELECT COUNT(*), COALESCE(SUM(score),0), COALESCE(SUM(attempts),0), COALESCE(SUM(correct_attempts),0) FROM user_stats WHERE game = ?",
                        (game,),
                    ).fetchone()
                    ok = (
                        chk[0] == len(rows)
                        and chk[1] == src_score
                        and chk[2] == src_att
                        and chk[3] == src_cor
                    )
                    summary["games"][game] = {
                        "rows": chk[0],
                        "src_rows": len(rows),
                        "score_sum": chk[1],
                        "attempts_sum": chk[2],
                        "correct_sum": chk[3],
                        "verified": ok,
                    }
                    if not ok:
                        raise RuntimeError(f"迁移校验失败 ({game}): dst={tuple(chk)} src={(len(rows), src_score, src_att, src_cor)}")
                finally:
                    src.close()

            summary["bindings"] = dst.execute("SELECT COUNT(*) FROM account_bindings").fetchone()[0]
            summary["profiles"] = dst.execute("SELECT COUNT(*) FROM user_profiles").fetchone()[0]
            summary["mode_stats"] = dst.execute("SELECT COUNT(*) FROM song_mode_stats").fetchone()[0]
            ic = dst.execute("PRAGMA integrity_check").fetchone()[0]
            summary["integrity"] = ic
            if ic != "ok":
                raise RuntimeError(f"目标库完整性校验失败: {ic}")
            dst.execute("COMMIT")
        except Exception:
            dst.execute("ROLLBACK")
            raise
        finally:
            db.close_all()

    # 3. 合并 session_servers.json（优先级：song > jacket > lyrics > wordle）
    merged_prefs: dict[str, str] = {}
    for p in (
        plugin_data_root / "pjsk_wordle" / "session_servers.json",
        plugin_data_root / "astrbot_plugin_pjsk_guess_lyrics" / "session_servers.json",
        plugin_data_root / "astrbot_plugin_pjsk_guess_jacket" / "session_servers.json",
        plugin_data_root / "pjsk_guess_song" / "session_servers.json",
    ):
        if not p.is_file():
            continue
        try:
            obj = json.loads(p.read_text("utf-8-sig"))
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if str(v) in ("jp", "sc"):
                        merged_prefs[str(k)] = str(v)
        except Exception:
            continue
    if merged_prefs:
        atomic_write_text(target_prefs_path, json.dumps(merged_prefs, ensure_ascii=False, indent=2))
    summary["prefs"] = len(merged_prefs)
    return summary
