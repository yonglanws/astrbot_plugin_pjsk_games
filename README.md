# PJSK 娱乐插件（五合一）

《初音未来：缤纷舞台！feat. 初音未来》（Project SEKAI）五合一娱乐插件，将原 **猜歌 / 猜卡面 / 猜曲绘 / 歌词猜曲 / Wordle** 五款独立插件合并为统一的 [`astrbot_plugin_pjsk_games`](https://github.com/yonglanws/astrbot_plugin_pjsk_games)。

> [!NOTE]
> 原 5 个独立仓库已全部归档只读，所有新功能、修复与数据迁移均在本仓库维护。

## 核心亮点

- **五合一统一架构**：共享一份日服 / 国服 MasterData（消除版本撕裂）、一份 LRU 有界曲绘/卡面缓存（默认 300MB / 250MB）、一份 `pjsk_games.db` 与跨游戏共享自定义昵称。
- **Moesekai 公开歌词源**：歌词猜曲主源接入 [Moesekai](https://github.com/StarMoe-org/Moesekai) 公开歌词库（兼容 v1–v4 Schema，磁盘按 `revision` 缓存），失败或缺失时自动回退内置 LRC；页面与文本标注 **歌词和翻译来自 Moesekai，歌词翻译：雪莹ちゃん**（非默认译者按实际 `translationCredits.translation` 署名）。
- **HTML + t2i 票据风 UI**：选项图、歌词卡、排行榜、Wordle 棋盘、帮助卡与题型统计均采用 HTML + Jinja2 + AstrBot t2i 渲染（不可用或超时自动回退 Pillow）。
- **QQ 官方机器人原生指令按钮**：支持 `inline keyboard`（`msg_type=2` 优先，自动降级 `<qqbot-cmd-input>` Markdown / 纯文本）；猜歌 `1–12`、歌词猜曲 `1–10`、猜卡面/猜曲绘/Wordle 提供预填 `输入角色` / `输入歌名` 与 `退出本局` 按钮；Wordle 开局发送初始空棋盘图，每步棋盘附操作按钮；结算、帮助、分数、排行榜均附快捷按钮。
- **防剧透与精简交互**：静默 5 秒补答窗口（局中不剧透首答）；精简一行开局/结算文案；猜卡面单字别名误撞不扣次数；消除 `刷新本地数据` 碰撞与裸全局 `退出` 误吞聊天。
- **无缝无损迁移**：首次启动检测到旧版 5 库且新库为空时自动只读迁移，也提供支持 `--dry-run` 的命令行迁移工具。

## 环境与安装

- **AstrBot**：推荐 `4.30+`（Python 3.12+）
- **音频依赖**：猜歌需安装 `ffmpeg`
  ```bash
  # Docker 容器内安装示例
  docker exec -it <容器名> bash -c "apt-get update && apt-get install -y ffmpeg"
  ```
- **Python 依赖**：`pip install -r requirements.txt`（含 `Pillow`、`pilmoji`、`aiohttp`、`aiosqlite`、`pydub`、`jinja2`、`emoji`）
- **安装方式**：将本仓库放入 AstrBot `data/plugins/astrbot_plugin_pjsk_games/` 后重载插件。若从旧版 5 插件升级，**请先禁用旧插件再启用本插件**，避免指令冲突。

## 指令速查

> 全部指令支持 `/` 前缀（如 `/猜歌`、`/歌词猜曲`、`/wordle`）。

### 游戏指令

| 指令 | 别名 / 模式 | 说明 |
| --- | --- | --- |
| `pjsk猜歌` | `猜歌` / `猜歌 2倍速` / `猜歌 倒放` / `随机猜歌` / `自动猜歌` | 12 选 1 听歌猜曲（支持编号或歌名） |
| `pjsk猜卡面` | `猜卡面` / `猜卡` / `自动猜卡面` | 3★/4★ 卡面猜角色（支持中文名/英文/常用昵称） |
| `猜曲绘` | `pjsk猜曲绘` / `猜封面` / `自动猜曲绘` | 处理后曲绘猜歌名（含 3 次答错分类提示） |
| `歌词猜曲` | `猜歌词` / `歌词识曲` / `自动歌词猜曲` | 10 选 1 歌词猜曲（Moesekai 主源 + LRC 兜底） |
| `wordle` | `Wordle` / `pjskwordle` / `自动wordle` | 8 维乐曲属性推理（开局发空棋盘图） |

### 局内与题库

| 指令 | 说明 |
| --- | --- |
| `退出本局` / `仅退出本局` | 发起者或管理员提前结束当前回合 |
| `退出自动模式` | 停止自动续局（本局结束后停止） |
| `切换国服题库` / `切换日服题库` | 切换当前会话题库（五款游戏同步生效） |

### 分数、排行与管理

| 指令 | 说明 |
| --- | --- |
| `pjsk分数` | 查看五款游戏总览战绩 |
| `猜歌分数` / `猜卡面分数` / `猜曲绘分数` / `歌词猜曲分数` / `wordle分数` | 查看单个游戏战绩 |
| `猜歌排行榜` / `猜卡面排行榜` / `猜曲绘排行榜` / `歌词猜曲排行榜` / `wordle排行榜` | 全服排行榜（猜歌、Wordle 另有 `群猜歌排行榜` / `群wordle排行榜`） |
| `自定义名称 [昵称]` | 设置或清除五款游戏共用的排行榜显示名 |
| `pjsk帮助` / `查看统计` | 指令指南卡片 / 猜歌各模式正确率 |
| `pjsk刷新题库` / `pjsk题库状态` | 管理员强制刷新题库与歌词索引 / 查看数量与版本 |
| `pjsk重置次数 [用户ID]` / `重置题型统计` | 管理员维护指令 |

## 数据迁移指南

迁移工具位于 [services/migrate_legacy.py](services/migrate_legacy.py)，**全程以只读模式（`mode=ro`）打开旧库，绝不修改或删除任何旧插件文件与数据库**。

### 方式一：首次启动自动迁移（推荐）

启用 `astrbot_plugin_pjsk_games` 后，若同时满足以下条件，插件会自动执行一次无损迁移并生成 `migration_done.json` 标记：

1. `data/plugin_data/astrbot_plugin_pjsk_games/pjsk_games.db` 的 `user_stats` 为空；
2. 同级 `data/plugin_data/` 下存在任意旧插件数据库（同时兼容短目录名与 `astrbot_plugin_*` 完整名）。

### 方式二：命令行手动迁移 / 预览

```bash
# 1. 先只读预览旧库统计（不写任何文件）
python3 -m astrbot_plugin_pjsk_games.services.migrate_legacy \
  --data-root /AstrBot/data/plugin_data \
  --dry-run

# 2. 执行安全合并迁移（幂等：默认保留目标库中已有的更高分数/次数）
python3 -m astrbot_plugin_pjsk_games.services.migrate_legacy \
  --data-root /AstrBot/data/plugin_data
```

Docker 部署示例（在容器内执行）：

```bash
docker exec astrbot python3 /AstrBot/data/plugins/astrbot_plugin_pjsk_games/services/migrate_legacy.py \
  --data-root /AstrBot/data/plugin_data --dry-run
```

> 迁移内容包括：五款游戏的积分/作答/猜中/连胜/Wordle 步数与分群分数、`account_bindings`（并集去重）、`user_profiles` 自定义昵称（优先级 `card > jacket > lyrics`）、`song_mode_stats` 与 `session_servers.json`（优先级 `song > jacket > lyrics > wordle`），并在事务提交前自动校验行数、总分与 `PRAGMA integrity_check = ok`。

> **提示**：如使用了年度报告等读取旧库的外部插件，请先保留旧插件的 `data/plugin_data/*/*.db` 只读数据目录。

### 跨服务器迁移

迁移至新服务器时，只需打包拷贝以下目录即可完整保留战绩与偏好：

- `data/plugin_data/astrbot_plugin_pjsk_games/pjsk_games.db`（停机或使用 SQLite `.backup` 拷贝）
- `data/plugin_data/astrbot_plugin_pjsk_games/session_servers.json`

## 常用配置项

在 AstrBot WebUI 中配置（由 `_conf_schema.json` 自动生成）：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `default_server` | `jp` | 新会话默认题库（`jp` 日服 / `sc` 国服） |
| `moesekai_lyrics_enabled` | `true` | 启用 Moesekai 公开歌词主源（失败回退内置 LRC） |
| `lyrics_display_mode` | `image` | 歌词展示模式（`image` / `text`） |
| `t2i_render_enabled` | `true` | 启用 HTML + t2i 票据风渲染（失败自动回退 Pillow） |
| `t2i_timeout_seconds` | `25.0` | 单次 t2i 渲染超时（秒） |
| `native_buttons_enabled` | `true` | QQ 官方机器人启用原生 `inline keyboard` 按钮 |
| `jacket_matching_mode` | `permissive` | 猜曲绘匹配模式（`permissive` / `strict`） |
| `answer_timeout` | `30` | 单轮答题时长（秒） |
| `bonus_time_after_first_answer` | `5` | 首位答对后静默补答窗口（秒，`0` 关闭） |
| `daily_play_limit` | `-1` | 每日开局次数上限（`-1` 不限） |
| `wrong_answer_feedback` | `true` | 非官机答错即时简短提示 |
| `quick_entries` | 五款游戏 | 官机结算快捷入口按钮列表 |

## 致谢

- 歌词与翻译数据源：[Moesekai](https://github.com/StarMoe-org/Moesekai)（歌词翻译：雪莹ちゃん 等译者）
- 原猜卡面项目：[astrbot_plugin_pjsk_guess_card](https://github.com/nichinichisou0609/astrbot_plugin_pjsk_guess_card)
- Wordle 玩法与界面借鉴：watagashi-uni 的宵崎奏 Bot
- 题库来源：Haruki MasterData（日服 / 国服）
