# HomeProxy Switch

OpenWrt 上 HomeProxy 的智能节点控制台：定时探测全部节点质量，按可配置权重计算综合评分并自动选择最优节点/故障转移，同时提供实时监控仪表盘。

> 仓库地址：<https://github.com/lylc258/homeproxy-switch>

## 界面预览

<p align="center">
  <img src="screenshots/dashboard-1.png" width="49%" alt="HomeProxy Switch 界面预览 1">
  <img src="screenshots/dashboard-2.png" width="49%" alt="HomeProxy Switch 界面预览 2">
</p>
<p align="center">
  <img src="screenshots/dashboard-3.png" width="98%" alt="HomeProxy Switch 界面预览 3">
</p>

## 功能

- **定时节点探测**
  - 逐节点串行探测：每完成一个节点立即更新该节点结果并推进进度（按钮显示 `探测中...(已探测/总数)`，列表中各节点「最近探测」时间独立更新）
  - 串行测量「路由器 ↔ 节点」TCP 三次握手：每节点固定 3 次、单次超时 3 秒
  - 经节点访问 4 个可配置站点，得到站点延迟
  - 分节点带宽测速（默认每 6 小时最多测 6 个节点，2 MB 样本）
- **综合评分**
  - 4 项权重可拖动调整：握手延迟、握手抖动、站点延迟、站点下载
  - 默认权重：握手延迟 30% / 握手抖动 30% / 站点延迟 20% / 站点下载 20%
  - 每项允许 0%，总和固定 100%；保存后立即重算全部节点
  - 可用率低于 80% 时平滑衰减，24 小时可用率窗口
- **自动优选**
  - 自动选择评分最高的健康节点，支持分差阈值、最短保持时间与故障转移
  - 手动选择后在保持期内不被自动覆盖
- **实时监控仪表盘**
  - 当前节点评分、候选节点、节点质量排行榜、站点延迟、实时速率、小时/日流量趋势
  - 实时连接支持飞线图（默认开启）与列表切换
  - 今日流量/小时趋势/实时速率统计的是 **HomeProxy 代理流量**（不是 WAN 口流量），并计入节点探测产生的下载流量
  - 活跃设备、热门目标（10 条）、出站链路
  - 公网 IP 隐私开关：默认隐藏 WAN IPv4/IPv6、默认网关、内网地址
- **纯本地前端**：Vue 3 + Element Plus，静态资源随仓库分发，不依赖外网 CDN

## 评分模型

综合评分由 4 个分项加权得到：

```text
综合分 = (
  握手延迟分 × 握手延迟权重
  + 握手抖动分 × 握手抖动权重
  + 站点延迟分 × 站点延迟权重
  + 站点下载分 × 站点下载权重
) / 100 × 可用率衰减系数
```

| 分项 | 数据来源 | 计算方式 | 单项分数 |
| --- | --- | --- | --- |
| 握手延迟 | 路由器 ↔ 节点 TCP 三次握手 | 每轮串行 3 次（超时 3 秒）；失败按 3 秒计入均值，再除以 3 | `100 - 0.24 × max(0, 延迟ms - 40)` |
| 握手抖动 | 同 3 次握手成功尝试 | 每轮取成功值的 `最大值 - 最小值`；少于 2 次成功无有效抖动 | `100 - 0.35 × 抖动ms - 0.008 × max(0, 抖动ms - 20)²` |
| 站点延迟 | 经节点访问 4 个站点的端到端延迟 | 4 条去掉最快/最慢取中间 2 条均值；评分窗口内取中位数 | `100 - 0.12 × max(0, 延迟ms - 80)` |
| 站点下载 | Cloudflare 测速端点下载 | 评分窗口内保留最近测速结果 | 5 Mbps=0；20 Mbps≈60；50 Mbps=100；测速失败 ×0.3 |

补充规则：

- **握手历史平滑**：握手延迟与抖动评分使用最近窗口内历史中位数；平滑窗口取 `min(评分窗口, 60 分钟)`，超过 1 小时的历史不参与握手平滑
- **握手失败处理**
  - 3 次握手全部失败：节点无握手延迟值，跳过站点探测，本轮记为失败样本
  - 1–2 次握手成功：仍继续站点探测；平均延迟中失败次数按 3 秒超时计入，抖动只取成功尝试的极差
- **抖动失效处理**：少于 2 次握手成功时本轮无有效抖动，平滑历史中按 3 秒惩罚值记录；单轮异常会被窗口内中位数平滑，连续多轮异常会拉低抖动分
- **站点延迟样本**：握手全部失败或 4 个站点全部失败记为失败样本；1–3 个站点失败仍可计算有效样本
- **可用率**：24 小时探测成功率；低于 80% 时评分乘以 `(可用率/80)^1.5`
- **未测速兜底**：超过测速周期尚未测速的节点，下载分暂按 88 估算并标记「未测带宽」
- **等级**：≥70 为 good，30–69 为 fair，<30 为 poor

## Docker 一键部署

在已安装并启用 HomeProxy 的 OpenWrt 路由器上（SSH 登录 root 后）执行：

```sh
git clone https://github.com/lylc258/homeproxy-switch.git /opt/homeproxy-switch
cd /opt/homeproxy-switch && sh deploy.sh
```

没有 `git` 时也可以用：

```sh
curl -fsSL https://raw.githubusercontent.com/lylc258/homeproxy-switch/main/deploy.sh | sh
```

脚本会自动完成：环境检查 → 给 HomeProxy 补上 `127.0.0.1:9096` Clash API → 构建镜像 → 以 host 网络启动容器 → 等待面板就绪并打印访问地址。

部署完成后访问：`http://<OpenWrt-IP>:8666/`

详细的部署原理、Docker Compose / 手动 `docker run` 方式、更新卸载与排错见 [docs/DEPLOY.md](docs/DEPLOY.md)。

### 前提条件

- OpenWrt / ImmortalWrt，已安装并启用 HomeProxy（使用 `/usr/bin/sing-box` 作为核心）
- Docker 已安装并运行（`docker info` 正常）
- HomeProxy 路由模式为 `bypass_mainland_china` 或 `custom`（生成配置才会包含 Clash API）
- 如安装过 Open-Box，请先停用或彻底卸载（两者不能同时接管防火墙 / DNS）

## 容器运行参数说明

容器需要完整访问宿主机环境，启动参数固定为：

| 参数 | 作用 |
| --- | --- |
| `--network host` | 访问 HomeProxy 的 Clash API `127.0.0.1:9096`、临时探测 API `127.0.0.1:19300+` 及宿主机网络接口 |
| `--privileged` + `--pid host` | 通过 `chroot /host` 执行宿主机的 `uci`、`sing-box`、`/etc/init.d/homeproxy`，读取宿主机 `/proc` |
| `-v /:/host` | 读取 `/etc/config/homeproxy`、DHCP 租约、系统信息等宿主机数据 |
| `-v /opt/homeproxy-switch:/app` | 源码与持久化数据目录（`data/`、`var/`） |
| `-e HP_HOST_APP_PATH=/opt/homeproxy-switch` | 可选；告诉容器宿主机上的项目路径。未指定时会自动探测 `/opt/homeproxy-switch` 或 `/opt/homeproxy-control` |
| `-e HP_HTTP_PORT=8666` | 仪表盘监听端口（默认 8666） |

## 目录结构

```
app.py                  HTTP 服务与定时任务调度（默认端口 8666）
hp_core.py              UCI 解析、串行握手探针、站点探测、评分、自动优选、节点切换
collector.py            代理流量统计、实时连接、出口/IP、设备/目标统计、Geo 与飞线数据
dashboard/              Vue 3 + Element Plus 前端（vendor/ 为本地依赖）
screenshots/            README 界面预览图
docs/DEPLOY.md          详细部署与排错文档
Dockerfile              容器镜像
docker-compose.yml      Compose 部署示例
deploy.sh               OpenWrt 一键部署脚本
```

运行时数据都在挂载目录内：

- `data/`：`config.json`（设置）、`state.json`（节点评分/握手历史/当前节点）、`traffic.json`（代理流量）、`runtime.json`（运行时快照）、`geo_cache.json`、可选 IP2Location 数据库 `IP2LOCATION-LITE-DB5.BIN` / `IP2LOCATION-LITE-DB5.IPV6.BIN`
- `var/`：探测用临时 `sing-box` 配置、端口与日志

## 主要设置

可在仪表盘“设置”中调整，未修改时使用默认值：

| 设置 | 默认值 | 说明 |
| --- | --- | --- |
| 启用自动优选 | `true` | 是否按评分自动切换节点 |
| 探测间隔 | 1200 秒 | 定时探测周期；不能超过评分窗口的 1/3 |
| 评分窗口 | 60 分钟 | 站点延迟等滚动统计窗口（5–720 分钟） |
| 评分权重 | 30 / 30 / 20 / 20 | 握手延迟 / 握手抖动 / 站点延迟 / 站点下载；可拖到 0%，总和固定 100% |
| 切换分差阈值 | 5 | 候选节点需领先当前节点的最小分差 |
| 最短保持时间 | 600 秒 | 当前节点最短保持时间，避免频繁切换 |
| 手动选择保持 | 3600 秒 | 手动切换后不被自动覆盖的时长 |
| 启用带宽测速 | `true` | 默认测速周期 6 小时、每轮最多 6 个节点、2 MB 样本 |
| 带宽测速周期 | 6 小时 | 节点带宽重新测速间隔 |
| 每轮测速节点数 | 6 | 每轮探测最多测速节点数 |
| 下载测速大小 | 2 MB | 1–10 MB；Cloudflare 测速端点超过 10 MB 会返回 403 |
| 站点探测目标 | 4 条 | 默认 Google / GitHub / Facebook / YouTube；名称和地址可编辑，地址未带协议自动补 `https://`，地址变更会清除旧数据并重新探测 |
| 站点探测超时 | 5000 毫秒 | 站点延迟测试超时 |

## HTTP 接口

- `GET  /api/overview` 概览数据（当前节点、评分、存储设置、代理流量、站点延迟、飞线数据等）
- `GET  /api/nodes` 节点评分、握手尝试/平滑值、站点延迟与历史
- `GET  /api/connections` 实时连接、活跃设备、热门目标、出站链路
- `GET  /api/site` 站点延迟历史
- `GET  /api/health` 健康检查
- `POST /api/action/probe` 异步触发一次探测
- `POST /api/action/probe-now-sync` 同步执行一次探测并返回结果
- `POST /api/action/select` 手动切换，body：`{ "id": "节点id" }`
- `POST /api/action/settings` 更新设置；评分权重示例：
  ```json
  {
    "scoreWeights": {
      "handshake": 30,
      "handshakeJitter": 30,
      "siteLatency": 20,
      "download": 20
    }
  }
  ```

## 说明与限制

- 仪表盘面向局域网使用，默认没有登录认证；如需公网访问请自行限制来源或增加反向代理认证
- 容器以 privileged 模式运行并挂载宿主机根文件系统，请仅在可信的路由器上部署
- 探测为逐节点串行：70 个节点正常约需 2–3 分钟，存在失联节点时更久（失联节点每个最多等待 3 次 × 3 秒）
- HomeProxy 的 `generate_client.uc` 在升级 `luci-app-homeproxy` 后可能被覆盖，重新执行 `sh deploy.sh` 会自动补回 Clash API 配置
- 带宽测速通过 Cloudflare 测速端点下载样本，会消耗少量节点流量，且会计入仪表盘的代理流量统计
- 代理流量统计基于 HomeProxy Clash API 累计值增量，并额外并入每次探测临时 sing-box 实例的流量；HomeProxy 重启导致累计值归零时会自动重建基线
- Geo/飞线图优先使用本地 IP2Location LITE DB5 数据库，文件不存在时回退到 ip-api
- 如使用 Docker 且遇到 LAN 内无法通过公网域名/公网 IP 访问端口映射（NAT 回流），请参考 [docs/DEPLOY.md](docs/DEPLOY.md) 的常见问题
