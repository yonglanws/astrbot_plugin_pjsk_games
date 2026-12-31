"""astrbot_plugin_pjsk_games 综合测试套件：迁移、核心服务、防冲突、QQ 官机与端到端校验。"""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest
from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PKG_PARENT = PLUGIN_DIR.parent
if str(PKG_PARENT) not in sys.path:
    sys.path.insert(0, str(PKG_PARENT))

from astrbot_plugin_pjsk_games.binding_adapter import BindingAdapter
from astrbot_plugin_pjsk_games.services.asset_service import AssetService
from astrbot_plugin_pjsk_games.services.common import (
    QQ_OFFICIAL_PASSIVE_LIMIT,
    SessionLockRegistry,
    can_send_passive,
    escape_markdown_inline,
    expand_slash_aliases,
    is_group_allowed,
    mask_user_id,
    normalize_text,
    send_markdown_with_fallback,
)
from astrbot_plugin_pjsk_games.services.db_service import DatabaseService
from astrbot_plugin_pjsk_games.services.effect_service import apply_effect_sync, choose_effect
from astrbot_plugin_pjsk_games.services.lyrics_service import (
    LyricsService,
    decode_lrc_bytes,
    format_snippet_text,
    parse_lrc_pairs,
    select_snippet_pairs,
)
from astrbot_plugin_pjsk_games.services.master_data_service import (
    DERIVED_RULE,
    MasterDataService,
    _build_derived_songs_sync,
    _parse_bpm_map,
    _parse_moesekai_alias_map,
    _parse_translation_map,
)
from astrbot_plugin_pjsk_games.services.migrate_legacy import migrate_all_legacy
from astrbot_plugin_pjsk_games.services.render_service import RenderService
from astrbot_plugin_pjsk_games.services.wordle_service import (
    SongMatcher,
    WordleGame,
    check_song_answer_text,
    compare_songs,
    score_for_guess_count,
)


def _create_legacy_dbs(root: Path) -> None:
    def _mk(rel: str, sqls: list[str]) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(p))
        for s in sqls:
            c.execute(s)
        c.commit()
        c.close()

    _mk(
        "pjsk_guess_song/guess_song_data.db",
        [
            "CREATE TABLE account_bindings (official_platform TEXT, official_user_id TEXT, qq_user_id TEXT, bound_at TEXT, PRIMARY KEY (official_platform, official_user_id))",
            "INSERT INTO account_bindings VALUES ('qq_official', 'AAAA' || '0000000000000000000000000000', '10001', '2026-01-01')",
            "CREATE TABLE mode_stats (mode TEXT PRIMARY KEY, total_attempts INTEGER, correct_attempts INTEGER)",
            "INSERT INTO mode_stats VALUES ('普通', 10, 7)",
            "CREATE TABLE user_stats (user_id TEXT, user_name TEXT, platform_name TEXT, score INTEGER, attempts INTEGER, correct_attempts INTEGER, last_played_date TEXT, daily_games_played INTEGER, last_listen_date TEXT, daily_listen_songs INTEGER, group_scores TEXT, correct_streak INTEGER, max_correct_streak INTEGER, group_daily_plays TEXT, PRIMARY KEY (user_id, platform_name))",
            "INSERT INTO user_stats VALUES ('10001', '一歌', 'aiocqhttp', 25, 30, 20, '2026-12-30', 3, '', 0, '{\"g1\": 15}', 2, 5, '{}')",
        ],
    )
    _mk(
        "pjsk_guess_card/guess_card_data.db",
        [
            "CREATE TABLE account_bindings (official_platform TEXT, official_user_id TEXT, qq_user_id TEXT, bound_at TEXT, PRIMARY KEY (official_platform, official_user_id))",
            "INSERT INTO account_bindings VALUES ('qq_official', 'AAAA' || '0000000000000000000000000000', '10001', '2026-01-01')",
            "CREATE TABLE user_stats (user_id TEXT, user_name TEXT, custom_name TEXT, score INTEGER, attempts INTEGER, correct_attempts INTEGER, last_play_date TEXT, daily_plays INTEGER, platform_name TEXT, PRIMARY KEY (user_id, platform_name))",
            "INSERT INTO user_stats VALUES ('10001', '一歌', 'Leo一歌', 40, 25, 22, '2026-12-30', 2, 'aiocqhttp')",
        ],
    )
    _mk(
        "astrbot_plugin_pjsk_guess_jacket/guess_jacket_data.db",
        [
            "CREATE TABLE jacket_account_bindings (official_platform TEXT, official_user_id TEXT, qq_user_id TEXT, bound_at TEXT, PRIMARY KEY (official_platform, official_user_id))",
            "CREATE TABLE jacket_user_stats (user_id TEXT, user_name TEXT, custom_name TEXT, platform_name TEXT, score INTEGER, attempts INTEGER, correct_attempts INTEGER, last_play_date TEXT, daily_plays INTEGER, PRIMARY KEY (user_id, platform_name))",
            "INSERT INTO jacket_user_stats VALUES ('10001', '一歌', '旧昵称', 'aiocqhttp', 12, 15, 10, '2026-12-30', 1)",
        ],
    )
    _mk(
        "astrbot_plugin_pjsk_guess_lyrics/guess_lyrics_data.db",
        [
            "CREATE TABLE account_bindings (official_platform TEXT, official_user_id TEXT, qq_user_id TEXT, bound_at TEXT, PRIMARY KEY (official_platform, official_user_id))",
            "CREATE TABLE user_stats (user_id TEXT, user_name TEXT, custom_name TEXT, score INTEGER, attempts INTEGER, correct_attempts INTEGER, last_play_date TEXT, daily_plays INTEGER, platform_name TEXT, PRIMARY KEY (user_id, platform_name))",
            "INSERT INTO user_stats VALUES ('20002', '咲希', '咲希酱', 8, 9, 8, '2026-12-30', 1, 'aiocqhttp')",
        ],
    )
    _mk(
        "pjsk_wordle/wordle.db",
        [
            "CREATE TABLE account_bindings (official_platform TEXT, official_user_id TEXT, qq_user_id TEXT, bound_at TEXT, PRIMARY KEY (official_platform, official_user_id))",
            "CREATE TABLE user_stats (user_id TEXT, user_name TEXT, platform_name TEXT, score INTEGER, games INTEGER, wins INTEGER, sum_guesses INTEGER, best_guesses INTEGER, group_scores TEXT, PRIMARY KEY (user_id, platform_name))",
            "INSERT INTO user_stats VALUES ('10001', '一歌', 'aiocqhttp', 11, 4, 3, 14, 3, '{\"g1\": 11}')",
        ],
    )
    (root / "pjsk_guess_song" / "session_servers.json").write_text('{"g1":"sc","g2":"jp"}', encoding="utf-8")
    (root / "astrbot_plugin_pjsk_guess_jacket" / "session_servers.json").write_text('{"g1":"jp","g3":"sc"}', encoding="utf-8")


def test_lossless_five_db_migration_and_idempotency(tmp_path: Path):
    _create_legacy_dbs(tmp_path)
    target = tmp_path / "pjsk_games.db"
    prefs = tmp_path / "session_servers.json"

    res1 = migrate_all_legacy(tmp_path, target, prefs)
    assert res1["integrity"] == "ok"
    assert res1["bindings"] == 1
    assert res1["mode_stats"] == 1
    for g in ("song", "card", "jacket", "lyrics", "wordle"):
        assert res1["games"][g]["verified"] is True

    # 幂等再跑一次，不翻倍、不报错
    res2 = migrate_all_legacy(tmp_path, target, prefs)
    assert res2["games"]["song"]["score_sum"] == 25
    assert res2["games"]["card"]["score_sum"] == 40
    assert res2["games"]["jacket"]["score_sum"] == 12
    assert res2["games"]["lyrics"]["score_sum"] == 8
    assert res2["games"]["wordle"]["score_sum"] == 11

    db = DatabaseService(target)
    try:
        # 自定义名称优先保留 card > jacket
        _, cname = db.get_profile("10001", "aiocqhttp")
        assert cname == "Leo一歌"
        # session_servers 优先级 song > jacket
        pobj = json.loads(prefs.read_text("utf-8"))
        assert pobj == {"g1": "sc", "g2": "jp", "g3": "sc"}
    finally:
        db.close_all()


def test_migration_candidate_dirs_missing_bindings_safe_merge_and_auto(tmp_path: Path):
    from astrbot_plugin_pjsk_games.services.migrate_legacy import auto_migrate_if_empty

    # 使用 astrbot_plugin_* 完整目录名且故意省略 account_bindings 表
    song_dir = tmp_path / "astrbot_plugin_pjsk_guess_song"
    song_dir.mkdir(parents=True)
    sdb = song_dir / "guess_song_data.db"
    c = sqlite3.connect(sdb)
    c.execute("CREATE TABLE user_stats (user_id TEXT, user_name TEXT, platform_name TEXT, score INTEGER, attempts INTEGER, correct_attempts INTEGER, PRIMARY KEY (user_id, platform_name))")
    c.execute("INSERT INTO user_stats VALUES ('u1', '一歌', 'aiocqhttp', 10, 12, 10)")
    c.commit()
    c.close()

    target = tmp_path / "astrbot_plugin_pjsk_games" / "pjsk_games.db"
    prefs = tmp_path / "astrbot_plugin_pjsk_games" / "session_servers.json"
    marker = tmp_path / "astrbot_plugin_pjsk_games" / "migration_done.json"

    # dry-run 不创建目标库
    dry = migrate_all_legacy(tmp_path, target, prefs, dry_run=True)
    assert dry["dry_run"] is True and dry["games"]["song"]["score_sum"] == 10
    assert not target.exists()

    # 首次启动自动迁移
    res = auto_migrate_if_empty(tmp_path, target, prefs, marker)
    assert res is not None and res["games"]["song"]["verified"] is True
    assert marker.is_file()
    # 再次调用自动迁移直接跳过
    assert auto_migrate_if_empty(tmp_path, target, prefs, marker) is None

    # 模拟迁移后玩家在新库又赢了分，再次安全迁移绝不能回滚降分
    db = DatabaseService(target)
    try:
        db.record_round_results("song", [{"user_id": "u1", "platform_name": "aiocqhttp", "user_name": "一歌", "score_delta": 5, "attempts_delta": 1, "correct_delta": 1}])
    finally:
        db.close_all()

    res2 = migrate_all_legacy(tmp_path, target, prefs, overwrite=False)
    assert res2["games"]["song"]["score_sum"] == 15


def test_db_atomic_daily_reserve_binding_and_ranking(tmp_path: Path):
    db = DatabaseService(tmp_path / "pjsk_games.db")
    db.init_db()
    try:
        ok1, c1 = db.reserve_daily_play("u1", "aiocqhttp", "song", 2, per_game=True)
        ok2, c2 = db.reserve_daily_play("u1", "aiocqhttp", "song", 2, per_game=True)
        ok3, c3 = db.reserve_daily_play("u1", "aiocqhttp", "song", 2, per_game=True)
        assert (ok1, c1) == (True, 1)
        assert (ok2, c2) == (True, 2)
        assert (ok3, c3) == (False, 2)
        db.release_daily_play("u1", "aiocqhttp", "song", per_game=True)
        ok4, c4 = db.reserve_daily_play("u1", "aiocqhttp", "song", 2, per_game=True)
        assert (ok4, c4) == (True, 2)

        # 官机与 QQ 历史合并 + 大小写无关 + 0 分不上榜
        off1 = "a" * 32
        off2 = "b" * 32
        off3 = "c" * 32
        db.record_round_results("song", [{"user_id": off1, "platform_name": "qq_official", "user_name": "Off1", "score_delta": 5, "attempts_delta": 1, "correct_delta": 1}], group_id="g1")
        db.record_round_results("card", [{"user_id": off1, "platform_name": "qq_official", "user_name": "Off1", "score_delta": 7, "attempts_delta": 1, "correct_delta": 1}])
        db.set_custom_name("zero_user", "aiocqhttp", "Zero", "零分测试")

        ok_b1, _, _ = db.bind_official_account("qq_official", off1.upper(), "99999", force=False)
        ok_b2, _, _ = db.bind_official_account("qq_official", off2, "99999", force=False)
        ok_b3, msg_b3, _ = db.bind_official_account("qq_official", off3, "99999", force=False)
        assert ok_b1 is True and ok_b2 is True and ok_b3 is False and "上限" in msg_b3

        assert db.get_user_stats("99999", "aiocqhttp", "song")["score"] == 5
        assert db.get_user_stats("99999", "aiocqhttp", "card")["score"] == 7
        rank_rows = db.get_ranking("song", 20)
        assert [r["user_id"] for r in rank_rows] == ["99999"]
    finally:
        db.close_all()


@pytest.mark.asyncio
async def test_binding_adapter_default_force_false(tmp_path: Path):
    db = DatabaseService(tmp_path / "pjsk_games.db")
    db.init_db()

    class _P:
        pass

    p = _P()
    p.db = db
    ad = BindingAdapter(p)
    assert (await ad.bind("qq_official", "1" * 32, "123456"))["status"] == "ok"
    assert (await ad.bind("qq_official", "2" * 32, "123456"))["status"] == "ok"
    assert (await ad.bind("qq_official", "3" * 32, "123456"))["status"] == "rejected"
    assert (await ad.health())["status"] == "ok"
    db.close_all()


def test_lyrics_parser_fixes_real_corpus():
    lsvc = LyricsService(PLUGIN_DIR / "resources" / "lyrics")
    assert len(lsvc.available_ids) > 500
    # 之前已知错位/制作人泄露的真实曲目：484 / 187 / 100
    for mid in (484, 187, 100):
        pairs = lsvc.get_pairs_sync(mid)
        assert len(pairs) >= 5, f"{mid}.lrc pairs too short"
        # 不应残留 Guitar：/ Mix：制作人行
        for jp, zh in pairs[:5]:
            assert "Guitar：" not in jp and "Mix：" not in jp
    # 编码探测不应把 GBK 误判为 UTF-16
    gbk_bytes = "测试中文歌词\n".encode("gbk")
    assert "测试中文歌词" in decode_lrc_bytes(gbk_bytes)
    txt = format_snippet_text([("変わらない", "不会改变")])
    assert "原：" in txt and "译：" in txt
    win = select_snippet_pairs([("a", "b"), ("c", "d"), ("e", "f"), ("g", "h")], count=2)
    assert len(win) == 2


def test_wordle_matching_forfeit_and_jacket_guard():
    songs = [
        {"id": 1, "title": "Tell Your World", "cn": "传达给你的世界", "aliases": ["tyw"], "publishedAt": "2020-09-30", "newlyWritten": False, "category": "虚拟歌手", "composer": "kz", "bpm": 150, "master": 26, "append": False},
        {"id": 2, "title": "千本桜", "cn": "千本樱", "aliases": ["qb"], "publishedAt": "2020-10-01", "newlyWritten": False, "category": "虚拟歌手", "composer": "黒うさP", "bpm": 154, "master": 32, "append": True},
    ]
    matcher = SongMatcher(songs)
    # 精确匹配另一首歌时，permissive 模式也绝不能误判给目标歌
    ok, _ = check_song_answer_text(songs[0], "千本樱", matcher.exact_ids, mode="permissive")
    assert ok is False
    # 短缩写仍允许（尊重 guess_jacket v1.4.3）
    ok2, _ = check_song_answer_text(songs[0], "ty", matcher.exact_ids, mode="permissive")
    assert ok2 is True
    # strict 模式拒绝过短子串
    ok3, _ = check_song_answer_text(songs[0], "ty", matcher.exact_ids, mode="strict")
    assert ok3 is False

    # forfeit 不覆盖终局 win / fail
    g = WordleGame(target=songs[0], server="jp", max_guesses=1)
    st, _ = g.submit_guess(songs[1])
    assert st == "fail"
    assert g.forfeit("quit") is False
    assert g.end_reason == "fail"
    assert score_for_guess_count(1, 12) == 4


def test_effects_and_render_smoke(tmp_path: Path):
    src = Image.new("RGB", (1200, 900), (120, 160, 210))
    for eff in ("heavy_blur", "shuffle_blocks_easy", "horizontal_slice", "vertical_slice", "crop_area", "two_strips", "three_strips"):
        out = apply_effect_sync(src, eff, {})
        assert out.size[0] > 0 and out.size[1] > 0
        out.close()
    src.close()

    rs = RenderService(PLUGIN_DIR / "resources", tmp_path / "out")
    opts = [{"id": 1, "title": "Tell Your World", "cn": "", "category": "虚拟歌手"}] * 10
    p1 = rs.render_song_options_sync(opts, [None] * 10)
    assert p1.is_file()
    p2 = rs.render_lyrics_card_sync([("こんにちは", "你好"), ("世界", "世界")])
    assert p2.is_file()
    p3 = rs.render_ranking_sync("song", [{"user_id": "a" * 32, "display_name": "测试🎉", "score": 10, "attempts": 5, "correct_attempts": 4, "is_unbound_official": True}])
    assert p3.is_file()
    p4 = rs.render_wordle_board_sync([], max_guesses=12)
    assert p4.is_file()
    p5 = rs.render_help_sync("国服")
    assert p5.is_file()
    p6 = rs.render_mode_stats_sync([{"mode": "普通", "total_attempts": 10, "correct_attempts": 6}])
    assert p6.is_file()


def test_common_security_and_official_helpers():
    assert mask_user_id("A" * 32) == "AAAA…AAAA"
    assert mask_user_id("123456") == "123456"
    esc = escape_markdown_inline('<qqbot-cmd-input text="x" /> *abc*')
    assert "<" not in esc and ">" not in esc and "*" not in esc
    # 群白名单放行私聊
    class _PrivEv:
        def get_group_id(self):
            return ""
    assert is_group_allowed(_PrivEv(), {"group_whitelist": ["12345"]}) is True
    # 确认没有裸全局「退出」别名冲突逻辑（只检查工具函数展开）
    aliases = expand_slash_aliases("退出自动模式", ("停止自动猜歌",))
    assert "/退出自动模式" in aliases and "退出" not in aliases


def test_master_extras_envelopes_and_startup_rebuild(tmp_path: Path):
    # 生产真实 envelope 格式
    t_env = {
        "artist": {"kz": "kz"},
        "title": {"Tell Your World": "传达给你的世界", "ロキ": "罗辑"},
        "vocalCaption": {"sekai": "世界"},
    }
    assert _parse_translation_map(t_env) == {"Tell Your World": "传达给你的世界", "ロキ": "罗辑"}
    # 平铺格式与同名曲目 title 兜底
    assert _parse_translation_map({"title": {"zh": "标题曲"}, "abc": "甲"}) == {"title": "标题曲", "abc": "甲"}

    a_env = {
        "generated_at": "2026-03-26T02:02:16Z",
        "source": {},
        "musics": [{"music_id": 1, "title": "Tell Your World", "aliases": ["tyw", "谷歌"]}],
    }
    assert _parse_moesekai_alias_map(a_env) == {1: ["tyw", "谷歌"]}
    assert _parse_moesekai_alias_map({"1": ["tyw"]}) == {1: ["tyw"]}
    assert _parse_moesekai_alias_map([{"musicId": 2, "aliases": ["rk"]}]) == {2: ["rk"]}

    b_env = {
        "generated_at": "2026-03-26T02:02:16Z",
        "songs": [
            {"music_id": 1, "title": "Tell Your World", "bpm": 150.0, "bpms": [150.0]},
            {"music_id": 2, "title": "NoScalar", "bpms": [182.6]},
        ],
    }
    assert _parse_bpm_map(b_env) == {1: 150, 2: 183}
    assert _parse_bpm_map({"1": 150}) == {1: 150}

    # 真实内置 resources/aliases.json 解析校验
    bundled_aliases = json.loads((PLUGIN_DIR / "resources" / "aliases.json").read_text("utf-8-sig"))
    parsed_bundled = _parse_moesekai_alias_map(bundled_aliases)
    assert len(parsed_bundled) > 500
    assert "tyw" in parsed_bundled[1]

    # _load_startup_sync 读取 envelope extras 并因 derived_rule 升级自动重建 derived_songs.json
    extras = tmp_path / "masterdata" / "extras"
    jp_dir = tmp_path / "masterdata" / "jp"
    extras.mkdir(parents=True)
    jp_dir.mkdir(parents=True)
    (extras / "translation_music.json").write_text(json.dumps(t_env, ensure_ascii=False), "utf-8")
    (extras / "alias.json").write_text(json.dumps(a_env, ensure_ascii=False), "utf-8")
    (extras / "bpm.json").write_text(json.dumps(b_env, ensure_ascii=False), "utf-8")
    (jp_dir / "musics.json").write_text(
        json.dumps([{"id": 1, "title": "Tell Your World", "assetbundleName": "jacket_s_001"}], ensure_ascii=False),
        "utf-8",
    )
    (jp_dir / "derived_songs.json").write_text(json.dumps([{"id": 1, "title": "Tell Your World", "cn": "", "aliases": [], "bpm": 0}]), "utf-8")
    (tmp_path / "masterdata" / "meta.json").write_text(
        json.dumps({"servers": {"jp": {"derived_rule": 10, "data_version": "7.2.0.51"}}, "extras": {}}),
        "utf-8",
    )

    class _DummyHttp:
        pass

    mds = MasterDataService(tmp_path, PLUGIN_DIR / "resources", {}, _DummyHttp())
    mds._load_startup_sync()
    song = mds.get_songs("jp")[0]
    assert song["cn"] == "传达给你的世界"
    assert song["aliases"] == ["tyw", "谷歌"]
    assert song["bpm"] == 150
    saved_meta = json.loads((tmp_path / "masterdata" / "meta.json").read_text("utf-8"))
    assert saved_meta["servers"]["jp"]["derived_rule"] == DERIVED_RULE


def test_master_derived_worldlink_and_empty_cn():
    songs = _build_derived_songs_sync(
        "jp",
        [{"id": 10, "title": "UntranslatedSong", "assetbundleName": "jk_10", "publishedAt": 1700000000000, "categories": ["original"], "fillerSec": 1.5}],
        [{"musicId": 10, "musicDifficulty": "master", "playLevel": 31}, {"musicId": 10, "musicDifficulty": "append", "playLevel": 33}],
        [{"musicId": 10, "assetbundleName": "vs_0010", "musicVocalType": "sekai", "characters": [{"characterType": "game_character", "characterId": 1}]}],
        [],
        [{"id": 99, "eventType": "world_bloom", "name": "World Link"}],
        [{"eventId": 99, "musicId": 10}],
        {"UntranslatedSong": "UntranslatedSong"},
        {10: ["us", "US"]},
        {10: 185},
    )
    assert len(songs) == 1
    s = songs[0]
    assert s["cn"] == ""  # 未翻译时不重复填原名
    assert s["category"] == "WorldLink"
    assert s["append"] is True and s["master"] == 31 and s["bpm"] == 185
    assert s["fillerSec"] == 1.5
    assert len(s["aliases"]) == 1  # 去重成功


def test_moesekai_lyrics_parser_v3_v4_and_attribution():
    from astrbot_plugin_pjsk_games.services.lyrics_service import (
        MOESEKAI_ATTRIBUTION_TEXT,
        parse_moesekai_lyrics_doc,
    )
    from astrbot_plugin_pjsk_games.services.html_renderer import HtmlRenderer

    doc_v4 = {
        "version": 4,
        "defaultTranslationEditionKey": "main",
        "translationEditions": [
            {
                "key": "main",
                "label": "默认译本",
                "renditions": [
                    {
                        "renditionKey": "vocaloid",
                        "translationCredits": {"translation": "雪莹ちゃん"},
                        "game": {"translations": ["第一句译文", "第二句译文", "第三句译文", "第四句译文"]},
                    }
                ],
            }
        ],
        "renditions": [
            {
                "key": "vocaloid",
                "kind": "vocaloid",
                "game": {
                    "lines": [
                        {"id": "1", "japanese": "一行目の歌詞"},
                        {"id": "2", "japanese": "二行目の歌詞"},
                        {"id": "3", "japanese": "三行目の歌詞"},
                        {"id": "4", "japanese": "四行目の歌詞"},
                    ]
                },
            }
        ],
    }
    p4, credit4 = parse_moesekai_lyrics_doc(doc_v4)
    assert len(p4) == 4 and p4[0] == ("一行目の歌詞", "第一句译文")
    assert credit4 == "雪莹ちゃん"

    doc_v3 = {
        "version": 3,
        "renditions": [
            {
                "key": "sekai",
                "kind": "sekai",
                "translationCredits": {"translation": "雪莹ちゃん"},
                "game": {
                    "lines": [
                        {"id": "1", "japanese": "さあ 眠眠打破", "zh-CN": "来吧 灌一瓶眠眠打破"},
                        {"id": "2", "japanese": "昼夜逆転", "zh-CN": "白天黑夜早已颠倒"},
                        {"id": "3", "japanese": "VOX AC30w", "zh-CN": "插上VOX AC30w音箱"},
                        {"id": "4", "japanese": "テレキャスター", "zh-CN": "Telecaster"},
                    ]
                },
            }
        ],
    }
    p3, credit3 = parse_moesekai_lyrics_doc(doc_v3)
    assert len(p3) == 4 and p3[0][1] == "来吧 灌一瓶眠眠打破"
    assert credit3 == "雪莹ちゃん"

    # exact_projection v4 兜底
    doc_v4_proj = {
        "version": 4,
        "defaultTranslationEditionKey": "main",
        "translationEditions": [
            {
                "key": "main",
                "renditions": [
                    {
                        "renditionKey": "sekai",
                        "translationCredits": {"translation": "雪莹ちゃん"},
                        "full": {"translations": ["全1", "全2", "全3", "全4", "全5"]},
                    }
                ],
            }
        ],
        "renditions": [
            {
                "key": "sekai",
                "kind": "sekai",
                "relation": {"kind": "exact_projection", "lineIds": ["l2", "l3", "l4", "l5"]},
                "full": {"lines": [{"id": f"l{i}", "japanese": f"日{i}"} for i in range(1, 6)]},
                "game": {"lines": [{"id": f"l{i}", "japanese": f"日{i}"} for i in range(2, 6)]},
            }
        ],
    }
    pp, _ = parse_moesekai_lyrics_doc(doc_v4_proj)
    assert pp == [("日2", "全2"), ("日3", "全3"), ("日4", "全4"), ("日5", "全5")]

    hr = HtmlRenderer(PLUGIN_DIR / "templates")
    html = hr.render_html("lyrics_card.html", hr.build_lyrics_data(p3, credit_text=MOESEKAI_ATTRIBUTION_TEXT))
    assert "Moesekai" in html and "雪莹ちゃん" in html


@pytest.mark.asyncio
async def test_moesekai_lyrics_service_cache_and_fallback(tmp_path: Path):
    from astrbot_plugin_pjsk_games.services.lyrics_service import LyricsService

    calls = []

    class _FakeHttp:
        async def get_json_bytes_and_obj(self, url, **kw):
            calls.append(url)
            if url.endswith("/index.json"):
                obj = {"version": 3, "songs": [{"musicId": 1, "revision": 7, "state": "complete"}]}
                return json.dumps(obj).encode("utf-8"), obj
            if "music_1.json" in url:
                obj = {
                    "version": 3,
                    "renditions": [
                        {
                            "key": "vocaloid",
                            "kind": "vocaloid",
                            "translationCredits": {"translation": "雪莹ちゃん"},
                            "game": {"lines": [{"id": str(i), "japanese": f"歌詞{i}", "zh-CN": f"翻译{i}"} for i in range(4)]},
                        }
                    ],
                }
                return json.dumps(obj).encode("utf-8"), obj
            return None, None

    lsvc = LyricsService(PLUGIN_DIR / "resources" / "lyrics", cache_dir=tmp_path / "lcache", http=_FakeHttp())
    assert await lsvc.refresh_index(force=True) == 1
    assert lsvc.moesekai_count == 1
    assert 1 in lsvc.available_ids
    pairs, src, cred = await lsvc.fetch_pairs_with_source(1)
    assert src == "moesekai" and cred == "雪莹ちゃん" and len(pairs) == 4
    assert (tmp_path / "lcache" / "music_1_r7.json").is_file()
    # 不在 Moesekai 索引中的歌曲平滑回退本地 LRC
    lpairs, lsrc, _ = await lsvc.fetch_pairs_with_source(484)
    assert lsrc == "local" and len(lpairs) >= 5


def test_html_renderer_templates_and_escaping():
    from astrbot_plugin_pjsk_games.services.html_renderer import HtmlRenderer
    hr = HtmlRenderer(PLUGIN_DIR / "templates")
    evil = {"id": 1, "title": "{{ 7*7 }}", "cn": "{% if 1 %}<script>{% endif %}", "category": "虚拟歌手"}
    h_opt = hr.render_html("options_card.html", hr.build_options_data([evil], [None]))
    assert "{{" not in h_opt and "{%" not in h_opt and "<script>" not in h_opt
    assert "&#123;" in h_opt
    h_lyr = hr.render_html("lyrics_card.html", hr.build_lyrics_data([("こんにちは", "你好")]))
    assert "歌词线索" in h_lyr
    h_rnk = hr.render_html("ranking_card.html", hr.build_ranking_data("song", [{"user_id": "a"*32, "display_name": "测试", "score": 10, "attempts": 5, "correct_attempts": 4}]))
    assert "未绑QQ" not in h_rnk and "aaaa…AAAA" not in h_rnk and "aaaa…aaaa" in h_rnk
    h_rnk_e = hr.render_html("ranking_card.html", hr.build_ranking_data("wordle", []))
    assert "暂无上榜记录" in h_rnk_e
    h_wrd_empty = hr.render_html("wordle_card.html", hr.build_wordle_data([], max_guesses=12, server_label="国服"))
    assert "0/12 步" in h_wrd_empty and "剩余 12 次机会" in h_wrd_empty
    h_wrd = hr.render_html("wordle_card.html", hr.build_wordle_data([compare_songs(
        {"id": 1, "title": "A", "cn": "", "publishedAt": "2020-09-30", "newlyWritten": False, "category": "虚拟歌手", "composer": "kz", "bpm": 150, "master": 26, "append": True},
        {"id": 1, "title": "A", "cn": "", "publishedAt": "2020-09-30", "newlyWritten": False, "category": "虚拟歌手", "composer": "kz", "bpm": 150, "master": 26, "append": True},
    )], max_guesses=12, server_label="国服"))
    assert "完全一致" in h_wrd and "目标更大" in h_wrd
    h_hlp = hr.render_html("help_card.html", hr.build_help_data("国服"))
    assert "绑定QQ" not in h_hlp
    h_ms = hr.render_html("mode_stats_card.html", hr.build_mode_stats_data([{"mode": "普通", "total_attempts": 10, "correct_attempts": 7}]))
    assert "70.0%" in h_ms


def test_no_conflicting_commands_in_pjsk_games_main():
    src = (PLUGIN_DIR / "main.py").read_text("utf-8")
    # 确认裸「退出」不再作为全局指令别名注册
    assert '"退出",' not in src
    assert 'alias=("退出",' not in src
    # 确认不存在两个 @command("刷新本地数据")
    assert src.count('"pjsk刷新题库"') == 1
    assert src.count('"刷新本地数据"') == 1


@pytest.mark.asyncio
async def test_pjsk_games_plugin_lifecycle_and_official_fallback(tmp_path: Path, monkeypatch):
    from astrbot_plugin_pjsk_games import main as pjsk_main
    from astrbot_plugin_pjsk_games.services.common import send_markdown_with_fallback

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    plugin = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "super_users": ["admin1"]})
    # 禁用在线拉取以免测试触网
    async def _noop_refresh(force=False):
        return {"ok": True, "updated": False, "errors": [], "status": plugin.master.get_status_summary()}
    monkeypatch.setattr(plugin.master, "refresh_if_stale", _noop_refresh)
    await plugin.initialize()
    try:
        assert plugin.master.get_song_count("jp") > 0
        assert plugin.master.get_card_count("jp") > 0
        assert len(plugin._characters_by_id) >= 26
        assert plugin.binding_adapter.plugin_name == "astrbot_plugin_pjsk_games"
        assert (await plugin.binding_adapter.health())["status"] == "ok"

        # 验证官机 markdown 发送失败时自动降级纯文本且累加被动回复计数
        sent_msgs = []
        class _FakeOfficialEvent:
            unified_msg_origin = "qq_official:GroupMessage:g1"
            message_obj = types.SimpleNamespace(self_id="bot123", message=[])
            def __init__(self):
                self._extra = {}
            def get_platform_name(self):
                return "qq_official"
            def get_group_id(self):
                return "g1"
            def get_sender_id(self):
                return "A" * 32
            def get_extra(self, k):
                return self._extra.get(k)
            def set_extra(self, k, v):
                self._extra[k] = v
            def make_result(self):
                class _R:
                    chain = []
                    def use_markdown(self, flag):
                        self.md = flag
                return _R()
            def plain_result(self, text):
                return ("plain", text)
            async def send(self, res):
                if getattr(res, "md", False):
                    raise RuntimeError("no markdown permission")
                sent_msgs.append(res)

        ev = _FakeOfficialEvent()
        ok = await send_markdown_with_fallback(ev, '你好 <qqbot-cmd-input text="x" show="点击" />')
        assert ok is True
        assert sent_msgs == [("plain", "你好 [点击]")]
        assert ev.get_extra("_passive_sends_used") == 1
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_master_data_checked_at_vs_updated_at_and_partial_alias(tmp_path: Path):
    class _FakeHttp:
        async def fetch_github_json(self, repo, rel_path, **kw):
            if "current_version.json" in rel_path:
                return b'{"dataVersion":"7.2.0.51"}', {"dataVersion": "7.2.0.51"}, "raw"
            raise AssertionError(f"Should not re-download {rel_path} when version matches!")

        async def get_json_bytes_and_obj(self, url, **kw):
            return None, None

        async def get_bytes(self, url, **kw):
            return None

    res_dir = tmp_path / "res"
    res_dir.mkdir()
    mds = MasterDataService(tmp_path, res_dir, {"update_interval_hours": 24}, _FakeHttp())
    mds._songs["jp"] = [{"id": 1, "title": "Song1"}]
    mds._cards["jp"] = [{"id": 100, "characterId": 1}]
    mds._songs["sc"] = [{"id": 1, "title": "Song1"}]
    mds._cards["sc"] = [{"id": 100, "characterId": 1}]
    mds._aliases = {1: ["旧别名"]}
    mds._translations = {"Song1": "歌1"}
    mds._bpms = {1: 140}
    mds._meta = {
        "extras": {
            "translation": {"updated_at": 9999999999.0},
            "alias": {"updated_at": 1.0, "haruki_full_at": 1.0},
            "bpm": {"updated_at": 9999999999.0},
        },
        "servers": {
            "jp": {"data_version": "7.2.0.51", "version": "7.2.0.51", "updated_at": 12345.0, "checked_at": 1.0, "derived_rule": DERIVED_RULE},
            "sc": {"data_version": "7.2.0.51", "version": "7.2.0.51", "updated_at": 12345.0, "checked_at": 1.0, "derived_rule": DERIVED_RULE},
        },
    }
    res = await mds.refresh_if_stale(force=False)
    assert res["ok"] is True
    assert res["updated"] is False
    # updated_at 未变，checked_at 已推进
    assert mds._meta["servers"]["jp"]["updated_at"] == 12345.0
    assert mds._meta["servers"]["jp"]["checked_at"] > 100000.0
    # 远端别名失败时旧别名完好保留
    assert mds._aliases[1] == ["旧别名"]


@pytest.mark.asyncio
async def test_session_lock_registry_no_evict_while_held():
    reg = SessionLockRegistry(max_idle=64)
    lk = reg.acquire_ref("hot")
    await lk.acquire()
    for i in range(80):
        x = reg.acquire_ref(f"s{i}")
        reg.release_ref(f"s{i}", x)
    assert reg.get("hot") is lk
    lk.release()
    reg.release_ref("hot", lk)


def test_lyrics_junk_filter_attribution_and_dynamic_options_count():
    from astrbot_plugin_pjsk_games.services.html_renderer import HtmlRenderer
    from astrbot_plugin_pjsk_games.services.lyrics_service import (
        MOESEKAI_ATTRIBUTION_TEXT,
        build_moesekai_attribution,
        parse_moesekai_lyrics_doc,
        select_snippet_pairs,
    )

    assert build_moesekai_attribution("") == MOESEKAI_ATTRIBUTION_TEXT
    assert build_moesekai_attribution("雪莹ちゃん") == MOESEKAI_ATTRIBUTION_TEXT
    assert build_moesekai_attribution("忻羽") == "歌词和翻译来自 Moesekai，歌词翻译：忻羽"

    doc = {
        "version": 3,
        "renditions": [
            {
                "key": "sekai",
                "kind": "sekai",
                "translationCredits": {"translation": "雪莹ちゃん"},
                "game": {
                    "lines": [
                        {"id": "0", "japanese": "XXXXXXXXX", "zh-CN": ""},
                        {"id": "1", "japanese": "(laaa... laaa...)", "zh-CN": ""},
                        {"id": "2", "japanese": "形のない気持ち忘れないように", "zh-CN": "为了不遗忘无形的心意"},
                        {"id": "3", "japanese": "夜空に描いた夢の欠片", "zh-CN": "在夜空中描绘的梦想碎片"},
                    ]
                },
            }
        ],
    }
    pairs, _ = parse_moesekai_lyrics_doc(doc)
    assert all(jp != "XXXXXXXXX" for jp, _ in pairs)
    snip = select_snippet_pairs(pairs, count=2)
    assert len(snip) == 2 and all(zh for _, zh in snip)

    hr = HtmlRenderer(PLUGIN_DIR / "templates")
    html = hr.render_html(
        "lyrics_card.html",
        hr.build_lyrics_data(snip, credit_text=MOESEKAI_ATTRIBUTION_TEXT, options_count=12),
    )
    assert "<code>1-12</code>" in html
    assert "<code>1-10</code>" not in html


@pytest.mark.asyncio
async def test_waiters_bonus_notice_and_character_1char_no_burn(tmp_path: Path, monkeypatch):
    from astrbot_plugin_pjsk_games import main as pjsk_main

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    plugin = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp"})
    plugin._characters_by_id = {
        1: {"id": 1, "fullName": "星乃一歌", "fullNameChinese": "星乃一歌"},
        2: {"id": 2, "fullName": "花里みのり", "fullNameChinese": "花里实乃理"},
    }
    plugin._char_answer_to_id = {"一": 1, "一歌": 1, "星乃一歌": 1, "实乃理": 2, "花里实乃理": 2}

    sent_texts: list[str] = []
    kept_timeouts: list[int] = []

    class _Ev:
        def __init__(self, msg: str, uid: str, name: str):
            self.message_str = msg
            self._uid = uid
            self._name = name
            self.unified_msg_origin = "aiocqhttp:GroupMessage:123"
        def get_sender_id(self): return self._uid
        def get_sender_name(self): return self._name
        def get_platform_name(self): return "aiocqhttp"
        def get_group_id(self): return "123"
        def plain_result(self, text): return text
        async def send(self, res): sent_texts.append(str(res))

    answers = [_Ev("一", "u1", "路人"), _Ev("实乃理", "u2", "小明")]

    def _fake_waiter(timeout=30, **kwargs):
        def deco(func):
            async def wrapper(ev, session_filter=None, **kw):
                class _Ctrl:
                    def keep(self, timeout=0): kept_timeouts.append(timeout)
                    def stop(self): pass
                ctrl = _Ctrl()
                for a in answers:
                    await func(ctrl, a)
            return wrapper
        return deco

    monkeypatch.setattr(pjsk_main, "session_waiter", _fake_waiter)
    try:
        # 1-char wrong alias must NOT burn u1's record; bonus window keeps round open with zero spoiler notice
        plugin._register_round("aiocqhttp:GroupMessage:123", {
            "game": "card",
            "session_id": "aiocqhttp:GroupMessage:123",
            "umo": "aiocqhttp:GroupMessage:123",
            "group_id": "123",
            "server": "jp",
            "is_official": False,
            "auto_mode": False,
            "is_test": True,
            "starter_uid": "starter",
            "starter_plat": "aiocqhttp",
            "score_val": 1,
            "target_cid": 2,
            "char_name": "花里实乃理",
            "chosen_card": {"assetbundleName": "dummy", "rarity": "rarity_4", "prefix": "测试"},
            "trained": True,
            "per_user_max": 3,
            "max_total": 5,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": 9999999999.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_guess_counts": {},
            "user_tried_chars": {},
            "user_wrong_burned": [],
            "user_names": {},
            "total_attempts": 0,
        })
        handled_1char = await plugin._handle_round_input(_Ev("一", "u1", "路人"))
        assert handled_1char is False
        assert await plugin._handle_round_input(_Ev("实乃理", "u2", "小明")) is True
        r_card = plugin._active_rounds["aiocqhttp:GroupMessage:123"]
        assert list(r_card["user_names"].keys()) == ["u2\taiocqhttp"]
        assert r_card["first_win_ts"] is not None
        assert r_card["bonus_deadline_ts"] > r_card["first_win_ts"]
        assert not any("答对了" in t or "猜中了" in t for t in sent_texts)
        await plugin._finalize_round("aiocqhttp:GroupMessage:123", event=_Ev("", "starter", "发起"), reason="bonus")

        sent_texts.clear()
        plugin._register_round("aiocqhttp:GroupMessage:123", {
            "game": "song",
            "session_id": "aiocqhttp:GroupMessage:123",
            "umo": "aiocqhttp:GroupMessage:123",
            "group_id": "123",
            "server": "jp",
            "is_official": False,
            "auto_mode": False,
            "is_test": True,
            "starter_uid": "starter",
            "starter_plat": "aiocqhttp",
            "score_val": 1,
            "mode_label": "普通",
            "target": {"id": 10, "title": "Tell Your World", "cn": "传达你的世界", "assetbundleName": "tyw"},
            "options": [{"id": 10, "title": "Tell Your World", "cn": "传达你的世界", "aliases": []}],
            "ans_idx": 1,
            "per_user_max": 2,
            "max_total": 5,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": 9999999999.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_attempts": {},
            "user_tried_opts": {},
            "user_wrong_recorded": [],
            "user_names": {},
            "total_wrong": 0,
        })
        assert await plugin._handle_round_input(_Ev("1", "u3", "小红")) is True
        r_song = plugin._active_rounds["aiocqhttp:GroupMessage:123"]
        assert [w["user_id"] for w in r_song["winners"]] == ["u3"]
        assert r_song["first_win_ts"] is not None
        assert not any("答对了" in t or "猜中了" in t for t in sent_texts)
        await plugin._finalize_round("aiocqhttp:GroupMessage:123", event=_Ev("", "starter", "发起"), reason="bonus")
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_native_qq_buttons_layout_fallback_and_passive_budget(tmp_path: Path, monkeypatch):
    from astrbot_plugin_pjsk_games import main as pjsk_main
    from astrbot_plugin_pjsk_games.services.qq_buttons import (
        NativeKeyboardSender,
        build_keyboard_payload,
        round_intro_buttons,
        round_settlement_buttons,
    )

    p12 = build_keyboard_payload(round_intro_buttons(options_count=12))
    assert p12 is not None and len(p12["content"]["rows"]) == 4
    assert [b["render_data"]["label"] for b in p12["content"]["rows"][0]["buttons"]] == ["1", "2", "3", "4"]
    assert p12["content"]["rows"][3]["buttons"][0]["action"]["data"] == "/退出本局"

    p10 = build_keyboard_payload(round_intro_buttons(options_count=10, auto_mode=True))
    assert p10 is not None and len(p10["content"]["rows"]) == 3
    assert len(p10["content"]["rows"][0]["buttons"]) == 5
    assert [b["render_data"]["label"] for b in p10["content"]["rows"][2]["buttons"]] == ["退出本局", "退出自动"]

    pc = build_keyboard_payload(round_intro_buttons(game="card"))
    assert pc is not None and [b["render_data"]["label"] for b in pc["content"]["rows"][0]["buttons"]] == ["输入角色", "退出本局"]
    assert pc["content"]["rows"][0]["buttons"][0]["action"]["data"] == "/答 "
    assert pc["content"]["rows"][0]["buttons"][0]["action"]["enter"] is False

    pj = build_keyboard_payload(round_intro_buttons(game="jacket"))
    assert pj is not None and [b["render_data"]["label"] for b in pj["content"]["rows"][0]["buttons"]] == ["输入歌名", "退出本局"]

    ps = build_keyboard_payload(round_settlement_buttons({"quick_entries": ["猜歌", "猜卡面", "猜曲绘", "歌词猜曲", "Wordle"]}, "song", "jp"))
    assert ps is not None and len(ps["content"]["rows"]) == 2
    assert all(b["action"]["type"] == 2 for row in ps["content"]["rows"] for b in row["buttons"])

    # Mock botpy group API: verify msg_type=2 + keyboard first, and 40054005 doesn't block future calls
    calls: list[dict] = []

    class _FakeApi:
        async def post_group_message(self, **kw):
            calls.append(kw)
            if len(calls) == 1:
                raise RuntimeError("code=40054005 content security")
            return {"id": "m1"}

    class _FakeOfficialGroupEv:
        unified_msg_origin = "qq_official:GroupMessage:G1"
        def __init__(self):
            self.extras = {}
            self.bot = type("Bot", (), {"api": _FakeApi()})()
            self.message_obj = type("MO", (), {"message_id": "mid1", "raw_message": None})()
        def get_platform_name(self): return "qq_official"
        def get_platform_id(self): return "p1"
        def get_self_id(self): return "b1"
        def get_group_id(self): return "G1"
        def get_extra(self, k, d=None): return self.extras.get(k, d)
        def set_extra(self, k, v): self.extras[k] = v
        def chain_result(self, c): return ("chain", c)
        def plain_result(self, t): return ("plain", t)
        async def send(self, r): pass

    sender = NativeKeyboardSender()
    ev = _FakeOfficialGroupEv()
    assert await sender.send_text(None, ev, "测试", round_intro_buttons(options_count=12)) is False
    # 40054005 is message-scoped so buttons must NOT be permanently blocked
    assert await sender.send_text(None, ev, "测试2", round_intro_buttons(options_count=12)) is True
    assert calls[1]["msg_type"] == 2 and "keyboard" in calls[1]
    assert ev.get_extra("_passive_sends_used") == 1

    # Verify _send_round_intro sends media + native kb and counts passive sends accurately
    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    plugin = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "native_buttons_enabled": True})
    try:
        ev2 = _FakeOfficialGroupEv()
        calls.clear()
        ok = await plugin._send_round_intro(ev2, "song", "jp", "开局", media_comp="IMG", options_count=12)
        assert ok is True
        assert len(calls) == 1 and calls[0]["msg_type"] == 2 and len(calls[0]["keyboard"]["content"]["rows"]) == 4
        assert ev2.get_extra("_passive_sends_used") == 2
    finally:
        await plugin.terminate()


def test_pjsk_session_filter_registers_on_command_event_and_accepts_slash_digits():
    from astrbot_plugin_pjsk_games.main import _PjskSessionFilter
    from astrbot_plugin_pjsk_games.services.qq_buttons import escape_qq_markdown

    assert escape_qq_markdown("1-10") == "1-10"
    assert escape_qq_markdown("MORE MORE JUMP!") == "MORE MORE JUMP!"

    class CommandFilter:
        pass

    class _Handler:
        event_filters = (CommandFilter(),)

    class _Ev:
        def __init__(self, msg: str, handlers=(), at_bot: bool = True):
            self.unified_msg_origin = "qq_official:GroupMessage:G1"
            self.message_str = msg
            self._handlers = handlers
            self.is_at_or_wake_command = at_bot
            self.message_obj = type("MO", (), {"self_id": "BOT1", "message": []})()
        def get_platform_name(self): return "qq_official"
        def get_group_id(self): return "G1"
        def get_extra(self, k, d=None):
            return self._handlers if k == "activated_handlers" else d

    opening = _Ev("歌词猜曲", handlers=[_Handler()], at_bot=True)
    flt = _PjskSessionFilter("pjsk_lyrics", "qq_official:GroupMessage:G1", is_official=True, origin_event=opening)
    # Opening event MUST return real session key despite carrying its CommandFilter!
    assert flt.filter(opening) == "pjsk_lyrics:qq_official:GroupMessage:G1"
    # Slash numeric button click MUST match the waiter session key
    assert flt.filter(_Ev("/9 ", handlers=[], at_bot=True)) == "pjsk_lyrics:qq_official:GroupMessage:G1"
    # Unrelated command after registration MUST be skipped
    assert ":skip:" in flt.filter(_Ev("/天气", handlers=[_Handler()], at_bot=True))


@pytest.mark.asyncio
async def test_ux_guards_duplicate_nonstarter_quit_and_bonus_window(tmp_path: Path, monkeypatch):
    import astrbot_plugin_pjsk_games.main as pjsk_main

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    plugin = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "wrong_answer_feedback": True})
    await plugin.initialize()
    plugin._characters_by_id = {
        1: {"fullNameChinese": "星乃一歌", "fullName": "星乃一歌"},
        2: {"fullNameChinese": "花里实乃理", "fullName": "花里实乃理"},
    }
    plugin._char_answer_to_id = {"一歌": 1, "星乃一歌": 1, "实乃理": 2, "花里实乃理": 2}
    sent_texts: list[str] = []

    class _Ev:
        def __init__(self, msg: str, uid: str, name: str):
            self.message_str = msg
            self._uid = uid
            self._name = name
            self.unified_msg_origin = "aiocqhttp:GroupMessage:UX1"
        def get_sender_id(self): return self._uid
        def get_sender_name(self): return self._name
        def get_platform_name(self): return "aiocqhttp"
        def get_group_id(self): return "UX1"
        def plain_result(self, text): return text
        async def send(self, res): sent_texts.append(str(res))

    answers: list[_Ev] = []
    stopped = False

    def _fake_waiter(timeout=30, **kwargs):
        def deco(func):
            async def wrapper(ev, session_filter=None, **kw):
                nonlocal stopped
                stopped = False
                class _Ctrl:
                    def keep(self, timeout=0): pass
                    def stop(self):
                        nonlocal stopped
                        stopped = True
                ctrl = _Ctrl()
                for a in answers:
                    if stopped:
                        break
                    await func(ctrl, a)
            return wrapper
        return deco

    monkeypatch.setattr(pjsk_main, "session_waiter", _fake_waiter)
    try:
        sid = "aiocqhttp:GroupMessage:UX1"
        # Options round: non-starter quit rejected, duplicate wrong guess doesn't burn quota,
        # winner wins on 2nd real try, bonus-window wrong answer by u2 is NOT recorded.
        plugin._register_round(sid, {
            "game": "song",
            "session_id": sid,
            "umo": sid,
            "group_id": "UX1",
            "server": "jp",
            "is_official": False,
            "auto_mode": False,
            "is_test": True,
            "starter_uid": "starter",
            "starter_plat": "aiocqhttp",
            "score_val": 1,
            "mode_label": "普通",
            "target": {"id": 10, "title": "Song A", "cn": "曲A", "assetbundleName": "sa"},
            "options": [
                {"id": 10, "title": "Song A", "cn": "曲A", "aliases": []},
                {"id": 11, "title": "Song B", "cn": "曲B", "aliases": []},
            ],
            "ans_idx": 1,
            "per_user_max": 2,
            "max_total": 5,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": 9999999999.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_attempts": {},
            "user_tried_opts": {},
            "user_wrong_recorded": [],
            "user_names": {},
            "total_wrong": 0,
        })
        for ev_in in (
            _Ev("退出本局", "bystander", "路人"),
            _Ev("2", "u1", "甲"),
            _Ev("2", "u1", "甲"),  # duplicate! must not consume 2nd chance
            _Ev("1", "u1", "甲"),  # 2nd real try -> win!
            _Ev("2", "u2", "乙"),  # wrong in bonus window -> ignored!
        ):
            await plugin._handle_round_input(ev_in)
        assert sid in plugin._active_rounds
        r_o = plugin._active_rounds[sid]
        assert [w["user_id"] for w in r_o["winners"]] == ["u1"]
        assert list(r_o["user_names"].keys()) == ["u1\taiocqhttp"]
        assert any("只有发起者" in t for t in sent_texts)
        assert any("已经猜过了" in t for t in sent_texts)
        await plugin._finalize_round(sid, event=_Ev("", "starter", "发起"), reason="bonus")

        # Card round: duplicate wrong character doesn't burn quota, 2nd try can still win
        sent_texts.clear()
        plugin._register_round(sid, {
            "game": "card",
            "session_id": sid,
            "umo": sid,
            "group_id": "UX1",
            "server": "jp",
            "is_official": False,
            "auto_mode": False,
            "is_test": True,
            "starter_uid": "starter",
            "starter_plat": "aiocqhttp",
            "score_val": 1,
            "target_cid": 2,
            "char_name": "花里实乃理",
            "chosen_card": {"assetbundleName": "dummy", "rarity": "rarity_4", "prefix": ""},
            "trained": False,
            "per_user_max": 3,
            "max_total": 5,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": 9999999999.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_guess_counts": {},
            "user_tried_chars": {},
            "user_wrong_burned": [],
            "user_names": {},
            "total_attempts": 0,
        })
        for ev_in in (
            _Ev("一歌", "u3", "丙"),
            _Ev("一歌", "u3", "丙"),
            _Ev("实乃理", "u3", "丙"),
        ):
            await plugin._handle_round_input(ev_in)
        assert [w["user_id"] for w in plugin._active_rounds[sid]["winners"]] == ["u3"]
        assert any("已经猜过「星乃一歌」" in t for t in sent_texts)
        await plugin._finalize_round(sid, event=_Ev("", "starter", "发起"), reason="bonus")

        # Hitting max_total must NOT send contradictory "还剩" right before stop
        sent_texts.clear()
        plugin._register_round(sid, {
            "game": "song",
            "session_id": sid,
            "umo": sid,
            "group_id": "UX1",
            "server": "jp",
            "is_official": False,
            "auto_mode": False,
            "is_test": True,
            "starter_uid": "starter",
            "starter_plat": "aiocqhttp",
            "score_val": 1,
            "mode_label": "普通",
            "target": {"id": 10, "title": "Song A", "cn": "曲A", "assetbundleName": "sa"},
            "options": [
                {"id": 10, "title": "Song A", "cn": "曲A", "aliases": []},
                {"id": 11, "title": "Song B", "cn": "曲B", "aliases": []},
            ],
            "ans_idx": 1,
            "per_user_max": 2,
            "max_total": 1,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": 9999999999.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_attempts": {},
            "user_tried_opts": {},
            "user_wrong_recorded": [],
            "user_names": {},
            "total_wrong": 0,
        })
        await plugin._handle_round_input(_Ev("2", "u4", "丁"))
        assert sid not in plugin._active_rounds  # finalized immediately on max_wrong
        assert not any("还剩" in t for t in sent_texts)
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_pjsk_hot_reload_preserves_round_wordle_cooldown_and_recent(tmp_path: Path, monkeypatch):
    import astrbot_plugin_pjsk_games.main as pjsk_main
    from astrbot_plugin_pjsk_games.services.wordle_service import SongMatcher

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    sid = "aiocqhttp:GroupMessage:RLD"
    target = {
        "id": 1,
        "title": "Tell Your World",
        "cn": "传达你的世界",
        "publishedAt": "2020-09-30",
        "newlyWritten": False,
        "category": "VIRTUAL SINGER",
        "composer": "livetune",
        "bpm": 150,
        "master": 26,
        "append": False,
        "assetbundleName": "tyw",
        "aliases": ["tyw"],
    }
    guess1 = {
        "id": 2,
        "title": "Roki",
        "cn": "罗辑",
        "publishedAt": "2020-10-01",
        "newlyWritten": False,
        "category": "Leo/need",
        "composer": "みきとP",
        "bpm": 150,
        "master": 27,
        "append": True,
        "assetbundleName": "roki",
        "aliases": ["roki"],
    }
    sent: list[str] = []

    class _Ev:
        def __init__(self, msg: str, uid: str = "u1", name: str = "甲"):
            self.message_str = msg
            self._uid = uid
            self._name = name
            self.unified_msg_origin = sid
        def get_sender_id(self): return self._uid
        def get_sender_name(self): return self._name
        def get_platform_name(self): return "aiocqhttp"
        def get_group_id(self): return "RLD"
        def plain_result(self, text): return text
        def image_result(self, path): return f"IMG:{path}"
        def chain_result(self, items): return items
        async def send(self, res): sent.append(str(res))

    # Plugin instance #1: start Wordle round, make 1 wrong guess, record cooldown & recent, then terminate!
    p1 = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "game_cooldown_seconds": 30, "bonus_time_after_first_answer": 0, "t2i_render_enabled": False})
    p1.db.init_db()
    p1._matchers["jp"] = SongMatcher([target, guess1])
    p1._record_cooldown("other_grp")
    p1._pick_avoiding_recent(sid, "song", [target, guess1])
    p1._register_round(sid, {
        "game": "wordle",
        "session_id": sid,
        "umo": sid,
        "group_id": "RLD",
        "server": "jp",
        "other_srv": "sc",
        "is_official": False,
        "auto_mode": False,
        "is_test": False,
        "reserved": False,
        "per_game": True,
        "starter_uid": "u1",
        "starter_plat": "aiocqhttp",
        "score_val": 0,
        "target": target,
        "max_g": 12,
        "close_days": 180,
        "close_bpm": 10,
        "close_master": 1,
        "always_match": True,
        "bonus_sec": 0,
        "deadline_ts": 9999999999.0,
        "first_win_ts": None,
        "bonus_deadline_ts": 0.0,
        "rows": [],
        "guessed_ids": [],
        "guess_count": 0,
        "won": False,
        "finished": False,
        "end_reason": "",
        "winners": [],
        "winner_keys": [],
        "participants": {},
    })
    assert await p1._handle_round_input(_Ev("罗辑")) is True
    assert p1._active_rounds[sid]["guess_count"] == 1
    await p1.terminate()

    # Plugin instance #2: restore snapshot from disk, win on 2nd guess!
    p2 = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "game_cooldown_seconds": 30, "bonus_time_after_first_answer": 0, "t2i_render_enabled": False})
    p2.db.init_db()
    p2._matchers["jp"] = SongMatcher([target, guess1])
    p2._restore_runtime_state()
    try:
        assert sid in p2._active_rounds
        assert p2._active_rounds[sid]["guess_count"] == 1
        assert "other_grp" in p2._last_end_time
        assert len(p2._recent_ids[(sid, "song")]) == 1
        # Winning guess settles immediately and records score for 2 guesses!
        assert await p2._handle_round_input(_Ev("传达你的世界")) is True
        assert sid not in p2._active_rounds
        st = p2.db.get_user_stats("u1", "aiocqhttp", "wordle")
        assert st["correct_attempts"] == 1 and st["best_guesses"] == 2 and st["score"] > 0
        assert any("甲答对了" in s for s in sent), sent
    finally:
        await p2.terminate()


@pytest.mark.asyncio
async def test_t2i_blank_image_detection_retry_and_fallback(tmp_path: Path):
    from PIL import Image
    from astrbot_plugin_pjsk_games.services.html_renderer import HtmlRenderer

    renderer = HtmlRenderer(Path(__file__).resolve().parents[1] / "templates")
    blank = tmp_path / "blank.jpg"
    valid = tmp_path / "valid.jpg"
    Image.new("RGB", (860, 200), (255, 255, 255)).save(blank)
    im = Image.new("RGB", (860, 400), (255, 255, 255))
    im.paste((15, 134, 194), (0, 0, 860, 20))
    im.save(valid)

    seq = [str(blank), str(valid)]
    calls = 0

    async def _fake_render(html, data, return_url=False, options=None, umo=None):
        nonlocal calls
        p = seq[calls]
        calls += 1
        return p

    res = await renderer.render_image(_fake_render, "help_card.html", renderer.build_help_data("日服"))
    assert calls == 2
    assert res == str(valid)
    assert not blank.exists()

    # If both attempts return blank -> returns None so Pillow fallback triggers
    blank2 = tmp_path / "blank2.jpg"
    blank3 = tmp_path / "blank3.jpg"
    Image.new("RGB", (860, 200), (255, 255, 255)).save(blank2)
    Image.new("RGB", (860, 200), (255, 255, 255)).save(blank3)
    seq[:] = [str(blank2), str(blank3)]
    calls = 0
    res2 = await renderer.render_image(_fake_render, "help_card.html", renderer.build_help_data("日服"))
    assert calls == 2 and res2 is None


def test_score_card_templates_render_all_and_single():
    from astrbot_plugin_pjsk_games.services.html_renderer import HtmlRenderer

    renderer = HtmlRenderer(Path(__file__).resolve().parents[1] / "templates")
    all_scores = {
        "song": {"score": 304, "attempts": 372, "correct_attempts": 276, "rank": 1, "correct_streak": 3, "max_correct_streak": 16},
        "card": {"score": 1200, "attempts": 500, "correct_attempts": 420, "rank": 2},
        "jacket": {"score": 680, "attempts": 300, "correct_attempts": 240, "rank": 4},
        "lyrics": {"score": 45, "attempts": 60, "correct_attempts": 45, "rank": 8},
        "wordle": {"score": 120, "attempts": 10, "correct_attempts": 8, "best_guesses": 2, "sum_guesses": 36, "rank": 0},
    }
    html_all = renderer.render_html(
        "score_card.html",
        renderer.build_all_scores_data("慵懒午睡", "2155762216", all_scores, daily_line="今日剩余：10 次"),
    )
    assert "慵懒午睡" in html_all and "2,349" in html_all and "未上榜" in html_all and "今日剩余" in html_all
    assert "最佳 2 次" in html_all and "ID: 2155762216" in html_all

    html_song = renderer.render_html(
        "score_card.html",
        renderer.build_single_score_data("song", "慵懒午睡", "a" * 32, all_scores["song"]),
    )
    assert "当前连胜 3 局" in html_song and "aaaa…aaaa" in html_song

    html_w = renderer.render_html(
        "score_card.html",
        renderer.build_single_score_data("wordle", "慵懒午睡", "2155762216", all_scores["wordle"]),
    )
    assert "最佳 / 平均" in html_w and "平均 4.5 次" in html_w


@pytest.mark.asyncio
async def test_pjsk_official_card_filter_and_bonus_watchdog_settlement(tmp_path: Path, monkeypatch):
    import time
    from astrbot_plugin_pjsk_games import main as pjsk_main

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    p = pjsk_main.PjskGamesPlugin(
        context=None,
        config={
            "default_server": "sc",
            "bonus_time_after_first_answer": 1,
            "native_buttons_enabled": False,
            "t2i_render_enabled": False,
        },
    )
    p.db.init_db()
    p._characters_by_id = {
        6: {"id": 6, "fullNameChinese": "桐谷遥", "fullName": "桐谷遥"},
        8: {"id": 8, "fullNameChinese": "日野森雫", "fullName": "日野森雫"},
    }
    p._char_answer_to_id = {"hrk": 6, "szk": 8, "桐谷遥": 6}

    class _At:
        def __init__(self, qq: str):
            self.qq = qq

    class _OffEv:
        def __init__(self, msg: str, msg_id: str, uid: str = "46D9411400CB32643A41668ACEE93069", *, at_bot: bool = True, used: int = 0):
            self.message_str = msg
            self._uid = uid
            self._name = "再生"
            self.unified_msg_origin = "qq_offficial:GroupMessage:AEE4687C42A8824C4F565D571D1B4CE0"
            self.is_at_or_wake_command = at_bot
            self._extras = {"_passive_sends_used": used}
            self.sent: list[str] = []
            self.message_obj = types.SimpleNamespace(
                self_id="75A90583D8BD8BAAD840FE892EC4A6F1",
                message_id=msg_id,
                message=[_At("75A90583D8BD8BAAD840FE892EC4A6F1")] if at_bot else [],
            )

        def get_sender_id(self): return self._uid
        def get_sender_name(self): return self._name
        def get_self_id(self): return self.message_obj.self_id
        def get_platform_name(self): return "qq_official"
        def get_group_id(self): return "AEE4687C42A8824C4F565D571D1B4CE0"
        def get_extra(self, key, default=None): return self._extras.get(key, default)
        def set_extra(self, key, val): self._extras[key] = val
        def plain_result(self, text): return text
        def make_result(self): return types.SimpleNamespace(chain=[], use_markdown=lambda _b: None)
        async def send(self, res): self.sent.append(str(getattr(res, "chain", res)))

    async def _no_card(*_a, **_kw):
        return None, None

    monkeypatch.setattr(p.assets, "fetch_card", _no_card)

    sid = "qq_offficial:GroupMessage:AEE4687C42A8824C4F565D571D1B4CE0"
    start_ev = _OffEv("/猜卡面", "m_start", used=2)
    p._register_round(
        sid,
        {
            "game": "card",
            "session_id": sid,
            "umo": sid,
            "group_id": "AEE4687C42A8824C4F565D571D1B4CE0",
            "server": "sc",
            "is_official": True,
            "auto_mode": False,
            "is_test": False,
            "reserved": False,
            "per_game": True,
            "starter_uid": start_ev.get_sender_id(),
            "starter_plat": "qq_official",
            "score_val": 2,
            "target_cid": 6,
            "char_name": "桐谷遥",
            "chosen_card": {"id": 191, "rarity": "rarity_4", "prefix": "献给努力的你", "assetbundleName": "res006_no008"},
            "trained": True,
            "per_user_max": 3,
            "max_total": 10,
            "bonus_sec": 1,
            "end_after_bonus": True,
            "deadline_ts": time.time() + 30.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_guess_counts": {},
            "user_tried_chars": {},
            "user_wrong_burned": [],
            "user_names": {},
            "total_attempts": 0,
        },
        event=start_ev,
    )

    flt = pjsk_main.PjskGameInputFilter()
    assert flt.filter(_OffEv("szk", "m1")) is True
    assert flt.filter(_OffEv("/答  hrk", "m2")) is True
    assert flt.filter(_OffEv("hrk", "m3", at_bot=False)) is False
    assert flt.filter(_OffEv("/天气", "m4")) is False
    assert flt.filter(_OffEv("退出本局", "m5", at_bot=False)) is True

    wrong_ev = _OffEv("szk", "m_wrong", used=0)
    win_ev = _OffEv("/答  hrk", "m_win", used=0)
    try:
        assert await p._handle_round_input(wrong_ev) is True
        assert await p._handle_round_input(win_ev) is True
        assert p._active_rounds[sid]["first_win_ts"] is not None
        assert not win_ev.sent  # no mid-round spoiler

        # Watchdog picks the fresh 0-used winning event instead of dropping settlement!
        picked = p._pick_settlement_event(sid)
        assert picked is win_ev
        out = await p._finalize_round(sid, event=picked, reason="bonus") or ""
        assert "再生答对了（+2 分）" in out and "桐谷遥" in out
        assert any("再生答对了" in s for s in win_ev.sent), win_ev.sent
        assert sid not in p._round_events
        st = p.db.get_user_stats("46D9411400CB32643A41668ACEE93069", "qq_official", "card")
        assert st["score"] == 2 and st["correct_attempts"] == 1
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_pjsk_quit_round_immediately_finalizes(tmp_path: Path, monkeypatch):
    import time
    from astrbot_plugin_pjsk_games import main as pjsk_main

    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    p = pjsk_main.PjskGamesPlugin(
        context=None,
        config={
            "default_server": "sc",
            "native_buttons_enabled": False,
            "t2i_render_enabled": False,
        },
    )
    p.db.init_db()

    async def _no_card(*_a, **_kw):
        return None, None

    monkeypatch.setattr(p.assets, "fetch_card", _no_card)

    class _At:
        def __init__(self, qq: str):
            self.qq = qq

    class _Ev:
        def __init__(self, msg: str, uid: str, name: str):
            self.message_str = msg
            self._uid = uid
            self._name = name
            self.unified_msg_origin = "qq_offficial:GroupMessage:QUITGRP"
            self.is_at_or_wake_command = True
            self._extras = {"_passive_sends_used": 0}
            self.sent: list[str] = []
            self.message_obj = types.SimpleNamespace(
                self_id="BOT1",
                message_id=f"m_{uid}_{msg}",
                message=[_At("BOT1")],
            )

        def get_sender_id(self): return self._uid
        def get_sender_name(self): return self._name
        def get_self_id(self): return "BOT1"
        def get_platform_name(self): return "qq_official"
        def get_group_id(self): return "QUITGRP"
        def get_extra(self, key, default=None): return self._extras.get(key, default)
        def set_extra(self, key, val): self._extras[key] = val
        def plain_result(self, text): return text
        def make_result(self): return types.SimpleNamespace(chain=[], use_markdown=lambda _b: None)
        async def send(self, res): self.sent.append(str(getattr(res, "chain", res)))

    sid = "qq_offficial:GroupMessage:QUITGRP"
    p._register_round(
        sid,
        {
            "game": "card",
            "session_id": sid,
            "umo": sid,
            "group_id": "QUITGRP",
            "server": "sc",
            "is_official": True,
            "auto_mode": False,
            "is_test": False,
            "reserved": False,
            "per_game": True,
            "starter_uid": "starter1",
            "starter_plat": "qq_official",
            "score_val": 2,
            "target_cid": 6,
            "char_name": "桐谷遥",
            "chosen_card": {"id": 191, "rarity": "rarity_4", "prefix": "献给努力的你", "assetbundleName": "res006_no008"},
            "trained": False,
            "per_user_max": 3,
            "max_total": 10,
            "bonus_sec": 5,
            "end_after_bonus": True,
            "deadline_ts": time.time() + 30.0,
            "first_win_ts": None,
            "bonus_deadline_ts": 0.0,
            "winners": [],
            "winner_keys": [],
            "user_guess_counts": {},
            "user_tried_chars": {},
            "user_wrong_burned": [],
            "user_names": {},
            "total_attempts": 0,
        },
    )
    try:
        other_ev = _Ev("/退出本局", "other_u", "路人")
        assert await p._handle_round_input(other_ev) is True
        assert sid in p._active_rounds

        starter_ev = _Ev("/退出本局", "starter1", "发起者")
        assert await p._handle_round_input(starter_ev) is True
        assert sid not in p._active_rounds
        assert sid not in p._round_events
        assert any("本局已结束" in s and "桐谷遥" in s for s in starter_ev.sent), starter_ev.sent
    finally:
        await p.terminate()


@pytest.mark.asyncio
async def test_pjsk_review_fixes_regressions(tmp_path: Path, monkeypatch):
    import time
    from astrbot_plugin_pjsk_games import main as pjsk_main
    from astrbot_plugin_pjsk_games.services import qq_buttons as qqb
    from astrbot_plugin_pjsk_games.services.common import AUTO_STOP_ALIASES, send_markdown_with_fallback
    from astrbot_plugin_pjsk_games.services.html_renderer import _is_blank_image
    from astrbot_plugin_pjsk_games.services.runtime_state import RuntimeStateStore
    from astrbot_plugin_pjsk_games.services.wordle_service import similarity_ratio, _bigrams

    # 1. Corrupt / 0-byte file treated as invalid/blank
    bad_img = tmp_path / "corrupt.jpg"
    bad_img.write_bytes(b"not-an-image")
    assert _is_blank_image(bad_img) is True

    # 2. qq_buttons: message-scoped 400 code does NOT trigger permanent 600s outage; stray 403 does NOT trigger
    class _CodeExc(Exception):
        def __init__(self, msg, *, status=None, code=None):
            super().__init__(msg)
            self.status = status
            self.code = code

    assert qqb._is_permanent_rejection(_CodeExc("expired msg_id", status=400, code=40034128)) is False
    assert qqb._is_permanent_rejection(_CodeExc("msg_seq=403 failed")) is False
    assert qqb._is_permanent_rejection(_CodeExc("no permission", status=403)) is True

    # 3. qq_buttons: timeout in md+kb does NOT fall through to duplicate text+kb
    calls = []
    class _FakeQQ:
        async def send_rich(self, **kw):
            calls.append(kw)
            raise asyncio.TimeoutError("client timeout")
    fake_sdk = types.SimpleNamespace(
        for_event=lambda _ev, **_kw: _FakeQQ(),
        md=lambda s: s,
    )
    sender = qqb.NativeKeyboardSender()
    ev_qq = types.SimpleNamespace(
        get_platform_name=lambda: "qq_official",
        get_platform_id=lambda: "qq1",
        get_self_id=lambda: "bot1",
        get_group_id=lambda: "g1",
        message_obj=types.SimpleNamespace(message_id="m1", raw_message=None),
    )
    res_kb = await sender._send_via_qqoffice(
        fake_sdk,
        ev_qq,
        "txt",
        "md",
        {"content": {"rows": []}},
        ("qq1", "bot1"),
        md_blocked=False,
        target="g1",
        msg_id="m1",
    )
    assert res_kb is False and len(calls) == 1

    # 4. similarity_ratio pruning does not drop valid high-dice match
    q, c = "xaaab", "xaaaaaaaaab"
    assert similarity_ratio(q, c, _bigrams(q), _bigrams(c), min_score=0.61) > 0.7

    # 5. RuntimeStateStore rejects boolean True version
    rs = RuntimeStateStore(tmp_path / "rt.json")
    (tmp_path / "rt.json").write_text('{"version": true, "saved_at": 1}', encoding="utf-8")
    assert rs.load() == {}

    # 6. AUTO_STOP_ALIASES includes 退出自动猜歌; plain_fallback unquotes show labels
    assert "退出自动猜歌" in AUTO_STOP_ALIASES
    sent_fb: list[str] = []
    class _FbEv:
        def plain_result(self, t): return t
        async def send(self, t): sent_fb.append(str(t))
    await send_markdown_with_fallback(_FbEv(), '<qqbot-cmd-input text="x" show="%E5%88%87%E6%8D%A2" />', force_plain=True)
    assert sent_fb == ["[切换]"]

    # 7. DB: case-insensitive official user_id + rank tie-breaker (attempts ASC)
    monkeypatch.setattr(pjsk_main, "_resolve_data_dir", lambda: tmp_path)
    p = pjsk_main.PjskGamesPlugin(context=None, config={"default_server": "jp", "bonus_time_after_first_answer": 5, "end_game_after_bonus_time": False, "t2i_render_enabled": False})
    p.db.init_db()
    try:
        ok1, c1 = p.db.reserve_daily_play("abcd" * 8, "qq_official", "card", 1, per_game=True)
        ok2, c2 = p.db.reserve_daily_play(("abcd" * 8).upper(), "qq_official", "card", 1, per_game=True)
        assert (ok1, c1) == (True, 1) and (ok2, c2) == (False, 1)

        p.db.record_round_results("song", [
            {"user_id": "p_fast", "platform_name": "aiocqhttp", "user_name": "快", "score_delta": 10, "attempts_delta": 5, "correct_delta": 5},
            {"user_id": "p_slow", "platform_name": "aiocqhttp", "user_name": "慢", "score_delta": 10, "attempts_delta": 20, "correct_delta": 5},
        ])
        assert p.db.get_user_stats("p_fast", "aiocqhttp", "song")["rank"] == 1
        assert p.db.get_user_stats("p_slow", "aiocqhttp", "song")["rank"] == 2

        # 8. Duplicate-start rejection does NOT clear another player's _active_sessions lock
        sid = "aiocqhttp:GroupMessage:DUP"
        p._active_sessions.add(sid)
        out_dup = await p._play_song_round(_FbEv(), sid, "u2", "aiocqhttp")
        assert out_dup["ok"] is False
        assert sid in p._active_sessions

        # 9. Wordle bonus-window winner gets added to participants and scored in DB
        target = {"id": 1, "title": "Tell Your World", "cn": "传达你的世界", "publishedAt": "2020-09-30", "newlyWritten": False, "category": "VS", "composer": "kz", "bpm": 150, "master": 26, "append": False, "assetbundleName": "tyw", "aliases": []}
        p._matchers["jp"] = SongMatcher([target])
        wsid = "aiocqhttp:GroupMessage:WBON"
        p._register_round(wsid, {
            "game": "wordle", "session_id": wsid, "umo": wsid, "group_id": "WBON", "server": "jp", "other_srv": "sc",
            "is_official": False, "auto_mode": False, "is_test": False, "reserved": False, "per_game": True,
            "starter_uid": "u1", "starter_plat": "aiocqhttp", "score_val": 0, "target": target, "max_g": 12,
            "close_days": 180, "close_bpm": 10, "close_master": 1, "always_match": True, "idle_timeout": 300,
            "bonus_sec": 10, "deadline_ts": time.time() + 300, "first_win_ts": time.time(), "bonus_deadline_ts": time.time() + 10,
            "rows": [], "guessed_ids": [1], "guess_count": 1, "won": True, "finished": True, "end_reason": "win",
            "winners": [{"user_id": "u1", "platform_name": "aiocqhttp", "name": "甲"}], "winner_keys": ["u1\taiocqhttp"],
            "participants": {"u1\taiocqhttp": {"user_id": "u1", "platform_name": "aiocqhttp", "name": "甲"}},
        })
        class _WEv:
            message_str = "传达你的世界"
            unified_msg_origin = wsid
            def get_sender_id(self): return "u2"
            def get_sender_name(self): return "乙"
            def get_platform_name(self): return "aiocqhttp"
            def get_group_id(self): return "WBON"
            def plain_result(self, t): return t
            async def send(self, _r): pass
        assert await p._handle_round_input(_WEv()) is True
        assert "u2\taiocqhttp" in p._active_rounds[wsid]["participants"]
        await p._finalize_round(wsid, event=_WEv(), reason="bonus")
        st_b = p.db.get_user_stats("u2", "aiocqhttp", "wordle")
        assert st_b["correct_attempts"] == 1 and st_b["score"] > 0
    finally:
        await p.terminate()



