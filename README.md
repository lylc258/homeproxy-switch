# HomeProxy Switch

OpenWrt 上 HomeProxy 的智能节点控制台：定时探测全部节点质量，按综合评分自动选择最优节点并故障转移，同时提供实时监控仪表盘。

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

- **定时节点探测**：调用 HomeProxy 的 sing-box 对全部节点测试延迟、抖动与可用率
- **综合评分**：参考 Open-Box 评分模型，延迟 40% + 抖动 30% + 下载带宽 30%，可用率低于 85% 时平滑衰减
- **自动优选**：自动选择评分最高的健康节点，支持切换滞后（分差阈值 / 最短保持时间）与故障转移
- **手动切换**：仪表盘一键切换节点，手动选择后保持一段时间不被自动覆盖
- **实时监控**：当前节点、候选节点、节点质量排行榜、站点延迟、实时速率、小时/日流量、实时连接、活跃设备/目标/链路
- **纯本地前端**：Vue 3 + Element Plus，静态资源随仓库分发，不依赖外网 CDN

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
- 如安装过 Open-Box，请先停用或卸载（两者不能同时接管防火墙 / DNS）

## 容器运行参数说明

容器需要完整访问宿主机环境，启动参数固定为：

| 参数 | 作用 |
| --- | --- |
| `--network host` | 访问 HomeProxy 的 Clash API `127.0.0.1:9096`、mixed 端口 `5330` 及宿主机网络接口 |
| `--privileged` + `--pid host` | 通过 `chroot /host` 执行宿主机的 `uci`、`sing-box`、`/etc/init.d/homeproxy`，读取宿主机 `/proc` |
| `-v /:/host` | 读取 `/etc/config/homeproxy`、DHCP 租约、流量计数等信息 |
| `-v /opt/homeproxy-switch:/app` | 源码与持久化数据目录（`data/`、`var/`） |
| `-e HP_HOST_APP_PATH=/opt/homeproxy-switch` | 告诉容器宿主机上的项目路径（探测用的 sing-box 配置会写在 `/host` 可见的路径下） |
| `-e HP_HTTP_PORT=8666` | 仪表盘监听端口（默认 8666） |

## 目录结构

```
app.py                  HTTP 服务与定时任务调度（默认端口 8666）
hp_core.py              UCI 解析、探针配置生成、评分、自动优选、节点切换
collector.py            WAN 流量、实时连接、站点延迟、出口/IP、设备统计
dashboard/              Vue 3 + Element Plus 前端（vendor/ 为本地依赖）
screenshots/            README 界面预览图
docs/DEPLOY.md          详细部署与排错文档
Dockerfile              容器镜像
docker-compose.yml      Compose 部署示例
deploy.sh               OpenWrt 一键部署脚本
```

运行时数据都在挂载目录内：

- `data/`：`config.json`（设置）、`state.json`（节点评分与当前节点）、`traffic.json`（流量）、`runtime.json`（运行时快照）、`geo_cache.json`、可选 IP2Location 数据库
- `var/`：探测用临时 `sing-box` 配置、端口与日志

## 主要设置

可在仪表盘"设置"中调整，未修改时使用默认值：

| 设置 | 默认值 | 说明 |
| --- | --- | --- |
| 启用自动优选 | `true` | 是否按评分自动切换节点 |
| 探测间隔 | 1200 秒 | 定时探测周期 |
| 评分窗口 | 60 分钟 | 滚动评分统计窗口 |
| 切换分差阈值 | 5 | 候选节点需领先当前节点的最小分差 |
| 最短保持时间 | 600 秒 | 当前节点最短保持时间，避免频繁切换 |
| 手动选择保持 | 3600 秒 | 手动切换后不被自动覆盖的时长 |
| 启用带宽测速 | `true` | 测速周期 6 小时、每轮最多 6 个节点、2 MB 样本 |
| 站点探测超时 | 5000 毫秒 | 站点延迟测试超时 |

## HTTP 接口

- `GET  /api/overview` 概览数据
- `GET  /api/nodes` 节点评分与历史
- `GET  /api/connections` 实时连接
- `GET  /api/site` 站点延迟历史
- `POST /api/action/probe` 立即探测
- `POST /api/action/probe-now-sync` 同步执行一次探测并返回结果
- `POST /api/action/select` 手动切换，body：`{ "id": "节点id" }`
- `POST /api/action/settings` 更新设置

## 说明与限制

- 仪表盘面向局域网使用，默认没有登录认证；如需公网访问请自行限制来源或增加反向代理认证
- 容器以 privileged 模式运行并挂载宿主机根文件系统，请仅在可信的路由器上部署
- HomeProxy 的 `generate_client.uc` 在升级 `luci-app-homeproxy` 后可能被覆盖，重新执行 `sh deploy.sh` 会自动补回 Clash API 配置
- 带宽测速通过 Cloudflare 测速端点下载样本，会消耗少量节点流量
