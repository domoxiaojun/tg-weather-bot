# Telegram Bot API 10.5 适配与全方位加固记录

核对日期：2026-12-26。验证范围为本地模拟传输与全量自动化测试；未连接线上 Telegram 服务端、真实天气供应商或生产 Docker 宿主机。

## Bot API 10.5 核对结论

官方最新稳定版本为 **Bot API 10.5**（2026-11-22 发布，截至核对日无 10.6）；`python-telegram-bot` 最新稳定版仍为 **22.8**（typed 至 Bot API 10.0），继续通过 `Bot.do_api_request` 与 `api_kwargs` 接入新协议。

| 变更 / 能力 | 业务处理 |
| --- | --- |
| **10.5 破坏性变更：`InputRichBlockExpandableBlockQuotation`** | `services/telegram_rich.py` 的 `expandable_blockquote()` 已从旧字段 `text` 迁移为 10.5 规范的 `blocks` 数组，并加入 `_BLOCK_TYPES`；避免官方预警富文本卡片被 10.5 服务端 400 拒收降级。 |
| **10.5 `setMySettings` 程序化配置** | 新增 `RichMessenger.set_my_settings()` 与开关 `AUTO_SYNC_BOT_SETTINGS`（默认 `false`）；开启后启动自动同步 `supports_inline_queries`、`inline_query_placeholder`、`needs_inline_query_location`、`inline_feedback_share_denominator=1`、`supports_guest_queries` 与私聊话题侧边栏（`ENABLE_PRIVATE_TOPIC_SIDEBAR`）。 |
| **10.5 `BotFullInfo` 类型拆分** | 新增 `RichMessenger.get_bot_full_info()` 兼容读取 `getMe` 返回的 10.5 字段（含 `has_topic_sidebar`、`supports_guest_queries` 等）。 |
| **10.5 私聊话题透传与批量邀请欢迎** | 私聊 `start` / `help` / `subscriptions` / `report` 的 `send_rich` 与 `stream_draft` 统一透传 `message_thread_id=topic_id(update)`；监听 `WriteAccessAllowed.inviter` 自动欢迎通过 `https://t.me/botinvite/...` 邀请的新用户。 |
| **10.3 流式停止生成（`can_stop`）** | 私聊 AI 日报 `sendRichMessageDraft` 启用 `can_stop=True`；`main.py` 在 `allowed_updates` 注册 `stopped_message_generation`，`ReportHandlers.handle_stopped_generation` 取消对应草稿任务并阻止竞态落地，同时在 `LLMService` 仅当最后一位等待者退出时才取消上游生成。 |
| **10.2/10.3 群聊 Ephemeral 原地编辑** | 新增 `RichMessenger.edit_ephemeral()`（`editEphemeralMessageText`），群聊临时订阅卡与帮助卡优先原地编辑，失败优雅降级；同时修复 `send_personal_text` 漏检 `FEATURE_EPHEMERAL` 的开关一致性缺陷。 |
| **9.4+ 按钮自定义图标（`icon_custom_emoji_id`）** | `utils/formatter.py:styled_button()` 在启用自定义天气 emoji 与 `ENABLE_BUTTON_CUSTOM_EMOJI=true` 时自动附加和风 custom emoji ID，老客户端无感兼容。 |

## 本轮同步完成的全栈优化摘要

- **数据层与算法**：修复 QWeather `/v7/` `code=="204"` 负缓存穿透、逐日 AQI UTC→本地时区错位、JWT `iat - 30s` 时钟偏移缓冲与 `ttl=60` 缓存失效、瞬态 502/503/504 重试与网格坐标缓存归一化；修复彩云 `_probability_pct` 1%→100% 误判、账户级 401/403/429 全局冷却与 `WIND` 图标映射；融合层增加彩云延迟预算（`CAIYUN_FUSION_WAIT_SECONDS`）与独有预警合并；修复 `TyphoonWindRadius.for_bearing(-1e-17)`、`WeatherData.local_today` 非法时区、`assess_storm` 同级取最近点与预警排序权重。
- **LLM 与 Gemini Interactions API**：显式关闭 `AsyncStream` 连接并兜底终态 `output_text`；禁用 `automatic_continuation` 防止 `store=False` 隐式重计费；补齐 `generate_content` 模式 `generationConfig`；新增全局并发上限（`LLM_MAX_CONCURRENCY`）、用户冷却与日配额、紧凑 JSON Prompt、栈式 HTML 标签校验与过期预警过滤。
- **MCP 与内部 HTTP API**：补充连接数上限、401/403 限流与脱敏审计、Token 按 `mtime` 热重载、默认禁止 MCP `refresh_qweather=true`（`WEATHER_MCP_ALLOW_REFRESH`）、严格站点/日期校验与卡片渲染线程池+PNG 缓存隔离。
- **渲染与依赖瘦身**：修复潮汐图非整点极值点插值标注；以 `threading.local()` 消除多线程 FreeType/ImageDraw 竞态；缓存静态 `create_backdrop` 并消除循环内 26.7MB 临时层分配；用纯 Python OpenType `cmap` 解析与纯 NumPy PCHIP 样条**彻底移除 `matplotlib` 与 `scipy`（共减少 10 个包）**，重写 `scripts/check_cjk_font.py` 覆盖真实 Pillow 路径与全 6 图+天气卡。
- **持久化、健康监控与容器加固**：实现 `AtomicPicklePersistence`（临时文件 + `fsync` + `0o600` + `os.replace`）、损坏自动回滚 `.bak1`、受限 `Unpickler`、`Subscription.briefs` 历史自动修剪、定期热备份、Redis `socket_timeout=5`、心跳异常自愈与 `/diag` 管理员诊断；`Dockerfile` 升级为多阶段非 `root` 构建并直调 `/app/.venv/bin/python`，加固 `docker-compose.yml`、CI/CD 权限与 `generate_qweather_key.py` 原子权限创建。
