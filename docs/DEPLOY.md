# HomeProxy Switch 部署指南

本文说明如何在 OpenWrt 上通过 Docker 一键部署 HomeProxy Switch，以及部署后的更新、卸载与排错。

## 1. 部署前提

部署前请确认：

1. **OpenWrt / ImmortalWrt 路由器**，已安装 Docker 且服务运行中：

   ```sh
   docker info
   ```

2. **HomeProxy 已安装、配置并启用**：

   ```sh
   [ -f /etc/config/homeproxy ] && echo ok        # HomeProxy UCI 配置
   [ -x /usr/bin/sing-box ] && echo ok            # HomeProxy 使用的 sing-box 核心
   /etc/init.d/homeproxy status
   ```

3. **HomeProxy 路由模式**为 `bypass_mainland_china` 或 `custom`（只有这两种模式会在配置里生成 Clash API）：

   ```sh
   uci get homeproxy.config.routing_mode
   ```

4. **如安装过 Open-Box**，请先停用或彻底卸载，否则会与 HomeProxy 冲突（同时接管防火墙 / DNS / 路由）。

5. 能够通过 SSH 以 `root` 登录路由器。

容器依赖 HomeProxy 暴露本机 Clash API `127.0.0.1:9096`。一键脚本会自动为 `/etc/homeproxy/scripts/generate_client.uc` 添加配置；手工部署时请参考 [第 4 节](#4-homeproxy-clash-api-配置手工步骤)。

## 2. 一键部署（推荐）

SSH 登录 OpenWrt 后执行：

```sh
git clone https://github.com/lylc258/homeproxy-switch.git /opt/homeproxy-switch
cd /opt/homeproxy-switch && sh deploy.sh
```

没有 `git` 时使用 curl 引导：

```sh
curl -fsSL https://raw.githubusercontent.com/lylc258/homeproxy-switch/main/deploy.sh | sh
```

脚本流程：

1. 获取源码到 `/opt/homeproxy-switch`（若脚本已在项目目录内则直接使用当前目录）
2. 检查 `/etc/config/homeproxy`、`/usr/bin/sing-box`、Docker 守护进程
3. 检测 `generate_client.uc`，若缺少 `clash_api` 则备份为 `generate_client.uc.orig-homeproxy-switch` 并插入 `clash_api`（监听 `127.0.0.1:9096`），重启 HomeProxy 并验证接口可达
4. `docker build` 构建 `homeproxy-switch:latest`
5. 删除旧容器并以 `--network host --privileged --pid host -v /:/host -v /opt/homeproxy-switch:/app` 重新创建容器
6. 轮询 `http://127.0.0.1:8666/api/overview` 确认服务就绪，并打印访问地址

完成后浏览器访问：

```
http://<OpenWrt 路由器地址>:8666/
```

例如路由器地址是 `192.168.1.1`，则访问 `http://192.168.1.1:8666/`。

可用环境变量覆盖默认值：

```sh
APP_DIR=/opt/homeproxy-switch sh deploy.sh   # 修改部署目录（容器挂载路径同步变化）
HP_HTTP_PORT=8666 sh deploy.sh               # 修改面板端口
HP_NO_PATCH=1 sh deploy.sh                   # 跳过 HomeProxy 自动补丁
```

## 3. Docker Compose 部署

项目自带 `docker-compose.yml`：

```sh
git clone https://github.com/lylc258/homeproxy-switch.git /opt/homeproxy-switch
cd /opt/homeproxy-switch
docker compose up -d --build
```

Compose 依赖的宿主机 Clash API 需要先按 [第 4 节](#4-homeproxy-clash-api-配置手工步骤) 配置（或先执行一次 `sh deploy.sh` 完成补丁）。

自定义部署目录与端口：

```sh
APP_DIR=/opt/homeproxy-switch HP_HTTP_PORT=8666 docker compose up -d --build
```

## 4. HomeProxy Clash API 配置（手工步骤）

容器依赖 HomeProxy 生成的配置包含：

```jsonc
"experimental": {
  "clash_api": {
    "external_controller": "127.0.0.1:9096",
    "secret": ""
  }
}
```

HomeProxy 默认不生成这一项，需要修改 `/etc/homeproxy/scripts/generate_client.uc`，在 `config.experimental = { ... }` 内加入：

```ucode
		clash_api: {
			external_controller: '127.0.0.1:9096',
			secret: ''
		},
```

操作示例：

```sh
cp -p /etc/homeproxy/scripts/generate_client.uc /etc/homeproxy/scripts/generate_client.uc.orig
vi /etc/homeproxy/scripts/generate_client.uc   # 在 config.experimental = { 之后加入上面的片段
/etc/init.d/homeproxy restart
```

验证：

```sh
curl http://127.0.0.1:9096/version
grep -A4 clash_api /var/run/homeproxy/sing-box-c.json
```

> 注意：
> - 该修改在升级 `luci-app-homeproxy` 后可能被覆盖，重新执行 `sh deploy.sh` 即可自动补回。
> - 若 `generate_client.uc` 中已有使用其他端口的 `clash_api` 配置，本项目的自动脚本会跳过并给出警告，请手工改为 `127.0.0.1:9096`。

## 5. 手动 docker run 部署

```sh
docker build -t homeproxy-switch:latest /opt/homeproxy-switch
docker rm -f homeproxy-switch 2>/dev/null || true
docker run -d --name homeproxy-switch --restart unless-stopped \
  --network host --privileged --pid host \
  -v /:/host \
  -v /opt/homeproxy-switch:/app \
  -e TZ=Asia/Shanghai \
  -e HP_HTTP_PORT=8666 \
  -e HP_HOST_APP_PATH=/opt/homeproxy-switch \
  --label hp.probe.port=8666 \
  --label hp.probe.title="打开 HomeProxy Switch 面板" \
  homeproxy-switch:latest
```

参数说明：

| 参数 | 必须 | 说明 |
| --- | --- | --- |
| `--network host` | 是 | 访问宿主机 `127.0.0.1` 上的 HomeProxy Clash API、临时探测 API 及宿主机网络接口 |
| `--privileged` | 是 | 允许 `chroot /host` 执行宿主机命令、重启 HomeProxy |
| `--pid host` | 是 | 识别宿主机上的 sing-box 进程 |
| `-v /:/host` | 是 | 宿主机根文件系统只读挂载点（容器读取配置与系统信息） |
| `-v /opt/homeproxy-switch:/app` | 是 | 源码与 `data/`、`var/` 持久化目录 |
| `-e HP_HOST_APP_PATH=...` | 否 | 宿主机上项目目录路径，必须与 `-v ...:/app` 左侧一致；未设置时自动探测 `/opt/homeproxy-switch` 或 `/opt/homeproxy-control` |
| `-e HP_HTTP_PORT=8666` | 否 | 面板端口，默认 8666 |
| `-e HP_HOST_ROOT=/host` | 否 | 宿主机根挂载点，默认 `/host` |

## 6. 验证部署

```sh
# 容器状态
docker ps --filter name=homeproxy-switch

# 容器日志
docker logs --tail 100 homeproxy-switch

# 接口验证
curl -s http://127.0.0.1:8666/api/overview | head -c 800

# 手动触发一次探测
curl -s -X POST -H "Content-Type: application/json" -d '{}' \
  http://127.0.0.1:8666/api/action/probe
```

打开面板后应能看到当前节点、节点评分排行、站点延迟、实时连接和代理流量数据。

节点探测为逐节点串行模式：每个节点依次执行 3 次 TCP 握手（单次超时 3 秒）和站点测试，完成后立即写回该节点结果并推进进度；70 个节点通常需要 2–3 分钟，存在失联节点时会更久。首次启动后节点评分需要经过数轮探测（尤其是握手延迟/抖动平滑和站点样本）才会稳定。

## 7. 更新与卸载

更新（源码目录即部署目录时）：

```sh
cd /opt/homeproxy-switch
git pull
sh deploy.sh
```

或使用 Compose：

```sh
cd /opt/homeproxy-switch && git pull && docker compose up -d --build
```

卸载：

```sh
docker rm -f homeproxy-switch
docker rmi homeproxy-switch:latest
rm -rf /opt/homeproxy-switch        # 会删除评分/流量历史数据，谨慎执行
```

如不再需要 HomeProxy 的 Clash API 补丁，可恢复备份并重启：

```sh
cp -p /etc/homeproxy/scripts/generate_client.uc.orig-homeproxy-switch \
      /etc/homeproxy/scripts/generate_client.uc
/etc/init.d/homeproxy restart
```

## 8. 常见问题

**面板打不开 / 连接拒绝**

- 检查容器是否在运行：`docker ps -a --filter name=homeproxy-switch`
- 查看日志：`docker logs --tail 100 homeproxy-switch`
- 本机测试：`curl -v http://127.0.0.1:8666/api/overview`
- 从另一台机器访问时确认防火墙放行 TCP 8666，或路由器上的 Docker 防火墙规则未拦截

**面板没有实时连接 / 流量 / 出口信息**

- 说明 HomeProxy 的 Clash API `127.0.0.1:9096` 未生效：
  ```sh
  curl http://127.0.0.1:9096/version
  grep -A4 clash_api /var/run/homeproxy/sing-box-c.json
  ```
- 若缺失，重新执行 `sh deploy.sh`（会自动补丁并重启 HomeProxy），或按第 4 节手工配置
- 同时确认 `uci get homeproxy.config.routing_mode` 为 `bypass_mainland_china` 或 `custom`

**流量统计为什么与 WAN 口流量不一致**

- 仪表盘的今日流量、小时趋势、实时速率统计的是 HomeProxy 代理流量（Clash API 的 `downloadTotal` / `uploadTotal` 增量），不是 WAN 网卡总流量
- 每次节点探测使用的临时 sing-box 实例产生的流量（延迟/站点测试及带宽测速下载）也会并入统计
- HomeProxy 重启后累计值会归零，程序会自动重建基线，不会出现负值或异常跳变
- 历史数据中旧的 WAN 口径流量可以通过删除 `data/traffic.json` 重新开始累计（删除前请按需备份）

**自动切换失败 / 提示 HomeProxy 重启失败**

- 容器必须带 `--privileged --pid host -v /:/host`
- 确认容器内可以执行宿主机命令：
  ```sh
  docker exec homeproxy-switch chroot /host /bin/sh -c 'uci -q get homeproxy.config.main_node'
  ```
- 确认 HomeProxy 正常运行：`/etc/init.d/homeproxy status`

**升级 HomeProxy 后 Clash API 失效**

- 重新执行 `sh deploy.sh` 或用 `docker restart homeproxy-switch`
- `luci-app-homeproxy` 升级会覆盖 `generate_client.uc`，需要重新补丁

**带宽测速消耗流量**

- 默认开启；可在面板设置中调整测速周期、每轮节点数和样本大小（1–10 MB，默认 6 小时 / 6 个节点 / 2 MB）
- 不需要时可关闭"启用带宽测速"，评分会自动按估算分计算
- 测速流量会计入仪表盘的代理流量统计

**LAN 内无法通过 DDNS 域名/公网 IP 访问端口映射（NAT 回流失败）**

如果外网访问正常、局域网直接访问内网服务也正常，只有局域网通过公网域名/公网 IP 访问超时，通常是 Docker 启用的桥接防火墙导致。OpenWrt + Docker 的 `/etc/sysctl.d/12-br-netfilter-ip.conf` 会打开：

```text
net.bridge.bridge-nf-call-iptables=1
net.bridge.bridge-nf-call-ip6tables=1
```

在 `/etc/sysctl.conf` 末尾加入以下内容并执行 `sysctl -p /etc/sysctl.conf`：

```text
net.bridge.bridge-nf-call-iptables=0
net.bridge.bridge-nf-call-ip6tables=0
```

该配置重启后仍生效（`/etc/sysctl.conf` 在 `sysctl.d` 之后加载）。注意这会关闭桥接二层流量的 iptables 过滤；如依赖 Docker 多网桥二层隔离，需要评估该取舍。

**数据会丢吗**

- 评分、握手历史、代理流量、设置都持久化在 `/opt/homeproxy-switch/data/`，重建容器不会丢失
- 如需本地 GeoIP，可把 `IP2LOCATION-LITE-DB5.BIN` 与 `IP2LOCATION-LITE-DB5.IPV6.BIN` 放入 `data/`；不存在时自动回退到 ip-api
- 只有删除该目录才会清空历史数据
