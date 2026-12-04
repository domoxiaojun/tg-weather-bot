# 全量天气查询 MCP 设计

供运营方自己的多用户 Agent 通过公网 HTTPS 和固定 Bearer Token 调用。MCP 公布已有只读能力、校验参数、执行调用并交付原结果。用户、定时任务、订阅、目的地和消息投递由调用方管理。实现和本地验收情况见文末。

## 一次调用是什么样

Agent 要“潮安天气卡和日报”时，调用 `weather_get`，参数为 `{"city":"潮安","include":"report,image"}`。天气后端一次取得同一份天气数据，并按现有逻辑制图、生成日报。Agent 收到原响应中的 `location`、`updated_at`、`weather`、`card`、`image`、`report` 等实际字段；日报超时但天气和图片成功时，照常取得图片及 `report.available=false`。只要 PNG 时，改调 `weather_card_png`，返回图片内容块。

```mermaid
flowchart LR
    A[远程 Agent] -->|HTTPS /mcp · Bearer| P[域名与 TLS 反向代理]
    P --> M[MCP 监听器 · 鉴权和工具分派]
    M --> S[共用的天气查询服务、缓存和渲染器]
    H[原内网 HTTP API] --> S
    B[Telegram Bot] --> S
```

## 已确定的范围

- 发布项目已有的只读接口和数据，包括现有日报。普通查询不额外生成总结、风险判定或出行建议。PNG 天气卡、趋势图和已有日报均可显式请求。
- 沿用源接口的字段、单位、日期、时间戳、来源、空值和业务错误。和风或彩云的原生观测、预报和官方预警遵循现有模型与融合规则。供调用的结果是**本项目已经输出的数据**，没有另行开放供应商任意 URL 或付费接口代理。
- MCP 只服务当次调用，不要求最终用户身份、Telegram 聊天 ID、话题 ID 或回调 ID。订阅、推送、Guest/Inline 回复、消息编辑、Telegram 文件上传和管理配置都在渠道侧。

## 工具清单

下表的名称为拟定的 `tools/list` 名称。每个工具声明中文说明、必填项、枚举、默认值和输入示例。`location` 使用项目支持的城市名或 `经度,纬度`；经纬度顺序在说明中明示。`?` 表示可选。进入通用工具的 `profile` 是现有取数档位，不改变结果模型。

### 四个现有 HTTP 接口

| MCP 工具 | 参数 | 原路由与结果 |
|---|---|---|
| `weather_get` | `city` 或 `location`，`include?` | `GET /v1/weather`。原 JSON 全量返回。`include` 沿用逗号分隔语法，允许 `report`、`image` 或两者，默认均不请求。只选图片时后端沿用 `card` 取数档位。 |
| `weather_report` | `city` 或 `location` | `GET /v1/weather/report`。复用强制 `include=report` 的处理，返回完整原天气响应及 `report`，保留原正文格式和错误状态。 |
| `weather_card_png` | `city` 或 `location` | `GET /v1/weather/card.png`。成功交付原 PNG；失败保留原路由实际返回的错误正文。 |
| `weather_health` | 无 | `GET /healthz`。返回服务原有的 `ok/service/status` 或实际错误体。MCP 调用须鉴权；既有内网探针的访问方式不变。 |

这四项共用原请求参数解析、健康检查和响应逻辑。两个地点别名同时传入时沿用 HTTP 实现的优先级（`city` 优先），长度上限为 100 字符。调用者通常只需传一个。原接口的 `card.image_path` 是服务相对路径；公网 Agent 取图使用 `weather_card_png`，无需持有内网凭证。[HTTP 实现](../../../services/external_api.py)

### 十一个已有查询或绘图能力

这些入口已有业务函数，尚无同名 HTTP 路由。MCP 直接复用服务方法或模型；下面是拟公开的参数，不要求客户端构造内部 Python 对象。

| MCP 工具 | 参数 | 业务入口与结果 |
|---|---|---|
| `weather_data` | `location`，`source?=fusion`，`profile?=full`，`refresh_qweather?=false` | 融合服务或现有单源适配器，返回原 `WeatherData` 的 JSON。融合/和风支持 `full/card/hourly/daily/rain/indices`。彩云单源只收坐标、走原综合包与缓存，不接受非 `full` 档位或强刷；禁用时不给上游发请求。 |
| `location_lookup` | `location` | `get_geo_location`，返回现有单个 `GeoLocation` 或空结果。 |
| `location_search` | `location`，`limit?=4` | `get_geo_candidates`，返回原候选列表，可按省市区选择，再用候选坐标查询。允许 1–10 项。 |
| `storm_list` | `basin?=NP`，`year?` | `get_storm_list`，返回年度 `StormMeta` 列表，保留 ID、名称、年份与活跃状态。当前业务支持西北太平洋。 |
| `storm_active` | `basin?=NP` | `get_active_storms`，返回原活跃 `TropicalStorm` 列表，保留已取得的位置、轨迹、预报和风圈。 |
| `storm_detail` | `storm_id`，`basin?=NP`，`year?` | 用同年份、洋盆的列表匹配官方 ID 后调用 `get_storm_detail`，返回原 `TropicalStorm`。查历史台风时传年份。 |
| `tide_stations` | `lon`，`lat`，`limit?=5` | `get_tide_stations`，返回按距离排序的 `TideStation[]`，允许 1–10 个站。 |
| `tide_forecast` | `station`，`date?` | `station` 取自上一工具的 `TideStation`，必需 `id/name`，允许原模型可选字段。`get_tide` 返回原 `TideForecast`，含站点、日期、逐时潮位和高低潮。日期使用 `YYYY-MM-DD`，省略时沿用后端默认值。 |
| `weather_chart_png` | `location`，`kind` | `temp/rain/daily/minutely` 分别对应逐小时温度、逐小时降水、逐日温度、分钟降水。使用现有 `CHART_PROFILES` 和 `render_chart_bytes_async`，直接交付 PNG。 |
| `tide_chart_png` | `station`，`date?` | 使用与 `tide_forecast` 相同的取数参数，调用 `draw_tide_chart` 输出潮位曲线 PNG。 |
| `storm_track_png` | `storm_id`，`basin?=NP`，`year?`，`user_lon?`、`user_lat?` | 复用同一风暴详情与 `draw_typhoon_track_chart`，返回路径 PNG。可选参考点需成对传入。 |

**字段覆盖。** `weather_get.weather` 与 `weather_data` 已涵盖实况、逐小时、逐日、分钟降水、空气质量、官方预警、生活指数，以及源模型实际提供的昨日对比、监测站、来源和署名。保留项目已有的来源摘要、提醒字段或 Rich 卡内容，但 MCP 不再计算阈值或生成结论。按开启的功能、地点覆盖和上游数据量返回；空数组和 `null` 保留其原值。已有内部 `observed_warning_feeds` 字段被模型排除，MCP 不据此增设公开字段，也不把空预警数组翻译成“已确认无预警”。按需取数、选城市、换视图、刷新和取图分别落到对应工具；日期选择可在有日期的逐日记录上完成。[天气模型](../../../domain/models.py) · [双源融合](../../../services/fusion.py) · [和风适配器](../../../adapters/qweather.py) · [彩云适配器](../../../adapters/caiyun.py) · [趋势图](../../../services/chart_cache.py) · [专题图](../../../services/visualizer.py)

## 协议、鉴权与部署

- **协议。** 目标为 MCP `2026-07-28` 的 Streamable HTTP。以 `POST /mcp`、按请求的协议版本协商、`server/discover`、`tools/list`、`tools/call` 作为客户端验收路径。工具目录由 SDK 发布。本项目只需要 Tools；固定 Token 适用能自定义 Authorization 头的客户端。目标客户端若只支持旧握手或只支持 OAuth，应在接入清单中明确标注，不能据此宣称已兼容。实施时在项目 `.venv` 用 `uv` 锁定能通过上述互通用例的官方 Python SDK。[MCP 版本](https://modelcontextprotocol.io/specification/versioning) · [传输规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) · [工具规范](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)
- **部署选择（建议）。** 在现有进程内另启可关闭的 MCP 监听器，注入同一个 `WeatherFusionService`、`LLMService`、健康监控和渲染执行器。提取小型共享查询入口，使 HTTP 与 MCP 使用相同的结果、容量和截止时间，避免 MCP 绕过现有并发保护。SDK 负责自己的 HTTP 传输；现有简易 GET 服务器继续处理旧 API。启动与关闭接入现有生命周期，关闭时先停收请求，再释放共用服务。原天气 HTTP API 和 MCP 各有开关。反向代理终止 TLS，只将 `/mcp` 转发至本机或私网监听地址。公网不需要访问原 HTTP 端口。[应用工厂](../../../core/bot.py)
- **固定凭证。** 建议按 Agent 发 token，通过 Secret 文件给服务器注入 `凭证标识 → token 摘要`，客户端保存原 token，每次请求发送 `Authorization: Bearer <token>`。服务端按恒定时间比较摘要。支持新旧 token 短期并存及单独撤销；首版通过重新加载配置或受控重启生效，文档标明具体方式。缺少有效凭证时先返回 HTTP 401，业务调用计数为零。校验请求中出现的 `Origin`；代理向 SDK 保留协议版本和方法等请求头。日志只记录凭证标识、工具名、耗时及结果状态。内网 API Token 和天气供应商密钥由服务端独立保管。
- **拟配置。** `WEATHER_MCP_ENABLED` 默认关闭，`WEATHER_MCP_HOST` 默认回环地址，`WEATHER_MCP_PORT` 选用独立端口（示例 8081），`WEATHER_MCP_TOKENS_FILE` 指向非仓库 Secret。启用且凭证列表为空时拒绝启动 MCP 监听。遵循现有天气、台风、潮汐、趋势图、AI 和供应商开关；现有独立天气卡路由沿用自身行为。所有工具共享查询并发和超时预算；彩云继续使用既有的收费缓存策略，和风刷新不能绕开彩云缓存。

## 结果和失败如何交付

| 情况 | 调用方收到什么 |
|---|---|
| 原接口返回 JSON | 一个 MCP 文本内容块，内容为原 JSON 序列化；对象、数组、数值、布尔、`null` 和既有字段保持语义一致。无需另造输出模型、生成解释或重复返回一份 `structuredContent`。 |
| PNG 路由或绘图成功 | 一个 MCP `image` 内容块，`mimeType=image/png`，解码后与原图字节一致。`weather_get(include=image)` 仍返回原 JSON 中的 `image.base64`，不再重复附图。需直接显示图片的 Agent 可选专用图片工具。 |
| 原天气接口返回业务错误 | 工具结果 `isError=true`，内容保留原响应正文；原 HTTP 状态可放工具结果的命名空间 `_meta` 供客户端读取。例如 404 `city_not_found`、408 超时、429 容量已满、503 上游不可用。保留查询错误与公网 MCP 鉴权 401 的区别。 |
| 天气成功、可选日报不可用 | 保留 HTTP 原有的成功结果与 `report.available=false`、原 `report.error`，不自动换模型或重试整次查询。 |
| 底层专题函数返回空列表或 `None` | 数据工具返回原 `[]` 或 `null`。部分适配器对“无覆盖”和“上游暂不可用”返回同一空值，工具说明披露该行为。若绘图没有足够数据则返回工具错误 `chart_unavailable`，不返回空图片。 |
| MCP 新增入口的参数或执行失败 | 越界坐标、非法图种或日期、关闭的功能和查询超时均有简短可识别的工具错误；禁用或无效参数在发起上游调用前返回。未知工具、畸形 JSON-RPC 由 SDK 按协议返回。后端异常禁止将堆栈、原始 URL 或密钥透出。 |

大结果沿用现有数据边界。接入时用真实尺寸的全量 JSON、组合响应和 PNG 测客户端及代理大小限制；超限时报告失败并指明可单取数据或图片，不静默截断或把 `image.base64` 改成链接。图片的最终展示由调用端决定。

## 接入步骤与交付顺序

下列为实施阶段的工作项，待整体方案确认后执行。

1. **冻结现有契约。** 对四个 HTTP 路由记录同一组模拟输入、结果及状态，包含日报部分失败和 PNG；补一个只列工具与底层函数对应关系的清单。完成标志是原 HTTP 测试保持通过。
2. **打通公网身份与最短调用链。** 接入 SDK、独立监听、代理及 Token 校验，用 `weather_health` 跑通协议发现、列工具和调用。实现共享并发、超时及关闭机制。
3. **接四个原接口。** 复用原处理函数和渲染器，实现 JSON/PNG 内容交付；在相同数据下逐项比较原接口与 MCP，并验证组合调用不重复取数。
4. **补十一项只读能力。** 接地点、分档或分源天气、台风、潮汐和各类图表。复用原数据模型、功能开关与缓存。完成一个“找潮汐站 → 按站查潮汐 → 取曲线图”的端到端用例。
5. **提供接入说明并试连。** 运维人员配置域名与 TLS、私网监听地址和独立 Token；Agent 管理员配置 `streamable-http`、`https://<天气域名>/mcp` 和保存在其凭证系统中的 Bearer 请求头。选择工具时按 `tools/list` 的实际 schema 传参。用一个目标远程 Agent 验证查询、取图、失败和撤销，记录客户端与协议版本。

## 验收清单

- [ ] **覆盖完整。** 官方客户端可发现四个 HTTP 对应工具和十一个服务工具；逐一调用 15 项，未配置的功能有可识别结果。工具不执行订阅写入、消息发送或管理动作。
- [ ] **结果等价。** 同一固定输入的 JSON 深比较相等，PNG 在同一字体和渲染环境下解码后字节一致；日报的 HTML、模型署名、数据时间和部分失败状态与原服务相同。实况、预报、分钟降水、指数、AQI 和预警样例保留来源、单位、零值及缺失值。
- [ ] **查询语义。** 对同名城市、坐标、无匹配、天气源关闭、彩云缓存、已结束与活跃台风、无站点与指定日期潮汐分别做回归。降雨判定和出行建议不由 MCP 新增。测试六种图（四种天气趋势、潮汐、台风），覆盖无数据。
- [ ] **公网隔离。** 未授权调用发现或工具均返回 401；A 凭证撤销后 B 仍可用；无效 Origin 拒绝访问；工具参数、返回和日志里无 Token。普通天气查询不触发 AI；同一次组合请求仅调用一次天气服务。
- [ ] **容量与兼容。** 并发满、超时、服务关闭、结果过大均可识别。原内网 HTTP 和 Telegram 的现有测试继续通过。用项目 `.venv` 运行单元测试、Ruff 和 basedpyright；最终以一个实际远程 Agent 收到 JSON 与可解码 PNG 为接入完成条件。

## 审阅与待办

产品范围、对外部署与鉴权方式已确定。待审阅的是上述 15 个工具的契约及共用服务的部署提案。域名、代理软件、Secret 位置和首个试连客户端留到部署时填实；无须在设计阶段提交任何凭证。

## 实施记录

- [x] ✅ 接入官方 SDK、Token 和独立监听器。
- [x] ✅ 复用现有查询容量与服务，注册 15 个工具。
- [x] ✅ 配置 HTTPS 反代并更新使用说明。
- [x] ✅ 官方 SDK 经真实本机 HTTP 调用全部 15 项；经本机 HTTPS 反向代理（校验证书）协商 `2026-07-28` 并取得天气 JSON 和 PNG。已验证 Token 撤销、Origin、容量、大小限制和可选日报失败。全量 160 项测试通过，Ruff 通过，basedpyright 0 错误、0 警告。天气与模型使用替身。
- [ ] 部署环境验收：配置真实域名、证书和该环境的 Agent 凭证，由远程客户端试连。
