# PJSK 娱乐插件（五合一）

将原 **PJSK 猜歌 / 猜卡面 / 猜曲绘 / 歌词猜曲 / Wordle** 五款插件合并为统一的 [`astrbot_plugin_pjsk_games`](https://github.com/yonglanws/astrbot_plugin_pjsk_games)。

## 合并与升级亮点

- **统一题库同步**：日服 / 国服仅拉取一份 `musics` / `musicDifficulties` / `musicVocals` / `musicArtists` / `cards` / `events` / `eventMusics` + 译名 / 别名 / BPM，彻底消除原五款插件版本撕裂。
- **共享资源缓存**：统一 `jacket_cache/` 与 `card_cache/`（默认 300MB / 250MB LRU 有界淘汰），不再重复存储多份曲绘与字体。
- **Moesekai 公开歌词源**：歌词猜曲主源接入 [Moesekai](https://github.com/StarMoe-org/Moesekai) 公开歌词库（兼容 v1–v4 Schema），失败或缺失时自动回退内置 LRC；页面与文本标注 **歌词和翻译来自 Moesekai，歌词翻译：雪莹ちゃん**（非默认译者按实际 `translationCredits.translation` 署名）。
- **统一 HTML + t2i 票据风 UI**：选项图、歌词卡、排行榜、Wordle 棋盘、帮助卡与题型统计均采用 HTML + Jinja2 + AstrBot t2i 渲染（不可用或超时自动回退 Pillow）。
- **QQ 官方机器人原生指令按钮**：支持 `inline keyboard`（`msg_type=2` 优先，自动降级 `<qqbot-cmd-input>` Markdown / 纯文本）：猜歌 `1–12`、歌词猜曲 `1–10`、猜卡面/猜曲绘/Wordle 提供预填 `输入角色` / `输入歌名` 与 `退出本局` 按钮；Wordle 开局附初始空棋盘图及每步快捷按钮；结算、分数、排行榜与帮助页附操作按钮。
- **统一战绩与绑定**：一份 `pjsk_games.db`、一套中央 `mzkbot_qqofficial_bind` 绑定适配器、跨五游戏共享 `custom_name`、会话级 `session_servers.json`。
- **消除指令冲突与稳健性优化**：消除 `刷新本地数据` 碰撞与裸全局 `退出` 误吞聊天问题；精简开局/结算文案；静默 5 秒补答窗口防剧透；被动回复预算计数保护；Popen 可终止 ffmpeg。

## 常用指令（全部支持 `/` 前缀）

- **游戏**：`pjsk猜歌` / `猜歌` / `2倍速猜歌` / `倒放猜歌` / `随机猜歌` / `自动猜歌`；`猜卡面` / `猜卡` / `自动猜卡面`；`猜曲绘` / `猜封面` / `自动猜曲绘`；`歌词猜曲` / `猜歌词` / `自动歌词猜曲`；`wordle` / `自动wordle`
- **局内**：猜歌与歌词支持编号或歌名；猜卡面/猜曲绘/Wordle 支持直接作答或点按钮预填 `/答 `；发起者/管理员发 `退出本局` 结束本局；`退出自动模式` 停止续局
- **切服**：`切换国服题库` / `切换日服题库`（五款游戏同步生效，兼容旧插件前缀指令）
- **战绩**：`pjsk分数`（总览）、各游戏 `XX分数` / `XX排行榜`、`群猜歌排行榜`、`群wordle排行榜`、`自定义名称 [昵称]`
- **管理员**：`pjsk刷新题库`（兼容 `刷新本地数据` / `更新wordle题库`）、`pjsk题库状态`、`pjsk重置次数`、`重置题型统计`、`测试猜卡`

## 致谢

- 歌词与翻译数据源：[Moesekai](https://github.com/StarMoe-org/Moesekai)（歌词翻译：雪莹ちゃん 等译者）
- 原猜卡面项目：[astrbot_plugin_pjsk_guess_card](https://github.com/nichinichisou0609/astrbot_plugin_pjsk_guess_card)
- Wordle 玩法与界面借鉴：watagashi-uni 的宵崎奏 Bot
