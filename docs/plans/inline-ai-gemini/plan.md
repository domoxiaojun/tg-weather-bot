# Inline AI 日报与 Gemini 原生协议（2026-11-12）

目标：让 inline 天气卡片的 AI 日报按钮可用，补齐 Gemini 原生流式生成，并明确配置和使用方法。追加范围：升级现有 SDK，对照最新 Telegram Bot API 评估并落实适用的兼容改进。

- [x] ✅ 检查现有 inline 入口与供应商实现：结果列表已有 AI 日报；卡片按钮被主动拦截；Gemini 已有单次 `generateContent`，缺少原生流式请求。
- [x] ✅ 接通 inline 卡片按钮和结果选择共用的日报编辑流程，处理失败、重复点击及缺少 inline feedback 时的手动触发。
- [x] ✅ 完善 Gemini 原生协议：流式输出、独立系统指令、地址规范化、完成判定与连接清理。
- [x] ✅ 补充针对性协议及 inline 回归测试，同步配置和使用说明。
- [x] ✅ 核实 SDK 最新稳定版：PTB 22.8 仍为最新；OpenAI 2.48.0 → 3.49.0，完成 HTTPX2 超时及测试传输兼容，更新锁文件与自动导出的 requirements。
- [x] ✅ 对照 2026-11-09 发布的 Bot API 10.4，接入 inline callback-only ephemeral 提示和 Guest Rich 引用，记录 Widgets、停止生成、ephemeral 编辑等后续能力。
- [x] ✅ 使用项目虚拟环境完成最小必要单元测试、Ruff、basedpyright、文档链接和差异检查，记录结果。

范围：保留现有启动修复；不修改实际凭据，不提交、推送或部署，不运行本地数据库或 Docker。

## 验证结果（2026-11-12）

- `uv run --frozen --extra assets python -m unittest discover -s tests -q`：141 项通过；新增协议测试使用 HTTP 替身，无真实服务调用。图表测试输出本机缺少部分候选字体的提示，测试通过。
- `uv run --frozen --extra assets ruff check .`：通过。
- `uv run --frozen --extra assets basedpyright --warnings`：0 errors、0 warnings、0 notes。
- `taplo check pyproject.toml uv.lock`、`uv lock --check --offline`：通过。
- `uv export --frozen --no-dev --no-emit-project --no-header | diff - requirements.txt`：一致。
- 对本次修改的 README、部署指南、Telegram 记录及计划运行 Lychee：40 项通过、0 错误。
- 对修改的 Gemini 鉴权代码与配置示例运行 Gitleaks 标准输入扫描，100% 脱敏输出：无发现。
- `git diff --check`：通过。

实现完成并通过必要验证后停止。SDK 版本与 Bot API 适配取舍见 `docs/telegram-bot-api-104-2026-11.md`；线上网关兼容、Telegram 客户端展示以及 BotFather 配置需要部署后实测。

## 追加：完整 SDK/依赖核对与 Argon（2026-11-12）

- [x] ✅ 核对全部 17 项运行依赖、可选依赖和开发工具的 PyPI 最新稳定版本；13 项可更新。Gemini 未安装 SDK，官方 `google-genai` 最新为 3.2.0；和风、彩云同样使用原生 HTTP。
- [x] ✅ 补齐其余 13 项直接依赖的稳定版更新，重新冻结、导出依赖并验证兼容性；保持 Python 3.12 与 PTB 的 HTTPX 版本约束。
- [x] ✅ 核对 `gemini-4-argon`：支持当前原生生成协议；项目没有发送被禁止的参数，无需更换 SDK 或新增生产代码。保留现有默认模型，补充显式切换示例。
- [x] ✅ 记录全部依赖版本、Gemini 原生 HTTP 接入与 Google SDK 的区别，补充 Argon 配置及从设置到请求、响应、日报输出的流式/非流式回归。

追加验证结果：

- 升级后全量测试：142 项通过（含 Argon 两种模式）；测试均使用本地替身，没有真实 AI/Telegram 调用。
- 新版 Ruff 0.17.4：通过；basedpyright：0 errors、0 warnings、0 notes。
- Taplo、锁文件一致性、requirements 自动导出比对、差异检查：通过。
- 本轮修改文档链接检查：51 项通过、0 错误。
- 保留实际 `.env` 和默认 Gemini 模型，不安装 Google SDK，不提交、推送或部署；没有安装/启动本地数据库或 Docker。
