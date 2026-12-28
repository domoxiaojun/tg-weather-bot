# DomoWeather 文档目录

本目录集中维护项目的部署、接口集成、双源策略、Telegram Bot API 适配与视觉设计文档。

## 部署与运维

| 文档 | 说明 |
| --- | --- |
| [Docker Compose 部署指南](docker-compose.md) | 首次安装、GHCR 镜像、JWT、Polling/Webhook、健康检查、备份恢复与排障 |
| [Webhook 部署速查](../WEBHOOK_GUIDE.md) | Polling 与 Webhook 模式切换及 Nginx 反向代理简明参考 |
| [安装与依赖核对（2026-09）](installation-audit-2026-09.md) | 容器字体、依赖锁与构建链路审校记录 |

## 外部集成（HTTP API & MCP）

| 文档 | 说明 |
| --- | --- |
| [外部聊天 Agent 天气调用使用指南](external-weather-api-guide.md) | 内网 HTTP API（`/v1/weather`、`card.png`、`report`、`compare`、`compare.png`）认证与接入 |
| [公网天气 MCP 接入与使用说明](mcp-agent-guide.md) | 17 个只读 Streamable HTTP MCP 工具、Token 轮换与代理配置 |

## 数据源、路由与成本控制

| 文档 | 说明 |
| --- | --- |
| [天气 API 本地文档索引与双源策略](weather-api-index.md) | 和风优先 + 彩云字段级补全策略与禁止估算规则 |
| [项目命令、API 调用与成本路由](commands-api-mapping.md) | 命令/回调/定时任务对应的 profile、融合热缓存、PNG 缓存与调用上限 |
| [和风天气完整 API 整理（2026-07）](qweather-api-reference-2026-07.md) | 和风官方接口分类、字段与接入状态 |
| [和风天气更新核对（2026-07）](qweather-api-update-2026-07.md) | 接口变更核对与迁移记录 |
| [彩云天气当前套餐 API 整理（2026-07）](caiyun-api-reference-2026-07.md) | 彩云综合接口字段、单位与 1 小时缓存配额说明 |

## Telegram Bot API、视觉与 AI 模型

| 文档 | 说明 |
| --- | --- |
| [Telegram Bot API 10.5 适配记录（2026-12）](telegram-bot-api-105-2026-12.md) | Bot API 10.5 Schema、设置同步、渲染瘦身与稳定性加固 |
| [Telegram Bot API 10.4 与 Gemini 原生流式（2026-11）](telegram-bot-api-104-2026-11.md) | 10.4 回调通知、Rich 引用与 Gemini 适配记录 |
| [Telegram Bot API 10.0–10.3 兼容性核对（2026-07）](telegram-bot-api-update-2026-07.md) | Rich 块线格式与 Ephemeral 协议核对 |
| [天气输出与卡片视觉设计（2026-09）](weather-output-design-2026-09.md) | 天气卡片、信息层级与展示约束 |
| [和风图标 → Telegram 自定义 Emoji](weather-custom-emoji.md) | 自定义天气图标包制作、导入与运行时查找规则 |
| [图表字体说明](../resources/fonts/README.md) | 捆绑 GB2312 圆体与 OpenType `cmap` 生僻字回退机制 |
| [OpenAI SDK 与 GPT-5.6 迁移记录](openai-gpt-5p6-upgrade-2026-07.md) | OpenAI Responses API 与推理参数配置记录 |

## 历史参考与设计归档

- [和风天气 API 历史盘点（2026-04）](qweather-api-analysis.md)（历史迁移背景参考）
- `docs/plans/`：过往专项设计与验收计划归档目录
