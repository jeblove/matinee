# Matinee

[![CI](https://github.com/jeblove/matinee/actions/workflows/ci.yml/badge.svg)](https://github.com/jeblove/matinee/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/jeblove/matinee)](https://github.com/jeblove/matinee/releases)
[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![Docker](https://img.shields.io/badge/docker-ghcr.io%2Fjeblove%2Fmatinee-0db7ed)](https://github.com/jeblove/matinee/pkgs/container/matinee)

定时查询影院官网/票务平台排片，盯住你设置的目标 **影院 + 电影 + 时间范围**（版本/语言/影厅可选），
一旦「放票」（出现可购场次）就触发通知。通知只留接口，渠道自己接。

- **插件式接入影院**：核心只管配置、轮询、匹配、去重、通知；每家影院是一个 provider 插件，
  实现一个 `fetch_showtimes()` 即可接入，不用改核心代码。
- **目前内置**：金逸影城官网直连（`jycinema`）；万达影城官网直连（`wanda`，签名接口）；猫眼电影（`maoyan`）与淘票票（`taopiaopiao`，mtop 签名接口、明文票价），各一个插件覆盖平台上几乎所有影院，官网不维护的影院走这两个。猫眼与淘票票是国内仅有的两个独立第三方票务数据源（美团=猫眼、抖音/大麦=淘票票同源），放票先后不定，建议双开。其他影院后续按模板加插件。
- **多线并行（多重保险）**：一个 watch 可同时配官网 + 猫眼 + 淘票票等多个数据源并行盯，
  任一源先放票就通知；同一场次两源都报只通知一次（跨源去重），
  单源挂了另一源照常工作。
- **零第三方依赖**：Python ≥ 3.10 标准库即可运行，方便部署到自己的服务器。

## 两种部署方式

| | ① 个人版 | ② 网页订阅版（多用户） |
|---|---|---|
| 适用 | 单用户部署，改配置文件盯盘 | 用户在网页上自助订阅，邮件通知各自邮箱 |
| 配置 | `config.json` | `web.json`（邀请码、SMTP、对外地址） |
| 启动 | `python3 -m cinema_watcher -c config.json run` | `python3 -m cinema_watcher web --config web.json` |
| 通知 | console/webhook/command/email 等渠道 | 邮件（订阅时填的邮箱，验证后激活；一次性或增量通知） |
| 数据 | `data/state.json` 去重状态 | `data/web.db`（sqlite 订阅库） |

两版共用同一套 provider 插件、匹配、双线合并与座位区域逻辑，
可同时跑、互不影响。个人版命令与行为不变。

示例配置盯两家：《复仇者联盟5》2026-12-21 全天开场，版本/语言不限——
金逸影城（示例激光IMAX店）走**双线**（官网 `jycinema`/1001 +
猫眼 `maoyan`/20001 并行），示例影城（IMAX激光店，官网已停维护）
走猫眼单线（`maoyan`/20002）。

## 快速开始

```bash
cd matinee
cp config.example.json config.json   # 复制示例配置，改成你的目标与通知渠道
python3 -m cinema_watcher -c config.json validate      # 校验配置
python3 -m cinema_watcher -c config.json check         # 只查一轮
python3 -m cinema_watcher -c config.json run           # 常驻盯盘
```

其他命令：

```bash
python3 -m cinema_watcher providers                    # 已接入的影院插件
python3 -m cinema_watcher -c config.json test-notify   # 给所有通知渠道发测试通知
python3 -m cinema_watcher -c config.json probe jycinema 1001 --days 3
python3 -m cinema_watcher search maoyan 示例影城 --city-id 20   # 按名找猫眼影院 id（广州 city-id=20）
python3 -m cinema_watcher search taopiaopiao 示例影城 --city-id 440100  # 按名找淘票票影院 id（--city-id 填国标行政区划码，广州=440100）
python3 -m cinema_watcher search wanda 示例IMAXGT --city-id 358          # 按名找万达 storeId（--city-id 填万达 locationId，东莞=358，与猫眼 cityId 不同）
# probe：直连拉某影院未来 N 天全部场次，调试/验证新影院插件用
python3 -m cinema_watcher -c config.json check --dry-run   # 查一轮但不发通知
python3 -m unittest discover -s tests                  # 跑测试
```

去重状态存在 `data/state.json`（路径可配）：同一场次只通知一次
（跨数据源也只一次，先被官网触发的场次之后猫眼同步到不会重复通知）；
场次先以「未开售/售罄」出现、之后变可购时也会触发。删掉状态文件会重新通知已放票场次。
`check --dry-run` 只查不通知、也不写状态，不会把通知「消费」掉。

## 配置（config.json）

| 字段 | 说明 |
|---|---|
| `timezone` | 时区，默认 `Asia/Shanghai`；时间范围按此时区解释 |
| `poll_interval_seconds` | 全局轮询间隔，默认 300 秒。**别调太小**，见注意事项 |
| `jitter_seconds` | 每轮随机抖动上限，默认 30 秒，避免整点齐发 |
| `state_file` | 去重状态文件，默认 `data/state.json` |
| `http_timeout_seconds` | 单请求超时，默认 20 |
| `plugin_dirs` | 外部影院插件目录列表，见「接入新影院」 |
| `notifiers` | 通知渠道列表，见「通知接口」 |
| `watches[]` | 盯盘目标列表，可多个并行盯 |

每个 watch：

| 字段 | 说明 |
|---|---|
| `id` | 唯一标识（去重状态按它存） |
| `sources[]` | **数据源列表（双线核心）**，每项 `{provider, label, cinema:{id,name}, provider_options}`。配多个即并行盯同一影院的官网+猫眼等线路；`label` 是通知里显示的来源名，如 `金逸官网`/`猫眼`，可省略 |
| `provider` + `cinema` | 旧单源写法，继续兼容（等价于只有一个元素的 `sources`）。`cinema.id` 是影院在该平台的代号：金逸示例激光IMAX店官网 id 为 `1001`、猫眼 id 为 `20001`；示例影城猫眼 id 为 `20002` |
| `cinema_name` | 通知标题用的影院显示名（可选，多源时建议填；不填取第一个数据源的影院名） |
| `trigger_policy` | `any`（默认）：任一数据源发现可购场次即通知，抢最早；`all`：所有数据源都确认同一场次才通知，防单源误报但会延迟（某源一直挂则永远不触发，慎用） |
| `seat_alert` | 低余票提醒（可选，默认关）：`{"enabled": true, "min_available": 50, "min_ratio": 0.2}`。已命中的可购场次余票跌破任一阈值（绝对数或占比）时额外通知一次，每场只提醒一次（回升再跌破不重复）。只有能拿到余票的源有效（金逸官网有、猫眼没有）；示例配置给金逸双线 watch 打开了，示例影城猫眼单线不开 |
| `seat_zone` | 目标座位区域（可选，默认不配）：通知时携带该区域的座位信息。快捷预设直接填 `"中间区"`（别名 `center`；另有 `后排中间区`/`back-center`、`前排区`/`front`、`后排区`/`back`，按每个影厅座位图实际布局比例动态计算，如 12 排厅的中间区≈排深 50%–75% 的排 × 中央约 1/3 座号）；也可写对角坐标 `"G14:I23"`（接受 `G14-I23`、`G14到I23`，排与座号自动取 min/max 归一化，如 `"G15:I9"` = G–I 排 9–15 号），或对象 `{"from":"G14","to":"I23"}` / `{"rows":["G","I"],"seats":[14,23]}` / `{"preset":"中间区"}`。**语义：区域只是携带信息、不是过滤/触发条件**——区域售完、座位图查不到都照常通知并注明，方便退而求其次。只对已决定通知的场次查座位图，未配时零额外请求。示例配置金逸双线 watch 用 `"中间区"`，示例影城 watch 演示坐标写法（猫眼无座位图，通知会注明无座位图信息） |
| `movie.title` / `aliases` | 片名与别名，默认包含匹配（官网片名带副标题也能命中）；`match_mode` 可选 `contains`/`exact`/`regex`，`exclude_keywords` 排除 |
| `time_range.start/end` | **按电影开场时间匹配**：开场时刻落在范围内才命中（含恰在边界）。跨午夜场次按实际开场时刻算，如盯 12-21 全天时 12-22 00:30 开场的凌晨场不命中、12-21 00:30 开场命中。ISO 格式，如 `2026-12-21T00:00:00` ~ `2026-12-21T23:59:59` |
| `filters.version_keywords` | **版本（可选）**，如 `["IMAX"]`、`["激光IMAX"]`、`["2D"]`、`["杜比"]`；留空数组 = 不限 |
| `filters.language_keywords` | **语言（可选）**，如 `["英语"]`、`["原版"]`、`["国语"]`、`["粤语"]`；留空 = 不限。注意各源语言标注不同：金逸「原版/中文/英语/粤语」、万达「英文」、猫眼「英语」。匹配层做了同义词归一化（英文↔英语、国语↔普通话、粤语↔广东话等），填任一写法都能命中；但「中文」与「国语」是两种标注不合并，想都算可写 `["中文","国语"]` |
| `filters.hall_keywords` | 影厅关键词（可选），如 `["8号"]` |
| `filters.exclude_version_keywords` / `exclude_language_keywords` | 排除版本/语言（可选），如不要国语版 |
| `filters.min_price` / `max_price` | 价格范围（可选） |
| `trigger_statuses` | 哪些状态触发通知，默认 `["on_sale"]`；可选 `sold_out`/`not_on_sale`/`unknown` |
| `poll_interval_seconds` | 该 watch 单独的轮询间隔（可选，覆盖全局） |
| `notify_on_first_run` | 首次运行就已放票时是否通知，默认 `true` |
| `provider_options` | 插件专属选项（多源时写在每个 source 里）。金逸可选：`film_id_alt`（官网影片 id，如《复仇者联盟5》为 `6001`，填了只查该片；**默认留空查当天全部影片，未上映片也能盯，建议留空**）、`channel_code`/`channel_id`、`base_url`、`max_days`（逐日查询上限，默认 62 天）。猫眼按名配置时填 `city_id`（广州=20）；淘票票按名配置时填 `city_code`（国标行政区划码，广州=440100），可选 `latitude`/`longitude`（城市中心坐标）；万达按名配置时填 `location_id`（万达城市 id，东莞=358，与猫眼 cityId 不同），可选 `base_url` 切换接口域名 |

## 双线并行配置示例

同一影院官网 + 猫眼同时盯（示例配置里的金逸示例店店就是这样）：

```json
{
  "id": "example-watch-a",
  "cinema_name": "金逸影城（示例激光IMAX店）",
  "trigger_policy": "any",
  "sources": [
    {"provider": "jycinema", "label": "金逸官网",
     "cinema": {"id": "1001", "name": "金逸影城（示例激光IMAX店）"}},
    {"provider": "maoyan", "label": "猫眼",
     "cinema": {"id": "20001", "name": "金逸影城（示例激光IMAX店）"}}
  ],
  "movie": {"title": "复仇者联盟5"},
  "time_range": {"start": "2026-12-21T00:00:00", "end": "2026-12-21T23:59:59"}
}
```

行为约定：

- **并行抓取**：各数据源同时请求，日志逐源打印场次/命中/失败情况。
- **跨源去重**：按「片名 + 开场时间 + 厅号 + 版本大类」识别同一场次
  （影厅写法差异如「8号激光IMAX厅」vs「8号IMAX激光厅」能对齐；
  语言标注「中文」vs「国语」不影响合并）。同一轮两源都报只通知一次，
  通知里标明来源并按源列购票链接，价格等信息取更全的一源（如官网价）。
  先被一源触发、另一源之后才同步到的场次不重复通知。
- **单源故障**：某源请求失败只记日志，其余源照常命中与通知；
  全部源失败才算本轮失败并指数退避重试。
- **trigger_policy**：默认 `any` 抢最早；`all` 需所有源都确认同一场次
  （可跨轮次凑齐）才通知，适合怕误报的场景，但会延迟，某源长期故障时不会触发。
- 价格过滤（`min_price`/`max_price`）只对能拿到价格的源生效
  （猫眼票价混淆拿不到，视为不限价）。
- **余票监控**：金逸官网接口自带余票/总座（`availableseats`/`seatsNumber`），
  通知正文会显示「余票 X/Y」，webhook/command JSON 带
  `seats_available`/`seats_total`。猫眼排片接口没有余票数字，
  猫眼线不提供余票；双线合并时优先用官网的余票数据。配合
  `seat_alert` 可在余票跌破阈值时再收到一次「余票不多」提醒
  （与放票通知同轮重叠时不重复发）。
- **目标座位区域（`seat_zone`，可选）**：配了之后，每场通知多一行
  区域座位信息，如「目标区域 中间区（G–I排 14–23号）：可用 4/30，
  最靠中间可用 H14、H23…」；预设会写清按该厅布局解析出的实际
  排/座号范围。区域售完时写「已售完」并给出区域外最靠中间的
  可用座供退而求其次；座位图查询失败/数据源不支持时注明原因。
  **区域只是携带信息，绝不作为匹配/过滤/触发条件**：哪怕触发时
  目标区域已全部售完，也照常通知。只对已决定通知的场次
  （放票 + 低余票提醒）查座位图，不会每轮逐场请求；未配
  `seat_zone` 时行为与之前完全一致。座位图是 provider 的可选
  能力（`fetch_seat_map`）：目前金逸官网支持（免登录
  `seatInformationMapService/findSeatMap`，座号为 seatCode
  最后一段、即官网座位图显示的座号），猫眼不支持；双线合并时
  优先用带座位图的那条源。webhook/command JSON 的每场带
  `seat_zone_info` 文本与 `seat_zone_summary` 结构化摘要。

## 通知接口

`notifiers` 是列表，可同时配多个；单个渠道失败不影响其他渠道，
全部失败时本轮不记为已通知，下一轮重试。

**console**（打印到日志）：

```json
{"type": "console"}
```

**webhook**（POST JSON，含 `title`/`text`/`watch`/`showtimes` 字段；`watch.sources` 与每场 `showtimes[].sources` 带数据源信息）：

```json
{"type": "webhook", "url": "https://your-server.example.com/hook",
 "headers": {"Authorization": "Bearer xxx"}, "timeout_seconds": 15}
```

**command**（执行外部命令，事件 JSON 从 stdin 传入，
标题/正文也在环境变量 `CINEMA_NOTIFY_TITLE` / `CINEMA_NOTIFY_TEXT`）：

```json
{"type": "command", "command": ["python3", "notify.py"]}
```

接 Bark / Server酱 这类推送：它们通常是「GET/POST 一个带 title+body 的 URL」，
最省事的是用 `command` 写个几行的小脚本转发，例如 Bark：

```python
# notify.py：读 stdin 的事件 JSON，转发到 Bark
import json, sys, urllib.parse, urllib.request
event = json.load(sys.stdin)
url = "https://api.day.app/<你的key>/" + urllib.parse.quote(event["title"]) \
      + "/" + urllib.parse.quote(event["text"])
urllib.request.urlopen(url, timeout=10)
```

Server酱同理：POST `https://sctapi.ftqq.com/<SendKey>.send`，
表单字段 `title=event["title"]`、`desp=event["text"]`。
企业微信/Telegram bot 等也可以用同样方式转发，或直接用 webhook 打到自己的中转服务。

**email**（SMTP 邮件，标题为通知标题，正文为通知正文）：

```json
{"type": "email", "smtp_host": "smtp.example.com", "smtp_port": 465,
 "username": "you@example.com", "password_env": "CINEMA_SMTP_PASSWORD",
 "to": ["you@example.com"], "use_ssl": true}
```

密码不要写进配置文件：`password_env` 指明环境变量名，部署时在
systemd 的 EnvironmentFile 或 docker 环境变量里设置。常用邮箱：
QQ 邮箱 `smtp.qq.com:465`（use_ssl=true，密码用授权码）；
Gmail `smtp.gmail.com:465`（use_ssl=true，密码用应用专用密码）；
Outlook `smtp.office365.com:587`（use_ssl=false、starttls=true）。
配好后先跑 `test-notify` 发一封测试邮件确认能收到。

**Resend API 发信**（部署机连不上境外 SMTP 时用，HTTPS 发信）：
加 `"mail_provider": "resend"`，发件人填 `from`（自有域名，需先在
Resend 验证域名 SPF/DKIM），Key 只走环境变量
（`resend_api_key_env` 指明变量名，默认 `RESEND_API_KEY`）：

```json
{"type": "email", "mail_provider": "resend",
 "from": "Matinee <noreply@matinee.example.com>",
 "to": ["you@example.com"]}
```

同时配了 `smtp_host` 等 SMTP 字段时，`mail_fallback_smtp`
（默认 `true`）会在 Resend 失败时自动回退 SMTP 再发一次。

想在代码里接新渠道：实现 `send(event)` 方法的类即可，
接口定义在 `cinema_watcher/notifiers.py` 的 `Notifier`。

## 接入新影院（插件）

两种方式，都不用改核心代码：

1. **内置插件**：把文件放进 `cinema_watcher/providers/`，启动时自动发现注册。
2. **外部插件**：把 `.py` 文件放进任意目录，config 里写 `"plugin_dirs": ["plugins"]`。
   适合部署后自己加影院，升级项目不被覆盖。

插件只需一个 `CinemaProvider` 子类（模板见 `cinema_watcher/providers/example.py`，
金逸实现见 `providers/jycinema.py` 可作参考）：

```python
from cinema_watcher.providers.base import CinemaProvider
from cinema_watcher.models import Showtime, ShowtimeStatus

class MyCinemaProvider(CinemaProvider):
    name = "my_cinema"            # 配置里 provider 字段用的标识
    display_name = "某某影城"

    def fetch_showtimes(self, watch):
        # 请求该影院官网排片接口，把结果映射成 Showtime 列表返回。
        # - 时间范围可略宽，核心会再按时间/片名/版本/语言精确过滤
        # - version 填 IMAX/2D/3D 等版本，language 填英语/国语等语言
        # - status 按可购/售罄/未开售映射；未放票返回空列表，不要抛异常
        # - 网络/接口错误抛 ProviderError，主循环会指数退避重试
        # self.http 是现成的零依赖 HTTP 客户端（get_json/post_json）
        return []
```

写好后先验证再上线：

```bash
python3 -m cinema_watcher providers                              # 确认被发现
python3 -m cinema_watcher -c config.json probe my_cinema <影院代号> --days 3
```

注意 raw 字段的小坑：匹配层在版本/语言字段为空时会回退到 raw 原始文本里找关键词，
所以别把含版本字样的无关文本塞进 raw（例如影院名「…激光IMAX店」会让 IMAX 过滤误命中全部场次）。

## 网页订阅版（多用户）

像 whenreset 那类「填邮箱订阅一次、事件发生发邮件」的玩法，面向
邀请制（邀请码准入），不是公开服务。用户在网页上填邀请码、邮箱，
选影院（猫眼按城市+关键词搜索点选，覆盖全国，选中后自动补一条淘票票线双线并行；管理员也可在
`preset_cinemas` 预置影院，如金逸示例店官网+猫眼双线）、电影名、
日期、开场时间范围（可选，按开场时间匹配）、版本/语言关键词
（可选，如 IMAX/原版）、座位区域（可选：不限/中间区/后排中间区/
前排区/后排区/自定义坐标如 `G14:I23`，语义同个人版：只在通知里
携带区域座位信息，不作过滤）。

电影名是「填写+下拉选择」：输入至少 2 个字（需先填邀请码）后
自动搜索猫眼，只列**正在热映/预售/即将上映**的真实电影（已下映
旧片被过滤），候选带上映日期、状态和该片实际提供的版本，点选
填入准确片名；提交时服务端再校验片名必须是这类真实电影，填
不存在的/已下映的会被拒绝（搜索接口本身故障时放行，不阻断订阅）。
版本/语言关键词也是填写+下拉，但可选值只来自真实数据，不放
通用预设凑数：未选定电影前两个输入框禁用，选定后启用；电影+
影院齐备后（日期可不选）查询该影院该片的猫眼真实排片——目标日
已有排片时下拉只保留该日真实存在的版本（场次 tp 并入影厅名中的
IMAX/激光/杜比等关键词）与语言（lang），目标日尚未放票或未选
日期时聚合该影院该片其他已放票日期的真实值，该影院暂无该片
任何排片时版本只给电影本身的版本（如 `IMAX 2D`）、语言只给
原版/国语。已填但不在真实集合里的会被清空并提示。
下拉只是提供选项，仍可自由填写。日期也作限制：最早可选
max(今天, min(上映日, 该影院该片最早排片日))——上映日前不可选，
除非该影院已有提前点映排片；前端日期框 min/max 与服务端校验
一致（查询故障时放行）。

订阅方式二选一：**指定日期**（上面的日期范围）或**上映首日**
（不用选日期，电影未定档也可以订——下拉包含待定档条目；服务端
按猫眼电影 id 低频跟踪定档，上映日进入可订窗口后自动落到上映
首日单日监测开票，改期/撤档同步修正；可勾选「含提前点映」，
目标范围提前到上映日前 13 天起，点映场开票也通知；定档/改档/
撤档时会另发告知邮件，不必等开票才知道档期变化）。
通知方式二选一：**一次性**（默认，首批匹配场次通知后结束）或
**增量通知**（影院分批放票时，之后新增的匹配场次继续通知、
已通知场次不重复，直到目标日期过完或取消）。
通知邮件与查询页带「一键再订」链接，预填影院/电影/方式/版本
等条件，填邀请码和邮箱（指定日期再选日期）即可提交；订阅成功
后表单会把邀请码/邮箱/影院等选择记在本机浏览器，下次自动填入
（不上传服务端，页面上可清除）。

订阅生命周期：

1. 提交后发**验证邮件**，点链接确认（double opt-in）才激活监测；
   未验证订阅默认 48 小时后自动删除。验证邮件里带取消链接。
   同一邀请码+邮箱验证过一次后，180 天内再订免验证直接生效
   （每次使用刷新有效期，`verified_pair_ttl_days` 可改、0=关闭；
   生效后仍发带取消链接的确认邮件，邀请码失效时不免验证）。
2. 后台**合并盯盘**：相同数据源（同一影院同一条线）的活跃订阅
   共用一次查询，各订阅按自己的电影/时间/版本过滤；100 人订
   同一场也只查一次数据源。轮询间隔默认 300 秒可配。
3. 匹配到可购场次，发通知邮件（场次列表、购票链接、座位
   区域信息）到订阅邮箱：一次性订阅随即完成自动结束，增量
   订阅记录已通知场次后继续监测新增场次；邮件发送失败则保持
   盯盘、下一轮重试。过了目标日期自动过期。

防滥用（邀请制够用）：邀请码必填（可多个）、邮箱验证才激活、
按 IP/邮箱限流提交频率、每邮箱未结束订阅上限（默认 5）、
提交/查询订阅需答算术验证码（可关）、验证/取消 token 随机
不可猜且数据库只存哈希。没有账号密码体系。订阅激活后会
立刻查一次，已开售的场次马上通知，不用等下一轮轮询；
数据源（含猫眼搜索/排片接口）连续失败达阈值会给
`admin_email` 发告警，恢复后再发恢复通知。

**查询我的订阅**：订阅页下方填邀请码+邮箱申请查询链接，系统发
邮件到该邮箱（无论该邮箱是否有订阅都发同一封、页面同一提示，
不泄露邮箱是否存在订阅），点开链接（30 分钟有效、可多次打开，
再次申请后旧链接失效，token 只存哈希）即可查看该邮箱全部订阅
及状态（待验证/监测中/已通知/已取消/已过期），监测中/待验证
的订阅可直接在查询页取消（校验归属，不能取消他人订阅）。
申请查询链接同样按 IP/邮箱限流，防刷邮件。

### 启动

```bash
cp web.example.json web.json     # 改邀请码；上线再填 base_url 与 SMTP
python3 -m cinema_watcher web-validate --config web.json   # 校验配置
python3 -m cinema_watcher web --config web.json            # 启动（网页+盯盘同进程）
# 浏览器打开 http://127.0.0.1:8765
```

管理命令：

```bash
python3 -m cinema_watcher web-subs --config web.json [--status active]  # 列订阅
python3 -m cinema_watcher web-cancel <订阅id> --config web.json        # 手动取消
python3 -m cinema_watcher web-check-once --config web.json             # 只跑一轮（测试/cron）
python3 -m cinema_watcher web-invites --config web.json                # 列邀请码（含用量）
python3 -m cinema_watcher web-invite-create --label 小明 --max-uses 5 --days 30 --config web.json
python3 -m cinema_watcher web-invite-revoke <code> --config web.json   # 吊销（restore 恢复）
```

Docker：`docker compose --profile web up -d web`（个人版服务默认
启动方式不变；web 服务默认只绑 `127.0.0.1:8765`，前面挂反向代理）。

### web.json 配置项

| 字段 | 说明 |
|---|---|
| `invite_codes` | 配置文件主码数组（必填，可多个，不限量）；也可走环境变量 `CINEMA_INVITE_CODES`（逗号分隔，与文件里合并），避免把邀请码写进文件。面向用户的一人一码在 `/admin` 页或 CLI 管理（见下「邀请码管理」），不用写进文件 |
| `host` / `port` | 监听地址/端口，默认 `127.0.0.1:8765`。对外提供服务时建议保持绑本机，前面用 Nginx/Caddy 反代并做 HTTPS |
| `base_url` | 对外访问地址，如 `https://tickets.example.com`，邮件里验证/取消链接用它拼接；留空按 `http://host:port` 生成（仅本地开发）。**上线务必填真实域名**，否则邮件链接打不开 |
| `database` | sqlite 订阅库路径，默认 `data/web.db`（备份拷这个文件即可） |
| `outbox_dir` | 开发模式邮件目录，默认 `data/outbox` |
| `poll_interval_seconds` | 合并盯盘基准轮询间隔，默认 300 秒，别调太小（数据源是非公开接口） |
| `adaptive_polling` | 自适应轮询，默认 `true`：按距目标日期与目标离已放票边界的距离分档取更勤者（差 1 天 2 分钟 / 差 2–3 天基准 / 差 4–7 天 15 分钟 / 更远 30 分钟）；设 `false` 恒定基准间隔 |
| `mail_provider` | 发信通道：`smtp`（默认）或 `resend`（Resend HTTPS API，适合连不上境外 SMTP 的部署机；需先在 Resend 验证发信域名 SPF/DKIM） |
| `mail_from` | 发件人，如 `Matinee <noreply@matinee.example.com>`；优先于 `smtp.from`，resend 模式必填（或用 `smtp.from`） |
| `resend_api_key_env` | Resend API Key 的环境变量名，默认 `RESEND_API_KEY`；resend 模式缺 Key 启动即报错（`web-validate` 可查） |
| `mail_fallback_smtp` | resend 失败时是否回退 SMTP 再发一次，默认 `true`（需 `smtp` 配置完整；回退成功视为发送成功，日志注明） |
| `smtp` | 发信配置：`host/port/username/from/use_ssl/starttls`。**密码只走环境变量**（`password_env` 指明变量名，默认 `CINEMA_SMTP_PASSWORD`）。QQ 邮箱 `smtp.qq.com:465` use_ssl=true 用授权码；Gmail `smtp.gmail.com:465` 用应用专用密码；Outlook `smtp.office365.com:587` use_ssl=false、starttls=true |
| `preset_cinemas` | 预置影院（可选）：`[{name, sources:[{provider,label,cinema:{id,name},provider_options}]}]`，页面上可直接选、可配双线。示例里预置了金逸示例店（官网 1001 + 猫眼 20001）与万达影城示例商场店（官网 3001 + 猫眼 20003 双线） |
| `extra_cities` | 补充猫眼城市 id 映射 `{"城市名": id}`；内置了北京/上海/广州/深圳等 17 个常用城市，页面上也可手动填城市 id |
| `max_active_per_email` | 每邮箱未结束订阅上限，默认 5 |
| `submit_per_ip_per_hour` / `submit_per_email_per_hour` | 提交限流，默认 10 / 5 |
| `verify_ttl_hours` | 未验证订阅保留时长，默认 48 |
| `max_days_ahead` | 目标日期最远可订天数，默认 60 |
| `trust_proxy` | 在反向代理后设 `true`，限流按 `X-Forwarded-For` 的真实 IP 算；直连时保持 `false` |
| `admin_email` | 数据源连续失败告警收件人（可选，空=只记日志）；恢复时也会发一封恢复通知 |
| `failure_alert_threshold` | 同一数据源连续失败几轮发告警，默认 6；持续失败只告警一次 |
| `max_date_range_days` | 多日期订阅的日期范围跨度上限（天），默认 14 |
| `captcha_enabled` | 提交订阅/申请查询链接的算术验证码开关，默认 `true`（答案只存哈希、一次性、10 分钟过期） |
| `admin_token` | 管理统计页 `/admin?token=...` 的 token（可选，空=该页 404）；也可走环境变量 `CINEMA_ADMIN_TOKEN`（优先于文件） |
| `immediate_check_on_verify` | 订阅激活后是否立刻查一次（已开售马上通知），默认 `true` |
| `verified_pair_ttl_days` | 已验证配对免验证有效期（天），默认 180，0 关闭 |
| `retention_days` | 已结束订阅/通知记录保留天数，默认 365，0 永久保留（放票观测不清理） |
| `waiting_remind_days` | 上映首日无档期等待超过此天数发一次提醒邮件，默认 30，0 关闭 |

**多日期订阅**：表单填开始日期+结束日期（结束可空=单日），
范围内任一天有符合条件的场次即通知（开场时间窗按天算），
通知邮件跨多日按日期分组。版本/语言真实可选值按开始日期口径。

**修改订阅**：「查询我的订阅」页里待验证/监测中的订阅可点
「修改」改影院/电影/日期范围/时间/版本/语言/座位区域，
邮箱与状态不变、不重发验证邮件。

**管理统计页**：配好 `admin_token`（或环境变量
`CINEMA_ADMIN_TOKEN`）后访问 `/admin?token=<token>`，可看订阅
统计、近 14 天趋势、功能依赖状态（主依赖异常时显示降级中
与当前备用）、最近订阅（邮箱打码，可取消/重发验证）、通知
记录、放票规律统计、已验证配对与各数据源健康状态。危险
操作均二次确认。页面带 noindex，token 请勿外泄。

**接口备用链**：猫眼搜索/影院/排片选项接口故障时自动降级
——定档跟踪走淘票票排片 `openDay` 与豆瓣即将上映页，影院
搜索走淘票票，版本/语言从其他源排片推导，上映首日订阅可
按片名等待定档；降级启用会在 admin 依赖面板留痕。

**邀请码管理（一人一码）**：分发邀请码时建议一人一码——在
`/admin` 页「邀请码管理」区块新建（填备注如用户姓名，可选
最大次数/有效天数，留空=不限/不过期，码自动生成
`matinee-` + 8 位随机小写字母数字），或用上面的 CLI 命令。
列表可看每个码的用量（used/max）、过期、状态与最后使用时间，
可随时吊销/恢复。用量只在**订阅成功提交**时 +1（查询链接
申请、搜影院/电影不计数；验证邮件发送失败会自动回退）；
达到上限、过期或被吊销后该码不能再提交订阅，拒绝提示与
填错码一致（不区分原因）。`web.json` 里的 `invite_codes`
是配置文件主码：不限量、不可吊销（要停用就从文件移除），
在 admin 列表与 `web-invites` 里会标注展示；校验顺序是先
DB 码、再主码。

**开发模式**：`mail_provider=smtp` 且 `smtp.host` 留空即开发模式
——验证/通知邮件不真发，写到 `outbox_dir` 下的 `.txt` 文件并
打印日志（含验证链接），方便本地把整条链路走通。resend 模式
没有开发模式，缺 Key 直接报错。上线前配好发信通道并发一封真实
订阅验证送达（注意发信域名 SPF/DKIM，否则容易进垃圾箱）。

**上线提醒**：本项目数据源是影院官网/猫眼的非公开接口，邀请制
低频轮询没问题；不要公开开放注册式推广，用户量与轮询量上去
容易触发风控/IP 限制。服务本身没有账号体系，靠邀请码+邮箱
验证准入，请妥善保管邀请码与 `data/web.db`（含用户邮箱）。


## 个人版部署

### Docker（推荐）

```bash
cp config.example.json config.json   # 改成你的目标与通知渠道
mkdir -p data
docker compose up -d --build
docker compose logs -f
```

`config.json` 与 `data/` 通过 volume 挂载，改配置后 `docker compose restart` 即可，
去重状态不会丢。

也可以直接拉预构建镜像（amd64 / arm64，每次打 `v*` tag 自动发布到 GHCR），
把 compose 里的 `build: .` 换成 `image: ghcr.io/jeblove/matinee:latest` 即可。

### systemd（裸机）

```bash
sudo mkdir -p /opt/matinee
sudo cp -r cinema_watcher config.json /opt/matinee/
sudo cp deploy/matinee.service /etc/systemd/system/
# 按实际路径/用户改 service 里的 WorkingDirectory 与 User
sudo systemctl daemon-reload
sudo systemctl enable --now matinee
journalctl -u matinee -f
```

### cron（不想常驻时）

```cron
*/5 * * * * cd /opt/matinee && python3 -m cinema_watcher -c config.json check >> watcher.log 2>&1
```

## 金逸插件说明

- 接口是官网前端实际调用的非公开接口（2026-12-12 实测免登录可用）：
  `POST https://www.jycinema.com/frontUIWebapp/appserver/commonItemSkuService/findItemSku`，
  按 watch 时间范围逐日查询。未放票日返回空列表，属正常状态，不报错。
- 版本/语言来自接口 `sessionAttribute`（如 `IMAX2D/原版`、`2D/中文`）拆分；
  余票 `availableseats > 0` 且非满座标记为可购，余票 0 为售罄。
- 通知里的价格是接口基础票价（`priceincents`/100），实际结算价含会员价/服务费等因素，
  可能与官网页面显示不同，以购票页为准。

## 猫眼插件说明（覆盖全国影院）

- 适用场景：影院官网不维护（如示例影城官网 imeiah.com 停留在 2019 年），
  或想盯任意一家影院而不想为每家院线写插件。猫眼上有排片的影院都能盯。
- 接口是猫眼移动站前端实际调用的非公开接口（2026-12-12 实测免登录、无签名可用）：
  `GET https://m.maoyan.com/ajax/cinemaDetail?cinemaId=<影院id>`，
  一次返回该影院全部影片/日期场次；未放票的日期不会出现在响应里，
  目标片名+日期出现即视为放票。版本来自 `tp`（如 `IMAX2D`/`2D`），语言来自 `lang`
  （如 `原版`/`国语`/`英语`），影厅来自 `th`。
- `cinema.id` 两种填法：直接填猫眼影院数字 id（推荐，如示例影城 `20002`，
  影院页 URL `maoyan.com/cinema/20002` 里就是）；或填影院名关键词并在
  `provider_options` 里填 `city_id`（广州=20），插件自动搜索解析。
  找 id 可用 `search` 命令（见快速开始）。
- 猫眼票价字段是字体混淆的，插件不解码，**通知里不显示价格**，盯放票不受影响；
  猫眼排片接口也没有余票数字，余票监控靠官网线（见双线一节）。
- 第三方排片由影院同步，可能比官网晚一点点；轮询间隔别太短，避免触发风控。

## 万达插件说明

- 接口是万达电影 H5/小程序同源的非公开接口（2026-12-12 实测免登录、
  签名复现成功）：排片
  `GET https://cinema-api-prd-mx.wandafilm.com/showtime/by_cinema.api?cinemaId=<storeId>&json=true`，
  一次返回全部影片/日期；未放票日期不出现在响应里，片名+日期出现即放票。
  签名 `check = MD5("Wanda"+"1_3"+clientKey+ts毫秒+path+"?"+querystring)`
  （clientKey 为前端公开常量），随 `MX-API` 请求头发送。
- **域名风险**：前端 JS 里写的 `ticket-api-prd-mx` 域名同路径签名恒 403，
  必须走 `cinema-api-prd-mx` 域；官方若封堵/换域，可在 `provider_options`
  里改 `base_url` 切换。双线配置下官网线挂了猫眼线照常工作。
- `cinema.id` 两种填法：直接填万达 storeId（推荐，如示例商场店 `3001`）；
  或填影院名关键词并在 `provider_options` 填 `location_id`
  （万达城市 id，东莞=358，**与猫眼 cityId 不是一回事**，东莞猫眼为 91）。
  找 storeId 用 `search` 命令（见快速开始）。
- 版本来自 `version`（如 `IMAX2D`），语言来自 `language`（如 `英文`，
  与猫眼「英语」已做同义词归一化），价格为 `salesPrice`/100 元（真实票价）。
- `seatCount` 实测恒 0 不可用，插件不填余票、也不提供座位图；
  座位区域/低余票提醒在万达线自动降级，不影响放票通知。

## 注意事项

- **接口非公开承诺**（官网与猫眼都是）：路径、参数、字段都可能随时变更；某天突然查不到先看日志，
  用 `probe` 命令验证，必要时更新对应插件。盯盘只做只读查询，不登录、不下单。
- **轮询别太频繁**：默认 300 秒 + 随机抖动足够抢首波放票；间隔太小既给官网造成压力，
  也容易触发风控/IP 限制，反而盯不到。配置里硬下限 10 秒，但不建议低于 120 秒。
- 时间范围别拉太长：金逸插件逐日发请求，默认上限 62 天；范围越长每轮请求越多。
- 服务器时区建议设为 `Asia/Shanghai`（Docker/systemd 示例已设），
  配置里的 `timezone` 也保持一致，避免日期边界错位。

## License

[MITNC-1.0](LICENSE)（MIT + NO CLAUDE）：除 Anthropic, PBC 及其
关联方、爬虫与训练/评估管线外，其他人仍可按 MIT 式条款使用、修改、
分发与销售；此前已发布的版本仍适用 MIT。本项目与各影院、猫眼等平台
无任何关联；使用时请遵守相应平台的服务条款并控制请求频率，作者不对
接口变更或通知遗漏承担责任。
