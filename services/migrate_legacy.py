"""幂等无损迁移工具：将原 5 个 PJSK 娱乐插件 SQLite 与 session_servers.json 迁入 pjsk_games.db。

特性：
- 只读打开全部源库（mode=ro），绝不修改或删除旧库。
- 兼容原插件短目录名与 ``astrbot_plugin_*`` 完整目录名。
- 缺表容错（旧版数据库缺失 ``account_bindings`` / ``mode_stats`` 时自动跳过）。
- 默认安全合并（``overwrite=False``）：重复执行不会用旧库覆盖新库中更高的分数/次数。
- 支持首次启动自动迁移（仅当目标库为空且存在旧库时触发一次，并写入标记文件）。
- 支持命令行手动执行与 ``--dry-run`` 预览。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging

    logger = logging.getLogger("astrbot_plugin_pjsk_games")

try:
    from .common import DEFAULT_PLATFORM_NAME, atomic_write_text, normalize_platform_name
    from .db_service import DatabaseService
except ImportError:  # pragma: no cover - 支持作为独立脚本直接运行
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from services.common import DEFAULT_PLATFORM_NAME, atomic_write_text, normalize_platform_name
    from services.db_service import DatabaseService


# 每个游戏按优先级列出候选相对路径（兼容历史短目录名与 GitHub 仓库完整名）
LEGACY_DB_CANDIDATES: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    (
        "song",
        ("pjsk_guess_song/guess_song_data.db", "astrbot_plugin_pjsk_guess_song/guess_song_data.db"),
        "user_stats",
        "account_bindings",
    ),
    (
        "card",
        ("pjsk_guess_card/guess_card_data.db", "astrbot_plugin_pjsk_guess_card/guess_card_data.db"),
        "user_stats",
        "account_bindings",
    ),
    (
        "jacket",
        ("astrbot_plugin_pjsk_guess_jacket/guess_jacket_data.db", "pjsk_guess_jacket/guess_jacket_data.db"),
        "jacket_user_stats",
        "jacket_account_bindings",
    ),
    (
        "lyrics",
        ("astrbot_plugin_pjsk_guess_lyrics/guess_lyrics_data.db", "pjsk_guess_lyrics/guess_lyrics_data.db"),
        "user_stats",
        "account_bindings",
    ),
    (
        "wordle",
        ("pjsk_wordle/wordle.db", "astrbot_plugin_pjsk_wordle/wordle.db"),
        "user_stats",
        "account_bindings",
    ),
)

LEGACY_PREFS_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("pjsk_wordle/session_servers.json", "astrbot_plugin_pjsk_wordle/session_servers.json"),
    ("astrbot_plugin_pjsk_guess_lyrics/session_servers.json", "pjsk_guess_lyrics/session_servers.json"),
    ("astrbot_plugin_pjsk_guess_jacket/session_servers.json", "pjsk_guess_jacket/session_servers.json"),
    ("pjsk_guess_song/session_servers.json", "astrbot_plugin_pjsk_guess_song/session_servers.json"),
)


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _resolve_first_file(root: Path, rel_candidates: tuple[str, ...]) -> Optional[Path]:
    for rel in rel_candidates:
        candidate = root / rel
        if candidate.is_file():
            return candidate
    return None


def discover_legacy_dbs(plugin_data_root: Path) -> list[tuple[str, Path, str, str]]:
    """发现存在的旧库路径列表（每款游戏取首个匹配候选）。"""
    root = Path(plugin_data_root)
    found: list[tuple[str, Path, str, str]] = []
    if not root.is_dir():
        return found
    for game, rels, stbl, btbl in LEGACY_DB_CANDIDATES:
        p = _resolve_first_file(root, rels)
        if p is not None:
            found.append((game, p, stbl, btbl))
    return found


def migrate_all_legacy(
    plugin_data_root: Path,
    target_db_path: Path,
    target_prefs_path: Path,
    *,
    overwrite: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """执行五合一无损迁移并校验每款游戏的行数与分数/次数/正确数总和。

    - ``overwrite=False``（默认）：安全合并，保留目标库中已有的更高分数/次数。
    - ``overwrite=True``：强制以旧库数值覆盖同主键记录。
    - ``dry_run=True``：仅扫描并统计源库数据，不写入目标库或偏好文件。
    """
    root = Path(plugin_data_root)
    specs = discover_legacy_dbs(root)
    present_games = {g for g, _, _, _ in specs}
    summary: dict[str, Any] = {
        "games": {},
        "bindings": 0,
        "profiles": 0,
        "mode_stats": 0,
        "prefs": 0,
        "dry_run": dry_run,
        "overwrite": overwrite,
    }

    if dry_run:
        for game, _, _, _ in LEGACY_DB_CANDIDATES:
            if game not in present_games:
                summary["games"][game] = {"missing": True}
        for game, src_path, stbl, btbl in specs:
            src = _open_ro(src_path)
            try:
                if not _table_exists(src, stbl):
                    summary["games"][game] = {"missing": True, "path": str(src_path), "reason": f"missing table {stbl}"}
                    continue
                a_col = "games" if game == "wordle" else "attempts"
                c_col = "wins" if game == "wordle" else "correct_attempts"
                row = src.execute(
                    f"SELECT COUNT(*), COALESCE(SUM(score),0), COALESCE(SUM({a_col}),0), COALESCE(SUM({c_col}),0) FROM {stbl}"
                ).fetchone()
                summary["games"][game] = {
                    "path": str(src_path),
                    "src_rows": int(row[0]),
                    "score_sum": int(row[1]),
                    "attempts_sum": int(row[2]),
                    "correct_sum": int(row[3]),
                    "has_bindings": _table_exists(src, btbl),
                    "verified": True,
                }
                if _table_exists(src, btbl):
                    summary["bindings"] += int(src.execute(f"SELECT COUNT(*) FROM {btbl}").fetchone()[0])
                if game == "song" and _table_exists(src, "mode_stats"):
                    summary["mode_stats"] += int(src.execute("SELECT COUNT(*) FROM mode_stats").fetchone()[0])
            finally:
                src.close()
        merged_preview: dict[str, str] = {}
        for rels in LEGACY_PREFS_CANDIDATES:
            p = _resolve_first_file(root, rels)
            if p is None:
                continue
            try:
                obj = json.loads(p.read_text("utf-8-sig"))
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if str(v) in ("jp", "sc"):
                            merged_preview[str(k)] = str(v)
            except Exception:
                continue
        summary["prefs"] = len(merged_preview)
        summary["integrity"] = "dry_run"
        return summary

    db = DatabaseService(target_db_path)
    db.init_db()

    with db._write_lock:
        dst = db._connect()
        dst.execute("BEGIN IMMEDIATE")
        try:
            # 1. account_bindings（并集去重，幂等）
            for _, src_path, _, btbl in specs:
                src = _open_ro(src_path)
                try:
                    if not _table_exists(src, btbl):
                        continue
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
                finally:
                    src.close()

            # 2. user_stats + user_profiles（自定义名称优先级：card > jacket > lyrics）
            for game, _, _, _ in LEGACY_DB_CANDIDATES:
                if game not in present_games:
                    summary["games"][game] = {"missing": True}
            stats_upsert_sql = (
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
                """
                if overwrite
                else """
                INSERT INTO user_stats (
                    user_id, platform_name, game, user_name, score, attempts, correct_attempts,
                    correct_streak, max_correct_streak, sum_guesses, best_guesses,
                    group_scores, group_daily_plays, last_listen_date, daily_listen_songs
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, platform_name, game) DO UPDATE SET
                    user_name = COALESCE(NULLIF(excluded.user_name, ''), user_stats.user_name),
                    score = MAX(user_stats.score, excluded.score),
                    attempts = MAX(user_stats.attempts, excluded.attempts),
                    correct_attempts = MAX(user_stats.correct_attempts, excluded.correct_attempts),
                    correct_streak = MAX(user_stats.correct_streak, excluded.correct_streak),
                    max_correct_streak = MAX(user_stats.max_correct_streak, excluded.max_correct_streak),
                    sum_guesses = MAX(user_stats.sum_guesses, excluded.sum_guesses),
                    best_guesses = CASE
                        WHEN user_stats.best_guesses > 0 AND excluded.best_guesses > 0 THEN MIN(user_stats.best_guesses, excluded.best_guesses)
                        WHEN excluded.best_guesses > 0 THEN excluded.best_guesses
                        ELSE user_stats.best_guesses
                    END,
                    group_scores = CASE WHEN user_stats.group_scores IN ('', '{}') THEN excluded.group_scores ELSE user_stats.group_scores END,
                    group_daily_plays = CASE WHEN user_stats.group_daily_plays IN ('', '{}') THEN excluded.group_daily_plays ELSE user_stats.group_daily_plays END,
                    last_listen_date = CASE WHEN user_stats.last_listen_date = '' THEN excluded.last_listen_date ELSE user_stats.last_listen_date END,
                    daily_listen_songs = MAX(user_stats.daily_listen_songs, excluded.daily_listen_songs)
                """
            )
            for game, src_path, stbl, _ in specs:
                src = _open_ro(src_path)
                try:
                    if not _table_exists(src, stbl):
                        summary["games"][game] = {"missing": True, "path": str(src_path)}
                        continue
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
                            stats_upsert_sql,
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
                    if game == "song" and _table_exists(src, "mode_stats"):
                        mode_sql = (
                            """
                            INSERT INTO song_mode_stats (mode, total_attempts, correct_attempts)
                            VALUES (?, ?, ?)
                            ON CONFLICT(mode) DO UPDATE SET
                                total_attempts = excluded.total_attempts,
                                correct_attempts = excluded.correct_attempts
                            """
                            if overwrite
                            else """
                            INSERT INTO song_mode_stats (mode, total_attempts, correct_attempts)
                            VALUES (?, ?, ?)
                            ON CONFLICT(mode) DO UPDATE SET
                                total_attempts = MAX(song_mode_stats.total_attempts, excluded.total_attempts),
                                correct_attempts = MAX(song_mode_stats.correct_attempts, excluded.correct_attempts)
                            """
                        )
                        for mr in src.execute("SELECT mode, total_attempts, correct_attempts FROM mode_stats"):
                            dst.execute(
                                mode_sql,
                                (str(mr["mode"]), int(mr["total_attempts"] or 0), int(mr["correct_attempts"] or 0)),
                            )

                    chk = dst.execute(
                        "SELECT COUNT(*), COALESCE(SUM(score),0), COALESCE(SUM(attempts),0), COALESCE(SUM(correct_attempts),0) FROM user_stats WHERE game = ?",
                        (game,),
                    ).fetchone()
                    ok = (
                        (chk[0] == len(rows) and chk[1] == src_score and chk[2] == src_att and chk[3] == src_cor)
                        if overwrite
                        else (chk[0] >= len(rows) and chk[1] >= src_score and chk[2] >= src_att and chk[3] >= src_cor)
                    )
                    summary["games"][game] = {
                        "path": str(src_path),
                        "rows": chk[0],
                        "src_rows": len(rows),
                        "score_sum": chk[1],
                        "attempts_sum": chk[2],
                        "correct_sum": chk[3],
                        "verified": ok,
                    }
                    if not ok:
                        raise RuntimeError(
                            f"迁移校验失败 ({game}): dst={tuple(chk)} src={(len(rows), src_score, src_att, src_cor)}"
                        )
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
            if dst.in_transaction:
                dst.execute("ROLLBACK")
            raise
        finally:
            db.close_all()

    # 3. 合并 session_servers.json（优先级：song > jacket > lyrics > wordle，且不覆盖已有目标偏好）
    merged_prefs: dict[str, str] = {}
    for rels in LEGACY_PREFS_CANDIDATES:
        p = _resolve_first_file(root, rels)
        if p is None:
            continue
        try:
            obj = json.loads(p.read_text("utf-8-sig"))
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if str(v) in ("jp", "sc"):
                        merged_prefs[str(k)] = str(v)
        except Exception:
            continue
    if not overwrite and target_prefs_path.is_file():
        try:
            existing = json.loads(target_prefs_path.read_text("utf-8-sig"))
            if isinstance(existing, dict):
                for k, v in existing.items():
                    if str(v) in ("jp", "sc"):
                        merged_prefs[str(k)] = str(v)
        except Exception:
            pass
    if merged_prefs:
        atomic_write_text(target_prefs_path, json.dumps(merged_prefs, ensure_ascii=False, indent=2))
    summary["prefs"] = len(merged_prefs)
    return summary


def auto_migrate_if_empty(
    plugin_data_root: Path,
    target_db_path: Path,
    target_prefs_path: Path,
    marker_path: Path,
) -> Optional[dict[str, Any]]:
    """首次启动自动迁移守卫：仅在无标记文件、目标库为空且存在旧库时运行一次。"""
    if marker_path.is_file():
        return None
    if not discover_legacy_dbs(plugin_data_root):
        return None
    db = DatabaseService(target_db_path)
    try:
        db.init_db()
        conn = db._connect()
        existing_rows = int(conn.execute("SELECT COUNT(*) FROM user_stats").fetchone()[0])
    finally:
        db.close_all()
    if existing_rows > 0:
        atomic_write_text(
            marker_path,
            json.dumps({"skipped": "target_not_empty", "rows": existing_rows, "at": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False, indent=2),
        )
        return None

    res = migrate_all_legacy(plugin_data_root, target_db_path, target_prefs_path, overwrite=False, dry_run=False)
    payload = {"migrated_at": time.strftime("%Y-%m-%d %H:%M:%S"), **res}
    atomic_write_text(marker_path, json.dumps(payload, ensure_ascii=False, indent=2))
    logger.info(
        f"[pjsk_games] 首次启动已自动从旧版五插件无损迁移："
        f"bindings={res['bindings']} profiles={res['profiles']} prefs={res['prefs']} integrity={res['integrity']}"
    )
    return res


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="将原 5 个 PJSK 娱乐插件数据幂等无损迁入 astrbot_plugin_pjsk_games")
    parser.add_argument("--data-root", type=Path, required=True, help="AstrBot plugin_data 目录，例如 /AstrBot/data/plugin_data")
    parser.add_argument("--target-db", type=Path, default=None, help="目标 pjsk_games.db 路径（默认 <data-root>/astrbot_plugin_pjsk_games/pjsk_games.db）")
    parser.add_argument("--target-prefs", type=Path, default=None, help="目标 session_servers.json 路径（默认 <data-root>/astrbot_plugin_pjsk_games/session_servers.json）")
    parser.add_argument("--overwrite", action="store_true", help="强制用旧库数据覆盖目标库同主键记录（默认仅保留更高值）")
    parser.add_argument("--dry-run", action="store_true", help="仅检查源库统计与校验，不写入任何文件")
    args = parser.parse_args(argv)

    target_dir = args.data_root / "astrbot_plugin_pjsk_games"
    target_db = args.target_db or (target_dir / "pjsk_games.db")
    target_prefs = args.target_prefs or (target_dir / "session_servers.json")
    result = migrate_all_legacy(
        args.data_root,
        target_db,
        target_prefs,
        overwrite=args.overwrite,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
