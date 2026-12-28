# DomoWeather Bot (Next-Gen)

A powerful, dual-engine Telegram Weather Bot built with Python 3.12+ and optimal architecture.

## 🌟 Features

- **QWeather Weather API v1 First + Dual-Source Fusion**: Defaults to QWeather's 1 km global unified `/weather/v1/{current,hourly,daily}` API (`QWEATHER_API_VERSION=v1`, ahead of the 2027-06-01 v7 EOL) with Ed25519 JWT auth — natively supplying hourly feels-like temperature, wind gusts (`windGust`), realtime/hourly UV index, dew point, and up to 240h hourly / 30d daily forecasts (with `v7` fallback switch). When enabled, Caiyun fills only missing fields without replacing valid QWeather values.
- **Paid-call Protection**: Caiyun's complete `72h/15d/alert` response is cached by normalized coordinates for one hour. Concurrent misses share one request, so one active location consumes at most one Caiyun call per hour in the current single-container deployment.
- **Hourly Detail**: Shows hourly temperature, provider-reported feels-like temperature when available, precipitation probability/amount, humidity, wind speed, and optional UV index.
- **Visual Richness & High-Speed Rendering**:
  - Pure **Pillow + NumPy** 2× super-sampled frosted-glass rendering pipeline with static backdrop/panel scene caching, shared in-process PNG LRU cache + async single-flight deduplication, and Telegram `file_id` reuse.
  - Generates **Temperature + Feels-like**, **Probability + Rainfall Amount**, **Minutely Rain**, **Daily Range**, **Tide Curve**, **Typhoon Track Radar**, **Bento Weather Card** (with micro-gauges and embedded **12-hour sparkline strip**), and **Multi-City Comparison Card** (shared global temperature scale).
  - Uses **Emoji Reactions** (bot reacts to your messages) and QWeather custom emoji icons.
  - Smart **Outing Window & Quick Tips** insights embedded in realtime views, AI report prompts, and the HTTP/MCP APIs.
- **Conversational & Multi-City UX**:
  - Natural Chinese/mixed queries in private chat, **group `@bot` mentions**, Inline, and Guest Mode (e.g., `@bot 潮安明天会更冷吗`, `明天北京会下雨吗`, `上海穿什么`, `北京 vs 上海 深圳`, `对比常用城市`, `深圳天气卡片`).
  - `/compare` for parallel 2–4 city side-by-side comparison + frosted-glass comparison PNG; `/cities` for one-tap MRU & subscribed city switching.
- **Proactive Intelligence**:
  - **Rain Alerts**: Subscribe to locations; the bot checks on a configurable interval (`RAIN_CHECK_INTERVAL_MINUTES`, default 30) and alerts once per rain episode when rain is approaching, embedding the rain chart directly inside one Rich message.
  - **Inline Mode**: Type `@botname Shanghai` or `@botname 北京 vs 上海` in any chat to share weather or multi-city comparison cards.
  - **Interactive**: "Refresh" button to update weather instantly.

## 🛠 Tech Stack

- **Framework**: `python-telegram-bot 22.8` (JobQueue, Async, Persistence; typed support through Telegram Bot API 10.0).
- **Data**: `Pydantic v2` for robust data modeling.
- **Network**: `HTTPX` (HTTP/2 enabled).
- **Reliability**: bounded requests, shared report generation and success-only caches; optional Redis for caching and Pickle for subscription/delivery persistence.

## 🚀 Quick Start

1.  **Configure**:
    - Copy `.env.example` to `.env` (keep the example file; do not overwrite an existing configuration).
    - Fill in `BOT_TOKEN`, `QWEATHER_API_KEY`, and the QWeather root `QWEATHER_API_HOST`.
    - Default ranges are `QWEATHER_HOURLY_HOURS=72h` and `QWEATHER_DAILY_DAYS=15d`; confirm permissions and pricing in your own QWeather console.
    - Optional: set `ENABLE_CAIYUN_API=true` and `CAIYUN_API_TOKEN` to enable Caiyun (`CAIYUN_MODE=fallback` by default: QWeather-only during normal operation with zero Caiyun quota/latency overhead, automatically falling back to Caiyun only if QWeather fails; set `CAIYUN_MODE=fusion` for parallel merge). All Caiyun calls share the same one-hour coordinate cache; the refresh button only forces QWeather. Review [the command/API cost map](docs/commands-api-mapping.md) for the exact routing and cost ceiling.
    - The current Caiyun package does not include minute-level precipitation. QWeather `/v7/minutely/5m` remains the only minute source; hourly Caiyun precipitation is kept as intensity (`mm/h`), not relabeled as an hourly accumulation (`mm`).
2.  **Run**:

    ```bash
    # 1. 使用 uv 创建虚拟环境
    uv venv --python 3.12 .venv

    # 2. 按锁文件安装依赖（包含开发检查工具）
    uv sync --frozen

    # 3. 启动 Bot
    uv run --frozen python main.py
    ```

`pyproject.toml` 和 `uv.lock` 是依赖的唯一维护来源，`requirements.txt` 仅作自动导出的兼容文件。修改依赖后更新锁文件，再执行 `uv export --frozen --no-dev --no-emit-project --no-header --output-file requirements.txt`，不要手改导出文件。可选 Emoji 资产脚本使用 `uv sync --frozen --extra assets`；普通运行无需该分组。本地可直接使用内存缓存，无需安装 Redis。

开发验证使用项目虚拟环境：

```bash
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen ruff check .
uv run --frozen --extra assets basedpyright --warnings
uv run --frozen python -m compileall -q adapters core domain services utils scripts tests main.py
git diff --check
```

basedpyright 固定为 1.40.2、`recommended` 强度，覆盖业务代码、脚本和测试，要求 0 errors、0 warnings。CI 使用相同锁文件和 uv 0.11.8；Linux 镜像冒烟由 CI 执行。

## 🤖 LLM Configuration

- Select provider with `LLM_PROVIDER=openai` or `LLM_PROVIDER=gemini`.
- OpenAI uses the official Python SDK `3.49.0` (HTTPX2 transport) and defaults to `gpt-5.6-sol` through the Responses API. Telegram and weather APIs continue to use HTTPX 0.28.
- Gemini uses the official `google-genai` 3.12.0 SDK and defaults to the Interactions API. Configure `GEMINI_API_KEY`, `GEMINI_MODEL`, and optionally `GEMINI_API_BASE`. Set `GEMINI_API_MODE=generate_content` for a legacy gateway that only supports `generateContent` / `streamGenerateContent`. `GEMINI_API_VERSION` controls the Developer API version, and `GEMINI_THINKING_LEVEL` plus `GEMINI_MAX_OUTPUT_TOKENS` are optional generation controls.
- Model access depends on the account, selected API version, and gateway. The fallback model remains `gemini-2.5-flash` unless explicitly configured.
- `LLM_MODEL` is still supported as a legacy fallback when provider-specific model values are not set.
- For GPT-5.6, tune reasoning with `OPENAI_REASONING_EFFORT=none|low|medium|high|xhigh|max` and output length tendency with `OPENAI_VERBOSITY=low|medium|high`; the migration baseline remains `medium`.
- OpenAI defaults to `OPENAI_API_MODE=responses`; set `OPENAI_API_MODE=chat_completions` only for compatible proxies or legacy flows.
- AI weather report style can be overridden with `LLM_WEATHER_REPORT_PROMPT` or `LLM_WEATHER_REPORT_PROMPT_FILE`; the built-in prompt already asks the LLM to use Telegram HTML, emoji headers, and blank-line sectioning.
- AI reports stream by default for both OpenAI and Gemini (`LLM_STREAMING=true`). Set it to `false` for single-shot output; Gemini streams must finish with `STOP` before their body can be cached, and thought parts are excluded.
- Reports are cached for `LLM_REPORT_CACHE_TTL_SECONDS` (default 4h, 0 disables). Cache identity includes the location's local date, warning revisions/content, provider, model, prompt and generation settings. Same-key concurrent callers share one generation while receiving independent progress updates.
- Only a completed response with nonempty cleaned body is successful. Empty, failed, timed-out or incomplete output is never cached; canceling one caller or failing its progress delivery does not interrupt other callers.
- If AI reports feel slow, lower `OPENAI_REASONING_EFFORT`, set `OPENAI_VERBOSITY=low`, and set `OPENAI_MAX_OUTPUT_TOKENS`; `LLM_REPORT_TIMEOUT_SECONDS` (default 60s) controls when the bot gives up. Gemini HTTP timeout is configured with `GEMINI_TIMEOUT_SECONDS`.

## Rich Messages (Bot API 10.1–10.5)

Rich output is **enabled by default** (`ENABLE_RICH_MESSAGES=true`) through a thin wrapper over PTB's public `Bot.do_api_request` escape hatch — `python-telegram-bot 22.8` is typed only through Bot API 10.0, so the newer methods are called directly while every surface keeps its MarkdownV2/HTML fallback.

- **Bot API 10.5 compatibility**: `expandable_blockquote` emits the 10.5 `blocks` schema; `getMe` reads `BotFullInfo` fields; optional `AUTO_SYNC_BOT_SETTINGS=true` configures inline mode, location requests, 100% inline feedback, Guest Mode, and private-chat topic sidebar (`has_topic_sidebar`) via `setMySettings` on startup; private-chat replies preserve `message_thread_id`; invited users (`https://t.me/botinvite/...`) receive an automatic welcome.
- **Bot API 9.4+ button icons & 10.3 interactive polish**: weather buttons carry QWeather `icon_custom_emoji_id` when custom weather emoji are enabled; private AI report drafts enable `can_stop` and honor `stopped_message_generation` updates; group ephemeral subscription/help cards edit in place via `editEphemeralMessageText`.

- **Tables** for the hourly and daily views (real column alignment instead of emoji-prefixed text runs), with a full-width date separator row when the hourly table crosses midnight.
- **Compact weather-card hierarchy**: realtime observations and daily details use separate two-column tables; all available life indices sit in their own two-column section immediately before air quality.
- **Warnings without background paint**: official warning summaries use a warning glyph plus bold text, while `marked` remains reserved for precipitation peaks.
- **One-message `/tq` charts**: the automatically selected chart is embedded as a Rich `photo` block, including first-time multipart uploads; refresh and view switches edit the same message.
- **Native streaming** for AI reports in private chats via `sendRichMessageDraft` (an animated 30-second preview using the `thinking` block), finalized with `sendRichMessage`; groups and inline messages use throttled rich edits instead.
- **Rich Inline Mode results** via `InputRichMessageContent`, including weather tables, the help card, life indices and the AI-report placeholder.
- **Inline AI report buttons** edit the shared weather message directly. Selection feedback and manual generation share the same workflow; repeated concurrent clicks are ignored, and failures provide a retry button.
- **10.4 callback-only notices**: inline errors and subscription instructions can be shown only to the clicker, without a chat ID. Unsupported servers fall back to callback alerts.
- **10.4 Rich quotes**: Guest Mode accepts a short city query selected from a Rich message; explicit text after the bot mention takes priority.
- **Guest Mode** (`ENABLE_GUEST_MODE=true`): mention the bot in a chat it has not joined and it replies once with the same rich weather card via `answerGuestQuery`.
- **Rain alerts stay Rich even with charts**: both first-time uploads (`attach://rain_chart`) and cached `file_id`s embed as a `photo` block inside a single Rich alert card, reusing the uploaded `file_id` across subsequent subscribers for the same location.
- **Typhoon & Tide charts in one Rich message**: `/typhoon` and `/tide` embed radar track / tide curve charts directly inside the Rich response with PNG LRU + `file_id` caching.
- **Ephemeral messages** (`ENABLE_EPHEMERAL_MESSAGES=true`): in groups, subscription management replies are visible only to the requesting user, and those commands are registered with `is_ephemeral`.
- Unsupported servers/proxies are detected once (`EndPointNotFound`) and the capability is disabled for the process — functionality degrades, nothing breaks.

See [the Bot API 10.4 and SDK upgrade record](docs/telegram-bot-api-104-2026-11.md) for current adaptation decisions and [the historical 10.0–10.3 record](docs/telegram-bot-api-update-2026-07.md) for earlier wire-format work.

## 🐳 Docker Compose（本地构建）

GitHub Actions 的 CI 负责单元测试、静态检查、全仓类型检查和 Linux 容器冒烟（含默认 root 与自定义 UID 双模式）。`Publish Docker image` 在推送到 `main`、`v*` tag 或手动触发时，先调用可复用 CI；只有同一提交的全部验证通过，才发布 `linux/amd64` 与 `linux/arm64` 镜像到 `ghcr.io/domoxiaojun/tg-weather-bot`（`main` 推送自动更新 `latest` 与 `sha-*` 标签，Pull Request 仅跑 CI 不发布镜像）。首次部署可在服务器构建，也可使用已发布镜像，详见[Docker Compose 部署指南](docs/docker-compose.md)。

完整步骤见 **[Docker Compose 部署指南](docs/docker-compose.md)**，包括首次安装、JWT、Polling/Webhook、更新重建、备份恢复和排障。以下命令在已准备好 Docker Engine 与 Compose v2 的部署服务器上运行。

1.  **Configure `.env`** as above，首次部署创建 `data`、`logs`、`secrets` 目录。
2.  **Run**:
    ```bash
    docker compose config --quiet
    docker compose up -d --build
    docker compose ps
    ```
3.  **Logs**:
    ```bash
    docker compose logs -f
    ```

Polling 模式无需公开端口，但仓库 Compose 默认仍发布 `WEBHOOK_PORT`（默认 8443）；使用 polling 时可删除 `ports` 段。Webhook 必须提供 HTTPS `WEBHOOK_URL` 和合法 `WEBHOOK_SECRET`（1–256 个英文字母、数字、`_` 或 `-`），缺失或不合法会拒绝启动。已有 `.env` 需自行补齐，不会被程序改写。

天气内部 API 的 8080 端口不映射到宿主机，只供同一私有 Docker 网络的服务调用。进程每 30 秒原子更新 `data/health.json`；心跳超过 90 秒，或启用任务超过 `max(两倍调度间隔, 300秒)` 没有进展时，健康检查失败。取数/生成失败单独记录为降级；健康检查不会调用 `getMe`，也不证明真实供应商或 Telegram 收发可用。Compose 每 30 秒检查一次，`unhealthy` 本身不会触发容器重启。

## 📝 Commands

- `/start` - Welcome message.
- `/tq <city>` - Query weather (e.g., `/tq Beijing`, `/tq Beijing 07-05`).
- `/tq <city> hourly 24` - Hourly temperature, native feels-like when available, and precipitation details.
- `/chart <city>` - View temperature/rain/daily/minutely charts or the Bento weather card (`card`).
- `/compare [city1 city2 ...]` - Compare 2–4 cities in parallel (or recent cities when omitted), with one-tap frosted-glass comparison PNG.
- `/cities` - Manage and switch between recent & subscribed cities in one tap.
- `/report <city>` - **AI Weather Report** (Requires OpenAI/Gemini Key; cache hits skip draft animation and send immediately).
- `/typhoon [city]` - Active tropical cyclones, impact assessment, and embedded track radar chart (basin NP only).
- `/tide [coastal city]` - Nearest tide station's high/low tide table plus the embedded tide curve.
- `/diag` - Admin-only sanitized runtime diagnostics (`SUPER_ADMIN_ID`), including cache hit rates, fusion hot-cache metrics, and PNG render engine stats.
- `/rain_sub <city> [level]` / `/rain_unsub <city>` / `/rain_my` - Manage rain alerts. Each subscription
  carries its own sensitivity: 全部降雨 (any measurable rain) / 一般降雨 (default, skips drizzle) /
  仅大雨 (≥8mm/h only, and never on probability alone). `/rain_my` opens a card (rich blocks in private
  chats) showing per-city level, last alert time and quiet-hours state, with buttons to change level,
  unsubscribe, flip to the daily card, or one-tap subscribe the last queried city.
- `/daily_sub <city> [HH:MM]` / `/daily_unsub <city>` / `/daily_my` - Manage daily brief subscriptions with an optional custom push time (default 08:00 in `TIMEZONE`). `/daily_my` is a card too: quick-pick time buttons (06:30/07:00/07:30/08:00) per city, unsubscribe, and a flip to the rain card. The weather card offers both `🔔 降雨提醒` and `📅 早安简报` one-tap subscribe buttons.
- **Send Location** - Auto-query + Rain Chart.
- **Inline**: `@your_bot Beijing` - Share weather anywhere. The first result follows explicit dates/ranges/counts (for example `明天`, `3-5`, `daily 2`, `2026-11-05`); other shortcuts remain available. Dates use the queried location's timezone, falling back to `TIMEZONE`; missing forecasts are identified explicitly.
- **Guest**: mention `@your_bot Beijing` in a chat where the bot is not a member; the bot replies as itself once.

## 给另一个聊天 Agent 调用

天气 API 默认关闭。需要让另一个机器人代查天气时，在 `.env` 开启并设置随机 Token：

```dotenv
WEATHER_API_ENABLED=true
WEATHER_API_HOST=0.0.0.0   # 只有同一 Docker network 的服务才这样设
WEATHER_API_PORT=8080
WEATHER_API_TOKEN=一段足够长的随机字符串
```

接口只支持 GET，并要求 `Authorization: Bearer <WEATHER_API_TOKEN>`（也兼容 `X-Weather-API-Key`）。

- `GET /v1/weather?city=潮安`：返回统一天气 JSON、智能出行建议 `insights`（`outing_window` + `quick_tips`）、Telegram Rich Blocks，以及不能渲染 Rich Blocks 时的 `fallback_text`（MarkdownV2）。
- `GET /v1/weather/card.png?city=潮安`：返回可直接交给 `send_photo` 的 PNG 天气卡片（含 12h 温度微缩折线与微仪表条）。
- `GET /v1/weather/report?city=潮安`：返回同一份天气数据生成的 AI 总结；未配置 LLM 时会返回 `available=false`。
- `GET /v1/weather?city=潮安&include=report,image`：一次返回 AI 总结和 base64 PNG，适合调用方只想请求一次的场景。
- `GET /v1/weather/compare?cities=北京,上海,深圳`：并行对比 2–4 个城市的实况温度、最暖/最凉摘要、温差、Rich Blocks 与降级文本。
- `GET /v1/weather/compare.png?cities=北京,上海,深圳`：返回同温标暗色毛玻璃多城对比长图 PNG。

如果两个服务在同一个 Compose 网络，调用地址使用 `http://weather_bot:8080`；如果是两个独立 Compose 项目，需要把它们加入同一个 Docker external network。不要把 API 端口公开到公网；不同主机之间应使用反向代理/TLS 或专用内网通道。这个接口是天气服务 API，不是 Bot-to-Bot Telegram 对话，也不会把 Bot Token 暴露给调用方。

## 🔔 Subscriptions

- Click the **🔔 Subscribe Rain Alert** button under any weather message to enable rain monitoring for that location (checked every `RAIN_CHECK_INTERVAL_MINUTES`, default 30).
- Scheduled rain alerts and daily briefs can be toggled with `ENABLE_RAIN_ALERTS` and `ENABLE_DAILY_BRIEF`.
- Daily briefs fire at 08:00 in the subscription location's timezone (falling back to `TIMEZONE`, default `Asia/Shanghai`); each subscription can override this with `/daily_sub <city> HH:MM` (minute-level dispatcher).
- **Official weather warnings are pushed proactively** to rain-alert subscribers (`ENABLE_ALERT_PUSH`, checked every `ALERT_CHECK_INTERVAL_MINUTES`, default 10). Every valid warning is considered, most severe first; display limits do not truncate delivery. Each revision (ID, publication time, severity and content) alerts once. Levels in `ALERT_QUIET_HOURS_EXEMPT_LEVELS` (default 红色/橙色) bypass quiet hours. Other active warnings are held until the window closes.
- **Tropical cyclone alerts** (`ENABLE_TYPHOON_ALERTS`, basin `NP` only — that is all QWeather covers): severity comes from **wind-circle membership**, not raw distance. Being inside the 30/50/64-knot circle (Beaufort 7/10/12) maps to 黄色/橙色/红色, and the quadrant radius is picked by bearing from the storm centre, so an alert means the wind really reaches you. Storms with no reported radii fall back to a distance watch (`TYPHOON_WATCH_DISTANCE_KM`). Re-alerts happen on escalation (a tighter circle or a closer 100 km bucket), never on every check. `/typhoon [城市]` queries active storms on demand.
- **Derived event alerts** (`ENABLE_DERIVED_EVENT_ALERTS`): air-quality deterioration (`AQI_ALERT_THRESHOLD`), extreme temperature (`HIGH_TEMP_ALERT_THRESHOLD` / `LOW_TEMP_ALERT_THRESHOLD`) and strong wind (`WIND_ALERT_SCALE_THRESHOLD`), each fired at most once per day per location.
- Rain alerts are **episode-based per subscription**: one alert when rain becomes imminent, silence until that episode ends; `RAIN_ALERT_COOLDOWN_HOURS` (default 4h) additionally guards against flapping. Quiet hours (`RAIN_ALERT_QUIET_HOURS`, default 23:00-07:00) are evaluated **in each subscription's own timezone** and suppress the send without recording the episode, so the alert still arrives afterwards.
- Rain alerts attach the **minute-level precipitation chart** when 5-minute data is available (matching what actually triggered them), falling back to the hourly chart otherwise.
- Scheduling is **per-location**: `/daily_sub 东京 07:30` fires at 07:30 Tokyo time, not at the global `TIMEZONE`. Briefs missed while the bot was down are re-sent within `DAILY_BRIEF_CATCHUP_HOURS` (default 2h).
- A failed daily brief immediately sends a short failure report to its subscription chat/topic, naming the location, target local date and failed stage. Once delivered, that day's task ends: no ordinary-weather replacement or automatic regeneration. A failed delivery retries only the prepared message within the catch-up window. `sent` and `failed_reported` are persisted separately and survive restarts, including catch-up across midnight.
- Each subscription independently stores its forum topic, timezone, level, push time and alert state. One chat keeps at most one subscription per type/location; subscribing again updates that record's target. Management buttons use stable IDs; a deleted subscription or an old indexed button only prompts a refresh.
- Each chat can subscribe up to `MAX_SUBSCRIPTIONS_PER_CHAT` (default 3) cities per subscription type; rain alerts attach the hourly precipitation chart.
- Subscription locations are geocoded and normalized on subscribe; chats that block the bot are removed from push lists automatically.
- Ambiguous city names (e.g. 朝阳) prompt an inline chooser instead of silently picking the first match.

启动后、调度前会把旧订阅幂等迁移为同一 Pickle 中的版本化标准字典。旧数据与 `subscriptions_legacy_snapshot` 保留，首次迁移额外保留 `data/bot_data.pickle.pre-v2.bak`，独立于 `.bak1..N` 轮转。旧聊天的全局话题作为各旧订阅的初始话题。更新时保留整个 `data/`，继续单实例运行。

## 🔐 QWeather Authentication (API Key or Ed25519 JWT)

QWeather accepts either a long-lived API key or a short-lived Ed25519-signed JWT. The API key is **not** removed, but its daily request volume gets limited from 2027-01-01, so JWT is the better long-term choice.

```bash
uv run --frozen python scripts/generate_qweather_key.py     # writes secrets/ (gitignored)
```

Upload the printed **public** key to the QWeather console, then set the Credential ID and Project ID it returns:

```env
QWEATHER_JWT_PRIVATE_KEY_FILE=secrets/qweather_ed25519_private.pem
QWEATHER_JWT_KID=<Credential ID>
QWEATHER_JWT_SUB=<Project ID>
```

`QWEATHER_AUTH_MODE=auto` (the default) signs JWTs as soon as those three are present and keeps using the API key otherwise, so migration needs no code change. Tokens are cached and re-signed 60s before expiry (`QWEATHER_JWT_TTL_SECONDS`, default 900, max 86400). Set `jwt` to make a misconfiguration fail loudly, or `api_key` to pin the old scheme.

## 🧭 Discovery & buttons

- The bot registers **scoped command lists**: private chats get `/start` plus everything, groups get a shorter menu (the `/start` location keyboard is private-only). Personal bookkeeping commands carry the Bot API 10.2 `is_ephemeral` flag.
- `setMyShortDescription` / `setMyDescription` are set on startup, so the profile page explains the bot before anyone presses Start.
- Semantic buttons are colour-coded with the Bot API 10.x `style` field (subscribe = green, unsubscribe = red, AI report = blue); neutral navigation stays uncoloured. Older clients ignore the field.
- Weather cards carry a **📤 分享** button (`switch_inline_query`) that opens a chat picker and shares the card through inline mode.

## ⚙️ BotFather Checklist

- **Inline mode**: enable via `/setinline`.
- **Inline feedback**: set `/setinlinefeedback` to **Enabled (100%)** for automatic AI generation after selecting a report. Without feedback, press **生成日报** on the sent placeholder; the **AI日报** button on a weather card also works directly.
- **Guest Mode**: open the BotFather MiniApp → Bot Settings → **Guest Mode** and enable it. Code startup logs whether Telegram reports `supports_guest_queries=true`.

## 📄 License

This project is licensed under the [MIT License](LICENSE).

You may use, modify, and distribute the code (including for commercial self-hosting). Running a public paid instance under your own brand is fine; please do not present third-party deployments as the official DomoWeather service.

## 📚 Architecture & Documentation

```text
main.py               # Polling / Webhook 入口
adapters/             # 和风主源 (qweather.py) 与彩云补全 (caiyun.py)
core/                 # 配置、Bot 工厂、调度器与 Telegram 交互处理器 (handlers/)
domain/               # Pydantic 天气模型、地理坐标、订阅状态与类型定义
services/             # 融合热缓存、出行洞察、Pillow/NumPy 渲染与缓存、LLM、HTTP API、MCP
utils/                # Redis/LRU 缓存、Rich/MarkdownV2 格式化、原子持久化备份、图标映射
resources/            # 捆绑圆体字体 (GB2312) 与和风自定义 Emoji 映射
scripts/              # CJK 容器冒烟、密钥生成、健康检查与 Emoji 工具脚本
tests/                # 全量离线 unittest 回归测试集
docs/                 # 部署、HTTP API、MCP、双源策略与协议文档（见 docs/README.md）
```

- **[完整文档导航](docs/README.md)**
- [Docker Compose 部署指南](docs/docker-compose.md) · [Webhook 速查](WEBHOOK_GUIDE.md)
- [外部聊天 Agent 天气调用使用指南](docs/external-weather-api-guide.md)
- [公网天气 MCP 接入与使用说明（HTTPS + Bearer Token）](docs/mcp-agent-guide.md)
- [天气 API 本地文档索引与双源策略](docs/weather-api-index.md)
- [项目命令、API 调用与成本路由](docs/commands-api-mapping.md)
- [和风图标 → Telegram 自定义 Emoji](docs/weather-custom-emoji.md)（映射：`resources/weather_custom_emoji.json`，Docker `./data` 卷可覆盖）
- [Telegram Bot API 10.5 适配与加固记录](docs/telegram-bot-api-105-2026-12.md)
- [Telegram Bot API 10.4、SDK 升级与 Gemini 原生流式](docs/telegram-bot-api-104-2026-11.md)
- [Telegram Bot API 10.0–10.3 与 PTB 兼容性核对](docs/telegram-bot-api-update-2026-07.md)
- [天气输出与卡片视觉设计](docs/weather-output-design-2026-09.md)
- [OpenAI SDK 与 GPT-5.6 Sol 迁移记录](docs/openai-gpt-5p6-upgrade-2026-07.md)
