# Telegram Bot API 10.4、SDK 升级与 Gemini 原生流式

核对日期：2026-11-12。验证范围为本地模拟传输与自动测试；未验证线上 Telegram 客户端和真实 AI 网关。

## SDK 版本

| 组件 | 原版本 | 本次版本 | 处理 |
| --- | --- | --- | --- |
| python-telegram-bot | 22.8 | 22.8 | PyPI 与官方 stable 文档仍为此版本，typed 支持到 Bot API 10.0，继续使用公开扩展入口接入新字段 |
| OpenAI Python SDK | 2.48.0 | 3.49.0 | 升级至 PyPI 最新稳定版；新版依赖 HTTPX2，超时改用 SDK 导出的 `Timeout`，SDK 测试替身同步使用 HTTPX2 |
| Gemini | HTTPX 原生 REST | HTTPX 原生 REST + SSE | 无既有 Google SDK；沿用现有传输，补齐原生流式协议 |

依赖以 `pyproject.toml`、`uv.lock` 为准，`requirements.txt` 重新自动导出。OpenAI 默认模型及用户显式配置不变。Telegram/天气/Gemini 保留 HTTPX 0.28，HTTPX2 由 OpenAI SDK 使用。

版本依据：[PTB PyPI](https://pypi.org/project/python-telegram-bot/)、[PTB stable 文档](https://docs.python-telegram-bot.org/en/stable/)、[OpenAI 3.49.0 PyPI](https://pypi.org/project/openai/3.49.0/)、[OpenAI 官方 SDK 指南](https://developers.openai.com/api/docs/libraries)。

## 追加：全部直接依赖核对

2026-11-12 逐项读取 PyPI JSON 元数据，共核对 14 项运行依赖、1 项可选资产依赖、2 项开发工具。下表“检查前”是上轮 OpenAI SDK 升级后的状态；更新了剩余 13 项，未更新的 4 项已经是最新稳定版。传递依赖由锁文件解析，未宣称所有传递依赖均为最新。

| 依赖 | 检查前 | 当前固定版本 / 当日最新稳定版 | 处理 |
| --- | --- | --- | --- |
| python-telegram-bot | 22.8 | [22.8](https://pypi.org/project/python-telegram-bot/22.8/) | 已最新 |
| OpenAI | 3.49.0 | [3.49.0](https://pypi.org/project/openai/3.49.0/) | 已最新 |
| HTTPX | 0.28.1 | [0.28.1](https://pypi.org/project/httpx/0.28.1/) | 已最新；保留 PTB 的 `<0.29` 约束 |
| Pydantic | 2.13.4 | [2.14.3](https://pypi.org/project/pydantic/2.14.3/) | 更新 |
| pydantic-settings | 2.14.2 | [2.16.2](https://pypi.org/project/pydantic-settings/2.16.2/) | 更新 |
| Matplotlib | 3.11.1 | [3.11.2](https://pypi.org/project/matplotlib/3.11.2/) | 更新 |
| Pillow | 12.3.0 | [13.0.0](https://pypi.org/project/pillow/13.0.0/) | 更新；已核对 13.0 破坏性变更与本项目图像用法 |
| Redis Python 客户端 | 8.0.1 | [8.1.0](https://pypi.org/project/redis/8.1.0/) | 更新客户端包，不安装数据库服务 |
| Loguru | 0.7.3 | [0.8.0](https://pypi.org/project/loguru/0.8.0/) | 更新 |
| cryptography | 49.0.0 | [50.0.2](https://pypi.org/project/cryptography/50.0.2/) | 更新；保留 Ed25519 / PKCS8 用法 |
| python-dotenv | 1.2.2 | [1.2.4](https://pypi.org/project/python-dotenv/1.2.4/) | 更新 |
| NumPy | 2.5.1 | [2.5.4](https://pypi.org/project/numpy/2.5.4/) | 更新 |
| SciPy | 1.18.0 | [1.18.1](https://pypi.org/project/scipy/1.18.1/) | 更新 |
| uvloop | 0.22.1 | [0.23.0](https://pypi.org/project/uvloop/0.23.0/) | 更新；保留非 Windows 环境标记 |
| CairoSVG（可选） | 2.9.0 | [2.9.1](https://pypi.org/project/cairosvg/2.9.1/) | 更新 |
| Ruff（开发） | 0.16.0 | [0.17.4](https://pypi.org/project/ruff/0.17.4/) | 更新 |
| basedpyright（开发） | 1.40.2 | [1.40.2](https://pypi.org/project/basedpyright/1.40.2/) | 已最新 |

Gemini、和风、彩云都使用项目自己的 HTTP 适配器；它们没有单独安装供应商 SDK。Google 推荐的官方 Python SDK 是 [google-genai，当前稳定版 3.2.0](https://pypi.org/project/google-genai/3.2.0/)；旧 `google-generativeai` 已停止积极维护。本项目二者均未使用，因此此次没有“升级 Google SDK”操作。[Google 官方库说明](https://ai.google.dev/gemini-api/docs/libraries)

## 最新 Bot API 适配取舍

官方最新版本是 2026-11-09 发布的 10.4。[官方更新日志](https://core.telegram.org/bots/api-changelog)

| 能力 | 业务价值与本次处理 |
| --- | --- |
| 10.4 callback-only ephemeral 回复 | 已接入 inline 的错误提示与订阅入口说明。仅传 `callback_query_id`，不传 `chat_id` 或 `receiver_user_id`；另行应答 callback。旧服务失败时退回弹窗，不发送普通群消息。能力探测独立于原有群组 ephemeral。 |
| 10.4 Rich 引用 `TextQuote.rich_texts` | 已接入 Guest 查询。提及后无明确城市时，优先读取用户选中的短引用，再回退被回复消息；嵌套格式仅提取文本，保留长度限制。PTB 未类型化字段通过 `api_kwargs` 读取。 |
| 10.4 `quote_rich_texts` 发送引用 | 当前天气卡与日报不引用原文发送，暂不增加引用载荷；未来“解释选中预警”可结合此能力。 |
| 10.4 Widgets 交互天气面板 | 可用于逐小时曲线、城市切换等交互；生产环境当前仅限私聊，自动保护内容且不能转发，inline Widgets 尚未开放。不适合替换现有分享卡，暂不接入。 |
| 10.3 Rich 草稿停止按钮 | 值得后续实现。必须同时接收停止更新、取消对应消费者、处理多用户共享生成与最终落地竞态；不能只开启 `can_stop` 却继续生成。 |
| 10.3 ephemeral 编辑 | 群内订阅卡原地编辑可进一步完善，需要针对 ephemeral 消息 ID 接入专用编辑端点。本次不扩大订阅状态管理范围。 |
| 10.3 禁用按钮、Rich 内嵌按钮 | 可改善生成进度呈现；当前保留已有兼容回调键盘，并用服务端防重入避免重复生成。 |
| 10.4 TON、礼物、分享主题、托管机器人扩展 | 与现有天气查询/预警主流程无直接收益，暂不接入。 |

参数依据：[EphemeralMessageParameters](https://core.telegram.org/bots/api#ephemeralmessageparameters)、[TextQuote](https://core.telegram.org/bots/api#textquote)、[sendRichMessageDraft](https://core.telegram.org/bots/api#sendrichmessagedraft)。Ephemeral 消息不保证离线送达；真实展示依赖 Telegram 服务和客户端。

## Inline AI 日报

原实现支持在 `@bot 城市` 的结果列表里选择 AI 日报，但分享天气卡片上的 AI 按钮被主动拒绝。本次将两者接入同一条编辑流程：

1. 点击天气卡片上的「AI日报」，在原消息展示生成进度与最终日报。
2. 直接选择「AI 天气日报」时，BotFather `/setinlinefeedback=100%` 会触发自动生成。
3. 没有反馈时，可点已发送消息上的「生成日报」手动开始。
4. 同一条 inline 消息的并发触发只处理一次；失败显示原因和「重试日报」，完成后提供「普通天气」返回按钮。
5. 没有配置 AI 供应商时，结果列表不提供等待生成的占位；旧卡片按钮会提示尚未配置。

依据：[ChosenInlineResult](https://core.telegram.org/bots/api#choseninlineresult)、[editMessageText](https://core.telegram.org/bots/api#editmessagetext)。这里的 inline 指输入框中的 `@机器人 城市` 查询；发送出来的卡片按钮属于 callback，两者都可以编辑同一条 inline 消息。

## Gemini 配置

```dotenv
LLM_PROVIDER=gemini
GEMINI_API_KEY=你的密钥
GEMINI_MODEL=gemini-2.5-flash
GEMINI_API_BASE=https://generativelanguage.googleapis.com
GEMINI_TIMEOUT_SECONDS=60
LLM_REPORT_TIMEOUT_SECONDS=60
LLM_STREAMING=true
```

模型可换成账号或网关实际支持的名称；此示例沿用项目默认值。`GEMINI_API_BASE` 支持域名、网关路径前缀以及 `/v1beta`、`/v1` 后缀，未指定版本时追加 `/v1beta`，不要填写完整的 `:generateContent` 路径。`models/` 模型前缀会被规范化。

使用 `x-goog-api-key` 鉴权和独立 `systemInstruction`。流式调用 `streamGenerateContent?alt=sse`，非流式调用 `generateContent`。只输出候选正文，不显示 `thought`；只有明确 `STOP` 且正文非空才算成功。截断、屏蔽、上游错误、超时和取消不会缓存残缺结果；流连接会关闭。网关若只支持非流式，可设置 `LLM_STREAMING=false`。

协议依据：[Gemini API 鉴权](https://ai.google.dev/api/rest)、[内容生成与流式协议](https://ai.google.dev/api/generate-content)。

### Gemini 4 Argon

本项目的天气日报接口可配置 `gemini-4-argon`，这是 Google 官方模型 ID。当前 `GEMINI_MODEL` 会原样传给原生生成接口，支持单次和流式输出，没有旧模型白名单。将示例中的模型配置改为：

```dotenv
GEMINI_MODEL=gemini-4-argon
```

其余 Key、网关、流式和超时配置沿用前述设置。模型版本、SDK 版本、API 协议是不同的层次：调用新模型不必先引入 Google SDK。当前请求未设置 Argon 不支持的 `thinkingBudget`、`MINIMAL`、`candidateCount` 或显式 `cachedContent`，也不附加采样参数；推理等级使用模型默认值。应用本身的日报结果缓存仍可使用，它与 Google 的显式上下文缓存无关。

本次增加 Argon 名称从配置到 HTTP 请求、非流式/流式响应再到日报结果的模拟传输回归。此结论限定于本项目的短文本天气日报；未接入 Argon 长输出续接、工具调用或 Interactions 后台任务。未使用真实 API Key 调用，账号权限、代理是否开放该模型和实际响应速度仍需部署环境确认。

官方依据：[Argon 模型说明](https://aistudio.google.com/docs/models/gemini-4-argon)、[Argon 迁移说明](https://aistudio.google.com/docs/whats-new-gemini-4-argon)、[GenerateContent API 约定](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/guides/gemini-4-argon)。

## 验证

最终命令和结果记录于[本次计划](plans/inline-ai-gemini/plan.md)。测试覆盖 SDK 两种接口、Gemini 原生线格式和失败终态、inline 自动/手动触发及防重入、10.4 仅点击者可见的载荷和 Rich 引用解析。
