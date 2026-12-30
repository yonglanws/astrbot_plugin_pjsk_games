# 更新日志

### v1.0.0
- 将 `pjsk_guess_song`、`astrbot_plugin_pjsk_guess_card`、`astrbot_plugin_pjsk_guess_jacket`、`astrbot_plugin_pjsk_guess_lyrics`、`astrbot_plugin_pjsk_wordle` 五款插件合并为统一的 `astrbot_plugin_pjsk_games`。
- 完整保留五款游戏的全部指令别名、自动模式、日服/国服切服、群榜、题型统计与 `mzkbot_qqofficial_bind` 中央绑定兼容。
- 根治五插件题库版本撕裂、重复缓存、指令冲突与 20+ 项审计问题（详情见 README 与测试套件）。
- 提供幂等无损迁移工具 `services/migrate_legacy.py`（只读打开五份旧库并逐游戏校验行数、总分、总次数、正确数及 `PRAGMA integrity_check`）。
