# 天气 MCP 接入与使用说明

本项目提供 17 个只读 MCP 工具，默认关闭。部署者先完成第 6 节，Agent 再使用实际 HTTPS 端点接入。示例域名 `weather.example.com` 需要替换。[设计与工具映射](plans/full-weather-mcp/plan.md)

## 1. 把天气服务加到 Agent

向运营方领取 **MCP 端点 URL** 和**分配给这个 Agent 的 Token**。在 Agent 平台的“添加远程 MCP 服务”里填写下表。各平台的配置文件格式不同，表中是字段含义。

| 配置项 | 填写值 |
|---|---|
| 名称 | `domoweather`（本地显示名称，可自定） |
| 传输 | Streamable HTTP |
| URL | `https://weather.example.com/mcp`，使用运营方给的完整路径 |
| 鉴权 | Bearer Token。如果平台有专用 Token 框，只填原始 Token；如果使用自定义请求头，填 `Authorization: Bearer <原始 Token>` |
| 协议 | 设计目标 `2026-07-28`。客户端须能连接该版本的远程服务，并在发现和工具调用时都发送鉴权头 |
| 超时 | 建议先设 60 秒，再与运营方的实际服务端预算核对。现有天气 HTTP API 默认总预算为 45 秒 |

保存配置并刷新工具列表。第一次调用选 `weather_health`，参数 `{}`。健康时返回的业务内容示例为 `{"ok":true,"service":"weather-api","status":"ok"}`。随后调用 `weather_get`，填 `{"city":"潮安"}`，确认取得 `location`、`updated_at` 和 `weather`。这两步分别验证接入和取数。若平台只允许 OAuth 登录、无法设置固定请求头，先确认宿主的兼容方式。[官方 Streamable HTTP 规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http)

## 2. 选对工具：实况、卡片和日报

| 想拿到的东西 | 调用 | 如何读取 |
|---|---|---|
| 天气实况及预报 | `weather_get`，`{"city":"潮安"}` | 从文本内容块解析原 JSON；读 `weather` 和 `updated_at`。普通查询不触发 AI。 |
| 一张可以直接显示的综合天气卡 | `weather_card_png`，`{"city":"潮安"}` | 取 `type=image`、`mimeType=image/png` 的内容块。宿主支持图片时可直接展示，也可解码后保存或发送。 |
| 项目生成的 AI 日报 | `weather_report`，`{"city":"潮安"}` | 原响应含天气和 `report`。先检查 `report.available`，成功再取 `report.text`。正文沿用项目的 Telegram HTML 格式。 |
| 基于同一份天气的图片和日报 | `weather_get`，`{"city":"潮安","include":"report,image"}` | 一次请求，分别取 `image.base64` 和 `report.text`。两者在 JSON 中单独返回。 |

`weather_get` 中 `include` 是逗号分隔的**字符串**，支持 `report`、`image` 或两者。只请求 `image` 时，原接口采用较精简的天气取数档位。`card.blocks` 是 Telegram Rich 排版数据；`card.image_path` 是原内网服务的相对路径。需要 PNG 时用上表中的图片入口即可。

## 3. Python 客户端：列工具、查天气、保存 PNG

下例使用官方 Python SDK `mcp==2.3.0`。适合自建 Agent，也可用于检查云平台连不上时问题出在哪一层。保存代码为 `weather_client.py`，在一个单独目录运行。先将 `WEATHER_MCP_URL` 设置为实际 HTTPS 端点，并通过平台 Secret 或终端的安全输入将 `WEATHER_MCP_TOKEN` 注入环境。示例以环境变量名读取凭证。[SDK 客户端](https://py.sdk.modelcontextprotocol.io/client/index.md) · [SDK 传输与鉴权头](https://py.sdk.modelcontextprotocol.io/client/transports/index.md)

```python
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ImageContent, TextContent


async def main():
    url = os.environ["WEATHER_MCP_URL"]
    if urlsplit(url).scheme != "https":
        raise SystemExit("请使用运营方提供的 HTTPS 地址")
    token = os.environ["WEATHER_MCP_TOKEN"]
    city = sys.argv[1] if len(sys.argv) > 1 else "潮安"
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx2.Timeout(60.0, connect=10.0),
    ) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport) as client:
            cursor = None
            names = set()
            while True:
                page = await client.list_tools(cursor=cursor)
                names.update(tool.name for tool in page.tools)
                cursor = page.next_cursor
                if cursor is None:
                    break
            print("工具：", ", ".join(sorted(names)))
            for name, args in (("weather_health", {}), ("weather_get", {"city": city}),
                               ("weather_card_png", {"city": city})):
                if name not in names:
                    raise RuntimeError(f"服务未公布工具 {name}")
                result = await client.call_tool(name, args)
                if result.is_error:
                    detail = " ".join(b.text for b in result.content if isinstance(b, TextContent))
                    raise RuntimeError(f"{name} 失败：{detail}")
                if name == "weather_card_png":
                    block = next(b for b in result.content if isinstance(b, ImageContent)
                                 and b.mime_type == "image/png")
                    png = base64.b64decode(block.data, validate=True)
                    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                        raise ValueError("图片内容与 PNG 格式不符")
                    # 使用独立输出目录；同名文件已存在时保留它。
                    with Path("weather-card.png").open("xb") as output:
                        output.write(png)
                    print("图片已保存：weather-card.png")
                else:
                    block = next(b for b in result.content if isinstance(b, TextContent))
                    data = json.loads(block.text)
                    if name == "weather_health":
                        print("健康状态：", data["status"])
                    else:
                        print(data["location"], data["updated_at"], data["weather"]["now_temp"], "°C")


if __name__ == "__main__":
    asyncio.run(main())
```

```sh
uv run --no-project --python 3.12 --with 'mcp==2.3.0' python weather_client.py '潮安'
```

SDK 负责协议发现、版本元数据、JSON-RPC 和 HTTP/SSE。写自有客户端时，按 `server/discover`、`tools/list`、`tools/call` 走通调用；工具列表按 `nextCursor` 翻页，以部署实例公布的 `inputSchema` 为准。下面是工具调用的**参数部分**，可填在客户端调试面板；它不是完整 HTTP 请求体。

```json
{"name":"weather_get","arguments":{"city":"潮安","include":"report,image"}}
```

## 4. 全部 17 个工具与输入示例

下面的地点、站点、风暴和日期只用于展示输入形状。查询实时潮汐和风暴时，用上一步返回的站点或 ID；如果年份、站点或上游预报窗口不匹配，可能得到空结果。

| 工具 | 输入示例 | 返回或限制 |
|---|---|---|
| `weather_health` | `{}` | 原 `/healthz` 状态，MCP 调用需凭证。 |
| `weather_get` | `{"city":"深圳","include":"report,image"}` | 原组合 JSON（含 `insights` 出行窗口与建议）；`city` 也可写作 `location`，一般只传一个。 |
| `weather_report` | `{"location":"深圳"}` | 完整天气响应及 `report` 状态、正文或错误。 |
| `weather_card_png` | `{"city":"深圳"}` | 综合天气卡 PNG（含微仪表与 12h 温度微缩折线）。 |
| `weather_compare` | `{"cities":"北京,上海,深圳"}` | 并行对比 2–4 个城市，返回最暖/最凉摘要、温差、Rich Blocks 与各城完整数据。 |
| `weather_compare_png` | `{"cities":"北京,上海,深圳"}` | 同温标暗色毛玻璃多城对比长图 PNG。 |
| `weather_data` | `{"location":"113.57,22.27","source":"fusion","profile":"hourly"}` | 原 `WeatherData`。`source` 可取 `fusion`（默认）、`qweather`、`caiyun`。融合/和风支持 `full`（默认）、`card`、`hourly`、`daily`、`rain`、`indices`、`alert`。`refresh_qweather` 默认 `false`；彩云单源使用坐标、`full` 和原缓存。 |
| `location_lookup` | `{"location":"珠海"}` | 一个地点或 `null`。坐标文本顺序为 `经度,纬度`。 |
| `location_search` | `{"location":"朝阳","limit":4}` | 同名候选地点，默认 4、范围 1–10。按省市区选定后，用候选坐标继续查询。 |
| `storm_list` | `{"basin":"NP","year":"2026"}` | 年度台风目录。当前洋盆 `NP` 为西北太平洋；年份为字符串。 |
| `storm_active` | `{"basin":"NP"}` | 当前活跃台风详情列表。 |
| `storm_detail` | `{"storm_id":"<上一步的 id>","year":"2026"}` | 台风实况、历史轨迹和预报；历史查询沿用目录条目的年份和洋盆。 |
| `storm_track_png` | `{"storm_id":"<上一步的 id>","year":"2026","user_lon":113.57,"user_lat":22.27}` | 台风路径图 PNG。参考点可省略；传入时经纬度需成对。 |
| `tide_stations` | `{"lon":120.38,"lat":36.07,"limit":5}` | 附近潮汐站，默认 5、范围 1–10，按距离排序。 |
| `tide_forecast` | `{"station":{"id":"<站点 id>","name":"<站名>"}}` | 直接传 `tide_stations` 返回的一项。可加 `date`，格式 `YYYY-MM-DD`。返回逐时潮位、高低潮与站点，缺数据时可为 `null`。 |
| `tide_chart_png` | `{"station":{"id":"<站点 id>","name":"<站名>"}}` | 同一站点及可选日期的潮汐曲线 PNG。 |
| `weather_chart_png` | `{"location":"杭州","kind":"rain"}` | `temp` 逐小时温度、`rain` 逐小时降水、`daily` 逐日温度、`minutely` 分钟降水。 |

实况、日预报、分钟降水、生活指数、空气质量和官方预警都在相应的天气返回中。使用原值、单位、数据时间和来源，保留 `0`、`null` 与空数组的区别。当前部分适配器会把上游不可用和无覆盖都表示为空值；遇到 `alerts: []`，只说明此次结果没有返回预警条目。

## 5. 接收结果与处理错误

1. **先看传输是否成功。** HTTP 401 时检查端点与 Token；HTTP 403 时检查客户端的 `Origin` 及代理配置。HTTP 200 只表明收到了协议响应。
2. **再看工具是否成功。** 原始 MCP 使用 `result.isError`，上面的 Python SDK 使用 `result.is_error`。工具错误读取 `content` 中的原错误正文；JSON-RPC 顶层 `error` 则按协议错误处理。
3. **最后读取业务状态。** `weather_get` 或 `weather_report` 可以成功返回天气，同时 `report.available=false`。保留已取得的天气和图片，再按 `report.error` 提示日报不可用。组合 JSON 中的图片用 `base64.b64decode(payload["image"]["base64"], validate=True)` 解码，独立图片工具则读 `ImageContent.data`。

| 现象 | 处理 |
|---|---|
| `/mcp` 返回 404、405 或 HTML | 确认 MCP 版本已部署，代理路径保留 `/mcp`，客户端使用 Streamable HTTP。浏览器直接打开产生的 GET 不能验证工具调用。 |
| HTTP 401；内网 API 的 Token 可以查天气 | 使用运营方分配的 **MCP Token**。检查 Bearer 前缀只写一次，代理转发 `Authorization`，轮换后 Agent 已加载新值。 |
| 握手失败或列表为空 | 核对服务端与客户端支持的协议版本。旧版 `initialize` 流程或 OAuth 专用宿主需要单独验证。通过 SDK 枚举所有页，再对照工具名。 |
| `city_not_found` 或同名城市 | 用 `location_search` 选候选坐标再查；保持原业务错误码。 |
| `report_unavailable`、`report_timeout`、`report_incomplete` | 分别对应模型不可用、超时和未完整生成。已有天气仍可使用，避免自动重新生成整份组合响应。 |
| `chart_unavailable`、`null`、专题列表为空 | 检查地点、日期、洋盆、数据覆盖和功能开关。可先取专题数据，再请求绘图。 |
| 429、超时、503 | 降低并发并按需有限重试。检查应用预算、代理读取超时与客户端超时；日志区分 MCP 传输错误和工具返回的后端错误。 |
| 数据可读但图片无法展示、响应过大 | 核对宿主是否支持 MCP 图片块和附件发送。优先试独立 PNG 工具；按部署实际图片大小检查代理、客户端及 SSE 单事件上限。不要把 Base64 正文贴进聊天。 |

## 6. 给部署者：端点、凭证与验收

将域名 DNS 指向反向代理，确保它能取得该域名的 TLS 证书。同机代理的 `.env` 示例：

```dotenv
WEATHER_MCP_ENABLED=true
WEATHER_MCP_HOST=127.0.0.1
WEATHER_MCP_PORT=8081
WEATHER_MCP_PUBLIC_ORIGIN=https://weather.example.com
WEATHER_MCP_TOKENS_FILE=secrets/weather-mcp.json
```

单次工具返回的内容默认最多 8 MiB（`WEATHER_MCP_MAX_CONTENT_BYTES`，图片按 Base64 字节计）。超过时返回 `result_too_large`，可单取卡片、日报或改用较小的 `profile`。

Origin 必须与对外 HTTPS 的协议、域名和非默认端口匹配，省略结尾斜杠及路径。MCP 与内网 HTTP API 可独立启用。保留项目原有 Bot 与天气服务配置。从项目根目录初始化第一个 Token，客户端原值单独写入权限受限的文件，将其转入 Agent 的凭证库后从部署目录移走：

```sh
mkdir -p secrets
(umask 077; uv run --no-sync python - <<'PY'
import hashlib, json, secrets
from pathlib import Path
folder = Path("secrets")
server_file = folder / "weather-mcp.json"
client_file = folder / "weather-agent.token"
if server_file.exists() or client_file.exists():
    raise SystemExit("文件已存在；请按轮换流程添加凭证")
token = secrets.token_urlsafe(32)
with client_file.open("x") as f:
    f.write(token)
with server_file.open("x") as f:
    json.dump({"weather-agent": hashlib.sha256(token.encode()).hexdigest()}, f)
PY
)
```

Token 文件为 JSON 对象，键为凭证名称，值为 64 位小写 SHA-256 摘要，计算时不含换行。**重启 Bot 进程**加载文件。原生启动入口是 `uv run --frozen python main.py`。轮换时新旧摘要以不同键并存，迁移客户端后删除旧键并再次重启。使用现有 Compose 部署时可叠加 `compose.mcp.yml`，仅发布到宿主机回环地址，复用已有的只读 `./secrets` 挂载。

同机 Caddy 站点示例如下。将域名替换为自己的，配置 DNS、证书签发与公网 HTTPS 访问，并让代理保留原始 Host。

```caddyfile
weather.example.com {
    handle /mcp {
        reverse_proxy 127.0.0.1:8081
    }
    handle {
        respond 404
    }
}
```

- **发布端点。** 提供有效 TLS 证书，反向代理仅将目标域名的 `/mcp` 路由到 MCP 监听器。保留 `Authorization`、`Origin`、`MCP-Protocol-Version`、`Mcp-Method`、`Mcp-Name`、`Content-Type` 与 `Accept`，并允许流式响应通过。内网天气 HTTP 服务单独配置。
- **发放和轮换。** 每个 Agent 单独领一个 Token；原值交给客户端凭证库。轮换时先启用新凭证，让该 Agent 用新值成功调用 `weather_health`，再撤销旧凭证，检查旧值返回 401、其他 Agent 仍能查询。日志可记录凭证标识和工具名，不记录认证头、Token 或整段图片内容。天气源密钥、Telegram Bot Token 和内网 API Token 都留在服务端。
- **验收一次完整链路。** 从远程客户端验证无 Token 返回 401、合法 Token 可发现工具、实况查询有更新时间、PNG 可以解码、`include=report,image` 能分别读取图片和日报状态。启用的台风和潮汐工具应能走完“发现 → 详情 → 图片”。仅健康检查为绿，不能证明天气供应商或 AI 已可用。

## 7. 现在就能用的 HTTP API

在已经启用原内网 API 的部署上，从能访问该服务的主机运行。下例默认服务与命令同机，`WEATHER_API_TOKEN` 由环境提供。请求会同时取天气卡和日报，因此只输出地点、时间与日报状态，避免把图片数据写进终端。

```sh
curl --fail-with-body --silent --show-error --get \
  --header "Authorization: Bearer ${WEATHER_API_TOKEN:?请配置内网天气 API Token}" \
  --data-urlencode 'city=潮安' --data-urlencode 'include=report,image' \
  'http://127.0.0.1:8080/v1/weather' | jq '{location, updated_at, report_available: .report.available}'
```

只要 PNG 时使用 `GET /v1/weather/card.png?city=…`，只要日报时使用 `GET /v1/weather/report?city=…`，多城对比使用 `GET /v1/weather/compare?cities=北京,上海` 与 `GET /v1/weather/compare.png?cities=北京,上海`。这五个业务路由和 `GET /healthz` 已在项目中实现。具体启用方式、返回字段和 HTTP 错误说明见[现有内网 API 指南](external-weather-api-guide.md)。
